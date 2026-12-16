# Legal documents — adopted

MODEL-70 / MODEL-694 / MODEL-710. Five documents, **adopted and in force**:

| File | Published at | Current version | What it is |
| --- | --- | --- | --- |
| `terms-of-service.md` | `/legal/terms/` | `1.8` (2026-12-16) | Terms for the hosted API |
| `neutrality.md` | `/legal/neutrality/` | `1.3` (2026-09-30) | The honest-broker commitment |
| `privacy.md` | `/legal/privacy/` | `1.15` (2026-12-16) | What the service records today |
| `dmca.md` | `/legal/dmca/` | `1.0` (2026-10-09) | Designated copyright agent (DMCA-1082492), notice and counter-notice, repeat infringers (MODEL-362) |
| `friends-tester-terms.md` | `/legal/tester-terms/` | `1.1` (2026-12-16) | Friends & Family tester terms (MODEL-282) |

## Adoption

Sparks & Sawdust LLC, the operator and the seller, adopted the initial three
documents as **version 1.0, effective 2026-09-19**, at the direction of its
operator. Friends & Family Tester Terms (MODEL-282) were adopted as version 1.0
on 2026-10-15 and updated to version 1.1 on 2026-12-16. Terms of Service v1.8
and Privacy Statement v1.15 were adopted on **2026-12-16** (MODEL-694 /
MODEL-710) at the direction of the operator.

They were drafted by an agent (2026-09-17), then brought up to date with what
was actually built on 2026-09-19 — API keys, the credit ledger, Stripe Checkout
and its KV records, `POST /v1/policy-check`, the remote MCP server — before
adoption. Each factual claim was checked against the code it names.

**They were adopted without the counsel review that the drafts' §11 called
for.** That was the operator's decision, recorded here rather than smoothed
over. The items that review was meant to settle are listed below and remain
open. The terms' §11 now says, in the terms themselves, which of them the terms
do not address.

Contact for all three: **sales@modelspec.dev** (forwards to the operator). No
postal address is published in them; the terms say it is available on request there.
The copyright page publishes the registered DMCA agent's address, for notices only.

## Still open — for later counsel review (MODEL-711)

Moved here from §11 of the draft terms; items marked *interim* now have
owner-adopted interim language in Terms v1.8 or Privacy v1.15 pending formal
counsel review:

- governing law, jurisdiction and venue (*interim*: Terms v1.8 §11 adopts Rhode
  Island law and Providence County / D.R.I. venue with a consumer saving clause,
  pending counsel review);
- limitation of liability, and any cap (still omitted from Terms v1.8 beyond
  §9's MIT software disclaimer);
- indemnity (still omitted from Terms v1.8);
- dispute resolution, and whether arbitration or a class-action waiver is wanted
  (*interim*: Terms v1.8 §11 adds a 30-day informal notice step and small-claims
  carve-out; arbitration and class-action waiver remain deferred);
- consumer-protection, distance-selling and cooling-off rules in the places
  paying callers will actually be, and whether the refund position in §6 clears
  the strictest of them;
- sales tax and VAT registration and collection (see the Stripe Tax note in
  `docs/billing.md`);
- the data-protection basis and any controller/processor terms (*interim*:
  Privacy v1.15 adds a GDPR Art. 6 lawful-basis table, processing location, full
  rights list and CalOPPA Do Not Track statement, pending counsel confirmation);
- whether §4 should be a contractual undertaking that survives a change of
  control, which is the only version of "permanently" a buyer cannot quietly
  drop.

Added at adoption, updated in Terms v1.8 for the same review:

- §6.6 now defines "unused prepaid balance" prospectively (from 2026-12-16) as
  unexpired credit-pack and x402 balances refunded pro rata, excluding active
  monthly allowances and expired packs (365-day expiry). Counsel should confirm
  how expiring credits interact with applicable state law.
- Cancellation is via a prominent pre-filled email link to sales@modelspec.dev
  at `/pricing#cancel` and on the claim page, taking effect at the end of the
  paid period (`cancel_at_period_end`); a self-serve Stripe Customer Portal
  path remains future work.
- §8 scopes CC BY-SA 4.0 to the delayed public repository image and licenses
  fresh live API/MCP outputs under the Terms of Service prospectively from
  2026-12-16; counsel should review enforceability and prior outputs.

## How they are published

`pipeline/legal.py` renders each file through the site's own Markdown renderer
and shell into the modelspec.dev tree during `pipeline/build.py`. `DRAFT` is
`False`: the pages are served `index, follow` and are listed in `sitemap.xml`.
Setting it back to `True` would publish them `noindex, nofollow`, out of the
sitemap and under a banner saying they bind nobody. A future revision is
drafted on a branch and adopted by merging it with a new version and effective
date, not by flipping the flag.

The pages are linked from the footer of the landing page
(`site/holding/index.html`) and of every generated page (`pipeline/render.py`
`shell`), from the pricing page, from the agent skill (`pipeline/agent_ready.py`), and from the API reference
(`docs/api.md`). `tests/test_legal.py` checks the adopted state.

## The machine-readable half

The neutrality commitment is not only prose. It is published as data in the same
object as the ranking floors:

```
GET https://modelspec.dev/api/rank/profiles.json  →  .ranking_policy.neutrality
```

and in the `policy` block of every `POST /v1/rank` response. Both are reachable
with no key. The single source is `neutrality_commitment()` in
`api/ranking/engine.py`; the pages above and that function are held to the same
strings by `tests/test_legal.py`, so the prose cannot drift from the JSON.

## What these documents deliberately do not claim

The rule is unchanged: nothing in the terms or privacy statement may claim a
capability that is not shipped, and everything that is shipped is described as
it is. As of 2026-12-16:

- **Live and disclosed:** access enforcement (`ACCESS_ENFORCED`), Stripe
  Checkout (`BILLING_ENABLED`), x402 prepaid credit packs on Base mainnet
  (`X402_ENABLED` and `X402_MAINNET`, since Terms 1.7 / Privacy 1.14), the
  release-signal queue (`SIGNALS_ENABLED`), the decide-page visit gate
  (`VISIT_GATE_ENABLED`), structured operational request logs (`telemetry.py`),
  and Pushover sale alerts (`SALE_ALERTS_ENABLED`).
- **Not live / not built:** feedback storage (`FEEDBACK_ENABLED` is `"false"` —
  `/v1/feedback` is deployed and returns `200 not_recorded` without storing
  anything), the manual human gate (`HUMAN_GATE_ENABLED` is `"false"`),
  service-side outcome logging/upload (`OUTCOME_UPLOAD_ENABLED` not built),
  savings receipts (not built), and any uptime or support commitment. §6 of the
  terms states the rules that govern a purchase without asserting that purchase
  is or is not open today — `BILLING_ENABLED` decides that, and
  `https://modelspec.dev/pricing` says which.
