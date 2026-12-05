"""Prepaid credit ledger."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

LEGACY_EXPIRY = "9999-12-31T00:00:00Z"
# Stripe may already have an uncertain meter event. Retry that identifier,
# and stop queueing once this many are still open. One report retries at most
# UNCERTAIN_RETRIES_PER_REQUEST of them. An identifier is unique for about a
# day, so an entry older than UNCERTAIN_MAX_AGE_SECONDS is not retried.
UNCERTAIN_METER_CAP = 20
PENDING_METER_CAP = 20
UNCERTAIN_RETRIES_PER_REQUEST = 3
UNCERTAIN_MAX_AGE_SECONDS = 20 * 60 * 60
# MODEL-617: each commit leaves a settlement record, so a Worker whose commit
# reply was lost can ask whether the debit happened. The Worker asks at once,
# in the same request; a record is kept this long, and at most this many per
# account (the newest are kept). A pruned record never costs the client its
# answer: the Worker delivers whenever the ledger cannot confirm.
SETTLED_TTL_SECONDS = 5 * 60
SETTLED_CAP = 128
# MODEL-618: a claim or rotation reply can be lost on the way to the buyer.
# For this long after the key is first shown, a retry of the same request (the
# same Checkout session id; the old key and the same Idempotency-Key on rotate)
# gets a replacement key, and the never-used key it replaces is revoked.
REDELIVERY_SECONDS = 15 * 60


def _elapsed(since: str, now: datetime) -> float:
    """Seconds from an ISO time to `now`. Unreadable times count as long past."""
    try:
        start = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    clock = now if now.tzinfo else now.replace(tzinfo=UTC)
    return (clock - start).total_seconds()


def _settled_key(holder: str, token: int) -> str:
    return f"{holder}|{int(token)}"


def _prune_settled(acc: _Account, now: int) -> None:
    # Insertion order is commit order, and JSON keeps it: the newest are last.
    fresh = [(k, at) for k, at in acc.settled.items()
             if now - int(at) <= SETTLED_TTL_SECONDS]
    acc.settled = dict(fresh[-SETTLED_CAP:])


def _unix_now() -> int:
    return int(time.time())


def _uncertain_rows(raw: Any, *, now: int | None = None,
                    cap: int = UNCERTAIN_METER_CAP) -> tuple[list[tuple[str, int, int]], int]:
    """Keep at most `cap` events and return the overflow units separately.

    Each kept row is `(identifier, units, created_at)`. A stored row with no
    `created_at` loads as created at `now`.
    """
    clock = _unix_now() if now is None else int(now)
    kept: list[tuple[str, int, int]] = []
    overflow = 0
    if not isinstance(raw, list):
        return kept, overflow
    for row in raw:
        if not isinstance(row, dict):
            continue
        ident = str(row.get("identifier") or "").strip()
        units = int(row.get("units") or 0)
        if not ident or units < 1:
            continue
        if len(kept) >= cap:
            overflow += units
            continue
        if "created_at" not in row or row.get("created_at") in (None, ""):
            created_at = clock
        else:
            created_at = int(row["created_at"])
        kept.append((ident, units, created_at))
    return kept, overflow


def _uncertain_wire(data: Any) -> list[tuple[str, int, int]]:
    """Rows from a Durable Object: identifier, units, created_at."""
    to_py = getattr(data, "to_py", None)
    rows = to_py() if callable(to_py) else data
    out: list[tuple[str, int, int]] = []
    for row in rows or []:
        ident, units, created_at = row
        out.append((str(ident), int(units), int(created_at)))
    return out


def _meter_events_wire(data: Any) -> list[tuple[str, int, int, bool]]:
    to_py = getattr(data, "to_py", None)
    rows = to_py() if callable(to_py) else data
    return [(str(ident), int(units), int(created_at), bool(first_attempt))
            for ident, units, created_at, first_attempt in rows or []]


def _ensure_meter_id(acc: _Account) -> str:
    """Random `m_` plus 32 hex chars. Reuse a stored id. Never derive one."""
    current = str(acc.meter_id or "")
    if current.strip():
        return current
    acc.meter_id = "m_" + secrets.token_hex(16)
    return acc.meter_id


def _stamp_backlog_id(acc: _Account) -> None:
    if acc.overage_backlog_open > 0 and not str(acc.overage_backlog_id or "").strip():
        acc.overage_backlog_id = f"{_ensure_meter_id(acc)}:backlog:{acc.overage_backlog_n}"


def _append_uncertain(acc: _Account, identifier: str, units: int,
                      created_at: int | None = None) -> bool:
    """Park one uncertain event. A full list adds `units` to `overage_unreconciled`."""
    ident = str(identifier or "").strip()
    amount = int(units)
    if amount < 1 or not ident:
        return False
    if any(row[0] == ident for row in acc.overage_uncertain):
        return True
    if len(acc.overage_uncertain) >= UNCERTAIN_METER_CAP:
        acc.overage_unreconciled += amount
        return False
    when = _unix_now() if created_at is None else int(created_at)
    acc.overage_uncertain.append((ident, amount, when))
    return True


def _move_meter_tail(existing: _Account, acc: _Account) -> None:
    """Copy meter retry state without giving an in-flight event a new id.

    The destination keeps its own `meter_id` when it has one. Otherwise it
    inherits the source's. Identifiers already stored are copied as they are.
    """
    if not str(existing.meter_id or "").strip():
        existing.meter_id = str(acc.meter_id or "")
    _stamp_backlog_id(existing)
    _stamp_backlog_id(acc)
    existing.overage_unreported += acc.overage_unreported
    existing.overage_unreconciled += acc.overage_unreconciled
    for row in acc.overage_pending:
        if len(existing.overage_pending) < PENDING_METER_CAP:
            existing.overage_pending.append(row)
        else:
            existing.overage_unreported += row[1]
    for ident, units, created_at in acc.overage_uncertain:
        _append_uncertain(existing, ident, units, created_at)
    if acc.overage_backlog_open > 0 and existing.overage_backlog_open < 1:
        existing.overage_backlog_open = acc.overage_backlog_open
        existing.overage_backlog_id = acc.overage_backlog_id
    elif acc.overage_backlog_open > 0 and existing.overage_backlog_id != acc.overage_backlog_id:
        # Dest already has its own in-flight identifier. Keep that snapshot
        # and retry the source snapshot under the identifier Stripe saw.
        parked = acc.overage_backlog_open
        existing.overage_unreported = max(0, existing.overage_unreported - parked)
        _append_uncertain(existing, acc.overage_backlog_id, parked)
    # n only chooses the next new identifier. Never rewind it.
    existing.overage_backlog_n = max(existing.overage_backlog_n, acc.overage_backlog_n)


class StoreNotConfigured(RuntimeError):
    """No Durable Object binding. Parallel to access_kv.StoreNotConfigured."""


def _now_iso(moment: datetime | None = None) -> str:
    clock = moment or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    return clock.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _expired(expires_at: str, now: str) -> bool:
    return (expires_at or "") <= now


@dataclass(frozen=True)
class CreditResult:
    credited: bool
    reason: str = ""
    units: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"credited": self.credited, "reason": self.reason, "units": self.units}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CreditResult:
        return cls(bool(data.get("credited")), str(data.get("reason") or ""),
                   int(data.get("units") or 0))


@dataclass(frozen=True)
class ReserveResult:
    ok: bool
    reservation_id: int | None = None
    available: int = 0
    reserved: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "reservation_id": self.reservation_id,
                "available": self.available, "reserved": self.reserved}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ReserveResult:
        rid = data.get("reservation_id")
        return cls(bool(data.get("ok")), None if rid is None else int(rid),
                   int(data.get("available") or 0), int(data.get("reserved") or 0))


@dataclass(frozen=True)
class CommitResult:
    """A settled reservation. `overage` is units past the prepaid balance.

    Truthy when the reservation existed, so callers that only check success
    keep working. A release never produces one of these: uncommitted overage
    is capacity returned, not a charge.
    """

    ok: bool
    overage: int = 0

    def __bool__(self) -> bool:
        return self.ok

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "overage": self.overage}

    @classmethod
    def from_json(cls, data: Any) -> CommitResult:
        if isinstance(data, bool):
            return cls(data, 0)
        if not isinstance(data, dict):
            return cls(bool(data), 0)
        return cls(bool(data.get("ok")), int(data.get("overage") or 0))


@dataclass(frozen=True)
class ReadResult:
    """One metadata-read attempt. A refusal is not counted and not charged."""

    ok: bool
    reason: str = ""
    token: int | None = None
    available: int = 0
    read_count: int = 0
    read_burst: int = 0
    daily_cap: int = 0
    burst_limit: int = 0
    overage: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "reason": self.reason, "token": self.token,
            "available": self.available, "read_count": self.read_count,
            "read_burst": self.read_burst, "daily_cap": self.daily_cap,
            "burst_limit": self.burst_limit, "overage": self.overage,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ReadResult:
        token = data.get("token")
        return cls(
            bool(data.get("ok")), str(data.get("reason") or ""),
            None if token is None else int(token),
            int(data.get("available") or 0), int(data.get("read_count") or 0),
            int(data.get("read_burst") or 0), int(data.get("daily_cap") or 0),
            int(data.get("burst_limit") or 0), int(data.get("overage") or 0),
        )


@dataclass(frozen=True)
class ReversalResult:
    """What a refund or a dispute did to one pack's credits (MODEL-106).

    `found` is false when no pack payment claim carries that PaymentIntent id:
    a plan invoice, a purchase made before the id was recorded, or a charge
    that is not ours. `pending` means the pack had not been claimed yet.
    """

    found: bool
    payment_id: str = ""
    pending: bool = False
    purchased: int = 0
    refunded_share: int = 0
    removed: int = 0
    already_spent: int = 0
    expired: int = 0
    held: int = 0
    restored: int = 0
    forfeited: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "found": self.found, "payment_id": self.payment_id,
            "pending": self.pending, "purchased": self.purchased,
            "refunded_share": self.refunded_share, "removed": self.removed,
            "already_spent": self.already_spent, "expired": self.expired,
            "held": self.held, "restored": self.restored,
            "forfeited": self.forfeited,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ReversalResult:
        return cls(
            bool(data.get("found")), str(data.get("payment_id") or ""),
            bool(data.get("pending")), int(data.get("purchased") or 0),
            int(data.get("refunded_share") or 0), int(data.get("removed") or 0),
            int(data.get("already_spent") or 0), int(data.get("expired") or 0),
            int(data.get("held") or 0), int(data.get("restored") or 0),
            int(data.get("forfeited") or 0),
        )


def refunded_share(purchased: int, amount: int, amount_refunded: int,
                   full: bool) -> int:
    """Credits a refund of `amount_refunded` out of `amount` takes back.

    Proportional to the money returned, measured against the credits the pack
    was sold with, rounded up: refunding the value of the unused balance
    (terms §6.6) removes exactly the unused credits, and a fraction of a credit
    never stays with the refunded buyer. Both amounts are the Charge's, tax
    included, so a refund of the whole tax-inclusive price is a full refund.
    """
    if full or amount <= 0:
        return purchased
    share = -(-purchased * max(0, amount_refunded) // amount)
    return max(0, min(purchased, share))


def _grantable(rec: dict[str, Any]) -> int:
    """Credits a pending pack claim will still grant: bought, less refunded or forfeited."""
    return max(0, int(rec.get("units") or 0) - int(rec.get("refunded") or 0)
               - int(rec.get("forfeited") or 0))


def unclaimed_units(rec: dict[str, Any] | None) -> int | None:
    """For a pending pack payment claim, what claim would grant. None if not pending."""
    if not rec or not rec.get("pending"):
        return None
    return _grantable(rec)


@dataclass(frozen=True)
class PackGrantView:
    grant_id: str
    remaining: int
    expires_at: str
    source: str

    def to_json(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "remaining": self.remaining,
            "expires_at": self.expires_at,
            "source": self.source,
        }


@dataclass(frozen=True)
class Balance:
    holder: str
    available: int
    reserved: int
    monthly: int = 0
    packs: int = 0
    grants: tuple[PackGrantView, ...] = ()
    plan: str = ""
    overage_used: int = 0
    stripe_customer_id: str = ""
    overage_unreported: int = 0

    @property
    def total(self) -> int:
        return self.available + self.reserved

    def to_json(self) -> dict[str, Any]:
        return {
            "holder": self.holder,
            "available": self.available,
            "reserved": self.reserved,
            "total": self.total,
            "monthly": self.monthly,
            "packs": self.packs,
            "grants": [g.to_json() for g in self.grants],
            "plan": self.plan,
            "overage_used": self.overage_used,
            "stripe_customer_id": self.stripe_customer_id,
            "overage_unreported": self.overage_unreported,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Balance:
        raw_grants = data.get("grants") or []
        grants = tuple(
            PackGrantView(
                str(row.get("grant_id") or ""),
                int(row.get("remaining") or 0),
                str(row.get("expires_at") or ""),
                str(row.get("source") or ""),
            )
            for row in raw_grants if isinstance(row, dict)
        )
        return cls(
            str(data.get("holder") or ""),
            int(data.get("available") or 0),
            int(data.get("reserved") or 0),
            int(data.get("monthly") or 0),
            int(data.get("packs") or 0),
            grants,
            str(data.get("plan") or ""),
            int(data.get("overage_used") or 0),
            str(data.get("stripe_customer_id") or ""),
            int(data.get("overage_unreported") or 0),
        )


@dataclass
class _PackGrant:
    """Pack credits from one payment. `held` is frozen by an open dispute."""

    grant_id: str
    remaining: int
    expires_at: str
    source: str
    held: int = 0
    hold_id: str = ""

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "grant_id": self.grant_id,
            "remaining": self.remaining,
            "expires_at": self.expires_at,
            "source": self.source,
        }
        if self.held or self.hold_id:
            data["held"] = self.held
            data["hold_id"] = self.hold_id
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> _PackGrant:
        return cls(
            str(data.get("grant_id") or ""),
            int(data.get("remaining") or 0),
            str(data.get("expires_at") or LEGACY_EXPIRY),
            str(data.get("source") or "pack"),
            int(data.get("held") or 0),
            str(data.get("hold_id") or ""),
        )


@dataclass
class _Reservation:
    units: int
    monthly: int = 0
    packs: list[tuple[str, int]] = field(default_factory=list)
    overage: int = 0
    origin: tuple[str, int] | None = None
    allowance_generation: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "units": self.units,
            "monthly": self.monthly,
            "packs": [[grant_id, amount] for grant_id, amount in self.packs],
            "overage": self.overage,
            "origin": self.origin,
            "allowance_generation": self.allowance_generation,
        }

    @classmethod
    def from_json(cls, data: Any) -> _Reservation:
        if isinstance(data, int):
            return cls(units=int(data), monthly=0, packs=[("legacy", int(data))])
        if not isinstance(data, dict):
            return cls(units=0)
        packs = []
        for row in data.get("packs") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                packs.append((str(row[0]), int(row[1])))
            elif isinstance(row, dict):
                packs.append((str(row.get("grant_id") or ""), int(row.get("units") or 0)))
        return cls(
            units=int(data.get("units") or 0),
            monthly=int(data.get("monthly") or 0),
            packs=packs,
            overage=int(data.get("overage") or 0),
            origin=tuple(data["origin"]) if data.get("origin") else None,
            allowance_generation=int(data.get("allowance_generation") or 0),
        )


@dataclass
class _TakenRead:
    """One counted catalog read, so a failed response can give that read back."""

    day: str = ""
    minute: str = ""
    overage: int = 0
    monthly: int = 0
    packs: list[tuple[str, int]] = field(default_factory=list)
    block_before: int = 0
    block_after: int = 0
    block: int = 0
    block_succeeded: bool = False
    charge_token: int = 0
    origin: tuple[str, int] | None = None
    allowance_generation: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "day": self.day, "minute": self.minute, "overage": self.overage,
            "monthly": self.monthly,
            "packs": [[grant_id, amount] for grant_id, amount in self.packs],
            "block_before": self.block_before, "block_after": self.block_after,
            "block": self.block, "block_succeeded": self.block_succeeded,
            "charge_token": self.charge_token,
            "origin": self.origin,
            "allowance_generation": self.allowance_generation,
        }

    @classmethod
    def from_json(cls, data: Any) -> _TakenRead:
        if not isinstance(data, dict):
            return cls()
        packs = []
        for row in data.get("packs") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                packs.append((str(row[0]), int(row[1])))
        # Old tickets have no block identity or success history. Their
        # charge cannot safely be refunded after upgrading the ledger.
        return cls(
            str(data.get("day") or ""), str(data.get("minute") or ""),
            int(data.get("overage") or 0), int(data.get("monthly") or 0), packs,
            int(data.get("block_before") or 0), int(data.get("block_after") or 0),
            int(data.get("block") or 0),
            bool(data.get("block_succeeded", not data.get("block"))),
            int(data.get("charge_token") or 0),
            tuple(data["origin"]) if data.get("origin") else None,
            int(data.get("allowance_generation") or 0),
        )


@dataclass
class _Account:
    monthly: int = 0
    allowance_generation: int = 0
    # Period end of the last applied paid invoice.
    # Absent on rows written before this field: from_json loads that as 0.
    invoice_period_watermark: int = 0
    # Start of the paid period whose end is the watermark. 0 means a row stored
    # before this field, so the start is unknown.
    paid_period_start: int = 0
    # Terminal cancellation time. 0 means this row has no cancellation.
    canceled_at: int = 0
    # Subscription that cancellation belongs to. Empty means the id was not stored.
    canceled_subscription_id: str = ""
    # Accepted set_monthly opens the entitlement; accepted clear_monthly closes it.
    # None means the account was stored before this field. The view derives it.
    entitlement_generation: int = 0
    monthly_entitled: bool | None = None
    reserved: int = 0
    next_res: int = 1
    reservations: dict[int, _Reservation] = field(default_factory=dict)
    packs: list[_PackGrant] = field(default_factory=list)
    plan: str = ""
    overage_used: int = 0
    stripe_customer_id: str = ""
    meter_id: str = ""
    read_day: str = ""
    read_count: int = 0
    read_minute: str = ""
    read_burst: int = 0
    reads_in_block: int = 0
    read_block: int = 0
    read_block_size: int = 0
    next_read: int = 1
    taken_reads: dict[int, _TakenRead] = field(default_factory=dict)
    overage_unreported: int = 0
    overage_backlog_n: int = 0
    overage_backlog_open: int = 0
    overage_backlog_id: str = ""
    overage_uncertain: list[tuple[str, int, int]] = field(default_factory=list)
    overage_pending: list[tuple[str, int, int]] = field(default_factory=list)
    overage_unreconciled: int = 0
    rotation: dict[str, Any] | None = None
    # Fingerprint of the key this account funds. Empty on a row stored before the field.
    bound_fingerprint: str = ""
    # MODEL-617: recent commits, "<holder>|<reservation>" -> unix time.
    # Absent on a row stored before the field: loads as empty.
    settled: dict[str, int] = field(default_factory=dict)
    # MODEL-618: how this key was issued ("claim:<payment id>" or
    # "rotation:<old holder>"), until it is first presented on a paid call.
    # A used key is never replaced by a retry.
    issued_by: str = ""

    def overage_open(self) -> int:
        return sum(item.overage for item in self.reservations.values()
                   if item.allowance_generation == self.allowance_generation)

    def live_packs(self, now: str) -> list[_PackGrant]:
        return [g for g in self.packs if g.remaining > 0 and not _expired(g.expires_at, now)]

    def pack_remaining(self, now: str) -> int:
        return sum(g.remaining for g in self.live_packs(now))

    def available_at(self, now: str) -> int:
        return max(0, self.monthly) + self.pack_remaining(now)

    def drop_expired(self, now: str) -> None:
        self.packs = [g for g in self.packs
                      if (g.remaining > 0 or g.held > 0) and not _expired(g.expires_at, now)]

    def to_json(self) -> dict[str, Any]:
        body = {
            "monthly": self.monthly,
            "allowance_generation": self.allowance_generation,
            "invoice_period_watermark": self.invoice_period_watermark,
            "paid_period_start": self.paid_period_start,
            "canceled_at": self.canceled_at,
            "canceled_subscription_id": self.canceled_subscription_id,
            "entitlement_generation": self.entitlement_generation,
            "monthly_entitled": self.monthly_entitled,
            "available": self.monthly + sum(g.remaining for g in self.packs if g.remaining > 0),
            "reserved": self.reserved,
            "next_res": self.next_res,
            "reservations": {str(k): v.to_json() for k, v in self.reservations.items()},
            "packs": [g.to_json() for g in self.packs],
            "plan": self.plan,
            "overage_used": self.overage_used,
            "stripe_customer_id": self.stripe_customer_id,
            "meter_id": self.meter_id,
            "read_day": self.read_day,
            "read_count": self.read_count,
            "read_minute": self.read_minute,
            "read_burst": self.read_burst,
            "reads_in_block": self.reads_in_block,
            "read_block": self.read_block,
            "read_block_size": self.read_block_size,
            "next_read": self.next_read,
            "taken_reads": {str(k): v.to_json() for k, v in self.taken_reads.items()},
            "overage_unreported": self.overage_unreported,
            "overage_backlog_n": self.overage_backlog_n,
            "overage_backlog_open": self.overage_backlog_open,
            "overage_backlog_id": self.overage_backlog_id,
            "overage_uncertain": [
                {"identifier": ident, "units": units, "created_at": created_at}
                for ident, units, created_at in self.overage_uncertain
            ],
            "overage_pending": [
                {"identifier": ident, "units": units, "created_at": created_at}
                for ident, units, created_at in self.overage_pending
            ],
            "overage_unreconciled": self.overage_unreconciled,
            **({"rotation": self.rotation} if self.rotation is not None else {}),
        }
        if self.monthly_entitled is None:
            body.pop("monthly_entitled", None)
        if self.bound_fingerprint:
            body["bound_fingerprint"] = self.bound_fingerprint
        if self.settled:
            body["settled"] = dict(self.settled)
        if self.issued_by:
            body["issued_by"] = self.issued_by
        return body

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> _Account:
        raw = data.get("reservations") or {}
        reservations = {int(k): _Reservation.from_json(v) for k, v in raw.items()}
        packs = [_PackGrant.from_json(row) for row in (data.get("packs") or [])
                 if isinstance(row, dict)]
        raw_reads = data.get("taken_reads") or {}
        taken = {int(k): _TakenRead.from_json(v) for k, v in raw_reads.items()
                 if isinstance(v, dict)}
        uncertain, uncertain_overflow = _uncertain_rows(data.get("overage_uncertain"))
        pending, pending_overflow = _uncertain_rows(
            data.get("overage_pending"), cap=PENDING_METER_CAP)
        if "overage_unreported" in data:
            unreported = int(data.get("overage_unreported") or 0)
        else:
            unreported = sum(
                int(row.get("units") or 0)
                for row in (data.get("unreported_overage") or [])
                if isinstance(row, dict))
        monthly = int(data.get("monthly") or 0)
        if not packs and "available" in data and "monthly" not in data:
            leftover = int(data.get("available") or 0)
            if leftover > 0:
                packs = [_PackGrant(
                    grant_id="legacy", remaining=leftover,
                    expires_at=LEGACY_EXPIRY, source="legacy")]
        return cls(
            monthly=monthly,
            allowance_generation=int(data.get("allowance_generation") or 0),
            invoice_period_watermark=int(data.get("invoice_period_watermark") or 0),
            paid_period_start=int(data.get("paid_period_start") or 0),
            canceled_at=int(data.get("canceled_at") or 0),
            canceled_subscription_id=str(data.get("canceled_subscription_id") or ""),
            entitlement_generation=int(data.get("entitlement_generation") or 0),
            monthly_entitled=(bool(data["monthly_entitled"])
                              if "monthly_entitled" in data else None),
            reserved=int(data.get("reserved") or 0),
            next_res=int(data.get("next_res") or 1),
            reservations=reservations,
            packs=packs,
            plan=str(data.get("plan") or ""),
            overage_used=int(data.get("overage_used") or 0),
            stripe_customer_id=str(data.get("stripe_customer_id") or ""),
            meter_id=str(data.get("meter_id") or ""),
            read_day=str(data.get("read_day") or ""),
            read_count=int(data.get("read_count") or 0),
            read_minute=str(data.get("read_minute") or ""),
            read_burst=int(data.get("read_burst") or 0),
            reads_in_block=int(data.get("reads_in_block") or 0),
            read_block=int(data.get("read_block") or 0),
            read_block_size=int(data.get("read_block_size") or 0),
            next_read=int(data.get("next_read") or 1),
            taken_reads=taken,
            overage_unreported=unreported + pending_overflow,
            overage_backlog_n=int(data.get("overage_backlog_n") or 0),
            overage_backlog_open=int(data.get("overage_backlog_open") or 0),
            overage_backlog_id=str(data.get("overage_backlog_id") or ""),
            overage_uncertain=uncertain,
            overage_pending=pending,
            overage_unreconciled=int(data.get("overage_unreconciled") or 0) + uncertain_overflow,
            rotation=data.get("rotation"),
            bound_fingerprint=str(data.get("bound_fingerprint") or ""),
            settled=_settled_from_json(data.get("settled")),
            issued_by=str(data.get("issued_by") or ""),
        )


def _settled_from_json(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, at in raw.items():
        try:
            out[str(key)] = int(at)
        except (TypeError, ValueError):
            continue
    return out


def _period_predates_cancellation(period_start: int, period_end: int,
                                  canceled_at: int) -> bool:
    """Whether this invoice period is stale against a terminal cancellation.

    No period end stays stale. A known start is stale when it is before the
    cancellation. An unknown start is stale when the period ended at or before it.
    """
    if not period_end:
        return True
    if period_start:
        return period_start < canceled_at
    return period_end <= canceled_at


def _implied_entitled(acc: _Account) -> bool:
    """Whether the ledger's current state is a paid entitlement.

    An explicit flag wins. An account stored before the flag is entitled when
    it still holds monthly units, or when a paid watermark has no cancellation.
    """
    if acc.monthly_entitled is not None:
        return bool(acc.monthly_entitled)
    if acc.monthly > 0:
        return True
    return acc.invoice_period_watermark > 0 and not acc.canceled_at


def _cancellation_blocks_grant(period_start: int, period_end: int, canceled_at: int,
                               grant_subscription: str, canceled_subscription: str) -> bool:
    """Whether this grant is stale because of a stored cancellation.

    Both subscription ids known and different: that cancellation does not apply.
    Either id unknown, or the same id: the period rule applies. No period is stale.
    """
    if not canceled_at:
        return False
    if (grant_subscription and canceled_subscription
            and grant_subscription != canceled_subscription):
        return False
    return _period_predates_cancellation(period_start, period_end, canceled_at)


def _completed_claim(claim: dict[str, Any] | None) -> dict[str, Any]:
    """Mark a claim complete and keep its nonce until the handler drops it.

    The nonce is not the key. A completed claim with no nonce cannot be shown again.
    """
    done: dict[str, Any] = {"stage": "complete"}
    if not claim:
        return done
    nonce = claim.get("nonce")
    if not nonce:
        return done
    done["nonce"] = nonce
    if claim.get("holder"):
        done["holder"] = claim["holder"]
    if "units" in claim:
        done["units"] = claim["units"]
    if claim.get("shown_at"):
        done["shown_at"] = claim["shown_at"]
    return done


def _ended_claim(claim: dict[str, Any]) -> dict[str, Any]:
    ended: dict[str, Any] = {"stage": "complete"}
    if claim.get("void"):
        ended.update(void=claim["void"], holder=claim.get("holder", ""))
    return ended


def _ended_rotation(rotation: dict[str, Any]) -> dict[str, Any]:
    ended: dict[str, Any] = {"stage": "complete"}
    if rotation.get("void"):
        ended["void"] = rotation["void"]
    return ended


def _in_window(since: Any, at: str) -> bool:
    if not since:
        return False
    clock = datetime.fromisoformat(at.replace("Z", "+00:00")) if at else datetime.now(UTC)
    return 0 <= _elapsed(str(since), clock) <= REDELIVERY_SECONDS


@dataclass
class LedgerState:
    """The whole ledger. One object, so every mutation is ordered against every other."""

    accounts: dict[str, _Account] = field(default_factory=dict)
    payments: dict[str, dict[str, Any]] = field(default_factory=dict)
    meter_aliases: dict[str, tuple[str, str]] = field(default_factory=dict)

    def _acc(self, holder: str) -> _Account:
        acc = self.accounts.get(holder)
        if acc is None:
            acc = _Account()
            self.accounts[holder] = acc
        return acc

    def _meter_acc(self, holder: str) -> _Account | None:
        """Resolve reporting state without granting a revoked holder access."""
        return self.accounts.get(self._funding_holder(holder))

    def _funding_holder(self, holder: str) -> str:
        """A transferred name funds the live account. Draws still refuse the alias."""
        target, _meter_id = self.meter_aliases.get(holder, (holder, ""))
        return target

    def _finalization(self, holder: str, token: int, *, read: bool = False
                      ) -> tuple[_Account | None, int]:
        acc = self._meter_acc(holder)
        if acc is not None:
            pending = acc.taken_reads if read else acc.reservations
            for current, record in pending.items():
                if (record.origin == (holder, int(token)) or (
                        record.origin is None and holder not in self.meter_aliases
                        and current == int(token))):
                    return acc, current
        return None, int(token)

    def credit(self, holder: str, payment_id: str, units: int,
               tx: str, expires_at: str = "", source: str = "x402") -> CreditResult:
        """ADD pack credits. Idempotent on payment_id. Same bucket as a card pack.

        A `pending` claim (see `expect`) is granted here, to this holder, less
        anything a refund or a lost dispute took before claim, and held if a
        dispute is still open.
        """
        holder = self._funding_holder(holder)
        rec = self.payments.get(payment_id)
        if rec is not None and rec.get("pending"):
            claim = rec.get("claim")
            if claim is not None and claim.get("holder") != holder:
                return CreditResult(False, "conflict", int(rec.get("units") or 0))
            return self._grant_pending(holder, payment_id, rec, expires_at, source)
        if rec is not None:
            reason = "replay" if rec.get("holder") == holder else "conflict"
            return CreditResult(False, reason, int(rec.get("units") or 0))
        if units < 1:
            return CreditResult(False, "zero", 0)
        expiry = expires_at or LEGACY_EXPIRY
        self.payments[payment_id] = {
            "holder": holder, "units": int(units), "tx": tx,
            "kind": "pack", "source": source, "expires_at": expiry,
        }
        acc = self._acc(holder)
        # A top-up bought with this key proves it is in the buyer's hands:
        # no retry may replace it any more (MODEL-618).
        self._first_draw(acc)
        acc.packs.append(_PackGrant(
            grant_id=payment_id, remaining=int(units),
            expires_at=expiry, source=source or "pack"))
        return CreditResult(True, "", int(units))

    def _grant_pending(self, holder: str, payment_id: str, rec: dict[str, Any],
                       expires_at: str, source: str) -> CreditResult:
        units = _grantable(rec)
        expiry = expires_at or LEGACY_EXPIRY
        rec.pop("pending", None)
        rec.update({"holder": holder, "expires_at": expiry})
        if "claim" in rec:
            rec["claim"] = _completed_claim(rec.get("claim"))
        if units < 1:
            return CreditResult(False, "refunded", 0)
        grant = _PackGrant(grant_id=payment_id, remaining=units, expires_at=expiry,
                           source=source or rec.get("source") or "pack")
        if rec.get("hold"):
            grant.remaining, grant.held, grant.hold_id = 0, units, str(rec["hold"])
            rec["held"] = units
        acc = self._acc(holder)
        # A Checkout top-up bought with this key proves it is in the buyer's
        # hands (MODEL-618). A purchase's own first grant runs before its key
        # is shown, when nothing is marked yet, so this changes nothing there.
        self._first_draw(acc)
        acc.packs.append(grant)
        return CreditResult(True, "", units)

    def expect(self, payment_id: str, units: int, tx: str,
               source: str = "pack") -> CreditResult:
        """Record a paid pack that has no holder yet. `credit` grants it at claim.

        Idempotent on payment_id; a claim already credited is left alone. `tx`
        is the Stripe PaymentIntent id, so a refund or a dispute that arrives
        before claim can still find this purchase.
        """
        if payment_id in self.payments:
            return CreditResult(False, "replay", int(self.payments[payment_id].get("units") or 0))
        if units < 1:
            return CreditResult(False, "zero", 0)
        self.payments[payment_id] = {
            "holder": "", "units": int(units), "tx": tx, "kind": "pack",
            "source": source, "pending": True,
        }
        return CreditResult(True, "pending", int(units))

    def payment(self, payment_id: str) -> dict[str, Any] | None:
        rec = self.payments.get(payment_id)
        return dict(rec) if rec is not None else None

    def claim_state(self, payment_id: str) -> dict[str, Any] | None:
        rec = self.payments.get(payment_id)
        claim = rec.get("claim") if rec is not None else None
        return json.loads(json.dumps(claim)) if claim is not None else None

    def save_claim(self, payment_id: str, data: dict[str, Any], *,
                   kind: str, units: int, tx: str) -> None:
        rec = self.payments.get(payment_id)
        if rec is None:
            rec = {"holder": "", "units": int(units), "tx": tx,
                   "kind": kind, "pending": True}
            self.payments[payment_id] = rec
        previous = rec.get("claim")
        if previous is not None and previous.get("stage") == "complete":
            return
        if (not rec.get("pending") and rec.get("holder")
                and rec["holder"] != data["holder"]):
            raise ValueError("payment holder is already assigned")
        rec["claim"] = json.loads(json.dumps(data))
        if rec.get("pending"):
            rec["holder"] = data["holder"]

    def finish_claim(self, payment_id: str) -> None:
        rec = self.payments[payment_id]
        rec["claim"] = _completed_claim(rec.get("claim"))
        rec.pop("pending", None)

    def drop_claim_nonce(self, payment_id: str) -> None:
        """End a claim's replacement window, and drop any unfinished
        replacement (MODEL-618). A pending cleanup of a voided key is kept."""
        rec = self.payments.get(payment_id)
        if not rec:
            return
        claim = rec.get("claim")
        if not isinstance(claim, dict) or not (
                claim.get("nonce") or claim.get("shown_at") or claim.get("reissue")):
            return
        rec["claim"] = _ended_claim(claim)
        rec.pop("pending", None)

    def expire_redelivery(self, now: datetime | None = None) -> None:
        """End replacement windows that have run out (MODEL-618).

        An unfinished replacement is dropped with its window, never completed
        later. Only a pending cleanup of a key already voided is kept.
        """
        clock = now or datetime.now(UTC)
        for rec in self.payments.values():
            claim = rec.get("claim")
            if (isinstance(claim, dict) and claim.get("stage") == "complete"
                    and claim.get("shown_at")
                    and _elapsed(claim["shown_at"], clock) > REDELIVERY_SECONDS):
                rec["claim"] = _ended_claim(claim)
        for acc in self.accounts.values():
            rotation = acc.rotation
            if (isinstance(rotation, dict) and rotation.get("stage") == "complete"
                    and rotation.get("completed_at")
                    and _elapsed(rotation["completed_at"], clock) > REDELIVERY_SECONDS):
                acc.rotation = _ended_rotation(rotation)

    def note_claim_shown(self, payment_id: str, shown_at: str) -> None:
        """The key was shown: drop its nonce and open the replacement window.

        Only the holder (a hash) is kept. Only the first showing starts the
        window, so a retry never extends it (MODEL-618).
        """
        rec = self.payments.get(payment_id)
        claim = rec.get("claim") if rec else None
        if not isinstance(claim, dict) or claim.get("stage") != "complete":
            return
        claim.pop("nonce", None)
        rec.pop("pending", None)
        if not claim.get("shown_at"):
            claim["shown_at"] = str(shown_at)
            holder = str(claim.get("holder") or "")
            if holder:
                # Until this key is first used, a retry may replace it.
                self._acc(self._funding_holder(holder)).issued_by = f"claim:{payment_id}"

    def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                   units: int, plan: str = "", customer_id: str = "",
                   subscription_id: str = "") -> CreditResult:
        rec = self.payments.get(claim_id)
        claim = rec.get("claim") if rec is not None else None
        if claim is None or rec.get("holder") != holder:
            return CreditResult(False, "conflict", 0)
        if claim.get("stage") == "complete":
            return CreditResult(False, "replay", int(rec.get("units") or 0))
        if claim.get("holder") != holder:
            return CreditResult(False, "conflict", 0)
        result = self.set_monthly(
            holder, units, invoice_id, plan, customer_id,
            subscription_id=subscription_id)
        if result.credited or result.reason == "replay":
            self.finish_claim(claim_id)
        return result

    def _pack_claim(self, tx: str) -> tuple[str, dict[str, Any]] | None:
        if not tx:
            return None
        for payment_id, rec in self.payments.items():
            if rec.get("kind") == "pack" and rec.get("tx") == tx:
                return payment_id, rec
        return None

    def _grant(self, grant_id: str) -> _PackGrant | None:
        """The grant wherever it now lives. Rotation moves accounts, not ids."""
        for acc in self.accounts.values():
            for grant in acc.packs:
                if grant.grant_id == grant_id:
                    return grant
        return None

    def refund(self, tx: str, amount: int, amount_refunded: int, full: bool,
               now: str = "") -> ReversalResult:
        """Take back the refunded share of this pack's unspent credits.

        `amount_refunded` is the Charge's running total, so the share is a
        target, not an increment: a replayed or re-sent event removes nothing
        more. Credits already spent (or reserved by a request in flight) are
        not clawed back; they are reported as `already_spent`, and a reserved
        request released afterwards returns its credits to the refund, not to
        the key.
        """
        clock = now or _now_iso()
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased = int(rec.get("units") or 0)
        target = refunded_share(purchased, int(amount), int(amount_refunded), bool(full))
        before = int(rec.get("refunded") or 0)
        pending = bool(rec.get("pending"))
        delta = target - before
        if delta <= 0:
            return ReversalResult(True, payment_id, pending, purchased, before)
        rec["refunded"] = target
        if pending:
            removable = max(0, purchased - before - int(rec.get("forfeited") or 0))
            return ReversalResult(True, payment_id, True, purchased, target,
                                  removed=min(delta, removable))
        grant = self._grant(payment_id)
        expired = 0
        removed = 0
        if grant is not None and _expired(grant.expires_at, clock):
            expired = min(delta, grant.remaining + grant.held)
            grant.remaining = grant.held = 0
        elif grant is not None:
            removed = min(delta, grant.remaining)
            grant.remaining -= removed
            from_held = min(delta - removed, grant.held)
            grant.held -= from_held
            removed += from_held
        elif _expired(str(rec.get("expires_at") or LEGACY_EXPIRY), clock):
            expired = delta
        spent = delta - removed - expired
        if spent:
            rec["owed"] = int(rec.get("owed") or 0) + spent
        return ReversalResult(True, payment_id, False, purchased, target,
                              removed=removed, already_spent=spent, expired=expired)

    def hold(self, tx: str, dispute_id: str, now: str = "") -> ReversalResult:
        """Freeze this pack's unspent credits while `dispute_id` is open."""
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased = int(rec.get("units") or 0)
        pending = bool(rec.get("pending"))
        if rec.get("hold") or dispute_id in (rec.get("closed_disputes") or []):
            return ReversalResult(True, payment_id, pending, purchased)
        rec["hold"] = dispute_id
        if pending:
            rec["held"] = _grantable(rec)
            return ReversalResult(True, payment_id, True, purchased, held=rec["held"])
        grant = self._grant(payment_id)
        if grant is None:
            return ReversalResult(True, payment_id, False, purchased)
        units = grant.remaining
        grant.held += units
        grant.remaining = 0
        grant.hold_id = dispute_id
        rec["held"] = grant.held
        return ReversalResult(True, payment_id, False, purchased, held=units)

    def end_hold(self, tx: str, dispute_id: str, restore: bool,
                 now: str = "") -> ReversalResult:
        """Close `dispute_id`: give the held credits back, or forfeit them."""
        clock = now or _now_iso()
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased = int(rec.get("units") or 0)
        pending = bool(rec.get("pending"))
        closed = list(rec.get("closed_disputes") or [])
        if dispute_id in (rec.get("dispute_outcomes") or {}):
            return ReversalResult(True, payment_id, pending, purchased)
        if dispute_id not in closed:
            closed.append(dispute_id)
        rec["closed_disputes"] = closed
        rec.setdefault("dispute_outcomes", {})[dispute_id] = "restore" if restore else "forfeit"
        if restore and rec.get("hold") != dispute_id:
            return ReversalResult(True, payment_id, pending, purchased)
        rec.pop("hold", None)
        if pending:
            # A refund since the hold may have shrunk what claim would grant.
            held = int(rec.pop("held", 0) or 0)
            units = min(held, _grantable(rec)) if restore else _grantable(rec)
            if restore:
                return ReversalResult(True, payment_id, True, purchased, restored=units)
            rec["forfeited"] = int(rec.get("forfeited") or 0) + units
            return ReversalResult(True, payment_id, True, purchased, forfeited=units)
        rec.pop("held", None)
        grant = self._grant(payment_id)
        if grant is None:
            return ReversalResult(True, payment_id, False, purchased)
        units = grant.held if restore else grant.held + grant.remaining
        grant.held = 0
        grant.hold_id = ""
        if not restore:
            grant.remaining = 0
            rec["forfeited"] = int(rec.get("forfeited") or 0) + units
            return ReversalResult(True, payment_id, False, purchased, forfeited=units)
        if _expired(grant.expires_at, clock):
            return ReversalResult(True, payment_id, False, purchased, expired=units)
        grant.remaining += units
        return ReversalResult(True, payment_id, False, purchased, restored=units)

    def set_monthly(self, holder: str, units: int, invoice_id: str,
                    plan: str = "", customer_id: str = "",
                    period_end: int = 0, period_start: int = 0,
                    subscription_id: str = "") -> CreditResult:
        """SET remaining monthly allowance. Reset, no rollover. Idempotent on invoice_id.

        A new invoice zeroes overage used this period.
        A replay does not, so a repeated webhook cannot hand the cap back.
        `period_end` is the invoice period. A period that ends before the stored
        watermark is stale and does not change the allowance. An equal end with
        a different invoice id applies. The same invoice id is a replay.
        `period_start` of 0 leaves a stored start alone.
        A cancellation applies when `subscription_id` matches the stored one,
        or when either id is unknown. A different known subscription is not
        stale because of it. No period is stale under that rule. An accepted
        grant clears the stored cancellation.
        """
        holder = self._funding_holder(holder)
        rec = self.payments.get(invoice_id)
        if rec is not None:
            claim = rec.get("claim")
            if (not rec.get("pending") or rec.get("kind") != "monthly"
                    or (claim is not None and claim.get("holder") != holder)):
                reason = "replay" if rec.get("holder") == holder else "conflict"
                return CreditResult(False, reason, int(rec.get("units") or 0))
        period_end = int(period_end or 0)
        period_start = int(period_start or 0)
        current = self.accounts.get(holder)
        mark = current.invoice_period_watermark if current is not None else 0
        canceled = current.canceled_at if current is not None else 0
        canceled_subscription = (
            current.canceled_subscription_id if current is not None else "")
        if period_end and mark and period_end < mark:
            return CreditResult(False, "stale", 0)
        if _cancellation_blocks_grant(
                period_start, period_end, canceled, str(subscription_id or ""),
                canceled_subscription):
            return CreditResult(False, "stale", 0)
        if units < 0:
            return CreditResult(False, "zero", 0)
        updated = {
            "holder": holder, "units": int(units), "tx": invoice_id,
            "kind": "monthly", "plan": plan,
        }
        if rec is not None and "claim" in rec:
            updated["claim"] = _completed_claim(rec.get("claim"))
        self.payments[invoice_id] = updated
        acc = self._acc(holder)
        acc.monthly = int(units)
        acc.allowance_generation += 1
        acc.entitlement_generation += 1
        acc.monthly_entitled = True
        acc.overage_used = 0
        if period_end:
            acc.invoice_period_watermark = max(acc.invoice_period_watermark, period_end)
        if period_start:
            acc.paid_period_start = period_start
        acc.canceled_at = 0
        acc.canceled_subscription_id = ""
        if plan:
            acc.plan = plan
        if customer_id:
            acc.stripe_customer_id = customer_id
        return CreditResult(True, "", int(units))

    def clear_monthly(self, holder: str, period_end: int = 0,
                      watermark: int = 0, subscription_id: str = "") -> CreditResult:
        """Zero the monthly allowance and stop overage. Pack grants are untouched.

        `period_end` is a failed invoice. It does not move the watermark, so the
        same period can still be paid afterwards. `watermark` is a cancellation
        time. It is stale only when it is before the stored paid period start.
        A stored watermark with no start still clears. An accepted cancellation
        stores that time on `canceled_at` and the subscription id beside it,
        and leaves the paid-period watermark.
        """
        holder = self._funding_holder(holder)
        period_end = int(period_end or 0)
        watermark = int(watermark or 0)
        current = self.accounts.get(holder)
        mark = current.invoice_period_watermark if current is not None else 0
        if watermark:
            start = current.paid_period_start if current is not None else 0
            if start and watermark < start:
                return CreditResult(False, "stale", 0)
        elif period_end and mark and period_end <= mark:
            return CreditResult(False, "stale", 0)
        acc = self._acc(holder)
        if watermark and int(watermark) >= acc.canceled_at:
            acc.canceled_at = int(watermark)
            acc.canceled_subscription_id = str(subscription_id or "")
        elif watermark:
            acc.canceled_at = max(acc.canceled_at, int(watermark))
        acc.monthly = 0
        acc.allowance_generation += 1
        acc.entitlement_generation += 1
        acc.monthly_entitled = False
        acc.overage_used = 0
        acc.plan = ""
        return CreditResult(True, "cleared", 0)

    def invoice_watermark(self, holder: str) -> int:
        holder = self._funding_holder(holder)
        acc = self.accounts.get(holder)
        if acc is None:
            return 0
        return int(acc.invoice_period_watermark)

    def entitlement_view(self, holder: str) -> dict[str, Any]:
        """Generation and whether the last accepted allowance write is open."""
        holder = self._funding_holder(holder)
        acc = self.accounts.get(holder)
        if acc is None:
            return {"generation": 0, "entitled": False, "canceled_at": 0}
        return {
            "generation": int(acc.entitlement_generation),
            "entitled": _implied_entitled(acc),
            "canceled_at": int(acc.canceled_at),
        }

    def note_key_binding(self, holder: str, fingerprint: str) -> None:
        """Record the key fingerprint this account funds."""
        self._acc(self._funding_holder(holder)).bound_fingerprint = str(fingerprint or "")

    def key_binding(self, holder: str) -> str:
        """The key fingerprint this account funds, or empty when none is recorded."""
        acc = self.accounts.get(self._funding_holder(holder))
        if acc is None:
            return ""
        return str(acc.bound_fingerprint or "")

    def transfer(self, src: str, dst: str) -> bool:
        """Move an account to a new holder (key rotation)."""
        if not src or src == dst:
            return False
        acc = self.accounts.get(src)
        if acc is None:
            return False
        rotation = acc.rotation
        if rotation is not None and rotation.get("stage") != "prepared":
            return False
        for token, reservation in acc.reservations.items():
            if reservation.origin is None:
                reservation.origin = (src, token)
        for token, taken in acc.taken_reads.items():
            if taken.origin is None:
                taken.origin = (src, token)
        self.accounts.pop(src)
        if rotation is not None:
            acc.rotation = None
            self.accounts[src] = _Account(rotation={**rotation, "stage": "transferred"})
        for alias, (target, meter_id) in list(self.meter_aliases.items()):
            if target == src:
                self.meter_aliases[alias] = (dst, meter_id)
        self.meter_aliases.pop(dst, None)
        self.meter_aliases[src] = (dst, _ensure_meter_id(acc))
        for rec in self.payments.values():
            if rec.get("holder") == src:
                rec["holder"] = dst
        existing = self.accounts.get(dst)
        if existing is None:
            _stamp_backlog_id(acc)
            acc.issued_by = f"rotation:{src}" if rotation is not None else ""
            self.accounts[dst] = acc
            return True
        existing.settled.update(acc.settled)
        _prune_settled(existing, _unix_now())
        if rotation is not None:
            existing.issued_by = f"rotation:{src}"
        if existing.reservations or existing.taken_reads:
            _ensure_meter_id(existing)
        existing.monthly += acc.monthly
        existing.invoice_period_watermark = max(
            existing.invoice_period_watermark, acc.invoice_period_watermark)
        if (acc.paid_period_start
                and acc.invoice_period_watermark >= existing.invoice_period_watermark):
            existing.paid_period_start = acc.paid_period_start
        if acc.entitlement_generation >= existing.entitlement_generation:
            existing.entitlement_generation = acc.entitlement_generation
            existing.monthly_entitled = acc.monthly_entitled
            existing.canceled_at = acc.canceled_at
            existing.canceled_subscription_id = acc.canceled_subscription_id
        existing.reserved += acc.reserved
        existing.packs.extend(acc.packs)
        offset = existing.next_res
        for rid, reservation in acc.reservations.items():
            reservation.allowance_generation = (
                existing.allowance_generation
                if reservation.allowance_generation == acc.allowance_generation else -1)
            existing.reservations[offset + rid] = reservation
        existing.next_res = offset + acc.next_res
        if acc.plan and not existing.plan:
            existing.plan = acc.plan
        existing.overage_used += acc.overage_used
        if acc.stripe_customer_id and not existing.stripe_customer_id:
            existing.stripe_customer_id = acc.stripe_customer_id
        if not existing.read_day or (acc.read_day and acc.read_day > existing.read_day):
            existing.read_day = acc.read_day
            existing.read_count = acc.read_count
            existing.reads_in_block = acc.reads_in_block
            existing.read_block = acc.read_block + existing.next_read if acc.read_block else 0
            existing.read_block_size = acc.read_block_size
        elif acc.read_day and acc.read_day == existing.read_day:
            existing.read_count += acc.read_count
            existing.reads_in_block = 0
        if not existing.read_minute or (acc.read_minute and acc.read_minute > existing.read_minute):
            existing.read_minute = acc.read_minute
            existing.read_burst = acc.read_burst
        elif acc.read_minute and acc.read_minute == existing.read_minute:
            existing.read_burst += acc.read_burst
        read_offset = existing.next_read
        for token, taken in acc.taken_reads.items():
            taken.allowance_generation = (
                existing.allowance_generation
                if taken.allowance_generation == acc.allowance_generation else -1)
            if taken.block:
                taken.block += read_offset
            if taken.charge_token:
                taken.charge_token += read_offset
            existing.taken_reads[read_offset + token] = taken
        existing.next_read = read_offset + max(acc.next_read, 1)
        _move_meter_tail(existing, acc)
        if acc.bound_fingerprint:
            existing.bound_fingerprint = acc.bound_fingerprint
        return True

    def rotation_state(self, holder: str) -> dict[str, Any] | None:
        acc = self.accounts.get(holder)
        return (json.loads(json.dumps(acc.rotation))
                if acc is not None and acc.rotation is not None else None)

    def save_rotation(self, holder: str, data: dict[str, Any]) -> None:
        if data.get("stage") == "complete":
            # MODEL-618: a completed rotation keeps what re-derives the new
            # key from the old one (never the key itself) for the redelivery
            # window. Completing again changes nothing, so the window never
            # restarts and `used` is never cleared.
            acc = self._acc(holder)
            previous = acc.rotation or {}
            if previous.get("stage") == "complete":
                return
            kept: dict[str, Any] = {"stage": "complete"}
            if data.get("completed_at") and data.get("nonce"):
                for name in ("nonce", "key_record", "created_at", "completed_at", "retry"):
                    if name in data:
                        kept[name] = data[name]
                if previous.get("used"):
                    kept["used"] = True
            acc.rotation = json.loads(json.dumps(kept))
            return
        self._acc(holder).rotation = json.loads(json.dumps(data))

    def end_redelivery(self, holder: str) -> None:
        """Drop the material that re-derives a rotated key (MODEL-618)."""
        acc = self.accounts.get(holder)
        if acc is not None and acc.rotation is not None and (
                acc.rotation.get("stage") == "complete"):
            acc.rotation = _ended_rotation(acc.rotation)

    def _first_draw(self, acc: _Account) -> None:
        """The new key reached a paid call (even a refused one): it is in the
        caller's hands, so no retry may replace or revoke it any more."""
        source = acc.issued_by
        if not source:
            return
        acc.issued_by = ""
        kind, _, name = source.partition(":")
        if kind == "claim":
            rec = self.payments.get(name) or {}
            claim = rec.get("claim")
            if isinstance(claim, dict):
                claim["used"] = True
        elif kind == "rotation":
            old = self.accounts.get(name)
            if old is not None and old.rotation is not None:
                old.rotation["used"] = True

    def _move_issue(self, src: str, dst: str, issued_by: str) -> None:
        """Move a never-used key's account to its replacement (MODEL-618)."""
        self.transfer(src, dst)
        acc = self._acc(dst)
        old_fp, new_fp = src.removeprefix("key:"), dst.removeprefix("key:")
        if acc.bound_fingerprint == old_fp:
            acc.bound_fingerprint = new_fp
        acc.issued_by = issued_by

    def begin_claim_reissue(self, payment_id: str, nonce: str, at: str = "") -> str:
        """Record the nonce of a replacement claim key, or return the one
        already started. Refused for a used key or after the window."""
        claim = (self.payments.get(payment_id) or {}).get("claim")
        if (not isinstance(claim, dict) or claim.get("stage") != "complete"
                or claim.get("used") or not _in_window(claim.get("shown_at"), at)):
            return ""
        if not claim.get("reissue"):
            claim["reissue"] = str(nonce)
        return str(claim["reissue"])

    def reissue_claim(self, payment_id: str, new_holder: str, at: str = "") -> bool:
        """One write: the funds move to the replacement and the earlier key
        funds nothing (it becomes an alias). Refused, and the unfinished
        replacement dropped, if the earlier key was used or the window ended.
        The earlier key's hash stays as `void` until its row is revoked."""
        rec = self.payments.get(payment_id) or {}
        claim = rec.get("claim")
        if not isinstance(claim, dict) or not claim.get("reissue"):
            return False
        if claim.get("used") or not _in_window(claim.get("shown_at"), at):
            claim.pop("reissue", None)
            return False
        old = str(claim.get("holder") or "")
        if old and old != new_holder:
            self._move_issue(old, new_holder, f"claim:{payment_id}")
            claim["void"] = old.removeprefix("key:")
        claim["holder"] = new_holder
        rec["holder"] = new_holder
        claim.pop("reissue", None)
        return True

    def clear_claim_void(self, payment_id: str) -> None:
        claim = (self.payments.get(payment_id) or {}).get("claim")
        if isinstance(claim, dict):
            claim.pop("void", None)
            if set(claim) <= {"stage", "holder"}:
                claim.pop("holder", None)

    def begin_rotation_reissue(self, holder: str, nonce: str, at: str = "") -> str:
        acc = self.accounts.get(holder)
        rotation = acc.rotation if acc is not None else None
        if (not isinstance(rotation, dict) or rotation.get("stage") != "complete"
                or not rotation.get("nonce") or rotation.get("used")
                or not _in_window(rotation.get("completed_at"), at)):
            return ""
        if not rotation.get("reissue"):
            rotation["reissue"] = str(nonce)
        return str(rotation["reissue"])

    def reissue_rotation(self, holder: str, previous: str, new_holder: str,
                         at: str = "") -> bool:
        """One write: the never-used successor's account moves to its
        replacement, which the old key's rotation now names. Refused, and the
        unfinished replacement dropped, if that successor was used or the
        window ended."""
        acc = self.accounts.get(holder)
        rotation = acc.rotation if acc is not None else None
        if not isinstance(rotation, dict) or not rotation.get("reissue"):
            return False
        if rotation.get("used") or not _in_window(rotation.get("completed_at"), at):
            rotation.pop("reissue", None)
            return False
        if previous and previous != new_holder:
            self._move_issue(previous, new_holder, f"rotation:{holder}")
            rotation["void"] = previous.removeprefix("key:")
        rotation["nonce"] = rotation.pop("reissue")
        return True

    def clear_rotation_void(self, holder: str) -> None:
        acc = self.accounts.get(holder)
        if acc is not None and isinstance(acc.rotation, dict):
            acc.rotation.pop("void", None)

    def reserve(self, holder: str, units: int = 1, now: str = "",
                overage_cap: int = 0) -> ReserveResult:
        if holder in self.meter_aliases:
            return ReserveResult(False)
        clock = now or _now_iso()
        acc = self._acc(holder)
        self._first_draw(acc)
        acc.drop_expired(clock)
        available = acc.available_at(clock)
        room = 0
        cap = int(overage_cap)
        if cap > 0 and not str(acc.stripe_customer_id or "").strip():
            cap = 0
        if cap > 0:
            room = max(0, cap - acc.overage_used - acc.overage_open())
        if units < 1 or available + room < units:
            return ReserveResult(False, None, available, acc.reserved)
        from_monthly = min(acc.monthly, units)
        acc.monthly -= from_monthly
        remaining = units - from_monthly
        pack_draws: list[tuple[str, int]] = []
        if remaining:
            ordered = sorted(acc.live_packs(clock),
                             key=lambda g: (g.expires_at, g.grant_id))
            for grant in ordered:
                if remaining <= 0:
                    break
                take = min(grant.remaining, remaining)
                if take <= 0:
                    continue
                grant.remaining -= take
                pack_draws.append((grant.grant_id, take))
                remaining -= take
            acc.drop_expired(clock)
        if remaining > room:
            acc.monthly += from_monthly
            for grant_id, take in pack_draws:
                for grant in acc.packs:
                    if grant.grant_id == grant_id:
                        grant.remaining += take
                        break
            return ReserveResult(False, None, acc.available_at(clock), acc.reserved)
        overage = remaining
        prepaid = units - overage
        acc.reserved += prepaid
        rid = acc.next_res
        acc.next_res += 1
        acc.reservations[rid] = _Reservation(
            units, from_monthly, pack_draws, overage,
            allowance_generation=acc.allowance_generation)
        return ReserveResult(True, rid, acc.available_at(clock), acc.reserved)

    def spend_paid(self, holder: str, payment_id: str, units: int, tx: str,
                   expires_at: str = "") -> CreditResult:
        """Credit and spend an x402 one-shot payment in one operation so no
        paid unit is stranded under a holder nobody can reach."""
        result = self.credit(holder, payment_id, units, tx, expires_at=expires_at,
                             source="x402")
        if not result.credited and result.reason == "conflict":
            return result
        burned = self.reserve(holder, units)
        if burned.ok and burned.reservation_id is not None:
            self.commit(holder, burned.reservation_id)
        return result

    def commit(self, holder: str, reservation_id: int, *,
               record_meter: bool = True) -> CommitResult:
        acc, current = self._finalization(holder, reservation_id)
        if acc is None:
            return CommitResult(False)
        reservation = acc.reservations.pop(current, None)
        if reservation is None:
            return CommitResult(False)
        stamp = _unix_now()
        acc.settled[_settled_key(holder, reservation_id)] = stamp
        _prune_settled(acc, stamp)
        acc.reserved -= reservation.units - reservation.overage
        if acc.reserved < 0:
            acc.reserved = 0
        if reservation.allowance_generation == acc.allowance_generation:
            acc.overage_used += reservation.overage
        if reservation.overage and record_meter:
            ident = self.meter_identifier(holder, "res", reservation_id)
            if len(acc.overage_pending) < PENDING_METER_CAP:
                acc.overage_pending.append((ident, reservation.overage, _unix_now()))
            else:
                # These units have never been sent, so aggregation is safe.
                acc.overage_unreported += reservation.overage
        return CommitResult(True, reservation.overage)

    def settlement(self, holder: str, reservation_id: int) -> str:
        """What became of one reservation (MODEL-617).

        `open`: still reserved, nothing drawn. `committed`: drawn, within the
        last SETTLED_TTL_SECONDS. `none`: no reservation and no commit record,
        so nothing was drawn for it (released, or never made).
        """
        acc, current = self._finalization(holder, reservation_id)
        if acc is not None and current in acc.reservations:
            return "open"
        owner = self._meter_acc(holder)
        if owner is not None and _settled_key(holder, reservation_id) in owner.settled:
            return "committed"
        return "none"

    def release(self, holder: str, reservation_id: int) -> bool:
        acc, current = self._finalization(holder, reservation_id)
        if acc is None:
            return False
        reservation = acc.reservations.pop(current, None)
        if reservation is None:
            return False
        acc.reserved -= reservation.units - reservation.overage
        if reservation.allowance_generation == acc.allowance_generation:
            acc.monthly += reservation.monthly
        # A refund that found these credits reserved counted them as spent
        # (`owed`); released, they are the refund's, not the key's.
        self._return_packs(acc, list(reservation.packs))
        if acc.reserved < 0:
            acc.reserved = 0
        return True

    def has_read_funding(self, holder: str, now: str = "") -> bool:
        """Credits or the remainder of a catalog block already paid for."""
        acc = self.accounts.get(holder)
        return acc is not None and (
            acc.reads_in_block > 0 or acc.available_at(now or _now_iso()) > 0)

    def balance(self, holder: str, now: str = "") -> Balance:
        clock = now or _now_iso()
        acc = self.accounts.get(holder) or _Account()
        acc.drop_expired(clock)
        live = acc.live_packs(clock)
        packs = sum(g.remaining for g in live)
        return Balance(
            holder,
            acc.available_at(clock),
            acc.reserved,
            acc.monthly,
            packs,
            tuple(PackGrantView(g.grant_id, g.remaining, g.expires_at, g.source)
                  for g in live),
            acc.plan,
            acc.overage_used,
            acc.stripe_customer_id,
            acc.overage_unreported,
        )

    def _return_packs(self, acc: _Account, packs: list[tuple[str, int]]) -> None:
        by_id = {g.grant_id: g for g in acc.packs}
        for grant_id, amount in packs:
            rec = self.payments.get(grant_id) or {}
            owed = int(rec.get("owed") or 0)
            if owed:
                absorbed = min(owed, amount)
                rec["owed"] = owed - absorbed
                amount -= absorbed
            if int(rec.get("forfeited") or 0) or "forfeit" in (rec.get("dispute_outcomes") or {}).values():
                rec["forfeited"] = int(rec.get("forfeited") or 0) + amount
                continue
            if amount <= 0:
                continue
            grant = by_id.get(grant_id)
            if grant is None:
                grant = _PackGrant(
                    grant_id=grant_id, remaining=0,
                    expires_at=str(rec.get("expires_at") or LEGACY_EXPIRY),
                    source=str(rec.get("source") or "pack"),
                    hold_id=str(rec.get("hold") or ""))
                acc.packs.append(grant)
                by_id[grant_id] = grant
            if grant.hold_id:
                grant.held += amount
                rec["held"] = grant.held
            else:
                grant.remaining += amount

    def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                  burst_limit: int, now: str = "", overage_cap: int = 0) -> ReadResult:
        """Count a catalog read and charge its block credit in this one step.

        The 1st, 11th, 21st… successful read draws one credit. A refusal does
        not count and does not draw. `release_read` undoes this take if the
        response then fails. Undo tickets from a previous UTC day are dropped
        here, without refunding them. The isolate that took them is gone.
        """
        if holder in self.meter_aliases:
            return ReadResult(False, "exhausted")
        clock = now or _now_iso()
        acc = self._acc(holder)
        self._first_draw(acc)
        day = clock[:10]
        minute = clock[:16]
        for token in [token for token, taken in acc.taken_reads.items()
                      if taken.day < day]:
            acc.taken_reads.pop(token, None)
        if acc.read_day != day:
            acc.read_day = day
            acc.read_count = 0
        if acc.read_minute != minute:
            acc.read_minute = minute
            acc.read_burst = 0
        available = acc.available_at(clock)
        if acc.read_count >= daily_cap:
            return ReadResult(False, "daily", available=available,
                              read_count=acc.read_count, read_burst=acc.read_burst,
                              daily_cap=daily_cap, burst_limit=burst_limit)
        if acc.read_burst >= burst_limit:
            return ReadResult(False, "burst", available=available,
                              read_count=acc.read_count, read_burst=acc.read_burst,
                              daily_cap=daily_cap, burst_limit=burst_limit)
        block_before = acc.reads_in_block
        monthly_drawn = 0
        pack_draws: list[tuple[str, int]] = []
        overage = 0
        if acc.reads_in_block == 0:
            reserved = self.reserve(holder, 1, now=clock, overage_cap=overage_cap)
            if not reserved.ok or reserved.reservation_id is None:
                return ReadResult(False, "exhausted", available=reserved.available,
                                  read_count=acc.read_count, read_burst=acc.read_burst,
                                  daily_cap=daily_cap, burst_limit=burst_limit)
            reservation = acc.reservations[reserved.reservation_id]
            monthly_drawn = reservation.monthly
            pack_draws = list(reservation.packs)
            settled = self.commit(holder, reserved.reservation_id, record_meter=False)
            if not settled.ok:
                return ReadResult(False, "exhausted", available=acc.available_at(clock),
                                  read_count=acc.read_count, read_burst=acc.read_burst,
                                  daily_cap=daily_cap, burst_limit=burst_limit)
            overage = settled.overage
            available = acc.available_at(clock)
            acc.read_block = acc.next_read
            acc.read_block_size = reads_per_credit
        acc.read_count += 1
        acc.read_burst += 1
        acc.reads_in_block += 1
        if reads_per_credit > 0 and acc.reads_in_block >= reads_per_credit:
            acc.reads_in_block = 0
        token = acc.next_read
        acc.next_read += 1
        acc.taken_reads[token] = _TakenRead(
            day, minute, overage, monthly_drawn, pack_draws,
            block_before, acc.reads_in_block, acc.read_block,
            block_succeeded=not acc.read_block,
            charge_token=token if block_before == 0 else 0,
            allowance_generation=acc.allowance_generation)
        return ReadResult(True, token=token, available=available, overage=overage,
                          read_count=acc.read_count, read_burst=acc.read_burst,
                          daily_cap=daily_cap, burst_limit=burst_limit)

    def release_read(self, holder: str, token: int) -> bool:
        """Undo one read. Refund its block only after every read in it fails."""
        acc, current = self._finalization(holder, token, read=True)
        if acc is None:
            return False
        taken = acc.taken_reads.pop(current, None)
        if taken is None:
            return False
        if acc.read_day == taken.day and acc.read_count > 0:
            acc.read_count -= 1
        if acc.read_minute == taken.minute and acc.read_burst > 0:
            acc.read_burst -= 1
        if acc.read_block == taken.block:
            if taken.block:
                acc.reads_in_block = max(0, (acc.reads_in_block or acc.read_block_size) - 1)
            elif acc.reads_in_block == taken.block_after:
                acc.reads_in_block = taken.block_before
        if taken.block_succeeded:
            if taken.overage:
                self.note_unreported(holder, taken.overage, "read")
            return True
        pending = next((read for read in acc.taken_reads.values()
                        if read.block == taken.block), None)
        if pending is not None:
            if taken.monthly or taken.overage:
                pending.allowance_generation = taken.allowance_generation
            pending.monthly += taken.monthly
            pending.packs.extend(taken.packs)
            pending.overage += taken.overage
            if taken.charge_token:
                pending.charge_token = taken.charge_token
            return True
        if acc.read_block == taken.block and (taken.monthly or taken.packs or taken.overage):
            acc.reads_in_block = 0
        if taken.allowance_generation == acc.allowance_generation:
            acc.monthly += taken.monthly
            if taken.overage:
                acc.overage_used = max(0, acc.overage_used - taken.overage)
        self._return_packs(acc, list(taken.packs))
        return True

    def keep_read(self, holder: str, token: int) -> bool:
        """Record a successful block read and drop its undo ticket."""
        acc, current = self._finalization(holder, token, read=True)
        if acc is None:
            return False
        taken = acc.taken_reads.pop(current, None)
        if taken is None:
            return False
        for pending in acc.taken_reads.values():
            if pending.block == taken.block:
                pending.block_succeeded = True
        if taken.overage and taken.charge_token and taken.charge_token != current:
            # This response did not draw the credit, so its caller has no
            # overage to report. The failed drawing read cannot report it.
            self.note_unreported(holder, taken.overage, "read")
        return True

    def note_unreported(self, holder: str, units: int, identifier: str,
                        customer_id: str = "", event_name: str = "") -> bool:
        """Add `units` to the account's one unreported-overage total.

        The Stripe customer and the meter event name already live on the
        account and the tier table. `identifier` is the event that failed.
        A non-positive amount or a blank identifier adds nothing. The settled
        overage itself stays spent.
        """
        amount = int(units)
        if amount < 1 or not str(identifier or "").strip():
            return False
        acc = self._meter_acc(holder)
        if acc is None:
            return False
        acc.overage_unreported += amount
        self.ack_uncertain(holder, identifier)
        return True

    def meter_identifier(self, holder: str, kind: str, counter: str | int) -> str:
        """`{meter_id}:{kind}:{counter}`. Generate `meter_id` on first use and store it.

        The id is `m_` plus 32 hex characters from `secrets.token_hex`. It is
        not derived from the holder, the key, or the Stripe customer. A later
        call for the same account reuses the stored id. A blank kind or
        counter returns `""` and stores nothing.
        """
        label = str(kind or "").strip()
        token = str(counter).strip()
        if not label or token == "":
            return ""
        acc = self._meter_acc(holder)
        if acc is None:
            return ""
        alias = self.meter_aliases.get(holder)
        meter_id = alias[1] if alias else _ensure_meter_id(acc)
        return f"{meter_id}:{label}:{token}"

    def open_backlog(self, holder: str) -> tuple[int, int, str]:
        """Units to send, the backlog `n`, and the stored identifier.

        The first call snapshots `overage_unreported` into
        `overage_backlog_open` and stores `{meter_id}:backlog:{n}`. Until
        `ack_backlog`, a later call repeats that snapshot, so a retry uses
        the same identifier and the same value after the holder is renamed.
        An identifier already stored is not rewritten.
        """
        acc = self._meter_acc(holder)
        if acc is None:
            return 0, 0, ""
        if acc.overage_backlog_open > 0:
            _stamp_backlog_id(acc)
            return acc.overage_backlog_open, acc.overage_backlog_n, acc.overage_backlog_id
        if acc.overage_unreported < 1:
            return 0, 0, ""
        acc.overage_backlog_open = acc.overage_unreported
        acc.overage_backlog_id = f"{_ensure_meter_id(acc)}:backlog:{acc.overage_backlog_n}"
        return acc.overage_backlog_open, acc.overage_backlog_n, acc.overage_backlog_id

    def ack_backlog(self, holder: str, units: int, n: int,
                    identifier: str = "") -> bool:
        """Stripe accepted the open backlog event for this `n`. Subtract it and advance.

        A late ack whose `n` is no longer the open one does nothing, so it
        cannot clear a later snapshot.
        """
        acc = self._meter_acc(holder)
        if acc is not None and identifier and identifier != acc.overage_backlog_id:
            return self.ack_uncertain(holder, identifier)
        if acc is None or acc.overage_backlog_open < 1:
            return False
        if not identifier and int(n) != acc.overage_backlog_n:
            return False
        amount = min(int(units), acc.overage_backlog_open, acc.overage_unreported)
        if amount < 1:
            return False
        acc.overage_unreported -= amount
        acc.overage_backlog_open = 0
        acc.overage_backlog_n += 1
        acc.overage_backlog_id = ""
        return True

    def note_uncertain(self, holder: str, units: int, identifier: str,
                       created_at: int | None = None) -> bool:
        """Keep one meter event whose outcome Stripe may already have recorded.

        The list holds at most `UNCERTAIN_METER_CAP` entries. Past that, the
        units go to `overage_unreconciled` and nothing sends them.
        `created_at` is unix seconds. Omit it and the entry is created now.
        """
        amount = int(units)
        ident = str(identifier or "").strip()
        if amount < 1 or not ident:
            return False
        acc = self._meter_acc(holder)
        return False if acc is None else _append_uncertain(acc, ident, amount, created_at)

    def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]:
        acc = self._meter_acc(holder)
        if acc is None:
            return []
        return list(acc.overage_uncertain)

    def ack_uncertain(self, holder: str, identifier: str) -> bool:
        """Stripe accepted this identifier (2xx or a duplicate). Drop that entry."""
        acc = self._meter_acc(holder)
        if acc is None:
            return False
        ident = str(identifier or "")
        kept = [row for row in acc.overage_uncertain if row[0] != ident]
        if len(kept) == len(acc.overage_uncertain):
            return False
        acc.overage_uncertain = kept
        return True

    def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]:
        """Move entries older than 20 hours to `overage_unreconciled`. Return the rest.

        `now` is unix seconds. Zero uses the clock. An entry created exactly
        20 hours ago is still young enough to retry.
        """
        acc = self._meter_acc(holder)
        if acc is None:
            return []
        clock = int(now) if int(now) else _unix_now()
        fresh: list[tuple[str, int, int]] = []
        for ident, units, created_at in acc.overage_uncertain:
            if clock - int(created_at) > UNCERTAIN_MAX_AGE_SECONDS:
                acc.overage_unreconciled += units
            else:
                fresh.append((ident, units, created_at))
        acc.overage_uncertain = fresh
        return list(fresh)

    def open_meter_events(self, holder: str, now: int = 0) -> list[tuple[str, int, int, bool]]:
        """Persist each event as uncertain before its first external send.

        Pending commits are known unsent. Overflow is aggregated in the
        unreported total. Once opened, a record keeps its identifier and
        timestamp until acknowledged or moved to unreconciled usage.
        """
        rows = self.age_uncertain(holder, now)
        acc = self._meter_acc(holder)
        if acc is None:
            return []
        out = [(ident, units, created_at, False)
               for ident, units, created_at in rows[:UNCERTAIN_RETRIES_PER_REQUEST]]
        room = max(0, UNCERTAIN_RETRIES_PER_REQUEST - len(out))
        for _ in range(min(room, len(acc.overage_pending))):
            ident, units, created_at = acc.overage_pending.pop(0)
            _append_uncertain(acc, ident, units, created_at)
            out.append((ident, units, created_at, True))
        return out

    def unreconcile_uncertain(self, holder: str, identifier: str) -> bool:
        """A retry got a definite non-duplicate 4xx. Drop it for a person to check.

        Stripe rejected this retry. The original send might still have landed,
        so the units go to `overage_unreconciled` and nothing sends them again.
        """
        acc = self._meter_acc(holder)
        if acc is None:
            return False
        ident = str(identifier or "")
        kept: list[tuple[str, int, int]] = []
        moved = 0
        for row in acc.overage_uncertain:
            if row[0] == ident:
                moved += row[1]
            else:
                kept.append(row)
        if moved < 1:
            return False
        acc.overage_uncertain = kept
        acc.overage_unreconciled += moved
        return True

    def seen(self, payment_id: str) -> bool:
        return payment_id in self.payments

    def to_json(self) -> dict[str, Any]:
        return {
            "accounts": {name: acc.to_json() for name, acc in self.accounts.items()},
            "payments": self.payments,
            "meter_aliases": self.meter_aliases,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> LedgerState:
        data = data or {}
        raw_accounts = data.get("accounts") or {}
        accounts = {name: _Account.from_json(raw)
                    for name, raw in raw_accounts.items() if isinstance(raw, dict)}
        payments = dict(data.get("payments") or {})
        aliases = {str(holder): (str(target), str(meter_id))
                   for holder, (target, meter_id) in (data.get("meter_aliases") or {}).items()}
        state = cls(accounts, payments, aliases)
        for name, raw in raw_accounts.items():
            if not isinstance(raw, dict):
                continue
            pending = raw.get("pending_reads") or {}
            if not isinstance(pending, dict):
                continue
            for row in pending.values():
                if isinstance(row, dict) and row.get("reservation_id") is not None:
                    state.release(name, int(row["reservation_id"]))
        return state


class Ledger(Protocol):
    async def key_state(self, fingerprint: str) -> dict[str, Any] | None: ...

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None: ...

    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool: ...

    async def retire_key_state(self, fingerprint: str, reason: str) -> None: ...

    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None: ...

    async def claim_state(self, payment_id: str) -> dict[str, Any] | None: ...

    async def save_claim(self, payment_id: str, data: dict[str, Any], *,
                         kind: str, units: int, tx: str) -> None: ...

    async def finish_claim(self, payment_id: str) -> None: ...

    async def drop_claim_nonce(self, payment_id: str) -> None: ...

    async def note_claim_shown(self, payment_id: str, shown_at: str) -> None: ...

    async def end_redelivery(self, holder: str) -> None: ...

    async def begin_claim_reissue(self, payment_id: str, nonce: str,
                                  at: str = "") -> str: ...

    async def reissue_claim(self, payment_id: str, new_holder: str,
                            at: str = "") -> bool: ...

    async def clear_claim_void(self, payment_id: str) -> None: ...

    async def begin_rotation_reissue(self, holder: str, nonce: str,
                                     at: str = "") -> str: ...

    async def reissue_rotation(self, holder: str, previous: str,
                               new_holder: str, at: str = "") -> bool: ...

    async def clear_rotation_void(self, holder: str) -> None: ...

    async def settlement(self, holder: str, reservation_id: int) -> str: ...

    async def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                         units: int, plan: str = "", customer_id: str = "",
                         subscription_id: str = "") -> CreditResult: ...

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime,
                             policy: Any) -> Any: ...

    async def rotation_state(self, holder: str) -> dict[str, Any] | None: ...

    async def save_rotation(self, holder: str, data: dict[str, Any]) -> None: ...

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any: ...

    async def credit(self, holder: str, payment_id: str, units: int,
                     tx: str, expires_at: str = "",
                     source: str = "x402") -> CreditResult: ...

    async def spend_paid(self, holder: str, payment_id: str, units: int,
                         tx: str, expires_at: str = "") -> CreditResult: ...

    async def set_monthly(self, holder: str, units: int, invoice_id: str,
                          plan: str = "", customer_id: str = "",
                          period_end: int = 0, period_start: int = 0,
                          subscription_id: str = "") -> CreditResult: ...

    async def clear_monthly(self, holder: str, period_end: int = 0,
                            watermark: int = 0,
                            subscription_id: str = "") -> CreditResult: ...

    async def invoice_watermark(self, holder: str) -> int: ...

    async def entitlement_view(self, holder: str) -> dict[str, Any]: ...

    async def note_key_binding(self, holder: str, fingerprint: str) -> None: ...

    async def key_binding(self, holder: str) -> str: ...

    async def transfer(self, src: str, dst: str) -> bool: ...

    async def reserve(self, holder: str, units: int = 1, now: str = "",
                      overage_cap: int = 0) -> ReserveResult: ...

    async def commit(self, holder: str, reservation_id: int) -> CommitResult: ...

    async def release(self, holder: str, reservation_id: int) -> bool: ...

    async def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                        burst_limit: int, now: str = "",
                        overage_cap: int = 0) -> ReadResult: ...

    async def release_read(self, holder: str, token: int) -> bool: ...

    async def keep_read(self, holder: str, token: int) -> bool: ...

    async def meter_identifier(self, holder: str, kind: str,
                               counter: str | int) -> str: ...

    async def note_unreported(self, holder: str, units: int, identifier: str,
                              customer_id: str = "", event_name: str = "") -> bool: ...

    async def open_backlog(self, holder: str) -> tuple[int, int, str]: ...

    async def ack_backlog(self, holder: str, units: int, n: int,
                          identifier: str = "") -> bool: ...

    async def note_uncertain(self, holder: str, units: int, identifier: str,
                             created_at: int | None = None) -> bool: ...

    async def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]: ...

    async def ack_uncertain(self, holder: str, identifier: str) -> bool: ...

    async def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]: ...

    async def open_meter_events(self, holder: str, now: int = 0) -> list[tuple[str, int, int, bool]]: ...

    async def unreconcile_uncertain(self, holder: str, identifier: str) -> bool: ...

    async def has_read_funding(self, holder: str, now: str = "") -> bool: ...

    async def balance(self, holder: str, now: str = "") -> Balance: ...

    async def seen(self, payment_id: str) -> bool: ...

    async def expect(self, payment_id: str, units: int, tx: str,
                     source: str = "pack") -> CreditResult: ...

    async def payment(self, payment_id: str) -> dict[str, Any] | None: ...

    async def refund(self, tx: str, amount: int, amount_refunded: int,
                     full: bool, now: str = "") -> ReversalResult: ...

    async def hold(self, tx: str, dispute_id: str, now: str = "") -> ReversalResult: ...

    async def end_hold(self, tx: str, dispute_id: str, restore: bool,
                       now: str = "") -> ReversalResult: ...


class MemoryLedger:
    """In-process stand-in. One lock, the same serial semantics as the Durable Object."""

    def __init__(self, state: LedgerState | None = None) -> None:
        self.state = state or LedgerState()
        self._lock = asyncio.Lock()
        self._billing_lock = asyncio.Lock()
        #: Authoritative key records, kept beside the ledger state as the
        #: Durable Object keeps them beside its blob.
        self.key_states: dict[str, dict[str, Any]] = {}

    async def key_state(self, fingerprint: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self.key_states.get(key_state_name(fingerprint))
            return dict(row) if row is not None else None

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None:
        async with self._lock:
            self.key_states[key_state_name(fingerprint)] = dict(record)

    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool:
        async with self._lock:
            name = key_state_name(fingerprint)
            if name in self.key_states:
                return False
            self.key_states[name] = dict(record)
            return True

    async def retire_key_state(self, fingerprint: str, reason: str) -> None:
        async with self._lock:
            name = key_state_name(fingerprint)
            self.key_states[name] = retired_key_state(self.key_states.get(name), reason)

    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None:
        async with self._lock:
            name = key_state_name(fingerprint)
            row = tiered_key_state(self.key_states.get(name), tier)
            if row is not None:
                self.key_states[name] = row
            return dict(row) if row is not None else None

    async def claim_state(self, payment_id: str) -> dict[str, Any] | None:
        async with self._lock:
            return self.state.claim_state(payment_id)

    async def save_claim(self, payment_id: str, data: dict[str, Any], *,
                         kind: str, units: int, tx: str) -> None:
        async with self._lock:
            self.state.save_claim(payment_id, data, kind=kind, units=units, tx=tx)

    async def finish_claim(self, payment_id: str) -> None:
        async with self._lock:
            self.state.finish_claim(payment_id)

    async def drop_claim_nonce(self, payment_id: str) -> None:
        async with self._lock:
            self.state.drop_claim_nonce(payment_id)

    async def note_claim_shown(self, payment_id: str, shown_at: str) -> None:
        async with self._lock:
            self.state.note_claim_shown(payment_id, shown_at)

    async def end_redelivery(self, holder: str) -> None:
        async with self._lock:
            self.state.end_redelivery(holder)

    async def begin_claim_reissue(self, payment_id: str, nonce: str,
                                  at: str = "") -> str:
        async with self._lock:
            return self.state.begin_claim_reissue(payment_id, nonce, at)

    async def reissue_claim(self, payment_id: str, new_holder: str,
                            at: str = "") -> bool:
        async with self._lock:
            return self.state.reissue_claim(payment_id, new_holder, at)

    async def clear_claim_void(self, payment_id: str) -> None:
        async with self._lock:
            self.state.clear_claim_void(payment_id)

    async def begin_rotation_reissue(self, holder: str, nonce: str,
                                     at: str = "") -> str:
        async with self._lock:
            return self.state.begin_rotation_reissue(holder, nonce, at)

    async def reissue_rotation(self, holder: str, previous: str,
                               new_holder: str, at: str = "") -> bool:
        async with self._lock:
            return self.state.reissue_rotation(holder, previous, new_holder, at)

    async def clear_rotation_void(self, holder: str) -> None:
        async with self._lock:
            self.state.clear_rotation_void(holder)

    async def settlement(self, holder: str, reservation_id: int) -> str:
        async with self._lock:
            return self.state.settlement(holder, reservation_id)

    async def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                         units: int, plan: str = "", customer_id: str = "",
                         subscription_id: str = "") -> CreditResult:
        async with self._lock:
            return self.state.fund_claim(
                holder, claim_id, invoice_id, units, plan, customer_id,
                subscription_id=subscription_id)

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime,
                             policy: Any) -> Any:
        from access_billing import _consume_claim_serialized

        async with self._billing_lock:
            return await _consume_claim_serialized(
                kv, session_id, now=now, policy=policy, ledger=self)

    async def rotation_state(self, holder: str) -> dict[str, Any] | None:
        async with self._lock:
            return self.state.rotation_state(holder)

    async def save_rotation(self, holder: str, data: dict[str, Any]) -> None:
        async with self._lock:
            self.state.save_rotation(holder, data)

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any:
        from access_billing import _rotate_serialized

        async with self._billing_lock:
            return await _rotate_serialized(
                kv, current_key, now=now, policy=policy, ledger=self,
                retry_token=retry_token)

    async def credit(self, holder: str, payment_id: str, units: int,
                     tx: str, expires_at: str = "",
                     source: str = "x402") -> CreditResult:
        async with self._lock:
            return self.state.credit(holder, payment_id, units, tx,
                                     expires_at=expires_at, source=source)

    async def spend_paid(self, holder: str, payment_id: str, units: int,
                         tx: str, expires_at: str = "") -> CreditResult:
        async with self._lock:
            return self.state.spend_paid(holder, payment_id, units, tx, expires_at)

    async def set_monthly(self, holder: str, units: int, invoice_id: str,
                          plan: str = "", customer_id: str = "",
                          period_end: int = 0, period_start: int = 0,
                          subscription_id: str = "") -> CreditResult:
        async with self._lock:
            return self.state.set_monthly(
                holder, units, invoice_id, plan, customer_id,
                period_end=int(period_end or 0),
                period_start=int(period_start or 0),
                subscription_id=subscription_id)

    async def clear_monthly(self, holder: str, period_end: int = 0,
                            watermark: int = 0,
                            subscription_id: str = "") -> CreditResult:
        async with self._lock:
            return self.state.clear_monthly(
                holder, period_end=int(period_end or 0),
                watermark=int(watermark or 0),
                subscription_id=subscription_id)

    async def invoice_watermark(self, holder: str) -> int:
        async with self._lock:
            return self.state.invoice_watermark(holder)

    async def entitlement_view(self, holder: str) -> dict[str, Any]:
        async with self._lock:
            return self.state.entitlement_view(holder)

    async def note_key_binding(self, holder: str, fingerprint: str) -> None:
        async with self._lock:
            self.state.note_key_binding(holder, fingerprint)

    async def key_binding(self, holder: str) -> str:
        async with self._lock:
            return self.state.key_binding(holder)

    async def transfer(self, src: str, dst: str) -> bool:
        async with self._lock:
            return self.state.transfer(src, dst)

    async def reserve(self, holder: str, units: int = 1, now: str = "",
                      overage_cap: int = 0) -> ReserveResult:
        async with self._lock:
            return self.state.reserve(holder, units, now=now, overage_cap=overage_cap)

    async def commit(self, holder: str, reservation_id: int) -> CommitResult:
        async with self._lock:
            return self.state.commit(holder, reservation_id)

    async def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                        burst_limit: int, now: str = "",
                        overage_cap: int = 0) -> ReadResult:
        async with self._lock:
            return self.state.take_read(
                holder, reads_per_credit, daily_cap, burst_limit, now, overage_cap)

    async def release_read(self, holder: str, token: int) -> bool:
        async with self._lock:
            return self.state.release_read(holder, token)

    async def keep_read(self, holder: str, token: int) -> bool:
        async with self._lock:
            return self.state.keep_read(holder, token)

    async def meter_identifier(self, holder: str, kind: str,
                               counter: str | int) -> str:
        async with self._lock:
            return self.state.meter_identifier(holder, kind, counter)

    async def note_unreported(self, holder: str, units: int, identifier: str,
                              customer_id: str = "", event_name: str = "") -> bool:
        async with self._lock:
            return self.state.note_unreported(
                holder, units, identifier, customer_id, event_name)

    async def open_backlog(self, holder: str) -> tuple[int, int, str]:
        async with self._lock:
            return self.state.open_backlog(holder)

    async def ack_backlog(self, holder: str, units: int, n: int,
                          identifier: str = "") -> bool:
        async with self._lock:
            return self.state.ack_backlog(holder, units, n, identifier)

    async def note_uncertain(self, holder: str, units: int, identifier: str,
                             created_at: int | None = None) -> bool:
        async with self._lock:
            return self.state.note_uncertain(holder, units, identifier, created_at)

    async def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]:
        async with self._lock:
            return self.state.list_uncertain(holder)

    async def ack_uncertain(self, holder: str, identifier: str) -> bool:
        async with self._lock:
            return self.state.ack_uncertain(holder, identifier)

    async def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]:
        async with self._lock:
            return self.state.age_uncertain(holder, now)

    async def open_meter_events(self, holder: str, now: int = 0) -> list[tuple[str, int, int, bool]]:
        async with self._lock:
            return self.state.open_meter_events(holder, now)

    async def unreconcile_uncertain(self, holder: str, identifier: str) -> bool:
        async with self._lock:
            return self.state.unreconcile_uncertain(holder, identifier)

    async def release(self, holder: str, reservation_id: int) -> bool:
        async with self._lock:
            return self.state.release(holder, reservation_id)

    async def has_read_funding(self, holder: str, now: str = "") -> bool:
        async with self._lock:
            return self.state.has_read_funding(holder, now=now)

    async def balance(self, holder: str, now: str = "") -> Balance:
        async with self._lock:
            return self.state.balance(holder, now=now)

    async def seen(self, payment_id: str) -> bool:
        async with self._lock:
            return self.state.seen(payment_id)

    async def expect(self, payment_id: str, units: int, tx: str,
                     source: str = "pack") -> CreditResult:
        async with self._lock:
            return self.state.expect(payment_id, units, tx, source)

    async def payment(self, payment_id: str) -> dict[str, Any] | None:
        async with self._lock:
            return self.state.payment(payment_id)

    async def refund(self, tx: str, amount: int, amount_refunded: int,
                     full: bool, now: str = "") -> ReversalResult:
        async with self._lock:
            return self.state.refund(tx, amount, amount_refunded, full, now=now)

    async def hold(self, tx: str, dispute_id: str, now: str = "") -> ReversalResult:
        async with self._lock:
            return self.state.hold(tx, dispute_id, now=now)

    async def end_hold(self, tx: str, dispute_id: str, restore: bool,
                       now: str = "") -> ReversalResult:
        async with self._lock:
            return self.state.end_hold(tx, dispute_id, restore, now=now)


class UnboundLedger:
    """No Durable Object on this deployment. Reads as empty; writes refuse."""

    async def key_state(self, fingerprint: str) -> dict[str, Any] | None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def retire_key_state(self, fingerprint: str, reason: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def claim_state(self, payment_id: str) -> dict[str, Any] | None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def save_claim(self, payment_id: str, data: dict[str, Any], *,
                         kind: str, units: int, tx: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def finish_claim(self, payment_id: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def drop_claim_nonce(self, payment_id: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def note_claim_shown(self, payment_id: str, shown_at: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def end_redelivery(self, holder: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def begin_claim_reissue(self, payment_id: str, nonce: str,
                                  at: str = "") -> str:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def reissue_claim(self, payment_id: str, new_holder: str,
                            at: str = "") -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def clear_claim_void(self, payment_id: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def begin_rotation_reissue(self, holder: str, nonce: str,
                                     at: str = "") -> str:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def reissue_rotation(self, holder: str, previous: str,
                               new_holder: str, at: str = "") -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def clear_rotation_void(self, holder: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def settlement(self, holder: str, reservation_id: int) -> str:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                         units: int, plan: str = "", customer_id: str = "",
                         subscription_id: str = "") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime,
                             policy: Any) -> Any:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def rotation_state(self, holder: str) -> dict[str, Any] | None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def save_rotation(self, holder: str, data: dict[str, Any]) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def credit(self, holder: str, payment_id: str, units: int,
                     tx: str, expires_at: str = "",
                     source: str = "x402") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def spend_paid(self, holder: str, payment_id: str, units: int,
                         tx: str, expires_at: str = "") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def set_monthly(self, holder: str, units: int, invoice_id: str,
                          plan: str = "", customer_id: str = "",
                          period_end: int = 0, period_start: int = 0,
                          subscription_id: str = "") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def clear_monthly(self, holder: str, period_end: int = 0,
                            watermark: int = 0,
                            subscription_id: str = "") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def invoice_watermark(self, holder: str) -> int:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def entitlement_view(self, holder: str) -> dict[str, Any]:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def note_key_binding(self, holder: str, fingerprint: str) -> None:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def key_binding(self, holder: str) -> str:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def transfer(self, src: str, dst: str) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def reserve(self, holder: str, units: int = 1, now: str = "",
                      overage_cap: int = 0) -> ReserveResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def commit(self, holder: str, reservation_id: int) -> CommitResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                        burst_limit: int, now: str = "",
                        overage_cap: int = 0) -> ReadResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def release_read(self, holder: str, token: int) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def keep_read(self, holder: str, token: int) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def meter_identifier(self, holder: str, kind: str,
                               counter: str | int) -> str:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def note_unreported(self, holder: str, units: int, identifier: str,
                              customer_id: str = "", event_name: str = "") -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def open_backlog(self, holder: str) -> tuple[int, int, str]:
        return 0, 0, ""

    async def ack_backlog(self, holder: str, units: int, n: int,
                          identifier: str = "") -> bool:
        return False

    async def note_uncertain(self, holder: str, units: int, identifier: str,
                             created_at: int | None = None) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]:
        return []

    async def ack_uncertain(self, holder: str, identifier: str) -> bool:
        return False

    async def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]:
        return []

    async def open_meter_events(self, holder: str, now: int = 0) -> list[tuple[str, int, int, bool]]:
        return []

    async def unreconcile_uncertain(self, holder: str, identifier: str) -> bool:
        return False

    async def release(self, holder: str, reservation_id: int) -> bool:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def has_read_funding(self, holder: str, now: str = "") -> bool:
        return False

    async def balance(self, holder: str, now: str = "") -> Balance:
        return Balance(holder, 0, 0)

    async def seen(self, payment_id: str) -> bool:
        return False

    async def expect(self, payment_id: str, units: int, tx: str,
                     source: str = "pack") -> CreditResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def payment(self, payment_id: str) -> dict[str, Any] | None:
        return None

    async def refund(self, tx: str, amount: int, amount_refunded: int,
                     full: bool, now: str = "") -> ReversalResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def hold(self, tx: str, dispute_id: str, now: str = "") -> ReversalResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")

    async def end_hold(self, tx: str, dispute_id: str, restore: bool,
                       now: str = "") -> ReversalResult:
        raise StoreNotConfigured("CREDITS Durable Object is not bound")


class DurableLedger:
    """RPC adapter over the `CREDITS` Durable Object binding.

    One instance, named `ledger`. The object is single-threaded, which is the
    concurrency guarantee: every credit, reserve, commit and release runs in
    order. See `credits_do.CreditsObject`.
    """

    def __init__(self, namespace: Any) -> None:
        self._stub = namespace.get(namespace.idFromName("ledger"))

    async def _call(self, name: str, *args: Any) -> Any:
        return await getattr(self._stub, name)(*args)

    async def key_state(self, fingerprint: str) -> dict[str, Any] | None:
        text = await self._call("key_state", fingerprint, True)
        return json.loads(str(text))

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None:
        await self._call("save_key_state", fingerprint, json.dumps(record))

    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool:
        return bool(await self._call("create_key_state", fingerprint, json.dumps(record)))

    async def retire_key_state(self, fingerprint: str, reason: str) -> None:
        await self._call("retire_key_state", fingerprint, reason)

    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None:
        text = await self._call("set_key_tier", fingerprint, tier, True)
        return json.loads(str(text))

    async def claim_state(self, payment_id: str) -> dict[str, Any] | None:
        text = await self._call("claim_state", payment_id, True)
        return json.loads(str(text))

    async def save_claim(self, payment_id: str, data: dict[str, Any], *,
                         kind: str, units: int, tx: str) -> None:
        await self._call("save_claim", payment_id, json.dumps(data), kind, units, tx)

    async def finish_claim(self, payment_id: str) -> None:
        await self._call("finish_claim", payment_id)

    async def drop_claim_nonce(self, payment_id: str) -> None:
        await self._call("drop_claim_nonce", payment_id)

    async def note_claim_shown(self, payment_id: str, shown_at: str) -> None:
        await self._call("note_claim_shown", payment_id, str(shown_at))

    async def end_redelivery(self, holder: str) -> None:
        await self._call("end_redelivery", holder)

    async def begin_claim_reissue(self, payment_id: str, nonce: str,
                                  at: str = "") -> str:
        return str(await self._call("begin_claim_reissue", payment_id, nonce, at))

    async def reissue_claim(self, payment_id: str, new_holder: str,
                            at: str = "") -> bool:
        return bool(await self._call("reissue_claim", payment_id, new_holder, at))

    async def clear_claim_void(self, payment_id: str) -> None:
        await self._call("clear_claim_void", payment_id)

    async def begin_rotation_reissue(self, holder: str, nonce: str,
                                     at: str = "") -> str:
        return str(await self._call("begin_rotation_reissue", holder, nonce, at))

    async def reissue_rotation(self, holder: str, previous: str,
                               new_holder: str, at: str = "") -> bool:
        return bool(await self._call("reissue_rotation", holder, previous,
                                     new_holder, at))

    async def clear_rotation_void(self, holder: str) -> None:
        await self._call("clear_rotation_void", holder)

    async def settlement(self, holder: str, reservation_id: int) -> str:
        return str(await self._call("settlement", holder, int(reservation_id)))

    async def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                         units: int, plan: str = "", customer_id: str = "",
                         subscription_id: str = "") -> CreditResult:
        data = await self._call(
            "fund_claim", holder, claim_id, invoice_id,
            int(units), plan, customer_id, subscription_id)
        return CreditResult.from_json(dict(data))

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime,
                             policy: Any) -> Any:
        from access_billing import ClaimResult, SubscriptionRecord

        text = await self._call("claim_purchase", session_id, _now_iso(now))
        data = json.loads(str(text))
        if data is None:
            return None
        record = SubscriptionRecord.from_json(json.dumps(data.pop("record")))
        return ClaimResult(record=record, **data)

    async def rotation_state(self, holder: str) -> dict[str, Any] | None:
        text = await self._call("rotation_state", holder, True)
        return json.loads(str(text))

    async def save_rotation(self, holder: str, data: dict[str, Any]) -> None:
        await self._call("save_rotation", holder, json.dumps(data))

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any:
        from access_keys import KeyRecord

        if retry_token:
            text = await self._call("rotate_key", current_key, _now_iso(now), retry_token)
        else:
            text = await self._call("rotate_key", current_key, _now_iso(now))
        data = json.loads(str(text))
        if data is None:
            return None
        return data[0], KeyRecord.from_json(json.dumps(data[1]))

    async def credit(self, holder: str, payment_id: str, units: int,
                     tx: str, expires_at: str = "",
                     source: str = "x402") -> CreditResult:
        data = await self._call("credit", holder, payment_id, int(units), tx, expires_at, source)
        return CreditResult.from_json(dict(data))

    async def spend_paid(self, holder: str, payment_id: str, units: int,
                         tx: str, expires_at: str = "") -> CreditResult:
        data = await self._call("spend_paid", holder, payment_id, int(units), tx, expires_at)
        return CreditResult.from_json(dict(data))

    async def set_monthly(self, holder: str, units: int, invoice_id: str,
                          plan: str = "", customer_id: str = "",
                          period_end: int = 0, period_start: int = 0,
                          subscription_id: str = "") -> CreditResult:
        data = await self._call(
            "set_monthly", holder, int(units), invoice_id, plan, customer_id,
            int(period_end or 0), int(period_start or 0), subscription_id)
        return CreditResult.from_json(dict(data))

    async def clear_monthly(self, holder: str, period_end: int = 0,
                            watermark: int = 0,
                            subscription_id: str = "") -> CreditResult:
        data = await self._call(
            "clear_monthly", holder, int(period_end or 0), int(watermark or 0),
            subscription_id)
        return CreditResult.from_json(dict(data))

    async def invoice_watermark(self, holder: str) -> int:
        return int(await self._call("invoice_watermark", holder))

    async def entitlement_view(self, holder: str) -> dict[str, Any]:
        data = await self._call("entitlement_view", holder)
        to_py = getattr(data, "to_py", None)
        row = to_py() if callable(to_py) else data
        return {
            "generation": int(row["generation"]),
            "entitled": bool(row["entitled"]),
            "canceled_at": int(row.get("canceled_at") or 0),
        }

    async def note_key_binding(self, holder: str, fingerprint: str) -> None:
        await self._call("note_key_binding", holder, fingerprint)

    async def key_binding(self, holder: str) -> str:
        return str(await self._call("key_binding", holder) or "")

    async def transfer(self, src: str, dst: str) -> bool:
        return bool(await self._call("transfer", src, dst))

    async def reserve(self, holder: str, units: int = 1, now: str = "",
                      overage_cap: int = 0) -> ReserveResult:
        data = await self._call("reserve", holder, int(units), now, int(overage_cap))
        return ReserveResult.from_json(dict(data))

    async def commit(self, holder: str, reservation_id: int) -> CommitResult:
        data = await self._call("commit", holder, int(reservation_id))
        return CommitResult.from_json(data)

    async def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                        burst_limit: int, now: str = "",
                        overage_cap: int = 0) -> ReadResult:
        data = await self._call(
            "take_read", holder, int(reads_per_credit), int(daily_cap), int(burst_limit),
            now, int(overage_cap))
        return ReadResult.from_json(dict(data))

    async def release_read(self, holder: str, token: int) -> bool:
        return bool(await self._call("release_read", holder, int(token)))

    async def keep_read(self, holder: str, token: int) -> bool:
        return bool(await self._call("keep_read", holder, int(token)))

    async def meter_identifier(self, holder: str, kind: str,
                               counter: str | int) -> str:
        return str(await self._call("meter_identifier", holder, str(kind), str(counter)) or "")

    async def note_unreported(self, holder: str, units: int, identifier: str,
                              customer_id: str = "", event_name: str = "") -> bool:
        return bool(await self._call(
            "note_unreported", holder, int(units), identifier, customer_id, event_name))

    async def open_backlog(self, holder: str) -> tuple[int, int, str]:
        data = await self._call("open_backlog", holder)
        to_py = getattr(data, "to_py", None)
        row = to_py() if callable(to_py) else data
        units, seq, ident = row
        return int(units), int(seq), str(ident or "")

    async def ack_backlog(self, holder: str, units: int, n: int,
                          identifier: str = "") -> bool:
        return bool(await self._call("ack_backlog", holder, int(units), int(n), identifier))

    async def note_uncertain(self, holder: str, units: int, identifier: str,
                             created_at: int | None = None) -> bool:
        return bool(await self._call(
            "note_uncertain", holder, int(units), identifier, int(created_at or 0)))

    async def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]:
        data = await self._call("list_uncertain", holder)
        return _uncertain_wire(data)

    async def ack_uncertain(self, holder: str, identifier: str) -> bool:
        return bool(await self._call("ack_uncertain", holder, identifier))

    async def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]:
        data = await self._call("age_uncertain", holder, int(now or 0))
        return _uncertain_wire(data)

    async def open_meter_events(self, holder: str, now: int = 0) -> list[tuple[str, int, int, bool]]:
        data = await self._call("open_meter_events", holder, int(now or 0))
        return _meter_events_wire(data)

    async def unreconcile_uncertain(self, holder: str, identifier: str) -> bool:
        return bool(await self._call("unreconcile_uncertain", holder, identifier))

    async def release(self, holder: str, reservation_id: int) -> bool:
        return bool(await self._call("release", holder, int(reservation_id)))

    async def has_read_funding(self, holder: str, now: str = "") -> bool:
        return bool(await self._call("has_read_funding", holder, now))

    async def balance(self, holder: str, now: str = "") -> Balance:
        data = await self._call("balance", holder, now)
        return Balance.from_json(dict(data))

    async def seen(self, payment_id: str) -> bool:
        return bool(await self._call("seen", payment_id))

    async def expect(self, payment_id: str, units: int, tx: str,
                     source: str = "pack") -> CreditResult:
        data = await self._call("expect", payment_id, int(units), tx, source)
        return CreditResult.from_json(dict(data))

    async def payment(self, payment_id: str) -> dict[str, Any] | None:
        data = await self._call("payment", payment_id)
        if not data:
            return None
        to_py = getattr(data, "to_py", None)
        return dict(to_py() if callable(to_py) else data)

    async def refund(self, tx: str, amount: int, amount_refunded: int,
                     full: bool, now: str = "") -> ReversalResult:
        data = await self._call("refund", tx, int(amount), int(amount_refunded),
                                       bool(full), now)
        return ReversalResult.from_json(dict(data))

    async def hold(self, tx: str, dispute_id: str, now: str = "") -> ReversalResult:
        data = await self._call("hold", tx, dispute_id, now)
        return ReversalResult.from_json(dict(data))

    async def end_hold(self, tx: str, dispute_id: str, restore: bool,
                       now: str = "") -> ReversalResult:
        data = await self._call("end_hold", tx, dispute_id, bool(restore), now)
        return ReversalResult.from_json(dict(data))


def ledger_from_env(env: Any) -> Ledger:
    binding = getattr(env, "CREDITS", None)
    if binding is None:
        return UnboundLedger()
    if isinstance(binding, MemoryLedger):
        return binding
    return DurableLedger(binding)


def key_state_name(fingerprint: str) -> str:
    """Validated name of a key's authoritative row: the 64-hex SHA-256."""
    value = str(fingerprint)
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("key state needs a full lowercase SHA-256 fingerprint")
    return value


def retired_key_state(row: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    """A key's authoritative row, revoked. `reason` names the operation that
    revoked it, so that operation can resume after a restart."""
    return {**(row or {}), "active": False, "retired_by": reason}


def tiered_key_state(row: dict[str, Any] | None, tier: str) -> dict[str, Any] | None:
    """A key's authoritative row with a new tier, or None when it has no row.
    Only the tier changes: a revoked row stays revoked."""
    if not row:
        return None
    return {**row, "tier": str(tier)}


def holder_from_fingerprint(fingerprint_hex: str) -> str:
    """Same holder id MODEL-75 uses: `key:` plus the SHA-256 of the API key."""
    return "key:" + fingerprint_hex
