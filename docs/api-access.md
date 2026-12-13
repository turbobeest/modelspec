# API access: keys, tiers, limits and the sandbox

MODEL-69. How a call to the ranking origin is identified, what it is allowed to
do, and what it is told when it is refused.

**Status: enforcement on, Checkout open, key store bound (MODEL-96).** Machine
data requests to `/v1/decide`, `/v1/compare`, `/v1/rank`, `/v1/policy-check` and
`/v1/vocabulary` require a key. Without one they receive 401 `missing_api_key`
with the pricing and API documentation URLs. Buy a plan or pack at
[pricing](https://modelspec.dev/pricing/), then claim the key at the Checkout
success link (MODEL-73). The free decide page uses MODEL-292's human browser
visit gate for decide and vocabulary. Health and feedback remain keyless.
See [The switch](#the-switch-access_enforced).

The modules are in `api/worker/src/`:

| Module | What it is |
| --- | --- |
| `access.py` | `serve()` — the one path from a presented key to an answer |
| `access_config.py` | the tier table, loaded and validated |
| `access_keys.py` | key format, fingerprinting, issue / lookup / revoke |
| `access_limits.py` | the daily and burst counters, and their windows |
| `access_sandbox.py` | the `test_` answer |
| `access_kv.py` | the key-value interface, a Workers KV adapter, a test double, and `UnboundKV` for a Worker with no store |
| `kv_value.py` | what "no such key" looks like from Workers KV under Pyodide, shared with the determination store |

None of them import the Workers runtime, so `tests/test_api_access.py` exercises
all of it under CPython. Only `access_kv.CloudflareKV` knows what a binding is,
and it is handed one rather than looking one up by name.

## Presenting a key

```
Authorization: Bearer <key>
X-API-Key: <key>
```

`Authorization` wins if both are sent. **A key is never read from the query
string.** URLs are written into access logs, proxy caches, browser history and
referrer headers by everything they pass through; a key in one is a key in
somebody else's logs.

`POST /v1/billing/checkout` uses the same headers. A valid live key binds the
purchase to that key (pack credits ADD, a plan attaches). An unknown or
revoked key is `401`, never treated as anonymous. See [`billing.md`](billing.md).

`GET /v1/credits` and `HEAD /v1/credits` authenticate an active live key before
reading its balance, without consuming credits or access quota. The balance
endpoint retains its own refusal codes: `401 missing_holder` when no valid
live key is presented, `403 missing_holder` for an inactive key, and
`503 credits_store_not_configured` when credit account authentication or the
credit ledger is unavailable. Sandbox keys have no live credit balance and
receive `401 missing_holder` without reading either store. `HEAD` has the same
status and headers as `GET`, with no response body.

## Tiers

The table is `api/worker/tiers.json`. It is data: changing a limit is an edit
to that file (or to the `TIER_POLICY` variable), never to a module.
`tests/test_api_access.py::test_a_limit_changes_with_no_code_change` proves it
by tightening a limit in JSON and watching the refusal arrive earlier, and
`test_no_access_module_hard_codes_a_limit` parses every module and fails on a
numeric literal bound to a name that reads like a limit.

| Tier | Daily | Burst | Live data |
| --- | --- | --- | --- |
| `sandbox` (`test_…`) | unlimited | unlimited | no |
| `free` | 10 | 5/min | yes |
| `paid` | none (funded keys) | 60/min | yes |
| `friends` | unlimited | 60/min | yes |
| `dpf` | unlimited | unlimited | yes |

`null` is how unlimited is written, and it is a comparison that never refuses.
Decide, rank, policy-check and an exempt key are counted, including the calls
no limit will ever refuse, because usage is worth knowing for a key that pays
nothing and for the key that is exempt. A funded paid key's catalog read does
not use this counter. It uses the credit read meter below. That is also why
the exempt key is on the same handler as a paying one:
`test_an_exempt_key_takes_the_same_steps_as_a_paying_key` asserts the two
requests record an identical sequence of steps, and
`test_no_module_branches_on_the_exempt_tier_by_name` parses the package's syntax
tree and fails if the tier is named anywhere outside a comment or a docstring.

MODEL-93 meters paid access in credits, not a daily quota. `billing.prices`
maps each Stripe Price id to `{kind: plan|pack, credits, name}`. A funded key (remaining credits, or Scale overage room on an account Stripe
can bill) gets the paid answer, including determinations. A key with nothing
left to bill gets the free-tier answer plus `credits.exhausted`. See
[`billing.md`](billing.md). The exempt row (paid, live data, null limits) is
never metered in credits (MODEL-322): `_exempt(tier)` in `entry.py` skips the
credit charge, so the answer carries no `credits` block and is never a 402.
Its calls still count in the key's daily and burst counters.

The `friends` tier has `paid: true`, `live_data: true`, and
`credits_exempt: true`. It receives the paid answer without a credit balance,
including with x402 enabled. Its daily limit is unlimited, and its burst cap
is 60/minute, matching the highest finite paid-tier burst. Every admitted call
uses the access counters, including vocabulary reads. Revocation uses the
same key record and refusal as every other live key. Friends access always
requires a key. The shipped `friends_promotion_code_prefix` is `"FRIENDS-"`;
`friends_price_ids` remains `[]`. Plan Checkout accepts promotion codes, and
a qualifying invitation maps to friends access as described in
[billing](billing.md#friends-and-family-model-282).

A funded paid key's catalog read is `GET /v1/vocabulary`. It skips the shared
daily and burst counters above while the key can pay (remaining credits, or
Scale overage room on an account Stripe can bill), so a lookup does not spend
the decide burst, and uses the credit read meter instead. `credits.reads`
charges one credit per 10 successful reads, up front at the start of each
block (the 1st, 11th, 21st successful read). The cap is 1,000 reads a key a
UTC day, with a burst of 30 a minute. Past either cap the response is 429
`rate_limited`. A funded key with nothing left to bill for the next block is
served like a free-tier key: the catalog is returned, under the free tier's
10 a day and 5 a minute, and the response is not 402. That matches an
unfunded decide while x402 is off. `HEAD` is the same read as `GET`: same
gate, limits, meter and charge, and no body. A refused or failed read is not
charged. A visit token, a free-tier key and an
exempt key are not charged this way. Free-tier keys keep the daily limit of
10 and the burst of 5. Reads are capped per key per day so an agent must not
rebuild a decision from cheap reads.

## Windows and the reset boundary

**The daily window is a UTC calendar day.** It opens at `00:00:00Z` and resets
at the next `00:00:00Z`. UTC is the only boundary that is the same for every
caller, needs no timezone database in the isolate, and does not move under
anybody twice a year; the cost is that the reset lands mid-afternoon for part of
the world. Every refusal carries the exact `resets_at`, so nobody has to work it
out. A tier table that asks for another timezone is refused at load time rather
than metered in UTC anyway.

**The burst window is a wall-clock UTC minute** — seconds 00 to 59.

Both windows are fixed, not sliding. A fixed window costs one counter and no
history, and admits at most twice the burst limit across a boundary; for a
5/minute guard over a 10/day quota, a sliding window is not worth its storage.

A refused call is not counted. Being told "no" must not spend quota, or a
mis-looping client would never get its window back.

Counters live in KV under `count:<key-fingerprint>:<scope>:<bucket>`. KV is
eventually consistent and has no atomic increment, so a caller racing itself
across several Cloudflare locations can overshoot a quota slightly. That is a
good-faith meter, and an acceptable trade for a free tier; a Durable Object is
the answer if it ever has to be exact, and `access_kv.AsyncKV` is the seam it
would be swapped behind.

## Statuses

| Status | `error.code` | When |
| --- | --- | --- |
| 401 | `missing_api_key` | no key presented. The message names where to get one and that `test_` keys are unlimited |
| 401 | `invalid_api_key` | a key we do not know. Retrying with credentials may work, which is what 401 means |
| 403 | `key_revoked` | a key we know and will not serve. Retrying will not help |
| 429 | `rate_limited` | a window is spent |
| 500 | `tier_not_configured` | the key names a tier the table does not carry. Ours, not the caller's |
| 500 | `access_not_configured` | a key was presented and no applicable tier-table source is available, including the generated bundle. Ours |
| 503 | `access_store_not_configured` | a live key was presented and no `ACCESS` KV namespace is bound, or the authoritative key state could not be read, so it cannot be checked. Refused, never served as anonymous. Retry later |
| 400 | `sandbox_not_available` | a `test_` key on an endpoint the sandbox does not answer, such as `/v1/compare` or `/v1/auth-check`. The sandbox touches no live data |

`missing_api_key` only occurs with enforcement on. The table is
`access.REFUSALS`; the OpenAPI spec is generated from it by running the gate.

A 429 states the limit, the window, and when it resets:

```json
{
  "error": {
    "code": "rate_limited",
    "message": "rate limit reached: 10 request(s) per 1 day, fixed, resetting at 00:00:00 UTC. This window resets at 2026-09-18T00:00:00Z (34200s). The sandbox is unlimited.",
    "scope": "daily",
    "limit": 10,
    "used": 10,
    "remaining": 0,
    "window": "1 day, fixed, resetting at 00:00:00 UTC",
    "window_seconds": 86400,
    "resets_at": "2026-09-18T00:00:00Z",
    "retry_after_seconds": 34200,
    "tier": "free",
    "windows": [{"scope": "daily", "...": "..."}, {"scope": "burst", "...": "..."}],
    "how_to_get_a_key": "https://modelspec.dev/pricing"
  },
  "result": []
}
```

Both windows are reported, not only the one that refused: a caller stopped by
the burst limiter wants to know whether the day is nearly gone as well. The
response also carries `Retry-After` and `RateLimit-Limit` / `RateLimit-Remaining`
/ `RateLimit-Reset`.

## The sandbox

Any key beginning `test_` is answered from `access_sandbox.py`. No signup, no
limit, no key store, no published export, no network. The short-circuit is in
`access.serve` before the key is looked up and before the live handler is
called, and the test that proves it hands the gateway a key store and a data
path that raise if they are touched.

The rows are not a hand-written fixture. They come out of
`pipeline.ranking.rank_report` — the function the live endpoint and
`modelspec offline rank --json` both call — run over five synthetic candidates
defined in the module. Every field a live row has, a sandbox row has, with the
same types, because the same code produced both; a field added to the scorer
appears in the sandbox on the next deploy with nobody remembering to update
anything.

The values are unmistakable: models are `sandbox/fixture-…`, the provider is
`ModelSpec Sandbox`, `scores_as_of` is fixed, and `"sandbox": true` rides on the
response. Two of the five have thin evidence, so an integrator sees a real
`unranked` count, named `unranked_candidates` and a real `evidence_basis` before
paying for any of them.

MODEL-675 extends the sandbox past rank, on the same rule: the live code over
synthetic data, never a hand-written answer.

| Endpoint | What answers a `test_` key | Marked by |
|---|---|---|
| `POST /v1/rank` | `rank_report` over the five fixtures | `"sandbox": true` |
| `POST /v1/decide` | `decide_service.decide` over a synthetic decision snapshot of the same five models | `signature_verified: false`, the snapshot id |
| `GET /v1/vocabulary` | that snapshot's display vocabulary, with the live lookup parameters | its `snapshot`, `cache-control: no-store` |
| `POST /v1/policy-check` | `policy_service.check` over a synthetic catalogue and determination store, answered as a funded key is | `"sandbox": true` |

Every sandbox answer carries `x-modelspec-tier: sandbox`. The decision contract
and the display vocabulary have no `sandbox` field, and adding one would widen
them, so their answers are marked by what they are: `sandbox/fixture-…` models,
the `sandbox` offering provider and sources on modelspec.dev.

The snapshot compiler does not run in the isolate. `api/worker/sandbox_build.py`
compiles the snapshot with `build_snapshot` and its vocabulary with
`build_vocabulary` and `display_vocabulary.trim`, from code and the public
registry alone, when `vendor.py` assembles the bundle. It writes the generated
module `sandbox_data.py`, which is git-ignored like `tier_policy.py`; two builds
of one commit write the same bytes. The Worker loads it lazily on the first
sandbox decide or vocabulary call and checks its content hash. It is unsigned
on purpose: no publisher key signs synthetic data. Every synthetic model states
its `model.class`, from the fixture's `model_type`, and its `model.lifecycle`,
so the guide's worked Specs rank the sandbox. Every bundle carries the module,
so one built without the catalogue still answers `GET /v1/vocabulary` for a
`test_` key, and nothing else there.

No sandbox answer reads the key store, a Durable Object, the credit ledger, an
export or the live snapshot holder, and none is metered. `/v1/compare`,
`/v1/compare-models`, `/v1/hardware-fit` and `/v1/auth-check` still refuse a
`test_` key with `sandbox_not_available`. `tests/test_sandbox_endpoints.py`
drives each round trip through `entry.Default.fetch` with a store and loaders
that raise if touched.

## Keys are never written down

A key is looked up by the SHA-256 of its own bytes. What KV holds — both the
name and the value — is survivable in a leak: a tier, an owner, a timestamp and
a 12-character fingerprint, and nothing that can be replayed.

There is no field anywhere that holds a secret, which is what makes "no key
value is ever logged" a property of the shape rather than a rule to remember.
`test_no_key_value_is_ever_logged_returned_or_stored` issues a known key, drives
every branch of the gateway with it, and searches the log events, captured
logging, stdout, response bodies, headers, object reprs and both the names and
the values in the store for it.

Logs identify a key by `key_id`: the first 12 hex characters of the
fingerprint. It identifies, it does not authenticate.

## Wiring: the gate in `entry.py`

`Default.fetch` reads and parses the body, then hands both POST endpoints to
`access.gate` **before either export is fetched**:

```python
outcome = await access.gate(
    api_key=access_keys.extract(lambda name: request.headers.get(name)),
    enforced=access.enforcement(getattr(self.env, "ACCESS_ENFORCED", None)),
    kv=_access_store(self.env),            # CloudflareKV(env.ACCESS), or UnboundKV
    load_policy=lambda: access_config.load_policy(self.env),
    anonymous=anonymous, live=live, sandbox=sandbox, envelope=envelope,
)
return _json_response(outcome.status, outcome.body, outcome.headers)
```

`gate` is `serve` behind the switch. `live(record, tier)` answers for a known,
metered key; for policy-check it passes `_entitlement(tier, funded=…)`, which
grants the determinations when the key has remaining credits, or when the tier
is paid and unlimited (the exempt row — the flags, never the name).
`anonymous()` is the pre-MODEL-69 answer, the free tier. `sandbox()` is the
`test_` answer: synthetic rank rows, a synthetic decision, or a synthetic policy
check ([the sandbox](#the-sandbox)).

The body is parsed with the live parser before the sandbox answers, so a body
the live endpoint would refuse is refused in the sandbox too. The one exception
is `environment.hardware`: the sandbox reads no hardware vocabulary, so it
accepts any id and filters nothing by it.

The gate is handed no part of the body — only the key, read off the headers.
`tests/test_legal.py` checks that from the syntax tree.

MODEL-292 adds a verified page exception, enabled in production. With
`VISIT_GATE_ENABLED` on, a keyless decide or Worker vocabulary request with a
valid visitor-and-origin-bound visit token uses the HumanGate allowance before
this key gate. A presented key always wins. Origin alone grants no admission
in that mode, even when x402 is enabled. All other callers follow
`ACCESS_ENFORCED`. See [the visit gate](human-gate.md#visit-gate-model-292).

## The switch: `ACCESS_ENFORCED`

A production `vars` entry in `api/worker/wrangler.jsonc`, shipped as `"true"`.
Staging remains `"false"`.

| | no key | `test_…` key | known live key | unknown or revoked key |
| --- | --- | --- | --- | --- |
| **off** | served as before: free tier, unmetered, nothing written | sandbox | metered, served per tier | 401 / 403 |
| **on** (shipped) | 401 `missing_api_key` | sandbox | metered, served per tier | 401 / 403 |

Presenting a bad key is an error in both modes. Silently treating it as
anonymous would let a caller who believes they hold a paid key run for weeks on
the free answer without being told.

`"false"`, `"0"`, `"no"`, `"off"` and `""` (and unset) read as off; **anything
else reads as on**, so a typo made while switching it on cannot leave it off.

`BILLING_ENABLED` is also `"true"` in production, so self-serve issuance is open.
The checked-in visit setting is `VISIT_GATE_ENABLED=true`. It must stay on to keep the decide page free: a valid,
Turnstile-verified visit token admits only decide and vocabulary. An allowlisted
Origin alone does not admit a keyless request, including when x402 is on and
the visit gate is off. Invalid or expired visit tokens
receive 401; they do not fall through to anonymous data access.

## The key store: the `ACCESS` binding

Key records and counters live in their own KV namespace, bound as `ACCESS` —
never in `DETERMINATIONS`, which holds our research and is only ever read. The
namespace was created 2026-09-18 and is bound in `wrangler.jsonc`. Production
`ACCESS_ENFORCED=true` and `BILLING_ENABLED=true`; Checkout claim issues keys
through MODEL-73. A presented live key is checked against the store. These
configuration values do not describe the current inventory of issued keys.

### Authoritative key state (MODEL-619)

Whether a key is active is authoritative in the credit ledger Durable Object
(`CREDITS`), not in KV. Claim and rotation run inside that object and write a
key's state there first, then its KV record. KV is a cache of the record.

Every presented live key is read from both, at the same time
(`access_keys.resolve`):

- revoked in either place: `403 key_revoked`;
- active in the ledger and not yet in the local KV copy: served from the
  ledger's record, so a newly claimed key works at once;
- no ledger state (keys issued before this change): the KV record decides;
- the ledger state cannot be read: `503 access_store_not_configured`, for
  every presented live key whatever KV says. Sandbox and keyless requests do
  not read key state and are unaffected.

Tier changes are written to both, and never revive a revoked key.

With no `ACCESS` binding the Worker would hand the gate `access_kv.UnboundKV`,
which refuses every read. A presented live key is then refused 503
`access_store_not_configured`; anonymous and `test_` requests are unaffected,
because neither reads the store. No crash, and no silent pass.

What the store holds, and what it does not, is disclosed in
`docs/legal/privacy.md`; `tests/test_legal.py` fails if the binding is live or
staged without that disclosure, or if an access module writes anything but a
named record kind (key, counter, Stripe event id, subscription, session
pointer, keyref).

### Missing keys and Pyodide's `jsnull`

Workers KV answers a missing key with JS `null`, which Pyodide hands to Python
as `pyodide.ffi.jsnull` — **not** `None`. `CloudflareKV.get` used to test
`is None`, so a mistyped key came back as the string `"jsnull"` and was parsed
as a key record: a crash, not a 401. `CloudflareKV.get` now normalises through
`kv_value.absent` (the rule #104 wrote for the determination store, moved to a
shared module), so every caller — lookup, revoke, both counters — sees `None`.
`tests/test_api_access.py` and `tests/test_access_wiring.py` drive a stub
binding that returns a `jsnull` stand-in, `""` and `None`, and assert an unknown
key is a clean 401 under each.

## The tier table in the isolate

`api/worker/vendor.py` generates `tier_policy.py` from `tiers.json` and includes
it in the Worker bundle. The table exceeds the Worker text-variable size limit,
so the deploy does not pass it as `TIER_POLICY`. The Deploy step in
`.github/workflows/rank-api.yml` runs from `api/worker`:

```sh
uv run --project . pywrangler deploy --var "BUILD_COMMIT:${GITHUB_SHA}"
```

`access_config.load_policy` resolves the table in this order:

1. A nonempty `TIER_POLICY` on the supplied environment.
2. Explicit JSON `text` supplied by the caller.
3. An explicit `path`, or the local `api/worker/tiers.json` file.
4. The generated `tier_policy.TEXT`, if no explicit path was supplied and the
   local file could not be read.

The deployed isolate uses the generated module without a `TIER_POLICY`
variable or filesystem table. A missing explicit path does not fall back to
that module. If no applicable source is available, a presented key receives
`access_not_configured`; invalid policy content also fails validation. With
enforcement off, anonymous requests never load the table.

## Turning it on

1. **Done 2026-09-18.** The `ACCESS` namespace is bound in
   `api/worker/wrangler.jsonc` (`f7d2155e91e34ef99db4c7eb3408fb0e` since the
   account move of 2026-11-08, MODEL-441).
2. Issue keys: Stripe Checkout (`docs/billing.md`, MODEL-73) records the
   entitlement from the webhook. `GET`/`POST /v1/billing/claim` mints the key
   and writes the key row once. Rotation is `POST /v1/billing/rotate`.
3. **Prepared by MODEL-96.** Production `ACCESS_ENFORCED` and `BILLING_ENABLED`
   are `"true"`, and the generated spec and references describe enforcement.
   The existing visit gate remains on for free browser lookups. Deployment
   still happens only on push to main; this change does not deploy by hand.
