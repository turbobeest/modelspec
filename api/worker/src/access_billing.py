"""Stripe billing records on the access index."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import access_keys as keys
import credits
from access_config import AccessPolicy, PolicyError, load_policy
from access_kv import CloudflareKV

_EVENT_PREFIX = "event:"
_SESSION_PREFIX = "session:"
_SUB_PREFIX = "sub:"
_KEYREF_PREFIX = "keyref:"

STATUS_ACTIVE = "active"
STATUS_INACTIVE = "inactive"


def _claim_secret(policy: AccessPolicy, nonce: str) -> str:
    """Derive the claim key from the nonce stored on the claim. The key is not stored."""
    digest = hmac.new(nonce.encode(), b"modelspec.claim", hashlib.sha256).hexdigest()
    return policy.live_prefix + digest


def event_name(event_id: str) -> str:
    return _EVENT_PREFIX + event_id


def session_name(session_id: str) -> str:
    return _SESSION_PREFIX + session_id


def subscription_name(subscription_id: str) -> str:
    return _SUB_PREFIX + subscription_id


def keyref_name(fingerprint_hex: str) -> str:
    return _KEYREF_PREFIX + fingerprint_hex


def _iso(now: datetime) -> str:
    return now.isoformat().replace("+00:00", "Z")


def _within_redelivery(since: str, now: datetime) -> bool:
    """Whether `now` is inside the redelivery window that opened at `since`."""
    return 0 <= credits._elapsed(since, now) <= credits.REDELIVERY_SECONDS


def _authority(ledger: Any) -> Any:
    """The ledger as the authoritative key state, or None when none is bound."""
    if ledger is None or isinstance(ledger, credits.UnboundLedger):
        return None
    return ledger


async def _still_live(kv: Any, ledger: Any, fingerprint_hex: str) -> bool:
    """A key may be shown again only while its row is active and it is unrotated.

    Claim and rotate run inside the ledger object, which reads the key row it
    wrote itself; a missing row is treated as revoked.
    """
    record = await keys.resolve_fingerprint(kv, fingerprint_hex, authority=ledger)
    if record is None or not record.active:
        return False
    moved = await ledger.rotation_state(credits.holder_from_fingerprint(fingerprint_hex))
    return moved is None


@dataclass(frozen=True)
class EventRecord:
    event_id: str
    type: str
    action: str
    processed_at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "event",
            "event_id": self.event_id,
            "type": self.type,
            "action": self.action,
            "processed_at": self.processed_at,
        }

    @classmethod
    def from_json(cls, text: str) -> EventRecord:
        data = json.loads(text)
        return cls(event_id=str(data.get("event_id") or ""),
                   type=str(data.get("type") or ""),
                   action=str(data.get("action") or ""),
                   processed_at=str(data.get("processed_at") or ""))


@dataclass(frozen=True)
class SessionRecord:
    """Checkout session → subscription or pack. Claimed once. No key material.

    `key_fingerprint` is the SHA-256 of an existing live key when Checkout was
    authenticated. Empty means the session is anonymous and claim may mint.
    """

    session_id: str
    subscription_id: str
    claimed: bool = False
    product_kind: str = "plan"
    price_id: str = ""
    credits: int = 0
    customer_id: str = ""
    key_fingerprint: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "session",
            "session_id": self.session_id,
            "subscription_id": self.subscription_id,
            "claimed": self.claimed,
            "product_kind": self.product_kind,
            "price_id": self.price_id,
            "credits": self.credits,
            "customer_id": self.customer_id,
            "key_fingerprint": self.key_fingerprint,
        }

    @classmethod
    def from_json(cls, text: str) -> SessionRecord:
        data = json.loads(text)
        return cls(session_id=str(data.get("session_id") or ""),
                   subscription_id=str(data.get("subscription_id") or ""),
                   claimed=bool(data.get("claimed", False)),
                   product_kind=str(data.get("product_kind") or "plan"),
                   price_id=str(data.get("price_id") or ""),
                   credits=int(data.get("credits") or 0),
                   customer_id=str(data.get("customer_id") or ""),
                   key_fingerprint=str(data.get("key_fingerprint") or ""))


@dataclass(frozen=True)
class ClaimResult:
    """What claim did. `issued` is the plaintext, only when a key was minted this call.

    This value is returned to the caller and is never written to ACCESS.
    """

    record: SubscriptionRecord
    issued: str = ""
    minted: bool = False
    consumed: bool = False
    attached: bool = False
    refunded: bool = False


@dataclass(frozen=True)
class KeyRef:
    """Fingerprint → subscription, so rotation can find the billing row."""

    fingerprint: str
    subscription_id: str

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "keyref",
            "fingerprint": self.fingerprint,
            "subscription_id": self.subscription_id,
        }

    @classmethod
    def from_json(cls, text: str) -> KeyRef:
        data = json.loads(text)
        return cls(fingerprint=str(data.get("fingerprint") or ""),
                   subscription_id=str(data.get("subscription_id") or ""))


@dataclass(frozen=True)
class SubscriptionRecord:
    """One Stripe subscription and the entitlement it currently carries.

    No key value. After claim, `key_fingerprint` / `key_id` name the issued
    key; until then they are empty and claim is what mints.
    """

    subscription_id: str
    customer_id: str
    price_id: str
    tier: str
    status: str
    key_fingerprint: str
    key_id: str
    created_at: str
    pending_monthly: int = 0
    pending_invoice_id: str = ""
    plan_name: str = ""
    plan_credits: int = 0
    subscription_status: str = ""
    subscription_updated_at: int = 0
    invoice_id: str = ""
    invoice_period_start: int = 0
    invoice_period_end: int = 0
    invoice_paid: bool = False
    canceled_at: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "subscription",
            "subscription_id": self.subscription_id,
            "customer_id": self.customer_id,
            "price_id": self.price_id,
            "tier": self.tier,
            "status": self.status,
            "key_fingerprint": self.key_fingerprint,
            "key_id": self.key_id,
            "created_at": self.created_at,
            "pending_monthly": self.pending_monthly,
            "pending_invoice_id": self.pending_invoice_id,
            "plan_name": self.plan_name,
            "plan_credits": self.plan_credits,
            "subscription_status": self.subscription_status,
            "subscription_updated_at": self.subscription_updated_at,
            "invoice_id": self.invoice_id,
            "invoice_period_start": self.invoice_period_start,
            "invoice_period_end": self.invoice_period_end,
            "invoice_paid": self.invoice_paid,
            "canceled_at": self.canceled_at,
        }

    @classmethod
    def from_json(cls, text: str) -> SubscriptionRecord:
        data = json.loads(text)
        return cls(
            subscription_id=str(data.get("subscription_id") or ""),
            customer_id=str(data.get("customer_id") or ""),
            price_id=str(data.get("price_id") or ""),
            tier=str(data.get("tier") or ""),
            status=str(data.get("status") or STATUS_ACTIVE),
            key_fingerprint=str(data.get("key_fingerprint") or ""),
            key_id=str(data.get("key_id") or ""),
            created_at=str(data.get("created_at") or ""),
            pending_monthly=int(data.get("pending_monthly") or 0),
            pending_invoice_id=str(data.get("pending_invoice_id") or ""),
            plan_name=str(data.get("plan_name") or ""),
            plan_credits=int(data.get("plan_credits") or 0),
            subscription_status=str(data.get("subscription_status") or ""),
            subscription_updated_at=int(data.get("subscription_updated_at") or 0),
            invoice_id=str(data.get("invoice_id") or ""),
            invoice_period_start=int(data.get("invoice_period_start") or 0),
            invoice_period_end=int(data.get("invoice_period_end") or 0),
            invoice_paid=bool(data.get("invoice_paid", False)),
            canceled_at=int(data.get("canceled_at") or 0),
        )


async def seen(kv: Any, event_id: str) -> bool:
    if not event_id:
        return False
    return await kv.get(event_name(event_id)) is not None


async def remember(kv: Any, event_id: str, type_: str, action: str, *,
                   now: datetime, policy: AccessPolicy) -> None:
    record = EventRecord(event_id=event_id, type=type_, action=action,
                         processed_at=_iso(now))
    ttl = policy.billing.event_ttl_seconds or None
    await kv.put(event_name(event_id), json.dumps(record.to_json()),
                 expiration_ttl=ttl)


async def load_subscription(kv: Any, subscription_id: str) -> SubscriptionRecord | None:
    stored = await kv.get(subscription_name(subscription_id))
    if stored is None:
        return None
    return SubscriptionRecord.from_json(stored)


async def load_session(kv: Any, session_id: str) -> SessionRecord | None:
    stored = await kv.get(session_name(session_id))
    if stored is None:
        return None
    return SessionRecord.from_json(stored)


async def _write_sub(kv: Any, record: SubscriptionRecord) -> None:
    await kv.put(subscription_name(record.subscription_id), json.dumps(record.to_json()))


_BINDING_PASSES = 4


async def _key_binding(ledger: Any, fingerprint: str) -> str:
    """Fingerprint the ledger recorded for this account. Empty means none."""
    if ledger is None or not fingerprint:
        return ""
    try:
        bound = await ledger.key_binding(credits.holder_from_fingerprint(fingerprint))
    except credits.StoreNotConfigured:
        return ""
    return str(bound or "")


async def _apply_key_binding(kv: Any, record: SubscriptionRecord,
                             ledger: Any) -> SubscriptionRecord:
    """Point the row at the ledger binding when one is recorded."""
    bound = await _key_binding(ledger, record.key_fingerprint)
    if not bound or bound == record.key_fingerprint:
        return record
    looked = await keys.lookup_fingerprint(kv, bound)
    if looked is None:
        return record
    return replace(record, key_fingerprint=bound, key_id=looked.key_id)


async def _write_bound_sub(kv: Any, record: SubscriptionRecord, ledger: Any) -> None:
    """Write the row, then again if a rotation recorded a newer fingerprint."""
    written = record
    for _ in range(_BINDING_PASSES):
        written = await _apply_key_binding(kv, written, ledger)
        await _write_sub(kv, written)
        bound = await _key_binding(ledger, written.key_fingerprint)
        if not bound or bound == written.key_fingerprint:
            return
    raise RuntimeError("the key binding did not settle")


async def record_chronology(kv: Any, subscription_id: str, *, now: datetime,
                            policy: AccessPolicy, customer_id: str = "",
                            subscription_status: str = "", updated_at: int = 0,
                            invoice_id: str = "", period_start: int = 0,
                            period_end: int = 0, paid: bool = False,
                            canceled_at: int = 0, ledger: Any = None) -> None:
    """Retain accepted subscription status and invoice periods on the billing row."""
    stored = await load_subscription(kv, subscription_id)
    if stored is None:
        stored = SubscriptionRecord(
            subscription_id=subscription_id, customer_id=customer_id, price_id="",
            tier=policy.billing.downgrade_tier, status=STATUS_INACTIVE,
            key_fingerprint="", key_id="", created_at=_iso(now))
    if subscription_status:
        stored = replace(
            stored, subscription_status=subscription_status,
            subscription_updated_at=max(updated_at, stored.subscription_updated_at))
        if subscription_status == "active":
            stored = replace(stored, canceled_at=0)
        elif canceled_at:
            stored = replace(stored, canceled_at=max(int(canceled_at), stored.canceled_at))
    if invoice_id:
        incoming = (period_start, period_end)
        stored_period = (stored.invoice_period_start, stored.invoice_period_end)
        # An older period must not replace a newer one when the two handlers overlap.
        if not any(stored_period) or (any(incoming) and incoming >= stored_period):
            stored = replace(
                stored, invoice_id=invoice_id, invoice_period_start=period_start,
                invoice_period_end=period_end, invoice_paid=paid)
    await _write_bound_sub(kv, stored, ledger)


async def _write_session(kv: Any, record: SessionRecord) -> None:
    await kv.put(session_name(record.session_id), json.dumps(record.to_json()))


async def _write_keyref(kv: Any, fingerprint_hex: str, subscription_id: str) -> None:
    record = KeyRef(fingerprint=fingerprint_hex, subscription_id=subscription_id)
    await kv.put(keyref_name(fingerprint_hex), json.dumps(record.to_json()))


async def _link_session(kv: Any, session_id: str, subscription_id: str, *,
                        price_id: str = "", credits_amount: int = 0,
                        customer_id: str = "", key_fingerprint: str = "") -> None:
    """Point this Checkout session at the subscription. Never un-claim."""
    existing = await load_session(kv, session_id)
    if existing is not None and existing.claimed:
        return
    bound = key_fingerprint or (existing.key_fingerprint if existing else "")
    if (existing is not None and existing.subscription_id == subscription_id
            and not existing.claimed and existing.product_kind != "pack"
            and existing.key_fingerprint == bound):
        return
    await _write_session(kv, SessionRecord(
        session_id=session_id, subscription_id=subscription_id, claimed=False,
        product_kind="plan", price_id=price_id, credits=credits_amount,
        customer_id=customer_id, key_fingerprint=bound))


async def link_current_checkout(kv: Any, stored: SubscriptionRecord, *,
                                session_id: str, key_fingerprint: str,
                                policy: AccessPolicy, ledger: Any) -> str:
    """Link Checkout using the subscription's current entitlement.

    A pending allowance is granted before the key is attached. A stale grant
    leaves the row and the key alone, and leaves `pending_monthly` in place.
    """
    grant = ""
    if key_fingerprint and not stored.key_fingerprint:
        grant = await _grant_pending_monthly(
            ledger, replace(stored, key_fingerprint=key_fingerprint),
            invoice_id=f"claim:{stored.subscription_id}")
        if grant == "stale":
            await _link_session(
                kv, session_id, stored.subscription_id, price_id=stored.price_id,
                credits_amount=stored.plan_credits, customer_id=stored.customer_id,
                key_fingerprint=stored.key_fingerprint)
            return "stale"
        attached = await attach_existing_key(
            kv, fingerprint_hex=key_fingerprint,
            subscription_id=stored.subscription_id, tier=stored.tier, policy=policy,
            authority=_authority(ledger))
        if attached is not None:
            fields: dict[str, Any] = {
                "key_fingerprint": key_fingerprint,
                "key_id": attached.key_id,
            }
            if grant in {"granted", "replay"}:
                fields["pending_monthly"] = 0
            stored = replace(stored, **fields)
            await _write_sub(kv, stored)
    await _link_session(
        kv, session_id, stored.subscription_id, price_id=stored.price_id,
        credits_amount=stored.plan_credits, customer_id=stored.customer_id,
        key_fingerprint=key_fingerprint or stored.key_fingerprint)
    return grant


async def attach_existing_key(kv: Any, *, fingerprint_hex: str,
                              subscription_id: str, tier: str,
                              policy: AccessPolicy, set_tier: bool = True,
                              authority: Any = None
                              ) -> keys.KeyRecord | None:
    """Point this subscription at an already-issued key. Does not mint.

    A previous keyref (a pack session, an earlier plan) is detached so
    cancellation of the old row cannot downgrade this key.
    """
    if not fingerprint_hex:
        return None
    record = await keys.lookup_fingerprint(kv, fingerprint_hex)
    if record is None:
        return None
    if set_tier and record.tier != tier:
        moved = await keys.set_tier(kv, fingerprint_hex, tier, policy=policy,
                                    authority=authority)
        if moved is not None:
            record = moved
    ref_raw = await kv.get(keyref_name(fingerprint_hex))
    if ref_raw is not None:
        old = KeyRef.from_json(ref_raw)
        if old.subscription_id and old.subscription_id != subscription_id:
            old_sub = await load_subscription(kv, old.subscription_id)
            if old_sub is not None:
                await _write_sub(kv, replace(old_sub, key_fingerprint="", key_id=""))
    await _write_keyref(kv, fingerprint_hex, subscription_id)
    return record


async def record_entitlement(kv: Any, *, subscription_id: str, customer_id: str,
                             price_id: str, tier: str, session_id: str,
                             now: datetime, policy: AccessPolicy,
                             pending_monthly: int = 0, pending_invoice_id: str = "",
                             plan_name: str = "",
                             plan_credits: int = 0, key_fingerprint: str = "",
                             promote: bool = True,
                             authority: Any = None,
                             ) -> tuple[str, SubscriptionRecord]:
    """Record (or refresh) the paid entitlement. Does not mint a key.

    A replayed `checkout.session.completed` after `invoice.paid` (or the reverse)
    shares one subscription row. If a session id is present it is linked so
    claim can mint. `pending_monthly` is applied to the ledger at claim if the
    key does not exist yet. `key_fingerprint` binds an already-issued key;
    monthly is then granted on that key rather than waiting for a mint.
    """
    policy.tier(tier)
    existing = await load_subscription(kv, subscription_id)
    if existing is not None:
        action = "already_entitled"
        updated = existing
        bound = existing.key_fingerprint or key_fingerprint
        attached = None
        if bound and not existing.key_fingerprint:
            attached = await attach_existing_key(
                kv, fingerprint_hex=bound, subscription_id=subscription_id,
                tier=tier, policy=policy, set_tier=promote, authority=authority)
        if promote and (existing.tier != tier or existing.status != STATUS_ACTIVE):
            target_fp = bound or existing.key_fingerprint
            if target_fp:
                moved = await keys.set_tier(kv, target_fp, tier, policy=policy,
                                            authority=authority)
                if moved is None and attached is None:
                    return "missing_key", existing
            updated = replace(
                existing, tier=tier, status=STATUS_ACTIVE,
                customer_id=customer_id or existing.customer_id,
                price_id=price_id or existing.price_id,
                pending_monthly=pending_monthly or existing.pending_monthly,
                pending_invoice_id=pending_invoice_id or existing.pending_invoice_id,
                plan_name=plan_name or existing.plan_name,
                plan_credits=plan_credits or existing.plan_credits,
                key_fingerprint=bound or existing.key_fingerprint,
                key_id=(attached.key_id if attached is not None
                        else existing.key_id))
            await _write_sub(kv, updated)
            action = "restored" if existing.tier != tier else "already_entitled"
        else:
            fields: dict[str, Any] = {}
            if customer_id and customer_id != existing.customer_id:
                fields["customer_id"] = customer_id
            if pending_monthly and not (bound or existing.key_fingerprint):
                fields["pending_monthly"] = pending_monthly
                fields["pending_invoice_id"] = pending_invoice_id or existing.pending_invoice_id
            if plan_name:
                fields["plan_name"] = plan_name
            if plan_credits:
                fields["plan_credits"] = plan_credits
            if price_id and price_id != existing.price_id:
                fields["price_id"] = price_id
            if bound and bound != existing.key_fingerprint:
                fields["key_fingerprint"] = bound
            if attached is not None:
                fields["key_id"] = attached.key_id
                fields["key_fingerprint"] = bound
            if fields:
                updated = replace(existing, **fields)
                await _write_sub(kv, updated)
        if session_id:
            await _link_session(
                kv, session_id, subscription_id, price_id=price_id,
                credits_amount=plan_credits, customer_id=customer_id,
                key_fingerprint=bound)
        return action, updated

    stored = SubscriptionRecord(
        subscription_id=subscription_id, customer_id=customer_id, price_id=price_id,
        tier=tier, status=STATUS_ACTIVE, key_fingerprint="", key_id="",
        created_at=_iso(now), pending_monthly=pending_monthly,
        pending_invoice_id=pending_invoice_id,
        plan_name=plan_name, plan_credits=plan_credits,
    )
    if key_fingerprint:
        attached = await attach_existing_key(
            kv, fingerprint_hex=key_fingerprint, subscription_id=subscription_id,
            tier=tier, policy=policy, set_tier=promote, authority=authority)
        if attached is not None:
            stored = replace(stored, key_fingerprint=key_fingerprint,
                             key_id=attached.key_id, pending_monthly=0)
    await _write_sub(kv, stored)
    if session_id:
        await _link_session(
            kv, session_id, subscription_id, price_id=price_id,
            credits_amount=plan_credits, customer_id=customer_id,
            key_fingerprint=key_fingerprint)
    return "entitled", stored


async def record_pack_session(kv: Any, *, session_id: str, customer_id: str,
                              price_id: str, credits_amount: int,
                              key_fingerprint: str = "") -> str:
    """Link a one-off Checkout session so claim can mint, or credit a bound key."""
    existing = await load_session(kv, session_id)
    if existing is not None and existing.claimed:
        return "already_claimed"
    if existing is not None and not existing.claimed:
        bound = key_fingerprint or existing.key_fingerprint
        if bound != existing.key_fingerprint or credits_amount != existing.credits:
            await _write_session(kv, replace(
                existing, key_fingerprint=bound, credits=credits_amount or existing.credits,
                price_id=price_id or existing.price_id,
                customer_id=customer_id or existing.customer_id))
        return "already_entitled"
    await _write_session(kv, SessionRecord(
        session_id=session_id, subscription_id="", claimed=False,
        product_kind="pack", price_id=price_id, credits=credits_amount,
        customer_id=customer_id, key_fingerprint=key_fingerprint))
    return "entitled"


async def grant_pack(kv: Any, *, fingerprint_hex: str, session_id: str, units: int,
                     ledger: Any, now: datetime, policy: AccessPolicy,
                     tx: str = "") -> str:
    """ADD pack credits to an already-issued key. Idempotent on session id.

    `tx` is the PaymentIntent id when Checkout named one (MODEL-106): the
    ledger keeps it on the payment claim so a refund or dispute can find it.
    """
    if not fingerprint_hex or units < 1 or ledger is None:
        return "skipped"
    record = await keys.lookup_fingerprint(kv, fingerprint_hex)
    if record is None:
        return "missing_key"
    try:
        result = await ledger.credit(
            credits.holder_from_fingerprint(fingerprint_hex),
            f"pack:{session_id}", units, tx or session_id,
            expires_at=_pack_expiry(now, policy), source="pack")
        return "granted" if result.credited else result.reason or "duplicate"
    except credits.StoreNotConfigured:
        return "store_unbound"


async def set_subscription_tier(kv: Any, subscription_id: str, tier: str, *,
                                policy: AccessPolicy, align_key: bool = False,
                                ledger: Any = None) -> str:
    """Downgrade or restore this subscription's entitlement, and its key if any."""
    existing = await load_subscription(kv, subscription_id)
    if existing is None:
        return "no_key"
    for _ in range(_BINDING_PASSES):
        current = await _apply_key_binding(kv, existing, ledger)
        key_differs = False
        if align_key and current.key_fingerprint:
            looked = await keys.lookup_fingerprint(kv, current.key_fingerprint)
            key_differs = looked is not None and looked.tier != tier
        binding_moved = (current.key_fingerprint != existing.key_fingerprint
                         or current.key_id != existing.key_id)
        if current.tier == tier and not key_differs and not binding_moved:
            return "unchanged"
        if current.key_fingerprint:
            updated = await keys.set_tier(kv, current.key_fingerprint, tier, policy=policy,
                                          authority=_authority(ledger))
            if updated is None:
                return "missing_key"
        status = (STATUS_INACTIVE if tier == policy.billing.downgrade_tier
                  else STATUS_ACTIVE)
        written = replace(current, tier=tier, status=status)
        await _write_sub(kv, written)
        bound = await _key_binding(ledger, written.key_fingerprint)
        if not bound or bound == written.key_fingerprint:
            return "tier_set"
        existing = written
    raise RuntimeError("the key binding did not settle")


def _pack_expiry(now: datetime, policy: AccessPolicy) -> str:
    clock = now if now.tzinfo else now.replace(tzinfo=UTC)
    expiry = clock.astimezone(UTC) + timedelta(days=policy.credits.pack_expiry_days)
    return expiry.isoformat(timespec="seconds").replace("+00:00", "Z")


async def _grant_pending_monthly(ledger: Any, stored: SubscriptionRecord,
                                 invoice_id: str) -> str:
    if ledger is None or not stored.key_fingerprint or stored.pending_monthly < 1:
        return "skipped"
    holder = credits.holder_from_fingerprint(stored.key_fingerprint)
    try:
        result = await ledger.set_monthly(
            holder, stored.pending_monthly, stored.pending_invoice_id or invoice_id,
            stored.plan_name, stored.customer_id,
            subscription_id=stored.subscription_id)
    except credits.StoreNotConfigured:
        return "store_unbound"
    if isinstance(result, dict):
        result = credits.CreditResult.from_json(result)
    if result.reason == "stale":
        return "stale"
    return "granted" if result.credited else result.reason or "duplicate"


def _pack_mapping(session: SessionRecord, policy: AccessPolicy):
    if not session.price_id:
        return None
    try:
        return policy.price(session.price_id)
    except PolicyError:
        return None


def _bound_pack_record(session: SessionRecord, *, now: datetime,
                       policy: AccessPolicy, key: keys.KeyRecord | None
                       ) -> SubscriptionRecord:
    mapping = _pack_mapping(session, policy)
    amount = session.credits or (mapping.credits if mapping is not None else 0)
    tier = (key.tier if key is not None
            else (mapping.tier if mapping is not None else "paid"))
    return SubscriptionRecord(
        subscription_id=f"pack:{session.session_id}",
        customer_id=session.customer_id, price_id=session.price_id,
        tier=tier, status=STATUS_ACTIVE,
        key_fingerprint=session.key_fingerprint,
        key_id=key.key_id if key is not None else "",
        created_at=_iso(now),
        plan_name=mapping.name if mapping is not None else "",
        plan_credits=amount)


async def consume_claim(kv: Any, session_id: str, *, now: datetime,
                        policy: AccessPolicy, ledger: Any = None
                        ) -> ClaimResult | None:
    session = await load_session(kv, session_id)
    if session is None:
        return None
    if session.product_kind != "pack":
        if await load_subscription(kv, session.subscription_id) is None:
            return None
    return await ledger.claim_purchase(kv, session_id, now=now, policy=policy)


async def _consume_claim_serialized(kv: Any, session_id: str, *, now: datetime,
                                    policy: AccessPolicy, ledger: Any
                                    ) -> ClaimResult | None:
    """Select one purchase owner before issuance and complete funding last."""
    session = await load_session(kv, session_id)
    if session is None:
        return None
    pack = session.product_kind == "pack"
    subscription_id = f"pack:{session_id}" if pack else session.subscription_id
    stored = await load_subscription(kv, subscription_id)
    if stored is None:
        if not pack:
            return None
        stored = _bound_pack_record(session, now=now, policy=policy, key=None)
    payment_id = f"pack:{session_id}" if pack else f"claim:{subscription_id}"
    selected = await ledger.claim_state(payment_id)
    if selected is not None and selected["stage"] == "complete":
        if not pack and stored.pending_monthly:
            stored = replace(stored, pending_monthly=0)
            await _write_sub(kv, stored)
        nonce = str(selected.get("nonce") or "")
        if not nonce:
            # MODEL-618: a retry inside the window gets a replacement key.
            replaced = await _replace_claimed_key(
                kv, ledger, payment_id, selected, stored, now=now, policy=policy,
                subscription_id=subscription_id)
            return replaced or ClaimResult(record=stored, consumed=True)
        # Completed before its key was shown (the call failed on the way):
        # this is the first showing.
        secret = _claim_secret(policy, nonce)
        if keys.fingerprint(secret) != (stored.key_fingerprint or ""):
            return ClaimResult(record=stored, consumed=True)
        shown = ClaimResult(record=replace(stored, pending_monthly=0), issued=secret,
                            minted=True)
        await ledger.note_claim_shown(payment_id, _iso(now))
        return shown
    if selected is None and (session.claimed or (
            not pack and stored.key_fingerprint and not session.key_fingerprint)):
        return ClaimResult(record=stored, consumed=True)
    payment = await ledger.payment(payment_id)
    if pack and credits.unclaimed_units(payment) == 0:
        return ClaimResult(record=stored, refunded=True)

    bound = bool(session.key_fingerprint)
    needs_attachment = bound and not pack and not stored.key_fingerprint
    nonce = ""
    if bound:
        fingerprint_hex = stored.key_fingerprint or session.key_fingerprint
        if pack and payment and payment.get("holder"):
            fingerprint_hex = str(payment["holder"]).removeprefix("key:")
        record = await keys.resolve_fingerprint(kv, fingerprint_hex, authority=ledger)
        if record is None:
            return None
        secret = ""
    else:
        nonce = str(selected.get("nonce") or "") if selected is not None else ""
        if selected is not None and not nonce:
            previous_fp = selected["holder"].removeprefix("key:")
            # Revoked in the authoritative store first, whether or not this
            # location's cache holds its record yet.
            await ledger.retire_key_state(previous_fp, "claim-reissue")
            await keys.revoke_fingerprint(kv, previous_fp, authority=ledger)
        if not nonce:
            nonce = secrets.token_hex(32)
        secret = _claim_secret(policy, nonce)
        fingerprint_hex = keys.fingerprint(secret)
        record = keys.KeyRecord(
            key_id=keys.key_id(secret), tier=stored.tier,
            owner=f"stripe:{stored.customer_id or subscription_id}",
            created_at=_iso(now), label=(subscription_id if pack else
                                       f"subscription:{subscription_id}"))
    amount = (stored.plan_credits if pack else stored.pending_monthly)
    if selected is not None and (pack or not stored.pending_monthly):
        amount = int(selected["units"])
    if not pack and stored.status == STATUS_INACTIVE:
        amount = 0
    invoice_id = (stored.pending_invoice_id or
                  (selected.get("invoice_id", "") if selected else "") or payment_id)
    holder = credits.holder_from_fingerprint(fingerprint_hex)
    stored = replace(stored, key_fingerprint=fingerprint_hex, key_id=record.key_id)
    claim_row = {
        "holder": holder, "units": amount, "invoice_id": invoice_id,
        "stage": "prepared",
    }
    if nonce:
        claim_row["nonce"] = nonce
    await ledger.save_claim(payment_id, claim_row,
                            kind="pack" if pack else "monthly", units=amount, tx=session_id)

    if not bound:
        await keys.store(kv, fingerprint_hex, record, authority=ledger)
    elif needs_attachment:
        await attach_existing_key(
            kv, fingerprint_hex=fingerprint_hex, subscription_id=subscription_id,
            tier=stored.tier, policy=policy, authority=_authority(ledger))
    if bound and pack:
        mapping = _pack_mapping(session, policy)
        if mapping is not None:
            await keys.set_tier(kv, fingerprint_hex, mapping.tier, policy=policy,
                                authority=_authority(ledger))
    else:
        await _write_sub(kv, replace(
            stored, pending_monthly=0 if pack else stored.pending_monthly))
        await _write_keyref(kv, fingerprint_hex, subscription_id)
    await _write_session(kv, replace(session, claimed=True))

    if amount > 0:
        if pack:
            result = await ledger.credit(holder, payment_id, amount, session_id,
                                         expires_at=_pack_expiry(now, policy), source="pack")
        else:
            result = await ledger.fund_claim(
                holder, payment_id, invoice_id, amount,
                stored.plan_name, stored.customer_id,
                subscription_id=stored.subscription_id)
        if isinstance(result, dict):
            result = credits.CreditResult.from_json(result)
        if not result.credited and result.reason not in {"replay", "refunded"}:
            raise RuntimeError("purchase claim could not fund its selected owner")
        if not result.credited:
            await ledger.finish_claim(payment_id)
    else:
        await ledger.finish_claim(payment_id)
    if not pack and stored.pending_monthly:
        stored = replace(stored, pending_monthly=0)
        await _write_sub(kv, stored)
    shown = ClaimResult(record=replace(stored, pending_monthly=0), issued=secret,
                        minted=not bound, attached=bound)
    if nonce:
        # Opens the redelivery window. The ledger drops the nonce when it ends.
        await ledger.note_claim_shown(payment_id, _iso(now))
    return shown


async def rotate(kv: Any, current_key: str, *, now: datetime,
                 policy: AccessPolicy, ledger: Any = None, retry_token: str = ""
                 ) -> tuple[str, keys.KeyRecord] | None:
    if retry_token:
        return await ledger.rotate_key(kv, current_key, now=now, policy=policy,
                                       retry_token=retry_token)
    return await ledger.rotate_key(kv, current_key, now=now, policy=policy)


RETRY_KEY_MIN = 16
RETRY_KEY_MAX = 255


def retry_token(idempotency_key: str | None) -> str:
    """SHA-256 of the caller's Idempotency-Key, or empty (MODEL-618).

    Only a hash is stored. A rotate retry must present the same header.
    """
    raw = str(idempotency_key or "").strip()
    if not raw or len(raw) < RETRY_KEY_MIN or len(raw) > RETRY_KEY_MAX:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _rotate_serialized(kv: Any, current_key: str, *, now: datetime,
                             policy: AccessPolicy, ledger: Any, retry_token: str = ""
                             ) -> tuple[str, keys.KeyRecord] | None:
    """Resume a rotation inside the ledger's serialized billing operation."""
    fingerprint_hex = keys.fingerprint(current_key)
    holder = credits.holder_from_fingerprint(fingerprint_hex)
    transition = await ledger.rotation_state(holder)
    if transition is None:
        record = await keys.resolve(kv, current_key, authority=ledger)
        if record is None or not record.active:
            return None
        ref_raw = await kv.get(keyref_name(fingerprint_hex))
        subscription_id = KeyRef.from_json(ref_raw).subscription_id if ref_raw else ""
        transition = {
            "nonce": secrets.token_hex(32), "stage": "prepared",
            "key_record": record.to_json(),
            "subscription_id": subscription_id, "created_at": _iso(now),
        }
        if retry_token:
            transition["retry"] = retry_token
        await ledger.save_rotation(holder, transition)
    elif transition.get("retry") and transition["stage"] != "complete" and not (
            retry_token and hmac.compare_digest(str(transition["retry"]), retry_token)):
        # MODEL-618: a rotation started with an Idempotency-Key resumes only
        # for that same header, so the old key alone cannot finish it and take
        # the successor. One started without the header resumes as before.
        return None
    if transition["stage"] == "complete":
        return await _redeliver_rotation(kv, current_key, holder, transition,
                                         now=now, policy=policy, ledger=ledger,
                                         retry_token=retry_token)
    record = keys.KeyRecord.from_json(json.dumps(transition["key_record"]))
    secret = _rotation_secret(policy, current_key, transition["nonce"])
    new_fp = keys.fingerprint(secret)
    issued = replace(record, key_id=keys.key_id(secret),
                     created_at=transition["created_at"], active=True)
    rotation_mark = "rotation:" + keys.fingerprint(transition["nonce"])
    if transition["stage"] == "prepared":
        current = await keys.resolve(kv, current_key, authority=ledger)
        if current is not None and not current.active:
            # Revoked since this rotation was prepared: never resurrect it
            # through a successor. (A rotation that stopped after its own
            # ledger move resumes from the persisted `transferred` stage and
            # does not come through here.)
            return None
        if current is not None:
            record = current
            issued = replace(issued, tier=current.tier)
        sub = await load_subscription(kv, transition["subscription_id"])
        owns_subscription = sub is not None and sub.key_fingerprint in {fingerprint_hex, new_fp}
        if owns_subscription:
            tier = sub.tier
            entitled = None
            try:
                view = await ledger.entitlement_view(holder)
            except credits.StoreNotConfigured:
                view = None
            if isinstance(view, dict):
                from billing import _plan_tier
                entitled = bool(view.get("entitled"))
                # The row can already name the successor before the balance
                # moves. A cancellation then clears that successor, and the
                # source account still looks open. That written successor wins.
                if (entitled and sub.status == STATUS_INACTIVE
                        and sub.key_fingerprint
                        and sub.key_fingerprint != fingerprint_hex):
                    try:
                        other = await ledger.entitlement_view(
                            credits.holder_from_fingerprint(sub.key_fingerprint))
                    except credits.StoreNotConfigured:
                        other = None
                    if (isinstance(other, dict) and not other.get("entitled")
                            and int(other.get("generation") or 0) > 0):
                        entitled = False
                if entitled:
                    tier = _plan_tier(policy, sub)
                elif int(view.get("generation") or 0) > 0:
                    # A generation above zero is an allowance the ledger wrote.
                    # Zero means this key has no ledger allowance, so the row
                    # tier stands. Friends is that case: the tier is real and
                    # the allowance is empty.
                    tier = policy.billing.downgrade_tier
            issued = replace(issued, tier=tier)
            if sub.status == STATUS_INACTIVE and entitled is not True:
                await ledger.clear_monthly(holder)
        await keys.store(kv, new_fp, issued, authority=ledger)
        await _write_keyref(kv, new_fp, transition["subscription_id"])
        if owns_subscription:
            await ledger.note_key_binding(holder, new_fp)
            await _write_sub(kv, replace(sub, key_fingerprint=new_fp,
                                        key_id=issued.key_id))
        await ledger.transfer(holder, credits.holder_from_fingerprint(new_fp))
        # The next ledger call revokes the old key in the authoritative store.
        # These are two calls, not one write. `transfer` persists the
        # `transferred` stage, so if the rotation stops between them a retry
        # resumes after the move and the revocation below writes the row.
        await ledger.retire_key_state(fingerprint_hex, rotation_mark)
        transition = {**transition, "stage": "transferred"}
    await keys.store(kv, fingerprint_hex, replace(record, active=False),
                     authority=ledger)
    completed: dict[str, Any] = {"stage": "complete"}
    if transition.get("retry"):
        # Only a rotation started with an Idempotency-Key can be redelivered.
        completed.update({
            "nonce": transition["nonce"], "key_record": transition["key_record"],
            "created_at": transition["created_at"], "completed_at": _iso(now),
            "retry": transition["retry"],
        })
    try:
        await ledger.save_rotation(holder, completed)
    except Exception:
        if (await ledger.rotation_state(holder) or {}).get("stage") != "complete":
            raise
    return secret, issued


def _rotation_secret(policy: AccessPolicy, current_key: str, nonce: str) -> str:
    """The successor key. It needs the old key, which is stored only hashed."""
    return policy.live_prefix + hmac.new(
        current_key.encode(), ("modelspec.rotation:" + nonce).encode(),
        hashlib.sha256).hexdigest()


async def _retire_voided_key(kv: Any, void_fp: str, live_fp: str,
                             subscription_id: str, *, ledger: Any = None) -> None:
    """After the ledger moved a purchase to its replacement: point the
    subscription at the live key and revoke the voided key's row. Idempotent."""
    if subscription_id:
        live = await keys.resolve_fingerprint(kv, live_fp, authority=ledger)
        await _write_keyref(kv, live_fp, subscription_id)
        sub = await load_subscription(kv, subscription_id)
        if sub is not None and sub.key_fingerprint == void_fp and live is not None:
            await _write_sub(kv, replace(sub, key_fingerprint=live_fp, key_id=live.key_id))
    await keys.revoke_fingerprint(kv, void_fp, authority=ledger)


async def _drop_unfinished(kv: Any, secret: str, *, ledger: Any = None) -> None:
    """Revoke the row of a replacement that will never be finished. Nobody
    holds its key: it was never returned."""
    await keys.revoke(kv, secret, authority=ledger)


async def _replace_claimed_key(kv: Any, ledger: Any, payment_id: str,
                               selected: dict[str, Any], stored: SubscriptionRecord, *,
                               now: datetime, policy: AccessPolicy, subscription_id: str
                               ) -> ClaimResult | None:
    """MODEL-618: a claim retry inside the window gets a NEW key.

    A key is shown once (ToS): a retry never shows the earlier key again.
    It mints a replacement and revokes the earlier key, so a buyer whose
    reply was lost still ends with exactly one working key. One ledger write
    moves the funds and records the earlier key as void; the next ledger call
    revokes its key state, and a retry finishes that if the claim stopped
    between the two. The retry checks (the
    window, the earlier key unused, unrevoked and unrotated) apply on every
    path, a resumed replacement included; a replacement that fails them is
    dropped, never finished. A used key is never revoked: the retry is
    `410 claim_consumed`.
    """
    holder = str(selected.get("holder") or "")
    if not holder:
        return None
    old_fp = holder.removeprefix("key:")
    if selected.get("void"):
        await _retire_voided_key(kv, str(selected["void"]), old_fp, subscription_id,
                                 ledger=ledger)
        await ledger.clear_claim_void(payment_id)
        stored = await load_subscription(kv, subscription_id) or stored
    reissue = str(selected.get("reissue") or "")
    at = _iso(now)
    shown_at = str(selected.get("shown_at") or "")
    if (not shown_at or selected.get("used")
            or not _within_redelivery(shown_at, now)
            or (stored.key_fingerprint or "") != old_fp
            or not await _still_live(kv, ledger, old_fp)):
        if reissue:
            await _drop_unfinished(kv, _claim_secret(policy, reissue), ledger=ledger)
        # The window is over for good: keep only the stage.
        await ledger.drop_claim_nonce(payment_id)
        return None
    if not reissue:
        reissue = await ledger.begin_claim_reissue(payment_id, secrets.token_hex(32), at)
        if not reissue:
            return None
    secret = _claim_secret(policy, reissue)
    new_fp = keys.fingerprint(secret)
    old_record = await keys.resolve_fingerprint(kv, old_fp, authority=ledger)
    template = old_record or keys.KeyRecord(
        key_id="", tier=stored.tier,
        owner=f"stripe:{stored.customer_id or subscription_id}", created_at="",
        label=(subscription_id if subscription_id.startswith("pack:")
               else f"subscription:{subscription_id}"))
    record = replace(template, key_id=keys.key_id(secret), created_at=at, active=True)
    await keys.store(kv, new_fp, record, authority=ledger)
    if not await ledger.reissue_claim(payment_id, credits.holder_from_fingerprint(new_fp), at):
        await _drop_unfinished(kv, secret, ledger=ledger)
        return None
    # A separate ledger call from the move. `reissue_claim` records the earlier
    # key as `void`; if the claim stops before this line, the next retry
    # revokes it through `_retire_voided_key` before anything else.
    await ledger.retire_key_state(old_fp, "claim-retry")
    await _retire_voided_key(kv, old_fp, new_fp, subscription_id, ledger=ledger)
    await ledger.clear_claim_void(payment_id)
    current = replace(stored, key_fingerprint=new_fp, key_id=record.key_id)
    return ClaimResult(record=replace(current, pending_monthly=0), issued=secret,
                       minted=True)


async def _redeliver_rotation(kv: Any, current_key: str, holder: str,
                              transition: dict[str, Any], *, now: datetime,
                              policy: AccessPolicy, ledger: Any, retry_token: str = ""
                              ) -> tuple[str, keys.KeyRecord] | None:
    """MODEL-618: a rotate retry inside the window gets a FRESH successor.

    The old key is revoked for every API call when the rotation completes.
    A retry that presents the old key and the same Idempotency-Key as the
    call that started the rotation gets a new successor; the previous
    successor is revoked and its funds move in one ledger write. No key is
    ever shown twice, and the old key alone never yields a successor. The
    retry checks (the window, the previous successor unused, unrevoked and
    unrotated) apply on every path, a resumed replacement included.
    Otherwise the old key gets `403 key_revoked`, as before.
    """
    nonce = str(transition.get("nonce") or "")
    if transition.get("void") and nonce:
        live_fp = keys.fingerprint(_rotation_secret(policy, current_key, nonce))
        void_fp = str(transition["void"])
        ref_raw = await kv.get(keyref_name(void_fp))
        sub_id = KeyRef.from_json(ref_raw).subscription_id if ref_raw else ""
        await _retire_voided_key(kv, void_fp, live_fp, sub_id, ledger=ledger)
        await ledger.clear_rotation_void(holder)
    stored = str(transition.get("retry") or "")
    if not nonce or not stored:
        return None
    if not retry_token or not hmac.compare_digest(stored, retry_token):
        return None
    previous_fp = keys.fingerprint(_rotation_secret(policy, current_key, nonce))
    reissue = str(transition.get("reissue") or "")
    at = _iso(now)
    if (transition.get("used")
            or not _within_redelivery(str(transition.get("completed_at") or ""), now)
            or not await _still_live(kv, ledger, previous_fp)):
        if reissue:
            await _drop_unfinished(
                kv, _rotation_secret(policy, current_key, reissue), ledger=ledger)
        await ledger.end_redelivery(holder)
        return None
    if not reissue:
        reissue = await ledger.begin_rotation_reissue(holder, secrets.token_hex(32), at)
        if not reissue:
            return None
    secret = _rotation_secret(policy, current_key, reissue)
    new_fp = keys.fingerprint(secret)
    previous = await keys.resolve_fingerprint(kv, previous_fp, authority=ledger)
    template = previous or keys.KeyRecord.from_json(json.dumps(transition["key_record"]))
    issued = replace(template, key_id=keys.key_id(secret), created_at=at, active=True)
    ref_raw = await kv.get(keyref_name(previous_fp))
    subscription_id = KeyRef.from_json(ref_raw).subscription_id if ref_raw else ""
    await keys.store(kv, new_fp, issued, authority=ledger)
    if not await ledger.reissue_rotation(holder, credits.holder_from_fingerprint(previous_fp),
                                         credits.holder_from_fingerprint(new_fp), at):
        await _drop_unfinished(kv, secret, ledger=ledger)
        return None
    # A separate ledger call from the move; a stop here is repaired by the
    # next retry, which revokes the recorded `void` key first.
    await ledger.retire_key_state(previous_fp, "rotation-retry")
    await _retire_voided_key(kv, previous_fp, new_fp, subscription_id, ledger=ledger)
    await ledger.clear_rotation_void(holder)
    return secret, issued


async def grant_monthly(kv: Any, subscription_id: str, *, ledger: Any,
                        units: int, invoice_id: str, plan: str,
                        period_end: int = 0, period_start: int = 0) -> str:
    """SET monthly on the claimed key, or remember it for claim. Packs untouched."""
    stored = await load_subscription(kv, subscription_id)
    if stored is None:
        return "no_key"
    if stored.key_fingerprint and ledger is not None:
        try:
            selected = await ledger.claim_state(f"claim:{subscription_id}")
            if selected is not None and selected["stage"] == "prepared":
                await _write_sub(kv, replace(
                    stored, pending_monthly=units, pending_invoice_id=invoice_id,
                    plan_name=plan or stored.plan_name, plan_credits=units))
                return "pending"
            result = await ledger.set_monthly(
                credits.holder_from_fingerprint(stored.key_fingerprint),
                units, invoice_id, plan, stored.customer_id,
                period_end=int(period_end or 0),
                period_start=int(period_start or 0),
                subscription_id=subscription_id)
            if result.reason == "stale":
                return "stale"
            accepted = result.credited or (
                result.reason == "replay" and (
                    not stored.pending_invoice_id
                    or stored.pending_invoice_id == invoice_id))
            if accepted and stored.pending_monthly:
                await _write_sub(kv, replace(stored, pending_monthly=0,
                                             plan_name=plan or stored.plan_name,
                                             plan_credits=units or stored.plan_credits))
            return "granted" if result.credited else result.reason or "duplicate"
        except credits.StoreNotConfigured:
            return "store_unbound"
    updated = replace(stored, pending_monthly=units, pending_invoice_id=invoice_id,
                      plan_name=plan or stored.plan_name,
                      plan_credits=units or stored.plan_credits)
    await _write_sub(kv, updated)
    return "pending"


async def clear_monthly(kv: Any, subscription_id: str, *, ledger: Any,
                        period_end: int = 0, watermark: int = 0) -> str:
    """Zero monthly remaining. Pack grants stay.

    `period_end` rejects a failed invoice that ended at or before the stored
    watermark. `watermark` is the cancellation time. A stale clear leaves the
    allowance and the subscription row alone.
    """
    stored = await load_subscription(kv, subscription_id)
    if stored is None:
        return "no_key"
    if stored.key_fingerprint and ledger is not None:
        try:
            result = await ledger.clear_monthly(
                credits.holder_from_fingerprint(stored.key_fingerprint),
                period_end=int(period_end or 0), watermark=int(watermark or 0),
                subscription_id=subscription_id)
        except credits.StoreNotConfigured:
            return "store_unbound"
        if result.reason == "stale":
            return "stale"
    await _write_bound_sub(kv, replace(stored, pending_monthly=0), ledger)
    return "cleared"


async def claim_from_env(ledger: Any, env: Any, session_id: str, now: str) -> str:
    result = await _consume_claim_serialized(
        CloudflareKV(env.ACCESS), str(session_id),
        now=datetime.fromisoformat(str(now).replace("Z", "+00:00")),
        policy=load_policy(env), ledger=ledger)
    return json.dumps(asdict(result) if result is not None else None)


async def rotate_from_env(ledger: Any, env: Any, current_key: str, now: str,
                          retry_token: str = "") -> str:
    result = await _rotate_serialized(
        CloudflareKV(env.ACCESS), str(current_key),
        now=datetime.fromisoformat(str(now).replace("Z", "+00:00")),
        policy=load_policy(env), ledger=ledger, retry_token=str(retry_token or ""))
    return json.dumps(None if result is None else [result[0], result[1].to_json()])
