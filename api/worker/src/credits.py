"""Prepaid credit ledger."""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable, Protocol

import credits_ratelimit
from credits_models import (
    LEGACY_EXPIRY,
    PAYMENT_RETENTION_SECONDS,
    PENDING_METER_CAP,
    REDELIVERY_SECONDS,
    RESERVATION_TTL_SECONDS,
    SETTLED_CAP,
    SETTLED_TTL_SECONDS,
    UNCERTAIN_MAX_AGE_SECONDS,
    UNCERTAIN_METER_CAP,
    UNCERTAIN_RETRIES_PER_REQUEST,
    Balance,
    CommitResult,
    CreditResult,
    PackGrantView,
    ReadResult,
    ReserveResult,
    ReversalResult,
    StoreNotConfigured,
    _elapsed,
    _expired,
    _grantable,
    _int_map_from_json,
    _meter_events_wire,
    _now_iso,
    _PackGrant,
    _prune_window,
    _Reservation,
    _settled_key,
    _TakenRead,
    _to_py,
    _uncertain_wire,
    holder_from_fingerprint,
    key_state_name,
    refunded_share,
    retired_key_state,
    tiered_key_state,
    unclaimed_units,
)


def _unix_now() -> int:
    return int(time.time())


def _epoch_at(iso: str = "") -> int:
    if not iso:
        return _unix_now()
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return _unix_now()
    return int((dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp())


def _prune_settled(acc: _Account, now: int) -> None:
    acc.settled = _prune_window(acc.settled, now)


def _uncertain_rows(raw: Any, *, now: int | None = None,
                    cap: int = UNCERTAIN_METER_CAP) -> tuple[list[tuple[str, int, int]], int]:
    clock, kept, overflow = (_unix_now() if now is None else int(now)), [], 0
    for row in (raw if isinstance(raw, list) else ()):
        if not isinstance(row, dict):
            continue
        ident, units = str(row.get("identifier") or "").strip(), int(row.get("units") or 0)
        if not ident or units < 1:
            continue
        if len(kept) >= cap:
            overflow += units
        else:
            val = row.get("created_at")
            kept.append((ident, units, clock if val in (None, "") else int(val)))
    return kept, overflow


def _ensure_meter_id(acc: _Account) -> str:
    if not str(acc.meter_id or "").strip():
        acc.meter_id = "m_" + secrets.token_hex(16)
    return str(acc.meter_id)


def _stamp_backlog_id(acc: _Account) -> None:
    if acc.overage_backlog_open > 0 and not str(acc.overage_backlog_id or "").strip():
        acc.overage_backlog_id = f"{_ensure_meter_id(acc)}:backlog:{acc.overage_backlog_n}"


def _append_uncertain(acc: _Account, identifier: str, units: int,
                      created_at: int | None = None) -> bool:
    ident, amount = str(identifier or "").strip(), int(units)
    if amount < 1 or not ident:
        return False
    if any(r[0] == ident for r in acc.overage_uncertain):
        return True
    if len(acc.overage_uncertain) >= UNCERTAIN_METER_CAP:
        acc.overage_unreconciled += amount
        return False
    acc.overage_uncertain.append(
        (ident, amount, _unix_now() if created_at is None else int(created_at)))
    return True


def _move_meter_tail(existing: _Account, acc: _Account) -> None:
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
        existing.overage_unreported = max(0, existing.overage_unreported - acc.overage_backlog_open)
        _append_uncertain(existing, acc.overage_backlog_id, acc.overage_backlog_open)
    existing.overage_backlog_n = max(existing.overage_backlog_n, acc.overage_backlog_n)


_ACC_INTS = (
    "monthly", "allowance_generation", "invoice_period_watermark", "paid_period_start",
    "canceled_at", "entitlement_generation", "reserved", "overage_used", "read_count",
    "read_burst", "reads_in_block", "read_block", "read_block_size",
    "overage_backlog_n", "overage_backlog_open",
)
_ACC_STRS = (
    "canceled_subscription_id", "plan", "stripe_customer_id", "meter_id",
    "read_day", "read_minute", "overage_backlog_id",
)


@dataclass
class _Account:
    monthly: int = 0
    allowance_generation: int = 0
    invoice_period_watermark: int = 0
    paid_period_start: int = 0
    canceled_at: int = 0
    canceled_subscription_id: str = ""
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
    bound_fingerprint: str = ""
    settled: dict[str, int] = field(default_factory=dict)
    issued_by: str = ""
    expired_reservations: dict[str, int] = field(default_factory=dict)
    active_monthly_invoices: list[str] = field(default_factory=list)

    def overage_open(self) -> int:
        return sum(r.overage for r in self.reservations.values()
                   if r.allowance_generation == self.allowance_generation)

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
        body: dict[str, Any] = {k: getattr(self, k) for k in (*_ACC_INTS, *_ACC_STRS)}
        body.update({
            "available": self.monthly + sum(g.remaining for g in self.packs if g.remaining > 0),
            "next_res": self.next_res, "next_read": self.next_read,
            "reservations": {str(k): v.to_json() for k, v in self.reservations.items()},
            "packs": [g.to_json() for g in self.packs],
            "taken_reads": {str(k): v.to_json() for k, v in self.taken_reads.items()},
            "overage_unreported": self.overage_unreported,
            "overage_unreconciled": self.overage_unreconciled,
            "overage_uncertain": [{"identifier": i, "units": u, "created_at": c}
                                  for i, u, c in self.overage_uncertain],
            "overage_pending": [{"identifier": i, "units": u, "created_at": c}
                                for i, u, c in self.overage_pending],
        })
        if self.monthly_entitled is not None:
            body["monthly_entitled"] = self.monthly_entitled
        if self.rotation is not None:
            body["rotation"] = self.rotation
        for opt in ("bound_fingerprint", "issued_by"):
            if getattr(self, opt):
                body[opt] = getattr(self, opt)
        for opt_map in ("settled", "expired_reservations"):
            if getattr(self, opt_map):
                body[opt_map] = dict(getattr(self, opt_map))
        if self.active_monthly_invoices:
            body["active_monthly_invoices"] = list(self.active_monthly_invoices)
        return body

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> _Account:
        packs = [_PackGrant.from_json(r) for r in (data.get("packs") or []) if isinstance(r, dict)]
        uncertain, u_over = _uncertain_rows(data.get("overage_uncertain"))
        pending, p_over = _uncertain_rows(data.get("overage_pending"), cap=PENDING_METER_CAP)
        unreported = (int(data.get("overage_unreported") or 0) if "overage_unreported" in data
                      else sum(int(r.get("units") or 0)
                               for r in (data.get("unreported_overage") or []) if isinstance(r, dict)))
        if not packs and "available" in data and "monthly" not in data and int(data.get("available") or 0) > 0:
            packs = [_PackGrant("legacy", int(data["available"]), LEGACY_EXPIRY, "legacy")]
        kw: dict[str, Any] = {k: int(data.get(k) or 0) for k in _ACC_INTS}
        kw.update({k: str(data.get(k) or "") for k in _ACC_STRS})
        kw.update(
            monthly_entitled=bool(data["monthly_entitled"]) if "monthly_entitled" in data else None,
            next_res=int(data.get("next_res") or 1), next_read=int(data.get("next_read") or 1),
            reservations={int(k): _Reservation.from_json(v)
                          for k, v in (data.get("reservations") or {}).items()},
            packs=packs,
            taken_reads={int(k): _TakenRead.from_json(v)
                         for k, v in (data.get("taken_reads") or {}).items() if isinstance(v, dict)},
            overage_unreported=unreported + p_over,
            overage_uncertain=uncertain, overage_pending=pending,
            overage_unreconciled=int(data.get("overage_unreconciled") or 0) + u_over,
            rotation=data.get("rotation"),
            bound_fingerprint=str(data.get("bound_fingerprint") or ""),
            settled=_int_map_from_json(data.get("settled")),
            issued_by=str(data.get("issued_by") or ""),
            expired_reservations=_int_map_from_json(data.get("expired_reservations")),
            active_monthly_invoices=[
                str(inv) for inv in (data.get("active_monthly_invoices") or []) if str(inv or "").strip()
            ],
        )
        return cls(**kw)


def _period_predates_cancellation(period_start: int, period_end: int, canceled_at: int) -> bool:
    if not period_end:
        return True
    return period_start < canceled_at if period_start else period_end <= canceled_at


def _implied_entitled(acc: _Account) -> bool:
    if acc.monthly_entitled is not None:
        return bool(acc.monthly_entitled)
    return acc.monthly > 0 or (acc.invoice_period_watermark > 0 and not acc.canceled_at)


def _cancellation_blocks_grant(period_start: int, period_end: int, canceled_at: int,
                               grant_sub: str, canceled_sub: str) -> bool:
    if not canceled_at or (grant_sub and canceled_sub and grant_sub != canceled_sub):
        return False
    return _period_predates_cancellation(period_start, period_end, canceled_at)


def _completed_claim(claim: dict[str, Any] | None) -> dict[str, Any]:
    done: dict[str, Any] = {"stage": "complete"}
    if not claim or not claim.get("nonce"):
        return done
    done["nonce"] = claim["nonce"]
    for k in ("holder", "shown_at"):
        if claim.get(k):
            done[k] = claim[k]
    if "units" in claim:
        done["units"] = claim["units"]
    return done


def _ended_claim(claim: dict[str, Any]) -> dict[str, Any]:
    return {"stage": "complete", "void": claim["void"], "holder": claim.get("holder", "")} if claim.get("void") else {"stage": "complete"}


def _ended_rotation(rotation: dict[str, Any]) -> dict[str, Any]:
    return {"stage": "complete", "void": rotation["void"]} if rotation.get("void") else {"stage": "complete"}


def _in_window(since: Any, at: str) -> bool:
    if not since:
        return False
    clock = datetime.fromisoformat(at.replace("Z", "+00:00")) if at else datetime.now(UTC)
    return 0 <= _elapsed(str(since), clock) <= REDELIVERY_SECONDS


def account_protected_payments(acc: _Account, clock_iso: str) -> tuple[set[str], bool]:
    """Return `(protected_payment_ids, protect_legacy_monthly)` for one account.

    Protects:
    - Live or disputed pack grants still holding remaining/held credits,
    - Pack grants referenced by any open reservation or taken catalog read,
    - Active monthly invoice ID(s) on the account (so replaying an active cycle's
      invoice ID can never re-grant a spent monthly balance after pruning),
    - Legacy accounts without `active_monthly_invoices` that still have active
      monthly entitlement (`protect_legacy_monthly=True`, fail-safe).
    """
    refs: set[str] = set(acc.active_monthly_invoices)
    for g in acc.packs:
        if (g.remaining > 0 or g.held > 0) and not _expired(g.expires_at, clock_iso):
            refs.add(g.grant_id)
    for res in acc.reservations.values():
        for gid, _ in res.packs:
            refs.add(gid)
    for tr in acc.taken_reads.values():
        for gid, _ in tr.packs:
            refs.add(gid)
    protect_legacy_monthly = (
        not acc.active_monthly_invoices and (acc.monthly > 0 or _implied_entitled(acc))
    )
    return refs, protect_legacy_monthly


def is_payment_prunable(payment_id: str, rec: dict[str, Any], *,
                        clock: int, retention_seconds: int,
                        referenced_grants: set[str],
                        protect_legacy_monthly: bool = False) -> bool:
    """Whether a settled payment is past the retention window and safe to prune."""
    if not isinstance(rec, dict) or rec.get("pending"):
        return False
    if rec.get("hold") or int(rec.get("held") or 0) > 0 or int(rec.get("owed") or 0) > 0:
        return False
    claim = rec.get("claim")
    if isinstance(claim, dict):
        if claim.get("stage") != "complete" or claim.get("nonce") or claim.get("reissue") or claim.get("void"):
            return False
        if claim.get("shown_at") and _elapsed(
                claim["shown_at"], datetime.fromtimestamp(clock, UTC)) <= REDELIVERY_SECONDS:
            return False
    if payment_id in referenced_grants:
        return False
    if protect_legacy_monthly and rec.get("kind") == "monthly":
        return False
    settled_at = int(rec.get("settled_at") or rec.get("recorded_at") or 0)
    return settled_at > 0 and (clock - settled_at) > int(retention_seconds)


def expire_claim_redelivery(rec: dict[str, Any], clock: datetime) -> bool:
    claim = rec.get("claim")
    if (isinstance(claim, dict) and claim.get("stage") == "complete"
            and claim.get("shown_at") and _elapsed(claim["shown_at"], clock) > REDELIVERY_SECONDS):
        rec["claim"] = _ended_claim(claim)
        return True
    return False


def expire_rotation_redelivery(acc: _Account, clock: datetime) -> bool:
    rot = acc.rotation
    if (isinstance(rot, dict) and rot.get("stage") == "complete"
            and rot.get("completed_at") and _elapsed(rot["completed_at"], clock) > REDELIVERY_SECONDS):
        acc.rotation = _ended_rotation(rot)
        return True
    return False


@dataclass
class LedgerState:
    """The whole ledger. One object, so every mutation is ordered against every other."""

    accounts: dict[str, _Account] = field(default_factory=dict)
    payments: dict[str, dict[str, Any]] = field(default_factory=dict)
    meter_aliases: dict[str, tuple[str, str]] = field(default_factory=dict)
    reservation_ttl_seconds: int = RESERVATION_TTL_SECONDS

    def _acc(self, holder: str) -> _Account:
        acc = self.accounts.get(holder)
        if acc is None:
            acc = self.accounts[holder] = _Account()
        return acc

    def _funding_holder(self, holder: str) -> str:
        return self.meter_aliases.get(holder, (holder, ""))[0]

    def _meter_acc(self, holder: str) -> _Account | None:
        return self.accounts.get(self._funding_holder(holder))

    def _finalization(self, holder: str, token: int, *, read: bool = False
                      ) -> tuple[_Account | None, int]:
        acc = self._meter_acc(holder)
        if acc is not None:
            for current, rec in (acc.taken_reads if read else acc.reservations).items():
                if (rec.origin == (holder, int(token)) or (
                        rec.origin is None and holder not in self.meter_aliases
                        and current == int(token))):
                    return acc, current
        return None, int(token)

    def expire_reservations(self, holder: str, now: str = "") -> int:
        """Reap stale reservations past TTL on `holder`'s account, returning reserved credits."""
        funding = self._funding_holder(holder)
        acc = self.accounts.get(funding)
        if acc is None or not acc.reservations:
            return 0
        clock, reaped = _epoch_at(now), 0
        for rid, res in list(acc.reservations.items()):
            if res.created_at <= 0:
                continue
            ttl = res.ttl_seconds if res.ttl_seconds > 0 else self.reservation_ttl_seconds
            if ttl <= 0 or clock - res.created_at <= ttl:
                continue
            acc.reservations.pop(rid, None)
            acc.reserved = max(0, acc.reserved - (res.units - res.overage))
            if res.allowance_generation == acc.allowance_generation:
                acc.monthly += res.monthly
            self._return_packs(acc, list(res.packs))
            origin_h, origin_id = res.origin if res.origin else (funding, rid)
            acc.expired_reservations[_settled_key(origin_h, origin_id)] = clock
            reaped += 1
        if reaped:
            acc.expired_reservations = _prune_window(acc.expired_reservations, clock)
        return reaped

    def credit(self, holder: str, payment_id: str, units: int,
               tx: str, expires_at: str = "", source: str = "x402") -> CreditResult:
        holder = self._funding_holder(holder)
        rec = self.payments.get(payment_id)
        if rec is not None and rec.get("pending"):
            claim = rec.get("claim")
            if claim is not None and claim.get("holder") != holder:
                return CreditResult(False, "conflict", int(rec.get("units") or 0))
            return self._grant_pending(holder, payment_id, rec, expires_at, source)
        if rec is not None:
            return CreditResult(False, "replay" if rec.get("holder") == holder else "conflict",
                                int(rec.get("units") or 0))
        if units < 1:
            return CreditResult(False, "zero", 0)
        expiry, stamp = expires_at or LEGACY_EXPIRY, _unix_now()
        self.payments[payment_id] = {
            "holder": holder, "units": int(units), "tx": tx, "kind": "pack",
            "source": source, "expires_at": expiry, "recorded_at": stamp, "settled_at": stamp,
        }
        acc = self._acc(holder)
        self.expire_reservations(holder)
        self._first_draw(acc)
        acc.packs.append(_PackGrant(payment_id, int(units), expiry, source or "pack"))
        return CreditResult(True, "", int(units))

    def _grant_pending(self, holder: str, payment_id: str, rec: dict[str, Any],
                       expires_at: str, source: str) -> CreditResult:
        units, expiry = _grantable(rec), expires_at or LEGACY_EXPIRY
        rec.pop("pending", None)
        rec.update({"holder": holder, "expires_at": expiry, "settled_at": _unix_now()})
        if "claim" in rec:
            rec["claim"] = _completed_claim(rec.get("claim"))
        if units < 1:
            return CreditResult(False, "refunded", 0)
        grant = _PackGrant(payment_id, units, expiry, source or rec.get("source") or "pack")
        if rec.get("hold"):
            grant.remaining, grant.held, grant.hold_id = 0, units, str(rec["hold"])
            rec["held"] = units
        acc = self._acc(holder)
        self.expire_reservations(holder)
        self._first_draw(acc)
        acc.packs.append(grant)
        return CreditResult(True, "", units)

    def expect(self, payment_id: str, units: int, tx: str, source: str = "pack") -> CreditResult:
        if payment_id in self.payments:
            return CreditResult(False, "replay", int(self.payments[payment_id].get("units") or 0))
        if units < 1:
            return CreditResult(False, "zero", 0)
        self.payments[payment_id] = {
            "holder": "", "units": int(units), "tx": tx, "kind": "pack",
            "source": source, "pending": True, "recorded_at": _unix_now(),
        }
        return CreditResult(True, "pending", int(units))

    def payment(self, payment_id: str) -> dict[str, Any] | None:
        rec = self.payments.get(payment_id)
        return dict(rec) if rec is not None else None

    def claim_state(self, payment_id: str) -> dict[str, Any] | None:
        claim = (self.payments.get(payment_id) or {}).get("claim")
        return json.loads(json.dumps(claim)) if claim is not None else None

    def save_claim(self, payment_id: str, data: dict[str, Any], *,
                   kind: str, units: int, tx: str) -> None:
        rec = self.payments.get(payment_id)
        if rec is None:
            rec = self.payments[payment_id] = {
                "holder": "", "units": int(units), "tx": tx, "kind": kind,
                "pending": True, "recorded_at": _unix_now(),
            }
        if (rec.get("claim") or {}).get("stage") == "complete":
            return
        if not rec.get("pending") and rec.get("holder") and rec["holder"] != data["holder"]:
            raise ValueError("payment holder is already assigned")
        rec["claim"] = json.loads(json.dumps(data))
        if rec.get("pending"):
            rec["holder"] = data["holder"]

    def finish_claim(self, payment_id: str) -> None:
        rec = self.payments[payment_id]
        rec["claim"] = _completed_claim(rec.get("claim"))
        rec.pop("pending", None)
        rec.setdefault("settled_at", _unix_now())

    def drop_claim_nonce(self, payment_id: str) -> None:
        rec = self.payments.get(payment_id)
        claim = rec.get("claim") if rec else None
        if isinstance(claim, dict) and (claim.get("nonce") or claim.get("shown_at") or claim.get("reissue")):
            rec["claim"] = _ended_claim(claim)
            rec.pop("pending", None)

    def expire_redelivery(self, now: datetime | None = None) -> None:
        clock = now or datetime.now(UTC)
        for rec in self.payments.values():
            expire_claim_redelivery(rec, clock)
        for acc in self.accounts.values():
            expire_rotation_redelivery(acc, clock)

    def note_claim_shown(self, payment_id: str, shown_at: str) -> None:
        rec = self.payments.get(payment_id)
        claim = rec.get("claim") if rec else None
        if not isinstance(claim, dict) or claim.get("stage") != "complete":
            return
        claim.pop("nonce", None)
        rec.pop("pending", None)
        if not claim.get("shown_at"):
            claim["shown_at"] = str(shown_at)
            if claim.get("holder"):
                self._acc(self._funding_holder(str(claim["holder"]))).issued_by = f"claim:{payment_id}"

    def fund_claim(self, holder: str, claim_id: str, invoice_id: str,
                   units: int, plan: str = "", customer_id: str = "",
                   subscription_id: str = "") -> CreditResult:
        rec = self.payments.get(claim_id)
        claim = rec.get("claim") if rec is not None else None
        if claim is None or rec.get("holder") != holder or claim.get("holder") != holder:
            return CreditResult(False, "conflict", 0)
        if claim.get("stage") == "complete":
            return CreditResult(False, "replay", int(rec.get("units") or 0))
        result = self.set_monthly(holder, units, invoice_id, plan, customer_id,
                                  subscription_id=subscription_id)
        if result.credited or result.reason == "replay":
            self.finish_claim(claim_id)
        return result

    def _pack_claim(self, tx: str) -> tuple[str, dict[str, Any]] | None:
        if not tx:
            return None
        return next(((pid, rec) for pid, rec in self.payments.items()
                     if rec.get("kind") == "pack" and rec.get("tx") == tx), None)

    def _grant(self, grant_id: str) -> _PackGrant | None:
        return next((g for a in self.accounts.values() for g in a.packs if g.grant_id == grant_id), None)

    def refund(self, tx: str, amount: int, amount_refunded: int, full: bool,
               now: str = "") -> ReversalResult:
        clock = now or _now_iso()
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased = int(rec.get("units") or 0)
        target = refunded_share(purchased, int(amount), int(amount_refunded), bool(full))
        before, pending = int(rec.get("refunded") or 0), bool(rec.get("pending"))
        delta = target - before
        if delta <= 0:
            return ReversalResult(True, payment_id, pending, purchased, before)
        rec["refunded"] = target
        if pending:
            removable = max(0, purchased - before - int(rec.get("forfeited") or 0))
            return ReversalResult(True, payment_id, True, purchased, target, removed=min(delta, removable))
        grant = self._grant(payment_id)
        expired = removed = 0
        if grant is not None and _expired(grant.expires_at, clock):
            expired, grant.remaining, grant.held = min(delta, grant.remaining + grant.held), 0, 0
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
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased, pending = int(rec.get("units") or 0), bool(rec.get("pending"))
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
        grant.held, grant.remaining, grant.hold_id = grant.held + units, 0, dispute_id
        rec["held"] = grant.held
        return ReversalResult(True, payment_id, False, purchased, held=units)

    def end_hold(self, tx: str, dispute_id: str, restore: bool, now: str = "") -> ReversalResult:
        clock = now or _now_iso()
        found = self._pack_claim(tx)
        if found is None:
            return ReversalResult(False)
        payment_id, rec = found
        purchased, pending = int(rec.get("units") or 0), bool(rec.get("pending"))
        if dispute_id in (rec.get("dispute_outcomes") or {}):
            return ReversalResult(True, payment_id, pending, purchased)
        closed = list(rec.get("closed_disputes") or [])
        if dispute_id not in closed:
            closed.append(dispute_id)
        rec["closed_disputes"] = closed
        rec.setdefault("dispute_outcomes", {})[dispute_id] = "restore" if restore else "forfeit"
        if restore and rec.get("hold") != dispute_id:
            return ReversalResult(True, payment_id, pending, purchased)
        rec.pop("hold", None)
        if pending:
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
        grant.held, grant.hold_id = 0, ""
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
        holder = self._funding_holder(holder)
        rec = self.payments.get(invoice_id)
        if rec is not None:
            claim = rec.get("claim")
            if (not rec.get("pending") or rec.get("kind") != "monthly"
                    or (claim is not None and claim.get("holder") != holder)):
                return CreditResult(False, "replay" if rec.get("holder") == holder else "conflict",
                                    int(rec.get("units") or 0))
        period_end, period_start = int(period_end or 0), int(period_start or 0)
        cur = self.accounts.get(holder)
        if period_end and cur and cur.invoice_period_watermark and period_end < cur.invoice_period_watermark:
            return CreditResult(False, "stale", 0)
        if cur and _cancellation_blocks_grant(period_start, period_end, cur.canceled_at,
                                              str(subscription_id or ""), cur.canceled_subscription_id):
            return CreditResult(False, "stale", 0)
        if units < 0:
            return CreditResult(False, "zero", 0)
        stamp = _unix_now()
        updated: dict[str, Any] = {
            "holder": holder, "units": int(units), "tx": invoice_id,
            "kind": "monthly", "plan": plan, "recorded_at": stamp, "settled_at": stamp,
        }
        if rec is not None and "claim" in rec:
            updated["claim"] = _completed_claim(rec.get("claim"))
        self.payments[invoice_id] = updated
        acc = self._acc(holder)
        self.expire_reservations(holder)
        acc.monthly, acc.monthly_entitled, acc.overage_used = int(units), True, 0
        acc.active_monthly_invoices = [invoice_id]
        acc.allowance_generation += 1
        acc.entitlement_generation += 1
        if period_end:
            acc.invoice_period_watermark = max(acc.invoice_period_watermark, period_end)
        if period_start:
            acc.paid_period_start = period_start
        acc.canceled_at, acc.canceled_subscription_id = 0, ""
        if plan:
            acc.plan = plan
        if customer_id:
            acc.stripe_customer_id = customer_id
        return CreditResult(True, "", int(units))

    def clear_monthly(self, holder: str, period_end: int = 0,
                      watermark: int = 0, subscription_id: str = "") -> CreditResult:
        holder = self._funding_holder(holder)
        period_end, watermark = int(period_end or 0), int(watermark or 0)
        cur = self.accounts.get(holder)
        if watermark and cur and cur.paid_period_start and watermark < cur.paid_period_start:
            return CreditResult(False, "stale", 0)
        if not watermark and period_end and cur and cur.invoice_period_watermark and period_end <= cur.invoice_period_watermark:
            return CreditResult(False, "stale", 0)
        acc = self._acc(holder)
        self.expire_reservations(holder)
        if watermark and watermark >= acc.canceled_at:
            acc.canceled_at, acc.canceled_subscription_id = watermark, str(subscription_id or "")
        elif watermark:
            acc.canceled_at = max(acc.canceled_at, watermark)
        acc.monthly, acc.monthly_entitled, acc.overage_used, acc.plan = 0, False, 0, ""
        acc.allowance_generation += 1
        acc.entitlement_generation += 1
        return CreditResult(True, "cleared", 0)

    def invoice_watermark(self, holder: str) -> int:
        acc = self.accounts.get(self._funding_holder(holder))
        return 0 if acc is None else int(acc.invoice_period_watermark)

    def entitlement_view(self, holder: str) -> dict[str, Any]:
        acc = self.accounts.get(self._funding_holder(holder))
        if acc is None:
            return {"generation": 0, "entitled": False, "canceled_at": 0}
        return {"generation": int(acc.entitlement_generation),
                "entitled": _implied_entitled(acc), "canceled_at": int(acc.canceled_at)}

    def note_key_binding(self, holder: str, fingerprint: str) -> None:
        self._acc(self._funding_holder(holder)).bound_fingerprint = str(fingerprint or "")

    def key_binding(self, holder: str) -> str:
        acc = self.accounts.get(self._funding_holder(holder))
        return "" if acc is None else str(acc.bound_fingerprint or "")

    def transfer(self, src: str, dst: str) -> bool:
        if not src or src == dst or src not in self.accounts:
            return False
        acc = self.accounts[src]
        rotation = acc.rotation
        if rotation is not None and rotation.get("stage") != "prepared":
            return False
        self.expire_reservations(src)
        for token, r in acc.reservations.items():
            r.origin = r.origin or (src, token)
        for token, t in acc.taken_reads.items():
            t.origin = t.origin or (src, token)
        self.accounts.pop(src)
        if rotation is not None:
            acc.rotation = None
            self.accounts[src] = _Account(rotation={**rotation, "stage": "transferred"})
        for alias, (target, mid) in list(self.meter_aliases.items()):
            if target == src:
                self.meter_aliases[alias] = (dst, mid)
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
        now_ts = _unix_now()
        existing.settled.update(acc.settled)
        _prune_settled(existing, now_ts)
        existing.expired_reservations.update(acc.expired_reservations)
        existing.expired_reservations = _prune_window(existing.expired_reservations, now_ts)
        if rotation is not None:
            existing.issued_by = f"rotation:{src}"
        if existing.reservations or existing.taken_reads:
            _ensure_meter_id(existing)
        existing.monthly += acc.monthly
        existing.active_monthly_invoices = list(dict.fromkeys([
            *existing.active_monthly_invoices, *acc.active_monthly_invoices,
        ]))
        existing.invoice_period_watermark = max(existing.invoice_period_watermark, acc.invoice_period_watermark)
        if acc.paid_period_start and acc.invoice_period_watermark >= existing.invoice_period_watermark:
            existing.paid_period_start = acc.paid_period_start
        if acc.entitlement_generation >= existing.entitlement_generation:
            existing.entitlement_generation = acc.entitlement_generation
            existing.monthly_entitled = acc.monthly_entitled
            existing.canceled_at, existing.canceled_subscription_id = acc.canceled_at, acc.canceled_subscription_id
        existing.reserved += acc.reserved
        existing.packs.extend(acc.packs)
        offset = existing.next_res
        for rid, res in acc.reservations.items():
            res.allowance_generation = existing.allowance_generation if res.allowance_generation == acc.allowance_generation else -1
            existing.reservations[offset + rid] = res
        existing.next_res = offset + acc.next_res
        existing.plan = existing.plan or acc.plan
        existing.overage_used += acc.overage_used
        existing.stripe_customer_id = existing.stripe_customer_id or acc.stripe_customer_id
        if not existing.read_day or (acc.read_day and acc.read_day > existing.read_day):
            existing.read_day, existing.read_count, existing.reads_in_block = acc.read_day, acc.read_count, acc.reads_in_block
            existing.read_block = acc.read_block + existing.next_read if acc.read_block else 0
            existing.read_block_size = acc.read_block_size
        elif acc.read_day and acc.read_day == existing.read_day:
            existing.read_count += acc.read_count
            existing.reads_in_block = 0
        if not existing.read_minute or (acc.read_minute and acc.read_minute > existing.read_minute):
            existing.read_minute, existing.read_burst = acc.read_minute, acc.read_burst
        elif acc.read_minute and acc.read_minute == existing.read_minute:
            existing.read_burst += acc.read_burst
        roff = existing.next_read
        for token, tr in acc.taken_reads.items():
            tr.allowance_generation = existing.allowance_generation if tr.allowance_generation == acc.allowance_generation else -1
            if tr.block:
                tr.block += roff
            if tr.charge_token:
                tr.charge_token += roff
            existing.taken_reads[roff + token] = tr
        existing.next_read = roff + max(acc.next_read, 1)
        _move_meter_tail(existing, acc)
        if acc.bound_fingerprint:
            existing.bound_fingerprint = acc.bound_fingerprint
        return True

    def rotation_state(self, holder: str) -> dict[str, Any] | None:
        acc = self.accounts.get(holder)
        return json.loads(json.dumps(acc.rotation)) if acc and acc.rotation is not None else None

    def save_rotation(self, holder: str, data: dict[str, Any]) -> None:
        if data.get("stage") == "complete":
            acc = self._acc(holder)
            prev = acc.rotation or {}
            if prev.get("stage") == "complete":
                return
            kept: dict[str, Any] = {"stage": "complete"}
            if data.get("completed_at") and data.get("nonce"):
                kept.update({k: data[k] for k in ("nonce", "key_record", "created_at", "completed_at", "retry") if k in data})
                if prev.get("used"):
                    kept["used"] = True
            acc.rotation = json.loads(json.dumps(kept))
            return
        self._acc(holder).rotation = json.loads(json.dumps(data))

    def end_redelivery(self, holder: str) -> None:
        acc = self.accounts.get(holder)
        if acc and acc.rotation and acc.rotation.get("stage") == "complete":
            acc.rotation = _ended_rotation(acc.rotation)

    def _first_draw(self, acc: _Account) -> None:
        if not acc.issued_by:
            return
        kind, _, name = acc.issued_by.partition(":")
        acc.issued_by = ""
        if kind == "claim":
            claim = (self.payments.get(name) or {}).get("claim")
            if isinstance(claim, dict):
                claim["used"] = True
        elif kind == "rotation":
            old = self.accounts.get(name)
            if old and old.rotation is not None:
                old.rotation["used"] = True

    def _move_issue(self, src: str, dst: str, issued_by: str) -> None:
        self.transfer(src, dst)
        acc = self._acc(dst)
        if acc.bound_fingerprint == src.removeprefix("key:"):
            acc.bound_fingerprint = dst.removeprefix("key:")
        acc.issued_by = issued_by

    def _begin_reissue(self, block: Any, nonce: str, at: str, ts_key: str, *, need_nonce: bool = False) -> str:
        if (not isinstance(block, dict) or block.get("stage") != "complete"
                or (need_nonce and not block.get("nonce")) or block.get("used")
                or not _in_window(block.get(ts_key), at)):
            return ""
        block.setdefault("reissue", str(nonce))
        return str(block["reissue"])

    def begin_claim_reissue(self, payment_id: str, nonce: str, at: str = "") -> str:
        return self._begin_reissue((self.payments.get(payment_id) or {}).get("claim"), nonce, at, "shown_at")

    def reissue_claim(self, payment_id: str, new_holder: str, at: str = "") -> bool:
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
        claim["holder"] = rec["holder"] = new_holder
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
        return self._begin_reissue(acc.rotation if acc else None, nonce, at, "completed_at", need_nonce=True)

    def reissue_rotation(self, holder: str, previous: str, new_holder: str, at: str = "") -> bool:
        acc = self.accounts.get(holder)
        rot = acc.rotation if acc else None
        if not isinstance(rot, dict) or not rot.get("reissue"):
            return False
        if rot.get("used") or not _in_window(rot.get("completed_at"), at):
            rot.pop("reissue", None)
            return False
        if previous and previous != new_holder:
            self._move_issue(previous, new_holder, f"rotation:{holder}")
            rot["void"] = previous.removeprefix("key:")
        rot["nonce"] = rot.pop("reissue")
        return True

    def clear_rotation_void(self, holder: str) -> None:
        acc = self.accounts.get(holder)
        if acc and isinstance(acc.rotation, dict):
            acc.rotation.pop("void", None)

    def reserve(self, holder: str, units: int = 1, now: str = "", overage_cap: int = 0) -> ReserveResult:
        if holder in self.meter_aliases:
            return ReserveResult(False)
        clock = now or _now_iso()
        acc = self._acc(holder)
        self.expire_reservations(holder, now=now)
        self._first_draw(acc)
        acc.drop_expired(clock)
        available = acc.available_at(clock)
        cap = int(overage_cap) if str(acc.stripe_customer_id or "").strip() else 0
        room = max(0, cap - acc.overage_used - acc.overage_open()) if cap > 0 else 0
        if units < 1 or available + room < units:
            return ReserveResult(False, None, available, acc.reserved)
        from_monthly = min(acc.monthly, units)
        acc.monthly -= from_monthly
        remaining = units - from_monthly
        pack_draws: list[tuple[str, int]] = []
        if remaining:
            for g in sorted(acc.live_packs(clock), key=lambda x: (x.expires_at, x.grant_id)):
                if remaining <= 0:
                    break
                take = min(g.remaining, remaining)
                if take > 0:
                    g.remaining -= take
                    pack_draws.append((g.grant_id, take))
                    remaining -= take
            acc.drop_expired(clock)
        if remaining > room:
            acc.monthly += from_monthly
            for gid, take in pack_draws:
                for g in acc.packs:
                    if g.grant_id == gid:
                        g.remaining += take
                        break
            return ReserveResult(False, None, acc.available_at(clock), acc.reserved)
        overage = remaining
        acc.reserved += units - overage
        rid, acc.next_res = acc.next_res, acc.next_res + 1
        acc.reservations[rid] = _Reservation(
            units, from_monthly, pack_draws, overage, allowance_generation=acc.allowance_generation,
            created_at=_epoch_at(now), ttl_seconds=self.reservation_ttl_seconds,
        )
        return ReserveResult(True, rid, acc.available_at(clock), acc.reserved)

    def spend_paid(self, holder: str, payment_id: str, units: int, tx: str,
                   expires_at: str = "") -> CreditResult:
        result = self.credit(holder, payment_id, units, tx, expires_at=expires_at, source="x402")
        if not result.credited and result.reason == "conflict":
            return result
        burned = self.reserve(holder, units)
        if burned.ok and burned.reservation_id is not None:
            self.commit(holder, burned.reservation_id)
        return result

    def commit(self, holder: str, reservation_id: int, *,
               record_meter: bool = True, now: str = "") -> CommitResult:
        self.expire_reservations(holder, now=now)
        acc, current = self._finalization(holder, reservation_id)
        res = acc.reservations.pop(current, None) if acc else None
        if acc is None or res is None:
            return CommitResult(False)
        stamp = _unix_now()
        acc.settled[_settled_key(holder, reservation_id)] = stamp
        _prune_settled(acc, stamp)
        acc.reserved = max(0, acc.reserved - (res.units - res.overage))
        if res.allowance_generation == acc.allowance_generation:
            acc.overage_used += res.overage
        if res.overage and record_meter:
            ident = self.meter_identifier(holder, "res", reservation_id)
            if len(acc.overage_pending) < PENDING_METER_CAP:
                acc.overage_pending.append((ident, res.overage, stamp))
            else:
                acc.overage_unreported += res.overage
        return CommitResult(True, res.overage)

    def settlement(self, holder: str, reservation_id: int, now: str = "") -> str:
        """`open`, `committed`, `expired`, or `none` (MODEL-617 / MODEL-682)."""
        self.expire_reservations(holder, now=now)
        acc, current = self._finalization(holder, reservation_id)
        if acc is not None and current in acc.reservations:
            return "open"
        owner = self._meter_acc(holder)
        key = _settled_key(holder, reservation_id)
        if owner and key in owner.settled:
            return "committed"
        if owner and key in owner.expired_reservations:
            return "expired"
        return "none"

    def release(self, holder: str, reservation_id: int, now: str = "") -> bool:
        self.expire_reservations(holder, now=now)
        acc, current = self._finalization(holder, reservation_id)
        res = acc.reservations.pop(current, None) if acc else None
        if acc is None or res is None:
            return False
        acc.reserved = max(0, acc.reserved - (res.units - res.overage))
        if res.allowance_generation == acc.allowance_generation:
            acc.monthly += res.monthly
        self._return_packs(acc, list(res.packs))
        return True

    def has_read_funding(self, holder: str, now: str = "") -> bool:
        self.expire_reservations(holder, now=now)
        acc = self.accounts.get(holder)
        return acc is not None and (acc.reads_in_block > 0 or acc.available_at(now or _now_iso()) > 0)

    def balance(self, holder: str, now: str = "") -> Balance:
        clock = now or _now_iso()
        self.expire_reservations(holder, now=now)
        acc = self.accounts.get(holder) or _Account()
        acc.drop_expired(clock)
        live = acc.live_packs(clock)
        return Balance(
            holder, acc.available_at(clock), acc.reserved, acc.monthly,
            sum(g.remaining for g in live),
            tuple(PackGrantView(g.grant_id, g.remaining, g.expires_at, g.source) for g in live),
            acc.plan, acc.overage_used, acc.stripe_customer_id, acc.overage_unreported,
        )

    def _return_packs(self, acc: _Account, packs: list[tuple[str, int]]) -> None:
        by_id = {g.grant_id: g for g in acc.packs}
        for grant_id, amount in packs:
            rec = self.payments.get(grant_id) or {}
            owed = int(rec.get("owed") or 0)
            if owed:
                absorbed = min(owed, amount)
                rec["owed"], amount = owed - absorbed, amount - absorbed
            if int(rec.get("forfeited") or 0) or "forfeit" in (rec.get("dispute_outcomes") or {}).values():
                rec["forfeited"] = int(rec.get("forfeited") or 0) + amount
                continue
            if amount <= 0:
                continue
            grant = by_id.get(grant_id)
            if grant is None:
                grant = _PackGrant(grant_id, 0, str(rec.get("expires_at") or LEGACY_EXPIRY),
                                   str(rec.get("source") or "pack"), hold_id=str(rec.get("hold") or ""))
                acc.packs.append(grant)
                by_id[grant_id] = grant
            if grant.hold_id:
                grant.held += amount
                rec["held"] = grant.held
            else:
                grant.remaining += amount

    def take_read(self, holder: str, reads_per_credit: int, daily_cap: int,
                  burst_limit: int, now: str = "", overage_cap: int = 0) -> ReadResult:
        if holder in self.meter_aliases:
            return ReadResult(False, "exhausted")
        clock = now or _now_iso()
        acc = self._acc(holder)
        self.expire_reservations(holder, now=now)
        self._first_draw(acc)
        day, minute = clock[:10], clock[:16]
        for t in [k for k, v in acc.taken_reads.items() if v.day < day]:
            acc.taken_reads.pop(t, None)
        if acc.read_day != day:
            acc.read_day, acc.read_count = day, 0
        if acc.read_minute != minute:
            acc.read_minute, acc.read_burst = minute, 0
        available = acc.available_at(clock)

        def _deny(reason: str, avail: int = available) -> ReadResult:
            return ReadResult(False, reason, available=avail, read_count=acc.read_count,
                              read_burst=acc.read_burst, daily_cap=daily_cap, burst_limit=burst_limit)

        if acc.read_count >= daily_cap:
            return _deny("daily")
        if acc.read_burst >= burst_limit:
            return _deny("burst")
        block_before, monthly_drawn, overage, pack_draws = acc.reads_in_block, 0, 0, []
        if acc.reads_in_block == 0:
            reserved = self.reserve(holder, 1, now=clock, overage_cap=overage_cap)
            if not reserved.ok or reserved.reservation_id is None:
                return _deny("exhausted", reserved.available)
            res = acc.reservations[reserved.reservation_id]
            monthly_drawn, pack_draws = res.monthly, list(res.packs)
            settled = self.commit(holder, reserved.reservation_id, record_meter=False, now=clock)
            if not settled.ok:
                return _deny("exhausted", acc.available_at(clock))
            overage, available = settled.overage, acc.available_at(clock)
            acc.read_block, acc.read_block_size = acc.next_read, reads_per_credit
        acc.read_count += 1
        acc.read_burst += 1
        acc.reads_in_block = 0 if (reads_per_credit > 0 and acc.reads_in_block + 1 >= reads_per_credit) else acc.reads_in_block + 1
        token, acc.next_read = acc.next_read, acc.next_read + 1
        acc.taken_reads[token] = _TakenRead(
            day, minute, overage, monthly_drawn, pack_draws, block_before, acc.reads_in_block,
            acc.read_block, block_succeeded=not acc.read_block,
            charge_token=token if block_before == 0 else 0, allowance_generation=acc.allowance_generation)
        return ReadResult(True, token=token, available=available, overage=overage,
                          read_count=acc.read_count, read_burst=acc.read_burst,
                          daily_cap=daily_cap, burst_limit=burst_limit)

    def release_read(self, holder: str, token: int) -> bool:
        acc, current = self._finalization(holder, token, read=True)
        taken = acc.taken_reads.pop(current, None) if acc else None
        if acc is None or taken is None:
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
        pending = next((r for r in acc.taken_reads.values() if r.block == taken.block), None)
        if pending is not None:
            if taken.monthly or taken.overage:
                pending.allowance_generation = taken.allowance_generation
            pending.monthly += taken.monthly
            pending.packs.extend(taken.packs)
            pending.overage += taken.overage
            pending.charge_token = taken.charge_token or pending.charge_token
            return True
        if acc.read_block == taken.block and (taken.monthly or taken.packs or taken.overage):
            acc.reads_in_block = 0
        if taken.allowance_generation == acc.allowance_generation:
            acc.monthly += taken.monthly
            acc.overage_used = max(0, acc.overage_used - taken.overage)
        self._return_packs(acc, list(taken.packs))
        return True

    def keep_read(self, holder: str, token: int) -> bool:
        acc, current = self._finalization(holder, token, read=True)
        taken = acc.taken_reads.pop(current, None) if acc else None
        if acc is None or taken is None:
            return False
        for pending in acc.taken_reads.values():
            if pending.block == taken.block:
                pending.block_succeeded = True
        if taken.overage and taken.charge_token and taken.charge_token != current:
            self.note_unreported(holder, taken.overage, "read")
        return True

    def note_unreported(self, holder: str, units: int, identifier: str,
                        customer_id: str = "", event_name: str = "") -> bool:
        amount = int(units)
        acc = self._meter_acc(holder) if amount >= 1 and str(identifier or "").strip() else None
        if acc is None:
            return False
        acc.overage_unreported += amount
        self.ack_uncertain(holder, identifier)
        return True

    def meter_identifier(self, holder: str, kind: str, counter: str | int) -> str:
        label, token = str(kind or "").strip(), str(counter).strip()
        acc = self._meter_acc(holder) if label and token != "" else None
        if acc is None:
            return ""
        alias = self.meter_aliases.get(holder)
        return f"{alias[1] if alias else _ensure_meter_id(acc)}:{label}:{token}"

    def open_backlog(self, holder: str) -> tuple[int, int, str]:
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

    def ack_backlog(self, holder: str, units: int, n: int, identifier: str = "") -> bool:
        acc = self._meter_acc(holder)
        if acc and identifier and identifier != acc.overage_backlog_id:
            return self.ack_uncertain(holder, identifier)
        if acc is None or acc.overage_backlog_open < 1 or (not identifier and int(n) != acc.overage_backlog_n):
            return False
        amount = min(int(units), acc.overage_backlog_open, acc.overage_unreported)
        if amount < 1:
            return False
        acc.overage_unreported -= amount
        acc.overage_backlog_open, acc.overage_backlog_n, acc.overage_backlog_id = 0, acc.overage_backlog_n + 1, ""
        return True

    def note_uncertain(self, holder: str, units: int, identifier: str,
                       created_at: int | None = None) -> bool:
        acc = self._meter_acc(holder) if int(units) >= 1 and str(identifier or "").strip() else None
        return False if acc is None else _append_uncertain(acc, str(identifier).strip(), int(units), created_at)

    def list_uncertain(self, holder: str) -> list[tuple[str, int, int]]:
        acc = self._meter_acc(holder)
        return [] if acc is None else list(acc.overage_uncertain)

    def ack_uncertain(self, holder: str, identifier: str) -> bool:
        acc = self._meter_acc(holder)
        if acc is None:
            return False
        kept = [r for r in acc.overage_uncertain if r[0] != str(identifier or "")]
        if len(kept) == len(acc.overage_uncertain):
            return False
        acc.overage_uncertain = kept
        return True

    def age_uncertain(self, holder: str, now: int = 0) -> list[tuple[str, int, int]]:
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
        rows = self.age_uncertain(holder, now)
        acc = self._meter_acc(holder)
        if acc is None:
            return []
        out = [(i, u, c, False) for i, u, c in rows[:UNCERTAIN_RETRIES_PER_REQUEST]]
        for _ in range(min(max(0, UNCERTAIN_RETRIES_PER_REQUEST - len(out)), len(acc.overage_pending))):
            ident, units, created_at = acc.overage_pending.pop(0)
            _append_uncertain(acc, ident, units, created_at)
            out.append((ident, units, created_at, True))
        return out

    def unreconcile_uncertain(self, holder: str, identifier: str) -> bool:
        acc = self._meter_acc(holder)
        if acc is None:
            return False
        ident = str(identifier or "")
        moved = sum(r[1] for r in acc.overage_uncertain if r[0] == ident)
        if moved < 1:
            return False
        acc.overage_uncertain = [r for r in acc.overage_uncertain if r[0] != ident]
        acc.overage_unreconciled += moved
        return True

    def seen(self, payment_id: str) -> bool:
        return payment_id in self.payments

    def prune_payments(self, retention_seconds: int = PAYMENT_RETENTION_SECONDS, now: int = 0) -> int:
        clock = int(now) if int(now) else _unix_now()
        clock_iso = _now_iso(datetime.fromtimestamp(clock, UTC))
        referenced: set[str] = set()
        legacy_monthly_holders: set[str] = set()
        for holder, acc in self.accounts.items():
            refs, protect_legacy = account_protected_payments(acc, clock_iso)
            referenced.update(refs)
            if protect_legacy:
                legacy_monthly_holders.add(holder)
        removed = []
        for pid, rec in self.payments.items():
            holder = self._funding_holder(str(rec.get("holder") or ""))
            if is_payment_prunable(
                pid, rec, clock=clock, retention_seconds=retention_seconds,
                referenced_grants=referenced,
                protect_legacy_monthly=holder in legacy_monthly_holders,
            ):
                removed.append(pid)
        for pid in removed:
            self.payments.pop(pid, None)
        return len(removed)

    def to_json(self) -> dict[str, Any]:
        return {"accounts": {k: v.to_json() for k, v in self.accounts.items()},
                "payments": self.payments, "meter_aliases": self.meter_aliases}

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> LedgerState:
        data = data or {}
        raw_accounts = data.get("accounts") or {}
        state = cls(
            {k: _Account.from_json(v) for k, v in raw_accounts.items() if isinstance(v, dict)},
            dict(data.get("payments") or {}),
            {str(h): (str(t), str(m)) for h, (t, m) in (data.get("meter_aliases") or {}).items()},
        )
        for name, raw in raw_accounts.items():
            if isinstance(raw, dict) and isinstance(raw.get("pending_reads"), dict):
                for row in raw["pending_reads"].values():
                    if isinstance(row, dict) and row.get("reservation_id") is not None:
                        state.release(name, int(row["reservation_id"]))
        return state


# ── Consolidated RPC dispatch table (MODEL-682) ──────────────────────────────

_RAISE = object()
_E = inspect.Parameter.empty


def _opt_int(v: Any) -> int: return int(v or 0)
def _opt_str(v: Any) -> str: return str(v or "")
def _json_enc(v: Any) -> str: return v if isinstance(v, str) else json.dumps(v)
def _json_dec(v: Any) -> Any: return json.loads(str(v))
def _none(_: Any) -> None: return None
def _pay_dec(v: Any) -> dict[str, Any] | None: return dict(_to_py(v)) if v else None


def _entitlement_dec(v: Any) -> dict[str, Any]:
    r = _to_py(v)
    return {"generation": int(r["generation"]), "entitled": bool(r["entitled"]),
            "canceled_at": int(r.get("canceled_at") or 0)}


def _backlog_dec(v: Any) -> tuple[int, int, str]:
    u, s, i = _to_py(v)
    return int(u), int(s), str(i or "")


@dataclass(frozen=True)
class RpcSpec:
    name: str
    coercers: tuple[Callable[[Any], Any], ...]
    decode: Callable[[Any], Any] = _none
    unbound: Any = _RAISE
    encoded_flag: bool = False
    mutates: bool = True
    scope: str = "account"
    params: tuple[tuple[str, Any], ...] = ()
    sig: inspect.Signature | None = None
    do_sig: inspect.Signature | None = None


_DO_DICT_RETURNS = frozenset({
    "CreditResult", "ReserveResult", "CommitResult", "ReadResult", "ReversalResult", "Balance",
})
_DO_LIST_RETURNS = frozenset({"open_backlog", "list_uncertain", "age_uncertain", "open_meter_events"})


def _do_param(name: str, p: inspect.Parameter) -> inspect.Parameter:
    if p.kind is inspect.Parameter.KEYWORD_ONLY:
        p = p.replace(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if name == "save_claim" and p.name in ("kind", "units", "tx"):
        return p.replace(default=inspect.Parameter.empty)
    if name in ("save_claim", "save_rotation") and p.name == "data":
        return p.replace(annotation="Any")
    if name == "note_uncertain" and p.name == "created_at":
        return p.replace(default=0, annotation="int")
    if name == "meter_identifier" and p.name == "counter":
        return p.replace(annotation="str")
    return p


def _spec(name: str, coercers: tuple[Callable[[Any], Any], ...],
          decode: Callable[[Any], Any] = _none, unbound: Any = _RAISE, *,
          encoded_flag: bool = False, mutates: bool = True, scope: str = "account") -> RpcSpec:
    src = inspect.signature(getattr(LedgerState, name))
    raw_params = [p for p in src.parameters.values() if p.name != "record_meter"][:len(coercers) + 1]
    sig = src.replace(parameters=raw_params)
    # Durable Object RPC accepts positional calls from Workers JS stubs and returns wire shapes.
    do_params = [_do_param(name, p) for p in raw_params]
    if encoded_flag:
        do_params.append(
            inspect.Parameter("encoded", inspect.Parameter.POSITIONAL_OR_KEYWORD,
                              default=False, annotation="bool")
        )
        do_ret: Any = "Any"
    elif name in _DO_LIST_RETURNS:
        do_ret = "list"
    elif src.return_annotation in _DO_DICT_RETURNS:
        do_ret = "dict[str, Any]"
    else:
        do_ret = src.return_annotation
    do_sig = src.replace(parameters=do_params, return_annotation=do_ret)
    params = tuple((p.name, p.default) for p in raw_params[1:])
    return RpcSpec(name, coercers, decode, unbound, encoded_flag, mutates, scope, params, sig, do_sig)


RPC_SPECS: tuple[RpcSpec, ...] = (
    _spec("claim_state", (str,), _json_dec, encoded_flag=True, mutates=False, scope="payment"),
    _spec("save_claim", (str, _json_enc, str, int, str), scope="payment"),
    _spec("finish_claim", (str,), scope="payment"),
    _spec("drop_claim_nonce", (str,), scope="payment"),
    _spec("note_claim_shown", (str, str), scope="note_claim_shown"),
    _spec("end_redelivery", (str,)),
    _spec("begin_claim_reissue", (str, str, _opt_str), str, scope="payment"),
    _spec("reissue_claim", (str, str, _opt_str), bool, scope="reissue_claim"),
    _spec("clear_claim_void", (str,), scope="payment"),
    _spec("begin_rotation_reissue", (str, str, _opt_str), str),
    _spec("reissue_rotation", (str, str, str, _opt_str), bool, scope="reissue_rotation"),
    _spec("clear_rotation_void", (str,)),
    _spec("rotation_state", (str,), _json_dec, encoded_flag=True, mutates=False),
    _spec("save_rotation", (str, _json_enc)),
    _spec("fund_claim", (str, str, str, int, _opt_str, _opt_str, _opt_str), CreditResult.from_json, scope="fund_claim"),
    _spec("credit", (str, str, int, str, _opt_str, lambda v: str(v or "x402")), CreditResult.from_json, scope="credit"),
    _spec("spend_paid", (str, str, int, str, _opt_str), CreditResult.from_json, scope="credit"),
    _spec("set_monthly", (str, int, str, _opt_str, _opt_str, _opt_int, _opt_int, _opt_str), CreditResult.from_json, scope="set_monthly"),
    _spec("clear_monthly", (str, _opt_int, _opt_int, _opt_str), CreditResult.from_json),
    _spec("invoice_watermark", (str,), int, mutates=False),
    _spec("entitlement_view", (str,), _entitlement_dec, mutates=False),
    _spec("note_key_binding", (str, str)),
    _spec("key_binding", (str,), _opt_str, mutates=False),
    _spec("transfer", (str, str), bool, scope="transfer"),
    _spec("reserve", (str, int, _opt_str, _opt_int), ReserveResult.from_json),
    _spec("commit", (str, int), CommitResult.from_json),
    _spec("release", (str, int), bool, scope="release"),
    _spec("settlement", (str, int), str, mutates=False),
    _spec("take_read", (str, int, int, int, _opt_str, _opt_int), ReadResult.from_json),
    _spec("release_read", (str, int), bool, scope="release_read"),
    _spec("keep_read", (str, int), bool),
    _spec("has_read_funding", (str, _opt_str), bool, False, mutates=False),
    _spec("balance", (str, _opt_str), Balance.from_json, lambda h, *a, **k: Balance(h, 0, 0), mutates=False, scope="balance"),
    _spec("meter_identifier", (str, str, str), _opt_str),
    _spec("note_unreported", (str, int, str, _opt_str, _opt_str), bool),
    _spec("open_backlog", (str,), _backlog_dec, lambda *a, **k: (0, 0, "")),
    _spec("ack_backlog", (str, int, int, _opt_str), bool, False),
    _spec("note_uncertain", (str, int, str, _opt_int), bool),
    _spec("list_uncertain", (str,), _uncertain_wire, lambda *a, **k: [], mutates=False),
    _spec("ack_uncertain", (str, str), bool, False),
    _spec("age_uncertain", (str, _opt_int), _uncertain_wire, lambda *a, **k: []),
    _spec("open_meter_events", (str, _opt_int), _meter_events_wire, lambda *a, **k: []),
    _spec("unreconcile_uncertain", (str, str), bool, False),
    _spec("seen", (str,), bool, False, mutates=False, scope="payment"),
    _spec("expect", (str, int, str, lambda v: str(v or "pack")), CreditResult.from_json, scope="payment"),
    _spec("payment", (str,), _pay_dec, None, mutates=False, scope="payment"),
    _spec("refund", (str, int, int, bool, _opt_str), ReversalResult.from_json, scope="reversal"),
    _spec("hold", (str, str, _opt_str), ReversalResult.from_json, scope="reversal"),
    _spec("end_hold", (str, str, bool, _opt_str), ReversalResult.from_json, scope="reversal"),
    _spec("prune_payments", (int, _opt_int), int, scope="prune"),
)


def bind_rpc_args(spec: RpcSpec, args: tuple[Any, ...], kwargs: dict[str, Any],
                  *, for_do: bool = False) -> tuple[list[Any], bool]:
    """Bind args against `spec.sig` (or `spec.do_sig`), raising exact `TypeError` on mismatch."""
    sig = spec.do_sig if for_do else spec.sig
    assert sig is not None
    bound = sig.bind(None, *args, **kwargs)
    bound.apply_defaults()
    vals = list(bound.arguments.values())[1:]
    encoded = bool(vals.pop()) if (for_do and spec.encoded_flag) else False
    return vals, encoded


class Ledger(Protocol):
    """Typed protocol satisfied by MemoryLedger, UnboundLedger, and DurableLedger."""

    async def key_state(self, fingerprint: str) -> dict[str, Any] | None: ...
    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None: ...
    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool: ...
    async def retire_key_state(self, fingerprint: str, reason: str) -> None: ...
    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None: ...
    async def consume_rate_limit(
        self,
        identifier: str,
        day_bucket: str,
        minute_bucket: str,
        daily_limit: int | None,
        burst_limit: int | None,
        now_iso: str,
    ) -> dict[str, Any]: ...
    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime, policy: Any) -> Any: ...
    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime, policy: Any, retry_token: str = "") -> Any: ...
    async def credit(self, holder: str, payment_id: str, units: int, tx: str, expires_at: str = "", source: str = "x402") -> CreditResult: ...
    async def spend_paid(self, holder: str, payment_id: str, units: int, tx: str, expires_at: str = "") -> CreditResult: ...
    async def set_monthly(self, holder: str, units: int, invoice_id: str, plan: str = "", customer_id: str = "", period_end: int = 0, period_start: int = 0, subscription_id: str = "") -> CreditResult: ...
    async def clear_monthly(self, holder: str, period_end: int = 0, watermark: int = 0, subscription_id: str = "") -> CreditResult: ...
    async def reserve(self, holder: str, units: int = 1, now: str = "", overage_cap: int = 0) -> ReserveResult: ...
    async def commit(self, holder: str, reservation_id: int) -> CommitResult: ...
    async def release(self, holder: str, reservation_id: int) -> bool: ...
    async def settlement(self, holder: str, reservation_id: int) -> str: ...
    async def balance(self, holder: str, now: str = "") -> Balance: ...
    async def transfer(self, src: str, dst: str) -> bool: ...
    async def prune_payments(self, retention_seconds: int = PAYMENT_RETENTION_SECONDS, now: int = 0) -> int: ...


class MemoryLedger:
    """In-process stand-in. One lock, the same serial semantics as the Durable Object."""

    def __init__(self, state: LedgerState | None = None, *,
                 reservation_ttl_seconds: int = RESERVATION_TTL_SECONDS) -> None:
        self.state = state or LedgerState(reservation_ttl_seconds=reservation_ttl_seconds)
        self._lock, self._billing_lock = asyncio.Lock(), asyncio.Lock()
        self.key_states: dict[str, dict[str, Any]] = {}
        self._rate_limits: dict[str, tuple[int, str]] = {}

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

    async def consume_rate_limit(
        self,
        identifier: str,
        day_bucket: str,
        minute_bucket: str,
        daily_limit: int | None,
        burst_limit: int | None,
        now_iso: str,
    ) -> dict[str, Any]:
        async with self._lock:
            outcome, _ = credits_ratelimit.consume_in_map(
                self._rate_limits,
                str(identifier),
                str(day_bucket),
                str(minute_bucket),
                daily_limit,
                burst_limit,
                str(now_iso),
            )
            return outcome

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime, policy: Any) -> Any:
        from access_billing import _consume_claim_serialized

        async with self._billing_lock:
            return await _consume_claim_serialized(kv, session_id, now=now, policy=policy, ledger=self)

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any:
        from access_billing import _rotate_serialized

        async with self._billing_lock:
            return await _rotate_serialized(kv, current_key, now=now, policy=policy, ledger=self, retry_token=retry_token)


class UnboundLedger:
    """No Durable Object on this deployment. Reads as empty; writes refuse."""


class DurableLedger:
    """RPC adapter over the `CREDITS` Durable Object binding."""

    def __init__(self, namespace: Any) -> None:
        self._stub = namespace.get(namespace.idFromName("ledger"))

    async def _call(self, name: str, *args: Any) -> Any:
        return await getattr(self._stub, name)(*args)

    async def key_state(self, fingerprint: str) -> dict[str, Any] | None:
        return json.loads(str(await self._call("key_state", fingerprint, True)))

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None:
        await self._call("save_key_state", fingerprint, json.dumps(record))

    async def create_key_state(self, fingerprint: str, record: dict[str, Any]) -> bool:
        return bool(await self._call("create_key_state", fingerprint, json.dumps(record)))

    async def retire_key_state(self, fingerprint: str, reason: str) -> None:
        await self._call("retire_key_state", fingerprint, reason)

    async def set_key_tier(self, fingerprint: str, tier: str) -> dict[str, Any] | None:
        return json.loads(str(await self._call("set_key_tier", fingerprint, tier, True)))

    async def consume_rate_limit(
        self,
        identifier: str,
        day_bucket: str,
        minute_bucket: str,
        daily_limit: int | None,
        burst_limit: int | None,
        now_iso: str,
    ) -> dict[str, Any]:
        raw = await self._call(
            "consume_rate_limit",
            str(identifier),
            str(day_bucket),
            str(minute_bucket),
            -1 if daily_limit is None else int(daily_limit),
            -1 if burst_limit is None else int(burst_limit),
            str(now_iso),
            True,
        )
        return json.loads(raw) if isinstance(raw, str) else dict(_to_py(raw))

    async def claim_purchase(self, kv: Any, session_id: str, *, now: datetime, policy: Any) -> Any:
        from access_billing import ClaimResult, SubscriptionRecord

        data = json.loads(str(await self._call("claim_purchase", session_id, _now_iso(now))))
        if data is None:
            return None
        return ClaimResult(record=SubscriptionRecord.from_json(json.dumps(data.pop("record"))), **data)

    async def rotate_key(self, kv: Any, current_key: str, *, now: datetime,
                         policy: Any, retry_token: str = "") -> Any:
        from access_keys import KeyRecord

        args = (current_key, _now_iso(now), retry_token) if retry_token else (current_key, _now_iso(now))
        data = json.loads(str(await self._call("rotate_key", *args)))
        return None if data is None else (data[0], KeyRecord.from_json(json.dumps(data[1])))


def _bind_adapter_methods() -> None:
    for special in (
        "key_state", "save_key_state", "create_key_state", "retire_key_state",
        "set_key_tier", "consume_rate_limit", "claim_purchase", "rotate_key",
    ):
        sig = inspect.signature(getattr(MemoryLedger, special))

        def _mk_unb_special(name: str, method_sig: inspect.Signature):
            async def fn(self: UnboundLedger, *a: Any, **k: Any) -> Any:
                method_sig.bind(self, *a, **k)
                raise StoreNotConfigured("CREDITS Durable Object is not bound")
            fn.__name__ = name
            fn.__signature__ = method_sig  # type: ignore[attr-defined]
            return fn

        setattr(UnboundLedger, special, _mk_unb_special(special, sig))

    for spec in RPC_SPECS:
        assert spec.sig is not None

        def _mk_mem(s: RpcSpec):
            async def fn(self: MemoryLedger, *a: Any, **k: Any) -> Any:
                b, _ = bind_rpc_args(s, a, k)
                async with self._lock:
                    target = getattr(self.state, s.name)
                    return target(b[0], b[1], kind=b[2], units=b[3], tx=b[4]) if s.name == "save_claim" else target(*b)
            fn.__name__ = s.name
            fn.__signature__ = s.sig  # type: ignore[attr-defined]
            return fn

        def _mk_unb(s: RpcSpec):
            async def fn(self: UnboundLedger, *a: Any, **k: Any) -> Any:
                b, _ = bind_rpc_args(s, a, k)
                if s.unbound is _RAISE:
                    raise StoreNotConfigured("CREDITS Durable Object is not bound")
                return s.unbound(*b) if callable(s.unbound) else s.unbound
            fn.__name__ = s.name
            fn.__signature__ = s.sig  # type: ignore[attr-defined]
            return fn

        def _mk_dur(s: RpcSpec):
            async def fn(self: DurableLedger, *a: Any, **k: Any) -> Any:
                b, _ = bind_rpc_args(s, a, k)
                wire = [c(v) for c, v in zip(s.coercers, b)]
                if s.encoded_flag:
                    wire.append(True)
                return s.decode(await self._call(s.name, *wire))
            fn.__name__ = s.name
            fn.__signature__ = s.sig  # type: ignore[attr-defined]
            return fn

        setattr(MemoryLedger, spec.name, _mk_mem(spec))
        setattr(UnboundLedger, spec.name, _mk_unb(spec))
        setattr(DurableLedger, spec.name, _mk_dur(spec))


_bind_adapter_methods()


def ledger_from_env(env: Any) -> Ledger:
    binding = getattr(env, "CREDITS", None)
    if binding is None:
        return UnboundLedger()
    return binding if isinstance(binding, MemoryLedger) else DurableLedger(binding)
