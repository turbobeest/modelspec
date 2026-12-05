"""Operator-only writes of a key's authoritative state (MODEL-627).

An access module: it writes only key records (`access_keys.KeyRecord`, the
fields the privacy statement lists) to ACCESS and key state to the ledger.

The operator scripts `scripts/issue_api_key.py` and `scripts/revoke_api_key.py`
call `POST /internal/keys/state` so a key they issue or revoke is written to
the ledger Durable Object first (the authoritative key state, MODEL-619) and to
the ACCESS KV cache second, the same order as `access_keys.store`.

The route exists only while the Worker secret named by `SECRET_VAR` is set.
Unset or empty, it answers 404 like any unknown path. A request without the
secret as its bearer token gets 401. With no ledger bound it answers 503 and
writes nothing. It is not listed in `entry.ACCEPTED_ENDPOINTS` or the public
API description: no client but the operator scripts calls it.
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass, replace
from typing import Any

import access_config
import access_keys
import body_json
from access_keys import storage_name_from_fingerprint
from access_kv import StoreNotConfigured

#: The Worker secret that authorises this route. Its value is never logged,
#: echoed or stored by the Worker.
SECRET_VAR = "OPERATOR_KEY_SECRET"
PATH = "/internal/keys/state"
#: A key record is well under 1 KiB; anything larger is not from the scripts.
MAX_BODY_BYTES = 4096
#: What `retire_key_state` records as the reason on the authoritative row.
RETIRED_BY = "operator"

_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class Outcome:
    status: int
    body: dict[str, Any]


def configured_secret(env: Any) -> str | None:
    """The operator secret, or None when it is unset or blank."""
    value = str(getattr(env, SECRET_VAR, "") or "").strip()
    return value or None


def authorised(authorization: str | None, secret: str | None) -> bool:
    """True only for `Bearer <secret>`, compared in constant time."""
    if not secret or not authorization:
        return False
    scheme, separator, value = str(authorization).partition(" ")
    value = value.strip()
    return (
        separator == " "
        and scheme.casefold() == "bearer"
        and value.isascii()
        and secret.isascii()
        and hmac.compare_digest(value.encode(), secret.encode())
    )


def _error(status: int, code: str, message: str) -> Outcome:
    return Outcome(status, {"error": {"code": code, "message": message}})


def _fingerprint(value: Any) -> str | None:
    if isinstance(value, str) and len(value) == 64 and set(value) <= _HEX:
        return value
    return None


async def _issue(kv: Any, authority: Any, fingerprint_hex: str, raw: Any,
                 policy: access_config.AccessPolicy) -> Outcome:
    if not isinstance(raw, dict):
        return _error(400, "invalid_request", "record must be an object")
    try:
        record = access_keys.KeyRecord.from_json(json.dumps(raw))
    except access_keys.StoredKeyError:
        return _error(400, "invalid_request", "record is not a key record")
    if record.key_id != fingerprint_hex[: access_keys.KEY_ID_LENGTH]:
        return _error(400, "invalid_request", "record key_id does not match the fingerprint")
    if raw.get("active") is not True or record.active is not True:
        return _error(400, "invalid_request", "a new key record must be active")
    try:
        policy.tier(record.tier)
    except access_config.PolicyError:
        return _error(400, "invalid_request", "record tier is not in the tier table")
    fields = access_keys.authoritative_fields(record)
    # A key already known is never rewritten here, so this route cannot bring
    # a revoked key back. The one exception is the same request sent again
    # after a stop between the two writes: the ledger row is this exact,
    # active record, so only the cache is finished.
    try:
        cached = await access_keys.lookup_fingerprint(kv, fingerprint_hex)
    except access_keys.StoredKeyError:
        # Something is stored under this name; it is never overwritten here.
        return _error(409, "key_exists", "a key with this fingerprint already exists")
    except Exception:
        return _error(503, "key_state_unavailable", "the key cache could not be read")
    if cached is not None:
        row = await access_keys.authoritative(authority, fingerprint_hex)
        if row == fields and cached.to_json() == record.to_json():
            return Outcome(200, {"issued": True, "key_id": record.key_id,
                                 "cache_written": True})
        return _error(409, "key_exists", "a key with this fingerprint already exists")
    if not await authority.create_key_state(fingerprint_hex, fields):
        row = await access_keys.authoritative(authority, fingerprint_hex)
        if row != fields:
            return _error(409, "key_exists", "a key with this fingerprint already exists")
    try:
        await kv.put(storage_name_from_fingerprint(fingerprint_hex),
                     json.dumps(record.to_json()))
    except Exception:
        # The key is stored where it counts: the gate serves a key the cache
        # has not seen from its ledger row (access_keys.resolve).
        return Outcome(200, {"issued": True, "key_id": record.key_id,
                             "cache_written": False})
    return Outcome(200, {"issued": True, "key_id": record.key_id, "cache_written": True})


async def _revoke(kv: Any, authority: Any, fingerprint_hex: str) -> Outcome:
    key_id = fingerprint_hex[: access_keys.KEY_ID_LENGTH]
    row = await access_keys.authoritative(authority, fingerprint_hex)
    # The cache is read but never allowed to stop the revocation: a cache
    # that cannot be read or holds a broken record still gets the ledger
    # written.
    cache_readable = True
    try:
        cached = await access_keys.lookup_fingerprint(kv, fingerprint_hex)
    except Exception:
        cached, cache_readable = None, False
    if row is None and cached is None and cache_readable:
        return _error(404, "key_not_found", "no key with this fingerprint")
    # One step in the ledger object: only `active` changes, whatever ran
    # before. The cache second, so a stop between the two leaves the key
    # revoked where it counts; the same request again finishes the cache.
    await authority.retire_key_state(fingerprint_hex, RETIRED_BY)
    if cached is not None and cached.active:
        try:
            await kv.put(storage_name_from_fingerprint(fingerprint_hex),
                         json.dumps(replace(cached, active=False).to_json()))
        except Exception:
            return _error(503, "cache_not_written",
                          "revoked in the key state; the cache was not updated; send it again")
    return Outcome(200, {"revoked": True, "key_id": key_id})


async def handle(*, method: str, authorization: str | None, request: Any,
                 secret: str | None, kv: Any, authority: Any,
                 load_policy: Any) -> Outcome:
    """Answer one call to `PATH`. The caller has already matched the path."""
    if secret is None:
        return _error(404, "not_found", f"no endpoint at {PATH}")
    if not authorised(authorization, secret):
        return _error(401, "unauthorised", "a valid operator secret is required")
    if method != "POST":
        return _error(405, "method_not_allowed", f"{PATH} takes POST, not {method}")
    if authority is None:
        return _error(503, "key_state_unavailable", "the authoritative key state is not bound")
    text = await body_json.read_text(request)
    if text is None:
        return _error(400, "invalid_request", "the body could not be read")
    if len(text.encode("utf-8")) > MAX_BODY_BYTES:
        return _error(413, "payload_too_large", f"the body is over {MAX_BODY_BYTES} bytes")
    try:
        payload = body_json.loads(text)
    except ValueError:
        return _error(400, "invalid_request", "the body is not valid JSON")
    if not isinstance(payload, dict):
        return _error(400, "invalid_request", "the body must be an object")
    fingerprint_hex = _fingerprint(payload.get("fingerprint"))
    if fingerprint_hex is None:
        return _error(400, "invalid_request",
                      "fingerprint must be 64 lowercase hexadecimal characters")
    action = payload.get("action")
    try:
        if action == "issue":
            try:
                policy = load_policy()
            except access_config.PolicyError:
                return _error(503, "access_policy_unavailable", "the tier table could not be read")
            return await _issue(kv, authority, fingerprint_hex, payload.get("record"), policy)
        if action == "revoke":
            return await _revoke(kv, authority, fingerprint_hex)
    except StoreNotConfigured:
        # Includes KeyStateUnavailable: a store that cannot be read or written.
        return _error(503, "key_state_unavailable", "the key state could not be written")
    return _error(400, "invalid_request", "action must be issue or revoke")
