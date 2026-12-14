"""Durable Object wrapping the credit ledger with normalized per-entity storage."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime
from typing import Any

import credits_ratelimit

from credits import (
    PAYMENT_RETENTION_SECONDS,
    RESERVATION_TTL_SECONDS,
    RPC_SPECS,
    LedgerState,
    RpcSpec,
    _Account,
    _now_iso,
    _unix_now,
    account_protected_payments,
    bind_rpc_args,
    expire_claim_redelivery,
    expire_rotation_redelivery,
    is_payment_prunable,
    key_state_name,
    retired_key_state,
    tiered_key_state,
)

try:
    from workers import DurableObject
except Exception:  # CPython tests stub `workers` without this name
    class DurableObject:  # pragma: no cover
        def __init__(self, ctx=None, env=None):
            self.ctx = ctx
            self.env = env


_STATE_KEY = "state"
_LEGACY_ALT_KEY = "ledger"
_KEY_STATE_PREFIX = "keystate:"
_SCHEMA_VERSION = "2"

_KV_META_KEY = "meta:schema_version"
_KV_ACCT_PREFIX = "acct:"
_KV_PAY_PREFIX = "pay:"
_KV_TX_PREFIX = "tx:"
_KV_ALIAS_PREFIX = "alias:"


def _cell(row: Any, column: str, index: int = 0) -> Any:
    """One column of a SQL row across Pyodide JsProxy, dict, sqlite3.Row, and tuple."""
    to_py = getattr(row, "to_py", None)
    if callable(to_py):
        row = to_py()
    if isinstance(row, dict):
        return row.get(column)
    if isinstance(row, (list, tuple)):
        return row[index] if index < len(row) else None
    try:
        return row[column]
    except (TypeError, KeyError, IndexError):
        return getattr(row, column, None)


def _one_row(cursor: Any) -> Any:
    if cursor is None:
        return None
    one = getattr(cursor, "one", None)
    if callable(one):
        try:
            return one()
        except Exception:
            return None
    rows = _all_rows(cursor)
    return rows[0] if rows else None


def _all_rows(cursor: Any) -> list[Any]:
    if cursor is None:
        return []
    to_array = getattr(cursor, "toArray", None)
    if callable(to_array):
        return list(to_array())
    fetchall = getattr(cursor, "fetchall", None)
    if callable(fetchall):
        return list(fetchall())
    try:
        return list(cursor)
    except TypeError:
        return []


def _to_wire(spec: RpcSpec, result: Any, encoded: bool = False) -> Any:
    if spec.encoded_flag:
        return json.dumps(result) if encoded else result
    if hasattr(result, "to_json") and callable(result.to_json):
        return result.to_json()
    if spec.name == "open_backlog":
        return list(result)
    if spec.name in ("list_uncertain", "age_uncertain"):
        return [[i, u, c] for i, u, c in result]
    if spec.name == "open_meter_events":
        return [[i, u, c, f] for i, u, c, f in result]
    return result


def _payment_meta(rec: dict[str, Any]) -> tuple[str, str, str, int, int, int]:
    return (
        str(rec.get("holder") or ""),
        str(rec.get("tx") or ""),
        str(rec.get("kind") or ""),
        1 if rec.get("pending") else 0,
        int(rec.get("recorded_at") or 0),
        int(rec.get("settled_at") or rec.get("recorded_at") or 0),
    )


def _kv_put_order(key: str) -> tuple[int, str]:
    """Crash-safe write order: payment idempotency & aliases BEFORE accounts & meta."""
    if key.startswith(_KV_PAY_PREFIX):
        return (0, key)
    if key.startswith(_KV_TX_PREFIX):
        return (1, key)
    if key.startswith(_KV_ALIAS_PREFIX):
        return (2, key)
    if key.startswith(_KV_ACCT_PREFIX):
        return (3, key)
    if key.startswith("meta:"):
        return (4, key)
    return (5, key)


def _supports_batch_put(put_fn: Any) -> bool:
    """True when `put_fn` accepts a single mapping argument (`storage.put({...})`)."""
    try:
        inspect.signature(put_fn).bind({})
    except (TypeError, ValueError):
        return False
    return True


def _invoke_state(state: LedgerState, spec: RpcSpec, bound: list[Any]) -> Any:
    fn = getattr(state, spec.name)
    if spec.name == "save_claim":
        data = json.loads(bound[1]) if isinstance(bound[1], str) else bound[1]
        return fn(str(bound[0]), data, kind=str(bound[2]), units=int(bound[3]), tx=str(bound[4]))
    if spec.name == "save_rotation":
        data = json.loads(bound[1]) if isinstance(bound[1], str) else bound[1]
        return fn(str(bound[0]), data)
    if spec.name == "note_uncertain":
        when = int(bound[3]) or None
        return fn(str(bound[0]), int(bound[1]), str(bound[2]), when)
    return fn(*bound)


def _reservation_pack_ids(acc: _Account) -> set[str]:
    ids: set[str] = set()
    for res in acc.reservations.values():
        for gid, _ in res.packs:
            ids.add(gid)
    for tr in acc.taken_reads.values():
        for gid, _ in tr.packs:
            ids.add(gid)
    return ids


class CreditsObject(DurableObject):
    """Serial mailbox for every credit mutation on this Worker."""

    def __init__(self, ctx: Any, env: Any, *, reservation_ttl_seconds: int | None = None):
        super().__init__(ctx, env)
        self.ctx = ctx
        self.env = env
        self._ttl_override = reservation_ttl_seconds

    def _reservation_ttl(self) -> int:
        override = getattr(self, "_ttl_override", None)
        if override is not None:
            return int(override)
        env = getattr(self, "env", None)
        raw = getattr(env, "CREDIT_RESERVATION_TTL_SECONDS", None) if env is not None else None
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
        return RESERVATION_TTL_SECONDS

    def _storage_mode(self) -> str:
        """Detect storage backend:
        - 'sqlite': normalized SQLite tables inside `transactionSync` (production DO SQLite)
        - 'kv_txn': normalized per-entity KV keys inside `storage.transaction` (transactional DO KV)
        - 'kv_single': single-key atomic `storage.put('state', ...)` (plain non-transactional KV)
        - 'legacy_kv_sql': single-key `kv['state']` (minimal KV-only SQL test stubs)
        """
        cached = getattr(self, "_cached_mode", None)
        if cached is not None:
            return cached
        storage = self.ctx.storage
        sql = getattr(storage, "sql", None)
        if sql is None:
            mode = "kv_txn" if callable(getattr(storage, "transaction", None)) else "kv_single"
        else:
            cursor = sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            if (callable(getattr(cursor, "toArray", None))
                    or callable(getattr(cursor, "fetchall", None))):
                mode = "sqlite"
            else:
                mode = "legacy_kv_sql"
        self._cached_mode = mode
        return mode

    # ── Low-level kv helpers (used for keystate:* and legacy fallback) ────────

    def _ensure(self) -> None:
        self.ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")

    def _get(self, key: str) -> str:
        self._ensure()
        row = _one_row(self.ctx.storage.sql.exec("SELECT v FROM kv WHERE k = ?", key))
        return "" if row is None else str(_cell(row, "v") or "")

    def _put(self, key: str, value: str) -> None:
        self._ensure()
        self.ctx.storage.sql.exec("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", key, value)

    async def _kv_get(self, key: str) -> str:
        if self._storage_mode() in ("kv_txn", "kv_single"):
            val = await self.ctx.storage.get(key)
            return "" if val is None else str(val)
        return self._get(key)

    async def _kv_put(self, key: str, value: str) -> None:
        if self._storage_mode() in ("kv_txn", "kv_single"):
            await self.ctx.storage.put(key, value)
        else:
            self._put(key, value)

    # ── Normalized SQLite schema & one-time migration (MODEL-622) ─────────────

    def _ensure_sqlite_tables(self) -> None:
        if getattr(self, "_sqlite_ready", False):
            return
        sql = self.ctx.storage.sql
        sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        sql.exec("CREATE TABLE IF NOT EXISTS ledger_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        sql.exec(
            "CREATE TABLE IF NOT EXISTS ledger_accounts ("
            "holder TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at INTEGER NOT NULL)"
        )
        sql.exec(
            "CREATE TABLE IF NOT EXISTS ledger_payments ("
            "payment_id TEXT PRIMARY KEY, holder TEXT NOT NULL, tx TEXT NOT NULL, "
            "kind TEXT NOT NULL, pending INTEGER NOT NULL, recorded_at INTEGER NOT NULL, "
            "settled_at INTEGER NOT NULL, data TEXT NOT NULL)"
        )
        sql.exec("CREATE INDEX IF NOT EXISTS idx_ledger_payments_tx ON ledger_payments (tx)")
        sql.exec("CREATE INDEX IF NOT EXISTS idx_ledger_payments_holder ON ledger_payments (holder)")
        sql.exec("CREATE INDEX IF NOT EXISTS idx_ledger_payments_prune ON ledger_payments (pending, settled_at)")
        sql.exec(
            "CREATE TABLE IF NOT EXISTS ledger_aliases ("
            "alias TEXT PRIMARY KEY, target TEXT NOT NULL, meter_id TEXT NOT NULL)"
        )
        sql.exec("CREATE INDEX IF NOT EXISTS idx_ledger_aliases_target ON ledger_aliases (target)")
        credits_ratelimit.ensure_sqlite_table(sql)
        self._migrate_sqlite_if_needed()
        self._sqlite_ready = True

    def _migrate_sqlite_if_needed(self) -> None:
        sql = self.ctx.storage.sql
        meta = _one_row(sql.exec("SELECT v FROM ledger_meta WHERE k = ?", "schema_version"))
        if meta is not None and str(_cell(meta, "v") or "") == _SCHEMA_VERSION:
            return
        legacy_key, legacy_text = "", ""
        for candidate in (_STATE_KEY, _LEGACY_ALT_KEY):
            row = _one_row(sql.exec("SELECT v FROM kv WHERE k = ?", candidate))
            text = "" if row is None else str(_cell(row, "v") or "")
            if text:
                legacy_key, legacy_text = candidate, text
                break

        def _apply() -> None:
            now_ts = _unix_now()
            if legacy_text:
                state = LedgerState.from_json(json.loads(legacy_text))
                for holder, acc in state.accounts.items():
                    sql.exec(
                        "INSERT OR REPLACE INTO ledger_accounts (holder, data, updated_at) "
                        "VALUES (?, ?, ?)",
                        holder, json.dumps(acc.to_json()), now_ts,
                    )
                for pid, rec in state.payments.items():
                    h, tx, kind, pend, rec_at, set_at = _payment_meta(rec)
                    sql.exec(
                        "INSERT OR REPLACE INTO ledger_payments "
                        "(payment_id, holder, tx, kind, pending, recorded_at, settled_at, data) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        pid, h, tx, kind, pend, rec_at, set_at, json.dumps(rec),
                    )
                for alias, (target, meter_id) in state.meter_aliases.items():
                    sql.exec(
                        "INSERT OR REPLACE INTO ledger_aliases (alias, target, meter_id) "
                        "VALUES (?, ?, ?)",
                        alias, target, meter_id,
                    )
            sql.exec(
                "INSERT OR REPLACE INTO ledger_meta (k, v) VALUES (?, ?)",
                "schema_version", _SCHEMA_VERSION,
            )
            if legacy_key:
                sql.exec("DELETE FROM kv WHERE k = ?", legacy_key)

        tx_sync = getattr(self.ctx.storage, "transactionSync", None)
        if callable(tx_sync):
            tx_sync(_apply)
        else:
            _apply()

    # ── Per-entity SQLite readers & writers ───────────────────────────────────

    def _sql_get_alias(self, alias: str) -> tuple[str, str] | None:
        row = _one_row(self.ctx.storage.sql.exec(
            "SELECT target, meter_id FROM ledger_aliases WHERE alias = ?", alias))
        if row is None:
            return None
        return str(_cell(row, "target", 0) or ""), str(_cell(row, "meter_id", 1) or "")

    def _sql_get_account(self, holder: str) -> _Account | None:
        row = _one_row(self.ctx.storage.sql.exec(
            "SELECT data FROM ledger_accounts WHERE holder = ?", holder))
        if row is None:
            return None
        text = str(_cell(row, "data", 0) or "")
        return _Account.from_json(json.loads(text)) if text else None

    def _sql_put_account(self, holder: str, acc: _Account) -> None:
        self.ctx.storage.sql.exec(
            "INSERT OR REPLACE INTO ledger_accounts (holder, data, updated_at) VALUES (?, ?, ?)",
            holder, json.dumps(acc.to_json()), _unix_now(),
        )

    def _sql_delete_account(self, holder: str) -> None:
        self.ctx.storage.sql.exec("DELETE FROM ledger_accounts WHERE holder = ?", holder)

    def _sql_get_payment(self, payment_id: str) -> dict[str, Any] | None:
        row = _one_row(self.ctx.storage.sql.exec(
            "SELECT data FROM ledger_payments WHERE payment_id = ?", payment_id))
        if row is None:
            return None
        text = str(_cell(row, "data", 0) or "")
        return json.loads(text) if text else None

    def _sql_put_payment(self, payment_id: str, rec: dict[str, Any]) -> None:
        h, tx, kind, pend, rec_at, set_at = _payment_meta(rec)
        self.ctx.storage.sql.exec(
            "INSERT OR REPLACE INTO ledger_payments "
            "(payment_id, holder, tx, kind, pending, recorded_at, settled_at, data) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            payment_id, h, tx, kind, pend, rec_at, set_at, json.dumps(rec),
        )

    def _sql_load_holder(self, state: LedgerState, holder: str, *,
                         load_pack_payments: bool = True,
                         load_issued_by: bool = True) -> None:
        if not holder:
            return
        if holder not in state.meter_aliases:
            alias = self._sql_get_alias(holder)
            if alias is not None:
                state.meter_aliases[holder] = alias
        targets = [holder]
        if holder in state.meter_aliases:
            target = state.meter_aliases[holder][0]
            if target and target != holder:
                targets.append(target)
        for name in targets:
            if name not in state.accounts:
                acc = self._sql_get_account(name)
                if acc is not None:
                    state.accounts[name] = acc
        for name in targets:
            acc = state.accounts.get(name)
            if acc is None:
                continue
            if load_pack_payments:
                for gid in _reservation_pack_ids(acc):
                    if gid and gid not in state.payments:
                        rec = self._sql_get_payment(gid)
                        if rec is not None:
                            state.payments[gid] = rec
            if load_issued_by and acc.issued_by:
                kind, _, ref = acc.issued_by.partition(":")
                if kind == "claim" and ref and ref not in state.payments:
                    rec = self._sql_get_payment(ref)
                    if rec is not None:
                        state.payments[ref] = rec
                elif kind == "rotation" and ref and ref not in state.accounts:
                    old = self._sql_get_account(ref)
                    if old is not None:
                        state.accounts[ref] = old

    def _sql_load_transfer_deps(self, state: LedgerState, src: str, dst: str) -> None:
        self._sql_load_holder(state, src)
        self._sql_load_holder(state, dst)
        for row in _all_rows(self.ctx.storage.sql.exec(
                "SELECT alias, target, meter_id FROM ledger_aliases WHERE target = ?", src)):
            a = str(_cell(row, "alias", 0) or "")
            t = str(_cell(row, "target", 1) or "")
            m = str(_cell(row, "meter_id", 2) or "")
            if a:
                state.meter_aliases[a] = (t, m)
        for row in _all_rows(self.ctx.storage.sql.exec(
                "SELECT payment_id, data FROM ledger_payments WHERE holder = ?", src)):
            pid = str(_cell(row, "payment_id", 0) or "")
            text = str(_cell(row, "data", 1) or "")
            if pid and text and pid not in state.payments:
                state.payments[pid] = json.loads(text)

    def _sql_persist_diff(self, state: LedgerState,
                          loaded_accounts: set[str],
                          loaded_aliases: set[str]) -> None:
        clock = datetime.now(UTC)
        for rec in state.payments.values():
            expire_claim_redelivery(rec, clock)
        for acc in state.accounts.values():
            expire_rotation_redelivery(acc, clock)

        def _commit() -> None:
            for holder in loaded_accounts - set(state.accounts):
                self._sql_delete_account(holder)
            for holder, acc in state.accounts.items():
                self._sql_put_account(holder, acc)
            for pid, rec in state.payments.items():
                self._sql_put_payment(pid, rec)
            for alias in loaded_aliases - set(state.meter_aliases):
                self.ctx.storage.sql.exec("DELETE FROM ledger_aliases WHERE alias = ?", alias)
            for alias, (target, meter_id) in state.meter_aliases.items():
                self.ctx.storage.sql.exec(
                    "INSERT OR REPLACE INTO ledger_aliases (alias, target, meter_id) VALUES (?, ?, ?)",
                    alias, target, meter_id,
                )

        tx_sync = getattr(self.ctx.storage, "transactionSync", None)
        if callable(tx_sync):
            tx_sync(_commit)
        else:
            _commit()

    def _sqlite_prune_payments(self, retention_seconds: int, now: int) -> int:
        self._ensure_sqlite_tables()
        clock = int(now) if int(now) else _unix_now()
        clock_iso = _now_iso(datetime.fromtimestamp(clock, UTC))
        cutoff = clock - int(retention_seconds)
        rows = _all_rows(self.ctx.storage.sql.exec(
            "SELECT payment_id, holder, data FROM ledger_payments "
            "WHERE pending = 0 AND settled_at > 0 AND settled_at < ?", cutoff,
        ))
        if not rows:
            return 0
        # Collect protected grant/monthly references from loaded holder accounts lazily.
        acct_cache: dict[str, tuple[set[str], bool]] = {}
        pruned = 0
        for row in rows:
            pid = str(_cell(row, "payment_id", 0) or "")
            holder = str(_cell(row, "holder", 1) or "")
            text = str(_cell(row, "data", 2) or "")
            if not pid or not text:
                continue
            rec = json.loads(text)
            refs: set[str] = set()
            protect_legacy = False
            if rec.get("kind") in ("pack", "monthly") and holder:
                alias = self._sql_get_alias(holder)
                live_holder = alias[0] if alias else holder
                if live_holder not in acct_cache:
                    acc = self._sql_get_account(live_holder)
                    acct_cache[live_holder] = (
                        account_protected_payments(acc, clock_iso)
                        if acc is not None else (set(), False)
                    )
                refs, protect_legacy = acct_cache[live_holder]
            if is_payment_prunable(pid, rec, clock=clock,
                                   retention_seconds=retention_seconds,
                                   referenced_grants=refs,
                                   protect_legacy_monthly=protect_legacy):
                self.ctx.storage.sql.exec("DELETE FROM ledger_payments WHERE payment_id = ?", pid)
                pruned += 1
        return pruned

    def _run_sqlite(self, spec: RpcSpec, bound: list[Any]) -> Any:
        self._ensure_sqlite_tables()
        if spec.scope == "prune":
            return self._sqlite_prune_payments(int(bound[0]), int(bound[1]))

        state = LedgerState(reservation_ttl_seconds=self._reservation_ttl())
        scope = spec.scope
        if scope in ("account", "release", "release_read", "balance"):
            self._sql_load_holder(state, str(bound[0]))
        elif scope == "payment":
            pid = str(bound[0])
            rec = self._sql_get_payment(pid)
            if rec is not None:
                state.payments[pid] = rec
        elif scope == "note_claim_shown":
            pid = str(bound[0])
            rec = self._sql_get_payment(pid)
            if rec is not None:
                state.payments[pid] = rec
                claim = rec.get("claim")
                if isinstance(claim, dict) and claim.get("holder"):
                    self._sql_load_holder(state, str(claim["holder"]))
        elif scope == "credit":
            self._sql_load_holder(state, str(bound[0]))
            pid = str(bound[1])
            rec = self._sql_get_payment(pid)
            if rec is not None:
                state.payments[pid] = rec
        elif scope == "set_monthly":
            self._sql_load_holder(state, str(bound[0]))
            inv = str(bound[2])
            rec = self._sql_get_payment(inv)
            if rec is not None:
                state.payments[inv] = rec
        elif scope == "fund_claim":
            self._sql_load_holder(state, str(bound[0]))
            for pid in (str(bound[1]), str(bound[2])):
                rec = self._sql_get_payment(pid)
                if rec is not None:
                    state.payments[pid] = rec
        elif scope == "transfer":
            self._sql_load_transfer_deps(state, str(bound[0]), str(bound[1]))
        elif scope == "reissue_claim":
            pid, new_holder = str(bound[0]), str(bound[1])
            rec = self._sql_get_payment(pid)
            if rec is not None:
                state.payments[pid] = rec
                old = str((rec.get("claim") or {}).get("holder") or "")
                if old:
                    self._sql_load_transfer_deps(state, old, new_holder)
                else:
                    self._sql_load_holder(state, new_holder)
        elif scope == "reissue_rotation":
            holder, previous, new_holder = str(bound[0]), str(bound[1]), str(bound[2])
            self._sql_load_holder(state, holder)
            if previous:
                self._sql_load_transfer_deps(state, previous, new_holder)
            else:
                self._sql_load_holder(state, new_holder)
        elif scope == "reversal":
            tx = str(bound[0])
            for row in _all_rows(self.ctx.storage.sql.exec(
                    "SELECT payment_id, holder, data FROM ledger_payments "
                    "WHERE tx = ? AND kind = 'pack'", tx)):
                pid = str(_cell(row, "payment_id", 0) or "")
                h = str(_cell(row, "holder", 1) or "")
                text = str(_cell(row, "data", 2) or "")
                if pid and text:
                    state.payments[pid] = json.loads(text)
                    if h:
                        self._sql_load_holder(state, h)

        loaded_accounts = set(state.accounts)
        loaded_aliases = set(state.meter_aliases)
        before_res = {h: len(a.reservations) for h, a in state.accounts.items()}
        before_claims = {p: json.dumps(r.get("claim")) for p, r in state.payments.items()}
        before_rots = {h: json.dumps(a.rotation) for h, a in state.accounts.items()}

        result = _invoke_state(state, spec, bound)

        # Persist mutations, or if a read reaped stale reservations or redelivery windows.
        reaped = any(len(a.reservations) != before_res.get(h, 0) for h, a in state.accounts.items())
        if spec.mutates or reaped:
            self._sql_persist_diff(state, loaded_accounts, loaded_aliases)
        else:
            # Check redelivery expiry on read-only claim_state / rotation_state if needed.
            clock = datetime.now(UTC)
            changed = False
            for p, r in state.payments.items():
                if expire_claim_redelivery(r, clock) and json.dumps(r.get("claim")) != before_claims.get(p):
                    changed = True
            for h, a in state.accounts.items():
                if expire_rotation_redelivery(a, clock) and json.dumps(a.rotation) != before_rots.get(h):
                    changed = True
            if changed:
                self._sql_persist_diff(state, loaded_accounts, loaded_aliases)
        return result

    # ── Transactional per-key async KV fallback (`storage.transaction`) ───────

    async def _kv_apply(self, puts: dict[str, str], deletes: list[str]) -> None:
        """Apply normalized KV mutations atomically inside `storage.transaction`."""
        storage = self.ctx.storage
        ordered_puts = dict(sorted(puts.items(), key=lambda kv: _kv_put_order(kv[0])))
        uniq_deletes = [k for k in dict.fromkeys(deletes) if k not in ordered_puts]
        if not ordered_puts and not uniq_deletes:
            return

        async def _write_ops(txn: Any) -> None:
            if ordered_puts:
                put_fn = txn.put
                if _supports_batch_put(put_fn) and len(ordered_puts) <= 128:
                    await put_fn(ordered_puts)
                else:
                    for k, v in ordered_puts.items():
                        await put_fn(k, v)
            if uniq_deletes and callable(getattr(txn, "delete", None)):
                for k in uniq_deletes:
                    await txn.delete(k)

        await storage.transaction(_write_ops)

    async def _ensure_kv_migrated(self) -> None:
        if getattr(self, "_kv_ready", False):
            return
        storage = self.ctx.storage
        ver = await storage.get(_KV_META_KEY)
        if str(ver or "") != _SCHEMA_VERSION:
            legacy_key, legacy_text = "", ""
            for candidate in (_STATE_KEY, _LEGACY_ALT_KEY):
                val = await storage.get(candidate)
                if val:
                    legacy_key, legacy_text = candidate, str(val)
                    break
            puts: dict[str, str] = {}
            if legacy_text:
                state = LedgerState.from_json(json.loads(legacy_text))
                for pid, rec in state.payments.items():
                    puts[_KV_PAY_PREFIX + pid] = json.dumps(rec)
                    if rec.get("kind") == "pack" and rec.get("tx"):
                        puts[_KV_TX_PREFIX + str(rec["tx"])] = pid
                for alias, pair in state.meter_aliases.items():
                    puts[_KV_ALIAS_PREFIX + alias] = json.dumps(list(pair))
                for holder, acc in state.accounts.items():
                    puts[_KV_ACCT_PREFIX + holder] = json.dumps(acc.to_json())
            puts[_KV_META_KEY] = _SCHEMA_VERSION
            deletes = [legacy_key] if legacy_key else []
            await self._kv_apply(puts, deletes)
        self._kv_ready = True

    async def _kv_load_holder(self, state: LedgerState, holder: str) -> None:
        if not holder:
            return
        storage = self.ctx.storage
        if holder not in state.meter_aliases:
            raw_a = await storage.get(_KV_ALIAS_PREFIX + holder)
            if raw_a:
                t, m = json.loads(str(raw_a))
                state.meter_aliases[holder] = (str(t), str(m))
        targets = [holder]
        if holder in state.meter_aliases and state.meter_aliases[holder][0] != holder:
            targets.append(state.meter_aliases[holder][0])
        for name in targets:
            if name not in state.accounts:
                raw = await storage.get(_KV_ACCT_PREFIX + name)
                if raw:
                    state.accounts[name] = _Account.from_json(json.loads(str(raw)))
        for name in targets:
            acc = state.accounts.get(name)
            if acc is None:
                continue
            for gid in _reservation_pack_ids(acc):
                if gid and gid not in state.payments:
                    raw_p = await storage.get(_KV_PAY_PREFIX + gid)
                    if raw_p:
                        state.payments[gid] = json.loads(str(raw_p))
            if acc.issued_by:
                kind, _, ref = acc.issued_by.partition(":")
                if kind == "claim" and ref and ref not in state.payments:
                    raw_p = await storage.get(_KV_PAY_PREFIX + ref)
                    if raw_p:
                        state.payments[ref] = json.loads(str(raw_p))
                elif kind == "rotation" and ref and ref not in state.accounts:
                    raw_o = await storage.get(_KV_ACCT_PREFIX + ref)
                    if raw_o:
                        state.accounts[ref] = _Account.from_json(json.loads(str(raw_o)))

    async def _kv_list_prefix(self, prefix: str) -> dict[str, Any]:
        listed = await self.ctx.storage.list(prefix=prefix)
        return dict(listed.items()) if hasattr(listed, "items") else dict(listed)

    async def _kv_load_transfer_deps(self, state: LedgerState, src: str, dst: str) -> None:
        await self._kv_load_holder(state, src)
        await self._kv_load_holder(state, dst)
        for k, v in (await self._kv_list_prefix(_KV_ALIAS_PREFIX)).items():
            t, m = json.loads(str(v))
            if str(t) == src:
                state.meter_aliases[k.removeprefix(_KV_ALIAS_PREFIX)] = (str(t), str(m))
        for k, v in (await self._kv_list_prefix(_KV_PAY_PREFIX)).items():
            rec = json.loads(str(v))
            if rec.get("holder") == src:
                state.payments[k.removeprefix(_KV_PAY_PREFIX)] = rec

    async def _run_kv_txn(self, spec: RpcSpec, bound: list[Any]) -> Any:
        await self._ensure_kv_migrated()
        storage = self.ctx.storage
        if spec.scope == "prune":
            clock = int(bound[1]) if int(bound[1]) else _unix_now()
            clock_iso = _now_iso(datetime.fromtimestamp(clock, UTC))
            retention = int(bound[0])
            pay_rows = await self._kv_list_prefix(_KV_PAY_PREFIX)
            acct_cache: dict[str, tuple[set[str], bool]] = {}
            to_delete: list[str] = []
            pruned = 0
            for key, raw in pay_rows.items():
                pid = key.removeprefix(_KV_PAY_PREFIX)
                rec = json.loads(str(raw))
                refs: set[str] = set()
                protect_legacy = False
                holder = str(rec.get("holder") or "")
                if rec.get("kind") in ("pack", "monthly") and holder:
                    raw_a = await storage.get(_KV_ALIAS_PREFIX + holder)
                    live = str(json.loads(str(raw_a))[0]) if raw_a else holder
                    if live not in acct_cache:
                        raw_acc = await storage.get(_KV_ACCT_PREFIX + live)
                        acct_cache[live] = (
                            account_protected_payments(_Account.from_json(json.loads(str(raw_acc))), clock_iso)
                            if raw_acc else (set(), False)
                        )
                    refs, protect_legacy = acct_cache[live]
                if is_payment_prunable(pid, rec, clock=clock,
                                       retention_seconds=retention,
                                       referenced_grants=refs,
                                       protect_legacy_monthly=protect_legacy):
                    to_delete.append(key)
                    if rec.get("kind") == "pack" and rec.get("tx"):
                        to_delete.append(_KV_TX_PREFIX + str(rec["tx"]))
                    pruned += 1
            if to_delete:
                await self._kv_apply({}, to_delete)
            return pruned

        state = LedgerState(reservation_ttl_seconds=self._reservation_ttl())
        scope = spec.scope
        if scope in ("account", "release", "release_read", "balance"):
            await self._kv_load_holder(state, str(bound[0]))
        elif scope == "payment":
            raw = await storage.get(_KV_PAY_PREFIX + str(bound[0]))
            if raw:
                state.payments[str(bound[0])] = json.loads(str(raw))
        elif scope == "note_claim_shown":
            raw = await storage.get(_KV_PAY_PREFIX + str(bound[0]))
            if raw:
                rec = json.loads(str(raw))
                state.payments[str(bound[0])] = rec
                if isinstance(rec.get("claim"), dict) and rec["claim"].get("holder"):
                    await self._kv_load_holder(state, str(rec["claim"]["holder"]))
        elif scope in ("credit", "set_monthly"):
            await self._kv_load_holder(state, str(bound[0]))
            pid = str(bound[1] if scope == "credit" else bound[2])
            raw = await storage.get(_KV_PAY_PREFIX + pid)
            if raw:
                state.payments[pid] = json.loads(str(raw))
        elif scope == "fund_claim":
            await self._kv_load_holder(state, str(bound[0]))
            for pid in (str(bound[1]), str(bound[2])):
                raw = await storage.get(_KV_PAY_PREFIX + pid)
                if raw:
                    state.payments[pid] = json.loads(str(raw))
        elif scope == "transfer":
            await self._kv_load_transfer_deps(state, str(bound[0]), str(bound[1]))
        elif scope == "reissue_claim":
            pid, new_holder = str(bound[0]), str(bound[1])
            raw = await storage.get(_KV_PAY_PREFIX + pid)
            if raw:
                rec = json.loads(str(raw))
                state.payments[pid] = rec
                old = str((rec.get("claim") or {}).get("holder") or "")
                if old:
                    await self._kv_load_transfer_deps(state, old, new_holder)
                else:
                    await self._kv_load_holder(state, new_holder)
        elif scope == "reissue_rotation":
            holder, previous, new_holder = str(bound[0]), str(bound[1]), str(bound[2])
            await self._kv_load_holder(state, holder)
            if previous:
                await self._kv_load_transfer_deps(state, previous, new_holder)
            else:
                await self._kv_load_holder(state, new_holder)
        elif scope == "reversal":
            tx = str(bound[0])
            pid = await storage.get(_KV_TX_PREFIX + tx)
            if pid:
                raw = await storage.get(_KV_PAY_PREFIX + str(pid))
                if raw:
                    rec = json.loads(str(raw))
                    state.payments[str(pid)] = rec
                    if rec.get("holder"):
                        await self._kv_load_holder(state, str(rec["holder"]))

        loaded_accounts = set(state.accounts)
        loaded_aliases = set(state.meter_aliases)
        before_res = {h: len(a.reservations) for h, a in state.accounts.items()}

        result = _invoke_state(state, spec, bound)

        reaped = any(len(a.reservations) != before_res.get(h, 0) for h, a in state.accounts.items())
        if spec.mutates or reaped:
            clock = datetime.now(UTC)
            for rec in state.payments.values():
                expire_claim_redelivery(rec, clock)
            for acc in state.accounts.values():
                expire_rotation_redelivery(acc, clock)
            puts: dict[str, str] = {}
            for pid, rec in state.payments.items():
                puts[_KV_PAY_PREFIX + pid] = json.dumps(rec)
                if rec.get("kind") == "pack" and rec.get("tx"):
                    puts[_KV_TX_PREFIX + str(rec["tx"])] = pid
            for alias, pair in state.meter_aliases.items():
                puts[_KV_ALIAS_PREFIX + alias] = json.dumps(list(pair))
            for holder, acc in state.accounts.items():
                puts[_KV_ACCT_PREFIX + holder] = json.dumps(acc.to_json())
            deletes = [
                *(_KV_ACCT_PREFIX + h for h in loaded_accounts - set(state.accounts)),
                *(_KV_ALIAS_PREFIX + a for a in loaded_aliases - set(state.meter_aliases)),
            ]
            await self._kv_apply(puts, deletes)
        return result

    # ── Plain non-transactional KV fallback (single-key atomic put) ───────────

    async def _run_kv_single(self, spec: RpcSpec, bound: list[Any]) -> Any:
        """Persist the entire ledger in a single atomic `storage.put` call when
        neither `.sql` nor `storage.transaction` is available (zero partial-write window).
        """
        storage = self.ctx.storage
        raw = await storage.get(_STATE_KEY)
        if not raw:
            raw = await storage.get(_LEGACY_ALT_KEY)
        state = LedgerState.from_json(json.loads(str(raw))) if raw else LedgerState()
        state.reservation_ttl_seconds = self._reservation_ttl()
        before_res = {h: len(a.reservations) for h, a in state.accounts.items()}
        result = _invoke_state(state, spec, bound)
        reaped = any(len(a.reservations) != before_res.get(h, 0) for h, a in state.accounts.items())
        if spec.mutates or reaped:
            state.expire_redelivery()
            await storage.put(_STATE_KEY, json.dumps(state.to_json()))
        return result

    # ── Legacy single-blob fallback (for minimal KV-only test Sql stubs) ──────

    def _stored(self) -> LedgerState:
        text = self._get(_STATE_KEY)
        state = LedgerState.from_json(json.loads(text)) if text else LedgerState()
        state.reservation_ttl_seconds = self._reservation_ttl()
        return state

    def _save(self, state: LedgerState) -> None:
        state.expire_redelivery()
        self._put(_STATE_KEY, json.dumps(state.to_json()))

    def _run_legacy_kv_sql(self, spec: RpcSpec, bound: list[Any]) -> Any:
        state = self._stored()
        before_res = {h: len(a.reservations) for h, a in state.accounts.items()}
        result = _invoke_state(state, spec, bound)
        reaped = any(len(a.reservations) != before_res.get(h, 0) for h, a in state.accounts.items())
        if spec.mutates or reaped:
            self._save(state)
        return result

    # ── Shared RPC dispatcher ─────────────────────────────────────────────────

    async def _dispatch(self, spec: RpcSpec, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        bound, encoded = bind_rpc_args(spec, args, kwargs, for_do=True)
        coerced = [
            (bound[i] if spec.name in ("save_claim", "save_rotation") and i == 1
             else spec.coercers[i](bound[i]))
            for i in range(len(bound))
        ]
        mode = self._storage_mode()
        if mode == "sqlite":
            result = self._run_sqlite(spec, coerced)
        elif mode == "kv_txn":
            result = await self._run_kv_txn(spec, coerced)
        elif mode == "kv_single":
            result = await self._run_kv_single(spec, coerced)
        else:
            result = self._run_legacy_kv_sql(spec, coerced)
        return _to_wire(spec, result, encoded=encoded)

    # ── Authoritative key_state rows (MODEL-619) ──────────────────────────────

    async def key_state(self, fingerprint: str, encoded: bool = False) -> Any:
        text = await self._kv_get(_KEY_STATE_PREFIX + key_state_name(fingerprint))
        data = json.loads(text) if text else None
        return json.dumps(data) if encoded else data

    async def save_key_state(self, fingerprint: str, data: Any) -> None:
        record = json.loads(data) if isinstance(data, str) else dict(data)
        await self._kv_put(_KEY_STATE_PREFIX + key_state_name(fingerprint), json.dumps(record))

    async def create_key_state(self, fingerprint: str, data: Any) -> bool:
        name = _KEY_STATE_PREFIX + key_state_name(fingerprint)
        if await self._kv_get(name):
            return False
        record = json.loads(data) if isinstance(data, str) else dict(data)
        await self._kv_put(name, json.dumps(record))
        return True

    async def retire_key_state(self, fingerprint: str, reason: str) -> None:
        name = _KEY_STATE_PREFIX + key_state_name(fingerprint)
        text = await self._kv_get(name)
        await self._kv_put(name, json.dumps(
            retired_key_state(json.loads(text) if text else None, str(reason))))

    async def set_key_tier(self, fingerprint: str, tier: str, encoded: bool = False) -> Any:
        name = _KEY_STATE_PREFIX + key_state_name(fingerprint)
        text = await self._kv_get(name)
        row = tiered_key_state(json.loads(text) if text else None, str(tier))
        if row is not None:
            await self._kv_put(name, json.dumps(row))
        return json.dumps(row) if encoded else row

    # ── Atomic rate-limit counters (MODEL-681) ────────────────────────────────

    def _rate_limit_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_rl_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._rl_lock = lock
        return lock

    async def consume_rate_limit(
        self,
        identifier: str,
        day_bucket: str,
        minute_bucket: str,
        daily_limit: int | None,
        burst_limit: int | None,
        now_iso: str,
        encoded: bool = False,
    ) -> Any:
        mode = self._storage_mode()
        if mode == "sqlite":
            self._ensure_sqlite_tables()
            outcome = credits_ratelimit.consume_sqlite(
                self.ctx.storage,
                str(identifier), str(day_bucket), str(minute_bucket),
                daily_limit, burst_limit, str(now_iso),
                one_row=_one_row, cell=_cell,
            )
        elif mode == "kv_txn":
            outcome = await credits_ratelimit.consume_kv_txn(
                self.ctx.storage, self._rate_limit_lock(),
                str(identifier), str(day_bucket), str(minute_bucket),
                daily_limit, burst_limit, str(now_iso),
                supports_batch_put=_supports_batch_put,
            )
        elif mode == "kv_single":
            outcome = await credits_ratelimit.consume_kv_single(
                self.ctx.storage, self._rate_limit_lock(),
                str(identifier), str(day_bucket), str(minute_bucket),
                daily_limit, burst_limit, str(now_iso),
            )
        else:
            outcome = credits_ratelimit.consume_legacy_kv_sql(
                self._get, self._put,
                str(identifier), str(day_bucket), str(minute_bucket),
                daily_limit, burst_limit, str(now_iso),
            )
        return json.dumps(outcome) if encoded else outcome

    # ── Serialized billing flows ──────────────────────────────────────────────

    async def claim_purchase(self, session_id: str, now: str) -> str:
        from access_billing import claim_from_env

        async def claim():
            return await claim_from_env(self, self.env, str(session_id), str(now))

        return await self.ctx.blockConcurrencyWhile(claim)

    async def rotate_key(self, current_key: str, now: str, retry_token: str = "") -> str:
        from access_billing import rotate_from_env

        async def rotate():
            return await rotate_from_env(self, self.env, str(current_key), str(now),
                                         retry_token=str(retry_token or ""))

        return await self.ctx.blockConcurrencyWhile(rotate)


def _make_do_method(spec: RpcSpec):
    async def method(self: CreditsObject, *args: Any, **kwargs: Any) -> Any:
        return await self._dispatch(spec, args, kwargs)

    method.__name__ = spec.name
    if spec.do_sig is not None:
        method.__signature__ = spec.do_sig  # type: ignore[attr-defined]
    return method


for _spec in RPC_SPECS:
    setattr(CreditsObject, _spec.name, _make_do_method(_spec))
