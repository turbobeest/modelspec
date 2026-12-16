# Privacy statement

Version `1.15`, effective 2026-12-16. Adopted by Sparks & Sawdust LLC, which
operates the service. MODEL-70. Version 1.0 was adopted on 2026-09-19; what
changed since is listed under [Changes](#changes).

This describes **what the service does today**, not what it is planned to do.
Most claims below name the file that makes them true, so they can be checked and
so they fail visibly when the code changes. Where something is built but not yet
switched on, it is marked **not yet live**, and what is said of it describes the
service only once it is switched on.

## The short version

We do not ask for your prompts: no field of the rank, decide, compare,
compare-models, hardware-fit or policy-check API takes one. The feedback
endpoint has an optional free-text note, and asks you not to put a prompt, a
key or personal details in it. We do not proxy your model calls, so the content
of your inference never reaches us. The decision API keeps nothing from the
content of a request: it reads your request, computes an answer, returns it and
forgets it. The one exception is the decide page's visit gate, which keeps
hashed digests of each page question until the next UTC midnight, as described
below. The separate release-signal automation described below is live and stores
authenticated public release notices while it processes them. Feedback you
choose to send about an answer is described below; the endpoint and button are
live, while storing feedback is switched off so nothing is kept. If you use an
API key or buy credits, we keep a hash of the key (never the key), its usage
counters and credit balance, and the Stripe or x402 identifiers of your
purchase. Stripe, not us, handles your card. Our Worker emits one structured
operational log line per request (route, method, status, latency, auth mode,
ray id and error code — no IP address, key, wallet address or request body) to
Cloudflare Workers observability, and sends a brief sale notification (amount,
product, payment rail, and for x402 a 6-character transaction hash prefix) to
Pushover on confirmed sales. Cloudflare, our infrastructure provider, records
request metadata as platform logs.

We want to know where our visitors come from and how they use the site, so we
can make a better product. That is why we run Cloudflare Web Analytics. It
tells us where visitors come from, which pages they use and how fast those
pages load. It does not tell us who you are: it sets no cookie, and nothing it
shows us identifies you.

## What a request contains

`POST https://api.modelspec.dev/v1/rank` accepts a **profile**, not a prompt:

- `use_case` — which ranking profile to apply;
- `environment` — target hardware id, hosting mode, runtime;
- `constraints` — open weights or not, a cost ceiling, price sensitivity,
  whether to include rehosts;
- `limit`.

That is the whole surface (`api/worker/src/rank_service.py`). There is no field
for prompt text, document text, user content or an identifier of your end user,
so there is nothing of that kind for us to receive, log or store. Widening these
fields toward prompt text would be a breach of the commitment in the terms, not
a feature release.

A rank body is capped at 16 KB; a larger one is refused, and nothing of it is
kept.

`POST https://api.modelspec.dev/v1/policy-check` accepts a **policy**: the
licence types, origin countries, processing regions and commercial-use
requirement you want checked, an optional name for the policy, and which models,
platforms and verdicts to return (`api/worker/src/policy_service.py`). It has no
field for prompt text either. Its body is capped at 256 KB.

`POST https://api.modelspec.dev/v1/decide` accepts a **decision spec**
(`api/worker/src/decide_service.py`; the fields are defined in
`docs/decision-contract.md`): the capabilities you require, conditions on
catalogued facets, what to optimise, how much explanation to return and how many
results. A spec may also carry an **estate**: the providers, subscription plans
and devices you hold, named by catalogue ids. `POST /v1/compare` takes the same
spec and the id of an earlier published snapshot to compare it against. A field
the spec does not define is refused, not ignored. The contract's one free-text
field, `task`, is refused in this version: a spec that sets it is rejected, not
answered (`decision/contract.py`). `/v1/compare` reads only `spec` and
`compare_to` from its body and ignores anything else. Their bodies are capped at
64 KB.

`POST https://api.modelspec.dev/v1/compare-models` accepts two to four distinct
catalogued `lab/model` identifiers (and optional spec/estate parameters,
`api/worker/src/decide_service.py`). `POST https://api.modelspec.dev/v1/hardware-fit`
accepts a catalogued model id, hardware SKU, device count, memory size, runtime,
quantisation, batch size and context length (`decision/hardware_fit.py`). Neither
has any field for prompt text, and both bodies are capped at 64 KB.

`GET https://api.modelspec.dev/v1/vocabulary` and
`GET https://api.modelspec.dev/v1/models/{model_id}` (also `HEAD`) accept
catalogue lookup parameters or a model identifier (`api/worker/src/routes_decision.py`).
`GET /v1/auth-check` checks a live API key for MCP and CLI reads without a
request body (`api/worker/src/routes_post.py`). `GET /v1/credits` reports a
key's prepaid balance (`api/worker/src/routes_credits.py`). `GET /v1/health`,
`GET /v1/human-status`, `POST /v1/visit-token` and the billing endpoints
(`/v1/billing/checkout`, `/v1/billing/claim`, `/v1/billing/rotate`,
`/v1/billing/stripe-webhook`) take only the operational parameters needed to
serve those functions, and none accepts prompt text.

`POST https://api.modelspec.dev/v1/feedback` accepts **feedback on an answer**:
a `rating` (reliable, unreliable, trustworthy, untrustworthy or confusing), a
`client` (agent, cli, mcp or page), and, optionally, the `decision_id` of the
answer, a `note` of up to 1,000 characters, what you were `trying_to_decide` in
up to 300 characters, the site `page` and the `template` you used
(`api/worker/src/feedback_service.py`). No key is needed and none is read. Any
other field is refused. Its body is capped at 4 KB. Before anything is kept,
text that looks like an email address, a phone number, an IP address, a card
number, a social security number or a credential is replaced by a placeholder,
and the query of a URL is removed; this catches the shape of such text, not its meaning, so please do
not send a prompt, a key or personal details in the note. The feedback endpoint
(`/v1/feedback`) is deployed and the Feedback button on `modelspec.dev` is live,
while `FEEDBACK_ENABLED` is `"false"` and no `FEEDBACK` KV namespace is bound
(`api/worker/wrangler.jsonc`): `POST /v1/feedback` validates the request,
answers HTTP `200` with `status: "not_recorded"`, and stores nothing anywhere
(`DELETE /v1/feedback` answers `404`).

The remote MCP server at `https://api.modelspec.dev/mcp` (`mcp/`) is stateless.
It passes each tool call through to the API endpoints above or to the public
export, forwarding the `Authorization` header you sent, and stores nothing. For
`/v1/vocabulary` calls (`mcp/src/auth.ts`, used by `vocab` and `model_info`), it
also forwards `CF-Connecting-IP` from the incoming request. Its feedback tool
(`mcp/src/tools.ts`) forwards no `Authorization` header; it passes your address
in `x-modelspec-client-ip` to `/v1/feedback` solely for the feedback rate limits
described under *The feedback store*. ModelSpec code stores neither forwarded
address header.

## What we store

**Nothing from the content of a rank, decide, compare, compare-models,
hardware-fit, vocabulary, models or policy-check request.**
Those endpoints compute each answer from your request, return it and forget the
request: no body, no field of it and no answer is written anywhere. The
release-signal intake is the deliberately narrow exception described below;
feedback, once its storage is switched on, is another; and the visit gate on the
decide page keeps hashed digests of each page question for the day, described
under *The visit gate on the decide page*.

The Worker binds three KV namespaces (`DETERMINATIONS`, `ACCESS`, and `SIGNALS`,
`api/worker/wrangler.jsonc`), two Durable Objects (`CREDITS` and `HUMAN_GATE`),
and one read-only R2 bucket (`CATALOGUE`), each described below. `DETERMINATIONS` holds **our own
research** — the licence and data-residency determinations the paid tier
serves — and the Worker only ever reads from it. There is no code path that
writes to it. `CATALOGUE` holds **our own catalogue exports** — versioned
gzipped published and private catalogue files uploaded at deploy time — and is
read-only from the Worker: the Worker only ever reads from it, no code path
writes to it, and no request content is written to it. No D1 database, queue
or analytics dataset is bound.

### The API-key store

A second KV namespace, `ACCESS`, is bound for API keys (MODEL-69) and purchases
(MODEL-73). Keys are enforced (`ACCESS_ENFORCED` is `"true"`): a rank, decide,
compare, compare-models, hardware-fit, policy-check, vocabulary or models
request that carries no key is refused with HTTP 401, and nothing is written
for it, unless it comes from the decide page with a valid visit token (see *The
visit gate on the decide page*). The health
check and the feedback endpoint need no key. A request that presents a key is checked against the
store. A key is issued when a purchase is claimed. It holds these kinds of
record (`api/worker/src/access_keys.py`, `access_limits.py`,
`access_billing.py`):

- **A key record per issued key.** Stored under the SHA-256 hash of the key,
  never under the key, and the key value itself is never stored, logged or
  returned. The record holds the key's tier, who it was issued to (for a
  purchased key, the Stripe customer id), an optional label, when it was
  created, whether it is active, and a 12-character fingerprint (the start of
  that hash) that identifies the key in support and cannot be turned back into
  it. A billed key is minted at claim, shown once, and only this hash is
  written — never the key, including before claim. An authenticated Checkout
  binds payment to an already-issued key by that same hash; it does not mint
  another key and does not store the key value.
- **Two counters per key.** How many calls that key made in the current UTC day
  and in the current minute, named by the key's fingerprint and the window and
  holding a single number. When the `CREDITS` Durable Object is bound (as in
  production), these counters are stored atomically inside `CREDITS`
  (`api/worker/src/credits_ratelimit.py`, described under *The credit ledger*)
  rather than in `ACCESS` KV; `ACCESS` KV (`api/worker/src/access_limits.py`) is
  only the fallback when `CREDITS` is not bound. They expire on their own: the
  minute counter after 60 seconds, the daily one after two days.
- **A Stripe event id** (`event:<id>`). The event's id, type, the action we took
  and when, so a replayed webhook is a no-op. The event payload itself is not
  stored.
- **A subscription record** (`sub:<id>`). Stripe subscription id, customer id,
  Price id, plan name and monthly credit amount, the mapped tier, status, when
  it was created, and the key's fingerprint once the purchase is bound or
  claimed (never the key). No card number, no expiry, no CVC.
- **A Checkout session pointer** (`session:<id>`). Session id, optional
  subscription id, Stripe customer id, claimed flag, product kind, Price id,
  credit amount, and — when Checkout was authenticated — the SHA-256
  fingerprint of the existing key (never the key).
- **A keyref** (`keyref:<fingerprint>`). Fingerprint → subscription id, so
  rotation can find the billing row.

It holds no prompt, no request body, no field of a rank, decide, compare or
policy-check request, no answer, no IP address and no user-agent: our code reads none of
those into it. A rank, decide, compare or policy-check request that presents no
key, or a `test_` sandbox key, writes nothing to it. Card data never reaches this store: Checkout is hosted on
Stripe.

### The release-signal queue

A dedicated `SIGNALS` KV namespace (previously shared with `ACCESS`) holds
authenticated **release signals** from Grok Bot (MODEL-113) and our
primary-source release watcher. `SIGNALS_ENABLED` is on (`"true"`) in production
(`api/worker/wrangler.jsonc`), so this intake is live. Each pending record
contains exactly the public model name, provider name, first-seen X URL,
timestamp, confidence and signal id submitted by the bot. X is discovery only:
none of these values becomes model-card evidence.

A second submitter, our primary-source release watcher (MODEL-216,
`release_signals/watch.py`), files the same fields for a release it finds on a
lab's or provider's public model page, a provider's public model list or a lab's
Hugging Face feed, with that page's URL as the first-seen URL. It authenticates
with the repository workflow's read key. For each of its
discoveries the queue also keeps a marker holding the signal id and timestamp,
so the same discovery is not queued twice; the marker is kept permanently. Its
discoveries are not model-card
evidence either.

After the repository workflow handles the signal, it stores an audit record with
that signal, the processing date, result and pull-request or issue URL. It also
schedules copies for re-checks after 1, 7 and 30 days. A pending or scheduled
record is deleted when acknowledged; the audit record remains so the automation's
actions can be reconstructed. The queue stores no prompt, completion, private X
message, API key, IP address or user-agent. `SIGNALS_ENABLED` must be on before intake accepts anything. Grok Bot's intake
also needs the HMAC write secret, and the watcher's needs the read key, which
also protects retrieval and acknowledgement by the repository workflow
(`api/worker/src/signals_service.py`).

### The feedback store

A separate KV namespace, `FEEDBACK`, is to hold feedback on answers (MODEL-221). It
is **not yet live**: `FEEDBACK_ENABLED` is `"false"` and the namespace is not
bound, so feedback is checked, answered and not kept. While storage is off, the
only limit applied is a per-minute count kept in the running Worker's memory,
under a keyed hash of your address, and nothing is written anywhere.

When it is live, each piece of feedback is one record holding exactly: the day
it was received (`received_on`, never the time of day, which the record's expiry
does not reveal either), the `rating`, the `client`, and whichever of
`decision_id`, `page`, `template`, `note` and `trying_to_decide` you sent, after
the replacement described above, plus which kinds of text were replaced
(`redacted`). It holds no IP address, no key, no user-agent, no origin and no
time of day. Records are deleted automatically between 180 and 181 days after they are
received.
A `decision_id` identifies the question that was asked (it is derived from the question and the data it was answered from), not who asked it; anyone who
can guess the whole question can recompute it.

A recorded response gives you a random receipt; we keep only its SHA-256 hash.
Sending the receipt to `DELETE /v1/feedback` deletes the stored record at once.
It cannot reach a copy already made for the weekly review described below.

To limit abuse without keeping addresses, the Worker will then also count
feedback per address (for IPv6, per /64 network) per day under a name derived
from the address with a keyed hash (HMAC-SHA256 with a secret that is not
published) and the day, so the count cannot be turned back into the address or
linked across days, and it will keep a per-day total for the website and one for
the API, which name no address. These counts expire within two days. For feedback calls, the ModelSpec MCP
server passes its caller's address in `x-modelspec-client-ip` to the Worker for
these limits (and, separately, forwards `CF-Connecting-IP` on `/v1/vocabulary`
as described under *What a request contains*).

Once storage is live, once a week we will copy the feedback to our own computer,
count it by rating, page and template, and group repeated negative feedback into
issues in our private issue tracker (Linear), with the decision IDs and short
excerpts of the scrubbed `note` and `trying_to_decide` text. The issues are
drafted and filed with the help of an AI assistant, whose provider processes that
text under its terms as our processor. The weekly copies are deleted within 14
days; an issue keeps its excerpts until the issue is deleted. What we change
because of feedback is listed, in our own words and never quoting anyone, at
https://modelspec.dev/feedback/.

### The credit ledger

A Durable Object class `CreditsObject`, bound as `CREDITS`
(`api/worker/wrangler.jsonc`), holds credit balances (MODEL-75, MODEL-93).
Credits are added only by a paid Stripe purchase (a new purchase can start only
while `BILLING_ENABLED` is on; renewals and claims of purchases already paid are
credited while it is off), or by an x402 payment in USDC on Base, made with an
API key (`X402_ENABLED` is on). It holds these kinds of record
(`api/worker/src/credits.py`):

- **A balance per holder.** The holder name is `key:` plus the SHA-256 hash of
  an API key, never the key. The record includes two integers for the live
  meter: how many credits remain to spend (`available`) and how many are
  reserved for an in-flight request (`reserved`). It also stores the remaining
  monthly allowance, and each pack grant as remaining credits, an expiry
  timestamp, a source (`pack` or `x402`), and the payment id that created it.
  Drawdown spends the monthly allowance first, then pack grants, oldest
  expiry first. It holds no request body, no prompt, no IP address, no
  user-agent and no payment signature.
- **A payment claim per settled payload or paid invoice.** Named by the
  payment id (the SHA-256 of an x402 nonce and signature, a Checkout session
  id, or a Stripe invoice id). The record is which holder was credited, how
  many credits, the kind (`pack` or `monthly`), and the settlement transaction
  hash or invoice id, so the same payload cannot credit twice. It holds the
  transaction hash the facilitator returned, not a wallet private key (there
  is none in this repository).
- **For a pack bought through Stripe, what has happened to that payment since.**
  The payment claim for a pack also records the Stripe PaymentIntent id that
  paid for it, so that a refund or a chargeback of that payment can find the
  credits it bought (MODEL-106). With it, the record keeps: whether the pack is
  still waiting to be claimed; how many of its credits a refund took back and
  how many a lost chargeback forfeited; how many an open chargeback is
  holding, and that chargeback's Stripe id; the ids of chargebacks already
  closed against it; and how many of its credits were reserved by a request
  in flight when a refund arrived. These are counts and Stripe ids. They hold
  no card detail, no customer name and no reason given for a refund or a
  chargeback.
- **For a plan, Scale overage and metered catalog reads** (MODEL-342). The
  balance per holder also stores:
  - the Stripe customer id and the plan name from the last paid invoice. The
    plan name is cleared when the plan ends; the customer id stays with the
    balance record.
  - a random meter id, made once for the balance record and used only to name
    the meter events we send Stripe.
  - for Scale overage: how many overage credits the current billing period has
    used, reset on each paid invoice and when the plan ends; a count of overage
    credits not yet reported to Stripe, kept until they are reported; a count
    that a person must reconcile against Stripe by hand, kept with the balance
    record; and at most 20 meter events whose report to Stripe got no clear
    answer, each an identifier, a credit count and the time the credits were
    used. An event leaves that list when Stripe acknowledges it, or after 20
    hours, when its count moves to the reconcile-by-hand total. An identifier
    is a random meter id kept with the balance record, which is not derived
    from your key, and a counter.
  - for keyed catalog reads (`/v1/vocabulary` and `/v1/models/{model_id}`): the current UTC day and how
    many reads the key has made that day, the current minute and how many
    reads it has made in it, and how far it is into its current block of 10
    reads. Each is overwritten when the day, minute or block turns over. For
    each read in flight there is also an undo record (its day, minute and the
    credits it drew), removed when the read completes or, at the latest, at
    the key's next read on a later UTC day.

  These are counts, times, Stripe ids and our own identifiers. They hold no
  card detail and nothing from a request.
- **Per-key rate-limit counters** (`api/worker/src/credits_ratelimit.py`,
  `rate_limit_counters` table). When `CREDITS` is bound (as in production), the
  daily and per-minute call counters per key are stored atomically here under
  `counter_key` (key fingerprint, scope and UTC day or minute bucket), holding
  the integer `used` count and an `expires_at` timestamp (60 seconds for the
  minute counter, 2 days for the daily counter, pruned on later calls).
- A key state per issued key, named by the key's SHA-256 hash: its 12-character fingerprint, tier, created time, whether it is active and what revoked it; no customer id, no label, never the key.

It holds no prompt, no request body, no field of a request, no ranking or
policy answer, no IP address and no user-agent: our code reads none of those
into it. A rank, decide, compare, compare-models, hardware-fit or policy-check request that presents no key,
or a `test_` sandbox key, writes nothing to it. A request that presents a live key reserves its cost against
that key's balance, which can create an empty balance record under the key's
hash even when nothing has been bought (`api/worker/src/x402.py`).

Workers KV is not this ledger. KV is eventually consistent and has no
compare-and-set, so it cannot keep a balance non-negative when two requests
race. The Durable Object is the serial mailbox that can.

Apart from the per-minute feedback count described above, the only other things
held between requests are short-lived copies of our own catalogue, decision
snapshot and determinations, which contain nothing of yours
(`api/worker/src/entry.py`).

### Structured operational request logs

On every API Worker request, our code emits one structured single-line JSON
operational log record (`api/worker/src/telemetry.py`, `log_request()`, called
from `api/worker/src/entry_http.py` and `api/worker/src/entry.py`) to
Cloudflare Workers observability (`api/worker/wrangler.jsonc`), where it is
retained under Cloudflare's observability retention. Each request log record
contains `event`, `level`, and exactly seven operational fields:

- `cf_ray` — the Cloudflare `CF-Ray` request identifier;
- `route` — the URL path without query string;
- `method` — the HTTP method;
- `status` — the HTTP response status code;
- `latency_ms` — request duration in milliseconds;
- `auth_mode` — the authentication class (`api_key`, `x402`, `visit_token`,
  `human_gate`, `sandbox`, `stripe_webhook`, `hmac_signature`, `signals_key`,
  `operator` or `anonymous`), never the credential itself;
- `error_code` — a short error code on 4xx/5xx responses, or `null`.

When an internal or upstream operational failure occurs, `log_error()` or
`log_dead_letter()` emits a structured error record adding `where`, `exc_type`
and a length-bounded `detail` string scrubbed of credentials, tokens, email
addresses, IPv4 addresses and card-like numbers. These logs contain **no IP
address, no API key, no wallet address, no email address, no request body and
no prompt text**.

There is no third-party analytics call, advertising beacon or third-party tag on
the API path. Cloudflare's analytics script (see *The websites*) is inserted
into the one HTML page the API serves, the page that shows a purchased key, but
that page's content security policy stops a browser from loading it
(`api/worker/src/billing_page.py`).

### The visit gate on the decide page

`VISIT_GATE_ENABLED` is on in production. It lets people use the decide page
without a key while separating them from automated access.

**Verification.** On the first request of a visit, the page runs a Cloudflare
Turnstile check that is shown only if interaction is required; most people pass
in the background, and when interaction is needed the challenge appears beside
the answer. Your browser loads a Cloudflare script and challenge frame and
connects to `challenges.cloudflare.com`. Cloudflare processes browser and
network signals, including your IP address, TLS fingerprint, User-Agent, the
site key and the origin. Cloudflare acts as our processor for protecting the
site and as a controller for improving Turnstile's bot detection; see its
[Turnstile Privacy Addendum](https://www.cloudflare.com/turnstile-privacy-policy/).
We receive a challenge token and send it, with our secret, to Cloudflare's
Siteverify service, checking that it succeeded and matches our hostname and the
`decide` action. We omit the optional `remoteip` parameter and do not enable
Turnstile pre-clearance.

**The visit token.** After successful verification, the Worker issues a visit
token signed with HMAC-SHA256 under a separate secret, `VISIT_TOKEN_HMAC_KEY`
(`api/worker/src/visit_token.py`). It binds the daily visitor id, exact page
origin, the time of the original verification, issued-at and expiry. The daily
visitor id is `HMAC-SHA256(VISITOR_HMAC_KEY, IP | UTC day)`, derived from
`CF-Connecting-IP` with an IPv6 address first reduced to its /64 network; no raw
IP and no bare hash of one is stored. A token cannot be used from another
visitor id or origin. The page keeps it only in memory and sets no cookie for
it (`web/src/decide/adapter/visit.ts`). The token has a 30-minute sliding
window: each admitted decide or vocabulary request renews it for 30 minutes, but
never beyond four hours from the original verification. After an idle expiry,
or at four hours, the page runs another check and retries once. UTC-day identity
rotation invalidates the previous day's token. ModelSpec application code
neither logs nor persists the Turnstile or visit token. The visit token travels
in request and response headers, which Cloudflare's Workers observability may
record in its invocation logs, described under *What Cloudflare records*.

**What the gate stores.** A Cloudflare Durable Object (`HUMAN_GATE`) keeps, for
each daily visitor id, a visit meter: the count of questions admitted that day,
the day, the times of recent admissions and, if triggered, a suspicion expiry.
It admits at most 300 questions per UTC day and 30 in a rolling minute, and five
admissions at nearly equal intervals are refused for ten minutes as
automated-looking. A separate vocabulary meter keeps its day, count and recent
request times and permits 60 vocabulary lookups per UTC day and 10 in a rolling
minute. These numbers are operator configuration and may be changed only
alongside this disclosure. For each admitted page action the object also keeps
the random intent id the page sends in `x-modelspec-intent`, the admission's
first-request time, request count and recent request times, and SHA-256 digests
of the question computed from the canonical decision spec: its fixed fields,
individual conditions, objective, capabilities and estate, with flags for
whether the estate is absent, permits a comparison, or the question is a plot.
These recognise follow-up requests for the same question and are not used for
another purpose. These hashes are not encryption: someone who can guess the
question can compute matching digests. No raw spec, token or raw IP is stored
(`api/worker/src/human_gate.py`, `human_gate_do.py`, `human_question.py`). One
facet action is one question, including its permitted presentation requests; an
admitted question consumes allowance even if its answer fails, and verification
and token renewal do not reset the allowances. After 60 seconds an intent can no
longer be continued; it is dropped from storage on the visitor's next question,
and in any case with the day's state. All of it is scheduled for deletion at the
following UTC midnight; a delayed or retried alarm can delay the physical
deletion, and Cloudflare's point-in-time recovery for SQLite-backed storage can
retain earlier states for up to 30 days. Shared IPs or IPv6 /64 networks share
allowances. API keys take precedence over visit tokens. Because keys are enforced
(`ACCESS_ENFORCED`), a request with neither a key nor a valid visit token is
refused and writes nothing to these meters.

## What Stripe holds

Purchases are made on Checkout pages hosted by Stripe
(`api/worker/src/billing_stripe.py`), which processes payments for Sparks &
Sawdust LLC. Stripe collects your card details and the contact and billing
details its Checkout form asks for, and holds them under its own privacy
policy. **We never receive your card number, expiry or CVC.** From Stripe we
keep only the identifiers listed under *The API-key store* and *The credit
ledger*: event, customer, subscription,
Checkout session, invoice, PaymentIntent, chargeback and Price ids. We do
not copy your name, email address or billing address into our stores; they
remain in our Stripe account, where we can see them to handle a request from
you.

**What we send Stripe for Scale overage.** When a Scale plan draws metered
overage, the Worker sends Stripe a Billing Meter event for each settled charge,
so that Stripe can bill the overage on the plan's invoice
(`api/worker/src/billing_stripe.py`). The event carries the meter's name, your
Stripe customer id, the number of overage credits, the time they were used, and
an identifier made from a random meter id that we keep with your balance record
(it is not derived from your key) and a counter, which lets Stripe ignore a
repeat of the same event. It
carries nothing from your request. No meter event is sent while the overage
Price is not for sale.

## What x402 payments involve

When your software pays by x402 (`api/worker/src/x402.py`), it sends us a signed
authorization for a USDC transfer on the Base network. It holds your wallet's
public address, our receiving address, the amount, a validity window, a nonce
and the signature. We do not store it. We pass it to Coinbase's x402
facilitator (`api.cdp.coinbase.com`), which verifies and settles it, and which
handles it under Coinbase's own terms and privacy policy. The facilitator
returns a transaction hash and the paying address. We return both to you in the
`PAYMENT-RESPONSE` header and keep only what *The credit ledger* describes: the
payment id, the transaction hash, the key's hash and the credits bought. We do
not keep the paying address.

A settled transfer is recorded on the Base blockchain, which anyone can read
and which no one can erase. Your wallet's public address, our receiving
address, the amount and the time are public there, and anyone holding the
transaction hash can find them. Choose the wallet you pay from with that in
mind.

`X402_PAY_TO`, the address that receives x402 payments, is
`0x69429dbEEEE7218084AB5B896788f5fCE452419C` on the Base network. It is held in a Coinbase
account for Sparks & Sawdust LLC. No private key for it is in this repository.

Keys are enforced (`ACCESS_ENFORCED`), so a request without a key is refused
with 401 before any payment is offered. Nothing is paid or recorded without a
key. A separate staging copy of the API, on a `workers.dev` address that the
site never calls, runs x402 on a test network for testing.

## Operational sale notifications (Pushover)

When `SALE_ALERTS_ENABLED` is on (currently `"1"` in production,
`api/worker/wrangler.jsonc`), each confirmed Stripe card purchase or settled
x402 sale triggers one operational notification sent to **Pushover**
(`api.pushover.net`, `api/worker/src/sale_alerts.py`) so the operator is
alerted to live sales. The notice contains only the dollar amount, product or
tier name, payment rail (`card` or `x402`), and — for x402 sales only — the
first 6 characters of the settlement transaction hash (`tx <prefix>…`). It
contains no customer name, email address, billing address, API key or full
wallet address (for an x402 sale, the amount, time and 6-character transaction
hash prefix could be matched to the public on-chain Base transaction). Each
notice is sent with a 15-minute auto-deletion TTL (`SALE_ALERT_TTL_SECONDS`,
900 seconds). Deduplication relies on the existing sale stores (`ACCESS` Stripe
event id and `CREDITS` x402 payment id) and an in-memory isolate set;
`sale_alerts.py` writes nothing to KV. Pushover processes delivery under its
own terms and privacy policy.

## Email correspondence

If you write to **sales@modelspec.dev** (for support, billing, cancellations,
refunds, privacy requests or tester feedback) or to our designated copyright
agent at **hello@sparksandsawdust.com** (for DMCA notices or counter-notices),
your email address, message content and any attachments you send are received
and stored by our email provider. We use them only to respond to your request,
process cancellations or refunds, maintain required accounting or legal
records, and handle copyright notices, and we retain them only as long as
needed for those purposes or as required by law. Never email us your API key.

## What Cloudflare records

The API and the website run on Cloudflare, and Cloudflare records request
metadata as any host does: the source IP address, timestamp, request method and
path, response status, and user-agent. Cloudflare also asks your browser, in the
`NEL` and `Report-To` headers of its responses, to report to
`a.nel.cloudflare.com` any request to our site or API that fails to connect or
is answered with an error status; a report carries the address requested, the
referring page, the status and timings. It asks for no report of a request that
succeeds. Cloudflare **Workers observability is enabled** on the API Worker and the MCP Worker (`api/worker/wrangler.jsonc`,
`mcp/wrangler.jsonc`), which retains invocation logs — request metadata,
outcome and any uncaught error — under Cloudflare's own retention. We use this
to tell whether the service is working.

We do not export it, join it to anything else, or use it to build a profile of
you. Cloudflare processes it under its own terms as our infrastructure provider.

## The websites

`modelspec.dev` is a static site on Cloudflare Pages. `benchgraph.dev`
redirects to it.

- **No cookies are set by ModelSpec.** No tag manager, no tracking pixel, no advertising
  network.
- **Cloudflare Web Analytics is on**, as described under *Cloudflare Web
  Analytics* below.
- **No account exists** to sign into, so there is nothing about you to hold.
- The **decide page** (`/decide/`) answers by sending the board's current spec
  to `POST /v1/decide`, described above, whenever it needs an answer, including
  when it first loads (`web/src/decide/adapter/hosted.ts`). That endpoint keeps
  nothing of it beyond the visit gate's daily digests, described under *The visit
  gate on the decide page*. The board itself, including the estate below, is kept in the
  page address after the `#`, which your browser does not send to any server; a
  link you copy or share from the page carries it.
- **Your browser keeps three things for the decide page**, in its
  `localStorage`: your light or dark theme (`modelspec-theme`,
  `web/src/decide/theme.ts`); the providers, plans and devices the board is
  set to hold (`modelspec-estate-v1`, `web/src/decide/facet-board/model.ts`),
  which leave your browser as the estate of a spec sent to `/v1/decide` and in
  the page address described above; and, if you press **Save and watch**, the
  spec and the alerts you ticked (`modelspec-alerts`, or
  `modelspec-sample-alerts` on a sample,
  `web/src/decide/components/Share.tsx`). The saved spec and alerts are never
  sent to us, and the service holds no watch list. Clearing this site's data
  in your browser removes all three.
- The **Feedback** button, on every page, and the "Was this answer reliable?"
  prompt on the decide page send what you enter to `/v1/feedback` only when you
  press Send. They set no cookie and store nothing in your browser.
- **Third-party requests:** each page loads Cloudflare's analytics script,
  above, from `static.cloudflareinsights.com`. The decide page also loads
  Cloudflare's Turnstile script and challenge frame from
  `challenges.cloudflare.com`, for the visit gate described under *What we
  store*, and pages load nothing else from a third party. Web fonts and the graph explorer's libraries are served from
  our own origin rather than a CDN.

### Cloudflare Web Analytics

We want to know where our visitors come from and how they use the site, so we
can make a better product. That is why we run Cloudflare Web Analytics. It
tells us where visitors come from, which pages they use and how fast those pages
load. It does not tell us who you are.

Cloudflare inserts its analytics script into each page of the site as it serves
the page; the script is not in our code. Your browser loads it from
`static.cloudflareinsights.com`, a Cloudflare host, and it sends to
`modelspec.dev/cdn-cgi/rum`, which Cloudflare answers: the page's address
without its query string or the part after the `#`; the page you came from,
shortened the same way; a random identifier made afresh for that one page load;
your browser's make and version and your operating system's version; and how
quickly the page loaded and responded, naming the page element involved in the
slowest paint, layout shift or interaction. The script sets no cookie, uses no
other storage in your browser and sends no identifier that outlasts the page
load, so nothing it sends follows you from visit to visit or from site to site.
Cloudflare also receives the request metadata described under *What Cloudflare
records*, as for any request.

From this, Cloudflare shows us counts of page views and visits and page-load
times, by page, referrer, country, browser, operating system and device type.
Web Analytics never shows us an IP address, and nothing it shows us identifies
you or any customer. We do not export it, join it to anything else, or use it to
build a profile of you. Cloudflare processes this data for us, as our processor,
under its own terms. Cloudflare's own description of Web Analytics and its
privacy is at
[cloudflare.com/web-analytics](https://www.cloudflare.com/web-analytics/).

## Inference, and why there is nothing to say about it

We never sit between you and a model. We return a recommendation and hand off;
your calls go to the provider, gateway or local runtime directly. We do not see
your prompts, your completions, your token counts or your model traffic, and we
do not meter, resell or bill any of it. This is an architectural boundary rather
than a retention promise: there is no path by which that data could reach us.

The ModelSpec CLI (`modelspec`, Python package `modelspec-dev`, version 0.3.0
and later) runs on your machine and never uses, sends or logs your provider API
keys. They stay with you. It connects only to `api.modelspec.dev`, only when you run a
command that needs the service, and it sends no telemetry.

It keeps files on your machine only when you ask. If you save your ModelSpec
API key with `modelspec auth set`, it is kept in a file under your user
configuration directory: on macOS and Linux only your user can read it, and on
Windows it has your profile folder's permissions. If you let
`modelspec setup mcp --write` change an AI client's configuration, it first
saves a backup of that file beside it; that file may hold other keys, which the
CLI copies unchanged and never sends anywhere. We never receive either file. Versions up
to 0.2.0, now withdrawn, could also keep an opt-in local log of outcomes; the
current CLI has none.

## Not yet live

Named so that this statement can be checked against the code, and so that
nothing below is read as describing the service today:

- **The human gate on the decide page (Cloudflare Turnstile).** Built, and
  **not yet enabled**: it ships off (`HUMAN_GATE_ENABLED`) in production, and
  this describes what would happen once it is switched on. Until
  then nothing below happens in this manual mode. The separate visit gate,
  which is on, is described under *What we store*.
  When on, the first request for a manual action from the decide page must
  carry a fresh Cloudflare Turnstile token, which distinguishes people from
  automated access. Follow-up requests use that verified admission.
  Your browser then loads a Cloudflare script and challenge frame and connects
  to `challenges.cloudflare.com`. Cloudflare processes browser and network
  signals, including your IP address, TLS fingerprint, User-Agent, the site key
  and the origin. Cloudflare acts as our processor for protecting the site and
  as a controller for improving Turnstile's bot detection; see its
  [Turnstile Privacy Addendum](https://www.cloudflare.com/turnstile-privacy-policy/).
  We receive a challenge token and send it, with our secret, to Cloudflare's
  Siteverify service, checking that it succeeded and matches our hostname and
  the `decide` action. We omit the optional `remoteip` parameter. A token
  expires after five minutes and is single-use; we neither store nor log it.
  The Worker also reads `CF-Connecting-IP` transiently to derive the same daily
  keyed visitor id, `HMAC-SHA256(VISITOR_HMAC_KEY, IP | UTC day)`; it stores no
  raw IP and no bare hash of one. For this gate only, an IPv6 address is
  first reduced to its /64 network, so people who share a /64 share one
  allowance; the paid-access meter above uses the address as supplied.
  A Cloudflare Durable Object keeps, for each daily visitor id, the count of
  questions admitted that day, the day, the times of recent admissions and,
  if triggered, a suspicion expiry. For each admitted page action it also
  keeps the random intent id the page sends in `x-modelspec-intent`, the
  admission's first-request time, request count and recent request times.
  The page makes a new random 128-bit intent id per action and shares it with
  that action's follow-up requests. We scope these ids to the daily visitor
  object and do not link them across days.
  The object computes a primary question fingerprint from the canonical
  decision spec. It stores SHA-256 digests of the question's fixed fields,
  individual conditions, objective, capabilities and estate, plus flags
  recording whether the estate is absent, whether it permits an estate
  comparison and whether the question is a plot. It also keeps digests fixing
  the first accepted plot and estate variants. These values recognise
  follow-up requests for the same question and its permitted presentation
  variants; they are not used for another purpose. A spec that cannot be
  parsed has no question fingerprint. These hashes are not encryption:
  someone who can guess the question can compute matching digests. No raw spec,
  caller-supplied fingerprint, token or raw IP is stored
  (`api/worker/src/human_gate.py`, `human_gate_do.py`, `human_question.py`).
  The same object separately keeps the vocabulary meter's day, count and
  recent request times to limit vocabulary lookups to 60 a day and 10 in a
  rolling minute. An admitted question uses up allowance even if the decision
  then fails. Admission history older than ten minutes is dropped on the next
  admission. During an accepted follow-up, request times older than a second
  are dropped; vocabulary request times older than a minute are dropped on its
  next meter update. Follow-ups are limited to eight requests including the first, within
  60 seconds of admission. That window does not delete the action's stored
  record. All this state is in the same daily object, scheduled for deletion
  at the following UTC midnight; a delayed or retried alarm can delay the
  physical deletion, and Cloudflare's point-in-time recovery for SQLite-backed
  storage can retain earlier states for up to 30 days. The daily visitor id
  changes, so the next day's requests cannot read the previous day's object.
  A visitor may have at most 20 questions admitted a day and 3 in a rolling
  minute, and five admissions at nearly equal intervals are refused for ten
  minutes as automated-looking. Failed verification is
  refused, not treated as human. No network-operator or headless score is
  stored. ModelSpec sets no cookie for this and does not enable Turnstile
  pre-clearance; we do not say that Cloudflare sets none of its own.
- **Outcome logging by the service.** Not built. The service does not receive or
  record what you chose, whether a recommendation worked, or anything about the
  result of acting on one. `OUTCOME_UPLOAD_ENABLED` is not built, and savings
  receipts are not built. The CLI keeps no log of outcomes. The feedback
  described under *The feedback store* is separate: a rating you choose to
  send, with optional text, and its storage remains switched off
  (`FEEDBACK_ENABLED` is `"false"`).

## Legal bases, processing location and Do Not Track

**Where processing happens.** Sparks & Sawdust LLC operates in the United
States (Rhode Island). The ModelSpec API, MCP server and websites run on
Cloudflare's global edge network, and our payment, notification and email
providers (Stripe, Coinbase CDP, Pushover and our mail provider) process data
in the United States and globally under their own terms.

**Lawful bases (where GDPR or UK GDPR applies).** To the extent EU or UK data
protection law applies to your use of ModelSpec, Sparks & Sawdust LLC acts as
data controller for the records we hold and relies on the following lawful
bases under Article 6(1):

| Processing purpose | Lawful basis |
| --- | --- |
| API key authentication, credit ledger, Stripe and x402 billing, plan cancellations and refunds | Performance of a contract — Art. 6(1)(b) |
| Tax, accounting and billing records, and valid legal or copyright (DMCA) notices | Compliance with a legal obligation — Art. 6(1)(c) |
| Visit gate and abuse rate limits, structured operational request logs and Cloudflare Workers observability, Cloudflare Web Analytics, operational sale notifications (Pushover), and answering email inquiries | Legitimate interests (operating, securing and improving the service without tracking users) — Art. 6(1)(f) |

If you require a Data Processing Addendum (DPA), write to
**sales@modelspec.dev**.

**Do Not Track (CalOPPA).** ModelSpec does not track visitors across
third-party websites, sets no cookies, and does not serve third-party
behavioural advertising. Because we do not perform cross-site tracking,
browser Do Not Track (DNT) signals do not change how the website or API
behaves.

## Your requests about your data

Without a key, the service holds nothing that names you. The decide page's
visit gate keeps a day's counts and question digests under a keyed daily id
derived from your IP address; it is deleted at the following UTC midnight, and we
cannot find it without your IP address and the day. So there is generally
nothing to access, correct, export or delete. With a purchased key, or if you
have emailed us, we hold the records described above (for purchases, linked to
your Stripe customer id). Depending on where you live, you may request
**access** to your personal data, **correction** (rectification), **deletion**
(erasure), **restriction** of processing, **data portability**, or **object**
to processing based on our legitimate interests. You also have the **right to
lodge a complaint with a supervisory authority** (such as your local EU/EEA or
UK data-protection authority). To exercise any of these rights, write to
**sales@modelspec.dev**. Never send us your API key.

Feedback is not linked to you. Once feedback storage is switched on, to delete
a piece of feedback, send its receipt to `DELETE /v1/feedback`, or write to us
with it.

## Changes

A change to what the service records is a change to this statement, and it is
published here before the change ships. The version above is the one in force.

- **1.15, 2026-12-16.** Operational and compliance update (MODEL-694 / MODEL-710,
  adopted by the operator pending formal counsel review). Replaced the incorrect
  claim that our code writes no log line with an accurate disclosure of the
  seven-field structured operational request log emitted by
  `api/worker/src/telemetry.py` (`log_request()`). Disclosed Pushover
  (`api.pushover.net`) operational sale notifications (`SALE_ALERTS_ENABLED`).
  Updated `SIGNALS_ENABLED` to reflect that the release-signal queue is live in
  production. Clarified that `/v1/feedback` and the Feedback button are live
  while `FEEDBACK_ENABLED` remains `"false"` (returning `200 not_recorded` and
  storing nothing). Corrected the MCP disclosure to note `CF-Connecting-IP`
  forwarding on `/v1/vocabulary` and `x-modelspec-client-ip` on `/v1/feedback`.
  Documented that per-key rate-limit counters now live in the `CREDITS` Durable
  Object (`credits_ratelimit.py`). Added descriptions of `/v1/compare-models`,
  `/v1/hardware-fit`, `/v1/vocabulary`, `/v1/models/{model_id}` and
  `/v1/auth-check`, email correspondence (`sales@modelspec.dev` and
  `hello@sparksandsawdust.com`), GDPR Art. 6 lawful bases, processing location,
  full data-subject rights (including supervisory authority complaints), and a
  CalOPPA Do Not Track statement.

- **1.14, 2026-10-13.** x402 payments are live (MODEL-333). The x402 bullet moves from *Not yet live* to *What x402 payments involve*. That section discloses what the signed payment carries, that Coinbase's facilitator verifies and settles it, what we keep and do not keep, that a settlement is public on Base, and the receiving address. Keys stay enforced, so neither keyless change the earlier text predicted occurs.

- **1.13, 2026-10-10.** Meter events sent to Stripe for Scale overage no
  longer carry the hash of your key; they use a random meter id kept with the
  balance record. Nothing else changed.
- **1.12, 2026-10-08.** Pricing v2 (MODEL-342). *The credit ledger* lists what
  a balance now keeps for a plan, Scale overage and metered catalog reads, and
  how long. *What Stripe holds* describes the Billing Meter events sent for
  Scale overage. Nothing else changed.
- **1.11, 2026-10-04.** Keys are enforced (MODEL-96): a request without a key or
  a valid visit token is refused and writes nothing. Updated *The API-key store*
  and the visit gate's description to match. Nothing stored changed.
- **1.10, 2026-10-04.** Described the keyed command-line client (MODEL-307): no
  telemetry, connects only to the API, keeps a key file and configuration
  backups only when asked. Removed the outcome-log description: the current CLI
  has no outcome log.
- **1.9, 2026-10-03.** Enabled the visit gate on the decide page (MODEL-292)
  and disclosed it under *What we store*: the Turnstile check it loads, its
  signed visit token (what it binds, its 30-minute sliding window and four-hour
  maximum), its visit and vocabulary meters and question digests, and when they
  are deleted. Updated the short version, *What we store*, the websites'
  third-party requests and *Your requests about your data* to match, and noted
  under *Not yet live* that the manual gate remains off.
- **1.8, 2026-10-02.** Switched the human gate off again in production and
  moved its disclosure back to *Not yet live*, with its wording as in 1.6.
  Nothing it would store changed; while it is off it stores nothing.
- **1.7, 2026-10-02.** Enabled the human gate in production (MODEL-248/270)
  and moved its disclosure from *Not yet live* to *What we store*. Its stored
  data, retention, Cloudflare roles and cookie behavior are unchanged.
- **1.6, 2026-10-02.** Updated the human gate disclosure under *Not yet live*
  for MODEL-270: the per-action intent ids, request times and counts, primary
  question fingerprints and fixed variant digests, and the vocabulary meter.
  Replaced the claim that the object holds no value derived from the spec.
  All of this state shares the daily object's scheduled midnight deletion and
  the existing alarm and point-in-time recovery caveats. The gate remains
  not yet enabled.
- **1.5, 2026-09-30.** Corrected the operator's legal name to Sparks & Sawdust
  LLC, the name registered with Rhode Island and the IRS. Nothing the service
  records changed.
- **1.4, 2026-09-30.** Under *Not yet live*, replaced the description of the
  keyless visitor meter, which named an unsalted SHA-256 of the IP address, with
  the keyed id that replaced it: HMAC-SHA256 with a secret held by the Worker,
  over the address and the UTC day, so it cannot be reversed by enumeration and
  changes daily (MODEL-241). Disclosed, before it is enabled, the Cloudflare
  Turnstile human gate on the decide page: what Cloudflare receives, what we
  verify, what the Worker's Durable Object keeps and for how long, the daily and
  per-minute limits, and the automated-behaviour refusal (MODEL-248).
- **1.3, 2026-09-29.** Brought the statement back in line with the service.
  Described `POST /v1/decide` and `/v1/compare`, their fields and their 64 KB
  cap, and what the decide page sends to them. Replaced the retired downselect
  wizard with the decide page, and disclosed the three things it keeps in your
  browser's `localStorage`. Said that `benchgraph.dev` now redirects to
  `modelspec.dev`, and that Cloudflare asks browsers to report failed
  connections to it. Disclosed the primary-source release watcher as a second
  submitter to the release-signal queue, and the duplicate marker it keeps
  (MODEL-216). Described the CLI's opt-in outcome log, which stays on your
  machine (MODEL-211), and narrowed "Outcome logging" under *Not yet live* to
  the service and to upload. Under *Not yet live*, disclosed that x402, if
  turned on as built, would meter keyless browser requests under an unsalted
  hash of the IP address and record keyless payments under the paying wallet's
  address, and that the first is replaced before x402 is turned on. Disclosed
  the feedback endpoint before it is deployed, with its storage not yet live:
  the fields it accepts, what a record would hold, the 180-day retention,
  deletion by receipt, the keyed per-day abuse counter and the weekly review
  into our issue tracker (MODEL-221). Corrected statements that had gone stale:
  a rank body is measured after it is read; the CLI reads none of your provider
  API keys; which requests write nothing to the key store and the credit ledger;
  that Stripe renewals and claims are still credited while `BILLING_ENABLED` is
  off; which Stripe identifiers we keep; what the Worker holds in memory between
  requests; which intake needs which secret; and that not every claim names a
  file. Disclosed Cloudflare Web Analytics, which Cloudflare inserts into our web
  pages: why we run it, what its script sends, what Cloudflare shows us from it,
  and that the pages' one third-party request is that script (MODEL-236).
- **1.2, 2026-09-26.** Disclosed the release-signal queue before it is enabled:
  the public release fields it stores, its processing audit, its 1-, 7- and
  30-day re-check records, and its `SIGNALS_ENABLED` switch (MODEL-113).

- **1.1, 2026-09-23.** The credit ledger now records, for each pack bought
  through Stripe, the PaymentIntent id that paid for it and what refunds and
  chargebacks have done to its credits (see *The credit ledger*), so that a
  refunded or charged-back pack no longer keeps its credits (MODEL-106). **This
  was published a few hours after the change shipped, not before it**, contrary
  to the rule above; it is recorded here rather than hidden.
- **1.0, 2026-09-19.** Adopted.
