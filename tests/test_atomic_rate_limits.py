"""MODEL-681: Atomic Durable Object rate-limit counters & dedicated SIGNALS KV isolation."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
for _p in (str(REPO_ROOT), str(WORKER_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import access  # noqa: E402
import access_config  # noqa: E402
import access_keys  # noqa: E402
import access_kv  # noqa: E402
import access_limits  # noqa: E402
import credits  # noqa: E402
import credits_do  # noqa: E402
from tests.test_access_wiring import (  # noqa: E402
    ExplodingKV,
    Request,
    WorkersKV,
    _call,
    _env,
    _issue,
    data,  # noqa: F401 - pytest fixture
    entry,  # noqa: F401 - pytest fixture
)
from tests.test_credits_do import Ctx as LegacySqlCtx  # noqa: E402
from tests.test_credits_storage_ttl import (  # noqa: E402
    _KVCtx,
    _PlainKVStorage,
    _RealSqlite,
    _SqliteCtx,
    _TransactionalKVStorage,
    _durable,
)

T0 = datetime(2026, 9, 17, 14, 30, 15, tzinfo=UTC)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _tier(daily: int | None, burst: int | None, name: str = "free") -> access_config.TierLimits:
    return access_config.TierLimits(
        name=name,
        daily_limit=daily,
        burst_limit=burst,
        live_data=True,
        paid=False,
        description="test tier",
    )


class _YieldingKV(access_kv.MemoryKV):
    """Non-atomic KV mock that yields between get and put to expose read-modify-write races."""

    async def get(self, name: str) -> str | None:
        val = await super().get(name)
        await asyncio.sleep(0)
        return val

    async def put(self, name: str, value: str, *, expiration_ttl: int | None = None,
                  expiration: int | None = None) -> None:
        await asyncio.sleep(0)
        await super().put(name, value, expiration_ttl=expiration_ttl, expiration=expiration)


class _YieldingPlainDOKV(_PlainKVStorage):
    """Plain DO KV storage that yields on every async I/O call."""

    async def get(self, key: str) -> Any:
        val = await super().get(key)
        await asyncio.sleep(0)
        return val

    async def put(self, key: str, value: Any) -> None:
        await asyncio.sleep(0)
        await super().put(key, value)


class _YieldingTxnDOKV(_TransactionalKVStorage):
    """Transactional DO KV storage that yields on every async I/O call."""

    async def get(self, key: str) -> Any:
        val = await super().get(key)
        await asyncio.sleep(0)
        return val

    async def put(self, key_or_map: Any, value: Any = None) -> None:
        await asyncio.sleep(0)
        await super().put(key_or_map, value)

    async def list(self, *, prefix: str = "") -> dict[str, Any]:
        await asyncio.sleep(0)
        return await super().list(prefix=prefix)


class _YieldingDurableStub:
    """Wraps a CreditsObject to simulate async RPC yield before/after each DO turn."""

    def __init__(self, obj: credits_do.CreditsObject) -> None:
        self._obj = obj

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._obj, name)

        async def _rpc(*args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(0)
            res = await target(*args, **kwargs)
            await asyncio.sleep(0)
            return res

        return _rpc


def _make_limiter(backend: str) -> tuple[Any, dict[str, Any]]:
    if backend == "memory":
        ledger = credits.MemoryLedger()
        return ledger, {"ledger": ledger}
    if backend == "sqlite":
        sql = _RealSqlite()
        obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
        ns = SimpleNamespace(idFromName=lambda n: n, get=lambda _i: _YieldingDurableStub(obj))
        return credits.DurableLedger(ns), {"sql": sql, "obj": obj}
    if backend == "sqlite_jsproxy":
        sql = _RealSqlite(wrap_js=True)
        obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
        ns = SimpleNamespace(idFromName=lambda n: n, get=lambda _i: _YieldingDurableStub(obj))
        return credits.DurableLedger(ns), {"sql": sql, "obj": obj}
    if backend == "kv_txn":
        store = _YieldingTxnDOKV()
        obj = credits_do.CreditsObject(_KVCtx(store), env=None)
        assert obj._storage_mode() == "kv_txn"
        return _durable(obj), {"store": store, "obj": obj}
    if backend == "kv_single":
        store = _YieldingPlainDOKV()
        obj = credits_do.CreditsObject(_KVCtx(store), env=None)
        assert obj._storage_mode() == "kv_single"
        return _durable(obj), {"store": store, "obj": obj}
    if backend == "legacy_kv_sql":
        ctx = LegacySqlCtx(lambda v: {"v": v})
        obj = credits_do.CreditsObject(ctx, env=None)
        assert obj._storage_mode() == "legacy_kv_sql"
        return _durable(obj), {"ctx": ctx, "obj": obj}
    raise AssertionError(f"unknown backend {backend}")


# ── 1. Concurrent burst atomicity tests ──────────────────────────────────────


def test_naive_kv_path_races_under_concurrent_burst():
    """Negative control: proves the old non-atomic KV read-modify-write overshoots burst_limit=5."""
    kv = _YieldingKV()
    lim = _tier(daily=10, burst=5)

    async def scenario():
        return await asyncio.gather(*(
            access_limits.consume(kv, "racy-caller", lim, T0)
            for _ in range(20)
        ))

    outcomes = _run(scenario())
    allowed = [o for o in outcomes if o.allowed]
    # Because all 20 coroutines read 0 before any put lands, the naive KV path overshoots badly.
    assert len(allowed) > 5


@pytest.mark.parametrize(
    "backend",
    ["memory", "sqlite", "sqlite_jsproxy", "kv_txn", "kv_single", "legacy_kv_sql"],
)
def test_atomic_do_limiter_enforces_exact_burst_under_25_concurrent_calls(backend):
    """25 concurrent callers against burst=5, daily=10: strictly 5 allowed, 20 refused, used==5."""
    limiter, _meta = _make_limiter(backend)
    lim = _tier(daily=10, burst=5)

    async def scenario():
        # ExplodingKV proves the atomic path never falls back to Workers KV.
        outcomes = await asyncio.gather(*(
            access_limits.consume(ExplodingKV(), "burst-caller", lim, T0, limiter=limiter)
            for _ in range(25)
        ))
        probe = await access_limits.consume(
            ExplodingKV(), "burst-caller", lim, T0, limiter=limiter
        )
        return outcomes, probe

    outcomes, probe = _run(scenario())
    allowed = [o for o in outcomes if o.allowed]
    refused = [o for o in outcomes if not o.allowed]

    assert len(allowed) == 5
    assert len(refused) == 20
    assert sorted(o.window(access_limits.MINUTE).used for o in allowed) == [1, 2, 3, 4, 5]
    assert sorted(o.window(access_limits.DAY).used for o in allowed) == [1, 2, 3, 4, 5]
    for item in refused:
        assert item.refused_by is not None
        assert item.refused_by.scope == access_limits.MINUTE
        assert item.refused_by.used == 5
        assert item.refused_by.remaining == 0
        assert item.window(access_limits.DAY).used == 5
    # Refused calls never incremented either counter.
    assert not probe.allowed
    assert probe.window(access_limits.MINUTE).used == 5
    assert probe.window(access_limits.DAY).used == 5


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_atomic_do_limiter_enforces_exact_daily_quota_across_concurrent_minutes(backend):
    limiter, _meta = _make_limiter(backend)
    lim = _tier(daily=10, burst=10)
    t1 = T0 + timedelta(minutes=1)

    async def scenario():
        first_wave = await asyncio.gather(*(
            access_limits.consume(ExplodingKV(), "daily-caller", lim, T0, limiter=limiter)
            for _ in range(5)
        ))
        second_wave = await asyncio.gather(*(
            access_limits.consume(ExplodingKV(), "daily-caller", lim, t1, limiter=limiter)
            for _ in range(20)
        ))
        return first_wave, second_wave

    first_wave, second_wave = _run(scenario())
    assert sum(1 for o in first_wave if o.allowed) == 5
    assert sum(1 for o in second_wave if o.allowed) == 5
    refused = [o for o in second_wave if not o.allowed]
    assert len(refused) == 15
    assert all(o.refused_by.scope == access_limits.DAY for o in refused)
    assert all(o.window(access_limits.DAY).used == 10 for o in refused)
    assert all(o.window(access_limits.MINUTE).used == 5 for o in refused)


# ── 2. Priority, unlimited None, zero-cost refusals, rollovers & pruning ─────


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single", "legacy_kv_sql"])
def test_daily_priority_over_burst_and_exact_kv_parity(backend):
    """When both daily and burst are spent, daily is reported first with identical JSON & headers."""
    limiter, _meta = _make_limiter(backend)
    kv = access_kv.MemoryKV()
    lim = _tier(daily=3, burst=3)

    async def run_pair():
        for _ in range(3):
            a = await access_limits.consume(ExplodingKV(), "both-spent", lim, T0, limiter=limiter)
            b = await access_limits.consume(kv, "both-spent", lim, T0)
            assert a == b
        refused_do = await access_limits.consume(ExplodingKV(), "both-spent", lim, T0, limiter=limiter)
        refused_kv = await access_limits.consume(kv, "both-spent", lim, T0)
        return refused_do, refused_kv

    refused_do, refused_kv = _run(run_pair())
    assert refused_do == refused_kv
    assert not refused_do.allowed
    assert refused_do.refused_by.scope == access_limits.DAY
    assert refused_do.refused_by.to_json(T0) == refused_kv.refused_by.to_json(T0)
    assert access._rate_limit_headers(refused_do, T0) == access._rate_limit_headers(refused_kv, T0)


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_unlimited_none_limits_still_count_and_funded_daily_none_keeps_burst(backend):
    limiter, _meta = _make_limiter(backend)

    async def scenario():
        # Unlimited on both windows (exempt tier): never refuses, still increments both counters.
        unlim = _tier(daily=None, burst=None, name="dpf")
        for expected in range(1, 5):
            out = await access_limits.consume(ExplodingKV(), "exempt-id", unlim, T0, limiter=limiter)
            assert out.allowed
            assert out.window(access_limits.DAY).used == expected
            assert out.window(access_limits.DAY).remaining is None
            assert out.window(access_limits.MINUTE).used == expected
            assert out.window(access_limits.MINUTE).remaining is None

        # Funded key: daily_limit=None, burst_limit=2.
        funded = _tier(daily=None, burst=2, name="paid")
        o1 = await access_limits.consume(ExplodingKV(), "funded-id", funded, T0, limiter=limiter)
        o2 = await access_limits.consume(ExplodingKV(), "funded-id", funded, T0, limiter=limiter)
        o3 = await access_limits.consume(ExplodingKV(), "funded-id", funded, T0, limiter=limiter)
        assert o1.allowed and o2.allowed and not o3.allowed
        assert o3.refused_by.scope == access_limits.MINUTE
        assert o3.window(access_limits.DAY).used == 2
        assert o3.window(access_limits.MINUTE).used == 2

        # Zero limit blocks immediately without incrementing.
        zero = _tier(daily=0, burst=5, name="zero")
        oz = await access_limits.consume(ExplodingKV(), "zero-id", zero, T0, limiter=limiter)
        assert not oz.allowed
        assert oz.refused_by.scope == access_limits.DAY
        assert oz.window(access_limits.DAY).used == 0
        assert oz.window(access_limits.MINUTE).used == 0

    _run(scenario())


@pytest.mark.parametrize("backend", ["memory", "sqlite", "kv_txn", "kv_single"])
def test_rollovers_and_zero_cost_refusals(backend):
    limiter, _meta = _make_limiter(backend)
    lim = _tier(daily=4, burst=2)
    t_end_min = datetime(2026, 9, 17, 23, 58, 59, tzinfo=UTC)
    t_next_min = datetime(2026, 9, 17, 23, 59, 0, tzinfo=UTC)
    t_next_day = datetime(2026, 9, 18, 0, 0, 0, tzinfo=UTC)

    async def scenario():
        assert (await access_limits.consume(ExplodingKV(), "roll", lim, t_end_min, limiter=limiter)).allowed
        assert (await access_limits.consume(ExplodingKV(), "roll", lim, t_end_min, limiter=limiter)).allowed
        # 5 repeated refusals must not consume daily or burst quota.
        for _ in range(5):
            r = await access_limits.consume(ExplodingKV(), "roll", lim, t_end_min, limiter=limiter)
            assert not r.allowed and r.refused_by.scope == access_limits.MINUTE
            assert r.window(access_limits.DAY).used == 2
            assert r.window(access_limits.MINUTE).used == 2

        # Minute rollover resets burst to 1 while retaining day_used=3, then 4, then day refuses.
        m1 = await access_limits.consume(ExplodingKV(), "roll", lim, t_next_min, limiter=limiter)
        m2 = await access_limits.consume(ExplodingKV(), "roll", lim, t_next_min, limiter=limiter)
        m3 = await access_limits.consume(ExplodingKV(), "roll", lim, t_next_min, limiter=limiter)
        assert m1.allowed and m1.window(access_limits.DAY).used == 3 and m1.window(access_limits.MINUTE).used == 1
        assert m2.allowed and m2.window(access_limits.DAY).used == 4 and m2.window(access_limits.MINUTE).used == 2
        assert not m3.allowed and m3.refused_by.scope == access_limits.DAY

        # UTC midnight rollover resets both daily and burst counters.
        d1 = await access_limits.consume(ExplodingKV(), "roll", lim, t_next_day, limiter=limiter)
        assert d1.allowed
        assert d1.window(access_limits.DAY).used == 1
        assert d1.window(access_limits.MINUTE).used == 1

    _run(scenario())


def test_sqlite_prunes_expired_buckets_and_preserves_active_across_restart():
    sql = _RealSqlite()
    ledger = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    lim = _tier(daily=10, burst=5)

    # Call at 14:30:15Z -> creates daily (expires 2026-09-19T00:00:00Z) and burst (expires 14:31:00Z).
    assert _run(access_limits.consume(ExplodingKV(), "prune-u", lim, T0, limiter=ledger)).allowed
    rows = {
        r["counter_key"]: (r["used"], r["expires_at"])
        for r in sql.conn.execute("SELECT counter_key, used, expires_at FROM rate_limit_counters").fetchall()
    }
    assert rows == {
        "count:prune-u:daily:2026-09-17": (1, "2026-09-19T00:00:00Z"),
        "count:prune-u:burst:2026-09-17T14:30": (1, "2026-09-17T14:31:00Z"),
    }

    # Restart CreditsObject on the same SQLite DB; advance to fractional-second 14:31:00.500Z.
    restarted = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    t_next_min = datetime(2026, 9, 17, 14, 31, 0, 500_000, tzinfo=UTC)
    out = _run(access_limits.consume(ExplodingKV(), "prune-u", lim, t_next_min, limiter=restarted))
    assert out.allowed
    assert out.window(access_limits.DAY).used == 2
    assert out.window(access_limits.MINUTE).used == 1

    keys_after_min = {
        r["counter_key"]
        for r in sql.conn.execute("SELECT counter_key FROM rate_limit_counters").fetchall()
    }
    # Expired 14:30 minute bucket was pruned; active daily & 14:31 minute buckets remain!
    assert keys_after_min == {
        "count:prune-u:daily:2026-09-17",
        "count:prune-u:burst:2026-09-17T14:31",
    }

    # Advance past 2026-09-19T00:00:00Z -> old daily bucket is pruned too.
    t_two_days = datetime(2026, 9, 19, 0, 0, 0, tzinfo=UTC)
    assert _run(access_limits.consume(ExplodingKV(), "prune-u", lim, t_two_days, limiter=restarted)).allowed
    keys_after_two_days = {
        r["counter_key"]
        for r in sql.conn.execute("SELECT counter_key FROM rate_limit_counters").fetchall()
    }
    assert keys_after_two_days == {
        "count:prune-u:daily:2026-09-19",
        "count:prune-u:burst:2026-09-19T00:00",
    }


def test_existing_migrated_sqlite_do_creates_rate_limit_table_cleanly():
    """An existing DO instance already at schema_version=2 creates rate_limit_counters cleanly."""
    sql = _RealSqlite()
    # Boot and populate a ledger account first.
    first = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    assert _run(first.credit("key:existing", "pay-1", 42, "tx-1", source="pack")).credited
    # Simulate an existing DO instance created before Wave 6B (no rate_limit_counters table).
    sql.conn.execute("DROP TABLE rate_limit_counters")

    upgraded = _durable(credits_do.CreditsObject(_SqliteCtx(sql), env=None))
    out = _run(access_limits.consume(
        ExplodingKV(), "existing-id", _tier(10, 5), T0, limiter=upgraded,
    ))
    assert out.allowed
    assert out.window(access_limits.DAY).used == 1
    assert _run(upgraded.balance("key:existing")).available == 42


def test_kv_txn_prunes_expired_keys_and_rolls_back_on_error():
    store = _TransactionalKVStorage()
    obj = credits_do.CreditsObject(_KVCtx(store), env=None)
    ledger = _durable(obj)
    lim = _tier(daily=10, burst=5)

    assert _run(access_limits.consume(ExplodingKV(), "txn-u", lim, T0, limiter=ledger)).allowed
    assert "rl:count:txn-u:burst:2026-09-17T14:30" in store.data

    # Move forward one minute -> expired minute key is pruned atomically.
    t1 = T0 + timedelta(minutes=1)
    assert _run(access_limits.consume(ExplodingKV(), "txn-u", lim, t1, limiter=ledger)).allowed
    assert "rl:count:txn-u:burst:2026-09-17T14:30" not in store.data
    assert "rl:count:txn-u:burst:2026-09-17T14:31" in store.data

    # Inject a delete failure inside the transaction -> rollback leaves state intact.
    t2 = T0 + timedelta(minutes=2)
    store.fail_next_delete = True
    with pytest.raises(RuntimeError, match="injected txn delete failure"):
        _run(access_limits.consume(ExplodingKV(), "txn-u", lim, t2, limiter=ledger))
    assert "rl:count:txn-u:burst:2026-09-17T14:31" in store.data
    assert "rl:count:txn-u:burst:2026-09-17T14:32" not in store.data


def test_unbound_ledger_consume_rate_limit_signature_and_errors():
    assert inspect.signature(credits.UnboundLedger.consume_rate_limit) == inspect.signature(
        credits.MemoryLedger.consume_rate_limit
    )
    assert inspect.signature(credits.DurableLedger.consume_rate_limit) == inspect.signature(
        credits.MemoryLedger.consume_rate_limit
    )
    unbound = credits.UnboundLedger()
    with pytest.raises(credits.StoreNotConfigured):
        _run(unbound.consume_rate_limit("u", "2026-09-17", "2026-09-17T14:30", 10, 5, "2026-09-17T14:30:00Z"))
    with pytest.raises(TypeError):
        _run(unbound.consume_rate_limit("u"))  # type: ignore[call-arg]


# ── 3. Full Worker entry.py gate integration ─────────────────────────────────


def test_entry_gate_uses_atomic_do_for_keyed_requests_and_writes_zero_kv_counters(entry, data):
    binding = WorkersKV()
    secret = "live_atomic_keyed"
    _issue(entry, binding, "free", secret)

    sql = _RealSqlite()
    do_obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
    credits_ns = SimpleNamespace(idFromName=lambda n: n, get=lambda _i: _YieldingDurableStub(do_obj))

    env = _env(enforced="true", access=binding)
    env.CREDITS = credits_ns
    worker = entry.Default()
    worker.env = env

    async def burst_15():
        return await asyncio.gather(*(
            worker.fetch(Request("/v1/rank", {"use_case": "general"}, key=secret))
            for _ in range(15)
        ))

    responses = _run(burst_15())
    statuses = [r.status for r in responses]
    assert statuses.count(200) == 5
    assert statuses.count(429) == 10
    # Zero `count:*` keys were written to Workers KV!
    assert not any(k.startswith("count:") for k in binding.values)
    # SQLite DO table holds the exact count of 5 (refused calls did not increment).
    rows = {
        ("daily" if ":daily:" in r["counter_key"] else "burst"): r["used"]
        for r in sql.conn.execute("SELECT counter_key, used FROM rate_limit_counters").fetchall()
    }
    assert rows == {"daily": 5, "burst": 5}
    refused_resp = next(r for r in responses if r.status == 429)
    assert refused_resp.json()["error"]["code"] == "rate_limited"
    assert refused_resp.json()["error"]["scope"] == "burst"
    assert "retry-after" in refused_resp.headers


def test_entry_gate_uses_atomic_do_for_anonymous_metered_browser_requests(entry, data):
    binding = WorkersKV()
    sql = _RealSqlite()
    do_obj = credits_do.CreditsObject(_SqliteCtx(sql), env=None)
    credits_ns = SimpleNamespace(idFromName=lambda n: n, get=lambda _i: _YieldingDurableStub(do_obj))

    env = _env(enforced="false", access=binding)
    env.CREDITS = credits_ns
    env.X402_ENABLED = "true"
    env.VISIT_GATE_ENABLED = "false"
    env.VISITOR_HMAC_KEY = "test-visitor-hmac-key"
    worker = entry.Default()
    worker.env = env

    def _browser_req():
        req = Request("/v1/rank", {"use_case": "general"})
        req._headers.update({
            "origin": "https://modelspec.dev",
            "cf-connecting-ip": "203.0.113.42",
        })
        return req

    async def burst_12():
        return await asyncio.gather(*(worker.fetch(_browser_req()) for _ in range(12)))

    responses = _run(burst_12())
    statuses = [r.status for r in responses]
    assert statuses.count(200) == 5
    assert statuses.count(429) == 7
    assert not any(k.startswith("count:") for k in binding.values)
    rows = {
        ("daily" if ":daily:" in r["counter_key"] else "burst"): r["used"]
        for r in sql.conn.execute("SELECT counter_key, used FROM rate_limit_counters").fetchall()
    }
    assert rows == {"daily": 5, "burst": 5}


def test_entry_gate_falls_back_to_kv_when_credits_binding_is_absent(entry, data):
    binding = WorkersKV()
    secret = "live_kv_fallback"
    _issue(entry, binding, "free", secret)
    env = _env(enforced="true", access=binding)
    assert getattr(env, "CREDITS", None) is None

    statuses = [
        _call(entry, env, Request("/v1/rank", {"use_case": "general"}, key=secret)).status
        for _ in range(6)
    ]
    assert statuses == [200, 200, 200, 200, 200, 429]
    assert any(k.startswith("count:") for k in binding.values)


# ── 4. Dedicated SIGNALS KV isolation tests ──────────────────────────────────


class _ListableWorkersKV(WorkersKV):
    """WorkersKV double that also implements Cloudflare KV `list(options)` for signals routes."""

    async def list(self, options: dict[str, str] | None = None) -> dict[str, Any]:
        prefix = (options or {}).get("prefix", "")
        self.ops.append(("list", prefix))
        return {
            "keys": [{"name": k} for k in sorted(self.values) if k.startswith(prefix)],
            "list_complete": True,
        }


class _SignalHttpRequest:
    def __init__(self, path: str, method: str, body: str = "",
                 headers: dict[str, str] | None = None) -> None:
        self.url = f"https://api.modelspec.test{path}"
        self.method = method
        self._body = body
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.headers = types.SimpleNamespace(get=lambda name: self._headers.get(name.lower()))

    async def text(self) -> str:
        return self._body


def _sign_body(secret: str, raw: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _signal_payload(signal_id: str) -> str:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({
        "model_name": "Orbit 3",
        "provider": "Acme",
        "first_seen_url": "https://x.com/acme/status/999000111",
        "timestamp": now_iso,
        "confidence": 0.95,
        "signal_id": signal_id,
    }, separators=(",", ":"))


def _discovery_payload(signal_id: str) -> str:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({
        "model_name": "Orbit 4",
        "provider": "Acme",
        "first_seen_url": "https://acme.example/models/orbit-4",
        "timestamp": now_iso,
        "confidence": 0.99,
        "signal_id": signal_id,
    }, separators=(",", ":"))


def _exercise_all_four_signal_routes(entry, env) -> None:
    hmac_secret = env.SIGNALS_HMAC_SECRET
    read_key = env.SIGNALS_READ_KEY

    # 1. POST /v1/signals
    body_sig = _signal_payload("grok-20261214-0001")
    r_intake = _call(entry, env, _SignalHttpRequest(
        "/v1/signals", "POST", body_sig,
        {"x-modelspec-signature": _sign_body(hmac_secret, body_sig.encode())},
    ))
    assert r_intake.status == 202, r_intake.body

    # 2. POST /v1/signals/discovered
    body_disc = _discovery_payload("watch:acme-orbit4")
    r_disc = _call(entry, env, _SignalHttpRequest(
        "/v1/signals/discovered", "POST", body_disc,
        {"authorization": f"Bearer {read_key}"},
    ))
    assert r_disc.status == 202, r_disc.body

    # 3. GET /v1/signals/pending
    r_pend = _call(entry, env, _SignalHttpRequest(
        "/v1/signals/pending", "GET", "",
        {"authorization": f"Bearer {read_key}"},
    ))
    assert r_pend.status == 200, r_pend.body
    ids = {row["signal_id"] for row in r_pend.json()["signals"]}
    assert ids == {"grok-20261214-0001", "watch:acme-orbit4"}

    # 4. POST /v1/signals/ack
    ack_body = json.dumps({
        "signal_id": "grok-20261214-0001",
        "result": "pr_opened",
        "pr_url": "https://github.com/turbobeest/modelspec/pull/999",
    })
    r_ack = _call(entry, env, _SignalHttpRequest(
        "/v1/signals/ack", "POST", ack_body,
        {"authorization": f"Bearer {read_key}"},
    ))
    assert r_ack.status == 200, r_ack.body


def test_dedicated_signals_kv_isolates_all_four_routes_from_access_kv(entry):
    signals_kv = _ListableWorkersKV()
    access_kv_store = _ListableWorkersKV()
    env = _env(enforced="true", access=access_kv_store)
    env.SIGNALS = signals_kv
    env.SIGNALS_ENABLED = "true"
    env.SIGNALS_HMAC_SECRET = "sig-hmac-secret"
    env.SIGNALS_READ_KEY = "sig-read-secret"

    _exercise_all_four_signal_routes(entry, env)

    # Every release-signals/v1/* key lives exclusively in SIGNALS, NEVER in ACCESS.
    assert any(k.startswith("release-signals/v1/") for k in signals_kv.values)
    assert access_kv_store.ops == []
    assert access_kv_store.values == {}

    # Even with an ExplodingKV on ACCESS, SIGNALS handles all 4 routes cleanly.
    env.ACCESS = ExplodingKV()
    r_pend = _call(entry, env, _SignalHttpRequest(
        "/v1/signals/pending", "GET", "",
        {"authorization": "Bearer sig-read-secret"},
    ))
    assert r_pend.status == 200
    assert [row["signal_id"] for row in r_pend.json()["signals"]] == ["watch:acme-orbit4"]


def test_signals_routes_fall_back_to_access_kv_when_signals_binding_is_omitted(entry):
    access_kv_store = _ListableWorkersKV()
    env = _env(enforced="true", access=access_kv_store)
    assert getattr(env, "SIGNALS", None) is None
    env.SIGNALS_ENABLED = "true"
    env.SIGNALS_HMAC_SECRET = "sig-hmac-secret"
    env.SIGNALS_READ_KEY = "sig-read-secret"

    _exercise_all_four_signal_routes(entry, env)

    assert any(k.startswith("release-signals/v1/") for k in access_kv_store.values)
