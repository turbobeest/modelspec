"""MODEL-695 Part B (REV-9): consented outcome upload — rules, privacy, D1 SQL and Worker wiring.

Exercises `api/worker/src/outcome_service.py`, `api/worker/src/routes_outcomes.py`,
`api/worker/migrations/0001_outcomes.sql`, and `api/worker/src/entry.py` under
CPython using a real SQLite-backed D1 binding executing the committed migration.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import logging
import re
import sqlite3
import sys
import types
import typing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
MIGRATION_SQL = REPO_ROOT / "api" / "worker" / "migrations" / "0001_outcomes.sql"

for _path in (str(REPO_ROOT), str(WORKER_SRC)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import outcome_service as oc  # noqa: E402
import telemetry  # noqa: E402
from decision import contract  # noqa: E402
from ops_cli import outcome as local_outcome  # noqa: E402

SITE = frozenset({"https://modelspec.dev"})
NOW = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
PEPPER = b"outcome-pepper-secret-0123456789"
ADDRESS = "203.0.113.7"
SNAP_A = "snap_0123456789abcdef"
SNAP_B = "snap_fedcba9876543210"


@pytest.fixture(autouse=True)
def _fresh_memory():
    oc._memory.clear()
    yield
    oc._memory.clear()


# ── SQLite-backed D1 test binding ────────────────────────────────────────────

class _SQLitePreparedStatement:
    def __init__(self, conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._conn = conn
        self.sql = sql
        self.params = params

    def bind(self, *params: Any) -> _SQLitePreparedStatement:
        return type(self)(self._conn, self.sql, params)

    async def run(self) -> dict[str, Any]:
        cur = self._conn.execute(self.sql, self.params)
        self._conn.commit()
        return {"success": True, "meta": {"changes": cur.rowcount}}

    async def all(self) -> dict[str, Any]:
        cur = self._conn.execute(self.sql, self.params)
        return {"success": True, "results": [dict(row) for row in cur.fetchall()]}


class SQLiteD1Binding:
    """Cloudflare D1-compatible binding backed by in-memory SQLite."""

    def __init__(self, *, snapshots: tuple[str, ...] = (SNAP_A,)) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(MIGRATION_SQL.read_text(encoding="utf-8"))
        for snap in snapshots:
            self.conn.execute(
                "INSERT INTO published_snapshots (snapshot_id, published_on) VALUES (?, ?)",
                (snap, "2026-12-16"),
            )
        self.conn.commit()

    def prepare(self, sql: str) -> _SQLitePreparedStatement:
        return _SQLitePreparedStatement(self.conn, sql)

    async def batch(self, statements: list[_SQLitePreparedStatement]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        try:
            for stmt in statements:
                cur = self.conn.execute(stmt.sql, stmt.params)
                results.append({"success": True, "meta": {"changes": cur.rowcount}})
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return results

    def raw_rows(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM outcomes_raw ORDER BY id")
        return [dict(row) for row in cur.fetchall()]

    def aggregate_rows(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM outcomes_aggregates "
            "ORDER BY week_start, adopted_model, adopted_offering, task_kind, result"
        )
        return [dict(row) for row in cur.fetchall()]


class ExplodingDB:
    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        raise AssertionError(f"DB execute called while disabled: {sql}")

    async def execute_batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        raise AssertionError(f"DB batch called while disabled: {len(statements)} statements")

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        raise AssertionError(f"DB fetch_all called while disabled: {sql}")


class FailingD1Binding(SQLiteD1Binding):
    def __init__(self, *, fail_on: str) -> None:
        super().__init__()
        self._fail_on = fail_on

    def prepare(self, sql: str) -> _SQLitePreparedStatement:
        binding = self

        class _FailingStmt(_SQLitePreparedStatement):
            async def run(self):
                if binding._fail_on == "run":
                    raise RuntimeError("synthetic D1 run outage")
                return await super().run()

            async def all(self):
                if binding._fail_on == "all":
                    raise RuntimeError("synthetic D1 all outage")
                return await super().all()

        return _FailingStmt(self.conn, sql)

    async def batch(self, statements: list[_SQLitePreparedStatement]) -> list[dict[str, Any]]:
        if self._fail_on == "batch":
            raise RuntimeError("synthetic D1 batch outage")
        return await super().batch(statements)


def _record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "record_version": 1,
        "decision_id": "dec_0123456789abcdef01234567",
        "snapshot": SNAP_A,
        "contract_version": "3.0",
        "adopted_model": "anthropic/claude-sonnet-4-6",
        "adopted_offering": "anthropic",
        "was_leader": True,
        "in_best_band": True,
        "result": "success",
        "task_kind": "bug_fix",
        "latency_ms": 1200,
        "cost_usd": 0.042,
        "recorded_at": "2026-12-16",
        "cli_version": "0.3.0",
    }
    base.update(overrides)
    return base


def _store_on(binding: SQLiteD1Binding | None = None, *, pepper: bytes = PEPPER,
              known_snapshots: frozenset[str] = frozenset()) -> tuple[oc.Store, SQLiteD1Binding]:
    d1 = binding or SQLiteD1Binding()
    return oc.Store(
        enabled=True,
        db=oc.CloudflareD1(d1),
        pepper=pepper,
        known_snapshots=known_snapshots,
    ), d1


OFF = oc.Store(enabled=False, db=ExplodingDB(), pepper=b"")


def _submit(body: Any, *, store: oc.Store, address: str = ADDRESS,
            origin: str | None = None, now: datetime = NOW) -> oc.Outcome:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return asyncio.run(oc.submit(
        raw=raw, address=address, origin=origin,
        allowed_origins=SITE, store=store, now=now,
    ))


def _withdraw(body: Any, *, store: oc.Store, address: str = ADDRESS,
              origin: str | None = None, now: datetime = NOW) -> oc.Outcome:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return asyncio.run(oc.withdraw(
        raw=raw, address=address, origin=origin,
        allowed_origins=SITE, store=store, now=now,
    ))


# ── Worker startup / contract invariants ─────────────────────────────────────

def test_importing_the_service_draws_no_randomness() -> None:
    """Workers refuses entropy at startup; outcome_service must import without it."""
    tree = ast.parse((WORKER_SRC / "outcome_service.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr)):
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
                name = ast.unparse(call.func)
                assert not name.startswith(("secrets.", "os.urandom", "random.")), name


def test_task_kinds_match_decision_contract() -> None:
    assert set(oc.TASK_KINDS) == set(typing.get_args(contract.TaskType))
    assert set(oc.RESULTS) == set(local_outcome.RESULTS)


def test_shipped_wrangler_config_is_off_and_unbound() -> None:
    from pipeline.worker_flags import parse_jsonc

    config = parse_jsonc((REPO_ROOT / "api/worker/wrangler.jsonc").read_text(encoding="utf-8"))
    assert config["vars"]["OUTCOME_UPLOAD_ENABLED"] == "false"
    assert config["env"]["staging"]["vars"]["OUTCOME_UPLOAD_ENABLED"] == "false"
    assert "d1_databases" not in config
    assert "d1_databases" not in config["env"]["staging"]


def test_coarsen_record_drops_spec_hash_and_coarsens_precision() -> None:
    local = {
        "record_version": 1,
        "decision_id": "dec_0123456789abcdef01234567",
        "spec_hash": "sha256:" + "a" * 64,
        "snapshot": SNAP_A,
        "contract_version": "3.0",
        "adopted_model": "anthropic/claude-sonnet-4-6",
        "adopted_offering": "anthropic",
        "was_leader": True,
        "in_best_band": True,
        "result": "success",
        "task_kind": "bug_fix",
        "latency_ms": 1240,
        "cost_usd": 0.0427,
        "recorded_at": "2026-12-16T15:43Z",
        "cli_version": "0.3.0",
    }
    coarsened = oc.coarsen_record(local)
    assert "spec_hash" not in coarsened
    assert coarsened["recorded_at"] == "2026-12-16"
    assert coarsened["latency_ms"] == 1200
    assert coarsened["cost_usd"] == 0.043
    parsed = oc.parse_batch({"records": [coarsened]})
    assert isinstance(parsed, list) and len(parsed) == 1


# ── strict schema validation & spec_hash rejection ───────────────────────────

def test_valid_minimal_and_full_batches_parse() -> None:
    minimal = {
        "record_version": 1,
        "decision_id": "dec_0123456789abcdef01234567",
        "snapshot": SNAP_A,
        "adopted_model": "other",
        "result": "partial",
        "recorded_at": "2026-12-16",
    }
    parsed = oc.parse_batch({"records": [minimal, _record()]})
    assert isinstance(parsed, list) and len(parsed) == 2
    assert parsed[0].adopted_model == "other"
    assert parsed[0].task_kind is None
    assert parsed[1].cost_usd == 0.042


def test_spec_hash_is_explicitly_rejected() -> None:
    bad = _record(spec_hash="sha256:" + "0" * 64)
    outcome = _submit({"records": [bad]}, store=OFF)
    assert outcome.status == 400
    assert outcome.body["error"]["code"] == "invalid_request"
    assert "spec_hash" in outcome.body["error"]["message"]


def test_one_bad_record_rejects_entire_batch() -> None:
    store, d1 = _store_on()
    outcome = _submit({"records": [_record(), _record(prompt="secret user prompt")]}, store=store)
    assert outcome.status == 400
    assert outcome.body["error"]["code"] == "invalid_request"
    assert "records[1]" in outcome.body["error"]["message"]
    assert "secret user prompt" not in json.dumps(outcome.body)
    assert d1.raw_rows() == []


@pytest.mark.parametrize("payload, expected_status, fragment", [
    ([], 400, "JSON object"),
    ({}, 400, "missing required field"),
    ({"records": [_record()], "user_id": "u1"}, 400, "unknown field"),
    ({"records": "not-a-list"}, 400, "JSON array"),
    ({"records": []}, 400, "at least 1 record"),
    ({"records": [_record()] * (oc.MAX_BATCH_RECORDS + 1)}, 413, f"at most {oc.MAX_BATCH_RECORDS}"),
    ({"records": ["not-an-object"]}, 400, "JSON object"),
    ({"records": [_record(record_version=2)]}, 400, "record_version"),
    ({"records": [_record(record_version=True)]}, 400, "record_version"),
    ({"records": [_record(decision_id="dec_short")]}, 400, "decision_id"),
    ({"records": [_record(snapshot="snap_bad")]}, 400, "snapshot"),
    ({"records": [_record(snapshot=None)]}, 400, "snapshot"),
    ({"records": [_record(adopted_model="not-a-slug")]}, 400, "adopted_model"),
    ({"records": [_record(adopted_offering="Upper_Bad")]}, 400, "adopted_offering"),
    ({"records": [_record(was_leader=1)]}, 400, "was_leader"),
    ({"records": [_record(in_best_band="yes")]}, 400, "in_best_band"),
    ({"records": [_record(result="awesome")]}, 400, "result"),
    ({"records": [_record(task_kind="hacking")]}, 400, "task_kind"),
    ({"records": [_record(latency_ms=1250)]}, 400, "2 significant figures"),
    ({"records": [_record(latency_ms=True)]}, 400, "latency_ms"),
    ({"records": [_record(latency_ms=-10)]}, 400, "latency_ms"),
    ({"records": [_record(latency_ms=oc.MAX_LATENCY_MS + 1)]}, 400, "latency_ms"),
    ({"records": [_record(latency_ms=10**400)]}, 400, "latency_ms"),
    ({"records": [_record(cost_usd=0.0425)]}, 400, "2 significant figures"),
    ({"records": [_record(cost_usd=False)]}, 400, "cost_usd"),
    ({"records": [_record(cost_usd=-1.0)]}, 400, "cost_usd"),
    ({"records": [_record(cost_usd=oc.MAX_COST_USD + 1)]}, 400, "cost_usd"),
    ({"records": [_record(cost_usd=10**400)]}, 400, "cost_usd"),
    ({"records": [_record(recorded_at="2026-12-16T15:30Z")]}, 400, "day precision"),
    ({"records": [_record(recorded_at="2026-02-30")]}, 400, "valid calendar date"),
    ({"records": [_record(recorded_at="2026-06-18")]}, 400, "older than 180 days"),
    ({"records": [_record(recorded_at="2026-12-18")]}, 400, "more than 1 day in the future"),
    ({"records": [_record(recorded_at="2999-12-31")]}, 400, "more than 1 day in the future"),
    ({"records": [_record(cli_version="0.3.0+myhost.local")]}, 400, "cli_version"),
    ({"records": [_record(notes="free text")]}, 400, "unknown field"),
])
def test_invalid_batches_are_refused(payload: Any, expected_status: int, fragment: str) -> None:
    outcome = _submit(payload, store=OFF)
    assert outcome.status == expected_status
    assert fragment in outcome.body["error"]["message"]


def test_recorded_at_boundary_dates_accepted() -> None:
    # Exactly today - 180 days (2026-06-19) and today + 1 day (2026-12-17) are accepted.
    assert _submit({"records": [_record(recorded_at="2026-06-19")]}, store=OFF, now=NOW).status == 200
    assert _submit({"records": [_record(recorded_at="2026-12-17")]}, store=OFF, now=NOW).status == 200
    # 181 days old and +2 days future are refused with 400.
    assert _submit({"records": [_record(recorded_at="2026-06-18")]}, store=OFF, now=NOW).status == 400
    assert _submit({"records": [_record(recorded_at="2026-12-18")]}, store=OFF, now=NOW).status == 400


def test_oversized_and_malformed_bodies_are_refused() -> None:
    over = b"{" + b" " * oc.MAX_BODY_BYTES + b"}"
    assert _submit(over, store=OFF).status == 413
    assert _submit(b"{not json", store=OFF).status == 400
    assert asyncio.run(oc.submit(
        raw=None, address=ADDRESS, origin=None, allowed_origins=SITE, store=OFF, now=NOW,
    )).status == 413
    assert asyncio.run(oc.withdraw(
        raw=None, address=ADDRESS, origin=None, allowed_origins=SITE, store=OFF, now=NOW,
    )).status == 413


# ── disabled by default & fail-closed configuration ──────────────────────────

def test_disabled_answers_not_recorded_and_touches_nothing() -> None:
    outcome = _submit({"records": [_record()]}, store=OFF)
    assert outcome.status == 200
    assert outcome.body["status"] == "not_recorded"
    assert outcome.body["recorded"] is False
    assert outcome.body["accepted"] == 0
    assert outcome.body["receipt"] is None
    assert outcome.body["retention_days"] is None

    deleted = _withdraw({"receipts": ["ocr_20261216_" + "a" * 32]}, store=OFF)
    assert deleted.status == 404
    assert deleted.body["error"]["code"] == "receipt_not_found"


@pytest.mark.parametrize("store", [
    oc.Store(enabled=True, db=None, pepper=PEPPER),
    oc.Store(enabled=True, db=oc.CloudflareD1(SQLiteD1Binding()), pepper=b""),
    oc.Store(enabled=True, db=oc.CloudflareD1(SQLiteD1Binding()), pepper=b"short-15-bytes!"),
], ids=["no-db", "empty-pepper", "short-pepper"])
def test_enabled_without_db_or_valid_pepper_fails_closed(store: oc.Store) -> None:
    post = _submit({"records": [_record()]}, store=store)
    assert post.status == 503
    assert post.body["error"]["code"] == "outcome_store_unavailable"
    delete = _withdraw({"receipts": ["ocr_20261216_" + "a" * 32]}, store=store)
    assert delete.status == 503
    assert delete.body["error"]["code"] == "outcome_store_unavailable"


def test_pepper_decision_id_requires_min_length_and_is_keyed() -> None:
    dec = "dec_0123456789abcdef01234567"
    with pytest.raises(ValueError, match="OUTCOME_PEPPER"):
        oc.pepper_decision_id(b"too-short", dec)
    h1 = oc.pepper_decision_id(PEPPER, dec)
    h2 = oc.pepper_decision_id(b"different-pepper-secret-987654321", dec)
    assert len(h1) == 64 and re.fullmatch(r"[0-9a-f]{64}", h1)
    assert h1 == oc.pepper_decision_id(PEPPER, dec)
    assert h1 != h2
    assert dec not in h1


# ── end-to-end D1 storage, published snapshot check, shuffle & deletion ──────

def test_enabled_stores_peppered_rows_without_pii_or_raw_receipt() -> None:
    store, d1 = _store_on()
    dec_id = "dec_111122223333444455556666"
    outcome = _submit(
        {"records": [_record(decision_id=dec_id)]},
        store=store,
        origin="https://modelspec.dev",
    )
    assert outcome.status == 202
    assert outcome.body["status"] == "recorded"
    assert outcome.body["recorded"] is True
    assert outcome.body["accepted"] == 1
    assert outcome.body["retention_days"] == 180
    receipt = outcome.body["receipt"]
    assert oc.RECEIPT_RE.fullmatch(receipt)

    rows = d1.raw_rows()
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"id", *oc.STORED_FIELDS}
    assert "spec_hash" not in row
    assert "decision_id" not in row
    assert row["decision_id_hash"] == oc.pepper_decision_id(PEPPER, dec_id)
    assert row["receipt_hash"] == oc.hash_receipt(receipt)
    assert row["received_on"] == "2026-12-16"
    assert row["recorded_at"] == "2026-12-16"
    assert row["was_leader"] == 1 and row["in_best_band"] == 1
    assert row["latency_ms"] == 1200 and row["cost_usd"] == 0.042

    serialized = json.dumps(rows)
    for secret in (dec_id, receipt, ADDRESS, "203.0.113", "15:30", "modelspec.dev"):
        assert secret not in serialized, secret


def test_unpublished_snapshot_refuses_entire_batch() -> None:
    store, d1 = _store_on()
    outcome = _submit(
        {"records": [_record(snapshot=SNAP_A), _record(snapshot=SNAP_B)]},
        store=store,
    )
    assert outcome.status == 400
    assert outcome.body["error"]["code"] == "unknown_snapshot"
    assert d1.raw_rows() == []

    # When SNAP_B is known (e.g. loaded isolate snapshot), the batch succeeds.
    store_with_known, d1_known = _store_on(known_snapshots=frozenset({SNAP_B}))
    ok = _submit(
        {"records": [_record(snapshot=SNAP_A), _record(snapshot=SNAP_B)]},
        store=store_with_known,
    )
    assert ok.status == 202
    assert len(d1_known.raw_rows()) == 2


def test_withdraw_deletes_only_matching_batches_and_handles_missing() -> None:
    store, d1 = _store_on()
    r1 = _submit({"records": [_record(adopted_model="lab/a"), _record(adopted_model="lab/a")]},
                 store=store, now=NOW).body["receipt"]
    r2 = _submit({"records": [_record(adopted_model="lab/b")]},
                 store=store, now=NOW + timedelta(minutes=1)).body["receipt"]
    r3 = _submit({"records": [_record(adopted_model="lab/c")]},
                 store=store, now=NOW + timedelta(minutes=2)).body["receipt"]
    assert len(d1.raw_rows()) == 4

    # Delete r1 (duplicated in list) and r3; r2 must survive untouched.
    deleted = _withdraw(
        {"receipts": [r1, r1, r3]},
        store=store,
        now=NOW + timedelta(minutes=3),
    )
    assert deleted.status == 200
    assert deleted.body["status"] == "deleted"
    assert deleted.body["recorded"] is False
    assert deleted.body["deleted_records"] == 3
    assert deleted.body["deleted_batches"] == 2
    assert [row["adopted_model"] for row in d1.raw_rows()] == ["lab/b"]

    # Deleting already-deleted receipt returns 404.
    again = _withdraw({"receipts": [r1]}, store=store, now=NOW + timedelta(minutes=4))
    assert again.status == 404
    assert again.body["error"]["code"] == "receipt_not_found"


@pytest.mark.parametrize("fail_on, action, expected_where", [
    ("all", "post", "outcome_service._verify_snapshots"),
    ("batch", "post", "outcome_service.submit.execute_batch"),
    ("run", "delete", "outcome_service.withdraw.execute"),
])
def test_d1_storage_outages_return_503_without_false_ack(
    caplog: pytest.LogCaptureFixture,
    fail_on: str,
    action: str,
    expected_where: str,
) -> None:
    d1 = FailingD1Binding(fail_on=fail_on)
    store = oc.Store(
        enabled=True,
        db=oc.CloudflareD1(d1),
        pepper=PEPPER,
        known_snapshots=frozenset() if fail_on == "all" else frozenset({SNAP_A}),
    )
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        if action == "post":
            resp = _submit({"records": [_record(snapshot=SNAP_B if fail_on == "all" else SNAP_A)]},
                           store=store)
            assert resp.status == 503
            assert resp.body["error"]["code"] == "outcome_store_unavailable"
            assert "receipt" not in resp.body
        else:
            resp = _withdraw({"receipts": ["ocr_20261216_" + "a" * 32]}, store=store)
            assert resp.status == 503
            assert resp.body["error"]["code"] == "outcome_store_unavailable"
            assert resp.body.get("status") != "deleted"

    telemetry_records = [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == telemetry.LOGGER_NAME
    ]
    assert len(telemetry_records) == 1
    assert telemetry_records[0]["event"] == "outcome_store_unavailable"
    assert telemetry_records[0]["where"] == expected_where
    assert telemetry_records[0]["error_code"] == "outcome_store_unavailable"
    assert telemetry_records[0]["exc_type"] == "RuntimeError"


# ── 180-day raw retention & k-anonymity weekly aggregation ───────────────────

def test_180_day_prune_deletes_expired_raw_rows_and_preserves_aggregates() -> None:
    store, d1 = _store_on()
    db = oc.CloudflareD1(d1)

    # 5 distinct batches x 4 records = 20 records in week 2026-12-14 (meets threshold).
    for i in range(5):
        batch = [_record(recorded_at="2026-12-16", result="success") for _ in range(4)]
        resp = _submit({"records": batch}, store=store, now=NOW + timedelta(minutes=i))
        assert resp.status == 202

    # Compute aggregates on 2026-12-16.
    maint_now = asyncio.run(oc.run_nightly_maintenance(db, now=NOW))
    assert maint_now["pruned_rows"] == 0
    assert maint_now["aggregate_cells"] == 1
    cell = maint_now["aggregates"][0]
    assert cell["week_start"] == "2026-12-14"
    assert cell["record_count"] == 20
    assert cell["distinct_batches"] == 5
    assert cell["total_cell_records"] == 20
    assert cell["rate"] == pytest.approx(1.0)

    # Day 179 (2027-06-13): raw rows still kept.
    day_179 = NOW + timedelta(days=179)
    assert asyncio.run(oc.prune_expired(db, now=day_179)) == 0
    assert len(d1.raw_rows()) == 20

    # Day 180 (2027-06-14): raw rows pruned, historical aggregate survives!
    day_180 = NOW + timedelta(days=180)
    maint_180 = asyncio.run(oc.run_nightly_maintenance(db, now=day_180))
    assert maint_180["pruned_rows"] == 20
    assert d1.raw_rows() == []
    assert len(d1.aggregate_rows()) == 1
    assert d1.aggregate_rows()[0]["week_start"] == "2026-12-14"
    assert d1.aggregate_rows()[0]["record_count"] == 20


def test_aggregates_enforce_20_records_and_5_distinct_batches() -> None:
    store, d1 = _store_on()
    db = oc.CloudflareD1(d1)

    # Cell A: 19 records across 5 distinct batches -> below 20 records -> SUPPRESSED.
    for i, count in enumerate((4, 4, 4, 4, 3)):
        batch = [_record(adopted_model="lab/too-few-records", recorded_at="2026-12-15")
                 for _ in range(count)]
        assert _submit({"records": batch}, store=store, now=NOW + timedelta(minutes=i)).status == 202

    # Cell B: 20 records across 4 distinct batches -> below 5 batches -> SUPPRESSED.
    for i in range(4):
        batch = [_record(adopted_model="lab/too-few-batches", recorded_at="2026-12-15")
                 for _ in range(5)]
        assert _submit({"records": batch}, store=store,
                       now=NOW + timedelta(minutes=10 + i)).status == 202

    # Cell C: 20 success from 5 batches + 1 failure from 1 batch -> difference-attack
    # prevention: because `failure` is below threshold, emit ZERO rows for the entire
    # group so the 1 hidden failure cannot be inferred by subtracting 20 from 21.
    for i in range(5):
        batch = [_record(adopted_model="lab/mixed-leak", recorded_at="2026-12-15", result="success")
                 for _ in range(4)]
        if i == 0:
            batch.append(_record(adopted_model="lab/mixed-leak", recorded_at="2026-12-15", result="failure"))
        assert _submit({"records": batch}, store=store,
                       now=NOW + timedelta(minutes=20 + i)).status == 202

    # Cell D: BOTH success (20 records / 5 batches) AND failure (20 records / 5 batches)
    # independently pass both thresholds -> both rows emitted with rate 0.5 each.
    cell_d_receipts = []
    for i in range(5):
        batch = (
            [_record(adopted_model="lab/passing-both", recorded_at="2026-12-15", result="success")
             for _ in range(4)]
            + [_record(adopted_model="lab/passing-both", recorded_at="2026-12-15", result="failure")
               for _ in range(4)]
        )
        resp = _submit({"records": batch}, store=store, now=NOW + timedelta(minutes=30 + i))
        assert resp.status == 202
        cell_d_receipts.append(resp.body["receipt"])

    aggs = asyncio.run(oc.recompute_aggregates(db, now=NOW))
    assert [row["adopted_model"] for row in aggs] == ["lab/passing-both", "lab/passing-both"]
    by_result = {row["result"]: row for row in aggs}
    assert set(by_result) == {"success", "failure"}
    for res in ("success", "failure"):
        assert by_result[res]["record_count"] == 20
        assert by_result[res]["distinct_batches"] == 5
        assert by_result[res]["total_cell_records"] == 40
        assert by_result[res]["rate"] == pytest.approx(0.5)

    # Withdrawing 1 batch drops Cell D to 16 records / 4 batches -> both aggregate rows removed!
    assert _withdraw({"receipts": [cell_d_receipts[0]]}, store=store,
                     now=NOW + timedelta(minutes=40)).status == 200
    assert asyncio.run(oc.recompute_aggregates(db, now=NOW)) == []

    # SQLite CHECK constraints also prevent inserting below-threshold aggregates directly.
    with pytest.raises(sqlite3.IntegrityError):
        d1.conn.execute(
            "INSERT INTO outcomes_aggregates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2026-12-14", "lab/x", "", "", "success", 19, 5, 19, 1.0, "2026-12-16"),
        )
    with pytest.raises(sqlite3.IntegrityError):
        d1.conn.execute(
            "INSERT INTO outcomes_aggregates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("2026-12-14", "lab/x", "", "", "success", 20, 4, 20, 1.0, "2026-12-16"),
        )
    with pytest.raises(ValueError, match="thresholds cannot drop below"):
        asyncio.run(oc.recompute_aggregates(db, now=NOW, min_records=10))


# ── IP rate limiting (IPv4 & IPv6 /64, memory only) ──────────────────────────

def test_burst_rate_limit_in_memory_ipv4_and_ipv6_64() -> None:
    for _ in range(oc.BURST_LIMIT):
        assert _submit({"records": [_record()]}, store=OFF).status == 200
    refused = _submit({"records": [_record()]}, store=OFF)
    assert refused.status == 429
    assert refused.headers["retry-after"] == "60"
    assert all(ADDRESS not in key for key in oc._memory)

    # Another minute or another IP succeeds.
    assert _submit({"records": [_record()]}, store=OFF, address="198.51.100.9").status == 200
    assert _submit({"records": [_record()]}, store=OFF, now=NOW + timedelta(minutes=1)).status == 200

    # IPv6 /64 bucketing shares one bucket.
    for i in range(oc.BURST_LIMIT):
        assert _submit({"records": [_record()]}, store=OFF,
                       address=f"2001:db8:1:2::{i + 1}").status == 200
    assert _submit({"records": [_record()]}, store=OFF, address="2001:db8:1:2::ff").status == 429


# ── Worker entry point wiring & OpenAPI parity ───────────────────────────────

class _Response:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers or {}

    def json(self):
        return json.loads(self.body)


@pytest.fixture(scope="module")
def entry():
    saved = {name: sys.modules.get(name) for name in ("js", "workers")}
    js = types.ModuleType("js")

    async def _no_fetch(url):  # pragma: no cover
        raise AssertionError(f"unexpected fetch of {url}")

    js.fetch = _no_fetch
    workers = types.ModuleType("workers")
    workers.Response = _Response
    workers.WorkerEntrypoint = type("WorkerEntrypoint", (), {})
    sys.modules["js"], sys.modules["workers"] = js, workers
    try:
        spec = importlib.util.spec_from_file_location(
            "modelspec_worker_entry_outcomes", WORKER_SRC / "entry.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class _Request:
    def __init__(self, method: str, body: Any = None, headers: dict[str, str] | None = None):
        self.url = "https://api.modelspec.test/v1/outcomes"
        self.method = method
        self._body = "" if body is None else json.dumps(body)
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.headers = types.SimpleNamespace(get=lambda name: self._headers.get(name.lower()))

    async def text(self):
        return self._body


def _call(entry, request, **env: Any) -> _Response:
    worker = entry.Default()
    worker.env = types.SimpleNamespace(
        BUILD_COMMIT="c0ffee", EXPORT_ORIGIN="https://modelspec.test", **env,
    )
    return asyncio.run(worker.fetch(request))


def test_worker_defaults_off_and_stores_when_enabled(entry) -> None:
    today_iso = datetime.now(UTC).date().isoformat()
    off = _call(
        entry,
        _Request("POST", {"records": [_record(recorded_at=today_iso)]},
                 {"CF-Connecting-IP": ADDRESS, "authorization": "Bearer live_ignored"}),
        OUTCOME_UPLOAD_ENABLED="false",
    )
    assert off.status == 200
    assert off.json()["status"] == "not_recorded"
    assert off.json()["service_commit"] == "c0ffee"

    d1 = SQLiteD1Binding()
    on = _call(
        entry,
        _Request("POST", {"records": [_record(recorded_at=today_iso)]},
                 {"CF-Connecting-IP": ADDRESS, "origin": "https://modelspec.dev"}),
        OUTCOME_UPLOAD_ENABLED="true",
        OUTCOMES=d1,
        OUTCOME_PEPPER="p" * 32,
    )
    assert on.status == 202
    assert on.headers["access-control-allow-origin"] == "https://modelspec.dev"
    assert len(d1.raw_rows()) == 1

    receipt = on.json()["receipt"]
    deleted = _call(
        entry,
        _Request("DELETE", {"receipts": [receipt]}, {"CF-Connecting-IP": ADDRESS}),
        OUTCOME_UPLOAD_ENABLED="true",
        OUTCOMES=d1,
        OUTCOME_PEPPER="p" * 32,
    )
    assert deleted.status == 200
    assert deleted.json()["status"] == "deleted"
    assert d1.raw_rows() == []


def test_worker_cors_preflight_methods_and_header_isolation(entry) -> None:
    ok = _call(entry, _Request("OPTIONS", headers={"origin": "https://modelspec.dev"}))
    assert ok.status == 204
    assert "DELETE" in ok.headers["access-control-allow-methods"]
    assert _call(entry, _Request("OPTIONS", headers={"origin": "https://evil.test"})).status == 403
    assert _call(entry, _Request("GET")).status == 405
    assert {"POST /v1/outcomes", "DELETE /v1/outcomes"} <= set(entry.ACCEPTED_ENDPOINTS)

    # No API key or request headers beyond origin and IP are ever read.
    service_src = (WORKER_SRC / "outcome_service.py").read_text(encoding="utf-8")
    assert "request.headers" not in service_src
    handler_src = (WORKER_SRC / "routes_outcomes.py").read_text(encoding="utf-8")
    read = set(re.findall(r'request\.headers\.get\("([^"]+)"\)', handler_src))
    assert read == {"origin", "CF-Connecting-IP", "x-modelspec-client-ip"}
    assert "access.gate" not in handler_src and "api_key" not in handler_src


def test_openapi_documents_outcomes_endpoints_and_schemas() -> None:
    spec = yaml.safe_load((REPO_ROOT / "api/worker/openapi.yaml").read_text(encoding="utf-8"))
    path = spec["paths"]["/v1/outcomes"]
    assert path["post"]["security"] == [{}]
    assert path["delete"]["security"] == [{}]
    assert path["post"]["x-modelspec-probe"] == "skip"
    assert path["delete"]["x-modelspec-probe"] == "skip"
    req_schema = oc.request_schema()
    jsonschema.validate(req_schema["examples"][0], req_schema)
    record_props = spec["components"]["schemas"]["OutcomeUploadRequest"]["properties"]["records"]["items"]["properties"]
    assert "spec_hash" not in record_props
    assert set(record_props) == set(oc.UPLOAD_FIELDS)
