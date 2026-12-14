"""MODEL-622 & MODEL-682: normalized SQLite/KV storage, legacy migration,
settled payment pruning, reservation TTL expiry, and consolidated RPC dispatch.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
for path in (str(REPO_ROOT), str(WORKER_SRC)):
    if path not in sys.path:
        sys.path.insert(0, path)

import credits  # noqa: E402
import credits_do  # noqa: E402
from tests.test_credits_do import JsObjectProxy  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


class _RealSqlite:
    """Real sqlite3-backed DO SqlStorage matching Cloudflare's `.toArray()` / `.one()`."""

    def __init__(self, path: str = ":memory:", *, wrap_js: bool = False) -> None:
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.wrap_js = wrap_js
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    def exec(self, query: str, *params: Any):
        self.queries.append((query, params))
        cur = self.conn.execute(query, params)
        rows = [
            JsObjectProxy(dict(r)) if self.wrap_js else dict(r)
            for r in cur.fetchall()
        ]

        class _Cursor:
            def toArray(self):  # noqa: N802 - Cloudflare Workers API
                return list(rows)

            def one(self):
                if len(rows) != 1:
                    raise RuntimeError(f"Expected 1 row, got {len(rows)}")
                return rows[0]

            def __iter__(self):
                return iter(rows)

        return _Cursor()


class _SqliteCtx:
    def __init__(self, sql: _RealSqlite) -> None:
        self.storage = SimpleNamespace(
            sql=sql,
            transactionSync=lambda fn: fn(),
        )
        self._gate = asyncio.Lock()

    async def blockConcurrencyWhile(self, cb):  # noqa: N802
        async with self._gate:
            return await cb()


class _AsyncKVStorage:
    """KV-only DO storage (no `.sql`) exercising the per-key KV fallback."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def put(self, key: str, value: Any) -> None:
        self.data[key] = value

    async def delete(self, key: str) -> bool:
        return self.data.pop(key, None) is not None

    async def list(self, *, prefix: str = "") -> dict[str, Any]:
        return {k: v for k, v in self.data.items() if k.startswith(prefix)}


class _KVCtx:
    def __init__(self, storage: _AsyncKVStorage | None = None) -> None:
        self.storage = storage or _AsyncKVStorage()
        self._gate = asyncio.Lock()

    async def blockConcurrencyWhile(self, cb):  # noqa: N802
        async with self._gate:
            return await cb()


def _durable(obj: credits_do.CreditsObject) -> credits.DurableLedger:
    ns = SimpleNamespace(idFromName=lambda name: name, get=lambda _id: obj)
    return credits.DurableLedger(ns)


# ── MODEL-622: Normalized SQLite per-entity storage & O(1) point operations ──


@pytest.mark.parametrize("wrap_js", [False, True], ids=["dict-rows", "jsproxy-rows"])
def test_sqlite_normalizes_entities_and_avoids_whole_ledger_rewrites(wrap_js):
    sql = _RealSqlite(wrap_js=wrap_js)
    obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
    ledger = _durable(obj)

    # Populate 30 independent accounts and 30 payments.
    for i in range(30):
        h = f"key:acct-{i:02d}"
        assert _run(ledger.credit(h, f"pay-{i:02d}", 100, f"tx-{i:02d}", source="pack")).credited

    # Verify normalized tables are populated and NO whole-ledger `state` blob exists.
    assert sql.conn.execute("SELECT COUNT(*) FROM ledger_accounts").fetchone()[0] == 30
    assert sql.conn.execute("SELECT COUNT(*) FROM ledger_payments").fetchone()[0] == 30
    assert sql.conn.execute("SELECT v FROM kv WHERE k = 'state'").fetchone() is None

    # Mutate ONE account and verify zero scans/writes of unrelated accounts or payments.
    sql.queries.clear()
    res = _run(ledger.reserve("key:acct-07", 4))
    assert res.ok and res.reservation_id is not None
    assert _run(ledger.commit("key:acct-07", res.reservation_id)).ok

    touched_holders = {
        params[0]
        for query, params in sql.queries
        if "ledger_accounts" in query and params
    }
    assert touched_holders == {"key:acct-07"}
    assert not any("SELECT * FROM ledger_accounts" in q for q, _ in sql.queries)

    # Unrelated accounts are untouched and intact across DO restart.
    restarted = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    assert _run(restarted.balance("key:acct-07")).available == 96
    assert _run(restarted.balance("key:acct-00")).available == 100
    assert _run(restarted.balance("key:acct-29")).available == 100


def test_sqlite_raw_fetchall_cursor_uses_normalized_tables():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    raw_sql = SimpleNamespace(exec=lambda q, *p: conn.execute(q, p))
    obj = credits_do.CreditsObject(SimpleNamespace(storage=SimpleNamespace(sql=raw_sql)), env=None)
    ledger = _durable(obj)

    assert _run(ledger.set_monthly("key:raw", 50, "in_raw", "Solo")).credited
    assert _run(ledger.balance("key:raw")).monthly == 50
    assert conn.execute("SELECT COUNT(*) FROM ledger_accounts").fetchone()[0] == 1


@pytest.mark.parametrize("legacy_key", ["state", "ledger"])
def test_sqlite_one_time_migration_from_legacy_blob_is_lossless_and_idempotent(legacy_key):
    sql = _RealSqlite()
    sql.conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")

    # Build a rich legacy whole-ledger blob with balances, active reservation, alias,
    # key state row, and unrelated rows (`move`, `leases`).
    legacy = credits.LedgerState()
    assert legacy.set_monthly("key:alice", 25, "in_alice", "Solo", "cus_a").credited
    assert legacy.credit("key:alice", "pack_a", 15, "pi_a", source="pack").credited
    held = legacy.reserve("key:alice", 7)
    assert held.ok and held.reservation_id is not None
    assert legacy.credit("key:old", "pack_old", 10, "pi_old", source="pack").credited
    assert legacy.transfer("key:old", "key:new")

    fp = "a" * 64
    key_record = {"active": True, "tier": "paid", "owner": "alice"}
    sql.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", (legacy_key, json.dumps(legacy.to_json())))
    sql.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", (f"keystate:{fp}", json.dumps(key_record)))
    sql.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("move", '{"role":"live"}'))
    sql.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("leases", '{"l":1}'))

    # First DO boot migrates once cleanly.
    obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
    ledger = _durable(obj)

    bal_alice = _run(ledger.balance("key:alice"))
    assert bal_alice.monthly == 18
    assert bal_alice.packs == 15
    assert bal_alice.available == 33
    assert bal_alice.reserved == 7
    assert _run(ledger.settlement("key:alice", held.reservation_id)) == "open"
    assert _run(ledger.balance("key:new")).packs == 10
    assert _run(ledger.balance("key:old")).available == 0
    assert _run(ledger.key_state(fp)) == key_record

    # Legacy blob is deleted after schema_version=2, while keystate and unrelated kv rows stay.
    assert sql.conn.execute("SELECT v FROM kv WHERE k = ?", (legacy_key,)).fetchone() is None
    assert sql.conn.execute("SELECT v FROM kv WHERE k = 'move'").fetchone()["v"] == '{"role":"live"}'
    assert sql.conn.execute("SELECT v FROM kv WHERE k = 'leases'").fetchone()["v"] == '{"l":1}'
    assert sql.conn.execute("SELECT v FROM ledger_meta WHERE k = 'schema_version'").fetchone()["v"] == "2"

    # Commit the migrated reservation, verify no double-counting, and verify refund via rotated tx.
    assert _run(ledger.commit("key:alice", held.reservation_id)).ok
    assert _run(ledger.balance("key:alice")).reserved == 0
    assert _run(ledger.balance("key:alice")).available == 33
    rev = _run(ledger.refund("pi_old", 1000, 1000, True))
    assert rev.found and rev.removed == 10
    assert _run(ledger.balance("key:new")).packs == 0

    # Simulate a crash that happened AFTER schema_version='2' but BEFORE legacy blob deletion:
    # re-inserting the legacy blob must NOT re-migrate or double-count on restart!
    sql.conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (legacy_key, json.dumps(legacy.to_json())))
    restarted = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    assert _run(restarted.balance("key:alice")).available == 33
    assert _run(restarted.balance("key:alice")).reserved == 0
    assert _run(restarted.balance("key:new")).packs == 0
    assert _run(restarted.key_state(fp)) == key_record


def test_sqlite_migration_crash_before_schema_marker_is_idempotent():
    sql = _RealSqlite()
    sql.conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
    legacy = credits.LedgerState()
    assert legacy.credit("key:crash", "pack_c", 20, "pi_c", source="pack").credited
    sql.conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("state", json.dumps(legacy.to_json())))

    # Simulate partial write: account already inserted, but schema_version marker NOT yet written.
    sql.conn.execute(
        "CREATE TABLE ledger_accounts (holder TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at INTEGER NOT NULL)"
    )
    sql.conn.execute(
        "INSERT INTO ledger_accounts VALUES (?, ?, ?)",
        ("key:crash", json.dumps(legacy.accounts["key:crash"].to_json()), 1),
    )

    obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
    ledger = _durable(obj)
    # Re-running migration overwrites by PRIMARY KEY — never doubles balance!
    assert _run(ledger.balance("key:crash")).packs == 20
    assert not _run(ledger.credit("key:crash", "pack_c", 20, "pi_c", source="pack")).credited


def test_kv_async_fallback_migration_and_operations():
    kv = _AsyncKVStorage()
    legacy = credits.LedgerState()
    assert legacy.credit("key:kvuser", "pack_kv", 12, "pi_kv", source="pack").credited
    kv.data["ledger"] = json.dumps(legacy.to_json())
    fp = "b" * 64
    kv.data[f"keystate:{fp}"] = json.dumps({"active": True, "tier": "free"})

    obj = credits_do.CreditsObject(_KVCtx(kv), env=None)
    ledger = _durable(obj)

    assert _run(ledger.balance("key:kvuser")).packs == 12
    assert "ledger" not in kv.data
    assert "acct:key:kvuser" in kv.data
    assert "pay:pack_kv" in kv.data
    assert _run(ledger.key_state(fp))["active"] is True

    res = _run(ledger.reserve("key:kvuser", 5))
    assert res.ok and res.reservation_id is not None
    assert _run(ledger.commit("key:kvuser", res.reservation_id)).ok
    assert _run(ledger.balance("key:kvuser")).packs == 7
    rev = _run(ledger.refund("pi_kv", 1200, 1200, True))
    assert rev.found and rev.removed == 7 and rev.already_spent == 5


# ── MODEL-622: Pruning settled payments past retention window ────────────────


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_async"])
def test_prune_payments_removes_only_old_settled_payments_and_preserves_live_state(backend, monkeypatch):
    t0 = 1_700_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    if backend == "memory":
        ledger: Any = credits.MemoryLedger()
    elif backend == "sqlite":
        ledger = _durable(credits_do.CreditsObject(_SqliteCtx(_RealSqlite()), env=None))
    else:
        ledger = _durable(credits_do.CreditsObject(_KVCtx(), env=None))

    fp = "c" * 64
    _run(ledger.save_key_state(fp, {"active": True, "tier": "paid"}))

    # 1. Old settled monthly invoice (prunable once > retention).
    assert _run(ledger.set_monthly("key:u1", 10, "in_old", "Solo")).credited
    # 2. Old pack payment whose credits were fully spent (prunable once > retention).
    assert _run(ledger.credit("key:u1", "pack_spent", 5, "pi_spent", source="pack")).credited
    r = _run(ledger.reserve("key:u1", 15))
    assert r.ok and _run(ledger.commit("key:u1", r.reservation_id)).ok
    # 3. Old pack payment STILL carrying active unexpired balance (MUST NOT prune).
    assert _run(ledger.credit("key:u2", "pack_live", 20, "pi_live", source="pack")).credited
    # 4. Old pack payment referenced by an OPEN reservation (MUST NOT prune).
    assert _run(ledger.credit("key:u3", "pack_res", 4, "pi_res", source="pack")).credited
    open_r = _run(ledger.reserve("key:u3", 4))
    assert open_r.ok
    # 5. Old pending (unclaimed) pack payment (MUST NOT prune).
    assert _run(ledger.expect("pack_pending", 10, "pi_pending")).credited
    # 6. Old pack payment with open dispute hold (MUST NOT prune).
    assert _run(ledger.credit("key:u4", "pack_held", 8, "pi_held", source="pack")).credited
    assert _run(ledger.hold("pi_held", "dp_1")).held == 8

    # Advance 200 days (> default 180-day retention).
    t_future = t0 + 200 * 24 * 60 * 60
    # 7. Recent settled invoice at t_future - 10 days (MUST NOT prune).
    clock[0] = t_future - 10 * 24 * 60 * 60
    assert _run(ledger.set_monthly("key:u1", 12, "in_recent", "Solo")).credited

    clock[0] = t_future
    pruned = _run(ledger.prune_payments(credits.PAYMENT_RETENTION_SECONDS, t_future))
    assert pruned == 2  # only `in_old` and `pack_spent`

    assert _run(ledger.seen("in_old")) is False
    assert _run(ledger.seen("pack_spent")) is False
    # All protected records survive!
    assert _run(ledger.seen("pack_live")) is True
    assert _run(ledger.seen("pack_res")) is True
    assert _run(ledger.seen("pack_pending")) is True
    assert _run(ledger.seen("pack_held")) is True
    assert _run(ledger.seen("in_recent")) is True
    # Accounts, active balances, open reservations, and key states are untouched.
    assert _run(ledger.balance("key:u1")).monthly == 12
    assert _run(ledger.balance("key:u2")).packs == 20
    assert _run(ledger.key_state(fp))["active"] is True


# ── MODEL-682: Automatic reservation TTL expiry ──────────────────────────────


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_async"])
def test_stale_reservations_expire_automatically_and_fail_closed(backend, monkeypatch):
    t0 = 1_750_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    if backend == "memory":
        ledger: Any = credits.MemoryLedger(reservation_ttl_seconds=300)
        sql = None
    elif backend == "sqlite":
        sql = _RealSqlite()
        ledger = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None, reservation_ttl_seconds=300))
    else:
        sql = None
        ledger = _durable(credits_do.CreditsObject(_KVCtx(), env=None, reservation_ttl_seconds=300))

    holder = "key:ttl-user"
    assert _run(ledger.set_monthly(holder, 10, "in_ttl", "Solo")).credited
    assert _run(ledger.credit(holder, "pack_ttl", 6, "pi_ttl", source="pack")).credited

    # Reserve 12 units (10 monthly + 2 pack).
    res = _run(ledger.reserve(holder, 12))
    assert res.ok and res.reservation_id is not None
    assert res.available == 4 and res.reserved == 12

    # At t0 + 299s (within 5-minute TTL): reservation MUST remain held.
    clock[0] = t0 + 299
    mid = _run(ledger.balance(holder))
    assert mid.available == 4 and mid.reserved == 12
    assert _run(ledger.settlement(holder, res.reservation_id)) == "open"

    # At t0 + 301s (past TTL): balance() automatically reaps the stale reservation.
    clock[0] = t0 + 301
    after = _run(ledger.balance(holder))
    assert after.available == 16
    assert after.monthly == 10
    assert after.packs == 6
    assert after.reserved == 0
    assert _run(ledger.settlement(holder, res.reservation_id)) == "expired"

    # Double-release and late commit after expiry MUST fail closed cleanly.
    assert _run(ledger.release(holder, res.reservation_id)) is False
    late_commit = _run(ledger.commit(holder, res.reservation_id))
    assert not late_commit and late_commit.ok is False

    # Balance is never double-credited by post-expiry release.
    final = _run(ledger.balance(holder))
    assert final.available == 16 and final.reserved == 0

    # For SQLite DO, verify reaped state persisted durably across restart!
    if sql is not None:
        restarted = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None, reservation_ttl_seconds=300))
        persisted = _run(restarted.balance(holder))
        assert persisted.available == 16 and persisted.reserved == 0
        assert _run(restarted.settlement(holder, res.reservation_id)) == "expired"


def test_reservation_ttl_reaping_on_next_reserve_unblocks_capacity_and_respects_iso_clock():
    ledger = credits.MemoryLedger(reservation_ttl_seconds=60)
    holder = "key:iso-ttl"
    _run(ledger.credit(holder, "pack_iso", 5, "pi_iso", expires_at="2027-01-01T00:00:00Z", source="pack"))

    first = _run(ledger.reserve(holder, 5, now="2026-10-01T12:00:00Z"))
    assert first.ok and first.reservation_id is not None

    # 30s later: still held, second reserve refuses.
    blocked = _run(ledger.reserve(holder, 5, now="2026-10-01T12:00:30Z"))
    assert not blocked.ok

    # 61s later: stale reservation is reaped on next reserve(), freeing all 5 units!
    second = _run(ledger.reserve(holder, 5, now="2026-10-01T12:01:01Z"))
    assert second.ok and second.reservation_id != first.reservation_id
    assert second.reserved == 5 and second.available == 0

    # Expired first reservation cannot commit or release, while active second commits cleanly.
    assert not _run(ledger.commit(holder, first.reservation_id))
    assert not _run(ledger.release(holder, first.reservation_id))
    assert _run(ledger.commit(holder, second.reservation_id)).ok
    assert _run(ledger.balance(holder, now="2026-10-01T12:01:02Z")).available == 0


def test_expired_reservation_returns_packs_respecting_refund_owed(monkeypatch):
    t0 = 1_760_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    ledger = credits.MemoryLedger(reservation_ttl_seconds=60)
    holder = "key:refund-ttl"
    _run(ledger.credit(holder, "pack_r", 10, "pi_r", source="pack"))
    in_flight = _run(ledger.reserve(holder, 4))
    assert in_flight.ok

    # Full refund arrives while 4 credits are reserved -> 6 removed, 4 recorded as owed.
    rev = _run(ledger.refund("pi_r", 1000, 1000, True))
    assert rev.removed == 6 and rev.already_spent == 4

    # When the reservation expires past TTL, the 4 credits are absorbed by `owed`, NOT returned to key!
    clock[0] = t0 + 61
    bal = _run(ledger.balance(holder))
    assert bal.available == 0 and bal.reserved == 0


def test_configurable_ttl_from_worker_env(monkeypatch):
    t0 = 1_770_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    sql = _RealSqlite()
    env = SimpleNamespace(CREDIT_RESERVATION_TTL_SECONDS="30")
    ledger = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=env))
    _run(ledger.credit("key:envttl", "p_env", 5, "tx_env", source="pack"))
    res = _run(ledger.reserve("key:envttl", 5))
    assert res.ok
    clock[0] = t0 + 31
    assert _run(ledger.balance("key:envttl")).available == 5


# ── MODEL-682: Consolidated RPC dispatch invariants ──────────────────────────


def test_rpc_specs_bind_every_adapter_and_unbound_contract():
    expected = {spec.name for spec in credits.RPC_SPECS} | {
        "key_state", "save_key_state", "create_key_state", "retire_key_state",
        "set_key_tier", "claim_purchase", "rotate_key",
    }
    for cls in (credits.MemoryLedger, credits.UnboundLedger, credits.DurableLedger, credits_do.CreditsObject):
        for name in expected:
            assert hasattr(cls, name), f"{cls.__name__} missing {name}"

    unbound = credits.UnboundLedger()
    assert _run(unbound.balance("key:x")) == credits.Balance("key:x", 0, 0)
    assert _run(unbound.seen("p1")) is False
    assert _run(unbound.payment("p1")) is None
    assert _run(unbound.has_read_funding("key:x")) is False
    assert _run(unbound.open_backlog("key:x")) == (0, 0, "")
    assert _run(unbound.list_uncertain("key:x")) == []
    with pytest.raises(credits.StoreNotConfigured):
        _run(unbound.credit("key:x", "p1", 1, "tx"))
    with pytest.raises(credits.StoreNotConfigured):
        _run(unbound.prune_payments())
