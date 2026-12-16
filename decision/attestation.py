"""REV-8 decision attestation envelope and offline verifier (MODEL-695).

Builds canonical, domain-separated Ed25519 decision attestation envelopes
(``domain: "modelspec.decision-attestation@1"``) that bind a Decision and its
optional REV-10 ``savings_receipt``, and verifies saved attestations completely
offline with zero network calls and zero third-party crypto dependencies.

Pure Python (stdlib + vendored ``decision`` / ``api.ranking.engine`` modules),
safe for both the Cloudflare Python Worker and the thin ``modelspec-dev`` CLI.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from decision.bands import BAND_PROBABILITY, THIN_INTERVAL_WIDTH

# Mirrors api.ranking.engine ranking floors without introducing a decision -> api import cycle
# (verified equal in tests/test_attestation.py).
_MIN_BENCHMARK_COUNT = 2
_MIN_BENCHMARK_COVERAGE = 0.50
from decision.contract import CITE_ONLY_WARNING, Decision
from decision.savings_receipt import (
    BASELINE_SOURCES,
    BILLING_MODES,
    CURRENCY,
    PRICE_UNIT,
    RECEIPT_MAX_PRICE_AGE_DAYS,
    RECEIPT_PERIODS,
    RECEIPT_STATUSES,
    RECEIPT_VERSION,
    UNAVAILABLE_REASONS,
    compute_exact_costs,
    decimal_from_raw,
    format_rate_decimal,
)
from decision.snapshot_loader import canonical_json

ENVELOPE_VERSION = "1.0"
ATTESTATION_DOMAIN = "modelspec.decision-attestation@1"
ATTESTATION_DOMAIN_PREFIX = b"modelspec.decision-attestation@1\x00"
ATTESTATION_ALG = "ed25519"
ATTESTATION_KEY_ENV = "MODELSPEC_ATTESTATION_ED25519_KEY"
ATTESTATION_KEY_ID_ENV = "MODELSPEC_ATTESTATION_KEY_ID"
ATTESTATION_KEYS_PATH = Path(__file__).with_name("attestation_keys.json")
RANKING_METHOD_VERSION = "decision-bands-v2.7"
EXPORT_SCHEMA_VERSION = "3.0"

#: RFC 8410 PKCS#8 DER prefix for a 32-byte Ed25519 private seed (OID 1.3.101.112).
ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


class AttestationError(ValueError):
    """Raised when an attestation key, envelope, or signature is invalid."""


# ── Pure-Python RFC 8032 Ed25519 (stdlib only, zero external crypto deps) ───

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


def _point_add(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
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


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _t = point
    z_inv = pow(z, _P - 2, _P)
    ax = (x * z_inv) % _P
    ay = (y * z_inv) % _P
    out = bytearray(ay.to_bytes(32, "little"))
    out[31] |= (ax & 1) << 7
    return bytes(out)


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


def ed25519_public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte RFC 8032 seed."""
    if len(seed) != 32:
        raise AttestationError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a_bytes = bytearray(h[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    a = int.from_bytes(a_bytes, "little")
    return _encode_point(_point_mul(_B, a))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Sign ``message`` with a 32-byte Ed25519 seed per RFC 8032 §5.1.6."""
    if len(seed) != 32:
        raise AttestationError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a_bytes = bytearray(h[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    a = int.from_bytes(a_bytes, "little")
    prefix = h[32:]
    pub = _encode_point(_point_mul(_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _encode_point(_point_mul(_B, r))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_bytes + s.to_bytes(32, "little")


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


def parse_ed25519_seed(raw: bytes | str) -> bytes:
    """Parse a 32-byte Ed25519 private seed from raw bytes, base64, 64-byte seed||pub, or PKCS#8 PEM/DER."""
    if isinstance(raw, bytes):
        data = raw
        if data.lstrip().startswith(b"-----BEGIN"):
            return parse_ed25519_seed(data.decode("ascii"))
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise AttestationError("attestation Ed25519 key is empty")
        if "BEGIN PRIVATE KEY" in text.upper():
            lines = [
                line.strip()
                for line in text.replace("\\n", "\n").splitlines()
                if line.strip() and not line.strip().startswith("-----")
            ]
            try:
                data = base64.b64decode("".join(lines), validate=True)
            except ValueError as exc:
                raise AttestationError("invalid Ed25519 PKCS#8 PEM") from exc
        else:
            try:
                data = base64.b64decode(text, validate=True)
            except ValueError as exc:
                raise AttestationError("invalid base64 Ed25519 key") from exc
    else:
        raise AttestationError("attestation Ed25519 key must be bytes or str")

    if len(data) == 32:
        return data
    if len(data) == 64:
        return data[:32]
    if len(data) == 48 and data.startswith(ED25519_PKCS8_PREFIX):
        return data[16:]
    raise AttestationError("unsupported Ed25519 private key encoding")


def ed25519_pkcs8(seed: bytes) -> bytes:
    """Wrap a 32-byte Ed25519 seed in RFC 8410 PKCS#8 DER for WebCrypto importKey."""
    if len(seed) != 32:
        raise AttestationError("Ed25519 seed must be 32 bytes")
    return ED25519_PKCS8_PREFIX + seed


def attestation_key_id(public_key: bytes) -> str:
    """Deterministic key ID for a 32-byte Ed25519 attestation public key."""
    if len(public_key) != 32:
        raise AttestationError("Ed25519 public key must be 32 bytes")
    return "ed25519-attest-" + hashlib.sha256(public_key).hexdigest()[:16]


def load_attestation_public_keys(path: str | Path | None = None) -> dict[str, bytes]:
    """Read pinned Ed25519 attestation public keys from JSON."""
    target = ATTESTATION_KEYS_PATH if path is None else Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AttestationError(f"could not read pinned attestation keys: {exc}") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("format") != "modelspec.attestation-keys"
        or raw.get("version") != 1
        or not isinstance(raw.get("keys"), list)
    ):
        raise AttestationError("pinned attestation key set has an invalid format")
    keys: dict[str, bytes] = {}
    for row in raw["keys"]:
        try:
            if row["alg"] != ATTESTATION_ALG:
                raise ValueError("unsupported algorithm")
            key_id = str(row["key_id"])
            public = base64.b64decode(row["public_key"], validate=True)
            if not key_id or len(public) != 32 or key_id in keys:
                raise ValueError("invalid key entry")
        except (KeyError, TypeError, ValueError) as exc:
            raise AttestationError("pinned attestation key set contains an invalid key") from exc
        keys[key_id] = public
    return keys


# ── Envelope construction & signing boundary ────────────────────────────────


def floors_hash() -> str:
    """SHA-256 commitment over the immutable ranking and banding floors."""
    floors = {
        "band_probability": BAND_PROBABILITY,
        "min_benchmark_count": _MIN_BENCHMARK_COUNT,
        "min_benchmark_coverage": _MIN_BENCHMARK_COVERAGE,
        "thin_interval_width": THIN_INTERVAL_WIDTH,
    }
    return "sha256:" + hashlib.sha256(canonical_json(floors)).hexdigest()


def decision_digest(response_body: Mapping[str, Any]) -> str:
    """SHA-256 of canonical ``base_decision`` (excluding ``attestation`` and ``savings_receipt``)."""
    base = {
        k: v
        for k, v in response_body.items()
        if k not in ("attestation", "savings_receipt")
    }
    return "sha256:" + hashlib.sha256(canonical_json(base)).hexdigest()


def signing_message(payload: Mapping[str, Any]) -> bytes:
    """Exact domain-separated bytes signed by the REV-8 Ed25519 attestation key."""
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    return ATTESTATION_DOMAIN_PREFIX + canonical_json(unsigned)


def _format_issued_at(issued_at: datetime | str) -> str:
    if isinstance(issued_at, str):
        parsed = datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
        utc_dt = parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    else:
        utc_dt = issued_at.astimezone(UTC) if issued_at.tzinfo is not None else issued_at.replace(tzinfo=UTC)
    return utc_dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _evidence_basis(decision: Decision, snapshot: Any) -> dict[str, Any]:
    has_single = (
        decision.status == "answered"
        and decision.bands is not None
        and decision.answer is not None
        and decision.answer.kind == "separated"
        and bool(decision.bands.best)
    )
    if not has_single:
        return {"recommended": None}
    entry = decision.bands.best[0]  # type: ignore[union-attr]
    ref = entry.offering
    offering_id = (
        f"{ref.provider}/{ref.model}/{ref.region}/{ref.tier}"
        if ref.provider is not None
        else ref.model
    )
    verified_benches: set[str] = set()
    direct_benches: set[str] = set()
    direct_fn = getattr(snapshot, "direct_for", None)
    for bench_id in getattr(snapshot, "benchmark_ids", lambda: ())():
        try:
            rows = snapshot.evidence(entry.model, bench_id)
        except KeyError:
            continue
        for row in rows:
            if getattr(row, "verified", False) and not getattr(row, "cited", False):
                verified_benches.add(bench_id)
                if direct_fn is not None and direct_fn(bench_id):
                    direct_benches.add(bench_id)
    verified_count = len(verified_benches)
    direct_count = len(direct_benches)
    cite_only = (
        CITE_ONLY_WARNING in decision.warnings or CITE_ONLY_WARNING in entry.warnings
    )
    return {
        "recommended": {
            "model": entry.model,
            "offering_id": offering_id,
            "verified_benchmarks": verified_count,
            "direct_benchmarks": direct_count,
            "cite_only_inputs": bool(cite_only),
        }
    }


def build_attestation_payload(
    decision: Decision,
    response_body: Mapping[str, Any],
    snapshot: Any,
    *,
    issued_at: datetime,
    service_commit: str,
    savings_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an unsigned REV-8 attestation payload ready for optional Ed25519 signing."""
    eligibility_as_of = (
        snapshot.as_of.isoformat()
        if getattr(snapshot, "as_of", None) is not None
        else None
    )
    payload: dict[str, Any] = {
        "envelope_version": ENVELOPE_VERSION,
        "issued_at": _format_issued_at(issued_at),
        "decision_id": decision.decision_id,
        "spec_hash": decision.spec_hash,
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_content_hash": snapshot.content_hash,
        "snapshot_signature_verified": bool(getattr(snapshot, "signature_verified", False)),
        "build": {
            "commit": str(service_commit or "unknown"),
            "export_schema_version": EXPORT_SCHEMA_VERSION,
            "eligibility_as_of": eligibility_as_of,
        },
        "method": {
            "contract_version": decision.contract_version,
            "ranking_method_version": RANKING_METHOD_VERSION,
            "floors_hash": floors_hash(),
        },
        "evidence_basis": _evidence_basis(decision, snapshot),
        "decision_digest": decision_digest(response_body),
    }
    if savings_receipt is not None:
        payload["savings_receipt"] = dict(savings_receipt)
    return payload


def attach_signature(
    payload: Mapping[str, Any],
    *,
    key_id: str,
    signature_bytes: bytes,
) -> dict[str, Any]:
    """Attach a completed Ed25519 signature block, refusing unsigned/sandbox snapshots."""
    if not payload.get("snapshot_signature_verified"):
        raise AttestationError("refusing to sign an attestation whose snapshot signature is not verified")
    if len(signature_bytes) != 64:
        raise AttestationError("Ed25519 signature must be 64 bytes")
    signed = {k: v for k, v in payload.items() if k != "signature"}
    signed["signature"] = {
        "alg": ATTESTATION_ALG,
        "key_id": key_id,
        "domain": ATTESTATION_DOMAIN,
        "value": base64.b64encode(signature_bytes).decode("ascii"),
    }
    return signed


def sign_attestation_payload(
    payload: Mapping[str, Any],
    *,
    seed: bytes,
    key_id: str | None = None,
) -> dict[str, Any]:
    """Sign a REV-8 attestation payload synchronously in pure Python.

    Refuses to sign when ``snapshot_signature_verified`` is False (sandbox guard).
    """
    if not payload.get("snapshot_signature_verified"):
        raise AttestationError("refusing to sign an attestation whose snapshot signature is not verified")
    pub = ed25519_public_key_from_seed(seed)
    kid = key_id or attestation_key_id(pub)
    sig = ed25519_sign(seed, signing_message(payload))
    return attach_signature(payload, key_id=kid, signature_bytes=sig)


# ── Offline verification (all 4 deterministic checks, zero network calls) ───


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class VerificationReport:
    ok: bool
    checks: tuple[CheckResult, ...]
    key_id: str | None = None
    decision_id: str | None = None
    receipt_status: str | None = None
    errors: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "key_id": self.key_id,
            "decision_id": self.decision_id,
            "receipt_status": self.receipt_status,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail}
                for c in self.checks
            ],
            "errors": list(self.errors),
        }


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
    text = issued_at.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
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


def _check_signature(
    attestation: Mapping[str, Any],
    public_keys: Mapping[str, bytes],
) -> tuple[CheckResult, str | None]:
    if attestation.get("envelope_version") != ENVELOPE_VERSION:
        return (
            CheckResult(
                "signature",
                False,
                f"unsupported envelope_version {attestation.get('envelope_version')!r}",
            ),
            None,
        )
    sig = attestation.get("signature")
    if not isinstance(sig, Mapping):
        return CheckResult("signature", False, "attestation is unsigned (signature omitted)"), None
    key_id = sig.get("key_id")
    if not isinstance(key_id, str) or not key_id:
        return CheckResult("signature", False, "signature.key_id is missing"), None
    if sig.get("alg") != ATTESTATION_ALG:
        return (
            CheckResult("signature", False, f"unsupported signature.alg {sig.get('alg')!r}"),
            key_id,
        )
    if sig.get("domain") != ATTESTATION_DOMAIN:
        return (
            CheckResult("signature", False, f"unexpected signature.domain {sig.get('domain')!r}"),
            key_id,
        )
    pub = public_keys.get(key_id)
    if pub is None:
        return (
            CheckResult("signature", False, f"unknown signing key_id {key_id!r}"),
            key_id,
        )
    raw_val = sig.get("value")
    if not isinstance(raw_val, str) or not raw_val:
        return CheckResult("signature", False, "signature.value is missing"), key_id
    try:
        sig_bytes = base64.b64decode(raw_val, validate=True)
    except ValueError:
        return CheckResult("signature", False, "signature.value is not valid base64"), key_id
    msg = signing_message(attestation)
    if not ed25519_verify(pub, msg, sig_bytes):
        return (
            CheckResult("signature", False, "Ed25519 signature verification failed"),
            key_id,
        )
    return CheckResult("signature", True, f"verified Ed25519 signature with key {key_id}"), key_id


def _check_decision_binding(
    attestation: Mapping[str, Any],
    decision_doc: Mapping[str, Any] | None,
) -> CheckResult:
    if attestation.get("snapshot_signature_verified") is not True:
        return CheckResult(
            "decision_binding",
            False,
            "snapshot_signature_verified is not true (unsigned or sandbox snapshot)",
        )
    receipt = attestation.get("savings_receipt")
    if isinstance(receipt, Mapping) and receipt.get("status") == "available":
        basis_rec = (attestation.get("evidence_basis") or {}).get("recommended")
        rec_block = receipt.get("recommended")
        if (
            not isinstance(basis_rec, Mapping)
            or not isinstance(rec_block, Mapping)
            or basis_rec.get("offering_id") != rec_block.get("offering_id")
        ):
            return CheckResult(
                "decision_binding",
                False,
                "savings_receipt.recommended.offering_id does not match evidence_basis.recommended.offering_id",
            )
    if decision_doc is not None:
        expected_digest = decision_digest(decision_doc)
        if attestation.get("decision_digest") != expected_digest:
            return CheckResult(
                "decision_binding",
                False,
                "decision_digest does not match canonical base decision JSON",
            )
        if decision_doc.get("decision_id") != attestation.get("decision_id"):
            return CheckResult(
                "decision_binding",
                False,
                "decision_id mismatch between decision JSON and attestation",
            )
        if decision_doc.get("spec_hash") != attestation.get("spec_hash"):
            return CheckResult(
                "decision_binding",
                False,
                "spec_hash mismatch between decision JSON and attestation",
            )
        if decision_doc.get("snapshot") != attestation.get("snapshot_id"):
            return CheckResult(
                "decision_binding",
                False,
                "snapshot mismatch between decision JSON and attestation",
            )
        if "savings_receipt" in decision_doc:
            if decision_doc["savings_receipt"] != receipt:
                return CheckResult(
                    "decision_binding",
                    False,
                    "top-level savings_receipt mirror does not match attestation.savings_receipt",
                )
    return CheckResult("decision_binding", True, "decision binding and mirror consistency verified")


def _check_receipt_math(attestation: Mapping[str, Any]) -> CheckResult:
    receipt = attestation.get("savings_receipt")
    if receipt is None:
        return CheckResult("receipt_math", True, "no savings_receipt in attestation")
    if not isinstance(receipt, Mapping):
        return CheckResult("receipt_math", False, "savings_receipt must be an object")
    if receipt.get("receipt_version") != RECEIPT_VERSION:
        return CheckResult(
            "receipt_math",
            False,
            f"unsupported receipt_version {receipt.get('receipt_version')!r}",
        )
    if receipt.get("currency") != CURRENCY:
        return CheckResult("receipt_math", False, f"unexpected currency {receipt.get('currency')!r}")
    status = receipt.get("status")
    if status not in RECEIPT_STATUSES:
        return CheckResult("receipt_math", False, f"invalid status {status!r}")
    billing_mode = receipt.get("billing_mode")
    if billing_mode not in BILLING_MODES:
        return CheckResult("receipt_math", False, f"invalid billing_mode {billing_mode!r}")
    period = receipt.get("period")
    if period not in RECEIPT_PERIODS:
        return CheckResult("receipt_math", False, f"invalid period {period!r}")
    baseline = receipt.get("baseline")
    if not isinstance(baseline, Mapping) or baseline.get("source") not in BASELINE_SOURCES:
        return CheckResult("receipt_math", False, "invalid baseline.source")

    if status == "unavailable":
        if receipt.get("unavailable_reason") not in UNAVAILABLE_REASONS:
            return CheckResult(
                "receipt_math",
                False,
                f"invalid unavailable_reason {receipt.get('unavailable_reason')!r}",
            )
        for field_name in (
            "recommended_cost_usd",
            "baseline_cost_usd",
            "savings_usd",
            "savings_percent",
            "price_as_of",
            "rates",
            "formula",
        ):
            if receipt.get(field_name) is not None:
                return CheckResult(
                    "receipt_math",
                    False,
                    f"unavailable receipt must have {field_name}=null",
                )
        return CheckResult("receipt_math", True, "unavailable receipt fields are strictly null")

    # status == "available"
    if receipt.get("unavailable_reason") is not None or receipt.get("unavailable_detail") is not None:
        return CheckResult(
            "receipt_math", False, "available receipt must have null unavailable_reason/detail"
        )
    vol = receipt.get("volume")
    if not isinstance(vol, Mapping):
        return CheckResult("receipt_math", False, "volume must be an object")
    try:
        n_in = vol["input_tokens"]
        n_out = vol["output_tokens"]
        n_cache = vol.get("cached_input_tokens", 0)
        if any(type(x) is not int or x < 0 for x in (n_in, n_out, n_cache)):
            raise ValueError("non-integer token count")
    except (KeyError, ValueError):
        return CheckResult("receipt_math", False, "invalid volume token counts")
    if n_in + n_out + n_cache <= 0:
        return CheckResult("receipt_math", False, "available receipt cannot have zero total volume")
    if billing_mode == "batch" and n_cache > 0:
        return CheckResult("receipt_math", False, "batch receipt cannot have cached_input_tokens > 0")

    rates = receipt.get("rates")
    if not isinstance(rates, Mapping):
        return CheckResult("receipt_math", False, "rates must be an object")
    expected_facets = (
        ("offering.price.batch_input", "offering.price.batch_output")
        if billing_mode == "batch"
        else (
            ("offering.price.input", "offering.price.output", "offering.price.cached_input")
            if n_cache > 0
            else ("offering.price.input", "offering.price.output")
        )
    )

    parsed_rates: dict[str, dict[str, Decimal]] = {}
    for side in ("recommended", "baseline"):
        entries = rates.get(side)
        if not isinstance(entries, list):
            return CheckResult("receipt_math", False, f"rates.{side} must be a list")
        by_facet: dict[str, Decimal] = {}
        for entry in entries:
            if not isinstance(entry, Mapping):
                return CheckResult("receipt_math", False, f"rates.{side} contains non-object entry")
            facet_id = entry.get("facet")
            raw_val = entry.get("value_usd_per_1m_tokens")
            if not isinstance(facet_id, str) or not isinstance(raw_val, str):
                return CheckResult("receipt_math", False, f"rates.{side} missing facet or decimal rate")
            try:
                dec = decimal_from_raw(raw_val)
            except ValueError as exc:
                return CheckResult("receipt_math", False, f"rates.{side}[{facet_id}]: {exc}")
            if format_rate_decimal(dec) != raw_val:
                return CheckResult(
                    "receipt_math",
                    False,
                    f"rates.{side}[{facet_id}] value {raw_val!r} is not canonical fixed-point",
                )
            if facet_id in by_facet:
                return CheckResult("receipt_math", False, f"duplicate facet {facet_id!r} in rates.{side}")
            by_facet[facet_id] = dec
        if tuple(by_facet.keys()) != expected_facets and set(by_facet.keys()) != set(expected_facets):
            return CheckResult(
                "receipt_math",
                False,
                f"rates.{side} facets {sorted(by_facet)} do not match required {list(expected_facets)}",
            )
        parsed_rates[side] = by_facet

    rec_str, base_str, sav_str, pct_str, expected_formula = compute_exact_costs(
        billing_mode=billing_mode,
        input_tokens=n_in,
        output_tokens=n_out,
        cached_input_tokens=n_cache,
        recommended_rates=parsed_rates["recommended"],
        baseline_rates=parsed_rates["baseline"],
    )
    for key, expected in (
        ("recommended_cost_usd", rec_str),
        ("baseline_cost_usd", base_str),
        ("savings_usd", sav_str),
        ("savings_percent", pct_str),
    ):
        if receipt.get(key) != expected:
            return CheckResult(
                "receipt_math",
                False,
                f"{key} mismatch: receipt has {receipt.get(key)!r}, recomputed {expected!r}",
            )
    if receipt.get("formula") != expected_formula:
        return CheckResult(
            "receipt_math",
            False,
            "formula strings do not match recomputed arithmetic",
        )
    return CheckResult("receipt_math", True, "exact Decimal math and formulas verified")


def _check_provenance_and_freshness(
    attestation: Mapping[str, Any],
    snapshot: Any = None,
) -> CheckResult:
    issued_day = _parse_issued_day(attestation.get("issued_at"))
    if issued_day is None:
        return CheckResult("provenance_freshness", False, "issued_at is not a valid UTC timestamp")
    receipt = attestation.get("savings_receipt")
    if receipt is None:
        return CheckResult("provenance_freshness", True, "no savings_receipt in attestation")
    if not isinstance(receipt, Mapping):
        return CheckResult("provenance_freshness", False, "savings_receipt must be an object")
    decision_day = _parse_iso_day(receipt.get("decision_date"))
    if decision_day is None:
        return CheckResult("provenance_freshness", False, "savings_receipt.decision_date is invalid")
    if decision_day != issued_day:
        return CheckResult(
            "provenance_freshness",
            False,
            f"decision_date {decision_day.isoformat()} does not match issued_at UTC day {issued_day.isoformat()}",
        )
    max_age = receipt.get("max_price_age_days")
    if type(max_age) is not int or max_age <= 0 or max_age > RECEIPT_MAX_PRICE_AGE_DAYS:
        return CheckResult(
            "provenance_freshness",
            False,
            f"invalid max_price_age_days {max_age!r}",
        )
    if receipt.get("status") != "available":
        return CheckResult("provenance_freshness", True, "unavailable receipt date consistency verified")

    rates = receipt.get("rates")
    if not isinstance(rates, Mapping):
        return CheckResult("provenance_freshness", False, "rates missing on available receipt")

    verified_dates: list[date] = []
    for side in ("recommended", "baseline"):
        entries = rates.get(side)
        if not isinstance(entries, list) or not entries:
            return CheckResult("provenance_freshness", False, f"rates.{side} is empty")
        cid = (receipt.get(side) or {}).get("offering_id")
        for entry in entries:
            if not isinstance(entry, Mapping):
                return CheckResult("provenance_freshness", False, f"rates.{side} entry is not an object")
            if entry.get("unit") != PRICE_UNIT:
                return CheckResult(
                    "provenance_freshness",
                    False,
                    f"rate {entry.get('facet')} unit {entry.get('unit')!r} != {PRICE_UNIT!r}",
                )
            rid = entry.get("record_id")
            if not isinstance(rid, str) or not rid.strip():
                return CheckResult("provenance_freshness", False, f"rate {entry.get('facet')} lacks record_id")
            urls = entry.get("source_urls")
            if not isinstance(urls, list) or not urls or not all(_valid_http_url(u) for u in urls):
                return CheckResult(
                    "provenance_freshness",
                    False,
                    f"rate {entry.get('facet')} lacks valid http(s) source_urls",
                )
            v_day = _parse_iso_day(entry.get("verified_at"))
            if v_day is None:
                return CheckResult(
                    "provenance_freshness",
                    False,
                    f"rate {entry.get('facet')} lacks valid verified_at date",
                )
            age_days = (decision_day - v_day).days
            if age_days < 0:
                return CheckResult(
                    "provenance_freshness",
                    False,
                    f"rate {entry.get('facet')} verified_at {v_day.isoformat()} is after "
                    f"decision_date {decision_day.isoformat()}",
                )
            if age_days > max_age:
                return CheckResult(
                    "provenance_freshness",
                    False,
                    f"rate {entry.get('facet')} verified_at {v_day.isoformat()} exceeds "
                    f"max_price_age_days ({max_age}) on {decision_day.isoformat()}",
                )
            eff_from = entry.get("effective_from")
            if eff_from is not None:
                eff_from_day = _parse_iso_day(eff_from)
                if eff_from_day is None or decision_day < eff_from_day:
                    return CheckResult(
                        "provenance_freshness",
                        False,
                        f"rate {entry.get('facet')} effective_from {eff_from!r} not active on {decision_day.isoformat()}",
                    )
            eff_until = entry.get("effective_until")
            if eff_until is not None:
                eff_until_day = _parse_iso_day(eff_until)
                if eff_until_day is None or decision_day > eff_until_day:
                    return CheckResult(
                        "provenance_freshness",
                        False,
                        f"rate {entry.get('facet')} effective_until {eff_until!r} expired before {decision_day.isoformat()}",
                    )
            verified_dates.append(v_day)
            if snapshot is not None and isinstance(cid, str):
                if attestation.get("snapshot_content_hash") != getattr(snapshot, "content_hash", None):
                    return CheckResult(
                        "provenance_freshness",
                        False,
                        "snapshot_content_hash does not match supplied snapshot",
                    )
                fv = snapshot.fact(cid, str(entry.get("facet")))
                if getattr(fv, "record_id", None) != rid:
                    return CheckResult(
                        "provenance_freshness",
                        False,
                        f"snapshot record_id mismatch for {cid} {entry.get('facet')}",
                    )
                if format_rate_decimal(fv.value) != entry.get("value_usd_per_1m_tokens"):
                    return CheckResult(
                        "provenance_freshness",
                        False,
                        f"snapshot rate mismatch for {cid} {entry.get('facet')}",
                    )

    expected_as_of = min(verified_dates).isoformat()
    if receipt.get("price_as_of") != expected_as_of:
        return CheckResult(
            "provenance_freshness",
            False,
            f"price_as_of {receipt.get('price_as_of')!r} != oldest verified_at {expected_as_of!r}",
        )
    return CheckResult("provenance_freshness", True, "rate provenance, URLs, schedules, and freshness verified")


def verify_attestation(
    document: Mapping[str, Any],
    *,
    public_keys: Mapping[str, bytes] | None = None,
    decision: Mapping[str, Any] | None = None,
    snapshot: Any = None,
) -> VerificationReport:
    """Run all 4 deterministic offline REV-8 + REV-10 verification checks.

    ``document`` may be either a standalone attestation envelope or a full
    ``/v1/decide`` response containing an ``"attestation"`` field (in which
    case ``decision`` defaults to ``document``).
    """
    if not isinstance(document, Mapping):
        err = "attestation input must be a JSON object"
        return VerificationReport(
            ok=False,
            checks=(CheckResult("signature", False, err),),
            errors=(err,),
        )
    if "attestation" in document and isinstance(document.get("attestation"), Mapping):
        attestation: Mapping[str, Any] = document["attestation"]
        decision_doc: Mapping[str, Any] | None = document if decision is None else decision
    else:
        attestation = document
        decision_doc = decision

    keys = load_attestation_public_keys() if public_keys is None else dict(public_keys)
    c1, key_id = _check_signature(attestation, keys)
    c2 = _check_decision_binding(attestation, decision_doc)
    c3 = _check_receipt_math(attestation)
    c4 = _check_provenance_and_freshness(attestation, snapshot=snapshot)
    checks = (c1, c2, c3, c4)
    errors = tuple(c.detail for c in checks if not c.passed)
    receipt = attestation.get("savings_receipt")
    receipt_status = receipt.get("status") if isinstance(receipt, Mapping) else None
    decision_id = attestation.get("decision_id") if isinstance(attestation.get("decision_id"), str) else None
    return VerificationReport(
        ok=not errors,
        checks=checks,
        key_id=key_id,
        decision_id=decision_id,
        receipt_status=receipt_status if isinstance(receipt_status, str) else None,
        errors=errors,
    )
