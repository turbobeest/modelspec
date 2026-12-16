"""`POST` and `DELETE /v1/outcomes`: consented outcome upload (MODEL-695, REV-9).

Batched, coarsened outcome records telling ModelSpec whether a catalogued
recommendation was adopted and whether the task succeeded. No API key is
required and none is read: the caller's `Authorization` header never reaches
this module.

**Storage ships off.** `OUTCOME_UPLOAD_ENABLED` in `wrangler.jsonc` is
`"false"`, and while it is off a valid `POST` is answered `200 not_recorded`
and nothing is written anywhere (`DELETE` answers `404 receipt_not_found`).
Turning it on is Jamie's call, after the privacy statement covers it
(`docs/design/outcome-upload.md`). When it is on, batches go to a dedicated
Cloudflare D1 database (`OUTCOMES`), never to `ACCESS`, `DETERMINATIONS`,
`SIGNALS`, or `CREDITS`.

Privacy & abuse invariants (MODEL-695 approved decisions):
- `spec_hash` is dropped: refused on input and never stored.
- `decision_id` is never stored raw: it is keyed with HMAC-SHA256 using the
  Worker secret `OUTCOME_PEPPER` (minimum 16 bytes; fails closed with 503 if
  missing when enabled).
- Raw records are written in shuffled order at day precision (`recorded_at`
  and `received_on`), with `cost_usd` and `latency_ms` rounded to 2
  significant figures, and pruned after `RETENTION_DAYS` (180 days).
- Each accepted batch gets a random 128-bit receipt (`ocr_<YYYYMMDD>_<32 hex>`);
  only its SHA-256 (`receipt_hash`) is stored alongside the rows for
  `DELETE /v1/outcomes` and distinct-batch k-anonymity counts.
- Aggregates are computed only for cells with at least `MIN_AGGREGATE_RECORDS`
  (20) records from at least `MIN_AGGREGATE_BATCHES` (5) distinct batches.
- Abuse protection uses published-snapshot verification plus isolate-memory
  IP burst rate-limiting (never persisted), with no second issued-ID store.

Nothing here imports the Workers runtime or `sqlite3`; `tests/test_outcome_upload.py`
drives it under CPython with a SQLite-backed D1 stub.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

import body_json

SCHEMA_VERSION = "1.0"
RECORD_VERSION = 1
ENDPOINT_URL = "https://api.modelspec.dev/v1/outcomes"
PRIVACY_URL = "https://modelspec.dev/legal/privacy/"

RESULTS = ("success", "partial", "failure")
OTHER = "other"
#: Matches `decision.contract.TaskType` (pinned equal by tests/test_outcome_upload.py).
TASK_KINDS = (
    "new_feature",
    "bug_fix",
    "refactor",
    "test_writing",
    "docs",
    "migration",
    "performance",
    "security_fix",
    "review",
    "analysis",
    "data_transform",
    "config_infra",
)

#: Accepted fields on each uploaded outcome record. `spec_hash` is deliberately
#: omitted (MODEL-695 §4 decision 2a) and refused if present.
UPLOAD_FIELDS = (
    "record_version",
    "decision_id",
    "snapshot",
    "contract_version",
    "adopted_model",
    "adopted_offering",
    "was_leader",
    "in_best_band",
    "result",
    "task_kind",
    "latency_ms",
    "cost_usd",
    "recorded_at",
    "cli_version",
)
REQUIRED_RECORD_FIELDS = (
    "record_version",
    "decision_id",
    "snapshot",
    "adopted_model",
    "result",
    "recorded_at",
)

#: Columns stored in `outcomes_raw` (excluding internal autoincrement `id`).
#: `tests/test_legal.py` holds this tuple to the privacy disclosure once enabled.
STORED_FIELDS = (
    "receipt_hash",
    "received_on",
    "record_version",
    "decision_id_hash",
    "snapshot",
    "contract_version",
    "adopted_model",
    "adopted_offering",
    "was_leader",
    "in_best_band",
    "result",
    "task_kind",
    "latency_ms",
    "cost_usd",
    "recorded_at",
    "cli_version",
)

MAX_BODY_BYTES = 256 * 1024  # 256 KB (docs/design/outcome-upload.md §2)
MAX_BATCH_RECORDS = 500
MAX_DELETE_RECEIPTS = 500
MAX_LATENCY_MS = 86_400_000  # one day
MAX_COST_USD = 10_000.0
MAX_ID_LENGTH = 128
UPLOAD_SIGNIFICANT_FIGURES = 2

#: Approved retention and k-anonymity thresholds (Jamie, MODEL-695, 2026-12-16).
RETENTION_DAYS = 180
MIN_AGGREGATE_RECORDS = 20
MIN_AGGREGATE_BATCHES = 5

#: Minimum byte length for the server-side HMAC pepper (`OUTCOME_PEPPER`).
MIN_PEPPER_BYTES = 16
#: Per-address isolate-memory burst limit (batches per UTC minute).
BURST_LIMIT = 5

DECISION_ID_RE = re.compile(r"^dec_[0-9a-f]{24}$")
SNAPSHOT_RE = re.compile(r"^snap_[0-9a-f]{16}$")
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$")
PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CONTRACT_VERSION_RE = re.compile(r"^[0-9]{1,3}\.[0-9]{1,3}$")
CLI_VERSION_RE = re.compile(
    r"^[0-9]{1,4}(\.[0-9]{1,4}){1,3}((a|b|rc)[0-9]{1,4})?"
    r"(\.post[0-9]{1,4})?(\.dev[0-9]{1,4})?$"
)
RECORDED_AT_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
RECEIPT_RE = re.compile(r"^ocr_(\d{8})_([0-9a-f]{32})$")

HTTP_OK = 200
HTTP_ACCEPTED = 202
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503

ERRORS: dict[str, tuple[int, str]] = {
    "invalid_request": (
        HTTP_BAD_REQUEST,
        "Fix the body against the outcome upload schema and send it again.",
    ),
    "unknown_snapshot": (
        HTTP_BAD_REQUEST,
        "Every record must reference a published ModelSpec snapshot ID.",
    ),
    "origin_not_allowed": (
        HTTP_FORBIDDEN,
        "Send it from modelspec.dev, or from a client with no Origin header.",
    ),
    "receipt_not_found": (
        HTTP_NOT_FOUND,
        "Nothing is stored under those receipt(s); they were deleted or never kept.",
    ),
    "payload_too_large": (
        HTTP_PAYLOAD_TOO_LARGE,
        f"Keep the body under {MAX_BODY_BYTES} bytes and at most {MAX_BATCH_RECORDS} records.",
    ),
    "rate_limited": (
        HTTP_TOO_MANY_REQUESTS,
        "Wait retry_after seconds, then send it once.",
    ),
    "outcome_store_unavailable": (
        HTTP_SERVICE_UNAVAILABLE,
        "Returned when storage is not configured or when a storage read, write or delete fails. Retry later.",
    ),
}

_INSERT_RAW_SQL = (
    "INSERT INTO outcomes_raw ("
    "receipt_hash, received_on, record_version, decision_id_hash, snapshot, "
    "contract_version, adopted_model, adopted_offering, was_leader, in_best_band, "
    "result, task_kind, latency_ms, cost_usd, recorded_at, cli_version"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_DELETE_BY_RECEIPT_SQL = "DELETE FROM outcomes_raw WHERE receipt_hash = ?"

_CHECK_SNAPSHOT_SQL = "SELECT 1 AS ok FROM published_snapshots WHERE snapshot_id = ? LIMIT 1"

_PRUNE_EXPIRED_SQL = "DELETE FROM outcomes_raw WHERE received_on <= ?"

#: ISO week Monday (`YYYY-MM-DD`) in SQLite/D1 from a `YYYY-MM-DD` column.
_WEEK_START_EXPR = (
    "date(recorded_at, '-' || ((CAST(strftime('%w', recorded_at) AS INTEGER) + 6) % 7) || ' days')"
)

_DELETE_ACTIVE_AGGREGATES_SQL = "DELETE FROM outcomes_aggregates WHERE week_start >= ?"

_RECOMPUTE_AGGREGATES_SQL = f"""
WITH base AS (
    SELECT
        {_WEEK_START_EXPR} AS week_start,
        adopted_model,
        COALESCE(adopted_offering, '') AS adopted_offering,
        COALESCE(task_kind, '') AS task_kind,
        result,
        receipt_hash
    FROM outcomes_raw
    WHERE {_WEEK_START_EXPR} >= ?
),
all_results AS (
    SELECT
        week_start,
        adopted_model,
        adopted_offering,
        task_kind,
        result,
        COUNT(*) AS record_count,
        COUNT(DISTINCT receipt_hash) AS distinct_batches
    FROM base
    GROUP BY week_start, adopted_model, adopted_offering, task_kind, result
),
eligible_cells AS (
    -- Emit rows for a (week_start, model, offering, task_kind) group ONLY if
    -- EVERY outcome value present in that group independently passes both
    -- thresholds; otherwise emit zero rows so hidden counts cannot be inferred
    -- by subtracting visible counts from total_cell_records.
    SELECT
        week_start,
        adopted_model,
        adopted_offering,
        task_kind,
        SUM(record_count) AS total_cell_records
    FROM all_results
    GROUP BY week_start, adopted_model, adopted_offering, task_kind
    HAVING MIN(record_count) >= ? AND MIN(distinct_batches) >= ?
)
INSERT OR REPLACE INTO outcomes_aggregates (
    week_start,
    adopted_model,
    adopted_offering,
    task_kind,
    result,
    record_count,
    distinct_batches,
    total_cell_records,
    rate,
    updated_on
)
SELECT
    ar.week_start,
    ar.adopted_model,
    ar.adopted_offering,
    ar.task_kind,
    ar.result,
    ar.record_count,
    ar.distinct_batches,
    ec.total_cell_records,
    CAST(ar.record_count AS REAL) / ec.total_cell_records,
    ?
FROM all_results ar
JOIN eligible_cells ec
  ON ar.week_start = ec.week_start
 AND ar.adopted_model = ec.adopted_model
 AND ar.adopted_offering = ec.adopted_offering
 AND ar.task_kind = ec.task_kind
"""


@dataclass(frozen=True)
class Outcome:
    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UploadedRecord:
    """One validated upload record before peppering and storage."""

    record_version: int
    decision_id: str
    snapshot: str
    contract_version: str | None
    adopted_model: str
    adopted_offering: str | None
    was_leader: bool | None
    in_best_band: bool | None
    result: str
    task_kind: str | None
    latency_ms: int | None
    cost_usd: float | None
    recorded_at: str
    cli_version: str | None


class OutcomeDatabase(Protocol):
    """Minimal async SQL adapter over Cloudflare D1 (or a SQLite test double)."""

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int: ...

    async def execute_batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None: ...

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]: ...


def _to_py(value: Any) -> Any:
    to_py = getattr(value, "to_py", None)
    return to_py() if callable(to_py) else value


def _extract_changes(result: Any) -> int:
    data = _to_py(result)
    if isinstance(data, dict):
        meta = data.get("meta")
        if isinstance(meta, dict) and isinstance(meta.get("changes"), int):
            return int(meta["changes"])
    meta = getattr(result, "meta", None)
    if meta is not None:
        meta_py = _to_py(meta)
        if isinstance(meta_py, dict) and isinstance(meta_py.get("changes"), int):
            return int(meta_py["changes"])
        changes = getattr(meta, "changes", None)
        if isinstance(changes, int):
            return int(changes)
    return 0


def _extract_rows(result: Any) -> list[dict[str, Any]]:
    data = _to_py(result)
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return [dict(_to_py(row)) for row in data["results"]]
    results = getattr(result, "results", None)
    if results is not None:
        rows = _to_py(results)
        if isinstance(rows, list):
            return [dict(_to_py(row)) for row in rows]
    return []


class CloudflareD1:
    """Adapter around Cloudflare Workers D1 bindings (`env.OUTCOMES`)."""

    def __init__(self, binding: Any) -> None:
        self._binding = binding

    def _prepare(self, sql: str, params: tuple[Any, ...]) -> Any:
        stmt = self._binding.prepare(sql)
        return stmt.bind(*params) if params else stmt

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        result = await self._prepare(sql, params).run()
        return _extract_changes(result)

    async def execute_batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        if not statements:
            return
        prepared = [self._prepare(sql, params) for sql, params in statements]
        await self._binding.batch(prepared)

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        result = await self._prepare(sql, params).all()
        return _extract_rows(result)


@dataclass(frozen=True)
class Store:
    """What `submit` and `withdraw` need from the Worker, as plain values."""

    enabled: bool
    db: OutcomeDatabase | None
    pepper: bytes
    known_snapshots: frozenset[str] = frozenset()

    @property
    def ready(self) -> bool:
        return self.db is not None and len(self.pepper) >= MIN_PEPPER_BYTES


def enabled(value: object) -> bool:
    return str(value or "").strip().casefold() not in {"", "0", "false", "no", "off"}


def _envelope(**body: Any) -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "endpoint": "outcomes", **body}


def error(code: str, message: str, **extra: Any) -> Outcome:
    status = ERRORS[code][0]
    headers = {}
    if "retry_after" in extra:
        headers["retry-after"] = str(extra["retry_after"])
    return Outcome(status, _envelope(error={"code": code, "message": message, **extra}), headers)


# ── coarsening, peppering & receipt hashing ──────────────────────────────────

def _round_sigfigs(value: float, sigfigs: int = UPLOAD_SIGNIFICANT_FIGURES) -> float:
    if value == 0 or not math.isfinite(value):
        return value
    return round(value, sigfigs - 1 - math.floor(math.log10(abs(value))))


def _is_coarsened(value: float, sigfigs: int = UPLOAD_SIGNIFICANT_FIGURES) -> bool:
    if not math.isfinite(value):
        return False
    if value == 0:
        return True
    return _round_sigfigs(value, sigfigs) == value


def coarsen_record(local_record: dict[str, Any]) -> dict[str, Any]:
    """Transform a local `OutcomeRecord` dict into an upload-ready record dict.

    Drops `spec_hash`, coarsens `recorded_at` to day precision (`YYYY-MM-DD`),
    and rounds `latency_ms` and `cost_usd` to 2 significant figures.
    """
    out = {k: v for k, v in local_record.items() if k != "spec_hash"}
    recorded = out.get("recorded_at")
    if isinstance(recorded, str) and len(recorded) >= 10:
        out["recorded_at"] = recorded[:10]
    latency = out.get("latency_ms")
    if isinstance(latency, int) and not isinstance(latency, bool) and 0 <= latency <= MAX_LATENCY_MS:
        out["latency_ms"] = int(_round_sigfigs(float(latency)))
    cost = out.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        try:
            cost_f = float(cost)
        except OverflowError:
            cost_f = math.inf
        if math.isfinite(cost_f) and 0.0 <= cost_f <= MAX_COST_USD:
            out["cost_usd"] = float(_round_sigfigs(cost_f))
    return out


def pepper_decision_id(pepper: bytes, decision_id: str) -> str:
    """Domain-separated HMAC-SHA256 of `decision_id` under server `OUTCOME_PEPPER`."""
    if not isinstance(pepper, (bytes, bytearray)) or len(pepper) < MIN_PEPPER_BYTES:
        raise ValueError(f"OUTCOME_PEPPER must be at least {MIN_PEPPER_BYTES} bytes")
    return hmac.new(
        bytes(pepper),
        f"outcome-decision-v1|{decision_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hash_receipt(receipt: str) -> str:
    """SHA-256 hex digest of an upload receipt. The receipt itself is never stored."""
    return hashlib.sha256(receipt.encode("utf-8")).hexdigest()


# ── strict validation ────────────────────────────────────────────────────────

def _parse_record(raw: Any, index: int, *, today: date | None = None) -> UploadedRecord | Outcome:
    prefix = f"records[{index}]"
    if not isinstance(raw, dict):
        return error("invalid_request", f"{prefix} must be a JSON object")
    if "spec_hash" in raw:
        return error(
            "invalid_request",
            f"{prefix}: spec_hash is not accepted on upload (dropped to prevent spec fingerprinting)",
        )
    unknown = sorted(set(raw) - set(UPLOAD_FIELDS))
    if unknown:
        return error(
            "invalid_request",
            f"{prefix}: unknown field(s) {unknown}; accepted: {list(UPLOAD_FIELDS)}",
        )
    missing = [name for name in REQUIRED_RECORD_FIELDS if name not in raw]
    if missing:
        return error("invalid_request", f"{prefix}: missing required field(s) {missing}")

    record_version = raw["record_version"]
    if type(record_version) is not int or record_version != RECORD_VERSION:
        return error("invalid_request", f"{prefix}: record_version must be integer {RECORD_VERSION}")

    decision_id = raw["decision_id"]
    if not isinstance(decision_id, str) or len(decision_id) > MAX_ID_LENGTH or not DECISION_ID_RE.fullmatch(decision_id):
        return error("invalid_request", f"{prefix}: decision_id must match dec_<24 lowercase hex>")

    snapshot = raw["snapshot"]
    if not isinstance(snapshot, str) or len(snapshot) > MAX_ID_LENGTH or not SNAPSHOT_RE.fullmatch(snapshot):
        return error("invalid_request", f"{prefix}: snapshot must match snap_<16 lowercase hex>")

    contract_version = raw.get("contract_version")
    if contract_version is not None:
        if (
            not isinstance(contract_version, str)
            or len(contract_version) > 16
            or not CONTRACT_VERSION_RE.fullmatch(contract_version)
        ):
            return error("invalid_request", f"{prefix}: contract_version must be major.minor or null")

    adopted_model = raw["adopted_model"]
    if not isinstance(adopted_model, str) or len(adopted_model) > MAX_ID_LENGTH or (
        adopted_model != OTHER and not MODEL_RE.fullmatch(adopted_model)
    ):
        return error("invalid_request", f"{prefix}: adopted_model must be lab/model or 'other'")

    adopted_offering = raw.get("adopted_offering")
    if adopted_offering is not None:
        if (
            not isinstance(adopted_offering, str)
            or len(adopted_offering) > 64
            or not PROVIDER_RE.fullmatch(adopted_offering)
        ):
            return error("invalid_request", f"{prefix}: adopted_offering must be a lowercase provider slug or null")

    was_leader = raw.get("was_leader")
    if was_leader is not None and type(was_leader) is not bool:
        return error("invalid_request", f"{prefix}: was_leader must be a boolean or null")

    in_best_band = raw.get("in_best_band")
    if in_best_band is not None and type(in_best_band) is not bool:
        return error("invalid_request", f"{prefix}: in_best_band must be a boolean or null")

    result = raw["result"]
    if not isinstance(result, str) or result not in RESULTS:
        return error("invalid_request", f"{prefix}: result must be one of {list(RESULTS)}")

    task_kind = raw.get("task_kind")
    if task_kind is not None:
        if not isinstance(task_kind, str) or task_kind not in TASK_KINDS:
            return error("invalid_request", f"{prefix}: task_kind must be one of {list(TASK_KINDS)} or null")

    latency_ms = raw.get("latency_ms")
    if latency_ms is not None:
        if type(latency_ms) is not int or latency_ms < 0 or latency_ms > MAX_LATENCY_MS:
            return error(
                "invalid_request",
                f"{prefix}: latency_ms must be an integer between 0 and {MAX_LATENCY_MS}, or null",
            )
        if not _is_coarsened(float(latency_ms)):
            return error(
                "invalid_request",
                f"{prefix}: latency_ms must be rounded to {UPLOAD_SIGNIFICANT_FIGURES} significant figures",
            )

    cost_usd_raw = raw.get("cost_usd")
    cost_usd: float | None = None
    if cost_usd_raw is not None:
        if not isinstance(cost_usd_raw, (int, float)) or isinstance(cost_usd_raw, bool):
            return error("invalid_request", f"{prefix}: cost_usd must be a number or null")
        try:
            cost_usd = float(cost_usd_raw)
        except OverflowError:
            return error(
                "invalid_request",
                f"{prefix}: cost_usd must be a finite number between 0 and {MAX_COST_USD}, or null",
            )
        if not math.isfinite(cost_usd) or cost_usd < 0.0 or cost_usd > MAX_COST_USD:
            return error(
                "invalid_request",
                f"{prefix}: cost_usd must be a finite number between 0 and {MAX_COST_USD}, or null",
            )
        if not _is_coarsened(cost_usd):
            return error(
                "invalid_request",
                f"{prefix}: cost_usd must be rounded to {UPLOAD_SIGNIFICANT_FIGURES} significant figures",
            )

    recorded_at = raw["recorded_at"]
    if not isinstance(recorded_at, str) or not RECORDED_AT_DAY_RE.fullmatch(recorded_at):
        return error("invalid_request", f"{prefix}: recorded_at must be day precision YYYY-MM-DD")
    try:
        recorded_day = date.fromisoformat(recorded_at)
    except ValueError:
        return error("invalid_request", f"{prefix}: recorded_at must be a valid calendar date YYYY-MM-DD")
    if today is not None:
        min_day = today - timedelta(days=RETENTION_DAYS)
        max_day = today + timedelta(days=1)
        if recorded_day < min_day:
            return error(
                "invalid_request",
                f"{prefix}: recorded_at cannot be older than {RETENTION_DAYS} days",
            )
        if recorded_day > max_day:
            return error(
                "invalid_request",
                f"{prefix}: recorded_at cannot be more than 1 day in the future",
            )

    cli_version = raw.get("cli_version")
    if cli_version is not None:
        if (
            not isinstance(cli_version, str)
            or len(cli_version) > 64
            or not CLI_VERSION_RE.fullmatch(cli_version)
        ):
            return error("invalid_request", f"{prefix}: cli_version must be a public release number or null")

    return UploadedRecord(
        record_version=record_version,
        decision_id=decision_id,
        snapshot=snapshot,
        contract_version=contract_version,
        adopted_model=adopted_model,
        adopted_offering=adopted_offering,
        was_leader=was_leader,
        in_best_band=in_best_band,
        result=result,
        task_kind=task_kind,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        recorded_at=recorded_at,
        cli_version=cli_version,
    )


def parse_batch(payload: Any, *, today: date | None = None) -> list[UploadedRecord] | Outcome:
    """Validate `{"records": [...]}` strictly; refuse the whole batch if any record fails."""
    if not isinstance(payload, dict):
        return error("invalid_request", "the body must be a JSON object")
    if set(payload) != {"records"}:
        unknown = sorted(set(payload) - {"records"})
        if unknown:
            return error("invalid_request", f"unknown field(s) {unknown}; accepted: ['records']")
        return error("invalid_request", "missing required field ['records']")
    items = payload["records"]
    if not isinstance(items, list):
        return error("invalid_request", "records must be a JSON array")
    if not items:
        return error("invalid_request", "records must contain at least 1 record")
    if len(items) > MAX_BATCH_RECORDS:
        return error("payload_too_large", f"at most {MAX_BATCH_RECORDS} records per batch")
    parsed: list[UploadedRecord] = []
    for index, item in enumerate(items):
        record = _parse_record(item, index, today=today)
        if isinstance(record, Outcome):
            return record
        parsed.append(record)
    return parsed


def parse_withdrawal(payload: Any) -> list[str] | Outcome:
    """Validate `{"receipts": [...]}` for `DELETE /v1/outcomes`."""
    if not isinstance(payload, dict):
        return error("invalid_request", "the body must be a JSON object")
    if set(payload) != {"receipts"}:
        unknown = sorted(set(payload) - {"receipts"})
        if unknown:
            return error("invalid_request", f"unknown field(s) {unknown}; accepted: ['receipts']")
        return error("invalid_request", "missing required field ['receipts']")
    items = payload["receipts"]
    if not isinstance(items, list):
        return error("invalid_request", "receipts must be a JSON array")
    if not items:
        return error("invalid_request", "receipts must contain at least 1 receipt")
    if len(items) > MAX_DELETE_RECEIPTS:
        return error("payload_too_large", f"at most {MAX_DELETE_RECEIPTS} receipts per request")
    deduped: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, str) or not RECEIPT_RE.fullmatch(item):
            return error("invalid_request", f'receipts[{index}] must match "ocr_<date>_<32 hex>"')
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def stored_row(
    record: UploadedRecord,
    *,
    receipt_digest: str,
    received_on: str,
    pepper: bytes,
) -> dict[str, Any]:
    """Build the exact row written to `outcomes_raw` (`STORED_FIELDS`, nothing else)."""
    row = {
        "receipt_hash": receipt_digest,
        "received_on": received_on,
        "record_version": record.record_version,
        "decision_id_hash": pepper_decision_id(pepper, record.decision_id),
        "snapshot": record.snapshot,
        "contract_version": record.contract_version,
        "adopted_model": record.adopted_model,
        "adopted_offering": record.adopted_offering,
        "was_leader": None if record.was_leader is None else int(record.was_leader),
        "in_best_band": None if record.in_best_band is None else int(record.in_best_band),
        "result": record.result,
        "task_kind": record.task_kind,
        "latency_ms": record.latency_ms,
        "cost_usd": record.cost_usd,
        "recorded_at": record.recorded_at,
        "cli_version": record.cli_version,
    }
    assert tuple(row) == STORED_FIELDS
    return row


# ── isolate-memory IP rate limit (never persisted) ───────────────────────────

#: Drawn lazily on first request, never at import time (Cloudflare Workers
#: refuses entropy during isolate startup snapshot creation).
_salt: list[bytes] = []
_memory: dict[str, int] = {}
_MEMORY_MAX_KEYS = 10_000


def _memory_salt() -> bytes:
    if not _salt:
        _salt.append(secrets.token_bytes(32))
    return _salt[0]


def limit_address(address: str) -> str:
    """Bucket key: an IPv4 address, or an IPv6 address's /64 network."""
    try:
        parsed = ipaddress.ip_address(address.strip())
    except ValueError:
        return address.strip()
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


def _burst_allowed(address: str, now: datetime) -> bool:
    minute = now.strftime("%Y%m%d%H%M")
    if len(_memory) > _MEMORY_MAX_KEYS:
        stale = [name for name in _memory if not name.startswith(minute)]
        for name in stale:
            _memory.pop(name, None)
        if len(_memory) > _MEMORY_MAX_KEYS:
            _memory.clear()
    digest = hmac.new(
        _memory_salt(),
        f"{minute}|{limit_address(address)}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    name = f"{minute}:{digest}"
    count = _memory.get(name, 0)
    if count >= BURST_LIMIT:
        return False
    _memory[name] = count + 1
    return True


def origin_allowed(origin: str | None, allowed: frozenset[str]) -> bool:
    """A browser must be on a ModelSpec origin. A client with no Origin is not a browser."""
    return not origin or origin in allowed


# ── endpoints ────────────────────────────────────────────────────────────────

def _not_recorded() -> Outcome:
    return Outcome(
        HTTP_OK,
        _envelope(
            status="not_recorded",
            recorded=False,
            accepted=0,
            receipt=None,
            retention_days=None,
            message=(
                "Outcome upload storage is switched off until the privacy statement "
                "covers it, so nothing was kept."
            ),
            privacy=PRIVACY_URL,
        ),
    )


async def _verify_snapshots(records: list[UploadedRecord], store: Store) -> Outcome | None:
    """Ensure every referenced snapshot is a published ModelSpec snapshot."""
    assert store.db is not None
    unique_snapshots = sorted({rec.snapshot for rec in records})
    for snapshot_id in unique_snapshots:
        if snapshot_id in store.known_snapshots:
            continue
        try:
            rows = await store.db.fetch_all(_CHECK_SNAPSHOT_SQL, (snapshot_id,))
        except Exception:  # noqa: BLE001 - storage read failure is a 503, never a false pass
            return error("outcome_store_unavailable", "the outcome store could not be read; retry")
        if not rows:
            return error(
                "unknown_snapshot",
                "one or more records reference a snapshot that ModelSpec has not published",
            )
    return None


async def submit(
    *,
    raw: bytes | None,
    address: str,
    origin: str | None,
    allowed_origins: frozenset[str],
    store: Store,
    now: datetime | None = None,
) -> Outcome:
    """Validate, rate-limit, verify snapshots, and — only when enabled — store one batch."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not origin_allowed(origin, allowed_origins):
        return error("origin_not_allowed", "this origin may not upload outcomes")
    if raw is None or len(raw) > MAX_BODY_BYTES:
        return error("payload_too_large", f"the body must be at most {MAX_BODY_BYTES} bytes")
    try:
        payload = body_json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return error("invalid_request", f"the body is not valid JSON: {type(exc).__name__}")
    parsed = parse_batch(payload, today=now.date())
    if isinstance(parsed, Outcome):
        return parsed
    if not _burst_allowed(address, now):
        return error("rate_limited", f"at most {BURST_LIMIT} uploads a minute", retry_after=60)
    if not store.enabled:
        return _not_recorded()
    if not store.ready:
        return error(
            "outcome_store_unavailable",
            "outcome upload is switched on but has no OUTCOMES database or OUTCOME_PEPPER secret",
        )

    snapshot_refusal = await _verify_snapshots(parsed, store)
    if snapshot_refusal is not None:
        return snapshot_refusal

    today = now.date().isoformat()
    receipt = f"ocr_{now.strftime('%Y%m%d')}_{secrets.token_hex(16)}"
    receipt_digest = hash_receipt(receipt)

    rows = [
        stored_row(rec, receipt_digest=receipt_digest, received_on=today, pepper=store.pepper)
        for rec in parsed
    ]
    # Shuffle before insert so storage order never reveals client upload order (§4).
    secrets.SystemRandom().shuffle(rows)
    statements = [
        (_INSERT_RAW_SQL, tuple(row[col] for col in STORED_FIELDS))
        for row in rows
    ]
    assert store.db is not None
    try:
        await store.db.execute_batch(statements)
    except Exception:  # noqa: BLE001 - reported to caller, never swallowed or receipted
        return error("outcome_store_unavailable", "the outcome batch could not be stored; retry")

    return Outcome(
        HTTP_ACCEPTED,
        _envelope(
            status="recorded",
            recorded=True,
            accepted=len(rows),
            receipt=receipt,
            retention_days=RETENTION_DAYS,
            message=(
                "Thank you. Keep this receipt to delete the batch later: "
                'DELETE /v1/outcomes with {"receipts": [...]}.'
            ),
            privacy=PRIVACY_URL,
        ),
    )


async def withdraw(
    *,
    raw: bytes | None,
    address: str,
    origin: str | None,
    allowed_origins: frozenset[str],
    store: Store,
    now: datetime | None = None,
) -> Outcome:
    """`DELETE /v1/outcomes`: remove uploaded batches by their receipts."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not origin_allowed(origin, allowed_origins):
        return error("origin_not_allowed", "this origin may not delete outcomes")
    if raw is None or len(raw) > MAX_BODY_BYTES:
        return error("payload_too_large", f"the body must be at most {MAX_BODY_BYTES} bytes")
    try:
        payload = body_json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return error("invalid_request", f"the body is not valid JSON: {type(exc).__name__}")
    receipts = parse_withdrawal(payload)
    if isinstance(receipts, Outcome):
        return receipts
    if not _burst_allowed(address, now):
        return error("rate_limited", f"at most {BURST_LIMIT} requests a minute", retry_after=60)
    if not store.enabled:
        return error("receipt_not_found", "no outcomes are stored under those receipt(s)")
    if not store.ready:
        return error(
            "outcome_store_unavailable",
            "outcome upload is switched on but has no OUTCOMES database or OUTCOME_PEPPER secret",
        )

    assert store.db is not None
    deleted_records = 0
    deleted_batches = 0
    try:
        for receipt in receipts:
            changes = await store.db.execute(_DELETE_BY_RECEIPT_SQL, (hash_receipt(receipt),))
            if changes > 0:
                deleted_records += changes
                deleted_batches += 1
    except Exception:  # noqa: BLE001 - failed delete must not acknowledge success
        return error("outcome_store_unavailable", "the outcomes could not be deleted; retry")

    if deleted_records == 0:
        return error("receipt_not_found", "no outcomes are stored under those receipt(s)")

    return Outcome(
        HTTP_OK,
        _envelope(
            status="deleted",
            recorded=False,
            deleted_records=deleted_records,
            deleted_batches=deleted_batches,
        ),
    )


# ── nightly retention prune & thresholded aggregation ────────────────────────

def retention_cutoff_day(now: datetime | None = None, *, retention_days: int = RETENTION_DAYS) -> str:
    """UTC day (`YYYY-MM-DD`) on or before which raw rows are expired and pruned."""
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    return (clock.date() - timedelta(days=retention_days)).isoformat()


def _iso_week_monday(day: date) -> str:
    return (day - timedelta(days=day.weekday())).isoformat()


async def prune_expired(
    db: OutcomeDatabase,
    *,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
) -> int:
    """Delete raw outcome rows that have reached the 180-day retention limit."""
    cutoff = retention_cutoff_day(now, retention_days=retention_days)
    return await db.execute(_PRUNE_EXPIRED_SQL, (cutoff,))


async def recompute_aggregates(
    db: OutcomeDatabase,
    *,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
    min_records: int = MIN_AGGREGATE_RECORDS,
    min_batches: int = MIN_AGGREGATE_BATCHES,
) -> list[dict[str, Any]]:
    """Recompute thresholded weekly aggregates for weeks within the live retention window.

    Cells with fewer than `min_records` (20) records OR fewer than `min_batches`
    (5) distinct upload batches are neither computed nor stored. Historical
    weeks strictly older than the retention window are preserved.
    """
    if min_records < MIN_AGGREGATE_RECORDS or min_batches < MIN_AGGREGATE_BATCHES:
        raise ValueError(
            f"thresholds cannot drop below {MIN_AGGREGATE_RECORDS} records "
            f"and {MIN_AGGREGATE_BATCHES} distinct batches"
        )
    clock = (now or datetime.now(UTC)).astimezone(UTC)
    today = clock.date()
    # Freeze weeks whose raw rows have begun expiring so historical aggregates
    # survive 180-day raw deletion, while active weeks reflect additions & withdrawals.
    cutoff_day = today - timedelta(days=retention_days)
    first_complete_week = _iso_week_monday(cutoff_day + timedelta(days=7))
    await db.execute_batch([
        (_DELETE_ACTIVE_AGGREGATES_SQL, (first_complete_week,)),
        (_RECOMPUTE_AGGREGATES_SQL, (first_complete_week, min_records, min_batches, today.isoformat())),
    ])
    return await db.fetch_all(
        "SELECT week_start, adopted_model, adopted_offering, task_kind, result, "
        "record_count, distinct_batches, total_cell_records, rate, updated_on "
        "FROM outcomes_aggregates ORDER BY week_start, adopted_model, adopted_offering, task_kind, result"
    )


async def run_nightly_maintenance(
    db: OutcomeDatabase,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Prune expired raw rows (180 days) and recompute thresholded weekly aggregates."""
    pruned = await prune_expired(db, now=now)
    aggregates = await recompute_aggregates(db, now=now)
    return {"pruned_rows": pruned, "aggregate_cells": len(aggregates), "aggregates": aggregates}


# ── published request schema (used by OpenAPI) ───────────────────────────────

def request_schema() -> dict[str, Any]:
    """JSON Schema for `POST /v1/outcomes` request body."""
    record_schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": list(REQUIRED_RECORD_FIELDS),
        "properties": {
            "record_version": {
                "type": "integer",
                "enum": [RECORD_VERSION],
                "description": "Outcome record format version (1).",
            },
            "decision_id": {
                "type": "string",
                "pattern": DECISION_ID_RE.pattern,
                "maxLength": MAX_ID_LENGTH,
                "description": "Decision ID (dec_<24 hex>). Stored only as a server-peppered HMAC-SHA256.",
            },
            "snapshot": {
                "type": "string",
                "pattern": SNAPSHOT_RE.pattern,
                "maxLength": MAX_ID_LENGTH,
                "description": "Published ModelSpec snapshot ID (snap_<16 hex>).",
            },
            "contract_version": {
                "type": ["string", "null"],
                "pattern": CONTRACT_VERSION_RE.pattern,
                "maxLength": 16,
                "description": "Optional decision contract major.minor version.",
            },
            "adopted_model": {
                "type": "string",
                "maxLength": MAX_ID_LENGTH,
                "description": "Catalogued lab/model identifier, or literal 'other'.",
            },
            "adopted_offering": {
                "type": ["string", "null"],
                "pattern": PROVIDER_RE.pattern,
                "maxLength": 64,
                "description": "Optional lowercase provider slug.",
            },
            "was_leader": {
                "type": ["boolean", "null"],
                "description": "Whether adopted_model was the decision leader.",
            },
            "in_best_band": {
                "type": ["boolean", "null"],
                "description": "Whether adopted_model was in the decision best band.",
            },
            "result": {
                "type": "string",
                "enum": list(RESULTS),
                "description": "Task outcome: success, partial, or failure.",
            },
            "task_kind": {
                "type": ["string", "null"],
                "enum": [*TASK_KINDS, None],
                "description": "Optional closed task category.",
            },
            "latency_ms": {
                "type": ["integer", "null"],
                "minimum": 0,
                "maximum": MAX_LATENCY_MS,
                "description": "Optional latency in milliseconds, rounded to 2 significant figures.",
            },
            "cost_usd": {
                "type": ["number", "null"],
                "minimum": 0,
                "maximum": MAX_COST_USD,
                "description": "Optional cost in USD, rounded to 2 significant figures.",
            },
            "recorded_at": {
                "type": "string",
                "pattern": RECORDED_AT_DAY_RE.pattern,
                "description": "UTC date at day precision (YYYY-MM-DD).",
            },
            "cli_version": {
                "type": ["string", "null"],
                "pattern": CLI_VERSION_RE.pattern,
                "maxLength": 64,
                "description": "Optional public CLI release number.",
            },
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "ModelSpec outcome upload batch",
        "description": (
            f"POST this to {ENDPOINT_URL}. No key. Strict schema with no spec_hash and "
            "no free text. Storage ships off behind OUTCOME_UPLOAD_ENABLED."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": ["records"],
        "properties": {
            "records": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_RECORDS,
                "items": record_schema,
            },
        },
        "examples": [
            {
                "records": [
                    {
                        "record_version": 1,
                        "decision_id": "dec_0123456789abcdef01234567",
                        "snapshot": "snap_0123456789abcdef",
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
                    },
                ],
            },
        ],
    }
