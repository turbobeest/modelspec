# The rank API (MODEL-68)

`POST https://api.modelspec.dev/v1/rank` returns a ranked shortlist for a
supplied environment, use case and constraints, computed per request from the
Worker's ranking catalogue.

**Access.** A machine call needs an API key. Keys, daily and burst limits, and
paid credits apply to `/v1/rank` as to the other data routes; see
[`api-access.md`](api-access.md) and [`billing.md`](billing.md). Health and
feedback stay keyless.

**Where the data comes from.** With the data split on (the production setting,
[`design/data-split.md`](design/data-split.md)), the Worker serves the exports
embedded in its own bundle at deploy time. It fetches nothing from the site, so
only a Worker deploy changes the data it answers from, and its catalogue can be
newer and larger than the site's frozen public image. In legacy mode (split
off) the Worker fetches the site's published export instead, as described under
[Architecture](#architecture).

**Deprecated (MODEL-316).** This is the retired fixed-benchmark ranking, kept
for existing callers. New work calls `POST /v1/decide`; every response carries
a `deprecation` block that says so.

This file is the design record: why the endpoint exists, how it is bundled and
deployed, and what it deliberately does not do. **Callers want
[`api.md`](api.md)** — the agent-facing reference — and
[`../api/worker/openapi.yaml`](../api/worker/openapi.yaml), which is generated
from this implementation by `api/worker/openapi.py` (MODEL-72).

This was the first piece of the enrichment layer, the origin that carries
keys, limits and billing (MODEL-69, MODEL-73, MODEL-75). Those now apply, as
above.

`export_origin` in health, rank and decide envelopes names the Worker's
configured public export origin. It is not proof of where an answer's data came
from: in split mode the Worker answers from its bundled data and never fetches
from that origin. `build.commit` (and, for decide, the snapshot ID) names the
data actually used. The field's meaning and range are unchanged.

## Catalogue counts

Health's `model_count` counts cards in the Worker's serving ranking catalogue;
`policy_model_count` counts cards in its policy catalogue. Both include retired
models. The additive `model_count_label` and `policy_model_count_label` fields
name those counts. They measure catalogue presence, not decision coverage.
The site's `/api/coverage.json` labels `catalogue.models` with `catalogue.label`
as cards in the frozen public data image. Its `board.models` counts active,
admitted decision models. With the data split enabled, the Worker embeds newer
private data, so its card counts can exceed the site's even when both builds
have the same engine commit. No count's meaning or numeric range changes.

## It is not a second ranker

The endpoint imports `pipeline.ranking.rank_report` — the function
`modelspec offline rank --json` calls. `api/worker/vendor.py` copies that file
and `api/ranking/engine.py` into the Worker bundle byte for byte at build time;
neither copy is committed, so there is no second file to drift.

That is why the Worker is written in Python rather than JavaScript, which was
the obvious choice for a Worker and is the wrong one here. The acceptance
criterion is a ranking **byte-identical** to the CLI's, and a port cannot keep
that promise:

```
>>> math.log10(0.5714285714285715)   CPython  bfcf1bdeeb6548ff
                                     V8       bfcf1bdeeb6548fe
```

Four of the 121 `log10` inputs that occur in today's catalogue differ by one ULP
between the two runtimes. The composite is rounded to two decimals only *after*
those terms are summed, so a one-ULP difference can move a published score. Four
today is four too many, and nothing stops the count from growing with the next
card. A port would have had to reimplement `log10` and `round`-half-to-even
bit-exactly — which is a fork with extra steps, and a fork that looks correct.

So: same source, same arithmetic, no test vectors needed to bridge two
implementations. `tests/test_rank_worker.py` runs twelve request/argv pairs
through both the endpoint and the real CLI over the whole catalogue and compares
the serialised bytes of `result`. What it is actually testing is the *adapter* —
whether a request maps onto the scorer's arguments the way the CLI does
(`--max-cost` applied before `rank_report`, `cost_weight=price_sensitivity or
None`, `include_rehosts`, `limit`), which is where a hand-written endpoint goes
wrong.

## Architecture

Legacy mode (data split off) is drawn below. In split mode the Worker reads the
same files from its own bundle (`api/worker/vendor.py --data-dir`), built from
the private data at deploy time, and makes no fetch.

```
models/*.md ──▶ pipeline/build.py ──▶ static JSON on Cloudflare Pages
                                      modelspec.dev/api/rank/{candidates,hardware}.json
                                            │  fetched per isolate, 5 min TTL
                                            ▼
                          Worker  modelspec-rank  (Python, Pyodide)
                            api/worker/src/entry.py       transport only
                            api/worker/src/rank_service.py  the answer
                            src/pipeline/ranking.py   ← vendored verbatim
                            src/api/ranking/engine.py ← vendored verbatim
                                            ▲
                                  POST api.modelspec.dev/v1/rank
```

In legacy mode the ranking path holds no data of its own and reads the same
public JSON the sites read. In split mode it reads its bundled copy. Either way
the ranking needs no D1 database or R2 bucket; the Worker's KV and Durable
Objects hold keys, credits and policy determinations, not the catalogue. A request
carries a **profile** — use case, environment, constraints — and never a prompt.
Widening these fields toward prompt text is a contract change under MODEL-59,
not a feature request.

## Request

```http
POST /v1/rank
content-type: application/json

{
  "use_case": "coding",
  "environment": {
    "hardware": "apple_m3_ultra",
    "hosting":  "local",
    "runtime":  "ollama"
  },
  "constraints": {
    "open_weights": true,
    "max_cost_per_million_input_tokens": 2.0,
    "price_sensitivity": 0.25,
    "include_rehosts": false
  },
  "limit": 10
}
```

Only `use_case` is required. Any unknown field is refused rather than ignored,
so a caller never believes a constraint was applied when it was not.

| Field | Maps onto | Notes |
|---|---|---|
| `use_case` | the profile | one of `api/ranking/engine.py`'s 51 |
| `environment.hardware` | `--fits` | a device id from `/api/rank/hardware.json` |
| `environment.hosting` | `--open-weights` | `local` and `self_hosted` require downloadable weights; `managed_api` narrows nothing |
| `environment.runtime` | `--open-weights` | a local runtime implies downloadable weights; anything else is recorded and reported as **unbound** |
| `constraints.open_weights` | `--open-weights` | |
| `constraints.max_cost_per_million_input_tokens` | `--max-cost` | applied before the scorer, as the CLI applies it |
| `constraints.price_sensitivity` | `--price-sensitivity` | 0–1; every shipped profile weights cost at 0 |
| `constraints.include_rehosts` | `--include-rehosts` | |
| `limit` | `--limit` | caps the **ranked** shortlist only; 0–100 |

`applied.unbound` is the honest half of this table. The published export carries
no runtime-level evidence, so `environment.runtime: "together_ai"` is echoed back
with the reason it filtered nothing instead of being quietly turned into a guess.
A null beats a guess here as everywhere else.

## Response

Every response — success or failure — carries `build.commit` and
`build.export_schema_version` (`"3.0"`, `pipeline/export.py`), plus
`service_commit`, the sha of the deployed Worker.

```jsonc
{
  "schema_version": "2.0",
  "endpoint": "rank",
  "build": { "commit": "b1cb67d…", "built_at": "…", "export_schema_version": "3.0" },
  "service_commit": "…",
  "export_origin": "https://modelspec.dev",
  "request": { … as received, normalised … },
  "applied": { "open_weights_only": true, "open_weights_required_by": "environment.hosting",
               "hardware_id": "apple_m3_ultra", "cost_weight": 0.25, "unbound": [ … ] },
  "policy":  { "min_benchmark_coverage": 0.5, "min_benchmark_count": 2, … },
  "ranking_status": "partial",
  "ranked_count": 126, "unranked_count": 1213, "candidates_considered": 1339,
  "unranked_candidates": { "count": 848, "cap": 10, "models": [
    { "model_id": "anthropic/claude-opus-5-5", "display_name": "Claude Opus 5.5",
      "release_date": "2026-09-22", "reason": "no_scores",
      "missing_benchmarks": ["aider_polyglot", …] }, … ] },
  "authoring_guide": {
    "state": "current",
    "model_id": "openai/gpt-5-6",
    "why": null,
    "guide": { "applies_to": {…}, "as_of": "2026-09-15", "status": "current",
               "sections": { "prompt_shape": [ { "text": "…",
                 "sources": [ { "url": "https://…", "accessed": "2026-09-15",
                                "kind": "provider-guidance" } ] } ] } }
  },
  "result": [ { "model_id": …, "score": …, "cost_input": …, "evidence_basis": "mixed", … } ]
}
```

`schema_version` is `"2.0"`. Rank and policy-check share one OpenAPI
`info.version`. 2.0 publishes ranges the 1.0 document omitted:
`benchmark_contributions` names the profile's benchmark ids and requires none
of them, `context_window`, `cost_input` and `scores_as_of` may be null, an
elimination `value` is a number, boolean or string, and an authoring-guide
section may be omitted.

`deprecation` (MODEL-316) is on every response the rank service writes: 200,
400, 422, 502 and access refusals. `/v1/rank` is the retired fixed-benchmark
ranking. A clean agent fell back to it when decide named no single leader, and
its stale scores sent the agent to older models while newer ones sat unranked.
The block says so and names what to call instead:

```jsonc
"deprecation": {
  "deprecated": true,
  "message": "Legacy v1: the retired fixed-benchmark ranking. …",
  "next": { "method": "POST", "url": "https://api.modelspec.dev/v1/decide",
            "guide": "https://modelspec.dev/agents.md" }
}
```

It is a new always-present field, so `schema_version` stays `1.0` (MODEL-59).
The endpoint is not removed; existing callers keep working.

`result` rows are `pipeline.ranking.score` rows, unchanged. `evidence_basis` is
`pipeline/ranking.py::_basis` — `none`, `unverified-legacy`, `mixed`,
`partial-verified` or `verified`. It describes the provenance of the benchmark
inputs. It is **not** a quality verdict on the composite, and `verified` is not a
certificate.

**Order.** `result` is ordered by the unrounded total behind `score`, highest first; only exactly equal totals fall back to `display_name` (case-insensitive), then `model_id`, so two rows can print the same 2 dp `score` in either order (MODEL-620).

`authoring_guide` is the **recommended** model's card guide (`result[0]`),
always present on a 200 and a 422. It is not on each row, so the CLI
byte-identity of `result` holds. The Worker copies what
`/api/rank/candidates.json`.`authoring_guides` already holds — MODEL-8's dated,
sourced claims — and does not generate text at request time.

| `state` | meaning |
|---|---|
| `current` | the card's guide, `status: current` |
| `stale` | the card's guide, `status: stale` (MODEL-65: pinned `identity.version` moved). Served as stale, never rewritten to current |
| `absent` | no guide to serve. `guide` is `null`, never `""` |

`why` is set only when `state` is `absent`: `no_guide` (the recommended card
has none) or `no_recommendation` (the shortlist is empty, including `limit: 0`
and a 422). `guide` is the card payload, including `applies_to`, `as_of`,
`status`, and every claim's `sources` (`url`, `accessed`, `kind`). An older
export with no `authoring_guides` map degrades to `absent` / `no_guide`.

**Payload** (measured 2026-09-18, 1,339 candidates, 6 guides, all `current`,
0 stale). `candidates.json` is 2,289,044 bytes without the map and 2,318,171
with it (+29,127, 1.3%). A `POST /v1/rank` `coding` `limit: 1` body is 3,183
bytes without `authoring_guide` and 3,294 with the absent state (+111). The
largest card guide is 7,788 bytes (`anthropic/claude-fable-5-1`). Included by
default: an opt-in would make the field absences that MODEL-59 treats as a
major bump, and the bytes do not justify it. Re-measure if the guide count
grows by an order of magnitude. None of the six guided cards is currently
rankable under any profile — today's #1 is `absent` / `no_guide` until those
cards have enough benchmark evidence. That is the catalogue, not a serving bug.

**Tier.** Card data, same as the rest of `/v1/rank`: no extra charge beyond
the call itself, which is keyed and metered like any `/v1/rank` call. Not a
MODEL-80 determination: building the field reads no policy determination.

**MODEL-59.** `schema_version` stays `"1.0"`. `authoring_guide` is a new
always-present envelope field (absent is a *state*, not an omitted key).
`result` rows are unchanged. That is additive under the rule in
[`cli-contract.md`](cli-contract.md), not a range widening. A major bump here
would also bump policy-check: the two endpoints share one OpenAPI
`info.version`. `build.export_schema_version` was unmoved by that change: the new
`authoring_guides` map on `candidates.json` is an optional object, not a
widened field.

**`unranked_candidates`** (MODEL-110) names up to ten models the answer could
not rank: they passed every filter, their type is one the use case prefers, and
they lack the evidence — `reason` is `no_scores`, `below_count_floor` or
`below_coverage_floor`, with the profile benchmarks each is missing. Newest
`release_date` first, undated last. `count` is the uncapped total and never
exceeds `unranked_count`. It rides on a 200 and a 422 alike — on an
`insufficient_evidence` 422 it is the list of what would have ranked. It comes
from `rank_report`, like `result`, so `tests/test_rank_worker.py` holds it to
the CLI's bytes on every vector; the full semantics are in
[`cli-contract.md`](cli-contract.md). The Worker reads `release_date` from
`candidates.json`; an older export without it degrades to all-undated.

**MODEL-59, again.** A new always-present field, not a widened one: the
envelope stays `"1.0"`, `result` rows are unchanged, and the new
`release_date` on `candidates.json` rows leaves `export_schema_version` at
`"3.0"`.

`policy` comes from `api.ranking.engine.ranking_policy()`. The floors —
`MIN_BENCHMARK_COVERAGE = 0.50`, `MIN_BENCHMARK_COUNT = 2` — are not written
down anywhere in `api/worker/`; `tests/test_rank_worker.py` fails the build if
they ever are. Changing one is Jamie's call.

### Citation assurance

MODEL-411 adds `warnings`, `cited_facts`, and `cited_benchmarks` to rows with
cite-only inputs. The warning is `cite_only_not_machine_verified`. Cited fact
records retain their values with `verification: null` and a `citation` object
containing `status: cited`, source URLs, content hashes, and available fetch dates.
Cited benchmark scores retain their ranking contribution but never enter
`verified_contributions` or `verified_benchmark_coverage`. The existing
`unverified-legacy` basis bucket covers them; citation fields distinguish their
assurance from older flat scores. Closed `evidence_basis` values are unchanged.
These fields are additive under MODEL-59, so `schema_version` remains `1.0`.

Benchmark file exports keep cite-only catalogue results in the additive
`disposition.cited_results` array, with `citation: {status: "cited", url: ...}`.
Those rows are excluded from `disposition.verified_results`. Model fact exports
preserve fact IDs where present and add citation metadata to the affected record.
Flat benchmark scores with a cite-only shared source add `benchmarks.scores_citation`
to the model export. Their ranking and coverage rows carry citation metadata;
structured evidence for the same benchmark retains its existing precedence.

### Status codes

| Code | Meaning | CLI equivalent |
|---|---|---|
| `200` | a ranking. `result` is never empty | exit 0 |
| `400` | refused: `invalid_request`, `unknown_use_case`, `unknown_hardware`, `unknown_hosting`, `unknown_runtime` | exit 1 |
| `404` | no such endpoint, the bare root included. Names `/v1/health`, `/v1/rank` and `/v1/policy-check` | — |
| `405` | `/v1/rank` and `/v1/policy-check` take POST; `/v1/health` takes GET | — |
| `413` | body over 16 KiB | — |
| `422` | **no match** — see below | exit 2 |
| `502` | the published export could not be read | — |

### A no-match is an answer

A request that eliminates every candidate returns `422` with the constraint that
did it. It never returns `200` with an empty list, because a caller cannot act on
that.

```jsonc
{
  "ranking_status": "empty",
  "error": {
    "code": "no_match",
    "message": "no model survives constraints.max_cost_per_million_input_tokens=0.0: it took the pool from 1339 to 0.",
    "eliminated_by": { "constraint": "constraints.max_cost_per_million_input_tokens",
                       "value": 0.0, "survivors_before": 1339, "survivors_after": 0 },
    "elimination_trace": [ … every filter, in the order the scorer applies them … ],
    "relax": "constraints.max_cost_per_million_input_tokens"
  },
  "result": []
}
```

Two codes, because they send a caller in opposite directions:

* **`no_match`** — a filter emptied the pool. Relax the named constraint.
* **`insufficient_evidence`** — everything survived the filters and still nothing
  could be ordered honestly. `eliminated_by.constraint` is
  `policy.min_benchmark_coverage`. Loosening the constraints will not help; the
  catalogue does not have the benchmark coverage for that use case yet. Telling
  a caller "no match" here would send them off adjusting things that were never
  the problem.

An unknown device id is a `400`, not "nothing fits your GPU" — the same call
`modelspec offline rank --fits` makes, and for the same reason: those are
different answers.

## Deploying

`.github/workflows/rank-api.yml`. Deploys on push to `main` only; pull-request
runs never reach the `deploy` job or its secrets. **No hand deploys** — the
smoke test is the only thing that proves a deploy landed.

The `bundle` job runs on every pull request and is the cheap half of the safety
net: it vendors the scorer, imports the bundle in isolation (a new third-party
import in `pipeline/ranking.py` would break the Worker, and this catches it on
the PR), runs the byte-identity suite, builds the bundle with
`wrangler deploy --dry-run`, and walks the built bundle's import graph. The dry
run needs no credential.

The `deploy` job uses `CLOUDFLARE_API_MODELSPEC_TOKEN` — Workers Scripts:Edit,
Workers KV Storage:Edit and Workers Routes:Edit on the `modelspec.dev` zone, and
nothing else. It is **not** `CLOUDFLARE_API_TOKEN` (Pages).

Wrangler is pinned at `4.134.0`. Version `4.94.0` (the removed `graph-service`
used it) ships a workerd older than this Worker's `compatibility_date` and
refuses to start it.

### Issue an operator key

Use an operator key when a live-key test must not pass through Stripe Checkout.
Run the command from the repository root:

```sh
python scripts/issue_api_key.py \
  --owner x402-smoke \
  --label "Base Sepolia x402 smoke test" \
  --put
```

The command generates the same `live_` key and record as
`api/worker/src/access_keys.py`. It prints the secret once. Store the secret in
1Password. With `--put`, the script sends the record (never the secret) to the
Worker's operator route, `POST /internal/keys/state`, which writes the
authoritative key state in the `CREDITS` ledger object and then the `ACCESS`
KV cache. Without `--put`, it only prints the record, and the generated key is
not stored. The default tier is `free`; use `--tier <name>` only for a tier in
`api/worker/tiers.json`. `--api-base` points the scripts at another Worker,
such as staging.

`--put` needs the operator secret in the environment variable
`OPERATOR_KEY_SECRET`, the same value as the Worker secret of that name. Read
it from 1Password for the one command, for example with `op run`. The scripts
never print it. The route exists only while the Worker secret is set: unset,
it answers 404 and the scripts store nothing.

Save the full SHA-256 fingerprint from the output. Revoke the key by fingerprint:

```sh
python scripts/revoke_api_key.py <fingerprint> --put
```

Revocation marks the key revoked in the ledger key state and then in the KV
record, so the Worker returns `key_revoked`. A revocation that stops between
the two is finished by running the command again. Neither command writes the secret to a file.

### The MODEL-9 lesson, applied

MODEL-9 shipped three changes whose container-side code never ran, because the
smoke test could not tell a fresh deployment from an old instance still
answering. A Worker has no container to go stale, but a smoke test that only
checks "something answered 200" has the same blind spot.

So the deploy injects `--var BUILD_COMMIT:$GITHUB_SHA`, the Worker echoes it as
`service_commit` on `/v1/health` and on every response, and the smoke test polls
for up to five minutes and **fails** unless the value it reads is the sha it just
pushed. Then it exercises the contract against the live host:

1. `service_commit == $GITHUB_SHA`, and `export_loaded` is true.
2. `GET /` → 404 naming `POST /v1/rank`, `POST /v1/policy-check` and
   `GET /v1/health`.
3. `POST /v1/rank` → 200, non-empty, `build.commit` and `export_schema_version`
   present, `evidence_basis` on every row from the documented set, and the served
   floors still 0.50 / 2.
4. a no-match vector → 422 naming the eliminating constraint.
5. an unknown use case → 400.
6. `DELETE` on any of the three endpoints → 405.
7. `POST /v1/policy-check` → 200 with a per-platform verdict on every row,
   422 for `require_no_undetermined`, 400 for an empty policy
   (`docs/policy-check-api.md`).

Each failure has its own `::error::` line saying which case it is, and appends a
digest of what it actually read: the status, the **path** that was requested —
not the URL, so a query string added by a future check cannot reach a public run
log — and the first 200 bytes of the body.
`.github/scripts/check_rank_response.py` holds (2), (3) and (4) so the
assertions are reviewable and are themselves unit-tested in
`tests/test_ci_workflows.py`.

### The second scar: a red gate on a healthy deploy

MODEL-68's own deploy of `e0265a5` failed while the Worker it had just published
was live and correct. The workflow read each response with an inline
`json.loads`; the first thing it read was Cloudflare's `error code: 522` page,
because the route had been published 100 ms earlier and had not yet reached the
edge. The `JSONDecodeError` traceback, under GitHub's default `bash -e`, ended
the step before the five-minute retry loop got a second turn — the loop existed
precisely for that wait and never ran.

Two things follow, and both are pinned by tests:

* **The workflow parses nothing.** Every read of a body goes through
  `check_rank_response.py`, which describes an unreadable response (status, path,
  first bytes) instead of raising on it. `field` exits 0 whatever it read, so a
  body the poll loop cannot parse means *retry*, never *abort*.
* **Every check targets a path the route serves.** The route now covers the whole
  host, so this is no longer a way to test Cloudflare by accident.

### DNS (Jamie, already done 2026-09-17)

The Worker uses a **route**, not a Custom Domain: a Custom Domain creates its own
DNS record and the CI token has no DNS permission. Zone `modelspec.dev`:

| Type | Name | Content | Proxy |
|---|---|---|---|
| `AAAA` | `api` | `100::` | Proxied |
| `A` | `api` | `192.0.2.1` | Proxied |

`100::` is the discard prefix and `192.0.2.1` a documentation address:
nothing listens at either, and a request Cloudflare cannot match to a Worker
route is proxied to them and answered `522`. The `A` record was added on
2026-11-08 (MODEL-441). After the account move, the new zone answered IPv4
lookups for an AAAA-only host with no address, and `api.modelspec.dev` was
down for IPv4 clients until the record existed.

The route is therefore `api.modelspec.dev/*`, the whole host, and **not**
`/v1/*`. A narrower route would leave the bare root — and every typo, crawler and
health checker — reading a `522` that is indistinguishable from the endpoint
being down. The Worker answers those itself: a documented 404 in the same
envelope as the other errors, naming `/v1/health`, `/v1/rank` and
`/v1/policy-check`. It costs one
isolate invocation and no subrequest, because a 404 never touches the export.

A `522` from `api.modelspec.dev` now means one thing only: the route is not
bound. That is what the host returned before this Worker existed, and for a few
seconds after each deploy while the new route propagates.

## Local development

```bash
python api/worker/vendor.py --check      # generate packages under src/, prove imports
cd api/worker
uv sync --frozen
npm install --no-save wrangler@4.139.0
uv run pywrangler dev --local --var BUILD_COMMIT:dev
curl -s localhost:8787/v1/health
curl -s -X POST localhost:8787/v1/rank -H 'content-type: application/json' \
  -d '{"use_case":"coding","limit":3}'
```

`dev --local` reads the live export from `modelspec.dev`. The generated package
directories under `src/` are git-ignored; rerun `vendor.py` after touching
`pipeline/ranking.py` or `api/ranking/engine.py`.

Pywrangler owns `python_modules/` and recreates it from `pylock.toml` before
`dev`, `deploy`, or `versions`. It installs Pydantic and PyYAML for the decision
path. Repository packages belong under `src/`; putting them in
`python_modules/` loses them on the next sync.

## Measuring latency (MODEL-283)

`qa/latency_probe.py` measures DNS, TCP connect, TLS, TTFB, total duration,
encoded and decoded response bytes, `Server-Timing`, and the `cf-ray` colo.
Install `brotli` for its default `br, gzip` negotiation, or select `--encoding
gzip`. The only credential it reads is `MODELSPEC_API_KEY`. Without it the
probe measures nothing and writes a `skipped` report; with it, it records
HTTP refusals as statuses. It saves no request bodies, response bodies or keys.

```sh
python qa/latency_probe.py --count 30 --output /tmp/latency.json
```

`--shapes /tmp/shapes.json` accepts a list of `{name, path, method, body}`
objects for reproducing other request shapes. Use anonymous names and keep
private manifests outside the repository. Each sample opens a new connection.
The report retains the first call and separately aggregates later calls. A
first call is not proof of a cold isolate. The manual-only **API latency
probe** workflow runs generic public shapes on a GitHub runner and uploads
only measurement metadata.

Snapshot `Server-Timing` measures I/O, not synchronous compute: the
[Workers clock freezes between I/O operations](https://developers.cloudflare.com/workers/runtime-apis/performance/).
Subtracting it from TTFB does not isolate CPU time; that remainder includes
network transit and isolate startup. Use `scripts/profile_decide.py` and
`api/worker/profile_decide.cjs` for compute attribution and response-hash
comparisons under the pinned runtime.

Bundled rank exports and candidate records now join the decision snapshot in
deployment initialization. A fetched export prepares its candidate records
once per refresh. Explanation drivers materialise on first use per model and
dimension. Neither cache changes ranking or decision response fields.
Every body-bearing route negotiates Brotli or gzip through workerd's
[automatic response encoding](https://developers.cloudflare.com/workers/runtime-apis/response/),
including refusals. No Python compression package is deployed.

### Cold isolates and snapshot preparation (MODEL-283, part 2)

Every HTTP response now includes `isolate;desc="cold"` for the first request
attempt in an isolate, or `isolate;desc="warm"` for subsequent requests.
The first request claims the marker before awaiting anything, so concurrent
requests cannot both claim it. Health checks and refusals consume it too.
Existing snapshot timing, CORS and compression headers survive. Response
bodies are unchanged. The latency probe groups TTFB by this observed state;
its older `warm_total_ms` field still means all samples after the first call
and is not proof that those calls reached warm isolates.

Cold responses also carry
`startup;desc="runtime restore unobservable from Python"`. This deliberately
has no `dur`. Python code begins after runtime initialization and restoration;
it cannot time those phases. A deployment timestamp stored in the memory
snapshot would measure the age of the deployment, and synchronous timers in
production would report zero. Neither is a startup measurement.

Cloudflare [executes the entry module and its top-level imports during
deployment](https://developers.cloudflare.com/workers/languages/python/how-python-workers-work/)
and captures WebAssembly memory after that execution. Decision parsing,
indexing, the registry, and rank preparation already used this path in #492.
Vocabulary decoding and JSON parsing now use it too. Full vocabulary responses
retain the original UTF-8 text, including spacing and key order; lookups use
the prepared JSON object. The decision imports only the shared evidence and
availability schemas instead of constructing every model-card schema.
Malformed bundled vocabulary UTF-8/JSON or candidate JSON fails deployment
snapshot creation at import. Hardware remains optional: a missing or malformed
hardware bundle is prepared as `None`, and requests naming a device are refused
as `unknown_hardware`. Timing decoration passes a null body for HEAD, 204 and
304 responses, including OPTIONS preflights.

For compute attribution, build a **public fixture** with a synthetic signing
key, then run the Node probe and memory gate from the repository root:

```sh
MODELSPEC_SNAPSHOT_KEY=model247-memory-fixture-key python api/worker/vendor.py --data-dir . --check
NODE_PATH=/tmp/model283-probe/node_modules node api/worker/profile_decide.cjs api/worker/src /tmp/startup.json
NODE_PATH=/tmp/model283-probe/node_modules node --expose-gc api/worker/measure_memory.cjs api/worker/src
```

Install `pyodide@0.28.3` in `/tmp/model283-probe` first. The startup report
separates runtime and package loading from exclusive JSON parse, snapshot
index, registry and rank preparation times. Compare revisions against the
**same generated bundle data**, including build timestamps, and compare
response hashes. Run performance probes without concurrent builds or tests.
Standalone Node Pyodide does not restore a Cloudflare deployment snapshot.
The memory probe transfers file buffers into MEMFS and collects unreachable
runtime/package setup allocations before measuring application imports and
requests. It runs decide, vocabulary, rank with `limit: 100`, and policy-check
without intervening collections, then collects once to measure retained memory.
Its peak excludes discarded harness setup allocations. Gates remain 120 MiB
steady and 112 MiB sampled peak; the latter still emits a warning in CI.

`api/worker/instrument_startup.py /tmp/model283-startup` creates a separate
local-only timing build and configuration. Use `wrangler dev --local` with
that config. It imports the application inside the first request so workerd's
local request clock is active and logs only `[model-283-startup]` phase
durations. This intentionally measures application initialization **without**
the deployment snapshot; normal `dev` initializes it before readiness. The
instrumented source never enters the production build. Neither mode measures
Cloudflare's deployment-specific snapshot transfer and restore.

[Placement](https://developers.cloudflare.com/workers/configuration/placement/)
reduces round trips to upstream services; bundled rank and decide have no
export fetch to move closer to. It is not an instance keepalive. The pinned
Wrangler schema has no minimum-instances setting. Placement and account
settings are unchanged.

## Known limits

* Calls need a key and spend the key's limits or credits
  ([`api-access.md`](api-access.md)); only health and feedback are keyless.
* One isolate holds the whole catalogue in memory after parsing it (about
  2.2 MB when measured on 2026-09-18). That is comfortable today; it is not
  free, and it is the first thing to look at if the Worker starts hitting its
  memory ceiling as the catalogue grows.
* Split mode: the catalogue is embedded at deploy time, so only a Worker deploy
  changes it; a site deploy never does. The Worker's card counts can differ from
  the site's frozen public image.
* Legacy mode only: the export is cached per isolate for five minutes, so a site
  deploy takes up to that long to reach every caller.
* `build.commit` in the response always names the export actually used.
* An export from before this ticket has no `/api/rank/hardware.json`. The
  endpoint still ranks; `environment.hardware` is refused rather than answered
  wrongly, and `/v1/health` still reports the build.

## Not built (deliberately)

Keys, rate limits and the sandbox (MODEL-69) and billing (MODEL-73, MODEL-75)
are built and live; see [`api-access.md`](api-access.md) and
[`billing.md`](billing.md). Enrichment fields — determinations withheld from
the cards — are not in this endpoint's response: it serves ranking catalogue
fields only.
