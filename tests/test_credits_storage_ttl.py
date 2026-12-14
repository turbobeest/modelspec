"""MODEL-622 & MODEL-682: normalized SQLite/KV storage, legacy migration,
settled payment pruning, reservation TTL expiry, and consolidated RPC dispatch.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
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


class _PlainKVStorage:
    """Plain non-transactional KV-only DO storage (no `.sql`, no `.transaction`)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.fail_next_put = False
        self.put_keys: list[str] = []

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def put(self, key: str, value: Any) -> None:
        self.put_keys.append(key)
        if self.fail_next_put:
            self.fail_next_put = False
            raise RuntimeError(f"injected plain KV put failure on {key}")
        self.data[key] = value

    async def delete(self, key: str) -> bool:
        return self.data.pop(key, None) is not None

    async def list(self, *, prefix: str = "") -> dict[str, Any]:
        return {k: v for k, v in self.data.items() if k.startswith(prefix)}


class _TransactionalKVStorage(_PlainKVStorage):
    """Cloudflare DO-style async KV supporting `transaction(fn)` and batch `put({...})`."""

    def __init__(self) -> None:
        super().__init__()
        self.txn_calls = 0
        self.batch_puts = 0
        self.fail_next_delete = False

    async def put(self, key_or_map: Any, value: Any = None) -> None:
        if isinstance(key_or_map, dict):
            self.batch_puts += 1
            self.data.update(key_or_map)
        else:
            self.data[str(key_or_map)] = value

    async def transaction(self, closure):
        self.txn_calls += 1
        snapshot = dict(self.data)
        outer = self

        class _Txn:
            async def get(self, key: str) -> Any:
                return outer.data.get(key)

            async def put(self, key_or_map: Any, value: Any = None) -> None:
                await outer.put(key_or_map, value)

            async def delete(self, key: str) -> bool:
                if outer.fail_next_delete:
                    outer.fail_next_delete = False
                    raise RuntimeError("injected txn delete failure")
                return outer.data.pop(key, None) is not None

        try:
            return await closure(_Txn())
        except BaseException:
            self.data = snapshot
            raise


class _KVCtx:
    def __init__(self, storage: _PlainKVStorage | None = None) -> None:
        self.storage = storage if storage is not None else _TransactionalKVStorage()
        self._gate = asyncio.Lock()

    async def blockConcurrencyWhile(self, cb):  # noqa: N802
        async with self._gate:
            return await cb()


def _durable(obj: credits_do.CreditsObject) -> credits.DurableLedger:
    ns = SimpleNamespace(idFromName=lambda name: name, get=lambda _id: obj)
    return credits.DurableLedger(ns)


def _backend_ledger(backend: str, *, ttl: int = credits.RESERVATION_TTL_SECONDS) -> tuple[Any, _RealSqlite | None]:
    if backend == "memory":
        return credits.MemoryLedger(reservation_ttl_seconds=ttl), None
    if backend == "sqlite":
        sql = _RealSqlite()
        return _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None, reservation_ttl_seconds=ttl)), sql
    if backend == "kv_txn":
        return _durable(credits_do.CreditsObject(_KVCtx(_TransactionalKVStorage()), env=None, reservation_ttl_seconds=ttl)), None
    if backend == "kv_single":
        return _durable(credits_do.CreditsObject(_KVCtx(_PlainKVStorage()), env=None, reservation_ttl_seconds=ttl)), None
    raise AssertionError(f"unknown backend {backend}")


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


def test_kv_txn_fallback_migration_and_operations():
    kv = _TransactionalKVStorage()
    legacy = credits.LedgerState()
    assert legacy.credit("key:kvuser", "pack_kv", 12, "pi_kv", source="pack").credited
    kv.data["ledger"] = json.dumps(legacy.to_json())
    fp = "b" * 64
    kv.data[f"keystate:{fp}"] = json.dumps({"active": True, "tier": "free"})

    obj = credits_do.CreditsObject(_KVCtx(kv), env=None)
    assert obj._storage_mode() == "kv_txn"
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


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_prune_payments_removes_only_old_settled_payments_and_preserves_live_state(backend, monkeypatch):
    t0 = 1_700_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    ledger, _ = _backend_ledger(backend)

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


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_stale_reservations_expire_automatically_and_fail_closed(backend, monkeypatch):
    t0 = 1_750_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    ledger, sql = _backend_ledger(backend, ttl=300)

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


def test_reservation_ttl_reaping_on_next_reserve_unblocks_capacity_and_respects_iso_clock(monkeypatch):
    clock = [int(datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC).timestamp())]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    ledger = credits.MemoryLedger(reservation_ttl_seconds=60)
    holder = "key:iso-ttl"
    _run(ledger.credit(holder, "pack_iso", 5, "pi_iso", expires_at="2027-01-01T00:00:00Z", source="pack"))

    first = _run(ledger.reserve(holder, 5, now="2026-10-01T12:00:00Z"))
    assert first.ok and first.reservation_id is not None

    # 30s later: still held, second reserve refuses.
    clock[0] = int(datetime(2026, 10, 1, 12, 0, 30, tzinfo=UTC).timestamp())
    blocked = _run(ledger.reserve(holder, 5, now="2026-10-01T12:00:30Z"))
    assert not blocked.ok

    # 61s later: stale reservation is reaped on next reserve(), freeing all 5 units!
    clock[0] = int(datetime(2026, 10, 1, 12, 1, 1, tzinfo=UTC).timestamp())
    second = _run(ledger.reserve(holder, 5, now="2026-10-01T12:01:01Z"))
    assert second.ok and second.reservation_id != first.reservation_id
    assert second.reserved == 5 and second.available == 0

    # Expired first reservation cannot commit or release, while active second commits cleanly.
    clock[0] = int(datetime(2026, 10, 1, 12, 1, 2, tzinfo=UTC).timestamp())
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


# ── Fix Round 1 & 2 Regressions (Codex review findings) ──────────────────────


def test_plain_kv_fallback_writes_atomically_in_single_put_without_orphans():
    """Plain non-transactional KV (no `.sql`, no `.transaction`) persists via ONE
    single-key `storage.put('state', ...)` — zero partial-write window, zero orphaned
    payment records, zero lost balances on write failure.
    """
    kv = _PlainKVStorage()
    obj = credits_do.CreditsObject(_KVCtx(kv), env=None)
    assert obj._storage_mode() == "kv_single"
    ledger = _durable(obj)

    # 1. Failing credit write leaves zero orphaned payment records or partial keys.
    kv.put_keys.clear()
    kv.fail_next_put = True
    with pytest.raises(RuntimeError, match="injected plain KV put failure"):
        _run(ledger.credit("key:u1", "pay_single_1", 10, "tx_single_1", source="pack"))

    assert kv.put_keys == ["state"]  # exactly one atomic put attempted
    assert kv.data == {}  # zero orphaned pay:* or acct:* keys
    assert _run(ledger.seen("pay_single_1")) is False
    assert _run(ledger.balance("key:u1")).available == 0

    # Retrying credit succeeds cleanly once; replay is rejected.
    res = _run(ledger.credit("key:u1", "pay_single_1", 10, "tx_single_1", source="pack"))
    assert res.credited and res.units == 10
    assert list(kv.data.keys()) == ["state"]
    assert _run(ledger.balance("key:u1")).packs == 10
    replay = _run(ledger.credit("key:u1", "pay_single_1", 10, "tx_single_1", source="pack"))
    assert not replay.credited and replay.reason == "replay"
    assert _run(ledger.balance("key:u1")).packs == 10

    # 2. Failing transfer write leaves source balance completely intact and destination empty.
    kv.put_keys.clear()
    kv.fail_next_put = True
    with pytest.raises(RuntimeError, match="injected plain KV put failure"):
        _run(ledger.transfer("key:u1", "key:u2"))

    assert kv.put_keys == ["state"]
    assert _run(ledger.balance("key:u1")).packs == 10
    assert _run(ledger.balance("key:u2")).packs == 0

    # Retrying transfer succeeds atomically with zero lost balance.
    assert _run(ledger.transfer("key:u1", "key:u2")) is True
    assert _run(ledger.balance("key:u2")).packs == 10
    assert _run(ledger.balance("key:u1")).packs == 0

    # 3. Legacy 'ledger' key on plain KV is readable and preserved cleanly on write failure.
    legacy_kv = _PlainKVStorage()
    legacy = credits.LedgerState()
    assert legacy.credit("key:old", "p_old", 7, "tx_old", source="pack").credited
    legacy_kv.data["ledger"] = json.dumps(legacy.to_json())
    legacy_ledger = _durable(credits_do.CreditsObject(_KVCtx(legacy_kv), env=None))
    assert _run(legacy_ledger.balance("key:old")).packs == 7


def test_transactional_kv_fallback_rolls_back_atomically_on_mid_txn_failure():
    tkv = _TransactionalKVStorage()
    obj = credits_do.CreditsObject(_KVCtx(tkv), env=None)
    assert obj._storage_mode() == "kv_txn"
    tledger = _durable(obj)

    assert _run(tledger.credit("key:t1", "p_t1", 25, "tx_t1", source="pack")).credited
    assert tkv.txn_calls >= 2
    assert tkv.batch_puts >= 2

    tkv.fail_next_delete = True
    with pytest.raises(RuntimeError, match="injected txn delete failure"):
        _run(tledger.transfer("key:t1", "key:t2"))
    assert _run(tledger.balance("key:t1")).packs == 25
    assert _run(tledger.balance("key:t2")).packs == 0
    assert "alias:key:t1" not in tkv.data

    assert _run(tledger.transfer("key:t1", "key:t2")) is True
    assert _run(tledger.balance("key:t2")).packs == 25
    assert _run(tledger.balance("key:t1")).packs == 0


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_prune_payments_never_deletes_active_monthly_grant_idempotency(backend, monkeypatch):
    t0 = 1_700_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    ledger, _ = _backend_ledger(backend)

    holder = "key:monthly-active"
    # Grant 10 monthly credits, spend 4 -> remaining monthly = 6.
    assert _run(ledger.set_monthly(holder, 10, "in_active_cycle", "Solo")).credited
    r = _run(ledger.reserve(holder, 4))
    assert r.ok and _run(ledger.commit(holder, r.reservation_id)).ok
    assert _run(ledger.balance(holder)).monthly == 6

    # Advance 181 days (> default 180-day retention) and prune.
    t_after = t0 + 181 * 24 * 60 * 60
    clock[0] = t_after
    assert _run(ledger.prune_payments(credits.PAYMENT_RETENTION_SECONDS, t_after)) == 0
    assert _run(ledger.seen("in_active_cycle")) is True

    # Replaying the same invoice ID MUST be an idempotent no-op; balance stays 6!
    replay = _run(ledger.set_monthly(holder, 10, "in_active_cycle", "Solo"))
    assert replay.credited is False and replay.reason == "replay"
    assert _run(ledger.balance(holder)).monthly == 6

    # Even if all 6 remaining monthly credits are spent (monthly == 0), the active cycle's
    # invoice ID remains protected until superseded by a new cycle.
    r2 = _run(ledger.reserve(holder, 6))
    assert r2.ok and _run(ledger.commit(holder, r2.reservation_id)).ok
    assert _run(ledger.balance(holder)).monthly == 0
    assert _run(ledger.prune_payments(credits.PAYMENT_RETENTION_SECONDS, t_after)) == 0
    replay2 = _run(ledger.set_monthly(holder, 10, "in_active_cycle", "Solo"))
    assert replay2.credited is False and replay2.reason == "replay"
    assert _run(ledger.balance(holder)).monthly == 0

    # Once superseded by a new monthly invoice, the old invoice becomes prunable past retention.
    assert _run(ledger.set_monthly(holder, 10, "in_next_cycle", "Solo")).credited
    assert _run(ledger.prune_payments(credits.PAYMENT_RETENTION_SECONDS, t_after)) == 1
    assert _run(ledger.seen("in_active_cycle")) is False
    assert _run(ledger.seen("in_next_cycle")) is True


def test_prune_payments_protects_legacy_monthly_account_without_active_invoice_field(monkeypatch):
    t0 = 1_700_000_000
    clock = [t0]
    monkeypatch.setattr(credits, "_unix_now", lambda: clock[0])

    # Simulate a pre-fix persisted account lacking `active_monthly_invoices`.
    state = credits.LedgerState()
    state.set_monthly("key:legacy-m", 10, "in_legacy_m", "Solo")
    raw = state.to_json()
    raw["accounts"]["key:legacy-m"].pop("active_monthly_invoices", None)

    sql = _RealSqlite()
    sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    sql.exec("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", "state", json.dumps(raw))
    ledger = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))

    r = _run(ledger.reserve("key:legacy-m", 4))
    assert r.ok and _run(ledger.commit("key:legacy-m", r.reservation_id)).ok

    t_after = t0 + 181 * 24 * 60 * 60
    clock[0] = t_after
    assert _run(ledger.prune_payments(credits.PAYMENT_RETENTION_SECONDS, t_after)) == 0
    assert _run(ledger.seen("in_legacy_m")) is True
    replay = _run(ledger.set_monthly("key:legacy-m", 10, "in_legacy_m", "Solo"))
    assert replay.credited is False and replay.reason == "replay"
    assert _run(ledger.balance("key:legacy-m")).monthly == 6


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_explicit_clock_reservation_expires_on_commit_without_now(backend):
    """Exact x402.py production pattern: reserve(..., now=clock) then commit(holder, rid)."""
    ledger, _ = _backend_ledger(backend, ttl=300)

    holder = "key:x402-ttl"
    assert _run(ledger.credit(holder, "p_x402", 10, "tx_x402", source="pack")).credited

    # A 6-minute-old explicit-clock reservation MUST fail closed when commit() omits `now`.
    six_min_ago = credits._now_iso(datetime.now(UTC) - timedelta(seconds=360))
    stale = _run(ledger.reserve(holder, 3, now=six_min_ago))
    assert stale.ok and stale.reservation_id is not None

    late = _run(ledger.commit(holder, stale.reservation_id))
    assert late.ok is False and not late
    assert _run(ledger.settlement(holder, stale.reservation_id)) == "expired"
    assert _run(ledger.balance(holder)).available == 10
    assert _run(ledger.balance(holder)).reserved == 0

    # A fresh explicit-clock reservation (10s ago) commits normally when commit() omits `now`.
    ten_sec_ago = credits._now_iso(datetime.now(UTC) - timedelta(seconds=10))
    fresh = _run(ledger.reserve(holder, 3, now=ten_sec_ago))
    assert fresh.ok and fresh.reservation_id is not None
    assert _run(ledger.commit(holder, fresh.reservation_id)).ok is True
    assert _run(ledger.balance(holder)).available == 7


def test_rpc_wrappers_preserve_exact_signatures_and_raise_typeerror_on_malformed_calls():
    # 1. Exact inspect.signature preservation across all adapters & CreditsObject.
    for spec in credits.RPC_SPECS:
        src_sig = spec.sig
        assert src_sig is not None
        for cls in (credits.MemoryLedger, credits.UnboundLedger, credits.DurableLedger):
            sig = inspect.signature(getattr(cls, spec.name))
            assert sig == src_sig, f"{cls.__name__}.{spec.name} signature mismatch: {sig} != {src_sig}"
        do_sig = inspect.signature(getattr(credits_do.CreditsObject, spec.name))
        assert do_sig == spec.do_sig
        if spec.encoded_flag:
            assert "encoded" in do_sig.parameters
            assert do_sig.parameters["encoded"].default is False

    # Keyword-only parameters on save_claim are preserved on Ledger adapters.
    sc_sig = inspect.signature(credits.UnboundLedger.save_claim)
    assert sc_sig.parameters["kind"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sc_sig.parameters["units"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sc_sig.parameters["tx"].kind is inspect.Parameter.KEYWORD_ONLY

    # Special methods on UnboundLedger also preserve exact signatures.
    for special in (
        "key_state", "save_key_state", "create_key_state", "retire_key_state",
        "set_key_tier", "claim_purchase", "rotate_key",
    ):
        assert inspect.signature(getattr(credits.UnboundLedger, special)) == inspect.signature(
            getattr(credits.MemoryLedger, special)
        )

    # 2. Pin exact CreditsObject wire signatures directly (matching origin/main 56/56).
    pinned_do_sigs = {
        "note_uncertain": "(self, holder: 'str', units: 'int', identifier: 'str', created_at: 'int' = 0) -> 'bool'",
        "save_claim": "(self, payment_id: 'str', data: 'Any', kind: 'str', units: 'int', tx: 'str') -> 'None'",
        "save_rotation": "(self, holder: 'str', data: 'Any') -> 'None'",
        "meter_identifier": "(self, holder: 'str', kind: 'str', counter: 'str') -> 'str'",
        "claim_state": "(self, payment_id: 'str', encoded: 'bool' = False) -> 'Any'",
        "rotation_state": "(self, holder: 'str', encoded: 'bool' = False) -> 'Any'",
        "balance": "(self, holder: 'str', now: 'str' = '') -> 'dict[str, Any]'",
        "credit": "(self, holder: 'str', payment_id: 'str', units: 'int', tx: 'str', expires_at: 'str' = '', source: 'str' = 'x402') -> 'dict[str, Any]'",
        "reserve": "(self, holder: 'str', units: 'int' = 1, now: 'str' = '', overage_cap: 'int' = 0) -> 'dict[str, Any]'",
        "commit": "(self, holder: 'str', reservation_id: 'int') -> 'dict[str, Any]'",
        "set_monthly": "(self, holder: 'str', units: 'int', invoice_id: 'str', plan: 'str' = '', customer_id: 'str' = '', period_end: 'int' = 0, period_start: 'int' = 0, subscription_id: 'str' = '') -> 'dict[str, Any]'",
        "clear_monthly": "(self, holder: 'str', period_end: 'int' = 0, watermark: 'int' = 0, subscription_id: 'str' = '') -> 'dict[str, Any]'",
        "refund": "(self, tx: 'str', amount: 'int', amount_refunded: 'int', full: 'bool', now: 'str' = '') -> 'dict[str, Any]'",
        "hold": "(self, tx: 'str', dispute_id: 'str', now: 'str' = '') -> 'dict[str, Any]'",
        "end_hold": "(self, tx: 'str', dispute_id: 'str', restore: 'bool', now: 'str' = '') -> 'dict[str, Any]'",
        "take_read": "(self, holder: 'str', reads_per_credit: 'int', daily_cap: 'int', burst_limit: 'int', now: 'str' = '', overage_cap: 'int' = 0) -> 'dict[str, Any]'",
        "open_backlog": "(self, holder: 'str') -> 'list'",
        "list_uncertain": "(self, holder: 'str') -> 'list'",
        "age_uncertain": "(self, holder: 'str', now: 'int' = 0) -> 'list'",
        "open_meter_events": "(self, holder: 'str', now: 'int' = 0) -> 'list'",
    }
    for name, expected_sig in pinned_do_sigs.items():
        actual_sig = str(inspect.signature(getattr(credits_do.CreditsObject, name)))
        assert actual_sig == expected_sig, f"CreditsObject.{name}: {actual_sig} != {expected_sig}"

    # 3. Malformed calls raise TypeError (NEVER StoreNotConfigured) on every class.
    unbound = credits.UnboundLedger()
    mem = credits.MemoryLedger()
    do_obj = credits_do.CreditsObject(_SqliteCtx(_RealSqlite()), env=None)
    dur = _durable(do_obj)

    for target in (unbound, mem, dur, do_obj):
        with pytest.raises(TypeError):
            _run(target.credit("key:only-one-arg"))  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            _run(target.balance("key:x", bogus_kwarg=1))  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            _run(target.key_state())  # type: ignore[call-arg]

    # Passing keyword-only args positionally to Ledger adapters raises TypeError,
    # and omitting required DO args on CreditsObject.save_claim raises TypeError.
    with pytest.raises(TypeError):
        _run(unbound.save_claim("cs_1", {}, "pack"))  # type: ignore[misc]
    with pytest.raises(TypeError):
        _run(do_obj.save_claim("cs_1", {}))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        _run(unbound.claim_purchase(None, "cs_1", datetime.now(UTC), None))  # type: ignore[misc]
