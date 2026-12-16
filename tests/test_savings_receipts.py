"""REV-10 Savings Receipts tests (MODEL-695, Part A).

Covers owner-approved decisions §7.1–§7.9:
- Strict request schema (`baseline_offering_id` required, `baseline_mode` refused)
- Exact base-10 `Decimal` arithmetic with `ROUND_HALF_EVEN` (6-dp USD, 2-dp %, canonical rates)
- Dedicated 45-day freshness ceiling (`RECEIPT_MAX_PRICE_AGE_DAYS = 45`)
- Two-key verified prices only (cite-only, held, quarantined, disputed, same-family refused)
- Prompt-length price bands (fail closed on ceiling overflow; `lowest_prompt_band_rate` warning)
- All 8 closed `unavailable_reason` codes and strict deterministic precedence (1–9)
- Zero ranking side-effects & complete 3.0 response preservation
- Worker default-off `SAVINGS_RECEIPT_ENABLED = "false"` byte-identical invariance,
  keyed-only access when enabled, and bounded byte-budget refusal without trimming provenance.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from decision.attestation import (  # noqa: E402
    ed25519_public_key_from_seed,
    verify_attestation,
)
from decision.contract import (  # noqa: E402
    MAX_VOLUME_TOKENS,
    SavingsReceiptRequest,
    SavingsReceiptVolume,
    Spec,
)
from decision.engine import decide as engine_decide  # noqa: E402
from decision.model import fact_verification_value  # noqa: E402
from decision.savings_receipt import (  # noqa: E402
    BASELINE_SOURCES,
    BILLING_MODES,
    RECEIPT_MAX_PRICE_AGE_DAYS,
    RECEIPT_PERIODS,
    RECEIPT_STATUSES,
    RECEIPT_VERSION,
    UNAVAILABLE_REASONS,
    WARNING_CACHE_WRITE_FEES_EXCLUDED,
    WARNING_LOWEST_PROMPT_BAND_RATE,
    compute_exact_costs,
    compute_savings_receipt,
    format_display_usd,
    format_rate_decimal,
    render_receipt_text,
)
from decision.snapshot import SnapshotInputs, build_snapshot, load_snapshot_bytes  # noqa: E402
from tests.snapshot_records import (  # noqa: E402
    SOURCES,
    evidence,
    fact,
    model,
    source_ref,
    subscription,
    verification,
)
from tests.test_x402 import _entry_env, _Req, entry  # noqa: E402, F401

SNAPSHOT_KEY = b"model-695-receipt-snapshot-key"
TEST_SEED = bytes(range(1, 33))
TEST_SEED_B64 = base64.b64encode(TEST_SEED).decode("ascii")
TEST_PUB_BYTES = ed25519_public_key_from_seed(TEST_SEED)
TEST_PUB_B64 = base64.b64encode(TEST_PUB_BYTES).decode("ascii")


def _load_decide_service():
    spec = importlib.util.spec_from_file_location(
        "modelspec_decide_service_receipts", WORKER_SRC / "decide_service.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _price_fact(
    oid: str,
    facet: str,
    value: Any,
    *,
    state: str = "known",
    verified_day: str = "2026-10-01",
    outcome: str = "verified",
    source: str = "src-pricing",
    effective_from: str | None = None,
    effective_until: str | None = None,
    qualifiers: dict[str, Any] | None = None,
    unit: str | None = None,
    held: bool = False,
    disputed: bool = False,
    same_family: bool = False,
    same_agent: bool = False,
) -> dict[str, Any]:
    fid = f"{oid}#{facet}"
    val = value if state == "known" else None
    out: dict[str, Any] = {
        "id": fid,
        "subject": {"kind": "offering", "id": oid},
        "facet": facet,
        "value": val,
        "state": state,
        "sources": [source_ref(source)] if source else [],
    }
    if effective_from is not None:
        out["effective_from"] = effective_from
    if effective_until is not None:
        out["effective_until"] = effective_until
    if qualifiers is not None:
        out["qualifiers"] = qualifiers
    if unit is not None:
        out["unit"] = unit
    if held:
        out["held"] = True
    if disputed:
        out["disputed"] = True
    if outcome is not None:
        v = verification("fact", fid, outcome, day=verified_day, value=fact_verification_value(out))
        if same_family:
            v["verifier"]["model_family"] = v["collector"]["model_family"]
        if same_agent:
            v["verifier"]["agent"] = v["collector"]["agent"]
        out["verification"] = v
    return out


def _priced_offering(
    mid: str,
    provider: str,
    *,
    input_price: Any = 0.5,
    output_price: Any = 1.5,
    cached_input: Any = 0.05,
    batch_input: Any = 0.25,
    batch_output: Any = 0.75,
    verified_day: str = "2026-10-01",
    extra_kwargs: dict[str, Any] | None = None,
    per_facet_kwargs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    oid = f"{provider}/{mid}/global/standard"
    kw = dict(extra_kwargs or {})
    pf = per_facet_kwargs or {}
    facts = []
    for facet_name, raw_val in (
        ("offering.price.input", input_price),
        ("offering.price.output", output_price),
        ("offering.price.cached_input", cached_input),
        ("offering.price.batch_input", batch_input),
        ("offering.price.batch_output", batch_output),
    ):
        if raw_val is None:
            continue
        merged = {**kw, **pf.get(facet_name, {})}
        facts.append(_price_fact(oid, facet_name, raw_val, verified_day=verified_day, **merged))
    return {
        "model": mid,
        "provider": provider,
        "region": "global",
        "tier": "standard",
        "facts": facts,
    }


def _build_receipt_snapshot(
    *,
    rec_price: tuple[float, float] = (0.5, 1.5),
    base_price: tuple[float, float] = (3.0, 15.0),
    rec_cached: Any = 0.05,
    base_cached: Any = 0.30,
    rec_batch: tuple[Any, Any] = (0.25, 0.75),
    base_batch: tuple[Any, Any] = (1.5, 7.5),
    rec_day: str = "2026-10-01",
    base_day: str = "2026-10-05",
    rec_score: float = 82.0,
    base_score: float = 60.0,
    rec_extra: dict[str, Any] | None = None,
    base_extra: dict[str, Any] | None = None,
    rec_per_facet: dict[str, dict[str, Any]] | None = None,
    base_per_facet: dict[str, dict[str, Any]] | None = None,
    as_of: date = date(2026, 10, 10),
    include_subscription: bool = False,
    signed: bool = True,
):
    models = [
        model(
            "lab/rec",
            facts=[
                fact("model", "lab/rec", "model.context_window", 200_000),
                fact("model", "lab/rec", "model.max_output_tokens", 16_000),
                fact("model", "lab/rec", "model.weights_openness", "closed_weights"),
            ],
        ),
        model(
            "lab/base",
            facts=[
                fact("model", "lab/base", "model.context_window", 200_000),
                fact("model", "lab/base", "model.max_output_tokens", 16_000),
                fact("model", "lab/base", "model.weights_openness", "closed_weights"),
            ],
        ),
        model(
            "lab/selfhost",
            facts=[
                fact("model", "lab/selfhost", "model.context_window", 128_000),
                fact("model", "lab/selfhost", "model.max_output_tokens", 8_000),
                fact("model", "lab/selfhost", "model.weights_openness", "open_weights"),
            ],
        ),
    ]
    offerings = [
        _priced_offering(
            "lab/rec",
            "prov-a",
            input_price=rec_price[0],
            output_price=rec_price[1],
            cached_input=rec_cached,
            batch_input=rec_batch[0],
            batch_output=rec_batch[1],
            verified_day=rec_day,
            extra_kwargs=rec_extra,
            per_facet_kwargs=rec_per_facet,
        ),
        _priced_offering(
            "lab/base",
            "prov-b",
            input_price=base_price[0],
            output_price=base_price[1],
            cached_input=base_cached,
            batch_input=base_batch[0],
            batch_output=base_batch[1],
            verified_day=base_day,
            extra_kwargs=base_extra,
            per_facet_kwargs=base_per_facet,
        ),
    ]
    subs = [subscription("prov-sub", "pro")] if include_subscription else []
    ev = [
        evidence("lab/rec", "swe_bench_pro", rec_score, measured_by="independent_evaluator", interval=(rec_score - 1.0, rec_score + 1.0)),
        evidence("lab/base", "swe_bench_pro", base_score, measured_by="independent_evaluator", interval=(base_score - 1.0, base_score + 1.0)),
        evidence("lab/selfhost", "swe_bench_pro", 55.0, measured_by="independent_evaluator", interval=(54.0, 56.0)),
    ]
    built = build_snapshot(
        SnapshotInputs(
            models=models,
            offerings=offerings,
            subscriptions=subs,
            evidence=ev,
            sources=SOURCES,
            benchmark_domains={"swe_bench_pro": [("software_engineering", "direct")]},
        ),
        as_of=as_of,
    )
    raw = built.to_bytes(key=SNAPSHOT_KEY if signed else None)
    loaded = load_snapshot_bytes(
        raw,
        key=SNAPSHOT_KEY if signed else None,
        public_keys=None,
        source="test-receipt-snapshot",
    )
    return loaded, raw


def _base_spec_payload() -> dict[str, Any]:
    return {
        "spec_version": 1,
        "capabilities": {"software_engineering": "required"},
        "where": ["model.weights_openness = closed_weights"],
        "optimize": {"max": "swe_bench_pro"},
        "explain": "none",
        "limit": 5,
    }


def _receipt_request(
    *,
    baseline: str = "prov-b/lab/base/global/standard",
    input_tokens: int = 100_000_000,
    output_tokens: int = 20_000_000,
    cached_input_tokens: int = 0,
    max_call_input_tokens: int | None = None,
    batch: bool = False,
    period: str = "monthly",
) -> SavingsReceiptRequest:
    vol_kwargs: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "period": period,
    }
    if max_call_input_tokens is not None:
        vol_kwargs["max_call_input_tokens"] = max_call_input_tokens
    return SavingsReceiptRequest(
        baseline_offering_id=baseline,
        volume=SavingsReceiptVolume(**vol_kwargs),
        batch=batch,
    )


def _rates_by_facet(receipt: dict[str, Any], side: str) -> dict[str, dict[str, Any]]:
    return {row["facet"]: row for row in receipt["rates"][side]}


# ── §7.2 & §7.3 Input validation & closed enums ─────────────────────────────


def test_closed_enum_definitions_match_owner_decisions() -> None:
    assert RECEIPT_VERSION == "1.0"
    assert RECEIPT_MAX_PRICE_AGE_DAYS == 45
    assert RECEIPT_STATUSES == ("available", "unavailable")
    assert BILLING_MODES == ("standard", "batch")
    assert RECEIPT_PERIODS == ("per_call", "monthly")
    assert BASELINE_SOURCES == ("caller_named", "runner_up")
    assert UNAVAILABLE_REASONS == (
        "missing_volume",
        "no_single_recommendation",
        "baseline_is_recommended",
        "missing_baseline_price",
        "non_comparable_billing_mode",
        "missing_recommended_price",
        "unit_mismatch",
        "stale_or_disputed_price",
    )


def test_request_requires_explicit_baseline_and_refuses_baseline_mode() -> None:
    with pytest.raises(ValidationError):
        SavingsReceiptRequest(
            volume=SavingsReceiptVolume(input_tokens=1000, output_tokens=500, period="per_call"),
        )
    with pytest.raises(ValidationError):
        SavingsReceiptRequest(
            baseline_offering_id="prov-b/lab/base/global/standard",
            baseline_mode="runner_up",  # type: ignore[call-arg]
            volume=SavingsReceiptVolume(input_tokens=1000, output_tokens=500, period="per_call"),
        )
    with pytest.raises(ValidationError):
        SavingsReceiptRequest(
            baseline_offering_id="   ",
            volume=SavingsReceiptVolume(input_tokens=1000, output_tokens=500, period="per_call"),
        )


def test_volume_validation_rejects_booleans_negatives_overflow_and_per_call_max() -> None:
    with pytest.raises(ValidationError):
        SavingsReceiptVolume(input_tokens=True, output_tokens=0, period="per_call")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SavingsReceiptVolume(input_tokens=-1, output_tokens=0, period="per_call")
    with pytest.raises(ValidationError):
        SavingsReceiptVolume(input_tokens=MAX_VOLUME_TOKENS + 1, output_tokens=0, period="per_call")
    with pytest.raises(ValidationError):
        SavingsReceiptVolume(input_tokens=100, output_tokens=100, period="per_call", extra_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        SavingsReceiptVolume(
            input_tokens=1000,
            output_tokens=500,
            period="per_call",
            max_call_input_tokens=2000,
        )
    # Valid on monthly:
    req = _receipt_request(period="monthly", max_call_input_tokens=32_000)
    assert req.volume is not None and req.volume.max_call_input_tokens == 32_000


# ── §7.7 Exact Decimal math, ROUND_HALF_EVEN, canonical rates, display ──────


def test_exact_decimal_math_round_half_even_and_canonical_rates() -> None:
    # 0.0000015 -> rounds half-to-even to 0.000002; 0.0000025 -> rounds half-to-even to 0.000002
    rec_even, base_even, sav_even, pct_even, _ = compute_exact_costs(
        billing_mode="standard",
        input_tokens=1,
        output_tokens=0,
        cached_input_tokens=0,
        recommended_rates={
            "offering.price.input": Decimal("1.5"),
            "offering.price.output": Decimal("0"),
        },
        baseline_rates={
            "offering.price.input": Decimal("2.5"),
            "offering.price.output": Decimal("0"),
        },
    )
    assert rec_even == "0.000002"
    assert base_even == "0.000002"
    # Savings is computed from unrounded base_exact - rec_exact = 0.0000010 -> "0.000001"
    assert sav_even == "0.000001"
    assert pct_even == "40.00"

    # Non-zero savings and exact formula
    rec_s, base_s, sav_s, pct_s, formulas = compute_exact_costs(
        billing_mode="standard",
        input_tokens=100_000_000,
        output_tokens=20_000_000,
        cached_input_tokens=0,
        recommended_rates={
            "offering.price.input": Decimal("0.5"),
            "offering.price.output": Decimal("1.5"),
        },
        baseline_rates={
            "offering.price.input": Decimal("3"),
            "offering.price.output": Decimal("15"),
        },
    )
    assert rec_s == "80.000000"
    assert base_s == "600.000000"
    assert sav_s == "520.000000"
    assert pct_s == "86.67"
    assert "600.000000 - 80.000000 = 520.000000 USD (86.67%)" == formulas["savings"]

    # Zero baseline cost -> savings_percent is None (never div-by-zero)
    rec_z, base_z, sav_z, pct_z, _ = compute_exact_costs(
        billing_mode="standard",
        input_tokens=1_000_000,
        output_tokens=0,
        cached_input_tokens=0,
        recommended_rates={
            "offering.price.input": Decimal("1"),
            "offering.price.output": Decimal("0"),
        },
        baseline_rates={
            "offering.price.input": Decimal("0"),
            "offering.price.output": Decimal("0"),
        },
    )
    assert base_z == "0.000000"
    assert sav_z == "-1.000000"
    assert pct_z is None

    # Canonical rate strings: fixed-point >= 2 dp, no scientific notation
    assert format_rate_decimal(Decimal("3")) == "3.00"
    assert format_rate_decimal(Decimal("1.2")) == "1.20"
    assert format_rate_decimal(Decimal("0.075")) == "0.075"
    assert format_rate_decimal(Decimal("0.0005")) == "0.0005"
    assert format_rate_decimal(Decimal("0")) == "0.00"

    # CLI display formatting: $0.01 for >= $1.00, 4-6 dp for sub-dollar
    assert format_display_usd("520.000000") == "$520.00"
    assert format_display_usd("-520.000000") == "-$520.00"
    assert format_display_usd("0.004200") == "$0.0042"
    assert format_display_usd("0.000015") == "$0.000015"
    assert format_display_usd("0.000000") == "$0.00"


def test_available_receipt_standard_cached_and_batch_modes() -> None:
    snap, _ = _build_receipt_snapshot()
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    assert decision.status == "answered"
    assert decision.answer is not None and decision.answer.kind == "separated"
    assert decision.bands is not None
    assert decision.bands.best[0].offering.provider == "prov-a"

    # Standard without cache
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["receipt_version"] == "1.0"
    assert rec["status"] == "available"
    assert rec["unavailable_reason"] is None
    assert rec["billing_mode"] == "standard"
    assert rec["period"] == "monthly"
    assert rec["currency"] == "USD"
    assert rec["recommended_cost_usd"] == "80.000000"
    assert rec["baseline_cost_usd"] == "600.000000"
    assert rec["savings_usd"] == "520.000000"
    assert rec["savings_percent"] == "86.67"
    assert rec["baseline"]["source"] == "caller_named"
    assert rec["baseline"]["offering_id"] == "prov-b/lab/base/global/standard"
    assert rec["price_as_of"] == "2026-10-01"
    assert rec["warnings"] == []
    rec_rates = _rates_by_facet(rec, "recommended")
    base_rates = _rates_by_facet(rec, "baseline")
    assert rec_rates["offering.price.input"]["value_usd_per_1m_tokens"] == "0.50"
    assert rec_rates["offering.price.output"]["value_usd_per_1m_tokens"] == "1.50"
    assert "offering.price.cached_input" not in rec_rates
    assert rec_rates["offering.price.input"]["verified_at"] == "2026-10-01"
    assert base_rates["offering.price.input"]["verified_at"] == "2026-10-05"

    # Standard WITH cached_input_tokens -> adds cache_write_fees_excluded warning
    rec_cached = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(cached_input_tokens=40_000_000),
        decision_date=date(2026, 10, 15),
    )
    assert rec_cached["status"] == "available"
    assert WARNING_CACHE_WRITE_FEES_EXCLUDED in rec_cached["warnings"]
    assert _rates_by_facet(rec_cached, "recommended")["offering.price.cached_input"]["value_usd_per_1m_tokens"] == "0.05"
    assert _rates_by_facet(rec_cached, "baseline")["offering.price.cached_input"]["value_usd_per_1m_tokens"] == "0.30"
    assert rec_cached["recommended_cost_usd"] == "82.000000"
    assert rec_cached["baseline_cost_usd"] == "612.000000"
    assert rec_cached["savings_usd"] == "530.000000"

    # Batch without cache -> uses batch rates
    rec_batch = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(batch=True),
        decision_date=date(2026, 10, 15),
    )
    assert rec_batch["status"] == "available"
    assert rec_batch["billing_mode"] == "batch"
    assert rec_batch["recommended_cost_usd"] == "40.000000"
    assert rec_batch["baseline_cost_usd"] == "300.000000"
    assert rec_batch["savings_usd"] == "260.000000"

    # Batch WITH cached_input_tokens > 0 -> fail closed non_comparable_billing_mode
    rec_batch_cache = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(batch=True, cached_input_tokens=1_000),
        decision_date=date(2026, 10, 15),
    )
    assert rec_batch_cache["status"] == "unavailable"
    assert rec_batch_cache["unavailable_reason"] == "non_comparable_billing_mode"


def test_negative_savings_are_reported_honestly_and_never_clamped() -> None:
    snap, _ = _build_receipt_snapshot(rec_price=(5.0, 20.0), base_price=(1.0, 2.0))
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["status"] == "available"
    assert rec["recommended_cost_usd"] == "900.000000"
    assert rec["baseline_cost_usd"] == "140.000000"
    assert rec["savings_usd"] == "-760.000000"
    assert rec["savings_percent"] == "-542.86"
    rendered = render_receipt_text(rec)
    assert "Higher list-price cost than baseline" in rendered
    assert "$760.00" in rendered


# ── §7.4 Freshness 45-day cutoff & dated schedules ──────────────────────────


def test_freshness_45_day_boundary_and_dated_schedule() -> None:
    snap, _ = _build_receipt_snapshot(rec_day="2026-10-01", base_day="2026-10-05")
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)

    # Exactly 45 days after 2026-10-01 is 2026-11-15 -> passes
    ok = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 11, 15)
    )
    assert ok["status"] == "available"
    assert ok["price_as_of"] == "2026-10-01"

    # 46 days after 2026-10-01 is 2026-11-16 -> fails closed
    stale = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 11, 16)
    )
    assert stale["status"] == "unavailable"
    assert stale["unavailable_reason"] == "stale_or_disputed_price"

    # Dated schedule boundaries (inclusive, anchored around today so snapshot.require_current passes)
    today = date.today()
    eff_from = (today - timedelta(days=10)).isoformat()
    eff_until_day = today + timedelta(days=5)
    eff_until = eff_until_day.isoformat()
    snap_sched, _ = _build_receipt_snapshot(
        as_of=today,
        rec_day=(today - timedelta(days=5)).isoformat(),
        base_day=(today - timedelta(days=5)).isoformat(),
        rec_extra={"effective_from": eff_from, "effective_until": eff_until},
    )
    dec_sched = engine_decide(Spec.model_validate(_base_spec_payload()), snap_sched)
    assert (
        compute_savings_receipt(
            dec_sched, snap_sched, _receipt_request(), decision_date=eff_until_day
        )["status"]
        == "available"
    )
    expired = compute_savings_receipt(
        dec_sched,
        snap_sched,
        _receipt_request(),
        decision_date=eff_until_day + timedelta(days=1),
    )
    assert expired["status"] == "unavailable"
    assert expired["unavailable_reason"] == "stale_or_disputed_price"


# ── §7.5 Cite-only, held, disputed, same-family verification refusals ───────


@pytest.mark.parametrize(
    "kwargs,expected_reason",
    [
        ({"held": True}, "stale_or_disputed_price"),
        ({"disputed": True}, "stale_or_disputed_price"),
        ({"same_family": True}, "stale_or_disputed_price"),  # mapped via snapshot.held_back
        ({"outcome": "mismatch"}, "stale_or_disputed_price"),  # mapped via snapshot.held_back
        ({"same_agent": True}, "stale_or_disputed_price"),
    ],
)
def test_unverified_held_disputed_or_weak_verification_fails_closed(
    kwargs: dict[str, Any], expected_reason: str
) -> None:
    snap, _ = _build_receipt_snapshot(rec_extra=kwargs)
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["status"] == "unavailable"
    assert rec["unavailable_reason"] == expected_reason


def test_future_verified_at_negative_age_fails_closed() -> None:
    snap, _ = _build_receipt_snapshot(rec_day="2026-10-20", base_day="2026-10-05")
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["status"] == "unavailable"
    assert rec["unavailable_reason"] == "stale_or_disputed_price"
    assert "after decision_date" in (rec["unavailable_detail"] or "")


def test_same_family_verification_in_record_defense_in_depth() -> None:
    snap, _ = _build_receipt_snapshot()
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    fv = snap.fact("prov-a/lab/rec/global/standard", "offering.price.input")
    assert fv.record_id is not None
    raw_rec = dict(snap.record(fv.record_id))
    bad_ver = dict(raw_rec["verification"])
    bad_ver["verifier"] = {**bad_ver["verifier"], "model_family": bad_ver["collector"]["model_family"]}
    raw_rec["verification"] = bad_ver
    snap._records[fv.record_id] = raw_rec  # type: ignore[attr-defined]
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["status"] == "unavailable"
    assert rec["unavailable_reason"] == "stale_or_disputed_price"


def test_cite_only_price_fails_closed_in_v1() -> None:
    snap, _ = _build_receipt_snapshot()
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    fv = snap.fact("prov-a/lab/rec/global/standard", "offering.price.input")
    assert fv.record_id is not None
    object.__setattr__(snap, "_cited_fact_records", frozenset({fv.record_id}))
    rec = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert rec["status"] == "unavailable"
    assert rec["unavailable_reason"] == "stale_or_disputed_price"
    assert "cite-only" in (rec["unavailable_detail"] or "")


# ── §7.6 Prompt-length price bands ──────────────────────────────────────────


def test_prompt_length_price_band_fail_closed_and_monthly_warning() -> None:
    snap, _ = _build_receipt_snapshot(
        rec_per_facet={
            "offering.price.input": {"qualifiers": {"prompt_band": "<= 128k tokens"}},
        }
    )
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)

    # per_call within 128k ceiling -> available, no lowest_prompt_band_rate warning
    ok_per_call = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(
            period="per_call",
            input_tokens=100_000,
            cached_input_tokens=28_000,
            output_tokens=2_000,
        ),
        decision_date=date(2026, 10, 15),
    )
    assert ok_per_call["status"] == "available"
    assert WARNING_LOWEST_PROMPT_BAND_RATE not in ok_per_call["warnings"]

    # per_call exceeding 128k ceiling (input + cached = 128,001) -> fail closed
    over_per_call = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(
            period="per_call",
            input_tokens=100_000,
            cached_input_tokens=28_001,
            output_tokens=2_000,
        ),
        decision_date=date(2026, 10, 15),
    )
    assert over_per_call["status"] == "unavailable"
    assert over_per_call["unavailable_reason"] == "non_comparable_billing_mode"

    # monthly with max_call_input_tokens exceeding ceiling -> fail closed
    over_monthly = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(period="monthly", max_call_input_tokens=200_000),
        decision_date=date(2026, 10, 15),
    )
    assert over_monthly["status"] == "unavailable"
    assert over_monthly["unavailable_reason"] == "non_comparable_billing_mode"

    # monthly with max_call_input_tokens within ceiling -> available, no warning
    ok_monthly_bounded = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(period="monthly", max_call_input_tokens=64_000),
        decision_date=date(2026, 10, 15),
    )
    assert ok_monthly_bounded["status"] == "available"
    assert WARNING_LOWEST_PROMPT_BAND_RATE not in ok_monthly_bounded["warnings"]

    # monthly omitting max_call_input_tokens -> available WITH mandatory warning
    warn_monthly = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(period="monthly"),
        decision_date=date(2026, 10, 15),
    )
    assert warn_monthly["status"] == "available"
    assert WARNING_LOWEST_PROMPT_BAND_RATE in warn_monthly["warnings"]


def test_prompt_band_precedence_and_non_token_phrase_guard() -> None:
    # (a) Band ceiling exceeded on baseline + missing recommended price -> non_comparable_billing_mode (Priority 5 beats Priority 6)
    snap_missing_rec, _ = _build_receipt_snapshot(
        rec_price=("not_offered", 1.5),
        base_per_facet={
            "offering.price.input": {"qualifiers": {"prompt_band": "<= 128k tokens"}},
        },
    )
    dec_a = engine_decide(Spec.model_validate(_base_spec_payload()), snap_missing_rec)
    res_a = compute_savings_receipt(
        dec_a,
        snap_missing_rec,
        _receipt_request(period="per_call", input_tokens=200_000, output_tokens=1_000),
        decision_date=date(2026, 10, 15),
    )
    assert res_a["status"] == "unavailable"
    assert res_a["unavailable_reason"] == "non_comparable_billing_mode"

    # (b) Band ceiling exceeded on recommended + unit mismatch on baseline -> non_comparable_billing_mode (Priority 5 beats Priority 8)
    snap_unit_base, _ = _build_receipt_snapshot(
        rec_per_facet={
            "offering.price.input": {"qualifiers": {"prompt_band": "<= 128,000 tokens"}},
        },
        base_per_facet={
            "offering.price.input": {"unit": "usd_per_1k_tokens"},
        },
    )
    dec_b = engine_decide(Spec.model_validate(_base_spec_payload()), snap_unit_base)
    res_b = compute_savings_receipt(
        dec_b,
        snap_unit_base,
        _receipt_request(period="monthly", max_call_input_tokens=200_000),
        decision_date=date(2026, 10, 15),
    )
    assert res_b["status"] == "unavailable"
    assert res_b["unavailable_reason"] == "non_comparable_billing_mode"

    # (c) Non-token phrase like "up to 5 minutes" must NEVER parse as 5M tokens
    snap_minutes, _ = _build_receipt_snapshot(
        rec_per_facet={
            "offering.price.input": {"qualifiers": {"prompt_band": "up to 5 minutes"}},
        },
    )
    dec_c = engine_decide(Spec.model_validate(_base_spec_payload()), snap_minutes)
    res_c = compute_savings_receipt(
        dec_c,
        snap_minutes,
        _receipt_request(period="per_call", input_tokens=6_000_000, output_tokens=1_000),
        decision_date=date(2026, 10, 15),
    )
    assert res_c["status"] == "available"
    assert WARNING_LOWEST_PROMPT_BAND_RATE in res_c["warnings"]


# ── All 8 unavailable_reason codes & precedence order ───────────────────────


def test_all_unavailable_reasons_and_precedence() -> None:
    snap, _ = _build_receipt_snapshot(include_subscription=True)
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)

    # 1. missing_volume (beats even baseline_is_recommended)
    req_no_vol = SavingsReceiptRequest.model_construct(
        baseline_offering_id="prov-a/lab/rec/global/standard",
        volume=None,
        batch=False,
    )
    r1 = compute_savings_receipt(decision, snap, req_no_vol, decision_date=date(2026, 10, 15))
    assert r1["status"] == "unavailable" and r1["unavailable_reason"] == "missing_volume"

    req_zero_vol = _receipt_request(input_tokens=0, output_tokens=0, cached_input_tokens=0)
    r1b = compute_savings_receipt(decision, snap, req_zero_vol, decision_date=date(2026, 10, 15))
    assert r1b["status"] == "unavailable" and r1b["unavailable_reason"] == "missing_volume"

    # 2. no_single_recommendation (tied)
    snap_tied, _ = _build_receipt_snapshot(rec_score=70.0, base_score=70.0)
    dec_tied = engine_decide(Spec.model_validate(_base_spec_payload()), snap_tied)
    assert dec_tied.answer is not None and dec_tied.answer.kind == "tied"
    r2 = compute_savings_receipt(dec_tied, snap_tied, _receipt_request(), decision_date=date(2026, 10, 15))
    assert r2["status"] == "unavailable" and r2["unavailable_reason"] == "no_single_recommendation"

    # 3. baseline_is_recommended
    r3 = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(baseline="prov-a/lab/rec/global/standard"),
        decision_date=date(2026, 10, 15),
    )
    assert r3["status"] == "unavailable" and r3["unavailable_reason"] == "baseline_is_recommended"

    # 4. missing_baseline_price (non-existent offering ID)
    r4 = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(baseline="prov-missing/lab/nope/global/standard"),
        decision_date=date(2026, 10, 15),
    )
    assert r4["status"] == "unavailable" and r4["unavailable_reason"] == "missing_baseline_price"

    # 5. non_comparable_billing_mode (subscription plan & bare self-hosted model row)
    r5a = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(baseline="prov-sub/subscription/pro"),
        decision_date=date(2026, 10, 15),
    )
    assert r5a["status"] == "unavailable" and r5a["unavailable_reason"] == "non_comparable_billing_mode"

    r5b = compute_savings_receipt(
        decision,
        snap,
        _receipt_request(baseline="lab/selfhost"),
        decision_date=date(2026, 10, 15),
    )
    assert r5b["status"] == "unavailable" and r5b["unavailable_reason"] == "non_comparable_billing_mode"

    # 6. missing_recommended_price (batch not_offered on recommended)
    snap_no_batch, _ = _build_receipt_snapshot(rec_batch=("not_offered", "not_offered"))
    dec_no_batch = engine_decide(Spec.model_validate(_base_spec_payload()), snap_no_batch)
    r6 = compute_savings_receipt(
        dec_no_batch,
        snap_no_batch,
        _receipt_request(batch=True),
        decision_date=date(2026, 10, 15),
    )
    assert r6["status"] == "unavailable" and r6["unavailable_reason"] == "missing_recommended_price"

    # 7. unit_mismatch
    snap_unit, _ = _build_receipt_snapshot(
        rec_per_facet={"offering.price.input": {"unit": "usd_per_1k_tokens"}}
    )
    dec_unit = engine_decide(Spec.model_validate(_base_spec_payload()), snap_unit)
    r7 = compute_savings_receipt(
        dec_unit, snap_unit, _receipt_request(), decision_date=date(2026, 10, 15)
    )
    assert r7["status"] == "unavailable" and r7["unavailable_reason"] == "unit_mismatch"


# ── Zero ranking side-effects & Worker flag-off / flag-on integration ───────


def test_zero_ranking_side_effects_and_complete_3_0_preserved() -> None:
    svc = _load_decide_service()
    snap, _ = _build_receipt_snapshot()
    base_payload = _base_spec_payload()
    with_receipt_payload = {
        **base_payload,
        "savings_receipt": {
            "baseline_offering_id": "prov-b/lab/base/global/standard",
            "volume": {
                "input_tokens": 100_000_000,
                "output_tokens": 20_000_000,
                "period": "monthly",
            },
            "batch": False,
        },
    }

    # Flag OFF -> request WITHOUT savings_receipt is 200; request WITH savings_receipt fails closed 400 invalid_spec
    s_base, b_base = svc.decide(base_payload, snap, savings_receipt_enabled=False)
    s_off, b_off = svc.decide(with_receipt_payload, snap, savings_receipt_enabled=False)
    assert s_base == 200
    assert s_off == 400
    assert b_off["error"]["code"] == "invalid_spec"
    assert "savings_receipt" not in b_base
    assert "attestation" not in b_base

    # Flag ON -> Decision stays 3.0 (NOT BoundedDecision), base decision fields identical
    s_on, b_on = svc.decide(
        with_receipt_payload,
        snap,
        savings_receipt_enabled=True,
        decision_date=date(2026, 10, 15),
        issued_at=datetime(2026, 10, 15, 12, 0, 0, tzinfo=UTC),
        service_commit="abc1234",
    )
    assert s_on == 200
    assert b_on["contract_version"] == b_base["contract_version"] == "3.0"
    assert b_on["spec_hash"] == b_base["spec_hash"]
    assert b_on["decision_id"] == b_base["decision_id"]
    assert b_on["status"] == b_base["status"]
    assert b_on["answer"] == b_base["answer"]
    assert b_on["results"] == b_base["results"]
    assert b_on["savings_receipt"]["status"] == "available"
    assert b_on["attestation"]["savings_receipt"] == b_on["savings_receipt"]
    stripped = {k: v for k, v in b_on.items() if k not in ("attestation", "savings_receipt")}
    assert stripped == b_base

    # Flag-on complete 3.0 and bounded 2.0 responses validate strictly against decision-contract.schema.json
    import jsonschema

    schema_doc = json.loads((REPO_ROOT / "docs" / "decision-contract.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(
        {"$defs": schema_doc["$defs"], "$ref": "#/$defs/Decision"}
    )
    validator.validate(b_on)

    s_bnd, b_bnd = svc.decide(
        {**with_receipt_payload, "fields": ["model_rank", "estimates"]},
        snap,
        savings_receipt_enabled=True,
        decision_date=date(2026, 10, 15),
        issued_at=datetime(2026, 10, 15, 12, 0, 0, tzinfo=UTC),
        service_commit="abc1234",
    )
    assert s_bnd == 200
    bounded_validator = jsonschema.Draft202012Validator(
        {"$defs": schema_doc["$defs"], "$ref": "#/$defs/BoundedDecision"}
    )
    bounded_validator.validate(b_bnd)


def test_decision_link_excludes_savings_receipt_as_private_input() -> None:
    if str(WORKER_SRC) not in sys.path:
        sys.path.insert(0, str(WORKER_SRC))
    import decision_link

    assert "savings_receipt" in decision_link.PRIVATE_INPUTS
    snap, _ = _build_receipt_snapshot()
    env = _entry_env(
        DECISION_LINK_ENABLED="true",
        DECISION_LINK_HMAC_KEY="k" * 40,
        VISIT_GATE_ENABLED="true",
        VISIT_TOKEN_HMAC_KEY="v" * 40,
        TURNSTILE_SECRET="t-secret",
        HUMAN_GATE=object(),
        BUILD_COMMIT="abc1234",
    )
    body = {"representation": "bounded", "decision_id": "dec_123"}
    inputs = {
        **_base_spec_payload(),
        "fields": ["model_rank"],
        "savings_receipt": {
            "baseline_offering_id": "prov-b/lab/base/global/standard",
            "volume": {"input_tokens": 1000, "output_tokens": 500, "period": "per_call"},
        },
    }
    decision_link.attach(body, inputs, snap, env)
    assert "decision_url" not in body


def test_bounded_budget_refusal_never_strips_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import decision.bounded as bounded_mod

    svc = _load_decide_service()
    snap, _ = _build_receipt_snapshot()
    base_bounded_payload = {
        **_base_spec_payload(),
        "fields": ["model_rank", "estimates"],
    }
    s_ok, b_ok = svc.decide(base_bounded_payload, snap, savings_receipt_enabled=False)
    assert s_ok == 200
    base_size = bounded_mod.compact_bytes(b_ok)
    # Set budget large enough for the bounded projection itself, but too small for receipt + attestation
    monkeypatch.setattr(bounded_mod, "RESPONSE_BYTES", base_size + 256)
    payload = {
        **base_bounded_payload,
        "savings_receipt": {
            "baseline_offering_id": "prov-b/lab/base/global/standard",
            "volume": {
                "input_tokens": 100_000_000,
                "output_tokens": 20_000_000,
                "period": "monthly",
            },
            "batch": False,
        },
    }
    status, body = svc.decide(
        payload,
        snap,
        savings_receipt_enabled=True,
        decision_date=date(2026, 10, 15),
        issued_at=datetime(2026, 10, 15, 12, 0, 0, tzinfo=UTC),
    )
    assert status == 400
    assert body["error"]["code"] == "invalid_spec"
    issues = body["error"].get("issues") or []
    assert any(
        "savings_receipt" in str(item.get("path", ""))
        or "savings_receipt" in str(item.get("message", ""))
        for item in issues
    ), issues


def test_worker_http_flag_off_keyed_gating_and_signed_live_response(
    entry,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import access_config
    import access_keys

    today = date.today()
    snap, _ = _build_receipt_snapshot(
        as_of=today, rec_day=today.isoformat(), base_day=today.isoformat()
    )

    class _StubHolder:
        def __init__(self, snapshot):
            self.snapshot = snapshot

        async def current(self, _key, **_kwargs):
            return self.snapshot

        def headers(self):
            return {}

    holder = _StubHolder(snap)
    monkeypatch.setattr(entry, "_decision_holder", lambda _origin: holder)

    req_body = {
        **_base_spec_payload(),
        "savings_receipt": {
            "baseline_offering_id": "prov-b/lab/base/global/standard",
            "volume": {
                "input_tokens": 100_000_000,
                "output_tokens": 20_000_000,
                "period": "monthly",
            },
            "batch": False,
        },
    }

    async def _register_key(env) -> str:
        policy = access_config.load_policy(env)
        secret, _rec = await access_keys.issue(
            env.ACCESS,
            tier="free",
            owner="acct-test",
            now=datetime.now(UTC),
            policy=policy,
        )
        return secret

    snap_key_kw = {entry.SNAPSHOT_KEY_VAR: SNAPSHOT_KEY.decode()}

    # 1. Flag ON + unkeyed request with savings_receipt -> 401 (keyed /v1/decide only)
    env_unkeyed = _entry_env(
        ACCESS_ENFORCED="true",
        X402_ENABLED="false",
        SAVINGS_RECEIPT_ENABLED="true",
        MODELSPEC_ATTESTATION_ED25519_KEY=TEST_SEED_B64,
        **snap_key_kw,
    )
    worker = entry.Default()
    worker.env = env_unkeyed
    resp_unkeyed = asyncio.run(
        worker.fetch(
            _Req(
                "/v1/decide",
                req_body,
                headers={"CF-Connecting-IP": "203.0.113.8"},
            )
        )
    )
    assert resp_unkeyed.status == 401

    # 2. Flag OFF -> unkeyed request with savings_receipt fails closed 400 (does NOT force 401 when ACCESS_ENFORCED=false)
    env_off_anon = _entry_env(
        ACCESS_ENFORCED="false",
        X402_ENABLED="false",
        SAVINGS_RECEIPT_ENABLED="false",
        **snap_key_kw,
    )
    worker.env = env_off_anon
    r_off_anon = asyncio.run(
        worker.fetch(_Req("/v1/decide", req_body, headers={"CF-Connecting-IP": "203.0.113.8"}))
    )
    assert r_off_anon.status == 400
    assert json.loads(r_off_anon.body)["error"]["code"] == "invalid_spec"

    # 2b. Flag OFF + valid key -> plain request 200, request with savings_receipt 400 invalid_spec
    env_off = _entry_env(
        ACCESS_ENFORCED="true",
        X402_ENABLED="false",
        SAVINGS_RECEIPT_ENABLED="false",
        **snap_key_kw,
    )
    live_key_off = asyncio.run(_register_key(env_off))
    worker.env = env_off
    auth_headers_off = {
        "CF-Connecting-IP": "203.0.113.8",
        "Authorization": f"Bearer {live_key_off}",
    }
    r_plain = asyncio.run(
        worker.fetch(_Req("/v1/decide", _base_spec_payload(), headers=auth_headers_off))
    )
    r_with = asyncio.run(
        worker.fetch(_Req("/v1/decide", req_body, headers=auth_headers_off))
    )
    assert r_plain.status == 200, r_plain.body
    assert "savings_receipt" not in json.loads(r_plain.body)
    assert "attestation" not in json.loads(r_plain.body)
    assert r_with.status == 400, r_with.body
    assert json.loads(r_with.body)["error"]["code"] == "invalid_spec"

    # 3. Flag ON + missing/malformed signing key on live snapshot -> fail closed 503 attestation_unavailable
    for bad_key_overrides in (
        {},
        {"MODELSPEC_ATTESTATION_ED25519_KEY": "not-valid-base64!!!"},
    ):
        env_bad_key = _entry_env(
            ACCESS_ENFORCED="true",
            X402_ENABLED="false",
            SAVINGS_RECEIPT_ENABLED="true",
            **bad_key_overrides,
            **snap_key_kw,
        )
        lk = asyncio.run(_register_key(env_bad_key))
        worker.env = env_bad_key
        r_fail = asyncio.run(
            worker.fetch(
                _Req(
                    "/v1/decide",
                    req_body,
                    headers={"CF-Connecting-IP": "203.0.113.8", "Authorization": f"Bearer {lk}"},
                )
            )
        )
        assert r_fail.status == 503, r_fail.body
        assert json.loads(r_fail.body)["error"]["code"] == "attestation_unavailable"

    # 4. Flag ON + valid key + Ed25519 signing key -> 200 with signed attestation + mirrored receipt
    env_on = _entry_env(
        ACCESS_ENFORCED="true",
        X402_ENABLED="false",
        SAVINGS_RECEIPT_ENABLED="true",
        MODELSPEC_ATTESTATION_ED25519_KEY=TEST_SEED_B64,
        MODELSPEC_ATTESTATION_KEY_ID="test-att-2026",
        **snap_key_kw,
    )
    live_key_on = asyncio.run(_register_key(env_on))
    worker.env = env_on
    auth_headers_on = {
        "CF-Connecting-IP": "203.0.113.8",
        "Authorization": f"Bearer {live_key_on}",
    }
    r_signed = asyncio.run(
        worker.fetch(_Req("/v1/decide", req_body, headers=auth_headers_on))
    )
    assert r_signed.status == 200, r_signed.body
    parsed = json.loads(r_signed.body)
    assert parsed["savings_receipt"]["status"] == "available"
    assert parsed["attestation"]["signature"]["alg"] == "ed25519"
    assert parsed["attestation"]["signature"]["key_id"] == "test-att-2026"
    assert parsed["attestation"]["savings_receipt"] == parsed["savings_receipt"]

    # Offline verification passes with zero network
    result = verify_attestation(
        parsed,
        public_keys={"test-att-2026": TEST_PUB_BYTES},
    )
    assert result.ok, result.errors

    # 4. Sandbox (`test_`) key NEVER signs even when flag is ON and live signing key is configured
    snap_unsigned, _ = _build_receipt_snapshot(
        as_of=today, rec_day=today.isoformat(), base_day=today.isoformat(), signed=False
    )
    monkeypatch.setattr(entry.access_sandbox, "decision_snapshot", lambda: snap_unsigned)
    r_sandbox = asyncio.run(
        worker.fetch(
            _Req(
                "/v1/decide",
                req_body,
                headers={
                    "CF-Connecting-IP": "203.0.113.8",
                    "Authorization": "Bearer test_sandbox_key_012345",
                },
            )
        )
    )
    assert r_sandbox.status == 200, r_sandbox.body
    sandbox_parsed = json.loads(r_sandbox.body)
    assert sandbox_parsed["attestation"]["snapshot_signature_verified"] is False
    assert "signature" not in sandbox_parsed["attestation"]
