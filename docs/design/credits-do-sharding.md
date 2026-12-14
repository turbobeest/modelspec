# Design: Per-Account Durable Object Sharding for `CreditsObject` (MODEL-682)

## 1. Context & Motivation

Today `DurableLedger` routes every credit, reservation, commit, release, meter event, key-state lookup, and billing webhook to a **single** `CreditsObject` Durable Object instance named `"ledger"` (`CREDITS.idFromName("ledger")`).

MODEL-622 normalized persistence inside that single Durable Object from a whole-ledger JSON blob (`kv["state"]`) into per-entity SQLite tables (`ledger_accounts`, `ledger_payments`, `ledger_aliases`), removing the O(N) serialization bottleneck on every mutation. However, a single Durable Object remains a single-threaded concurrency bottleneck: all accounts contend on one DO isolate and one SQLite WAL (roughly ~500–1,000 serialized write RPCs/sec ceiling under Cloudflare DO limits).

This document describes how to shard `CreditsObject` per account/holder (`CREDITS.idFromName(account_id)`) without modifying `api/worker/wrangler.jsonc` bindings today, while preserving strict per-account ordering, payment idempotency, key-state authority, and safe rollback.

---

## 2. Target Topology

Because `CreditsObject` is already bound under the `CREDITS` namespace with SQLite storage (`new_sqlite_classes: ["CreditsObject"]`), **no new Wrangler migration tag or binding is required** to instantiate additional DO names in the same namespace.

| Entity / Operation | Current Instance | Sharded Instance Name | Guarantee |
| :--- | :--- | :--- | :--- |
| Account balance, reserve, commit, release, reads, metering | `idFromName("ledger")` | `idFromName(f"acct:{holder}")` | Strict single-threaded serial ordering per account |
| Authoritative key state (`keystate:<fp>`) | `idFromName("ledger")` | `idFromName(f"key:{fp[:2]}")` (256-way hash shard) or `idFromName(f"acct:key:{fp}")` | O(1) point read/write, linearly scalable |
| Payment dedupe & Stripe `tx` reverse index | `idFromName("ledger")` | `idFromName(f"pay:{sha256(payment_id)[:2]}")` (256-way) + `tx` index shard `idFromName(f"tx:{sha256(tx)[:2]}")` | Globally unique `payment_id` idempotency; O(1) refund/dispute routing by PaymentIntent `tx` |
| Checkout claim (`session_id`) | `idFromName("ledger")` | `idFromName(f"claim:{session_id}")` | Serializes concurrent claim & redelivery retries per checkout session |
| Legacy singleton (during migration) | `idFromName("ledger")` | `idFromName("ledger")` (read-only fallback / drain source) | Zero data loss during dual-read window |

> **Why `acct:key:<fp>` co-locates key state and account:**
> For API-key holders (`holder = "key:" + fingerprint`), co-locating `keystate:<fp>` in `idFromName(f"acct:key:{fp}")` lets a keyed request check key state and reserve credits on the same shard, cutting cross-DO hops in half. Only rotated keys require following an alias pointer to the successor shard.

---

## 3. Handling Cross-Account & Global Operations

Sharding per account makes single-account hot-path operations (`reserve`, `commit`, `release`, `balance`, `take_read`, `open_meter_events`) completely independent. Four operations cross account boundaries and need explicit protocols:

### 3.1 Payment Deduplication (`credit`, `set_monthly`, `expect`)
- **Problem:** A replayed or conflicting `payment_id` / `invoice_id` might arrive targeting two different holders (e.g., race between webhook and claim, or hostile replay).
- **Protocol:**
  1. Write-ahead reservation on the payment index shard `pay:<prefix>`: `claim_payment_id(payment_id, holder, kind, units, tx)`.
     - If already bound to a different `holder`: immediately return `CreditResult(False, "conflict", units)`.
     - If already `applied` for the same `holder`: return `CreditResult(False, "replay", units)`.
     - Otherwise record status `pending_apply` with `(holder, units, tx, expires_at)`.
  2. Apply the credit idempotently on `acct:<holder>` (which also stores `payment_id` in its local `ledger_payments` table so retries are idempotent).
  3. Mark `applied` on `pay:<prefix>` (and write `tx:<prefix>` reverse pointer `tx -> (payment_id, holder)` for pack purchases).
  4. If step 2 fails transiently, a retry sees `pending_apply` for the same `holder` and resumes step 2 cleanly.

### 3.2 Refunds & Disputes (`refund`, `hold`, `end_hold`)
- **Problem:** Stripe `charge.refunded` and `charge.dispute.*` webhooks carry the PaymentIntent `tx`, not the current holder (and the holder may have rotated keys since purchase).
- **Protocol:**
  1. Look up `(payment_id, original_holder)` on `tx:<sha256(tx)[:2]>`.
  2. Follow any forwarding alias (`ledger_aliases`) starting at `acct:<original_holder>` (bounded hop count, max 8) to reach the live `acct:<live_holder>` shard.
  3. Execute `refund` / `hold` / `end_hold` atomically on `acct:<live_holder>` (updating the grant and payment record in one SQLite transaction).

### 3.3 Key Rotation (`transfer(src, dst)`) — Two-Phase Cross-DO Saga
- **Problem:** Moving balances, open reservations, taken reads, and meter backlog from `acct:<src>` to `acct:<dst>` spans two Durable Objects.
- **Protocol (idempotent saga keyed by `rotation_id`):**
  1. **Phase 1 — Freeze & Snapshot on `acct:<src>`:**
     - Inside `blockConcurrencyWhile`, mark `src` as `rotation.stage = "transferring"` (blocking new `reserve` / `take_read` draws on `src`, while allowing in-flight `commit`/`release` to either finish or be carried forward).
     - Record an immutable transfer payload (monthly, packs, reservations with `origin=(src, rid)`, taken reads, meter tail, watermark, entitlement generation, `rotation_id`).
  2. **Phase 2 — Idempotent Import on `acct:<dst>`:**
     - Call `import_transfer(rotation_id, src, payload)` on `acct:<dst>`.
     - `acct:<dst>` records `rotation_id` in a `ledger_transfers` dedupe table inside the same SQLite transaction that merges the payload, guaranteeing exactly-once merge even if RPC replies are lost and retried.
  3. **Phase 3 — Alias & Finalize on `acct:<src>`:**
     - Record `ledger_aliases[src] = (dst, meter_id)`, zero balances on `src`, and set `rotation.stage = "transferred"`.
     - Any late `commit(src, rid)`, `release(src, rid)`, `credit(src, ...)`, or `set_monthly(src, ...)` hitting `acct:<src>` observes the alias and forwards the RPC to `acct:<dst>`.
  4. **Crash Recovery:** Because `rotation_id` is stored on `src` before Phase 2 and deduplicated on `dst`, re-running `rotate_key` resumes cleanly from whichever phase was interrupted without double-crediting or stranding funds.

### 3.4 Authoritative Key State (`key_state`, `retire_key_state`, `set_key_tier`)
- Key state is keyed solely by the 64-hex SHA-256 fingerprint `fp`.
- Routing `key_state(fp)` directly to `idFromName(f"acct:key:{fp}")` requires zero cross-shard joins and keeps auth-path latency at one DO hop.

---

## 4. Dual-Read Migration Plan (Zero-Downtime Cutover)

Migration proceeds in four feature-flagged stages controlled by Worker env var `CREDITS_SHARD_MODE` (`singleton` | `dual_read` | `sharded`):

### Stage 0 — Normalized Singleton (Current Baseline; Migration Helpers Proposed)
- **Implemented in MODEL-622:** All traffic hits `idFromName("ledger")`, now backed by normalized per-entity SQLite tables (`ledger_accounts`, `ledger_payments`, `ledger_aliases`) with an automatic async-KV fallback and one-time migration from the legacy whole-ledger `kv["state"]` blob.
- **Proposed future work (before Stage 1):** Introduce the `CREDITS_SHARD_MODE` feature flag (`singleton` default) and add export/freeze helpers on `"ledger"` — `export_holder(holder)` / `freeze_and_export_holder(holder)` returning the serialized `{account, payments, aliases, key_state}` bundle for one holder and marking `migrated_to_shard = 1` when frozen. None of `CREDITS_SHARD_MODE`, `export_holder()`, or `freeze_and_export_holder()` are implemented yet in MODEL-622/MODEL-682.

### Stage 1 — Lazy Copy-on-Access (`dual_read`)
1. On any request for `holder`, `DurableLedger` calls `acct:<holder>`.
2. If `acct:<holder>` has `ledger_meta["migrated"] != "1"`:
   - `acct:<holder>` acquires `blockConcurrencyWhile`, calls `"ledger".freeze_and_export_holder(holder)` (which atomically marks `holder` as `migrated_out = 1` on `"ledger"` and returns its account row, associated payments, aliases, and `keystate:<fp>`).
   - `acct:<holder>` writes all returned rows into its own normalized SQLite tables and sets `ledger_meta["migrated"] = "1"` in one `transactionSync`.
   - `"ledger"` rejects any subsequent direct mutations for `migrated_out` holders with a deterministic redirect error (`MigratedToShard`), preventing split-brain writes.
3. For `payment_id` / `tx` lookups during `dual_read`: check the shard index first; on miss, fall back read-only to `"ledger"` and backfill the pointer if found.
4. Background sweeper (scheduled Worker / admin endpoint) iterates remaining cold accounts in `"ledger"` in batches of 100 and invokes `migrate_holder(holder)` until `"ledger"` has zero unmigrated accounts.

### Stage 2 — Verification Invariants Before Cutover
Before flipping `CREDITS_SHARD_MODE=sharded`, run an automated reconciliation check verifying:
- `count(unmigrated accounts on "ledger") == 0`
- Sum of `monthly + sum(live pack remaining) + reserved` across shards matches pre-migration snapshot (accounting for live deltas logged during migration)
- Every active `keystate:<fp>` row on `"ledger"` exists identically on its target shard
- Zero open reservations lost or orphaned (`sum(reserved)` matches sum of `reservation.units - reservation.overage`)

### Stage 3 — Sharded Steady State (`sharded`)
- `CREDITS_SHARD_MODE=sharded`: all lookups go directly to `acct:<holder>`, `pay:<prefix>`, and `tx:<prefix>`; `"ledger"` is no longer in the request path and can be archived after the 180-day payment retention window elapses.

---

## 5. Rollback Strategy

Rollback safety depends on the stage:

1. **During Stage 1 (`dual_read`) before any shard-only writes are finalized:**
   - Instant rollback via `CREDITS_SHARD_MODE=singleton` is safe ONLY for accounts not yet mutated on a shard.
   - For accounts already marked `migrated_out = 1` on `"ledger"`, **never blindly re-enable writes on `"ledger"`** (that would replay stale balances or drop debits committed on the shard!).
   - Instead, provide a symmetric reverse-migration RPC: `"ledger".reimport_holder(holder, snapshot)` called after freezing `acct:<holder>` (`freeze_and_export_holder`), guarded by a monotonic `migration_epoch` integer stored in `ledger_meta` on both DOs.
2. **Rollback invariant (`migration_epoch`):**
   - Each handoff increments `migration_epoch` (`0 -> 1` singleton-to-shard, `1 -> 2` shard-to-singleton).
   - Both DOs reject any import whose `migration_epoch <= local_epoch`, making both forward migration and rollback idempotent and immune to replay or double-counting.
3. **Emergency read-only circuit breaker:**
   - If a shard regression is detected during Stage 1 canary (e.g., 1% of holders by `hash(holder) % 100`), freeze the canary percentage at 0% (stopping new migrations), run `reimport_holder` for the canary cohort, and flip back to `singleton`.

---

## 6. Non-Goals & Constraints

- `api/worker/wrangler.jsonc` is **not** modified by this design or by MODEL-682.
- Public `Ledger` protocol and `CreditsObject` RPC signatures (`api/worker/src/credits.py`, `api/worker/src/credits_do.py`) — including exact `inspect.signature()` parameter names, defaults, kinds, wire return annotations, and `TypeError` argument validation across all 56 methods on `MemoryLedger`, `UnboundLedger`, `DurableLedger`, and `CreditsObject` — match `origin/main` 56/56; sharded routing lives entirely inside `DurableLedger` and `CreditsObject`.
- Reservation TTL expiry (5-minute default, MODEL-682) and settled payment pruning (180-day default, MODEL-622) operate identically inside each per-account shard with zero cross-shard coordination.
