# Savings receipts: design only (MODEL-695)

*Design, written 2026-12-16. **Not built, not enabled.** Implementation requires
owner approval of the open decisions in
[section 7](#7-owner-decisions-required-before-implementation) (including
whether receipts wait for the REV-8 signed decision attestation envelope) before
any code ships.*

This document specifies the evidence rules, input schema, calculation method,
refusal semantics, attestation binding, and CLI / API / MCP surface for optional
**savings receipts** on `/v1/decide` decisions. It makes no change to ranking
floors, `rank_score`, pricing tiers, production switches, or published legal
terms.

---

## 1. Purpose and evidence contract

A savings claim on a decision receipt — *"recommended X over Y, $N/month less
at your volume"* — must hold up when a recipient checks every input against
published provider pricing. ModelSpec shows its work, cites dated primary
sources, and declines to answer when required facts are missing; a savings
figure built from guessed usage, an unnamed baseline, or unverified prices
would violate that contract.

Every savings receipt therefore obeys six strict rules:

1. **Dated published per-token prices only.** Every rate entering the
   calculation comes from a verified, dated snapshot fact in the `offering.price.*`
   family (`offering.price.input`, `offering.price.output`, and when requested,
   `offering.price.cached_input`, `offering.price.batch_input`,
   `offering.price.batch_output`) in `registry/facets.yaml`, priced in
   `usd_per_1m_tokens`. Never extrapolate from subscription fees, negotiated
   discounts, non-USD prices, or heuristic ratios.
2. **Explicit caller-supplied volume profile.** Every token count comes from the
   caller's request. Never infer token volume from prompts, never substitute
   `DEFAULT_TASK_TOKENS` (`40,000` input / `4,000` output from
   `decision/contract.py`), and never fabricate cache-hit rates or call counts.
3. **Named baseline alternative.** Every receipt names both the exact
   recommended offering and the exact baseline offering
   (`<provider>/<lab>/<model>/<region>/<tier>` plus `OfferingRef`). Never
   compare against an unnamed "typical frontier model" or "market average".
4. **Fail closed to `null` + explicit `unavailable_reason`.** Whenever *any*
   required price fact, baseline offering, volume input, billing-mode check, or
   freshness/dispute check fails, the receipt returns `status: "unavailable"`,
   `null` for all cost and savings figures, and a single deterministic
   `unavailable_reason` code. A `null` with an exact reason always takes
   precedence over an estimate or fallback.
5. **Honest sign (negative savings shown plainly).** When the recommended
   offering is *more expensive* than the baseline — for example because the
   caller weighted capability or governance higher than price — the receipt
   reports the exact negative `savings_usd` (and negative `savings_percent`)
   honestly. It never suppresses, clamps to zero, or hides an unfavourable cost
   delta.
6. **Strict separation from ranking.** A savings receipt is computed *after*
   `decision.engine.decide` finishes. Requesting one never changes filtering,
   capability estimates, `rank_score`, ranking floors (`api/ranking/engine.py`),
   `status`, `answer`, `bands`, `results`, `spec_hash`, or `decision_id`.

---

## 2. Inputs and volume profile schema

Savings receipt inputs are passed as an optional request control
(`savings_receipt`) **alongside** the Spec on `POST /v1/decide` — outside the
Spec body, alongside HTTP controls such as `fields`, `evidence_for`, and
`router_config` ([`../decision-contract.md`](../decision-contract.md#bounded-http-responses-for-agents-model-293)).
Keeping receipt inputs outside `Spec` guarantees that `spec_hash` and
`decision_id` remain identical whether or not a receipt is requested, and avoids
widening or bumping the Spec schema. Unlike `fields`, `evidence_for`, and
`router_config`, passing `savings_receipt` alone does **not** switch a complete
`3.0` response into `BoundedDecision` (see [section 5](#5-cli--api--mcp-surface)).
When REV-8 attestation is attached, the receipt inputs are bound
cryptographically inside the signed attestation payload
([section 4](#4-envelope-integration-rev-8)).

### Request schema

Validated with `extra="forbid"`. Unknown fields, negative token counts, boolean
values in numeric slots, or token counts outside integer bounds return HTTP
`400 invalid_spec` naming the failing path.

```json
{
  "savings_receipt": {
    "baseline_offering_id": "globex-ai/acme/model-b/global/standard",
    "volume": {
      "period": "monthly",
      "input_tokens": 50000000,
      "output_tokens": 10000000,
      "cached_input_tokens": 20000000
    },
    "batch": false
  }
}
```

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `baseline_offering_id` | string (`<provider>/<lab>/<model>/<region>/<tier>`) | required in v1 (proposed; see baseline rule below) | Canonical offering ID matching `decision.snapshot_compiler._offering_id`. Identifies the exact alternative being compared against. |
| `volume` | object | required | Caller-supplied token volume for the receipt. |
| `volume.period` | `"per_call"` \| `"monthly"` | required | Exact time/unit scope of every token count and dollar figure in the receipt. |
| `volume.input_tokens` | integer ≥ 0 | required | **Uncached** billable input tokens for the stated `period`. |
| `volume.output_tokens` | integer ≥ 0 | required | Billable output tokens (including reasoning tokens billed as output, per `offering.price.output`) for the stated `period`. |
| `volume.cached_input_tokens` | integer ≥ 0 | optional (default `0`) | Prompt-cache **read** input tokens for the stated `period`, billed at `offering.price.cached_input`. Additive with `input_tokens`, never a subset or percentage. |
| `volume.max_call_input_tokens` | integer ≥ 0 | optional (proposed for `period: "monthly"`; see section 7) | Peak per-call total input tokens (`input + cached_input`) for a monthly workload, enabling fail-closed checks against prompt-length price band ceilings. Rejected if set when `period == "per_call"` (where `input_tokens + cached_input_tokens` is already the per-call prompt size). |
| `batch` | boolean | optional (default `false`) | When `true`, sets `billing_mode` to `"batch"` and prices `input_tokens` and `output_tokens` against `offering.price.batch_input` and `offering.price.batch_output` instead of synchronous rates. |

**Volume semantics:**

- `input_tokens` is strictly **uncached** input tokens and `cached_input_tokens`
  is strictly **cache-read** input tokens. Treating them as disjoint integer
  counts prevents the ambiguity of whether cached tokens must be subtracted from
  input tokens, and prevents any caller or UI from fabricating a cache-hit
  percentage.
- At least one of `input_tokens`, `output_tokens`, or `cached_input_tokens` must
  be strictly greater than `0`. An all-zero volume produces `status: "unavailable"`
  with `unavailable_reason: "missing_volume"` rather than a meaningless `$0.00`
  receipt.
- Upper bound: each token count must be an exact non-negative integer
  $\le 10^{15}$ (avoiding unbounded arithmetic while covering enterprise monthly
  volumes; larger integers return `400 invalid_spec`).

### Why an implicit default baseline is dangerous

Choosing a baseline silently when the caller does not name one creates three
integrity failures:

1. **Ties have no runner-up.** When `answer.kind == "tied"`, ModelSpec has
   concluded that the evidence does not separate `answer.members`. Picking the
   second member of `deterministic_order` as a "baseline" invents a loser that
   the evidence does not support.
2. **The runner-up is not what the caller runs.** Even on a `separated` answer,
   `bands.rest[0]` is a function of the spec's filters and weights, not the
   caller's current production spend. Reporting *"saved $X/month"* against a
   model the caller never used invites misreading as realised budget savings and
   can be gamed by loosening a filter so an expensive model lands in `bands.rest`.
3. **Self-serving baseline drift.** As the catalogue updates between snapshots,
   an implicit runner-up changes silently across runs, breaking auditability of
   month-over-month receipts.

### Exact baseline and target resolution

- **Recommended offering (target):**
  - In v1, a receipt is computed **only** when the decision produces a single
    separated banded winner: `status == "answered"`, `bands` is non-null, and
    `answer` is non-null with `answer.kind == "separated"`. The recommended
    offering is `bands.best[0].offering`.
  - Whenever `status` is `"no_feasible"` or `"partial"`, `answer` is `null`
    (including all-thin answers and non-banded `min`, `max`, `lexicographic`, or
    `pareto` objectives, which produce no banded `answer`), or
    `answer.kind == "tied"`, target resolution fails closed with
    `unavailable_reason: "no_single_recommendation"`.
  - When `estate` is present on the spec, the receipt evaluates the primary
    unrestricted decision (never silently mixing `with_estate` zero-marginal
    overrides into list-price savings; see `non_comparable_billing_mode` below).
- **Baseline offering:**
  - **v1 proposed default:** `baseline_offering_id` is required. The engine
    resolves it against the **same** loaded snapshot (including deprecated and
    archived offerings loaded via `include_archive=True` in
    `api/worker/src/decide_service.py`, so a caller migrating off a deprecated
    or retired offering can name it — subject to the same price-freshness and
    verification checks in [section 3](#3-exact-calculation-method)).
  - **Optional future mode (pending owner decision in section 7):** if an
    explicit `baseline_mode: "runner_up"` is approved later, it must be opt-in
    (never the default), permitted *only* when `status == "answered"`,
    `answer.kind == "separated"`, and `bands.rest` is non-empty, taking
    `bands.rest[0].offering` and setting `baseline.source: "runner_up"` on the
    receipt. If `bands.rest` is empty, it fails closed with
    `unavailable_reason: "missing_baseline_price"`.

---

## 3. Exact calculation method

### Formula per token class

All calculations execute in exact base-10 arithmetic (`decimal.Decimal`), never
IEEE-754 binary floating point, to avoid representation drift across large token
volumes. Raw numeric snapshot rates (`FactValue.value`, stored as JSON
`int | float`) are converted via `Decimal(str(raw_value))` — never
`Decimal(raw_float)` — before any arithmetic or serialisation.

Let $N_{\text{in}} = \text{volume.input\_tokens}$,
$N_{\text{out}} = \text{volume.output\_tokens}$, and
$N_{\text{cache}} = \text{volume.cached\_input\_tokens}$ (default $0$).

**Standard synchronous mode (`batch == false`, `billing_mode == "standard"`):**

For each offering $k \in \{\text{recommended}, \text{baseline}\}$:

- $p_{\text{in}, k}$ = `offering.price.input` (USD per 1,000,000 tokens; always required)
- $p_{\text{out}, k}$ = `offering.price.output` (USD per 1,000,000 tokens; always required)
- $p_{\text{cache}, k}$ = `offering.price.cached_input` (USD per 1,000,000 tokens; required **if and only if** $N_{\text{cache}} > 0$)

$$\text{cost}_k = \frac{p_{\text{in}, k} \cdot N_{\text{in}} + p_{\text{out}, k} \cdot N_{\text{out}} + p_{\text{cache}, k} \cdot N_{\text{cache}}}{1{,}000{,}000}$$

When $N_{\text{cache}} = 0$, the cache term is omitted and
`offering.price.cached_input` is not required. Requiring both
`offering.price.input` and `offering.price.output` to be `known` on both
offerings — even if one of $N_{\text{in}}$ or $N_{\text{out}}$ is `0` — matches
`decision/computed.py::_cost_per_task` and prevents a half-priced offering card
from emitting a receipt.

**Batch mode (`batch == true`, `billing_mode == "batch"`):**

`registry/facets.yaml` defines `offering.price.batch_input` and
`offering.price.batch_output`, and has **no** `offering.price.batch_cached_input`
facet. Therefore:

- If `batch == true` and $N_{\text{cache}} > 0$, fail closed with
  `unavailable_reason: "non_comparable_billing_mode"`. Never combine
  synchronous cache-read rates with batch input/output rates.
- Otherwise, for each offering $k \in \{\text{recommended}, \text{baseline}\}$:
  - $p_{\text{batch\_in}, k}$ = `offering.price.batch_input` (USD per 1,000,000 tokens; required)
  - $p_{\text{batch\_out}, k}$ = `offering.price.batch_output` (USD per 1,000,000 tokens; required)

$$\text{cost}_k = \frac{p_{\text{batch\_in}, k} \cdot N_{\text{in}} + p_{\text{batch\_out}, k} \cdot N_{\text{out}}}{1{,}000{,}000}$$

If either offering records `not_offered` for `offering.price.batch_input` or
`offering.price.batch_output` (or `offering.price.cached_input` when
$N_{\text{cache}} > 0$), fail closed — never substitute the synchronous rate as
a fallback.

**Delta and percentage:**

$$\text{savings\_usd} = \text{cost}_{\text{baseline}} - \text{cost}_{\text{recommended}}$$

$$\text{savings\_percent} = \begin{cases} \dfrac{\text{savings\_usd}}{\text{cost}_{\text{baseline}}} \times 100 & \text{if } \text{cost}_{\text{baseline}} > 0 \\ \text{null} & \text{if } \text{cost}_{\text{baseline}} = 0 \end{cases}$$

- `savings_usd > 0`: recommended offering is cheaper than baseline by that
  exact USD amount for the stated `period`.
- `savings_usd == 0`: identical list-price cost.
- `savings_usd < 0`: recommended offering is more expensive than baseline by
  $|\text{savings\_usd}|$ USD for the stated `period`.

### Rounding, precision, canonical decimal formatting, and currency

- **Currency:** `"USD"` only. Any required price fact whose unit is not
  `usd_per_1m_tokens` (for example `cny_per_billing_period`,
  `usd_per_billing_period`, or a non-token unit) fails closed with
  `unavailable_reason: "unit_mismatch"`. ModelSpec never performs FX conversion.
- **Canonical rate string formatting (`value_usd_per_1m_tokens`):** convert raw
  snapshot numeric values via `d = Decimal(str(raw_value))`, strip redundant
  trailing fractional zeros while retaining at least 2 decimal places, and
  format in fixed-point notation (never scientific notation): if `d.normalize()`
  has fewer than 2 fractional digits, quantize to `Decimal("0.01")`; otherwise
  emit `format(d.normalize(), "f")` (so `1.2` → `"1.20"`, `3` → `"3.00"`,
  `0.75` → `"0.75"`, `0.075` → `"0.075"`, `0.0005` → `"0.0005"`).
- **Canonical monetary precision:** compute exact unrounded `Decimal` values for
  $\text{cost}_{\text{recommended}}$, $\text{cost}_{\text{baseline}}$, and
  $\text{savings\_usd} = \text{cost}_{\text{baseline}} - \text{cost}_{\text{recommended}}$,
  then quantize each reported USD field to `Decimal("0.000001")` (**6 decimal
  places**, micro-dollars) using `ROUND_HALF_EVEN` and emit fixed-point decimal
  strings (`"114.000000"`, `"-12.500000"`). Quantize `savings_percent` to
  `Decimal("0.01")` (**2 decimal places**) using `ROUND_HALF_EVEN` (`"60.00"`,
  `"-15.20"`).
- **Exact formula transparency:** every available receipt includes human- and
  machine-readable `formula` strings showing the exact inputs and canonical
  per-token rates (following `decision/computed.py::_cost_per_task`).
- **Display precision (human surfaces):** CLI text and summaries may format
  amounts $\ge \$1.00$ to 2 decimal places (`$0.01`) and sub-dollar per-call
  amounts to up to 4–6 significant decimals, while always preserving exact
  6-decimal-place strings in JSON (proposed in section 7).

### Read-date provenance (`price_as_of` and `verified_at`)

Every rate fact used in an available receipt carries its own provenance entry
under `rates.recommended` and `rates.baseline`:

| Field | Type | Source in snapshot |
| --- | --- | --- |
| `facet` | string | Exact facet ID (e.g. `"offering.price.input"`). |
| `value_usd_per_1m_tokens` | string (canonical decimal) | Exact verified rate from `FactValue.value`, formatted per the canonical rate rule above. |
| `unit` | `"usd_per_1m_tokens"` | From `registry/facets.yaml`. |
| `record_id` | string | `fact.record_id` in the snapshot's `record_table`. |
| `source_ids` | list[string] | Registered source IDs from `record["sources"]`. |
| `source_urls` | list[string] | Canonical URLs via `snapshot.source_url(sid)`. |
| `verified_at` | ISO date (`YYYY-MM-DD`) | `record["verification"]["date"]` (same rule as `decision/explain.py::verified_at`). |
| `effective_from` | ISO date or `null` | Present when the rate carries a dated price schedule (`decision/dated_prices.py`, `decision/snapshot_compiler.py`). |
| `effective_until` | ISO date or `null` | Same, for an end-dated price schedule. |
| `qualifiers` | object (optional) | Any qualifiers on the fact record (for example, lowest prompt-length band or cache-write note, per `registry/facets.yaml`). |

At the top level of the receipt:

- `price_as_of`: the **minimum (oldest)** `verified_at` date across *all* rate
  facts used for both recommended and baseline offerings. Using the weakest-link
  date ensures a receipt never presents itself as fresher than its oldest price
  input.
- `snapshot_as_of`: the snapshot's `as_of` date (`eligibility_as_of`).
- `decision_date`: the UTC calendar day (`YYYY-MM-DD`) on which freshness and
  dated price schedules were evaluated.
- `max_price_age_days`: the receipt's own dedicated price-age constant
  (`RECEIPT_MAX_PRICE_AGE_DAYS`, proposed initial value `45`), defined in the
  savings-receipt module and **not** coupled to display-only
  `decision/staleness.py::STALE_DAYS_FAST` (which governs UI labels only and
  may change independently).

**Freshness clock rule (`decision_date`):**

- On live Worker requests (`POST /v1/decide`), `decision_date` is **always** the
  UTC calendar day of the live request (matching the UTC date of
  `attestation.issued_at` when attested). Never fall back to `snapshot_as_of` on
  live requests, because doing so would freeze the clock on an outdated snapshot
  and hide aged prices.
- In offline library calls or operator replays, the caller must pass an explicit
  `as_of: date` (CLI `--as-of YYYY-MM-DD`); the receipt module never reads a
  wall clock implicitly and never silently substitutes `snapshot_as_of`.

**Prompt-length bands and cache-write qualifiers:** `registry/facets.yaml`
records lowest-band pricing with the band as a qualifier (for example
`<= 200K input tokens`), and records cache-write surcharges as a qualifier on
`offering.price.cached_input`. Any qualifier present on a used rate is copied
into `rates.*[].qualifiers` and surfaced in `receipt.warnings` (for example
`cache_write_fees_excluded` when `cached_input_tokens > 0`, and
`lowest_prompt_band_rate` when a band qualifier exists). Because a
`period: "monthly"` aggregate token count masks per-call prompt sizes (a
monthly total of 50M input tokens could consist of 250K-token calls billed at a
higher tier), see [section 7](#7-owner-decisions-required-before-implementation)
for the owner decision on `volume.max_call_input_tokens` and fail-closed band
handling.

### Exact null / refusal cases (`unavailable_reason`)

When any failure condition holds, the receipt returns `status: "unavailable"`,
sets `recommended_cost_usd`, `baseline_cost_usd`, `savings_usd`,
`savings_percent`, `price_as_of`, `rates`, and `formula` to `null`, emits one
`unavailable_reason`, and populates `unavailable_detail` naming the specific
offering ID(s) and facet(s) that caused the refusal.

Evaluated in strict deterministic precedence order — resolving both offerings
before inspecting billing modes or price facts — so multiple simultaneous
failures always yield the same code:

| Priority | `unavailable_reason` | Trigger condition |
| --- | --- | --- |
| 1 | `missing_volume` | Caller volume has `input_tokens + output_tokens + cached_input_tokens == 0`, or a required volume field is absent on an internal call. |
| 2 | `no_single_recommendation` | Decision did not yield a single separated banded winner (`status` is `no_feasible` or `partial`, `bands` is `null`, `answer` is `null`, or `answer.kind == "tied"`). |
| 3 | `baseline_is_recommended` | Requested `baseline_offering_id` equals the resolved recommended offering ID. |
| 4 | `missing_baseline_price` *(resolution)* | Requested `baseline_offering_id` is not present in the loaded snapshot (checked before billing-mode inspection because a missing offering has no billing mode to inspect). |
| 5 | `non_comparable_billing_mode` | Either resolved offering is a subscription plan (`offering.subscription.*` / `offering.plan.price_monthly`), a self-hosted bare model row (`kind == "model"` / `own_hardware`), a zero-marginal estate row, or the request combines `batch: true` with `cached_input_tokens > 0` (or exceeds a structured prompt-length band ceiling, if adopted in section 7). |
| 6 | `missing_recommended_price` | Any required price facet on the recommended offering is not `known` (`unknown`, `not_disclosed`, `requires_contract`, `not_applicable`), holds `not_offered` (e.g. no batch or cache offering), or is non-finite. |
| 7 | `missing_baseline_price` *(rate)* | Any required price facet on the resolved baseline offering is not `known`, holds `not_offered`, or is non-finite. |
| 8 | `unit_mismatch` | Any required price facet on either offering does not have unit `usd_per_1m_tokens`. |
| 9 | `stale_or_disputed_price` | Any required price facet on either offering: (a) lacks a two-key `verified_at` date (including cite-only unverified prices under the proposed strict rule), (b) has `(decision_date - verified_at).days > max_price_age_days`, (c) falls outside its dated `[effective_from, effective_until]` schedule on `decision_date`, or (d) is held, quarantined, or disputed by an uncleared mismatch verdict (`decision/held_list.py`, `decision/quarantine_clearing.py`). |

---

## 4. Envelope integration (REV-8)

### Production trust chain and REV-8 dependency

Under `DATA_SPLIT_ENABLED`, the production Worker's embedded decision snapshot
is **private** (built from `modelspec-data`) and verified by the Worker using
HMAC-SHA256 (`MODELSPEC_SNAPSHOT_KEY`, `decision/snapshot_loader.py` and
`api/worker/src/decide_service.py`). Public and retained blog snapshots use
pinned Ed25519 keys (`decision/snapshot_keys.json`), and both paths share
canonical JSON (`decision.snapshot_loader.canonical_json`: sorted keys, compact
`,` / `:` separators, UTF-8).

Because production snapshots are private and authenticated with a server-only
HMAC secret, a third-party auditor cannot download the production snapshot to
replay a decision locally. **REV-8** closes that gap by having the Worker sign a
timestamped **decision attestation envelope** with a dedicated Ed25519
attestation key whose public key is pinned in `modelspec-dev`.

**Rollout relationship with REV-8:**

- **Proposed default (with or after REV-8):** `savings_receipt` rides inside the
  signed REV-8 `attestation` envelope (and is mirrored at top level on the HTTP
  response for direct client access), so every issued receipt is
  cryptographically tamper-evident from day one.
- **Alternative (before REV-8):** shipping top-level `savings_receipt` on
  `POST /v1/decide` before REV-8 is built is technically possible behind a
  feature flag, but such receipts are unsigned and cannot be verified offline by
  a third party with `modelspec verify`. Whether to wait for REV-8 or allow
  unsigned receipts first is an explicit owner decision in
  [section 7](#7-owner-decisions-required-before-implementation).

### How `savings_receipt` rides inside the REV-8 envelope

Binding `savings_receipt` inside the same Ed25519 signature over the decision
means a third party — an auditor, finance reviewer, or downstream agent — does
not have to trust the caller's spreadsheet or the caller's claim about what
ModelSpec recommended.

```json
{
  "attestation": {
    "envelope_version": "1.0",
    "issued_at": "2026-12-16T14:22:05Z",
    "decision_id": "dec_0123456789abcdef01234567",
    "spec_hash": "sha256:9f2c1e4b7a0d3f6e8c5b2a1d4e7f0c3b6a9d2e5f8c1b4a7d0e3f6c9b2a5d8e1f",
    "snapshot_id": "snap_0123456789abcdef",
    "snapshot_content_hash": "sha256:4a5b6c7d8e9f0123456789abcdef0123456789abcdef0123456789abcdef0123",
    "snapshot_signature_verified": true,
    "build": {
      "commit": "0123456789abcdef0123456789abcdef01234567",
      "export_schema_version": "3.0",
      "eligibility_as_of": "2026-12-16"
    },
    "method": {
      "contract_version": "3.0",
      "ranking_method_version": "decision-bands-v2.7",
      "floors_hash": "sha256:11223344556677889900aabbccddeeff00112233445566778899aabbccddeeff"
    },
    "evidence_basis": {
      "recommended": {
        "model": "acme/model-a",
        "offering_id": "acme-cloud/acme/model-a/global/standard",
        "verified_benchmarks": 3,
        "direct_benchmarks": 2,
        "cite_only_inputs": false
      }
    },
    "decision_digest": "sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
    "savings_receipt": {
      "receipt_version": "1.0",
      "status": "available",
      "unavailable_reason": null,
      "unavailable_detail": null,
      "currency": "USD",
      "billing_mode": "standard",
      "period": "monthly",
      "volume": {
        "input_tokens": 50000000,
        "output_tokens": 10000000,
        "cached_input_tokens": 20000000
      },
      "recommended": {
        "offering_id": "acme-cloud/acme/model-a/global/standard",
        "offering": {
          "model": "acme/model-a",
          "provider": "acme-cloud",
          "region": "global",
          "tier": "standard"
        }
      },
      "baseline": {
        "source": "caller_named",
        "offering_id": "globex-ai/acme/model-b/global/standard",
        "offering": {
          "model": "acme/model-b",
          "provider": "globex-ai",
          "region": "global",
          "tier": "standard"
        }
      },
      "recommended_cost_usd": "114.000000",
      "baseline_cost_usd": "285.000000",
      "savings_usd": "171.000000",
      "savings_percent": "60.00",
      "price_as_of": "2026-12-10",
      "snapshot_as_of": "2026-12-16",
      "decision_date": "2026-12-16",
      "max_price_age_days": 45,
      "rates": {
        "recommended": [
          {
            "facet": "offering.price.input",
            "value_usd_per_1m_tokens": "1.20",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_a1b2c3d4e5f6",
            "source_ids": ["src_acme_pricing"],
            "source_urls": ["https://pricing.acme-cloud.example/tokens"],
            "verified_at": "2026-12-12",
            "effective_from": null,
            "effective_until": null
          },
          {
            "facet": "offering.price.output",
            "value_usd_per_1m_tokens": "4.80",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_a1b2c3d4e5f7",
            "source_ids": ["src_acme_pricing"],
            "source_urls": ["https://pricing.acme-cloud.example/tokens"],
            "verified_at": "2026-12-12",
            "effective_from": null,
            "effective_until": null
          },
          {
            "facet": "offering.price.cached_input",
            "value_usd_per_1m_tokens": "0.30",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_a1b2c3d4e5f8",
            "source_ids": ["src_acme_pricing"],
            "source_urls": ["https://pricing.acme-cloud.example/tokens"],
            "verified_at": "2026-12-12",
            "effective_from": null,
            "effective_until": null
          }
        ],
        "baseline": [
          {
            "facet": "offering.price.input",
            "value_usd_per_1m_tokens": "3.00",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_b1c2d3e4f5a6",
            "source_ids": ["src_globex_pricing"],
            "source_urls": ["https://pricing.globex.example/api"],
            "verified_at": "2026-12-10",
            "effective_from": null,
            "effective_until": null
          },
          {
            "facet": "offering.price.output",
            "value_usd_per_1m_tokens": "12.00",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_b1c2d3e4f5a7",
            "source_ids": ["src_globex_pricing"],
            "source_urls": ["https://pricing.globex.example/api"],
            "verified_at": "2026-12-10",
            "effective_from": null,
            "effective_until": null
          },
          {
            "facet": "offering.price.cached_input",
            "value_usd_per_1m_tokens": "0.75",
            "unit": "usd_per_1m_tokens",
            "record_id": "rec_b1c2d3e4f5a8",
            "source_ids": ["src_globex_pricing"],
            "source_urls": ["https://pricing.globex.example/api"],
            "verified_at": "2026-12-10",
            "effective_from": null,
            "effective_until": null
          }
        ]
      },
      "formula": {
        "recommended": "(1.20 * 50,000,000 + 4.80 * 10,000,000 + 0.30 * 20,000,000) / 1,000,000 = 114.000000 USD",
        "baseline": "(3.00 * 50,000,000 + 12.00 * 10,000,000 + 0.75 * 20,000,000) / 1,000,000 = 285.000000 USD",
        "savings": "285.000000 - 114.000000 = 171.000000 USD (60.00%)"
      },
      "warnings": ["cache_write_fees_excluded"]
    },
    "signature": {
      "alg": "ed25519",
      "key_id": "ed25519-attest-0123456789abcdef",
      "domain": "modelspec.decision-attestation@1",
      "value": "<base64-ed25519-signature>"
    }
  }
}
```

### Signing boundary, `decision_digest`, and domain separation

- **Signed message:**
  `b"modelspec.decision-attestation@1\0" + canonical_json(payload_without_signature)`.
  `signature` is excluded before hashing and signing.
- **`decision_digest` exclusion boundary:** `decision_digest` is
  `"sha256:" + sha256(canonical_json(base_decision)).hexdigest()`, where
  `base_decision` is the HTTP response body **with top-level `attestation` and
  top-level `savings_receipt` removed**. Excluding `attestation` prevents
  self-reference; excluding the top-level `savings_receipt` mirror ensures
  `decision_digest` commits strictly to the underlying Decision (while the
  receipt itself is committed verbatim inside `attestation.savings_receipt`).
- **Unsigned / sandbox guard:** if `snapshot.signature_verified` is `false`
  (for example on the sandbox tier in `api/worker/src/access_sandbox.py`, or in
  an unsigned local dev run), the Worker **never** signs an attestation with a
  live Ed25519 key. Sandbox responses omit `attestation.signature` and set
  `snapshot_signature_verified: false`.

### Independent third-party verification (`modelspec verify`)

The published `modelspec-dev` CLI (`cli/modelspec/cli.py`) currently has no
`verify` subcommand (the repository-only `ops_cli/verify_cmd.py` verifies source
extraction queues). REV-8 introduces offline, keyless `modelspec verify <file>`
on `modelspec-dev`, using pinned Ed25519 public keys bundled in the CLI package
(mirroring `decision/snapshot_keys.json`).

Given a saved attestation JSON file (containing a `savings_receipt`),
`modelspec verify <attestation.json>` performs four deterministic checks with
**zero network calls, zero API key, and no access to the private production
snapshot**:

1. **Cryptographic integrity:** verifies the Ed25519 `signature` over
   `b"modelspec.decision-attestation@1\0" + canonical_json(payload)` against the
   pinned public key for `signature.key_id`. Fails if the key is unknown, the
   signature is invalid, or any byte (volume, rate, date, offering, or total)
   was edited after issuance.
2. **Decision binding:** verifies that `savings_receipt.recommended.offering_id`
   matches `evidence_basis.recommended.offering_id`, that
   `snapshot_signature_verified` is `true`, and (when the full decision JSON is
   also supplied via `--decision <file>`) that `decision_digest` equals
   `sha256(canonical_json(decision_without_attestation_and_receipt))`.
3. **Independent math recomputation:** parses every rate in `rates.recommended`
   and `rates.baseline` and every token count in `volume` as exact `Decimal`,
   re-runs the [section 3](#3-exact-calculation-method) formula locally, and
   asserts exact string equality with `recommended_cost_usd`,
   `baseline_cost_usd`, `savings_usd`, and `savings_percent` (or, for
   `status: "unavailable"`, asserts that all dollar/percent/rates/formula fields
   are `null` and `unavailable_reason` is a valid member).
4. **Provenance and freshness consistency:** asserts that every rate carries
   `unit == "usd_per_1m_tokens"`, a non-empty `record_id`, at least one
   first-party `source_urls` entry (which the auditor can inspect directly
   against the provider's published pricing page), and a `verified_at` date;
   asserts `price_as_of == min(rate.verified_at)`; asserts
   `decision_date` matches the UTC calendar day of `issued_at`; and asserts that
   no rate was older than `max_price_age_days` on `decision_date` nor outside
   its `[effective_from, effective_until]` window.

**Operator / internal replay:** an operator holding the referenced snapshot
artifact (or verifying against a retained public snapshot) can additionally run
internal snapshot-level replay (`--snapshot <snap.json.gz>`) to confirm
`snapshot_content_hash` and verify that every `record_id` and rate value in
`savings_receipt.rates` matches the snapshot byte for byte. Third-party
customers never need snapshot access; their trust anchor is the pinned Ed25519
attestation signature, local `Decimal` recomputation, and the cited first-party
provider URLs.

---

## 5. CLI / API / MCP surface

### Contract versioning and enum stability (MODEL-59)

Under the [decision contract versioning rule](../decision-contract.md#versioning-model-59),
widening an existing field's range requires a major bump, while adding an
optional response field or accepting a new optional request control is
backward-compatible:

- `savings_receipt` is an **opt-in** request control and an **optional**
  top-level response field (absent when not requested).
- Callers that do not send `savings_receipt` receive byte-identical responses on
  both complete contract `3.0` and bounded representation `2.0`.
- No existing required field on Decision `3.0` or BoundedDecision `2.0` becomes
  optional, nullable, or gains a new enum value. This is an **additive minor
  change** with zero contract major bump on either existing contract.
- **`receipt_version` follows MODEL-59 independently** (starting at `"1.0"`),
  just like `bounded_version` does for `BoundedDecision`. Widening any field
  inside `savings_receipt` bumps `receipt_version` major without forcing a major
  bump on Decision `3.0`.

**Proposed enum contract for `receipt_version: "1.0"`** (closed vs open status
subject to owner approval in section 7):

| Field | Kind | Values in `1.0` | Widening rule |
| --- | --- | --- | --- |
| `status` | **closed** | `"available"`, `"unavailable"` | New value bumps `receipt_version` major. |
| `billing_mode` | **closed** | `"standard"`, `"batch"` | New value bumps `receipt_version` major. |
| `period` | **closed** | `"per_call"`, `"monthly"` | New value bumps `receipt_version` major. |
| `baseline.source` | **closed** (pre-reserved) | `"caller_named"`, `"runner_up"` | Both values are reserved in `1.0` (only `"caller_named"` is emitted in v1) so enabling opt-in `runner_up` later requires no `receipt_version` major bump. |
| `unavailable_reason` | **closed** (proposed; see §7) | The 8 codes listed in [section 3](#exact-null--refusal-cases-unavailable_reason) | Closed lets strict clients branch exhaustively (new code bumps `receipt_version` major); alternative open-set option is listed in section 7. |
| `warnings` | **open** | Lowercase codes (e.g. `"cache_write_fees_excluded"`, `"lowest_prompt_band_rate"`) | Matches `Decision.warnings`: clients must accept unknown codes; new warning codes are never a widening. |

### HTTP API (`POST /v1/decide`)

- Accepts optional `savings_receipt` object alongside the Spec (and alongside
  `fields`, `evidence_for`, `router_config`).
- When present and valid, returns `savings_receipt` at the top level of the
  response (and inside `attestation` when REV-8 attestation is enabled).
- **Unavailable example** (same endpoint, HTTP `200`, decision still answered
  normally; receipt fails closed):

```json
{
  "savings_receipt": {
    "receipt_version": "1.0",
    "status": "unavailable",
    "unavailable_reason": "stale_or_disputed_price",
    "unavailable_detail": "globex-ai/acme/model-b/global/standard: offering.price.output verified_at 2026-10-01 exceeds max_price_age_days (45) on 2026-12-16",
    "currency": "USD",
    "billing_mode": "standard",
    "period": "monthly",
    "volume": {
      "input_tokens": 50000000,
      "output_tokens": 10000000,
      "cached_input_tokens": 0
    },
    "recommended": {
      "offering_id": "acme-cloud/acme/model-a/global/standard",
      "offering": {
        "model": "acme/model-a",
        "provider": "acme-cloud",
        "region": "global",
        "tier": "standard"
      }
    },
    "baseline": {
      "source": "caller_named",
      "offering_id": "globex-ai/acme/model-b/global/standard",
      "offering": {
        "model": "acme/model-b",
        "provider": "globex-ai",
        "region": "global",
        "tier": "standard"
      }
    },
    "recommended_cost_usd": null,
    "baseline_cost_usd": null,
    "savings_usd": null,
    "savings_percent": null,
    "price_as_of": null,
    "snapshot_as_of": "2026-12-16",
    "decision_date": "2026-12-16",
    "max_price_age_days": 45,
    "rates": null,
    "formula": null,
    "warnings": []
  }
}
```

- **Bounded representation (`2.0`), contract amendment, and byte budget:**
  - **Required contract-doc amendment:** [`docs/decision-contract.md`](../decision-contract.md#a-separate-representation-versioned-on-its-own)
    currently states *"Any non-null control opts into `BoundedDecision`"*. The
    implementation PR must amend that sentence in `docs/decision-contract.md` to
    except `savings_receipt`: passing `savings_receipt` alone (without `fields`,
    `evidence_for`, or `router_config`) keeps the complete `3.0` Decision
    representation rather than switching to `BoundedDecision`.
  - **Byte budget:** `decision/bounded.py` enforces `AGENT_BYTES = 16_384`
    total MCP text bytes and `RESPONSE_BYTES` (`decision/bounded.py:58`,
    `AGENT_BYTES - MCP_ENVELOPE_BYTES - MCP_CONTENT_RESERVE_BYTES`, or
    `DRILL_DOWN_BYTES` when `evidence_for` is set) for the compact UTF-8
    bounded HTTP body. Following the `router_config` pattern, when the caller
    explicitly requests `savings_receipt` on a bounded response, the receipt is
    **never** partially stripped of provenance (`rates`, `record_id`,
    `price_as_of`, `formula`, or `warnings`). If the complete receipt cannot fit
    alongside essential bounded fields within `RESPONSE_BYTES` (and total MCP
    text within `AGENT_BYTES`), the Worker returns HTTP `400 invalid_spec`
    naming `savings_receipt` and advising the caller to lower `limit`, narrow
    `fields`, or request a complete `3.0` Decision.
- **Access control and metering:** inherits `POST /v1/decide`'s existing keyed
  access rules (machine access requires an API key). This design introduces no
  new price, plan, or credit surcharge; any future tier or credit decision is
  reserved to the owner ([section 7](#7-owner-decisions-required-before-implementation)).

### CLI (`modelspec-dev`)

Additive opt-in flags on `modelspec decide`:

```sh
modelspec decide --spec FILE.yaml \
  --savings-baseline globex-ai/acme/model-b/global/standard \
  --savings-period monthly \
  --savings-input-tokens 50000000 \
  --savings-output-tokens 10000000 \
  --savings-cached-input-tokens 20000000 \
  [--savings-max-call-input-tokens 120000] \
  [--savings-batch] \
  [--attest-out receipt-attestation.json] \
  [--json]
```

And an optional file shortcut `--savings-file FILE.yaml|json` (mutually
exclusive with the individual `--savings-*` flags) for teams that keep standard
workload profiles in version control.

**Terminal rendering rules:**

- When `status == "available"` and `savings_usd > 0`: prints recommended and
  baseline offerings, caller-supplied token volume and period, `price_as_of`,
  each offering's USD cost, and *"Estimated list-price savings: $171.00/month
  (60.00%)"*.
- When `status == "available"` and `savings_usd < 0`: prints *"Higher list-price
  cost than baseline: +$X.XX/month (-Y.YY%)"* — never omits or flips the sign.
- When `status == "unavailable"`: prints *"Savings receipt unavailable
  (`<unavailable_reason>`): `<unavailable_detail>`"* and prints **no** dollar
  figure.
- Offline third-party verification (from REV-8; no API key or snapshot file
  required):

```sh
modelspec verify receipt-attestation.json [--decision decision.json] [--json]
```

*(Operator/internal snapshot replay uses an internal `--snapshot <snap.json.gz>`
flag in repository tooling, not required for third-party customer audits.)*

### MCP (`decide` tool on `api.modelspec.dev/mcp`)

- Adds optional `savings_receipt` property to the `decide` tool input schema in
  `mcp/src/schema.ts`, forwarded unchanged to `POST /v1/decide`.
- When `savings_receipt` is present in the tool response, `must_mention` /
  `agent-copy.json` instructs the agent:
  - Always state the baseline offering, caller-supplied volume and period, and
    `price_as_of` date beside any savings figure.
  - If `savings_usd < 0`, state plainly that the recommended offering costs more
    than the baseline at list prices.
  - If `status == "unavailable"`, report `unavailable_reason` and state **no**
    dollar amount or rough estimate.

---

## 6. Non-goals and invariants

### Invariants (must be held by unit and contract tests)

1. **No inferred volume.** `DEFAULT_TASK_TOKENS` (`40,000` / `4,000`) never
   enters a savings receipt; volume is strictly caller-supplied.
2. **No fabricated cache or batch ratios.** `cached_input_tokens` is `0` unless
   the caller supplies an integer count; `batch` is `false` unless explicitly
   set `true`.
3. **No hidden negative savings.** Whenever
   $\text{cost}_{\text{recommended}} > \text{cost}_{\text{baseline}}$,
   `savings_usd < 0` and `savings_percent < 0` (for positive baseline cost) are
   emitted verbatim.
4. **No cross-billing-mode comparisons.** Subscription plans
   (`offering.subscription.*`, `offering.plan.price_monthly`), self-hosted
   hardware (`own_hardware`), and estate zero-marginal overrides are never
   mixed with per-token API rates (`non_comparable_billing_mode`).
5. **No price interpolation, currency conversion, or discount guessing.** Never
   convert `offering.subscription.price_cny`, never assume batch pricing is
   "50% of synchronous", and never substitute synchronous rates when a batch or
   cache facet is `not_offered` or `unknown`.
6. **No silent use of stale, unverified, or disputed prices.** Any held,
   quarantined, expired, unverified, or stale price fails closed to
   `unavailable` (`stale_or_disputed_price`), evaluated against the live UTC
   `decision_date` (or explicit `--as-of` offline), never falling back to
   `snapshot_as_of`.
7. **Zero ranking side-effects.** Running `decide` with and without
   `savings_receipt` produces identical `spec_hash`, `decision_id`, `status`,
   `answer`, `bands`, and `results`.
8. **No server-side retention of caller volume.** Like `estate`
   ([`../decide-api.md`](../decide-api.md#estate-model-179)), caller volume
   profiles exist only in the request and response/attestation bytes; the Worker
   never stores or logs caller token counts or baseline choices.

### Explicit non-goals

- Modelling negotiated enterprise discounts, committed-use credits, volume
  rebates, or regional taxes.
- Multi-currency receipts or live FX conversion.
- Self-hosted hardware Total Cost of Ownership (GPU depreciation, electricity,
  utilisation, or ops overhead).
- Cache-write surcharges or prompt-cache storage fees (excluded until/unless
  dedicated verified facets are added to `registry/facets.yaml`).
- Issuing financial invoices, tax documents, or binding provider billing
  guarantees: a savings receipt is a verifiable arithmetic comparison of dated
  published list prices at caller-supplied volume.

---

## 7. Owner decisions required before implementation

Before any implementation ticket opens code, Jamie must decide and approve each
of the following:

1. **Ship order relative to REV-8.** Should savings receipts wait for REV-8 so
   every receipt is signed inside the Ed25519 attestation envelope from day one,
   or may an unsigned top-level `savings_receipt` ship on `POST /v1/decide`
   behind a default-off feature flag before REV-8 lands?
   *Proposed:* wait for REV-8 so receipts are cryptographically verifiable from
   first release.
2. **Implicit runner-up baseline (`baseline_mode`).** Should v1 require an
   explicit `baseline_offering_id` on every receipt request, or also allow an
   opt-in `baseline_mode: "runner_up"` (restricted to separated answers with
   non-empty `bands.rest`)?
   *Proposed:* require `baseline_offering_id` unconditionally in v1; revisit
   opt-in `runner_up` only if callers explicitly request it.
3. **Enum closed vs open policy (`receipt_version: "1.0"`).** Confirm that
   `status`, `billing_mode` (`"standard"`, `"batch"`), `period`, and
   `baseline.source` (pre-reserving `"caller_named"` and `"runner_up"`) are
   closed, `warnings` is open, and decide whether `unavailable_reason` should be
   **closed** (exhaustive client matching; adding a code bumps `receipt_version`
   major) or **open** (extensible like `Decision.warnings`).
   *Proposed:* keep `unavailable_reason` closed in `1.0` so strict clients can
   handle every refusal case explicitly.
4. **Maximum price age (`RECEIPT_MAX_PRICE_AGE_DAYS`).** What dedicated maximum
   age in days should govern savings receipts before failing closed with
   `stale_or_disputed_price` (kept separate from display-only
   `decision/staleness.py`)?
   *Proposed:* `45` days, matching the weekly price re-read cadence.
5. **Cite-only prices (`cite_only_not_machine_verified`).** Should a price fact
   admitted only by citation (no two-key verification; `verified_at: null`) fail
   closed with `stale_or_disputed_price`, or be permitted with a mandatory
   `cite_only_not_machine_verified` warning using `retrieved_at` as
   `price_as_of`?
   *Proposed:* fail closed in v1 — receipts accept two-key verified prices only.
6. **Prompt-length price bands and monthly aggregate risk.** When a rate record
   carries a prompt-length band qualifier (for example `<= 200K input tokens`),
   a `period: "monthly"` aggregate token count masks individual per-call prompt
   sizes (a caller sending 250K-token prompts could be billed at a higher tier
   than the lowest-band list price). Decide between:
   - *(a)* Fail closed (`non_comparable_billing_mode`) whenever `per_call` input
     tokens (or optional `volume.max_call_input_tokens` on `monthly` requests)
     exceed a structured band ceiling, and emit with a mandatory
     `lowest_prompt_band_rate` warning when `monthly` omits
     `max_call_input_tokens`; or
   - *(b)* Fail closed on `monthly` requests against any banded offering unless
     the caller supplies `volume.max_call_input_tokens` within the band ceiling.
   *Proposed:* option *(a)* with `volume.max_call_input_tokens` supported from
   v1 so callers who want strict band checking on monthly volumes get fail-closed
   guarantees.
7. **Rounding and display granularity.** Confirm 6-decimal-place
   (`ROUND_HALF_EVEN`) canonical decimal strings in JSON, 2-decimal-place
   `savings_percent`, canonical fixed-point rate strings (`>= 2` fractional
   digits), and `$0.01` CLI display rounding for amounts $\ge \$1.00$ (with up to
   4–6 decimals for sub-dollar per-call figures).
   *Proposed:* adopt as specified.
8. **Signing key custody and feature flag (reserved to the owner: key custody
   and production switch).** Confirm a dedicated Ed25519 attestation key pair
   (`MODELSPEC_ATTESTATION_ED25519_KEY`, separate from the HMAC/Ed25519 snapshot
   signing keys) under REV-8, and a default-off Worker production switch
   (`SAVINGS_RECEIPT_ENABLED = "false"` in `api/worker/wrangler.jsonc`).
   *Proposed:* separate key pair and default-off flag.
9. **Pricing, tier gating, and legal wording (reserved to the owner: pricing,
   tiers, and legal terms).** Confirm whether savings receipts ship unpriced on
   all keyed `/v1/decide` calls (matching REV-8's unpriced attestation rollout)
   or carry a separate plan/credit rule, and confirm whether any
   list-price-comparison disclaimer is needed in `docs/legal/` before
   `SAVINGS_RECEIPT_ENABLED` is turned on.
   *Proposed:* ship unpriced on keyed `/v1/decide` first; review `docs/legal/`
   wording prior to activation.
