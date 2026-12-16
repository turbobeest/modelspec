"""Offline keyless REV-8 attestation and REV-10 savings receipt verifier for modelspec-dev.

Standalone pure Python (stdlib only) so the published ``modelspec-dev`` wheel
verifies Ed25519 signatures, decision digests, exact ``Decimal`` receipt math,
and rate provenance/freshness with zero network calls, zero API key, and no
third-party cryptographic dependency.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ENVELOPE_VERSION = "1.0"
ATTESTATION_DOMAIN = "modelspec.decision-attestation@1"
ATTESTATION_DOMAIN_PREFIX = b"modelspec.decision-attestation@1\x00"
ATTESTATION_ALG = "ed25519"
RECEIPT_VERSION = "1.0"
RECEIPT_MAX_PRICE_AGE_DAYS = 45
CURRENCY = "USD"
PRICE_UNIT = "usd_per_1m_tokens"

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

_ONE_MILLION = Decimal(1_000_000)
_USD_QUANT = Decimal("0.000001")
_PCT_QUANT = Decimal("0.01")
_ZERO_USD = Decimal("0.000000")
_ZERO_PCT = Decimal("0.00")

# ── Pure-Python RFC 8032 Ed25519 verification ───────────────────────────────

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    y2 = (y * y) % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = (u * pow(v, _P - 2, _P)) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _recover_x(_BY, 0)
assert _BX is not None
_B = (_BX, _BY, 1, (_BX * _BY) % _P)
_IDENTITY = (0, 1, 1, 0)


def _point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * t1 * t2 * _D) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(point: tuple[int, int, int, int], scalar: int) -> tuple[int, int, int, int]:
    result = _IDENTITY
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _decode_point(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little") & ((1 << 255) - 1)
    sign = (data[31] >> 7) & 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _point_equal(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _is_small_order(pt: tuple[int, int, int, int]) -> bool:
    """Return True iff ``pt`` is one of the 8 Ed25519 torsion points (``8 * pt == O``)."""
    p2 = _point_add(pt, pt)
    p4 = _point_add(p2, p2)
    p8 = _point_add(p4, p4)
    return _point_equal(p8, _IDENTITY)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify an RFC 8032 Ed25519 signature strictly (rejecting malleable S >= L and small-order keys)."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    r_bytes = signature[:32]
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    a_pt = _decode_point(public_key)
    r_pt = _decode_point(r_bytes)
    if a_pt is None or r_pt is None or _is_small_order(a_pt):
        return False
    k = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % _L
    lhs = _point_mul(_B, s)
    rhs = _point_add(r_pt, _point_mul(a_pt, k))
    return _point_equal(lhs, rhs)


# ── Formatting & canonical serialization ────────────────────────────────────


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def decision_digest(response_body: Mapping[str, Any]) -> str:
    base = {k: v for k, v in response_body.items() if k not in ("attestation", "savings_receipt")}
    return "sha256:" + hashlib.sha256(canonical_json(base)).hexdigest()


def signing_message(payload: Mapping[str, Any]) -> bytes:
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    return ATTESTATION_DOMAIN_PREFIX + canonical_json(unsigned)


def format_rate_decimal(raw_value: Decimal | str) -> str:
    d = raw_value if isinstance(raw_value, Decimal) else Decimal(raw_value)
    if d == 0:
        return "0.00"
    text = format(d.normalize(), "f")
    if "." not in text:
        return f"{text}.00"
    whole, frac = text.split(".", 1)
    return f"{whole}.{frac.ljust(2, '0')}" if len(frac) < 2 else text


def format_usd_6dp(value: Decimal) -> str:
    q = value.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
    if q == 0:
        q = _ZERO_USD
    return format(q, "f")


def format_percent_2dp(value: Decimal) -> str:
    q = value.quantize(_PCT_QUANT, rounding=ROUND_HALF_EVEN)
    if q == 0:
        q = _ZERO_PCT
    return format(q, "f")


def format_display_usd(usd_str: str) -> str:
    d = Decimal(usd_str)
    sign = "-" if d < 0 else ""
    abs_d = abs(d)
    if abs_d == 0:
        return "$0.00"
    if abs_d >= Decimal("1.00"):
        q = abs_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        return f"{sign}${q:,.2f}"
    q = abs_d.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
    whole, frac = format(q, "f").split(".", 1)
    trimmed = frac.rstrip("0")
    if len(trimmed) < 4:
        trimmed = frac[:4]
    return f"{sign}${whole}.{trimmed}"


def render_receipt_text(receipt: Mapping[str, Any]) -> str:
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


# ── Key loading & 4-check offline verification ──────────────────────────────


def load_pinned_keys(path: Path | None = None) -> dict[str, bytes]:
    if path is None:
        raw_text = files(__package__).joinpath("attestation_keys.json").read_text(encoding="utf-8")
    else:
        raw_text = path.read_text(encoding="utf-8")
    raw = json.loads(raw_text)
    if (
        not isinstance(raw, dict)
        or raw.get("format") != "modelspec.attestation-keys"
        or raw.get("version") != 1
        or not isinstance(raw.get("keys"), list)
    ):
        raise ValueError("invalid attestation keys file format")
    keys: dict[str, bytes] = {}
    for row in raw["keys"]:
        if row.get("alg") != ATTESTATION_ALG:
            raise ValueError("unsupported algorithm in attestation keys file")
        key_id = str(row["key_id"])
        pub = base64.b64decode(row["public_key"], validate=True)
        if not key_id or len(pub) != 32 or key_id in keys:
            raise ValueError("invalid key entry in attestation keys file")
        keys[key_id] = pub
    return keys


def _parse_iso_day(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _parse_issued_day(issued_at: Any) -> date | None:
    if not isinstance(issued_at, str) or not issued_at:
        return None
    try:
        dt = datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC).date()


def _valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _recompute_costs(
    billing_mode: str,
    n_in: int,
    n_out: int,
    n_cache: int,
    rec_rates: Mapping[str, Decimal],
    base_rates: Mapping[str, Decimal],
) -> tuple[str, str, str, str | None, dict[str, str]]:
    with localcontext() as ctx:
        ctx.prec = 50
        ctx.rounding = ROUND_HALF_EVEN

        def side(rates: Mapping[str, Decimal]) -> tuple[Decimal, str]:
            if billing_mode == "batch":
                p_in, p_out = rates["offering.price.batch_input"], rates["offering.price.batch_output"]
                exact = (p_in * Decimal(n_in) + p_out * Decimal(n_out)) / _ONE_MILLION
                cost_str = format_usd_6dp(exact)
                return exact, (
                    f"({format_rate_decimal(p_in)} * {n_in:,} + "
                    f"{format_rate_decimal(p_out)} * {n_out:,}) / 1,000,000 = {cost_str} USD"
                )
            p_in, p_out = rates["offering.price.input"], rates["offering.price.output"]
            if n_cache > 0:
                p_cache = rates["offering.price.cached_input"]
                exact = (
                    p_in * Decimal(n_in) + p_out * Decimal(n_out) + p_cache * Decimal(n_cache)
                ) / _ONE_MILLION
                cost_str = format_usd_6dp(exact)
                return exact, (
                    f"({format_rate_decimal(p_in)} * {n_in:,} + "
                    f"{format_rate_decimal(p_out)} * {n_out:,} + "
                    f"{format_rate_decimal(p_cache)} * {n_cache:,}) / 1,000,000 = {cost_str} USD"
                )
            exact = (p_in * Decimal(n_in) + p_out * Decimal(n_out)) / _ONE_MILLION
            cost_str = format_usd_6dp(exact)
            return exact, (
                f"({format_rate_decimal(p_in)} * {n_in:,} + "
                f"{format_rate_decimal(p_out)} * {n_out:,}) / 1,000,000 = {cost_str} USD"
            )

        rec_exact, rec_expr = side(rec_rates)
        base_exact, base_expr = side(base_rates)
        sav_exact = base_exact - rec_exact
        rec_str = format_usd_6dp(rec_exact)
        base_str = format_usd_6dp(base_exact)
        sav_str = format_usd_6dp(sav_exact)
        if base_exact > 0:
            pct_str: str | None = format_percent_2dp((sav_exact / base_exact) * Decimal(100))
            sav_expr = f"{base_str} - {rec_str} = {sav_str} USD ({pct_str}%)"
        else:
            pct_str = None
            sav_expr = f"{base_str} - {rec_str} = {sav_str} USD"
        return rec_str, base_str, sav_str, pct_str, {
            "recommended": rec_expr,
            "baseline": base_expr,
            "savings": sav_expr,
        }


def verify_document(
    document: Any,
    *,
    public_keys: Mapping[str, bytes],
    decision: Any = None,
    key_sources: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run all 4 offline verification checks and return a structured result dict."""
    if not isinstance(document, Mapping):
        err = "attestation input must be a JSON object"
        return {
            "ok": False,
            "key_id": None,
            "key_source": None,
            "decision_id": None,
            "receipt_status": None,
            "checks": [{"name": "signature", "passed": False, "detail": err}],
            "errors": [err],
        }
    if "attestation" in document and isinstance(document.get("attestation"), Mapping):
        attestation = document["attestation"]
        decision_doc = document if decision is None else decision
    else:
        attestation = document
        decision_doc = decision

    checks: list[dict[str, Any]] = []
    key_id: str | None = None

    # 1. Cryptographic signature check
    sig = attestation.get("signature")
    if attestation.get("envelope_version") != ENVELOPE_VERSION:
        checks.append({
            "name": "signature",
            "passed": False,
            "detail": f"unsupported envelope_version {attestation.get('envelope_version')!r}",
        })
    elif not isinstance(sig, Mapping):
        checks.append({
            "name": "signature",
            "passed": False,
            "detail": "attestation is unsigned (signature omitted)",
        })
    else:
        kid = sig.get("key_id")
        key_id = kid if isinstance(kid, str) and kid else None
        if key_id is None:
            checks.append({"name": "signature", "passed": False, "detail": "signature.key_id is missing"})
        elif sig.get("alg") != ATTESTATION_ALG:
            checks.append({
                "name": "signature",
                "passed": False,
                "detail": f"unsupported signature.alg {sig.get('alg')!r}",
            })
        elif sig.get("domain") != ATTESTATION_DOMAIN:
            checks.append({
                "name": "signature",
                "passed": False,
                "detail": f"unexpected signature.domain {sig.get('domain')!r}",
            })
        elif key_id not in public_keys:
            checks.append({
                "name": "signature",
                "passed": False,
                "detail": f"unknown signing key_id {key_id!r}",
            })
        else:
            try:
                sig_bytes = base64.b64decode(str(sig.get("value") or ""), validate=True)
            except ValueError:
                sig_bytes = b""
            if ed25519_verify(public_keys[key_id], signing_message(attestation), sig_bytes):
                checks.append({
                    "name": "signature",
                    "passed": True,
                    "detail": f"verified Ed25519 signature with key {key_id}",
                })
            else:
                checks.append({
                    "name": "signature",
                    "passed": False,
                    "detail": "Ed25519 signature verification failed",
                })

    # 2. Decision binding and mirror consistency
    receipt = attestation.get("savings_receipt")
    binding_err: str | None = None
    if attestation.get("snapshot_signature_verified") is not True:
        binding_err = "snapshot_signature_verified is not true (unsigned or sandbox snapshot)"
    elif isinstance(receipt, Mapping) and receipt.get("status") == "available":
        basis_rec = (attestation.get("evidence_basis") or {}).get("recommended")
        rec_block = receipt.get("recommended")
        if (
            not isinstance(basis_rec, Mapping)
            or not isinstance(rec_block, Mapping)
            or basis_rec.get("offering_id") != rec_block.get("offering_id")
        ):
            binding_err = (
                "savings_receipt.recommended.offering_id does not match "
                "evidence_basis.recommended.offering_id"
            )
    if binding_err is None and decision_doc is not None:
        if not isinstance(decision_doc, Mapping):
            binding_err = "decision file must contain a JSON object"
        elif attestation.get("decision_digest") != decision_digest(decision_doc):
            binding_err = "decision_digest does not match canonical base decision JSON"
        elif decision_doc.get("decision_id") != attestation.get("decision_id"):
            binding_err = "decision_id mismatch between decision JSON and attestation"
        elif decision_doc.get("spec_hash") != attestation.get("spec_hash"):
            binding_err = "spec_hash mismatch between decision JSON and attestation"
        elif decision_doc.get("snapshot") != attestation.get("snapshot_id"):
            binding_err = "snapshot mismatch between decision JSON and attestation"
        elif "savings_receipt" in decision_doc and decision_doc["savings_receipt"] != receipt:
            binding_err = "top-level savings_receipt mirror does not match attestation.savings_receipt"
    checks.append({
        "name": "decision_binding",
        "passed": binding_err is None,
        "detail": binding_err or "decision binding and mirror consistency verified",
    })

    # 3. Receipt math recomputation
    math_err: str | None = None
    if receipt is not None:
        if not isinstance(receipt, Mapping):
            math_err = "savings_receipt must be an object"
        elif receipt.get("receipt_version") != RECEIPT_VERSION:
            math_err = f"unsupported receipt_version {receipt.get('receipt_version')!r}"
        elif receipt.get("currency") != CURRENCY:
            math_err = f"unexpected currency {receipt.get('currency')!r}"
        elif receipt.get("status") not in RECEIPT_STATUSES:
            math_err = f"invalid status {receipt.get('status')!r}"
        elif receipt.get("billing_mode") not in BILLING_MODES:
            math_err = f"invalid billing_mode {receipt.get('billing_mode')!r}"
        elif receipt.get("period") not in RECEIPT_PERIODS:
            math_err = f"invalid period {receipt.get('period')!r}"
        elif not isinstance(receipt.get("baseline"), Mapping) or receipt["baseline"].get("source") not in BASELINE_SOURCES:
            math_err = "invalid baseline.source"
        elif receipt.get("status") == "unavailable":
            if receipt.get("unavailable_reason") not in UNAVAILABLE_REASONS:
                math_err = f"invalid unavailable_reason {receipt.get('unavailable_reason')!r}"
            else:
                for fn in (
                    "recommended_cost_usd", "baseline_cost_usd", "savings_usd",
                    "savings_percent", "price_as_of", "rates", "formula",
                ):
                    if receipt.get(fn) is not None:
                        math_err = f"unavailable receipt must have {fn}=null"
                        break
        else:
            if receipt.get("unavailable_reason") is not None or receipt.get("unavailable_detail") is not None:
                math_err = "available receipt must have null unavailable_reason/detail"
            else:
                vol = receipt.get("volume")
                rates = receipt.get("rates")
                bm = receipt["billing_mode"]
                if not isinstance(vol, Mapping) or not isinstance(rates, Mapping):
                    math_err = "volume and rates must be objects"
                else:
                    n_in = vol.get("input_tokens")
                    n_out = vol.get("output_tokens")
                    n_cache = vol.get("cached_input_tokens", 0)
                    if any(type(x) is not int or x < 0 for x in (n_in, n_out, n_cache)):
                        math_err = "invalid volume token counts"
                    elif n_in + n_out + n_cache <= 0:
                        math_err = "available receipt cannot have zero total volume"
                    elif bm == "batch" and n_cache > 0:
                        math_err = "batch receipt cannot have cached_input_tokens > 0"
                    else:
                        expected_facets = (
                            ("offering.price.batch_input", "offering.price.batch_output")
                            if bm == "batch"
                            else (
                                ("offering.price.input", "offering.price.output", "offering.price.cached_input")
                                if n_cache > 0
                                else ("offering.price.input", "offering.price.output")
                            )
                        )
                        parsed: dict[str, dict[str, Decimal]] = {}
                        for side in ("recommended", "baseline"):
                            entries = rates.get(side)
                            if not isinstance(entries, list):
                                math_err = f"rates.{side} must be a list"
                                break
                            by_facet: dict[str, Decimal] = {}
                            for entry in entries:
                                if not isinstance(entry, Mapping):
                                    math_err = f"rates.{side} contains non-object entry"
                                    break
                                fid = entry.get("facet")
                                raw_v = entry.get("value_usd_per_1m_tokens")
                                if not isinstance(fid, str) or not isinstance(raw_v, str):
                                    math_err = f"rates.{side} missing facet or rate"
                                    break
                                try:
                                    dec = Decimal(raw_v)
                                except InvalidOperation:
                                    math_err = f"invalid decimal {raw_v!r}"
                                    break
                                if not dec.is_finite() or dec < 0 or format_rate_decimal(dec) != raw_v:
                                    math_err = f"non-canonical rate {raw_v!r}"
                                    break
                                if fid in by_facet:
                                    math_err = f"duplicate facet {fid!r}"
                                    break
                                by_facet[fid] = dec
                            if math_err is not None:
                                break
                            if set(by_facet) != set(expected_facets):
                                math_err = f"rates.{side} facets do not match required {list(expected_facets)}"
                                break
                            parsed[side] = by_facet
                        if math_err is None:
                            rec_s, base_s, sav_s, pct_s, exp_formula = _recompute_costs(
                                bm, n_in, n_out, n_cache, parsed["recommended"], parsed["baseline"]
                            )
                            for k, exp in (
                                ("recommended_cost_usd", rec_s),
                                ("baseline_cost_usd", base_s),
                                ("savings_usd", sav_s),
                                ("savings_percent", pct_s),
                            ):
                                if receipt.get(k) != exp:
                                    math_err = f"{k} mismatch: receipt has {receipt.get(k)!r}, recomputed {exp!r}"
                                    break
                            if math_err is None and receipt.get("formula") != exp_formula:
                                math_err = "formula strings do not match recomputed arithmetic"
    checks.append({
        "name": "receipt_math",
        "passed": math_err is None,
        "detail": math_err or ("exact Decimal math and formulas verified" if receipt else "no savings_receipt in attestation"),
    })

    # 4. Provenance and freshness consistency
    prov_err: str | None = None
    issued_day = _parse_issued_day(attestation.get("issued_at"))
    if issued_day is None:
        prov_err = "issued_at is not a valid UTC timestamp"
    elif receipt is not None:
        if not isinstance(receipt, Mapping):
            prov_err = "savings_receipt must be an object"
        else:
            decision_day = _parse_iso_day(receipt.get("decision_date"))
            max_age = receipt.get("max_price_age_days")
            if decision_day is None:
                prov_err = "savings_receipt.decision_date is invalid"
            elif decision_day != issued_day:
                prov_err = f"decision_date {decision_day.isoformat()} does not match issued_at UTC day {issued_day.isoformat()}"
            elif type(max_age) is not int or max_age <= 0 or max_age > RECEIPT_MAX_PRICE_AGE_DAYS:
                prov_err = f"invalid max_price_age_days {max_age!r}"
            elif receipt.get("status") == "available":
                rates = receipt.get("rates")
                if not isinstance(rates, Mapping):
                    prov_err = "rates missing on available receipt"
                else:
                    v_dates: list[date] = []
                    for side in ("recommended", "baseline"):
                        entries = rates.get(side)
                        if not isinstance(entries, list) or not entries:
                            prov_err = f"rates.{side} is empty"
                            break
                        for entry in entries:
                            if not isinstance(entry, Mapping):
                                prov_err = f"rates.{side} entry is not an object"
                                break
                            if entry.get("unit") != PRICE_UNIT:
                                prov_err = f"rate {entry.get('facet')} unit {entry.get('unit')!r} != {PRICE_UNIT!r}"
                                break
                            if not isinstance(entry.get("record_id"), str) or not str(entry["record_id"]).strip():
                                prov_err = f"rate {entry.get('facet')} lacks record_id"
                                break
                            urls = entry.get("source_urls")
                            if not isinstance(urls, list) or not urls or not all(_valid_http_url(u) for u in urls):
                                prov_err = f"rate {entry.get('facet')} lacks valid http(s) source_urls"
                                break
                            v_day = _parse_iso_day(entry.get("verified_at"))
                            if v_day is None:
                                prov_err = f"rate {entry.get('facet')} lacks valid verified_at date"
                                break
                            age_days = (decision_day - v_day).days
                            if age_days < 0:
                                prov_err = f"rate {entry.get('facet')} verified_at {v_day.isoformat()} is after decision_date {decision_day.isoformat()}"
                                break
                            if age_days > max_age:
                                prov_err = f"rate {entry.get('facet')} verified_at {v_day.isoformat()} exceeds max_price_age_days ({max_age})"
                                break
                            eff_from = entry.get("effective_from")
                            if eff_from is not None:
                                ef = _parse_iso_day(eff_from)
                                if ef is None or decision_day < ef:
                                    prov_err = f"rate {entry.get('facet')} effective_from {eff_from!r} not active"
                                    break
                            eff_until = entry.get("effective_until")
                            if eff_until is not None:
                                eu = _parse_iso_day(eff_until)
                                if eu is None or decision_day > eu:
                                    prov_err = f"rate {entry.get('facet')} effective_until {eff_until!r} expired"
                                    break
                            v_dates.append(v_day)
                        if prov_err is not None:
                            break
                    if prov_err is None and receipt.get("price_as_of") != min(v_dates).isoformat():
                        prov_err = f"price_as_of {receipt.get('price_as_of')!r} != oldest verified_at {min(v_dates).isoformat()!r}"
    checks.append({
        "name": "provenance_freshness",
        "passed": prov_err is None,
        "detail": prov_err or "rate provenance, URLs, schedules, and freshness verified",
    })

    errors = [c["detail"] for c in checks if not c["passed"]]
    resolved_key_source: str | None = None
    if key_id is not None and key_id in public_keys:
        if key_sources is not None:
            resolved_key_source = key_sources.get(key_id, "supplied")
        else:
            resolved_key_source = "supplied"
    return {
        "ok": not errors,
        "key_id": key_id,
        "key_source": resolved_key_source,
        "decision_id": attestation.get("decision_id") if isinstance(attestation.get("decision_id"), str) else None,
        "receipt_status": receipt.get("status") if isinstance(receipt, Mapping) and isinstance(receipt.get("status"), str) else None,
        "checks": checks,
        "errors": errors,
    }
