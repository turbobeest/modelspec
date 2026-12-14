"""Atomic rate-limit counter storage for `CreditsObject` and `MemoryLedger` (MODEL-681).

Replaces non-atomic Workers KV read-modify-write counters with single-turn
atomic check-and-increment operations inside the `CREDITS` Durable Object.
Supports every `CreditsObject` storage mode:
- `sqlite`: `rate_limit_counters` table inside `transactionSync`
- `kv_txn`: normalized `rl:*` keys inside `storage.transaction`
- `kv_single` / `legacy_kv_sql`: single-key atomic JSON map (`rate_limits`)
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from kv_value import absent

DAY_SCOPE = "daily"
BURST_SCOPE = "burst"

_KV_PREFIX = "rl:"
_SINGLE_KEY = "rate_limits"
_PRUNE_BATCH = 256
#: Matches `access_limits._DAY_TTL` (kept one full day past UTC midnight reset)
#: and `access_limits._MINUTE_TTL` (resetting on the UTC minute).
_DAY_RETENTION_DAYS = 2
_MINUTE_RETENTION_SECONDS = 60


def counter_key(identifier: str, scope: str, bucket: str) -> str:
    """Counter name matching `access_limits.counter_name`."""
    return f"count:{identifier}:{scope}:{bucket}"


def normalize_limit(raw: Any) -> int | None:
    """Normalize a limit across Python (`None` / `int`) and Workers RPC (`-1` / `jsnull`)."""
    if absent(raw):
        return None
    val = int(raw)
    return None if val < 0 else val


def _parse_utc(now_iso: str) -> datetime:
    text = str(now_iso or "").strip()
    if not text:
        return datetime.now(UTC)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_seconds(moment: datetime) -> str:
    """UTC RFC3339 timestamp at whole-second precision for lexicographic expiry checks."""
    return moment.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bucket_expiries(day_bucket: str, minute_bucket: str, now_dt: datetime) -> tuple[str, str]:
    try:
        day_start = datetime.strptime(day_bucket, "%Y-%m-%d").replace(tzinfo=UTC)
        day_exp = day_start + timedelta(days=_DAY_RETENTION_DAYS)
    except ValueError:
        day_exp = now_dt + timedelta(days=_DAY_RETENTION_DAYS)
    try:
        min_start = datetime.strptime(minute_bucket, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)
        min_exp = min_start + timedelta(seconds=_MINUTE_RETENTION_SECONDS)
    except ValueError:
        min_exp = now_dt + timedelta(seconds=_MINUTE_RETENTION_SECONDS)
    return _iso_seconds(day_exp), _iso_seconds(min_exp)


def _decide(
    day_used: int,
    min_used: int,
    daily_limit: int | None,
    burst_limit: int | None,
) -> dict[str, Any]:
    """Check daily limit first, then burst limit; increment both only when allowed."""
    if daily_limit is not None and day_used >= daily_limit:
        return {
            "allowed": False,
            "day_used": day_used,
            "minute_used": min_used,
            "refused_scope": DAY_SCOPE,
        }
    if burst_limit is not None and min_used >= burst_limit:
        return {
            "allowed": False,
            "day_used": day_used,
            "minute_used": min_used,
            "refused_scope": BURST_SCOPE,
        }
    return {
        "allowed": True,
        "day_used": day_used + 1,
        "minute_used": min_used + 1,
        "refused_scope": None,
    }


def _load_map(raw: Any) -> dict[str, tuple[int, str]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, tuple[int, str]] = {}
    for key, entry in parsed.items():
        if isinstance(entry, dict) and "used" in entry and "expires_at" in entry:
            try:
                out[str(key)] = (max(0, int(entry["used"])), str(entry["expires_at"]))
            except (TypeError, ValueError):
                continue
    return out


def _dump_map(counters: dict[str, tuple[int, str]]) -> str:
    return json.dumps({
        key: {"used": used, "expires_at": exp}
        for key, (used, exp) in counters.items()
    })


def consume_in_map(
    counters: dict[str, tuple[int, str]],
    identifier: str,
    day_bucket: str,
    minute_bucket: str,
    daily_limit: int | None,
    burst_limit: int | None,
    now_iso: str,
) -> tuple[dict[str, Any], bool]:
    """Atomic check-and-increment over an in-memory counter map."""
    now_dt = _parse_utc(now_iso)
    now_cutoff = _iso_seconds(now_dt)
    d_lim = normalize_limit(daily_limit)
    b_lim = normalize_limit(burst_limit)
    day_key = counter_key(identifier, DAY_SCOPE, day_bucket)
    min_key = counter_key(identifier, BURST_SCOPE, minute_bucket)
    day_exp, min_exp = _bucket_expiries(day_bucket, minute_bucket, now_dt)

    expired = [k for k, (_, exp) in counters.items() if exp <= now_cutoff][:_PRUNE_BATCH]
    for k in expired:
        counters.pop(k, None)

    day_entry = counters.get(day_key)
    day_used = day_entry[0] if (day_entry is not None and day_entry[1] > now_cutoff) else 0
    min_entry = counters.get(min_key)
    min_used = min_entry[0] if (min_entry is not None and min_entry[1] > now_cutoff) else 0

    outcome = _decide(day_used, min_used, d_lim, b_lim)
    if outcome["allowed"]:
        counters[day_key] = (outcome["day_used"], day_exp)
        counters[min_key] = (outcome["minute_used"], min_exp)
        return outcome, True
    return outcome, bool(expired)


def ensure_sqlite_table(sql: Any) -> None:
    """Create the `rate_limit_counters` table and expiry index if absent."""
    sql.exec(
        "CREATE TABLE IF NOT EXISTS rate_limit_counters ("
        "counter_key TEXT PRIMARY KEY, used INTEGER NOT NULL, expires_at TEXT NOT NULL)"
    )
    sql.exec(
        "CREATE INDEX IF NOT EXISTS idx_rate_limit_counters_expires "
        "ON rate_limit_counters (expires_at)"
    )


def consume_sqlite(
    storage: Any,
    identifier: str,
    day_bucket: str,
    minute_bucket: str,
    daily_limit: int | None,
    burst_limit: int | None,
    now_iso: str,
    *,
    one_row: Any,
    cell: Any,
) -> dict[str, Any]:
    """Atomic prune + read + check + upsert in SQLite inside `transactionSync`."""
    now_dt = _parse_utc(now_iso)
    now_cutoff = _iso_seconds(now_dt)
    d_lim = normalize_limit(daily_limit)
    b_lim = normalize_limit(burst_limit)
    day_key = counter_key(identifier, DAY_SCOPE, day_bucket)
    min_key = counter_key(identifier, BURST_SCOPE, minute_bucket)
    day_exp, min_exp = _bucket_expiries(day_bucket, minute_bucket, now_dt)
    sql = storage.sql
    result: dict[str, Any] = {}

    def _tx() -> None:
        sql.exec(
            "DELETE FROM rate_limit_counters WHERE counter_key IN ("
            "SELECT counter_key FROM rate_limit_counters "
            "WHERE expires_at <= ? ORDER BY expires_at ASC LIMIT ?)",
            now_cutoff, _PRUNE_BATCH,
        )
        day_row = one_row(sql.exec(
            "SELECT used FROM rate_limit_counters WHERE counter_key = ? AND expires_at > ?",
            day_key, now_cutoff,
        ))
        min_row = one_row(sql.exec(
            "SELECT used FROM rate_limit_counters WHERE counter_key = ? AND expires_at > ?",
            min_key, now_cutoff,
        ))
        day_used = max(0, int(cell(day_row, "used", 0) or 0)) if day_row is not None else 0
        min_used = max(0, int(cell(min_row, "used", 0) or 0)) if min_row is not None else 0
        outcome = _decide(day_used, min_used, d_lim, b_lim)
        if outcome["allowed"]:
            sql.exec(
                "INSERT OR REPLACE INTO rate_limit_counters (counter_key, used, expires_at) "
                "VALUES (?, ?, ?)",
                day_key, outcome["day_used"], day_exp,
            )
            sql.exec(
                "INSERT OR REPLACE INTO rate_limit_counters (counter_key, used, expires_at) "
                "VALUES (?, ?, ?)",
                min_key, outcome["minute_used"], min_exp,
            )
        result.update(outcome)

    tx_sync = getattr(storage, "transactionSync", None)
    if callable(tx_sync):
        tx_sync(_tx)
    else:
        _tx()
    return result


async def consume_kv_txn(
    storage: Any,
    lock: asyncio.Lock,
    identifier: str,
    day_bucket: str,
    minute_bucket: str,
    daily_limit: int | None,
    burst_limit: int | None,
    now_iso: str,
    *,
    supports_batch_put: Any,
) -> dict[str, Any]:
    """Atomic check-and-increment over transactional DO KV (`storage.transaction`)."""
    now_dt = _parse_utc(now_iso)
    now_cutoff = _iso_seconds(now_dt)
    d_lim = normalize_limit(daily_limit)
    b_lim = normalize_limit(burst_limit)
    day_key = _KV_PREFIX + counter_key(identifier, DAY_SCOPE, day_bucket)
    min_key = _KV_PREFIX + counter_key(identifier, BURST_SCOPE, minute_bucket)
    day_exp, min_exp = _bucket_expiries(day_bucket, minute_bucket, now_dt)

    async with lock:
        expired_keys: list[str] = []
        list_fn = getattr(storage, "list", None)
        if callable(list_fn):
            listed = await list_fn(prefix=_KV_PREFIX)
            items = listed.items() if hasattr(listed, "items") else dict(listed).items()
            for k, raw in items:
                if len(expired_keys) >= _PRUNE_BATCH:
                    break
                key_str = str(k)
                if key_str in (day_key, min_key):
                    continue
                try:
                    row = json.loads(str(raw))
                except (TypeError, ValueError):
                    expired_keys.append(key_str)
                    continue
                if not isinstance(row, dict) or str(row.get("expires_at") or "") <= now_cutoff:
                    expired_keys.append(key_str)

        result: dict[str, Any] = {}

        async def _tx(txn: Any) -> None:
            def _parse_used(raw: Any) -> int:
                if not raw:
                    return 0
                try:
                    row = json.loads(str(raw))
                except (TypeError, ValueError):
                    return 0
                if not isinstance(row, dict) or str(row.get("expires_at") or "") <= now_cutoff:
                    return 0
                return max(0, int(row.get("used") or 0))

            day_used = _parse_used(await txn.get(day_key))
            min_used = _parse_used(await txn.get(min_key))
            outcome = _decide(day_used, min_used, d_lim, b_lim)
            if expired_keys and callable(getattr(txn, "delete", None)):
                for k in expired_keys:
                    await txn.delete(k)
            if outcome["allowed"]:
                puts = {
                    day_key: json.dumps({"used": outcome["day_used"], "expires_at": day_exp}),
                    min_key: json.dumps({"used": outcome["minute_used"], "expires_at": min_exp}),
                }
                if supports_batch_put(txn.put):
                    await txn.put(puts)
                else:
                    for k, v in puts.items():
                        await txn.put(k, v)
            result.update(outcome)

        await storage.transaction(_tx)
        return result


async def consume_kv_single(
    storage: Any,
    lock: asyncio.Lock,
    identifier: str,
    day_bucket: str,
    minute_bucket: str,
    daily_limit: int | None,
    burst_limit: int | None,
    now_iso: str,
) -> dict[str, Any]:
    """Single-key atomic check-and-increment for plain non-transactional DO KV."""
    async with lock:
        counters = _load_map(await storage.get(_SINGLE_KEY))
        outcome, changed = consume_in_map(
            counters, identifier, day_bucket, minute_bucket,
            daily_limit, burst_limit, now_iso,
        )
        if changed:
            await storage.put(_SINGLE_KEY, _dump_map(counters))
        return outcome


def consume_legacy_kv_sql(
    get_fn: Any,
    put_fn: Any,
    identifier: str,
    day_bucket: str,
    minute_bucket: str,
    daily_limit: int | None,
    burst_limit: int | None,
    now_iso: str,
) -> dict[str, Any]:
    """Synchronous single-key check-and-increment for minimal `kv`-table SQL test stubs."""
    counters = _load_map(get_fn(_SINGLE_KEY))
    outcome, changed = consume_in_map(
        counters, identifier, day_bucket, minute_bucket,
        daily_limit, burst_limit, now_iso,
    )
    if changed:
        put_fn(_SINGLE_KEY, _dump_map(counters))
    return outcome
