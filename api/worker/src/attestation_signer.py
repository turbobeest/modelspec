"""Async WebCrypto Ed25519 attestation signing for the Cloudflare Worker (MODEL-695, REV-8).

Uses ``js.crypto.subtle`` (``Ed25519``) on Workers, matching ``cdp_auth.py``,
and falls back to pure-Python RFC 8032 signing only in CPython environments
where ``js`` is unavailable (tests). Never signs an unverified or sandbox
snapshot, and never commits or logs any private key material.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import access

from decision.attestation import (
    ATTESTATION_KEY_ENV,
    ATTESTATION_KEY_ID_ENV,
    AttestationError,
    attach_signature,
    attestation_key_id,
    decision_digest,
    ed25519_pkcs8,
    ed25519_public_key_from_seed,
    ed25519_sign,
    parse_ed25519_seed,
    signing_message,
)

SAVINGS_RECEIPT_FLAG = "SAVINGS_RECEIPT_ENABLED"

AsyncSignFn = Callable[[bytes, bytes], Awaitable[bytes]]

#: Per-isolate cache of parsed Ed25519 seed, public key, default key_id, and PKCS#8 DER.
#: Keyed by SHA-256 of the raw env string so scalar multiplication runs once per isolate.
_KEY_CACHE: dict[bytes, tuple[bytes, bytes, str, bytes]] = {}
_MAX_KEY_CACHE = 4


def savings_receipt_enabled(env: Any) -> bool:
    """Whether ``SAVINGS_RECEIPT_ENABLED`` is switched on in this environment."""
    return access.enforcement(getattr(env, SAVINGS_RECEIPT_FLAG, None))


def _env_str(env: Any, name: str) -> str:
    return str(getattr(env, name, "") or "").strip()


def _cached_key_material(raw_key: str) -> tuple[bytes, bytes, str, bytes]:
    digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
    cached = _KEY_CACHE.get(digest)
    if cached is not None:
        return cached
    seed = parse_ed25519_seed(raw_key)
    pub = ed25519_public_key_from_seed(seed)
    default_key_id = attestation_key_id(pub)
    pkcs8 = ed25519_pkcs8(seed)
    material = (seed, pub, default_key_id, pkcs8)
    if len(_KEY_CACHE) >= _MAX_KEY_CACHE:
        _KEY_CACHE.clear()
    _KEY_CACHE[digest] = material
    return material


def _u8(data: bytes):
    from js import Uint8Array

    view = Uint8Array.new(len(data))
    for i, byte in enumerate(data):
        view[i] = byte
    return view


def _from_buf(buf) -> bytes:
    from js import Uint8Array

    view = Uint8Array.new(buf)
    return bytes(int(view[i]) for i in range(int(view.length)))


async def webcrypto_ed25519_sign(pkcs8: bytes, message: bytes) -> bytes:
    """Sign ``message`` with Ed25519 via Workers WebCrypto ``js.crypto.subtle``."""
    from js import Object, crypto
    from pyodide.ffi import to_js

    import_alg = to_js({"name": "Ed25519"}, dict_converter=Object.fromEntries)
    try:
        key = await crypto.subtle.importKey(
            "pkcs8",
            _u8(pkcs8),
            import_alg,
            False,
            to_js(["sign"]),
        )
        sig = await crypto.subtle.sign("Ed25519", key, _u8(message))
    except Exception as exc:
        raise AttestationError("failed to sign decision attestation") from exc
    return _from_buf(sig)


async def sign_envelope(
    payload: Mapping[str, Any],
    env: Any,
    *,
    sign: AsyncSignFn | None = None,
) -> dict[str, Any]:
    """Return a signed REV-8 envelope on live verified snapshots, or unsigned on sandbox.

    Hard sandbox/unsigned guard (MODEL-695 §7.8): whenever
    ``snapshot_signature_verified`` is False (for example on ``test_`` sandbox
    keys or unsigned local runs), ``signature`` is unconditionally omitted even
    if ``MODELSPEC_ATTESTATION_ED25519_KEY`` is present in ``env``.

    Fail-closed live signing guard (MODEL-695 §7.1(a)): whenever
    ``snapshot_signature_verified`` is True, a missing/malformed signing key or
    signing failure raises ``AttestationError`` instead of emitting an unsigned
    live receipt.
    """
    unsigned = {k: v for k, v in payload.items() if k != "signature"}
    if not unsigned.get("snapshot_signature_verified"):
        return unsigned
    raw_key = _env_str(env, ATTESTATION_KEY_ENV)
    if not raw_key:
        raise AttestationError("MODELSPEC_ATTESTATION_ED25519_KEY is not configured")
    seed, _pub, default_key_id, pkcs8 = _cached_key_material(raw_key)
    key_id = _env_str(env, ATTESTATION_KEY_ID_ENV) or default_key_id
    message = signing_message(unsigned)
    if sign is not None:
        try:
            sig_bytes = await sign(pkcs8, message)
        except AttestationError:
            raise
        except Exception as exc:
            raise AttestationError("failed to sign decision attestation") from exc
    else:
        try:
            sig_bytes = await webcrypto_ed25519_sign(pkcs8, message)
        except ImportError:
            sig_bytes = ed25519_sign(seed, message)
    return attach_signature(unsigned, key_id=key_id, signature_bytes=sig_bytes)


async def reseal_if_mutated(
    body: dict[str, Any],
    env: Any,
    *,
    sign: AsyncSignFn | None = None,
) -> dict[str, Any]:
    """Recompute ``decision_digest`` and re-sign if a transport wrapper augmented ``body``.

    For example, ``x402.attach_exhausted`` attaches a top-level ``credits``
    notice on free-tier keyed responses after ``handle_decide`` returns. Keeping
    ``decision_digest`` aligned with the exact returned HTTP JSON ensures
    ``modelspec verify`` succeeds on every saved HTTP response.
    """
    attestation = body.get("attestation")
    if not isinstance(attestation, dict):
        return body
    current_digest = decision_digest(body)
    if attestation.get("decision_digest") == current_digest:
        return body
    updated = {**attestation, "decision_digest": current_digest}
    out = dict(body)
    out["attestation"] = await sign_envelope(updated, env, sign=sign)
    return out
