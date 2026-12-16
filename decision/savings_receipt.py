"""Deterministic savings receipts for ``POST /v1/decide`` (MODEL-695, REV-10).

Computes verifiable list-price cost comparisons between a single separated
recommended offering and a caller-named baseline offering using exact base-10
``Decimal`` arithmetic, dated two-key verified ``offering.price.*`` facts, and
strict fail-closed semantics.

Pure Python (stdlib + Pydantic + vendored ``decision`` modules), safe for the
Cloudflare Python Worker bundle with zero external dependencies.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from typing import Any, Literal
from urllib.parse import urlsplit

from decision.contract import (
    Decision,
    OfferingRef,
    SavingsReceiptRequest,
    SavingsReceiptVolume,
)
from decision.fact_state import has_value
from decision.model import independent_families
from decision.registry import facet as registry_facet
from decision.snapshot_loader import NOT_OFFERED

#: Independent contract version for savings receipts (MODEL-59).
RECEIPT_VERSION = "1.0"
#: Dedicated price freshness ceiling in days, decoupled from display staleness.
RECEIPT_MAX_PRICE_AGE_DAYS = 45
#: Supported currency (no FX conversion).
CURRENCY = "USD"
#: Required facet unit for all per-token receipt rates.
PRICE_UNIT = "usd_per_1m_tokens"

_ONE_MILLION = Decimal(1_000_000)
_USD_QUANT = Decimal("0.000001")
_PCT_QUANT = Decimal("0.01")
_ZERO_USD = Decimal("0.000000")
_ZERO_PCT = Decimal("0.00")

#: Closed enums in ``receipt_version: "1.0"`` (owner-approved §7.3).
RECEIPT_STATUSES = ("available", "unavailable")
BILLING_MODES = ("standard", "batch")
RECEIPT_PERIODS = ("per_call", "monthly")
BASELINE_SOURCES = ("caller_named", "runner_up")
UNAVAILABLE_REASONS = (
    "missing_volume",
    "no_single_recommendation",
    "baseline_is_recommended",
    "missing_baseline_price",
    "non_comparable_billing_mode",
    "missing_recommended_price",
    "unit_mismatch",
    "stale_or_disputed_price",
)

ReceiptStatus = Literal["available", "unavailable"]
BillingMode = Literal["standard", "batch"]
ReceiptPeriod = Literal["per_call", "monthly"]
BaselineSource = Literal["caller_named", "runner_up"]
UnavailableReason = Literal[
    "missing_volume",
    "no_single_recommendation",
    "baseline_is_recommended",
    "missing_baseline_price",
    "non_comparable_billing_mode",
    "missing_recommended_price",
    "unit_mismatch",
    "stale_or_disputed_price",
]

WARNING_CACHE_WRITE_FEES_EXCLUDED = "cache_write_fees_excluded"
WARNING_LOWEST_PROMPT_BAND_RATE = "lowest_prompt_band_rate"

_SUBSCRIPTION_FACETS = (
    "offering.subscription.price",
    "offering.subscription.price_cny",
    "offering.plan.price_monthly",
)
_EXPLICIT_BAND_KEYS = (
    "max_input_tokens",
    "prompt_tokens_max",
    "prompt_band_max_tokens",
    "input_tokens_max",
    "max_prompt_tokens",
)
_TEXT_BAND_KEYS = (
    "prompt_band",
    "band",
    "prompt_length",
    "prompt_length_band",
    "input_band",
    "tier_band",
)
_BAND_CEILING_RE = re.compile(
    r"(?:<=|≤|up\s+to)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(?:([kKmM])\b(?:\s*(?:input\s+)?tokens?\b)?|\s+(?:input\s+)?tokens?\b)",
    re.IGNORECASE,
)
_RECEIPT_DECIMAL_PREC = 50


# ── canonical decimal formatting ────────────────────────────────────────────


def decimal_from_raw(raw_value: int | float | Decimal | str) -> Decimal:
    """Convert raw numeric values via ``str()`` — never ``Decimal(raw_float)``."""
    if isinstance(raw_value, bool):
        raise ValueError("boolean value is not a numeric rate")
    if isinstance(raw_value, Decimal):
        d = raw_value
    elif isinstance(raw_value, int):
        d = Decimal(raw_value)
    elif isinstance(raw_value, float):
        if not math.isfinite(raw_value):
            raise ValueError("non-finite numeric rate")
        d = Decimal(str(raw_value))
    elif isinstance(raw_value, str):
        try:
            d = Decimal(raw_value)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal rate: {raw_value!r}") from exc
    else:
        raise ValueError(f"unsupported numeric rate type: {type(raw_value).__name__}")
    if not d.is_finite() or d < 0:
        raise ValueError("rate must be finite and non-negative")
    return d


def format_rate_decimal(raw_value: int | float | Decimal | str) -> str:
    """Canonical fixed-point rate string with >= 2 fractional digits, no sci notation.

    Examples: ``1.2`` -> ``"1.20"``, ``3`` -> ``"3.00"``, ``0.75`` -> ``"0.75"``,
    ``0.075`` -> ``"0.075"``, ``0.0005`` -> ``"0.0005"``.
    """
    d = decimal_from_raw(raw_value)
    if d == 0:
        return "0.00"
    text = format(d.normalize(), "f")
    if "." not in text:
        return f"{text}.00"
    whole, frac = text.split(".", 1)
    if len(frac) < 2:
        return f"{whole}.{frac.ljust(2, '0')}"
    return text


def format_usd_6dp(value: Decimal) -> str:
    """Quantize USD to 6 decimal places using ``ROUND_HALF_EVEN``."""
    quantized = value.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
    if quantized == 0:
        quantized = _ZERO_USD
    return format(quantized, "f")


def format_percent_2dp(value: Decimal) -> str:
    """Quantize savings percentage to 2 decimal places using ``ROUND_HALF_EVEN``."""
    quantized = value.quantize(_PCT_QUANT, rounding=ROUND_HALF_EVEN)
    if quantized == 0:
        quantized = _ZERO_PCT
    return format(quantized, "f")


def format_display_usd(usd_str: str) -> str:
    """Human CLI formatting: ``$0.01`` for ``>= $1.00``, 4-6 dp for sub-dollar."""
    d = Decimal(usd_str)
    sign = "-" if d < 0 else ""
    abs_d = abs(d)
    if abs_d == 0:
        return "$0.00"
    if abs_d >= Decimal("1.00"):
        q = abs_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        return f"{sign}${q:,.2f}"
    q = abs_d.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
    text = format(q, "f")
    whole, frac = text.split(".", 1)
    trimmed = frac.rstrip("0")
    if len(trimmed) < 4:
        trimmed = frac[:4]
    return f"{sign}${whole}.{trimmed}"


# ── internal helpers ────────────────────────────────────────────────────────


def _parse_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if type(value) is date:
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    candidate = text[:10]
    try:
        parsed = date.fromisoformat(candidate)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == candidate else None


def _offering_id_from_ref(ref: OfferingRef) -> str:
    if ref.provider is None:
        return ref.model
    return f"{ref.provider}/{ref.model}/{ref.region}/{ref.tier}"


def _offering_dict(ref: OfferingRef) -> dict[str, Any]:
    return ref.model_dump(mode="json")


def _snapshot_offering_ref(snapshot: Any, cid: str) -> OfferingRef:
    if snapshot.kind(cid) == "model":
        return OfferingRef(model=cid)
    ref_fields: dict[str, Any] = {}
    for key in ("provider", "region", "tier", "api_model_id", "router_slug"):
        fv = snapshot.fact(cid, "offering." + key)
        ref_fields[key] = fv.value if has_value(fv.state) else None
    if not isinstance(ref_fields["region"], str | None):
        from decision.regions import identity_region

        ref_fields["region"] = identity_region(cid)
    return OfferingRef(model=snapshot.model_of(cid), **ref_fields)


def _volume_dict(volume: SavingsReceiptVolume) -> dict[str, Any]:
    out: dict[str, Any] = {
        "input_tokens": volume.input_tokens,
        "output_tokens": volume.output_tokens,
        "cached_input_tokens": volume.cached_input_tokens,
    }
    if volume.max_call_input_tokens is not None:
        out["max_call_input_tokens"] = volume.max_call_input_tokens
    return out


def _extract_prompt_band(qualifiers: Mapping[str, Any] | None) -> tuple[bool, int | None]:
    """Return ``(has_band_qualifier, ceiling_tokens_or_None)``."""
    if not isinstance(qualifiers, Mapping) or not qualifiers:
        return False, None
    for key in _EXPLICIT_BAND_KEYS:
        if key in qualifiers:
            raw = qualifiers[key]
            if type(raw) is int and raw >= 0:
                return True, raw
            return True, None
    for key, raw in qualifiers.items():
        key_l = str(key).lower()
        if key_l in _TEXT_BAND_KEYS or "band" in key_l or "prompt" in key_l:
            if type(raw) is int and raw >= 0:
                return True, raw
            if isinstance(raw, str) and raw.strip():
                match = _BAND_CEILING_RE.search(raw)
                if match:
                    num = Decimal(match.group(1).replace(",", ""))
                    suffix = (match.group(2) or "").lower()
                    mult = Decimal(1_000) if suffix == "k" else Decimal(1_000_000) if suffix == "m" else Decimal(1)
                    return True, int(num * mult)
                return True, None
    return False, None


def _is_subscription_candidate(snapshot: Any, cid: str, subscription_ids: frozenset[str]) -> bool:
    if cid in subscription_ids or "/subscription/" in cid:
        return True
    for facet_id in _SUBSCRIPTION_FACETS:
        fv = snapshot.fact(cid, facet_id)
        if has_value(fv.state):
            return True
    return False


def _required_facets(batch: bool, cached_input_tokens: int) -> tuple[str, ...]:
    if batch:
        return ("offering.price.batch_input", "offering.price.batch_output")
    if cached_input_tokens > 0:
        return ("offering.price.input", "offering.price.output", "offering.price.cached_input")
    return ("offering.price.input", "offering.price.output")


def _facet_unit(facet_id: str, record: Mapping[str, Any] | None) -> str | None:
    if isinstance(record, Mapping) and record.get("unit") is not None:
        return str(record["unit"])
    try:
        return registry_facet(facet_id).unit
    except KeyError:
        return None


def _valid_http_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _check_rate_value(snapshot: Any, cid: str, facet_id: str) -> tuple[Decimal | None, Any, str | None]:
    """Validate that a required price facet is a known, finite, non-negative number."""
    fv = snapshot.fact(cid, facet_id)
    if not has_value(fv.state):
        return None, fv, f"{cid}: {facet_id} is {fv.state}"
    if fv.value == NOT_OFFERED:
        return None, fv, f"{cid}: {facet_id} is not_offered"
    if isinstance(fv.value, bool) or not isinstance(fv.value, int | float) or not math.isfinite(fv.value):
        return None, fv, f"{cid}: {facet_id} is non-numeric or non-finite"
    if fv.value < 0:
        return None, fv, f"{cid}: {facet_id} is negative"
    return decimal_from_raw(fv.value), fv, None


def _load_record_optional(snapshot: Any, rid: str | None) -> Mapping[str, Any] | None:
    if not rid:
        return None
    try:
        rec = snapshot.record(rid)
    except (KeyError, AttributeError):
        return None
    return rec if isinstance(rec, Mapping) else None


def _check_provenance_and_freshness(
    snapshot: Any,
    cid: str,
    facet_id: str,
    fv: Any,
    rate_decimal: Decimal,
    decision_date: date,
    max_price_age_days: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Check two-key verification, dispute/hold state, schedule, freshness, and sources."""
    rid = getattr(fv, "record_id", None)
    if not isinstance(rid, str) or not rid:
        return None, f"{cid}: {facet_id} lacks a retained verification record_id"
    cited_records = getattr(snapshot, "_cited_fact_records", frozenset())
    if rid in cited_records:
        return None, f"{cid}: {facet_id} ({rid}) is cite-only and not two-key verified"
    record = _load_record_optional(snapshot, rid)
    if record is None:
        return None, f"{cid}: {facet_id} record {rid} is missing from snapshot"
    if record.get("citation") is not None:
        return None, f"{cid}: {facet_id} ({rid}) is cite-only and not two-key verified"
    if record.get("held") or record.get("quarantined") or record.get("disputed"):
        return None, f"{cid}: {facet_id} ({rid}) is held, quarantined, or disputed"
    verification = record.get("verification")
    if not isinstance(verification, Mapping) or verification.get("outcome") != "verified":
        outcome = verification.get("outcome") if isinstance(verification, Mapping) else "missing"
        return None, f"{cid}: {facet_id} ({rid}) verification outcome is {outcome!r}, not 'verified'"
    collector = verification.get("collector")
    verifier = verification.get("verifier")
    if not isinstance(collector, Mapping) or not isinstance(verifier, Mapping):
        return None, f"{cid}: {facet_id} ({rid}) lacks two-key collector/verifier metadata"
    c_agent = str(collector.get("agent") or "")
    v_agent = str(verifier.get("agent") or "")
    c_method = str(collector.get("method") or "")
    v_method = str(verifier.get("method") or "")
    if not c_agent or not v_agent or c_agent == v_agent or not c_method or not v_method or c_method == v_method:
        return None, f"{cid}: {facet_id} ({rid}) verification does not use independent agent and method"
    c_family = str(collector.get("model_family") or "")
    v_family = str(verifier.get("model_family") or "")
    if not independent_families(c_family, v_family):
        return None, f"{cid}: {facet_id} ({rid}) verification is not from independent model families"
    verified_day = _parse_iso_date(verification.get("date"))
    if verified_day is None:
        return None, f"{cid}: {facet_id} ({rid}) lacks a valid verified_at ISO date"
    age_days = (decision_date - verified_day).days
    if age_days < 0:
        return (
            None,
            f"{cid}: {facet_id} verified_at {verified_day.isoformat()} is after "
            f"decision_date {decision_date.isoformat()}",
        )
    if age_days > max_price_age_days:
        return (
            None,
            f"{cid}: {facet_id} verified_at {verified_day.isoformat()} exceeds "
            f"max_price_age_days ({max_price_age_days}) on {decision_date.isoformat()}",
        )
    eff_from = _parse_iso_date(record.get("effective_from"))
    eff_until = _parse_iso_date(record.get("effective_until"))
    if record.get("effective_from") is not None and eff_from is None:
        return None, f"{cid}: {facet_id} ({rid}) has an invalid effective_from date"
    if record.get("effective_until") is not None and eff_until is None:
        return None, f"{cid}: {facet_id} ({rid}) has an invalid effective_until date"
    if eff_from is not None and decision_date < eff_from:
        return (
            None,
            f"{cid}: {facet_id} ({rid}) effective_from {eff_from.isoformat()} is after "
            f"decision_date {decision_date.isoformat()}",
        )
    if eff_until is not None and decision_date > eff_until:
        return (
            None,
            f"{cid}: {facet_id} ({rid}) effective_until {eff_until.isoformat()} expired before "
            f"decision_date {decision_date.isoformat()}",
        )
    raw_sources = record.get("sources") or ()
    source_ids: list[str] = []
    for item in raw_sources:
        sid = item.get("source_id") if isinstance(item, Mapping) else None
        if isinstance(sid, str) and sid and sid not in source_ids:
            source_ids.append(sid)
    if not source_ids:
        for sid in getattr(fv, "sources", ()):
            if isinstance(sid, str) and sid and sid not in source_ids:
                source_ids.append(sid)
    if not source_ids:
        return None, f"{cid}: {facet_id} ({rid}) has no registered source"
    source_urls: list[str] = []
    for sid in source_ids:
        try:
            url = str(snapshot.source_url(sid))
        except KeyError:
            return None, f"{cid}: {facet_id} ({rid}) references unknown source {sid!r}"
        if not _valid_http_url(url):
            return None, f"{cid}: {facet_id} ({rid}) source {sid!r} is not an http(s) URL"
        if url not in source_urls:
            source_urls.append(url)
    entry: dict[str, Any] = {
        "facet": facet_id,
        "value_usd_per_1m_tokens": format_rate_decimal(rate_decimal),
        "unit": PRICE_UNIT,
        "record_id": rid,
        "source_ids": source_ids,
        "source_urls": source_urls,
        "verified_at": verified_day.isoformat(),
        "effective_from": eff_from.isoformat() if eff_from is not None else None,
        "effective_until": eff_until.isoformat() if eff_until is not None else None,
    }
    qualifiers = record.get("qualifiers")
    if isinstance(qualifiers, Mapping) and qualifiers:
        entry["qualifiers"] = dict(qualifiers)
    return entry, None


def _unavailable_receipt(
    *,
    reason: UnavailableReason,
    detail: str,
    request: SavingsReceiptRequest,
    snapshot_as_of: str | None,
    decision_date: date,
    recommended: dict[str, Any] | None,
    baseline: dict[str, Any],
    max_price_age_days: int = RECEIPT_MAX_PRICE_AGE_DAYS,
) -> dict[str, Any]:
    return {
        "receipt_version": RECEIPT_VERSION,
        "status": "unavailable",
        "unavailable_reason": reason,
        "unavailable_detail": detail,
        "currency": CURRENCY,
        "billing_mode": "batch" if request.batch else "standard",
        "period": request.volume.period if request.volume is not None else None,
        "volume": _volume_dict(request.volume) if request.volume is not None else None,
        "recommended": recommended,
        "baseline": baseline,
        "recommended_cost_usd": None,
        "baseline_cost_usd": None,
        "savings_usd": None,
        "savings_percent": None,
        "price_as_of": None,
        "snapshot_as_of": snapshot_as_of,
        "decision_date": decision_date.isoformat(),
        "max_price_age_days": max_price_age_days,
        "rates": None,
        "formula": None,
        "warnings": [],
    }


def compute_exact_costs(
    *,
    billing_mode: BillingMode,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int,
    recommended_rates: Mapping[str, Decimal],
    baseline_rates: Mapping[str, Decimal],
) -> tuple[str, str, str, str | None, dict[str, str]]:
    """Compute canonical 6-dp USD strings, 2-dp savings percent, and formula strings."""
    with localcontext() as ctx:
        ctx.prec = _RECEIPT_DECIMAL_PREC
        ctx.rounding = ROUND_HALF_EVEN

        n_in = Decimal(input_tokens)
        n_out = Decimal(output_tokens)
        n_cache = Decimal(cached_input_tokens)

        def side_cost(rates: Mapping[str, Decimal]) -> tuple[Decimal, str]:
            if billing_mode == "batch":
                p_in = rates["offering.price.batch_input"]
                p_out = rates["offering.price.batch_output"]
                exact = (p_in * n_in + p_out * n_out) / _ONE_MILLION
                cost_str = format_usd_6dp(exact)
                expr = (
                    f"({format_rate_decimal(p_in)} * {input_tokens:,} + "
                    f"{format_rate_decimal(p_out)} * {output_tokens:,}) / 1,000,000 = {cost_str} USD"
                )
                return exact, expr
            p_in = rates["offering.price.input"]
            p_out = rates["offering.price.output"]
            if cached_input_tokens > 0:
                p_cache = rates["offering.price.cached_input"]
                exact = (p_in * n_in + p_out * n_out + p_cache * n_cache) / _ONE_MILLION
                cost_str = format_usd_6dp(exact)
                expr = (
                    f"({format_rate_decimal(p_in)} * {input_tokens:,} + "
                    f"{format_rate_decimal(p_out)} * {output_tokens:,} + "
                    f"{format_rate_decimal(p_cache)} * {cached_input_tokens:,}) / 1,000,000 = {cost_str} USD"
                )
                return exact, expr
            exact = (p_in * n_in + p_out * n_out) / _ONE_MILLION
            cost_str = format_usd_6dp(exact)
            expr = (
                f"({format_rate_decimal(p_in)} * {input_tokens:,} + "
                f"{format_rate_decimal(p_out)} * {output_tokens:,}) / 1,000,000 = {cost_str} USD"
            )
            return exact, expr

        rec_exact, rec_formula = side_cost(recommended_rates)
        base_exact, base_formula = side_cost(baseline_rates)
        sav_exact = base_exact - rec_exact

        rec_str = format_usd_6dp(rec_exact)
        base_str = format_usd_6dp(base_exact)
        sav_str = format_usd_6dp(sav_exact)

        if base_exact > 0:
            pct_exact = (sav_exact / base_exact) * Decimal(100)
            pct_str: str | None = format_percent_2dp(pct_exact)
            sav_formula = f"{base_str} - {rec_str} = {sav_str} USD ({pct_str}%)"
        else:
            pct_str = None
            sav_formula = f"{base_str} - {rec_str} = {sav_str} USD"

        return rec_str, base_str, sav_str, pct_str, {
            "recommended": rec_formula,
            "baseline": base_formula,
            "savings": sav_formula,
        }


def compute_savings_receipt(
    decision: Decision,
    snapshot: Any,
    request: SavingsReceiptRequest,
    *,
    decision_date: date,
    max_price_age_days: int = RECEIPT_MAX_PRICE_AGE_DAYS,
) -> dict[str, Any]:
    """Compute one deterministic savings receipt for a completed ``Decision``.

    ``decision_date`` MUST be passed explicitly (the live UTC calendar day on
    the Worker, or ``--as-of`` offline). This function never reads a wall clock
    and never substitutes ``snapshot.as_of``.
    """
    if type(decision_date) is not date:
        raise TypeError("decision_date must be an explicit datetime.date")

    snapshot_as_of = snapshot.as_of.isoformat() if getattr(snapshot, "as_of", None) is not None else None
    candidates = set(snapshot.candidates())
    subscriptions = {
        str(row["id"]): row for row in getattr(snapshot, "subscription_offerings", lambda: ())()
    }
    subscription_ids = frozenset(subscriptions)

    # Pre-resolve baseline offering info when available so unavailable receipts remain descriptive.
    baseline_id = request.baseline_offering_id
    if baseline_id in candidates:
        baseline_obj: dict[str, Any] = {
            "source": "caller_named",
            "offering_id": baseline_id,
            "offering": _offering_dict(_snapshot_offering_ref(snapshot, baseline_id)),
        }
    else:
        baseline_obj = {
            "source": "caller_named",
            "offering_id": baseline_id,
            "offering": None,
        }

    # Pre-resolve single separated recommended offering if present.
    has_single_winner = (
        decision.status == "answered"
        and decision.bands is not None
        and decision.answer is not None
        and decision.answer.kind == "separated"
        and bool(decision.bands.best)
    )
    recommended_cid: str | None = None
    recommended_obj: dict[str, Any] | None = None
    if has_single_winner:
        rec_ref = decision.bands.best[0].offering  # type: ignore[union-attr]
        recommended_cid = _offering_id_from_ref(rec_ref)
        recommended_obj = {
            "offering_id": recommended_cid,
            "offering": _offering_dict(rec_ref),
        }

    def fail(reason: UnavailableReason, detail: str) -> dict[str, Any]:
        return _unavailable_receipt(
            reason=reason,
            detail=detail,
            request=request,
            snapshot_as_of=snapshot_as_of,
            decision_date=decision_date,
            recommended=recommended_obj,
            baseline=baseline_obj,
            max_price_age_days=max_price_age_days,
        )

    # Priority 1: missing_volume
    if request.volume is None:
        return fail("missing_volume", "volume is required to compute a savings receipt")
    total_tokens = (
        request.volume.input_tokens
        + request.volume.output_tokens
        + request.volume.cached_input_tokens
    )
    if total_tokens == 0:
        return fail(
            "missing_volume",
            "volume.input_tokens + volume.output_tokens + volume.cached_input_tokens must be > 0",
        )

    # Priority 2: no_single_recommendation
    if not has_single_winner or recommended_cid is None or recommended_obj is None:
        answer_kind = decision.answer.kind if decision.answer is not None else "none"
        return fail(
            "no_single_recommendation",
            f"decision status={decision.status!r}, answer.kind={answer_kind!r}; "
            "savings receipt requires a single separated banded winner",
        )

    # Priority 3: baseline_is_recommended
    if baseline_id == recommended_cid:
        return fail(
            "baseline_is_recommended",
            f"baseline_offering_id {baseline_id!r} equals the recommended offering",
        )

    # Priority 4: missing_baseline_price (resolution)
    baseline_in_snapshot = baseline_id in candidates or baseline_id in subscription_ids
    if not baseline_in_snapshot:
        return fail(
            "missing_baseline_price",
            f"baseline_offering_id {baseline_id!r} was not found in snapshot {snapshot.snapshot_id}",
        )

    # Priority 5: non_comparable_billing_mode (structural checks)
    if request.batch and request.volume.cached_input_tokens > 0:
        return fail(
            "non_comparable_billing_mode",
            "batch billing mode cannot be combined with cached_input_tokens > 0",
        )
    if recommended_cid not in candidates or _is_subscription_candidate(
        snapshot, recommended_cid, subscription_ids
    ):
        return fail(
            "non_comparable_billing_mode",
            f"recommended offering {recommended_cid!r} is a subscription or non-API offering",
        )
    if snapshot.kind(recommended_cid) == "model" or decision.bands.best[0].offering.provider is None:  # type: ignore[union-attr]
        return fail(
            "non_comparable_billing_mode",
            f"recommended offering {recommended_cid!r} is a self-hosted bare model row",
        )
    if baseline_id in subscription_ids or _is_subscription_candidate(
        snapshot, baseline_id, subscription_ids
    ):
        return fail(
            "non_comparable_billing_mode",
            f"baseline offering {baseline_id!r} is a subscription plan, not per-token API pricing",
        )
    if snapshot.kind(baseline_id) == "model":
        return fail(
            "non_comparable_billing_mode",
            f"baseline offering {baseline_id!r} is a self-hosted bare model row",
        )

    required = _required_facets(request.batch, request.volume.cached_input_tokens)

    # Priority 5 (continued): Prompt-length band ceiling check (Decision #6 option (a))
    # Runs BEFORE priorities 6-8 so band-ceiling overflow maps to non_comparable_billing_mode
    # per §3's precedence table even if another facet is missing or has a unit mismatch.
    band_warning_needed = False
    for cid in (recommended_cid, baseline_id):
        for facet_id in required:
            fv = snapshot.fact(cid, facet_id)
            rec = _load_record_optional(snapshot, getattr(fv, "record_id", None))
            qualifiers = rec.get("qualifiers") if isinstance(rec, Mapping) else None
            has_band, ceiling = _extract_prompt_band(qualifiers)
            if not has_band:
                continue
            if ceiling is not None:
                if request.volume.period == "per_call":
                    call_tokens = request.volume.input_tokens + request.volume.cached_input_tokens
                    if call_tokens > ceiling:
                        return fail(
                            "non_comparable_billing_mode",
                            f"{cid}: {facet_id} lowest prompt-length band ceiling is {ceiling:,} "
                            f"input tokens, exceeded by per_call input ({call_tokens:,})",
                        )
                elif request.volume.max_call_input_tokens is not None:
                    if request.volume.max_call_input_tokens > ceiling:
                        return fail(
                            "non_comparable_billing_mode",
                            f"{cid}: {facet_id} lowest prompt-length band ceiling is {ceiling:,} "
                            f"input tokens, exceeded by volume.max_call_input_tokens "
                            f"({request.volume.max_call_input_tokens:,})",
                        )
                else:
                    band_warning_needed = True
            else:
                band_warning_needed = True

    def _held_back_detail(cid: str, facet_id: str, fv: Any) -> str | None:
        if has_value(fv.state):
            return None
        held_fn = getattr(snapshot, "held_back", None)
        if not callable(held_fn):
            return None
        counts = held_fn(cid)
        if isinstance(counts, Mapping):
            active = {k: v for k, v in counts.items() if isinstance(v, int) and v > 0}
            if active:
                summary = ", ".join(f"{k}={v}" for k, v in sorted(active.items()))
                return (
                    f"{cid}: {facet_id} is unavailable and offering {cid} has "
                    f"held-back facts in snapshot ({summary})"
                )
        return None

    deferred_disputed: str | None = None

    # Priority 6: missing_recommended_price
    rec_values: dict[str, tuple[Decimal, Any]] = {}
    for facet_id in required:
        val, fv, err = _check_rate_value(snapshot, recommended_cid, facet_id)
        if err is not None or val is None:
            held_msg = _held_back_detail(recommended_cid, facet_id, fv)
            if held_msg is not None:
                if deferred_disputed is None:
                    deferred_disputed = held_msg
                continue
            return fail("missing_recommended_price", err or f"{recommended_cid}: {facet_id} missing")
        rec_values[facet_id] = (val, fv)

    # Priority 7: missing_baseline_price (rate)
    base_values: dict[str, tuple[Decimal, Any]] = {}
    for facet_id in required:
        val, fv, err = _check_rate_value(snapshot, baseline_id, facet_id)
        if err is not None or val is None:
            held_msg = _held_back_detail(baseline_id, facet_id, fv)
            if held_msg is not None:
                if deferred_disputed is None:
                    deferred_disputed = held_msg
                continue
            return fail("missing_baseline_price", err or f"{baseline_id}: {facet_id} missing")
        base_values[facet_id] = (val, fv)

    # Priority 8: unit_mismatch
    for cid, values in ((recommended_cid, rec_values), (baseline_id, base_values)):
        for facet_id, (_val, fv) in values.items():
            rec = _load_record_optional(snapshot, getattr(fv, "record_id", None))
            unit = _facet_unit(facet_id, rec)
            if unit != PRICE_UNIT:
                return fail(
                    "unit_mismatch",
                    f"{cid}: {facet_id} has unit {unit!r}, expected {PRICE_UNIT!r}",
                )

    warnings: list[str] = []
    if request.volume.cached_input_tokens > 0:
        warnings.append(WARNING_CACHE_WRITE_FEES_EXCLUDED)
    if band_warning_needed:
        warnings.append(WARNING_LOWEST_PROMPT_BAND_RATE)

    # Priority 9: stale_or_disputed_price (including snapshot held_back prices)
    if deferred_disputed is not None:
        return fail("stale_or_disputed_price", deferred_disputed)
    rec_rate_entries: list[dict[str, Any]] = []
    base_rate_entries: list[dict[str, Any]] = []
    verified_dates: list[date] = []

    for cid, values, sink in (
        (recommended_cid, rec_values, rec_rate_entries),
        (baseline_id, base_values, base_rate_entries),
    ):
        for facet_id in required:
            val, fv = values[facet_id]
            entry, err = _check_provenance_and_freshness(
                snapshot, cid, facet_id, fv, val, decision_date, max_price_age_days
            )
            if err is not None or entry is None:
                return fail("stale_or_disputed_price", err or f"{cid}: {facet_id} stale or disputed")
            sink.append(entry)
            v_day = _parse_iso_date(entry["verified_at"])
            assert v_day is not None
            verified_dates.append(v_day)

    billing_mode: BillingMode = "batch" if request.batch else "standard"
    rec_cost_str, base_cost_str, sav_str, pct_str, formula = compute_exact_costs(
        billing_mode=billing_mode,
        input_tokens=request.volume.input_tokens,
        output_tokens=request.volume.output_tokens,
        cached_input_tokens=request.volume.cached_input_tokens,
        recommended_rates={f: v for f, (v, _fv) in rec_values.items()},
        baseline_rates={f: v for f, (v, _fv) in base_values.items()},
    )

    return {
        "receipt_version": RECEIPT_VERSION,
        "status": "available",
        "unavailable_reason": None,
        "unavailable_detail": None,
        "currency": CURRENCY,
        "billing_mode": billing_mode,
        "period": request.volume.period if request.volume is not None else None,
        "volume": _volume_dict(request.volume) if request.volume is not None else None,
        "recommended": recommended_obj,
        "baseline": baseline_obj,
        "recommended_cost_usd": rec_cost_str,
        "baseline_cost_usd": base_cost_str,
        "savings_usd": sav_str,
        "savings_percent": pct_str,
        "price_as_of": min(verified_dates).isoformat(),
        "snapshot_as_of": snapshot_as_of,
        "decision_date": decision_date.isoformat(),
        "max_price_age_days": max_price_age_days,
        "rates": {
            "recommended": rec_rate_entries,
            "baseline": base_rate_entries,
        },
        "formula": formula,
        "warnings": warnings,
    }


def render_receipt_text(receipt: Mapping[str, Any]) -> str:
    """Render human-readable terminal text per §5 rendering rules."""
    status = receipt.get("status")
    if status == "unavailable":
        reason = receipt.get("unavailable_reason") or "unknown"
        detail = receipt.get("unavailable_detail") or ""
        return f"Savings receipt unavailable ({reason}): {detail}"
    if status != "available":
        return f"Savings receipt status: {status}"
    rec_id = (receipt.get("recommended") or {}).get("offering_id", "unknown")
    base_id = (receipt.get("baseline") or {}).get("offering_id", "unknown")
    period = receipt.get("period", "monthly")
    period_suffix = "/month" if period == "monthly" else "/call"
    vol = receipt.get("volume") or {}
    vol_parts = [
        f"{int(vol.get('input_tokens', 0)):,} input",
        f"{int(vol.get('output_tokens', 0)):,} output",
    ]
    cached = int(vol.get("cached_input_tokens", 0))
    if cached > 0:
        vol_parts.append(f"{cached:,} cached input")
    rec_disp = format_display_usd(str(receipt["recommended_cost_usd"]))
    base_disp = format_display_usd(str(receipt["baseline_cost_usd"]))
    sav_dec = Decimal(str(receipt["savings_usd"]))
    pct = receipt.get("savings_percent")
    pct_part = f" ({pct}%)" if pct is not None else ""
    if sav_dec < 0:
        diff_disp = format_display_usd(format(abs(sav_dec), "f"))
        headline = f"Higher list-price cost than baseline: +{diff_disp}{period_suffix}{pct_part}"
    else:
        sav_disp = format_display_usd(str(receipt["savings_usd"]))
        headline = f"Estimated list-price savings: {sav_disp}{period_suffix}{pct_part}"
    lines = [
        f"Recommended: {rec_id} ({rec_disp}{period_suffix})",
        f"Baseline:    {base_id} ({base_disp}{period_suffix})",
        f"Volume:      {', '.join(vol_parts)} tokens ({period}, {receipt.get('billing_mode', 'standard')})",
        f"Prices as of: {receipt.get('price_as_of')} (decision date {receipt.get('decision_date')})",
        headline,
    ]
    warnings = receipt.get("warnings") or []
    if warnings:
        lines.append(f"Warnings:    {', '.join(str(w) for w in warnings)}")
    return "\n".join(lines)
