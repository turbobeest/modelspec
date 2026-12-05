"""API keys: format, storage, lookup (MODEL-69).

The secret never reaches the store. A key is looked up by the SHA-256 of its
own bytes, so what is written to KV — both the name and the value — is
survivable in a leak: the record carries a tier, an owner and a short
fingerprint, and nothing that can be replayed against the endpoint.

That is also what makes "no key value is ever logged" a property of the design
rather than a rule to remember. There is no field on `KeyRecord` that holds the
secret, so an accidental `repr()` in a log line cannot print one, and
`tests/test_api_access.py` searches every log record, response body, header and
stored value for the secret it issued.

Two key shapes:

* `test_…` — the sandbox. Valid by construction, never looked up, never stored,
  so a sandbox request touches neither the key store nor the live data.
* `live_…` — issued, stored, metered. The prefix is configuration
  (`tiers.json`), not a literal in this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from access_config import AccessPolicy
from access_kv import StoreNotConfigured

#: How much of the fingerprint identifies a key in a log line or a support
#: conversation. 12 hex characters of SHA-256; it identifies, it does not
#: authenticate, and it cannot be walked back to the secret.
KEY_ID_LENGTH = 12

#: Bytes of entropy behind a live key.
SECRET_BYTES = 24

_STORE_PREFIX = "key:"


class StoredKeyError(ValueError):
    """Something is wrong with a stored record, not with the caller."""


class KeyStateUnavailable(StoreNotConfigured):
    """The authoritative key state could not be read, so the key is refused.

    A subclass of `StoreNotConfigured` so every caller that already refuses a
    key it cannot check (503, never served) refuses this one the same way.
    """


@dataclass(frozen=True)
class KeyRecord:
    """What is known about a key. Deliberately not the key.

    `owner` is whoever the key was issued to; MODEL-73 writes a billing
    reference there. `tier` names a row in the tier table, and is the only
    thing that decides what this key may do.
    """

    key_id: str
    tier: str
    owner: str
    created_at: str
    active: bool = True
    label: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "tier": self.tier,
            "owner": self.owner,
            "created_at": self.created_at,
            "active": self.active,
            "label": self.label,
        }

    @classmethod
    def from_json(cls, text: str) -> KeyRecord:
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise StoredKeyError(f"stored key record is not valid JSON: {exc}") from None
        if not isinstance(data, dict) or not data.get("tier"):
            raise StoredKeyError("stored key record carries no tier")
        return cls(
            key_id=str(data.get("key_id") or ""),
            tier=str(data["tier"]),
            owner=str(data.get("owner") or ""),
            created_at=str(data.get("created_at") or ""),
            active=bool(data.get("active", True)),
            label=str(data.get("label") or ""),
        )


def normalise(raw: str | None) -> str | None:
    """Trim a presented key, or `None` when there was not one."""
    if raw is None:
        return None
    value = str(raw).strip()
    return value or None


def fingerprint(key: str) -> str:
    """SHA-256 of the key. The only form of a key that is ever written down."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_id(key: str) -> str:
    """The short, loggable identifier for a key."""
    return fingerprint(key)[:KEY_ID_LENGTH]


def storage_name_from_fingerprint(fingerprint_hex: str) -> str:
    """The KV name a key's record lives under, given the hash we already stored."""
    return _STORE_PREFIX + fingerprint_hex


def storage_name(key: str) -> str:
    """The KV name a key's record lives under."""
    return storage_name_from_fingerprint(fingerprint(key))


def is_sandbox(key: str, policy: AccessPolicy) -> bool:
    """Is this a sandbox key? Decided by the configured prefix alone."""
    return key.startswith(policy.sandbox_prefix)


def extract(get_header: Any) -> str | None:
    """Read the key off the request headers.

    `Authorization: Bearer <key>` first, `X-API-Key: <key>` second. A key is
    never read from the query string: URLs are logged by everything they pass
    through, and a secret in one is a secret in somebody else's access log.
    """
    authorization = normalise(get_header("authorization"))
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            return normalise(value)
        return None
    return normalise(get_header("x-api-key"))


def mint(policy: AccessPolicy) -> str:
    """A fresh live key. The only place a secret is generated."""
    return f"{policy.live_prefix}{secrets.token_urlsafe(SECRET_BYTES)}"


#: What the authoritative row keeps: enough to refuse or serve a key. Not who
#: it was issued to, and not its label; those stay in the KV record.
AUTHORITATIVE_FIELDS = ("key_id", "tier", "created_at", "active")


def authoritative_fields(record: KeyRecord) -> dict[str, Any]:
    """The part of a key record the authoritative store holds."""
    data = record.to_json()
    return {name: data[name] for name in AUTHORITATIVE_FIELDS}


async def store(kv: Any, fingerprint_hex: str, record: KeyRecord, *,
                authority: Any = None) -> None:
    """Write a key record: the authoritative store first, then the KV cache.

    `authority` is the ledger Durable Object (or a stand-in with the same
    `save_key_state`). Writing it first means a failure between the two writes
    leaves the authoritative state correct and only the cache behind.
    """
    if authority is not None:
        await authority.save_key_state(fingerprint_hex, authoritative_fields(record))
    await kv.put(storage_name_from_fingerprint(fingerprint_hex),
                 json.dumps(record.to_json()))


async def authoritative(authority: Any, fingerprint_hex: str) -> dict[str, Any] | None:
    """The authoritative row for a key, or `None` when it has none.

    Any failure to read it is `KeyStateUnavailable`: the caller refuses the
    key rather than fall back to a cache that may be behind.
    """
    try:
        row = await authority.key_state(fingerprint_hex)
    except Exception as exc:  # the store is down, slow past its limit, or unbound
        raise KeyStateUnavailable(
            "the key state could not be read") from exc
    if not row:
        return None
    if not isinstance(row, dict):
        raise KeyStateUnavailable("the key state is not readable")
    return row


def _merge(cached: KeyRecord | None, row: dict[str, Any] | None) -> KeyRecord | None:
    """Combine the KV cache and the authoritative row. Revocation always wins."""
    if row is None:
        return cached
    if row.get("active") is False:
        if cached is not None:
            return replace(cached, active=False)
        # A tombstone may carry no tier: a revoked key needs none.
        return KeyRecord(key_id=str(row.get("key_id") or ""),
                         tier=str(row.get("tier") or "revoked"), owner="",
                         created_at=str(row.get("created_at") or ""), active=False)
    try:
        held = KeyRecord.from_json(json.dumps(row))
    except StoredKeyError:
        raise KeyStateUnavailable("the key state is not readable") from None
    if cached is None:
        return held
    if not held.active:
        return replace(cached, active=False)
    # Tier changes are written to the row as well, so the row's tier is current.
    return replace(cached, tier=held.tier)


async def resolve(kv: Any, key: str, *, authority: Any = None) -> KeyRecord | None:
    """The record behind a presented key, with the authoritative state applied.

    With no `authority` this is `lookup`. With one, the KV read and the
    authoritative read run together: a key revoked in either is revoked, and a
    key the cache has not seen yet is served from the authoritative record.
    """
    if authority is None:
        return await lookup(kv, key)
    cached, row = await asyncio.gather(
        lookup(kv, key), authoritative(authority, fingerprint(key)))
    return _merge(cached, row)


async def resolve_fingerprint(kv: Any, fingerprint_hex: str, *,
                              authority: Any = None) -> KeyRecord | None:
    """`resolve`, given the fingerprint already stored."""
    if authority is None:
        return await lookup_fingerprint(kv, fingerprint_hex)
    cached, row = await asyncio.gather(
        lookup_fingerprint(kv, fingerprint_hex),
        authoritative(authority, fingerprint_hex))
    return _merge(cached, row)


async def issue(kv: Any, *, tier: str, owner: str, now: datetime,
                policy: AccessPolicy, label: str = "",
                secret: str | None = None,
                authority: Any = None) -> tuple[str, KeyRecord]:
    """Create and store a key. Returns `(secret, record)`.

    The secret is returned to the caller once and never again: the store holds
    only its fingerprint. `secret` is injectable so a test can use a known
    value; nothing else should pass it.
    """
    policy.tier(tier)  # refuses here rather than at the caller's first request
    key = secret or mint(policy)
    record = KeyRecord(
        key_id=key_id(key), tier=tier, owner=owner,
        created_at=now.isoformat().replace("+00:00", "Z"), active=True, label=label,
    )
    await store(kv, fingerprint(key), record, authority=authority)
    return key, record


async def lookup(kv: Any, key: str) -> KeyRecord | None:
    """The record behind a presented key, or `None` if there is not one."""
    stored = await kv.get(storage_name(key))
    if stored is None:
        return None
    return KeyRecord.from_json(stored)


async def revoke(kv: Any, key: str, *, authority: Any = None) -> bool:
    """Mark a key inactive, keeping the record so the refusal can say why."""
    return await revoke_fingerprint(kv, fingerprint(key), authority=authority)


async def revoke_fingerprint(kv: Any, fingerprint_hex: str, *,
                             authority: Any = None) -> bool:
    """Revoke a stored key in both places. False when neither holds it.

    Writes again while either copy still says active, so a revocation that
    reached the authoritative store but not the cache is finished on retry.
    """
    cached = await lookup_fingerprint(kv, fingerprint_hex)
    row = (await authoritative(authority, fingerprint_hex)
           if authority is not None else None)
    held = _merge(None, row)
    if cached is None and held is None:
        return False
    if not (cached is not None and cached.active) and not (held is not None and held.active):
        return True
    base = cached if cached is not None else held
    assert base is not None
    await store(kv, fingerprint_hex, replace(base, active=False), authority=authority)
    return True


async def lookup_fingerprint(kv: Any, fingerprint_hex: str) -> KeyRecord | None:
    """The record stored under a fingerprint, or `None` if there is not one."""
    stored = await kv.get(storage_name_from_fingerprint(fingerprint_hex))
    if stored is None:
        return None
    return KeyRecord.from_json(stored)


async def set_tier(kv: Any, fingerprint_hex: str, tier: str, *,
                   policy: AccessPolicy, authority: Any = None) -> KeyRecord | None:
    """Move an issued key onto another row of the tier table.

    Used to downgrade a cancelled or failed subscription to free limits, and to
    restore the mapped tier after a later successful invoice. The key value
    does not change; only the record's `tier` does.

    Never revives a revoked key. The authoritative store changes the tier in
    one step of its own (`set_key_tier`) and never touches `active`; the cache
    is then written from the row that step returns, never from an earlier
    read here, and stays revoked if either copy says revoked. With no row
    there (a key from before the authoritative store), only the cache holds
    the key, as before.
    """
    policy.tier(tier)
    cached = await lookup_fingerprint(kv, fingerprint_hex)
    row = None
    if authority is not None:
        try:
            row = await authority.set_key_tier(fingerprint_hex, tier)
        except Exception as exc:
            raise KeyStateUnavailable("the key state could not be written") from exc
    if row:
        held = _merge(None, row)
        assert held is not None
        if cached is None:
            # The cache has no record here yet; the row alone is updated.
            return held
        updated = replace(cached, tier=held.tier,
                          active=held.active and cached.active)
    else:
        if cached is None:
            return None
        updated = replace(cached, tier=tier)
    await kv.put(storage_name_from_fingerprint(fingerprint_hex),
                 json.dumps(updated.to_json()))
    return updated
