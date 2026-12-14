"""Pure data models and wire codecs for the prepaid credit ledger."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Any

LEGACY_EXPIRY = "9999-12-31T00:00:00Z"
UNCERTAIN_METER_CAP = 20
PENDING_METER_CAP = 20
UNCERTAIN_RETRIES_PER_REQUEST = 3
UNCERTAIN_MAX_AGE_SECONDS = 20 * 60 * 60
SETTLED_TTL_SECONDS = 5 * 60
SETTLED_CAP = 128
REDELIVERY_SECONDS = 15 * 60
# MODEL-682: default TTL before a stale credit reservation is automatically reaped.
RESERVATION_TTL_SECONDS = 5 * 60
# MODEL-622: default retention window before settled payments are eligible for pruning.
PAYMENT_RETENTION_SECONDS = 180 * 24 * 60 * 60


class StoreNotConfigured(RuntimeError):
    """No Durable Object binding. Parallel to access_kv.StoreNotConfigured."""


def _now_iso(moment: datetime | None = None) -> str:
    clock = moment or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    return clock.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _elapsed(since: str, now: datetime) -> float:
    """Seconds from an ISO time to `now`. Unreadable times count as long past."""
    try:
        start = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    return ((now if now.tzinfo else now.replace(tzinfo=UTC)) - start).total_seconds()


def _expired(expires_at: str, now: str) -> bool:
    return (expires_at or "") <= now


def _to_py(value: Any) -> Any:
    to_py = getattr(value, "to_py", None)
    return to_py() if callable(to_py) else value


def _settled_key(holder: str, token: int) -> str:
    return f"{holder}|{int(token)}"


def _prune_window(records: dict[str, int], now: int) -> dict[str, int]:
    fresh = [(k, at) for k, at in records.items() if now - int(at) <= SETTLED_TTL_SECONDS]
    return dict(fresh[-SETTLED_CAP:])


def _int_map_from_json(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, val in raw.items():
        try:
            out[str(key)] = int(val)
        except (TypeError, ValueError):
            continue
    return out


def _uncertain_wire(data: Any) -> list[tuple[str, int, int]]:
    return [(str(i), int(u), int(c)) for i, u, c in (_to_py(data) or [])]


def _meter_events_wire(data: Any) -> list[tuple[str, int, int, bool]]:
    return [(str(i), int(u), int(c), bool(f)) for i, u, c, f in (_to_py(data) or [])]


def _pack_draws_from_json(raw: Any) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for row in raw or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            out.append((str(row[0]), int(row[1])))
        elif isinstance(row, dict):
            out.append((str(row.get("grant_id") or ""), int(row.get("units") or 0)))
    return out


class _WireModel:
    _nullable_ints: frozenset[str] = frozenset()

    def to_json(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}  # type: ignore[arg-type]

    @classmethod
    def from_json(cls, data: Any) -> Any:
        raw = dict(_to_py(data))
        kw: dict[str, Any] = {}
        for f in fields(cls):  # type: ignore[arg-type]
            val = raw.get(f.name)
            if f.name in cls._nullable_ints:
                kw[f.name] = None if val is None else int(val)
            elif isinstance(f.default, bool) or f.type == "bool":
                kw[f.name] = bool(val)
            elif isinstance(f.default, int) or f.type == "int":
                kw[f.name] = int(val or 0)
            else:
                kw[f.name] = str(val or "")
        return cls(**kw)


@dataclass(frozen=True)
class CreditResult(_WireModel):
    credited: bool
    reason: str = ""
    units: int = 0


@dataclass(frozen=True)
class ReserveResult(_WireModel):
    _nullable_ints = frozenset({"reservation_id"})
    ok: bool
    reservation_id: int | None = None
    available: int = 0
    reserved: int = 0


@dataclass(frozen=True)
class CommitResult(_WireModel):
    """A settled reservation. `overage` is units past the prepaid balance."""

    ok: bool
    overage: int = 0

    def __bool__(self) -> bool:
        return self.ok

    @classmethod
    def from_json(cls, data: Any) -> CommitResult:
        raw = _to_py(data)
        if isinstance(raw, dict):
            return cls(bool(raw.get("ok")), int(raw.get("overage") or 0))
        return cls(bool(raw), 0)


@dataclass(frozen=True)
class ReadResult(_WireModel):
    """One metadata-read attempt. A refusal is not counted and not charged."""

    _nullable_ints = frozenset({"token"})
    ok: bool
    reason: str = ""
    token: int | None = None
    available: int = 0
    read_count: int = 0
    read_burst: int = 0
    daily_cap: int = 0
    burst_limit: int = 0
    overage: int = 0


@dataclass(frozen=True)
class ReversalResult(_WireModel):
    """What a refund or a dispute did to one pack's credits (MODEL-106)."""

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


def refunded_share(purchased: int, amount: int, amount_refunded: int, full: bool) -> int:
    """Credits a refund of `amount_refunded` out of `amount` takes back (rounded up)."""
    if full or amount <= 0:
        return purchased
    return max(0, min(purchased, -(-purchased * max(0, amount_refunded) // amount)))


def _grantable(rec: dict[str, Any]) -> int:
    return max(
        0,
        int(rec.get("units") or 0) - int(rec.get("refunded") or 0) - int(rec.get("forfeited") or 0),
    )


def unclaimed_units(rec: dict[str, Any] | None) -> int | None:
    return _grantable(rec) if rec and rec.get("pending") else None


@dataclass(frozen=True)
class PackGrantView(_WireModel):
    grant_id: str
    remaining: int
    expires_at: str
    source: str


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
            **{f.name: getattr(self, f.name) for f in fields(self)},
            "total": self.total,
            "grants": [g.to_json() for g in self.grants],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Balance:
        raw = dict(_to_py(data))
        grants = tuple(
            PackGrantView.from_json(r) for r in (raw.get("grants") or []) if isinstance(r, dict)
        )
        return cls(
            str(raw.get("holder") or ""),
            int(raw.get("available") or 0),
            int(raw.get("reserved") or 0),
            int(raw.get("monthly") or 0),
            int(raw.get("packs") or 0),
            grants,
            str(raw.get("plan") or ""),
            int(raw.get("overage_used") or 0),
            str(raw.get("stripe_customer_id") or ""),
            int(raw.get("overage_unreported") or 0),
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
        d: dict[str, Any] = {
            "grant_id": self.grant_id,
            "remaining": self.remaining,
            "expires_at": self.expires_at,
            "source": self.source,
        }
        if self.held or self.hold_id:
            d["held"], d["hold_id"] = self.held, self.hold_id
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> _PackGrant:
        return cls(
            str(d.get("grant_id") or ""),
            int(d.get("remaining") or 0),
            str(d.get("expires_at") or LEGACY_EXPIRY),
            str(d.get("source") or "pack"),
            int(d.get("held") or 0),
            str(d.get("hold_id") or ""),
        )


@dataclass
class _Reservation:
    units: int
    monthly: int = 0
    packs: list[tuple[str, int]] = field(default_factory=list)
    overage: int = 0
    origin: tuple[str, int] | None = None
    allowance_generation: int = 0
    created_at: int = 0
    ttl_seconds: int = 0
    explicit_clock: bool = False

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "units": self.units,
            "monthly": self.monthly,
            "packs": [[g, a] for g, a in self.packs],
            "overage": self.overage,
            "origin": self.origin,
            "allowance_generation": self.allowance_generation,
        }
        if self.created_at:
            body["created_at"] = self.created_at
        if self.ttl_seconds:
            body["ttl_seconds"] = self.ttl_seconds
        if self.explicit_clock:
            body["explicit_clock"] = True
        return body

    @classmethod
    def from_json(cls, d: Any) -> _Reservation:
        if isinstance(d, int):
            return cls(units=int(d), packs=[("legacy", int(d))])
        if not isinstance(d, dict):
            return cls(units=0)
        return cls(
            int(d.get("units") or 0),
            int(d.get("monthly") or 0),
            _pack_draws_from_json(d.get("packs")),
            int(d.get("overage") or 0),
            tuple(d["origin"]) if d.get("origin") else None,
            int(d.get("allowance_generation") or 0),
            int(d.get("created_at") or 0),
            int(d.get("ttl_seconds") or 0),
            bool(d.get("explicit_clock", False)),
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
            **{f.name: getattr(self, f.name) for f in fields(self)},
            "packs": [[g, a] for g, a in self.packs],
        }

    @classmethod
    def from_json(cls, d: Any) -> _TakenRead:
        if not isinstance(d, dict):
            return cls()
        return cls(
            str(d.get("day") or ""),
            str(d.get("minute") or ""),
            int(d.get("overage") or 0),
            int(d.get("monthly") or 0),
            _pack_draws_from_json(d.get("packs")),
            int(d.get("block_before") or 0),
            int(d.get("block_after") or 0),
            int(d.get("block") or 0),
            bool(d.get("block_succeeded", not d.get("block"))),
            int(d.get("charge_token") or 0),
            tuple(d["origin"]) if d.get("origin") else None,
            int(d.get("allowance_generation") or 0),
        )


def key_state_name(fingerprint: str) -> str:
    """Validated name of a key's authoritative row: the 64-hex SHA-256."""
    value = str(fingerprint)
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("key state needs a full lowercase SHA-256 fingerprint")
    return value


def retired_key_state(row: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    return {**(row or {}), "active": False, "retired_by": reason}


def tiered_key_state(row: dict[str, Any] | None, tier: str) -> dict[str, Any] | None:
    return {**row, "tier": str(tier)} if row else None


def holder_from_fingerprint(fingerprint_hex: str) -> str:
    return "key:" + fingerprint_hex
