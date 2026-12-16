-- MODEL-695 Part B (REV-9): Consented outcome upload store (D1 `OUTCOMES`).
--
-- Ships disabled behind OUTCOME_UPLOAD_ENABLED = "false" and unbound in
-- api/worker/wrangler.jsonc until Jamie adopts the updated privacy statement.
--
-- Design invariants (docs/design/outcome-upload.md + MODEL-695 owner decisions):
--   1. Raw records are retained for 180 days, then deleted by nightly prune.
--   2. spec_hash is dropped (never accepted, never stored).
--   3. decision_id is never stored raw; only decision_id_hash (HMAC-SHA256 with
--      server-side OUTCOME_PEPPER) is stored.
--   4. Each upload batch gets a random 128-bit receipt; only its SHA-256
--      (receipt_hash) is stored for DELETE /v1/outcomes and distinct-batch counts.
--   5. No caller IP, Authorization header, API key hash, user-agent, origin,
--      or sub-day timestamp is ever stored.
--   6. Aggregates are computed and stored ONLY for cells with >= 20 records
--      from >= 5 distinct upload batches (enforced both in SQL and by CHECK).

CREATE TABLE IF NOT EXISTS outcomes_raw (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_hash TEXT NOT NULL CHECK (length(receipt_hash) = 64),
    received_on TEXT NOT NULL CHECK (length(received_on) = 10),
    record_version INTEGER NOT NULL CHECK (record_version = 1),
    decision_id_hash TEXT NOT NULL CHECK (length(decision_id_hash) = 64),
    snapshot TEXT NOT NULL,
    contract_version TEXT,
    adopted_model TEXT NOT NULL,
    adopted_offering TEXT,
    was_leader INTEGER CHECK (was_leader IS NULL OR was_leader IN (0, 1)),
    in_best_band INTEGER CHECK (in_best_band IS NULL OR in_best_band IN (0, 1)),
    result TEXT NOT NULL CHECK (result IN ('success', 'partial', 'failure')),
    task_kind TEXT,
    latency_ms INTEGER CHECK (latency_ms IS NULL OR (latency_ms >= 0 AND latency_ms <= 86400000)),
    cost_usd REAL CHECK (cost_usd IS NULL OR (cost_usd >= 0.0 AND cost_usd <= 10000.0)),
    recorded_at TEXT NOT NULL CHECK (length(recorded_at) = 10),
    cli_version TEXT
);

CREATE INDEX IF NOT EXISTS idx_outcomes_raw_receipt_hash
    ON outcomes_raw (receipt_hash);

CREATE INDEX IF NOT EXISTS idx_outcomes_raw_received_on
    ON outcomes_raw (received_on);

CREATE INDEX IF NOT EXISTS idx_outcomes_raw_recorded_at
    ON outcomes_raw (recorded_at);

-- Thresholded weekly aggregates per (adopted_model, adopted_offering, task_kind, result).
-- NULL adopted_offering / task_kind are normalized to '' so PRIMARY KEY uniqueness holds.
-- Cells below 20 records or 5 distinct upload batches are never stored.
CREATE TABLE IF NOT EXISTS outcomes_aggregates (
    week_start TEXT NOT NULL CHECK (length(week_start) = 10),
    adopted_model TEXT NOT NULL,
    adopted_offering TEXT NOT NULL,
    task_kind TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('success', 'partial', 'failure')),
    record_count INTEGER NOT NULL CHECK (record_count >= 20),
    distinct_batches INTEGER NOT NULL CHECK (distinct_batches >= 5),
    total_cell_records INTEGER NOT NULL CHECK (total_cell_records >= 20),
    rate REAL NOT NULL CHECK (rate >= 0.0 AND rate <= 1.0),
    updated_on TEXT NOT NULL CHECK (length(updated_on) = 10),
    PRIMARY KEY (week_start, adopted_model, adopted_offering, task_kind, result)
);

CREATE INDEX IF NOT EXISTS idx_outcomes_aggregates_week
    ON outcomes_aggregates (week_start);

-- Published ModelSpec snapshots accepted by POST /v1/outcomes without keeping
-- a second issued-decision-ID store (MODEL-695 §4 decision 3).
CREATE TABLE IF NOT EXISTS published_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    published_on TEXT NOT NULL CHECK (length(published_on) = 10)
);
