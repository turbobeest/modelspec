# Grok Bot release signals

Grok Bot reports a possible model release to ModelSpec. The report starts the
research pipeline. It does not supply a fact or a piece of evidence for a card.

Grok Bot is not the only sender. The release watcher (MODEL-216,
[`release-watch.md`](release-watch.md)) reads the labs' own model pages,
Hugging Face org feeds and OpenRouter's public model list, and files what is
new into the same queue as `release-discovery` v1. Everything below applies
to both.

The Worker accepts the report, stores it in the existing `ACCESS` Workers KV
namespace, and returns `202`. An hourly GitHub Action drains every pending
signal and due re-check through isolated jobs, with at most four running at
once. Each job resolves one identity, gathers sources, and opens a pull
request. Grok Bot has no GitHub credential.

## Release signal contract

`POST https://api.modelspec.dev/v1/signals` accepts the JSON contract in
[`schemas/release-signal-v1.schema.json`](../schemas/release-signal-v1.schema.json).
The schema file is version 1. The object has exactly six fields:

```json
{
  "model_name": "Grok 5 Mini",
  "provider": "xAI",
  "first_seen_url": "https://x.com/xai/status/1234567890123456789",
  "timestamp": "2026-09-26T13:14:15Z",
  "confidence": 0.97,
  "signal_id": "grok-20260926-1234567890123456789"
}
```

`confidence` measures Grok Bot's confidence that the post announces a model
release with the stated name and lab. It does not measure the model, its
claims, or the truth of any fact in the post.

The endpoint rejects extra fields, non-X `first_seen_url` values, timestamps
outside the 24-hour intake window, and confidence values outside 0 through 1.
It stores each `signal_id` once. Reposting the same payload within the intake
window is an idempotent success, including after acknowledgement. Reusing an
ID for another payload returns `409`.

The request carries this header:

```text
X-ModelSpec-Signature: sha256=<lowercase hex HMAC-SHA256>
```

Compute the HMAC over the exact UTF-8 request body. Do not parse and re-encode
the JSON between signing and sending it.

## Configure Grok Bot

Use this prompt as the bot's fixed instruction:

```text
Watch only the official X accounts of AI labs and model providers in the
configured account list. Report a post only when the account states that a
named model is released, available, or entering a named preview. Do not report
rumors, replies, benchmark claims without a release, model updates without a
new identity, or posts from third parties.

For a report, copy the model name and lab name stated in the post. Do not infer
architecture, context, price, licence, benchmark evidence, availability, or
another card value. Set first_seen_url to the X post. Set confidence to your
confidence that the post is a release announcement for that exact name and
lab. Create a stable signal_id from the X post ID. Send only the six fields in
the ModelSpec release-signal v1 schema.
```

The configured account list is `registry/grok-bot-accounts.yaml` (MODEL-697).
It names each catalogue lab's own X accounts and, for each, the page the lab
publishes that links it. That page must be on one of the lab's own domains, or
under its own GitHub or Hugging Face organisation, as `LAB_SITES` in
`release_signals/watchlist.py` lists them. `release_signals/watchlist.py` refuses a list that
names a reporter, leaker, aggregator, leaderboard, platform, product bot,
person or excluded publisher, or a lab the release watcher does not name, and
`tests/test_grok_bot_watchlist.py` runs that check on every pull request.
`python -m release_signals.watchlist verify` reads every lab page again and
reports an account a page no longer links. Copy the handles into Grok Bot's
account list when the registry's `revision` changes.

Each queued signal gets a lane. A post from a listed account that names that
account's own lab is the `fast` lane; any other post, and every release watcher
discovery, is the `standard` lane. The watcher report and the processor result
carry the lane under `dispatch`, with the registry's handle and lab and never
the post URL, and so does the result of a signal attached to an open card pull
request. The release-signal workflow names each pending signal's lane with the
same `dispatch`, on the verified engine, before it builds the work matrix
(`scripts/release_signal_lanes.py`). Fast-lane signals take their matrix slots
before standard ones: a post from an unlisted account, a listed account naming
another lab, and a release watcher discovery all wait in the standard lane,
which keeps one slot while it has work. The lane routes work only: it decides
no fact, and the post is still a trigger, not evidence (A6). The Worker also refuses an acknowledgement
whose `pr_url` is an X URL.

Run the watch every 10 minutes. Keep Grok Bot's existing budget. Give the bot
only these two secrets:

- the endpoint URL, `https://api.modelspec.dev/v1/signals`;
- the HMAC write secret.

Do not give Grok Bot `GITHUB_TOKEN`, `RESEARCH_PR_TOKEN`, a Cloudflare API
token, or the signal read key.

## What the pipeline does

The pipeline treats `first_seen_url` as discovery input. It never writes that
URL to `models/**`, `offerings/**`, `registry/sources.yaml`, or an evidence
row.

The pipeline performs these steps:

1. It checks exact card aliases, explicit models.dev identities, the supplier
   rule in `schema/suppliers.py`, and the attribution rules in
   `scripts/attribution.py`. More than one exact match is `uncertain`; the
   workflow opens a `new-model` issue and writes no card.
2. It reads models.dev to confirm the listing identity and locate primary
   provider source URLs. It does not copy facts or prices from models.dev. It
   fetches provider pages, API documentation, and a Hugging Face repository
   when the listing names one. Prices stay empty on new cards and unchanged on
   existing cards until a provider source supplies them. Plain HTTP runs first;
   Firecrawl is a capped fallback (below).
3. It rejects every excluded source named by `decision.excluded` and
   `tests/test_removed_sources.py` before fetching it. X and Twitter URLs are
   signal-only and are also rejected. The pipeline checks both the requested
   URL and the final URL after redirects. Arena evidence comes only from
   `lmarena-ai/leaderboard-dataset` at its pinned revision.
4. It drafts through `schema.card.ModelCard` and validates the round trip. New
   benchmark values can appear only as `benchmarks.evidence` rows. Missing
   facts stay empty.
5. It runs `modelspec verify`, the MODEL-111 accuracy profile, and the
   MODEL-160 recall report. The pull request runs the same required checks.
6. It classifies the diff. A new card or any identity or licence change gets
   the `new-model` label and stays a draft for a person to merge. A diff that
   passes MODEL-124's score-only guard gets an audit artifact and may enable
   auto-merge after its checks pass.
7. After the workflow acknowledges a signal, the Worker schedules re-checks
   for 1, 7, and 30 days after the first pull request. Every queued signal and
   every due re-check gets its own branch and job, so neither can starve the
   other.

### Finder and gate (MODEL-698)

The pipeline reads every page through a `Finder` and writes only through the
gate. The Finder reads plain HTTP first. It falls back to Firecrawl only when a
plain read fails, or returns a JavaScript shell (an HTML page with less visible
text than `decision.cited_change.MIN_SILENT_TEXT`), and only when all of these
hold, checked in code in this order:

- the run gave a cap: `FirecrawlBudget` defaults to 0, and
  `scripts/process_release_signals.py --firecrawl-cap` defaults to 0;
- the page is an allowed source on https, and a JSON or API URL is never sent;
- the private terms register (`MODELSPEC_DATA_DIR`) classes the host (S8); with
  no register, or one that cannot be read, nothing is rendered;
- the cap leaves a credit, `FIRECRAWL_API_KEY` is set, and the shared team
  balance is at or above `decision.firecrawl`'s floor just before the scrape.

The first failed check after the host check stops the budget for the rest of
the run, and the plain outcome stands: the page as read, or its error, which
leaves the signal unresolved instead of guessing. One run can spend at most 20
credits here, and `decision.firecrawl` holds a run to 12. A page rendered once
is not paid for again in the same run. The release-signal workflow passes no
cap today, so it spends nothing; turning it on is a separate decision.

Excluded publishers and X are refused before any read, and a rendered page that
passes through one is refused too. Every hop of a rendered page's redirect chain
must be a host the terms register classes, or the rendered page is not used.
When the Finder keeps a copy it passes the whole redirect chain to `CopyStore`,
which keeps only a citation when any hop is a cite-only host (S7). The draft
keeps no page text.

The gate admits a lab's day-0 benchmark claim only through
`admit_day0_scores`. The claim's source must be an allowed page on the lab's
own host that the Finder read in this run, and the benchmark must not be
excluded. The page must give the benchmark that score and no other. A score
counts for a benchmark only when it is the nearest number before or after the
benchmark's name, in the same sentence of the same line (a table row's cells
share a line) and within 80 characters. Shot counts, `pass@k` and the model's
own name are not scores. An admitted claim
becomes a `benchmarks.evidence` row with `source_kind: provider_self_report`,
`date_type: published`, and a `limitations` note that marks it provisional
until the +1, +7 and +30 day re-checks. The card is validated through
`schema.card.ModelCard`. Each refused claim is reported with its reason.

## Turn on the endpoint

Jamie owns these go-live steps. Do not complete them from an automated worker:

1. Generate two independent random secrets of at least 32 bytes. Use one as
   the Grok Bot HMAC write secret and one as the repository read key.
2. From `api/worker/`, run `wrangler secret put SIGNALS_HMAC_SECRET` and enter
   the write secret. Then run `wrangler secret put SIGNALS_READ_KEY` and enter
   the read key. The commands send values to Cloudflare; the values never enter
   git or shell history.
3. Add the read key as the GitHub Actions secret
   `MODELSPEC_SIGNALS_READ_KEY`. Confirm that `RESEARCH_PR_TOKEN` is present.
4. Set the GitHub Actions repository variable `SIGNALS_ENABLED` to `true`.
   Until this variable is set, the hourly workflow is skipped.
5. Change `SIGNALS_ENABLED` in `api/worker/wrangler.jsonc` from `"false"` to
   `"true"`, merge the change, and let `.github/workflows/rank-api.yml` deploy
   it. Do not hand-deploy the Worker.
6. Send one signed test signal. Confirm a `202` response, an hourly workflow
   run, and a draft pull request with the `new-model` label.
7. Put the endpoint, the write secret, the prompt above, and the 10-minute
   schedule into Grok Bot.

To stop intake, set the Worker flag to `"false"`. The endpoint then returns
`404`. Stored signals remain in KV. To stop processing without changing
intake, set the GitHub repository variable `SIGNALS_ENABLED` to `false`.

## Repository read endpoints

The hourly workflow uses two endpoints that require
`Authorization: Bearer <MODELSPEC_SIGNALS_READ_KEY>`:

- `GET /v1/signals/pending` returns pending signals and due re-checks.
- `POST /v1/signals/ack` records each pull request or issue URL, removes that
  pending item, and schedules its three re-checks. When a re-check reports a
  pull request, the signal's remaining re-checks move onto it, so a later
  re-check updates that pull request instead of drafting the model again
  (MODEL-475). A re-check that reports no pull request keeps the stored URL.
  The rows move before the acknowledged one is removed, and a retried
  acknowledgement of a completed re-check is a no-op success. Its done
  marker expires 45 days after the signal's day-30 re-check. The queue never
  serves a completed re-check, and drops any copy of one it finds.

These endpoints are for the repository workflow. Grok Bot cannot read or
acknowledge the queue.
