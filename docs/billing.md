# Billing: Stripe Checkout funds credits (MODEL-73, MODEL-93)

A human pays by card on Stripe-hosted Checkout. Plans SET a monthly credit
allowance; packs ADD pack credits. A Checkout that presents a live API key
credits **that** key. An anonymous Checkout is claimed once and mints a key.
There is no console step after payment. **Checkout is open** (MODEL-96).
Production `BILLING_ENABLED` and `ACCESS_ENFORCED` in
`api/worker/wrangler.jsonc` are both `"true"`; staging remains unchanged.
The built [pricing page](https://modelspec.dev/pricing/) posts each plan or
pack's Price id to Checkout. After payment, the Checkout success link claims
the purchase and shows the API key once.

**What the switch gates: Checkout, and nothing else.** With it off,
`POST /v1/billing/checkout` (JSON and the `/pricing` form post) answers
`503 billing_not_enabled` before any call to Stripe, so no new purchase can
start. The webhook, claim and rotation keep answering, because each one
serves money that has already moved: a pack paid for before the flag went off
is still granted and claimed, an existing plan's renewal is still credited,
and a refund or chargeback still takes back (or holds) the pack's credits.
Existing keys and their credits keep working on `/v1/rank` and
`/v1/policy-check`; the ledger never reads this flag. Until 2026-09-24 the
flag also refused the webhook, which was harmless before the first sale and
would have kept a refunded pack's credits after it.

The unit is a **credit**.

Seller: Sparks & Sawdust LLC. Card data never touches ModelSpec: Checkout is
hosted on Stripe.

## What a funded key buys

A key with remaining credits receives the paid answer, including cited
commercial-use and data-residency determinations. Only a successful result
draws credits (4xx / 5xx / no-match cost nothing). If the ledger's reply to
the draw is lost, the Worker asks the ledger what happened to that
reservation (MODEL-617). Drawn: the answer is returned. Still reserved: it
draws again and returns the answer. Never drawn: nothing is charged and the
request fails. The ledger cannot be reached: the answer is returned anyway,
and a reservation that was never drawn is released. A request is never left
charged without its answer. Draw order: monthly
allowance first, then pack credits, oldest expiry first. Weights live in
`api/worker/tiers.json`: rank = 1 credit, policy-check = 5 credits, decision
explanation `none` or `summary` = 1 credit, and decision explanation `full` =
2 credits.

A key with zero remaining credits depends on the x402 switch. When
`X402_ENABLED` is off, it receives the free-tier answer (10 rank/day, 5/min,
no determinations) plus a `credits.exhausted` field naming where to buy. When
`X402_ENABLED` is on, it receives HTTP 402 with all four card-pack offers from
`tiers.json`; it does not receive the free-tier answer. Decide, rank and policy-check have no daily cap. Their burst limit is
configuration (`credits.burst_limit`, 60/min as shipped). A catalog read uses
`credits.reads` and does not spend that burst.

The exempt row (paid, live data, null limits; `dpf` as shipped) draws no
credits and never receives `credits.exhausted` or a 402 (MODEL-322). See
[`api-access.md`](api-access.md).

The decide page's keyless browser requests use the MODEL-292 visit gate,
which remains on in production. A Turnstile-verified visit token admits decide
and Worker vocabulary for its bound visitor and allowed site origin; separate
SQLite allowances meter them. It grants no paid credits or determinations.
An Origin alone grants no admission. Other keyless machine data requests
receive 401 `missing_api_key` naming where to buy a key. Health and feedback
stay keyless. Checked-in production settings are `X402_ENABLED=true` and
`X402_MAINNET=true`. See [x402](x402.md) for the keyed pack flow.

Cancellation, failed payment, or expiry **zeros the monthly allowance at
once**. Pack credits are unaffected. That is MODEL-73's immediate-downgrade
semantics, applied to the monthly bucket only.

Enterprise is not a Price. Contact sales@modelspec.dev.

## Endpoints

All on `https://api.modelspec.dev`. Flag off → `503 billing_not_enabled` on
checkout only; the other three answer as usual. Billing paths are never HTTP 402.

| Method | Path | Who |
| --- | --- | --- |
| `POST` | `/v1/billing/checkout` | the buyer. JSON `{"price_id": "price_…"}` — **required**. Omitted is `400 invalid_request` naming the valid Price ids; the Worker never guesses a purchase. Optional `Authorization: Bearer <key>` binds the session to that key's SHA-256 fingerprint (the key itself is not stored). Unknown or revoked key: `401`, never anonymous. Returns `{url, session_id, kind, name, credits, terms_url, what_you_buy, applied_to}`. Redirect the browser to `url`. Plans use Checkout `mode=subscription`; packs use `mode=payment`. **Form variant (MODEL-105):** the buy buttons on `/pricing` post `application/x-www-form-urlencoded` `price_id=price_…`; the answer is `303 See Other` with `Location:` the Stripe Checkout URL. A form post is always anonymous Checkout (claim mints a key). An unknown or placeholder Price is refused, never redirected. A body that parses as JSON stays the JSON call whatever its content type. |
| `POST` | `/v1/billing/stripe-webhook` | Stripe. Raw body. `Stripe-Signature` required. |
| `GET` or `POST` | `/v1/billing/claim` | the buyer, once. `session_id` as query or JSON. Anonymous Checkout: mints the key and returns it **once**. A retry with the same `session_id` within 15 minutes of that first answer issues a replacement key and voids the undelivered one, unless that key has already been used on a paid call (a lost reply, MODEL-618). Authenticated Checkout: does **not** mint; pack credits were already ADDed (or the plan attached) on payment, and the body says `credits added to your key` / `plan attached to your key`. **Browser (MODEL-105):** when `Accept` prefers `text/html` over JSON, the same outcome is a static page (`src/billing_page.py`: no script, CSP `default-src 'none'`, `no-store`) that shows the key once and says to copy it now. Without that preference (`curl`, agents, no `Accept`) the JSON is byte-identical. |
| `POST` | `/v1/billing/rotate` | the buyer, authenticated by the current key. Returns a new key once; the old key is then `403 key_revoked` on every API call. Remaining credits move with the new key. Send an `Idempotency-Key` header (a random value of 16 to 255 characters, such as a UUID; any other length is `400`) to make the call retry-safe: a retry with the old key and the same header within 15 minutes issues a replacement new key and voids the undelivered one, unless that one has already been used on a paid call (a lost reply, MODEL-618). |

Checkout Session `success_url` is this Worker's claim path with
`{CHECKOUT_SESSION_ID}`. `cancel_url` is `https://modelspec.dev/pricing`.

## Webhook

Verified in process: HMAC-SHA256 over `t.payload` with `STRIPE_WEBHOOK_SECRET`,
compared against every `v1` in `Stripe-Signature`. Timestamp must fall within
`billing.signature_tolerance_seconds` (configuration). Unsigned, wrong, or
stale events are `400 invalid_webhook_signature`. No Stripe SDK.

| Event | Action |
| --- | --- |
| `checkout.session.completed` / `async_payment_succeeded`, `mode=subscription` | map the Price → plan; record the entitlement; SET monthly to the plan amount. If Checkout metadata carries `modelspec_key_fingerprint`, attach and SET on that existing key. Otherwise pending until claim mints. |
| `checkout.session.completed` / `async_payment_succeeded`, `mode=payment` | map the Price → pack. Fingerprint present: ADD pack credits to that key immediately (claim is confirmation, not a mint). Anonymous: link the session so claim can mint and ADD. |
| `invoice.paid` | SET monthly to the plan amount (reset, no rollover). The plan is the Price billed: the overage line and a proration credit for the old plan are skipped, and a regular line wins over a proration line. A billed Price that is not mapped is refused (`price_not_mapped`), never read from checkout metadata; metadata is used only when no line names a plan Price. Restores a previously failed subscription. A row with no key is written paid and active with the pending allowance, and claim mints that tier with the allowance. Fingerprint on the subscription metadata attaches to that existing key the same way Checkout metadata does. An `invoice.paid` with `billing_reason` `subscription_create`, after Checkout granted that subscription with no invoice id, records the invoice id and period and does not grant again. A `subscription_create` invoice for another subscription, or for a later period, grants on the ordinary path. |
| `invoice.payment_failed` | **immediate** zero of monthly when the ledger accepts the failure; the key's access row goes to `billing.downgrade_tier` (`free`). A stale failure leaves the row unchanged. A row with no key takes the downgrade tier and inactive status, and claim mints that tier. Packs stay |
| `customer.subscription.deleted` | same as failed payment, and stores `canceled_at` with `canceled_subscription_id` |
| `customer.subscription.updated` with `canceled` / `unpaid` / `incomplete_expired` | same |
| `customer.subscription.updated` with `active` | set the row status to `active`. The tier follows the ledger: the mapped Price's tier when the ledger says the key is entitled, and the downgrade tier otherwise. **No credits**: a plan change, coupon or cancel toggle is not a payment; an accepted `invoice.paid` sets the allowance |
| `charge.refunded` | a **pack**: remove the refunded share of its **unspent** credits (`refunded` / `refunded_partially`). Spent credits stay spent. See [Refunds and disputes](#refunds-and-disputes) |
| `charge.dispute.created` | a **pack**: **hold** its unspent credits while the dispute is open (`held`) |
| `charge.dispute.closed` | `won` or `warning_closed`: give the held credits back (`restored`). `lost`: forfeit them (`forfeited`). Any other status: stay held (`held_for_review`) |
| a refund or dispute of a charge no pack claims (a plan invoice, a pack bought before MODEL-106) | `200` `action: unmatched`, with a `review` object naming the charge, PaymentIntent and customer. Nothing changes |
| anything else | `200` `action: ignored` after the signature checks out |

The webhook never mints a key. A replay of the same `event.id` is `200`
`duplicate: true`. Subscription identity is the second lock: checkout-then-invoice
(or the reverse) shares one entitlement. Anonymous claim mints one key;
authenticated payment credits the bound key and mints none.

Unknown Price ids are `500 price_not_mapped` so Stripe retries until the
mapping exists. Add the id to `tiers.json` `billing.prices`; do not edit a
module.

## Configuration

`api/worker/tiers.json` is bundled as `tier_policy.py`; see
[policy delivery and resolution](api-access.md#the-tier-table-in-the-isolate).

- `credits.weights.rank` / `credits.weights.policy-check` — credits drawn on a
  successful result. `credits.weights.decide.*` sets the decision weights by
  explanation level
- `credits.burst_limit` — per-minute burst for a funded key on decide, rank
  and policy-check
- `credits.reads` — catalog reads (`GET /v1/vocabulary`). `reads_per_credit`
  successful reads share one credit, `daily_cap` is the reads a key may make
  in a UTC day, and `burst_limit` is the reads in one UTC minute. Shipped as
  10, 1,000 and 30. The cap is there so an agent must not rebuild a decision
  from cheap reads
- `credits.pack_expiry_days` — pack and x402 top-up expiry (365 as shipped)
- `billing.prices.<stripe_price_id>` — `{kind: plan|pack, credits, name, usd,
  tier, placeholder, legacy}`. A plan may also carry `overage`.
  `placeholder: true` and `legacy: true` are not sold at checkout. A legacy
  row still grants when Stripe sends its webhook
- `x402.list_usd_per_decision` — the published per-decision list price, a
  decimal string. It matches the smallest current pack. `X402_ENABLED` gates
  payment handling and is on in the checked-in production configuration
- `billing.downgrade_tier`, `signature_tolerance_seconds`, `event_ttl_seconds`
- `billing.terms_url`, `billing.cancel_url`
- `billing.friends_price_ids`, `billing.friends_promotion_code_prefix` identify
  friends entitlements. The price list ships empty and the promotion prefix
  ships as `"FRIENDS-"`. See the friends section below.

Changing a credit amount, a weight, a burst, a read cap, or a mapping is an
edit to that file. Tests prove a price/credit change needs no code change.

## Friends and family (MODEL-282)

The `friends` tier receives live paid answers without spending credits. It has
no daily limit and a 60/minute burst cap, matching the highest finite paid-tier
burst. Usage still passes through the access counters. It is separate from
`dpf`, requires a live API key, and supports existing key rotation and revocation.

The shipped promotion prefix enables invitation-code entry on recurring-plan
Checkout. The following settings in `api/worker/tiers.json` under `billing`
control issuance through the bundled policy:

| Configuration | Default | Effect |
| --- | --- | --- |
| `friends_price_ids` | `[]` | Exact Stripe Price ids for a recurring $0 Friends & Family plan. These map to `friends` with zero credits. |
| `friends_promotion_code_prefix` | `"FRIENDS-"` | Case-insensitive prefix of the customer-facing promotion code. Only a matching code backed by a 100%-off, `forever` coupon maps a subscription to `friends`. |

Either setting works independently, and both may be set. A verified Stripe
webhook resolves the entitlement before the existing one-time
`/v1/billing/claim` mints the key. A caller cannot nominate a tier or promotion
in the claim body. Anonymous claim shows the key once. An authenticated
subscription Checkout updates the existing key. Cancellation and failed
payment downgrade it through the existing subscription path.

The public Checkout endpoint neither lists nor sells friends Prices. Jamie
shares their Dashboard Payment Links directly with invitees. Holders of an
invitation promotion code can enter it on the normal recurring-plan Checkout.

With the shipped prefix, plan Checkout sends `allow_promotion_codes=true`. Stripe
snapshot events can contain only promotion ids or omit Payment Link line
items. The webhook uses read-only Stripe retrieval with `STRIPE_SECRET_KEY`
to resolve those fields. A failed read returns `503 stripe_unavailable` so
Stripe retries, and claim remains unready. Empty friends settings introduce
no Stripe reads and map no purchase to `friends`.

Jamie's setup steps:

1. In the Stripe Dashboard, create a recurring monthly $0 Friends & Family
   Price and put its id in `billing.friends_price_ids`. Alternatively, create
   a coupon with 100% off and duration Forever, create an invite promotion
   code for that coupon, and set `billing.friends_promotion_code_prefix` to
   its code prefix. The promotion applies to a recurring plan.
2. For a Dashboard Payment Link, set its post-checkout redirect to
   `https://api.modelspec.dev/v1/billing/claim?session_id={CHECKOUT_SESSION_ID}`.
   Worker-created Checkout already uses that success URL. Use the existing
   configured webhook destination and signing secret. A restricted Stripe key
   also needs read access to Checkout Sessions, promotion codes and coupons,
   invoices, and subscriptions for entitlement expansion.
3. Adopt tester terms before inviting testers.

Invitees accept the [Friends & Family Tester Terms](https://modelspec.dev/legal/tester-terms/).

The operator fallback uses the existing scripts:

```bash
python scripts/issue_api_key.py --owner <operator-label> --tier friends --put
python scripts/revoke_api_key.py <full-sha256-fingerprint> --put
```

Both write the authoritative key state through the Worker's operator route and
need the operator secret in `OPERATOR_KEY_SECRET` (see
[rank-api.md](rank-api.md#issue-an-operator-key)).

For monthly reporting, `scripts/friends_usage_summary.py --month YYYY-MM`
reads the ACCESS store and lists per-key admitted request counts, including
revoked friends keys. It prints key ids and active status, without owner
labels. These are access-meter counts, so they include admitted calls even
when the endpoint later returns an error. The KV meter is eventually consistent.

Daily counters expire after two days under the existing privacy policy.
A live read cannot reconstruct an expired month and is explicitly marked
`partial`. To retain a complete month without changing server retention,
capture the previous UTC day after 00:01 UTC every day, including the first
day of the following month, on the operator's machine:

```bash
python scripts/friends_usage_summary.py --month 2026-10 --snapshot > <private-capture.json>
python scripts/friends_usage_summary.py --month 2026-10 --input <capture-1.json> --input <capture-2.json>
```

Repeat `--input` for each capture. Offline merging takes the maximum observed
count for each key and UTC day so overlapping captures never double-count.
`covered_days` and `missing_days` show whether all days have a completed-day
capture. Snapshots include only friends-key fingerprints, active status, and
daily counts. Keep them outside the public repository. Keys must carry the
friends tier when captured; tier history cannot be recovered from current
records. No automatic capture job is installed by this change.

## Credit prices

Current pack rows (`kind: pack` and not `legacy`) are the x402 pack table.
x402 sells those four packs at the same prices in USDC. Legacy packs stay on
the card ledger for customers who already bought them and are not offered
again. Both rails ADD credits to the same ledger bucket and use
`credits.pack_expiry_days`.

### Current prices (pricing v2)

These prices come from `billing.prices` in `api/worker/tiers.json`, the policy
read by the Worker and pricing page. `test_billing_document_price_tables_match_policy`
checks both tables against that policy, including each Price id, credit amount
and USD price. The $10 Solo and $50 Team plans below are legacy renewals only.

Jamie created each current row as a live Stripe Price on 2026-10-10;
checkout sells them:

| Price id | Kind | Name | Credits | USD |
| --- | --- | --- | --- | --- |
| `price_1UP22XBPydVRHUBjk9rrxOxN` | plan | Solo | 2,500 / month | 29 |
| `price_1UP247BPydVRHUBjgGVrchgZ` | plan | Team | 25,000 / month | 199 |
| `price_1UP25VBPydVRHUBjzN0TInX1` | plan | Scale | 150,000 / month | 799 |
| `price_1UP2AVBPydVRHUBjlyyyEjb1` | pack | 250-credit pack | 250 | 5 |
| `price_1UP2FRBPydVRHUBj6VKuZzqb` | pack | 1,300-credit pack | 1,300 | 25 |
| `price_1UP2H7BPydVRHUBjitFs1Iua` | pack | 2,750-credit pack | 2,750 | 50 |
| `price_1UP2J5BPydVRHUBjgr7fOGIl` | pack | 6,000-credit pack | 6,000 | 100 |

Scale overage is $0.006 per credit, up to 150,000 credits a billing period,
on `price_PLACEHOLDER_scale_overage_v2` (meter event
`modelspec_scale_overage`). While that Price is a placeholder, a Scale key
stops at zero the same way Team does. When the Price is configured, checkout
adds it as a second line item and the Worker reports each settled overage
credit to Stripe as a Billing Meter event. A Scale key with overage room left
keeps the funded decide limits past a zero allowance. Overage is not granted
unless the account has a Stripe customer id. Only a paid invoice resets
overage used this period.

A meter event Stripe rejects with an HTTP 4xx, other than a duplicate
identifier, was not recorded. The Worker adds its credits to
`overage_unreported` on that account. The field is one integer. The account
does not keep a row per such failure. The next meter report retries up to
3 uncertain events first. When those sends are accepted, it sends this
total as its own Billing Meter event. The identifier is
`{meter_id}:backlog:{n}`, where `meter_id` is the account's stored meter id
and `n` is `overage_backlog_n`. The Worker stores that string as
`overage_backlog_id`.
While that send has not been accepted, `overage_backlog_open` is the number
of credits in the event. The Worker subtracts those credits from
`overage_unreported` only after Stripe accepts the event (HTTP 2xx, or a
response that the identifier was already used), then adds one to `n` and
clears `overage_backlog_id`. Any other result leaves the total for the next
report, which retries the same identifier and value. The backlog drains on
the account's next overage report; an account that never reports overage
again needs the manual fallback already documented.

A timeout, a network error, or an HTTP 5xx is not a rejection. Stripe may
already have the event. The account keeps that event in `overage_uncertain`,
a list of at most 20 entries. Each entry stores its identifier, its units,
and `created_at` as unix seconds. An entry saved before `created_at` existed
loads as created now. Before any retry, the Worker moves an entry older than
20 hours onto `overage_unreconciled`. Stripe only guarantees that an
identifier stays unique for about 24 hours. The report then retries at most
3 of the entries that remain, each under its original identifier, with
`timestamp` set to that entry's `created_at`, so the usage is billed in the
period it happened. A first send sets `timestamp` to the event's own time.
The Worker removes an entry after HTTP 2xx or a duplicate-identifier
response. A retry that comes back as a definite HTTP 4xx, other than a
duplicate identifier, is removed as well, and its units are added to
`overage_unreconciled`. The original send might have landed, so a person
checks those units against Stripe. The first retry, backlog send, or new
send that is not accepted stops the report. The Worker skips the remaining
sends and parks this request's new event on `overage_uncertain` under the
identifier it already chose. When the list already holds 20 entries, the
Worker adds further uncertain units to `overage_unreconciled`. The Worker
never sends `overage_unreconciled`. That total needs manual reconciliation
against Stripe's meter event list before anyone posts it. A new identifier
can bill the customer twice.

Each balance record stores `meter_id`. The value is `m_` plus 32 hex
characters, chosen with a random generator the first time that account needs
a meter-event identifier, then stored and reused. It is not derived from the
API key, the holder name, or the Stripe customer id. A record saved before
the field existed loads with `meter_id` empty and receives one on the next
meter use. A new catalog read uses `{meter_id}:read:{token}`. A settled
decide or x402 charge uses `{meter_id}:res:{reservation_id}`. A backlog total
uses `{meter_id}:backlog:{n}`. An identifier already stored on
`overage_uncertain` or `overage_backlog_id` is retried exactly as stored,
including one written before meter ids existed.

Check Stripe first even for units that aged out: a retry already in flight
may have landed after the entry moved. A retry whose timestamp falls in a
billing period Stripe has already invoiced may not be billed at all, so an
outage can under-bill; it never over-bills.

Key rotation copies `overage_uncertain`, `overage_unreconciled`, and an open
backlog snapshot onto the destination balance. The snapshot keeps its
`overage_backlog_n` and `overage_backlog_id`, so the next report retries
that same identifier. The destination keeps its own `meter_id` when it has
one. Otherwise it takes the source balance's `meter_id`. A rotation that
moves the whole balance record keeps that record's `meter_id`.

To post a rejected backlog by hand, read the account in the CREDITS ledger.
If `overage_backlog_open` is set, post that many credits and set the
identifier to `overage_backlog_id`. Otherwise post `overage_unreported` and
set the identifier to `{meter_id}:backlog:{n}` with the account's stored
`meter_id` and its current `overage_backlog_n`. Use the account's Stripe
customer id and the meter event `modelspec_scale_overage`. The Worker's next
report sends that same identifier. Stripe returns HTTP 2xx for the duplicate,
and the Worker then zeroes the total. A different identifier bills the credits
a second time.

A metadata read (`GET /v1/vocabulary`) costs $0.002. That is one credit per
10 successful reads, capped at 1,000 reads a key a UTC day, while the key can
pay. With nothing left to bill, the catalog is served under the free tier's
daily limit, not refused with 402. `HEAD /v1/vocabulary` is the same read as
GET, with no body. A visit token stays free. A refused read is not charged.

### Legacy prices

These prices are kept for existing customers. Checkout refuses them. A renewal
invoice still sets the allowance they bought. These six ids are live Prices
on the Sparks & Sawdust LLC ModelSpec account `acct_1UHN0tBPydVRHUBj`, created
2026-09-19:

| Price id | Kind | Name | Credits | USD |
| --- | --- | --- | --- | --- |
| `price_1UHRwmBPydVRHUBjqhKcx8xV` | plan | Solo | 4,000 / month | 10 |
| `price_1UHRwmBPydVRHUBjBYfcWhkW` | plan | Team | 30,000 / month | 50 |
| `price_1UHRwmBPydVRHUBjMFS5bDPD` | pack | 1,250-credit pack | 1,250 | 5 |
| `price_1UHRwmBPydVRHUBjN2mEnzdD` | pack | 7,500-credit pack | 7,500 | 25 |
| `price_1UHRwmBPydVRHUBj08ctUUjN` | pack | 20,000-credit pack | 20,000 | 50 |
| `price_1UHRwnBPydVRHUBjhRYBngwH` | pack | 50,000-credit pack | 50,000 | 100 |

The ledger is the MODEL-75 CREDITS Durable Object, keyed `key:` + SHA-256 of
the API key. See [`x402.md`](x402.md).

## Claim and rotation

The webhook writes the entitlement (and, for a bound or claimed key, the
ledger) only. `GET`/`POST /v1/billing/claim` with the Checkout session id
confirms that session is linked.

- **Anonymous Checkout** (no live key on `POST /v1/billing/checkout`): claim
  mints the key and writes the key row, returns the plaintext **once**, and
  stores only the SHA-256 hash. Pack credits are granted at claim.
- **Authenticated Checkout** (a valid live key was presented): claim does not
  mint. A pack's credits were ADDed to that key on payment; a plan's monthly
  allowance was SET on that key on payment. The success page (this endpoint)
  returns `applied_to: existing_key` and `credits added to your key` or
  `plan attached to your key`. The key is not in the body.

A pack refunded (or its dispute lost) in full before anyone claimed it is
`410 purchase_refunded`: no key is minted. A pack partly refunded before
claim grants what the refund left.

A claim reply can be lost on the way (MODEL-618). No key is ever shown twice.
For 15 minutes after the key is first shown (`REDELIVERY_SECONDS` in
`credits.py`), a claim retry with the same session id issues a **replacement
key** and voids the undelivered one. The ledger moves the purchase to the
replacement in one write, so the voided key funds nothing, and its key row is
revoked (`403 key_revoked`). A key that has been used on a paid call (a
reservation or catalog read, even a refused one) is never voided by a retry:
the retry is `410 claim_consumed`. Retries do not extend the window. After it,
or once the key is revoked or rotated, a claim is `410 claim_consumed`. The
same checks apply on every retry path, including one that resumes an
interrupted replacement; a replacement interrupted until the window ends is
dropped, never finished later. For those 15 minutes after the first display,
the Checkout session id can obtain a replacement for a key that has not been
used yet, so keep the session id (and the success page URL that carries it)
private. Once a
key is shown, the ledger keeps only its hash; a replacement that was cut off
midway keeps its own nonce until the next retry finishes it.

A rotate reply can be lost the same way. The old key is revoked for every API
call as soon as rotation completes. A rotate call that sent an
`Idempotency-Key` header (16 to 255 characters) can be retried. `POST /v1/billing/rotate` with the old
key and the same header issues a **replacement** new key and voids the previous
new key, for 15 minutes after the rotation and only while that previous key is
unused on any paid call and is not revoked or rotated. A used key is never
voided by a retry. The ledger keeps only a SHA-256 of the header. The old key
alone, without that header, never yields a new key, so rotating away from a
leaked key still locks out whoever holds it. Otherwise the old key gets
`403 key_revoked`.

A key that was received and then lost is recovered by rotation, not by
claiming again. If a buyer holds no working key after a window has passed, or
rotated without an `Idempotency-Key` and lost the reply, support recovers the account from the ledger: the purchase is found
by its Checkout session or invoice, its balance is moved to a new key with the
same transfer that rotation uses, and the new key is shown to the buyer once.
A presented unknown or revoked key on checkout is `401`; it is never treated
as anonymous.

If the webhook has not arrived, `409 claim_not_ready`: payment received, key
not ready, retry in a few seconds.

Keys are stored hashed (`key:<sha256>`). No ACCESS record holds the key
value, before or after claim. Checkout metadata and the session record store
only the fingerprint when a purchase is bound to an existing key. Rotation
moves the credit balance to the new key; the old key is `403 key_revoked`.

## Downgrade window

**Immediate** on `invoice.payment_failed`, on a terminal cancellation at or
after the paid period start, and on expiry statuses above: monthly allowance
goes to 0. Pack credits continue until they expire.

A terminal cancellation is `customer.subscription.deleted`, or
`customer.subscription.updated` with status `canceled` or `incomplete_expired`.
Its time is `canceled_at`, or the event `created` when `canceled_at` is absent.
That time is compared with the paid period start. A cancellation before the
paid period start is ignored. Checkout with no paid period still clears.

The cancellation stores `canceled_subscription_id` beside `canceled_at`. A
grant for that subscription follows the cancellation. A grant follows it when
either id is unknown. A grant from a different known subscription is
independent of that cancellation. An accepted grant clears both fields. A
grant with no period for the cancelled subscription stays stale. Checkout and
the pending-allowance grant pass the subscription id.

A grant the ledger rejects leaves the subscription row's tier, status, and
key fingerprint unchanged, and leaves the stored invoice period unchanged.
A first `invoice.paid` the ledger rejects, for a subscription that has no
row yet, writes no row.
`invoice.paid`, Checkout, and the pending-allowance grant copy the ledger
entitlement onto the key when the row has a key. The copy runs for every
grant the key can hold, including a replay. A replay after a later
cancellation copies the downgrade tier. When the ledger says the key is
entitled, an event that carries a mapping writes that mapping's tier.
Rotation, a replay that only re-reads the ledger, and the settle step after
a cancellation or a failed payment write the row's tier when it is set and
is not the downgrade tier, and the Price's tier only when the row's tier is
empty or the downgrade tier. A key that is not entitled gets the downgrade
tier. A replay leaves the key and the row unchanged when the ledger view
is not entitled, the ledger generation is zero, and `canceled_at` is unset.

An account stored before `monthly_entitled` derives entitlement from a
positive monthly balance, or from a stored paid watermark with `canceled_at`
unset. An explicit false stays closed.

A row with no key takes the downgrade tier and inactive status when a
cancellation or failed payment is accepted. Claim mints the key on that tier.
Rotation copies the ledger entitlement onto the new key. A ledger generation
of zero has no allowance write, and the row tier stands. When the row already
names the successor and that account has a clear, the new key takes the
downgrade tier.

An `invoice.paid` whose period starts at or after the cancellation sets monthly
again on the same key. An `invoice.paid` whose period starts before the
cancellation is ignored, including a period that ended at or before the
cancellation. An invoice with no period end does not reopen a terminal
subscription. A later `customer.subscription.updated` with status `active` and
a later `created` sets the row status to `active`. The tier follows the
ledger: the mapped tier when the ledger says the key is entitled, and the
downgrade tier otherwise.

A paid invoice is stale only when its period end is before the stored paid
period end. A different invoice id with the same period end applies. The same
invoice id does not grant twice. A failed invoice whose period end is at or
before the stored paid period end is ignored.

## Refunds and disputes

MODEL-106. Found in the live $5 test on 2026-09-23: before this, a refunded or
charged-back pack kept its credits. `api/worker/src/billing_reversals.py`
decides; the ledger (`credits.LedgerState.refund`, `hold`, `end_hold`) acts.

**What they act on.** Credits, because credits are the paid entitlement: a key
gets the paid answer whenever the ledger can reserve the call's weight, and
the free answer when it cannot, whatever tier its record names. Moving the
key's tier row alone would not stop a funded key, and zeroing the whole key
would also take credits from purchases the refund or dispute does not cover.
So each acts on **the one pack it paid for**, and on nothing else on the key.

**How a charge finds its pack.** A `charge.*` event names a Charge's
PaymentIntent (`pi_…`), never a Checkout session. A payment-mode Checkout
Session does name its PaymentIntent, so `checkout.session.completed` now
records it as the pack's ledger payment claim `tx` (its settlement reference),
before the key exists if Checkout was anonymous (the claim is then `pending`,
with no holder, until claim grants it). The refund or dispute finds that claim,
and the claim's grant wherever the credits now live, rotation included. No new
ACCESS record kind: the privacy statement lists those, and this needs none.

**A refund** (`charge.refunded`):

- Takes back `ceil(credits × amount_refunded ÷ amount)` of the pack's
  credits, from what is still unspent on it. Both amounts are the Charge's,
  tax included. A full refund (`refunded: true`) takes back all of it.
- **Spent credits are not clawed back.** The outcome reports
  `credits.removed` and `credits.already_spent` (and `expired`, for a pack past
  its 12 months). A request in flight during the refund counts as spent; if it
  then fails, its reserved credits go to the refund, not back to the key.
- **Partial refunds are proportional, not refused.** The share is measured
  against the credits the pack was sold with, not against what is left, so
  refunding the value of the unused balance (terms §6.6: refunds of unused
  prepaid balance on request) removes exactly the unused credits: 50 unused
  credits of a 250-credit pack are 20 % of the price, and a refund of 20 %
  removes 50. Rounding is up, so a fraction of a credit never stays with a
  refunded buyer. A refund of the pre-tax price only is a little under the
  whole, and leaves the rounding remainder on the key.
- `amount_refunded` is Stripe's running total, so the share is a target: a
  second partial refund takes the difference, and a re-sent event takes
  nothing more.
- Refunded before claim: claim grants what is left, or answers
  `410 purchase_refunded` and mints no key if nothing is.

**A dispute** (`charge.dispute.created`, `charge.dispute.closed`):

- Opened: the pack's unspent credits are **held**: not drawable, not removed.
  Other credits on the key (the monthly allowance, other packs) are
  untouched. A request in flight that fails returns its credits to the hold.
- Closed `won`, or `warning_closed` (an inquiry that never became a
  chargeback; the money never left): the held credits come back, unless the
  pack expired meanwhile.
- Closed `lost`: the held credits are forfeited. What was spent before the
  dispute stays spent.
- Closed with any other status: the credits stay held and the outcome says
  `held_for_review`, because holding is the one state that can still be
  undone by hand.
- Disputed before claim: claim grants the pack already held.

**Plans are not matched.** A dahlia Charge names no invoice and no
subscription, and a Dispute names no customer, so nothing this Worker is
allowed to keep links a plan invoice's charge to a key. Matching one needs a
customer → subscription (or PaymentIntent → subscription) index: a new ACCESS
record kind, which the adopted privacy statement does not list.

**Decided (Jamie, 2026-09-23, MODEL-107): plan refunds stay manual.** No such
index is kept, and the privacy statement is not amended for it. A plan refund
or dispute is `action: unmatched`, visible for review, and **refunding a plan
means cancelling it**:

1. Refund the invoice in the Stripe Dashboard.
2. In the same sitting, **cancel the subscription immediately** (not at period
   end). `customer.subscription.deleted` zeros the monthly allowance at once,
   as above.
3. For a chargeback on a plan, cancel the subscription the same way once the
   dispute opens.

Plans are $29, $199 and $799 a month, so plan refunds are expected to be rare.
Automate them — the index, and privacy statement 1.2 — only if that stops
being true.

**Idempotent twice over.** The event id is remembered like every other event.
Underneath, each ledger operation is idempotent on its own: the refund share is
a target, a hold is keyed by the dispute id, and a closed dispute id is
remembered on the claim, so neither a KV miss on the event record nor Stripe
re-sending under a new event id changes a balance twice.

**Purchases before MODEL-106** recorded the Checkout session, not the
PaymentIntent, as the pack's `tx`. Their refunds are `unmatched`; remove their
credits by hand if one is refunded.

## Turning it on

Human steps. This repository does not create Stripe objects and does not call
Stripe's live API.

1. Stripe Dashboard, **test mode**. Seller account: Sparks & Sawdust LLC.
2. The six live Prices created 2026-09-19 (Solo $10 / 4,000 credits, Team
   $50 / 30,000, and packs of 1,250, 7,500, 20,000 and 50,000 credits at $5,
   $25, $50 and $100) stay in `api/worker/tiers.json` with `legacy: true`.
   They are kept for existing customers and are not sold. **Done in test
   mode** (2026-09-19). The current Solo, Team, Scale and pack rows carry the live
   Prices Jamie created on 2026-10-10. The Scale overage row stays
   `price_PLACEHOLDER_scale_overage_v2` with `placeholder: true` until
   MODEL-357 lands.
3. Checkout → **Terms of service URL** =
   `https://modelspec.dev/legal/terms/` (adopted 2026-09-19; source
   `docs/legal/terms-of-service.md`; required: we send
   `consent_collection[terms_of_service]=required`).
4. Developers → Webhooks → add
   `https://api.modelspec.dev/v1/billing/stripe-webhook`. Events: the table
   above. **Done in test mode** (2026-09-19): destination `modelspec-billing`,
   API version `2026-08-26.dahlia`, snapshot payloads. Copy its **test**
   signing secret (`whsec_…`). The full list, which both the live and the
   sandbox destination must carry (`billing.HANDLED_TYPES`):
   `checkout.session.completed`, `checkout.session.async_payment_succeeded`,
   `invoice.paid`, `invoice.payment_failed`, `customer.subscription.deleted`,
   `customer.subscription.updated`, and since MODEL-106 `charge.refunded`,
   `charge.dispute.created`, `charge.dispute.closed`.
5. API keys: a **restricted** test key with Checkout Sessions write and
   Billing meter events: write is better than `sk_test_…`. Never a live key
   until Jamie says so.
6. `npx wrangler secret put STRIPE_SECRET_KEY` and
   `npx wrangler secret put STRIPE_WEBHOOK_SECRET` in the
   `modelspec-rank` Worker (test values only). Do not put either in git or in
   `wrangler.jsonc`.
7. ACCESS KV must exist (MODEL-69). The CREDITS Durable Object is bound
   (MODEL-75).
8. MODEL-96 sets production `"BILLING_ENABLED": "true"` and
   `"ACCESS_ENFORCED": "true"`, with `VISIT_GATE_ENABLED` still `"true"` for the
   free browser path. Regenerate `openapi.yaml`. The deploy is push-to-main
   only. Jamie owns the deployment and `SITE_MODE=live`; the buy buttons live
   on `/pricing`, which holding mode does not publish.

**Tax.** Sparks & Sawdust LLC applies one rule to every product, set first
for dev-mux: Stripe Tax on every Checkout (`automatic_tax[enabled]=true`,
`billing_address_collection=required`). In the Dashboard: head office Rhode
Island; preset product category *Electronically Supplied Services*; tax
behaviour Automatic (exclusive for USD); one registration, Rhode Island. With
no active registration Stripe computes zero tax without an error, so the
registration is what turns collection on. dev-mux's reasoning and the
accountant's answer: `dev-mux/docs/ri-sales-tax-decision.md`.

## Secrets

| Name | Where | Used for |
| --- | --- | --- |
| `STRIPE_SECRET_KEY` | Wrangler secret | creating a Checkout Session |
| `STRIPE_WEBHOOK_SECRET` | Wrangler secret | verifying `Stripe-Signature` |
| `BILLING_ENABLED` | production `wrangler.jsonc` vars | Checkout is open with `"true"` (MODEL-96); `"false"` closes new purchases only |

No secret belongs in this repository. Tests sign fixtures with a throwaway
`whsec_test_…` string.

## Sale alerts

A confirmed Stripe sale, or an x402 settlement whose credits the ledger accepts, schedules one Pushover notice. The message is the catalog price and product, then `card` or `x402` plus a 6-character transaction prefix. Production sets `SALE_ALERT_TTL_SECONDS` to 900, so the notification auto-deletes after 15 minutes. Without the var, `ttl` defaults to 5 seconds; it is clamped to 1–86400. No sale history is kept beyond the dedupe marker. Priority is 0, and the sound is Pushover's built-in `cashregister`. The notice leaves out the API key, email, card number, wallet, and full transaction hash. A failed push leaves the sale as recorded. A webhook retry or a replayed settlement does not push a second time. `SALE_ALERTS_ENABLED` is `"1"` in production and `"0"` in staging.

`python scripts/sale_alert_dry_run.py` previews synthetic Stripe and x402
payloads through the Worker's payload builder, with both secrets redacted.
Both `PUSHOVER_APP_TOKEN` and `PUSHOVER_USER_KEY` must be in the local environment,
including for a preview. Wrangler secrets configure the Worker only; load the
same values into the local environment through your secret manager before running
the script. Missing or blank credentials stop the command before any HTTP call.

`--send` sends one synthetic Stripe notice directly to Pushover. Add
`--channel x402` to send the x402 example instead. The script never calls Stripe,
x402, or the deployed Worker, and makes no retries or redirect requests. It uses
`SALE_ALERT_TTL_SECONDS`, defaulting locally to 900 seconds. An integer is required
and the Worker bounds of 1–86400 apply. The deployed Worker uses 900 seconds, which
matches the local default. A successful
exit confirms Pushover accepted the message. Observe arrival and deletion in the
Pushover app to verify the full result.

Jamie's steps:

1. Install Pushover and note your user key.
2. Create a Pushover application token.
3. From `api/worker` in a checkout of current `main` (its `wrangler.jsonc` names the live account), run `wrangler secret put PUSHOVER_APP_TOKEN` and `wrangler secret put PUSHOVER_USER_KEY`.
4. From the repository root with both secrets in the local environment, run `python scripts/sale_alert_dry_run.py --send` and verify that the push arrives and disappears after the TTL.
5. Set `SALE_ALERTS_ENABLED` to `"1"` in the Worker configuration and deploy through the normal release workflow.

## Privacy

ACCESS record kinds this path writes are listed in
`docs/legal/privacy.md`. Card numbers never appear; Stripe is the processor.
No plaintext key is stored, even before claim. Monthly remaining, pack grants
and their expiry live in the CREDITS Durable Object, not in ACCESS. That
balance record also stores `meter_id`, the random id Billing Meter event
identifiers are built from.
