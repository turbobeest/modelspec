# Coverage targets

MODEL-215. These targets define "every model is up to date and covered". A
daily report measures each target and states every breach. Release-stage
alerts keep one issue per late release and stage. Other targets keep one
issue per target.

- **Report page:** <https://coverage.modelspec-ax6.pages.dev/> (a preview branch
  of the modelspec Pages project; no page on the site links to it, and it is
  served `noindex`)
- **JSON:** <https://coverage.modelspec-ax6.pages.dev/coverage.json>
- **Workflow:** [`.github/workflows/coverage-slo.yml`](../../.github/workflows/coverage-slo.yml),
  daily at 09:37 UTC, with the report also kept as a 14-day run artifact
- **Code:** [`scripts/slo/`](../../scripts/slo/). Thresholds live in
  [`scripts/slo/targets.yaml`](../../scripts/slo/targets.yaml).
  `tests/test_coverage_slo.py` fails if this table and that file disagree.

## Terms

- **Lineup:** the premier set in `premier/slice-1.yaml`, as the decision
  snapshot admits it: its active models and their metered offerings.
- **Tracked lab:** a lab whose own models.dev page the daily research seeder
  reads (`PROVIDER_MAP` in `scripts/seed_models_dev.py`).
- **Re-read:** the date of a fact's or row's winning verification in
  `verification/log.jsonl`. It is when ModelSpec last checked the value
  against its source, not the source's own date.
- **Live reading:** an evidence row with `date_type: evaluated`, which is a row
  read from a benchmark board. Its evidence date is the board's run or
  observation date, and a re-read does not move it, so its age is the re-read.

## Targets

| id | Target | Threshold | In force |
| --- | --- | --- | --- |
| `new-model-cards` | A model a tracked lab lists on its models.dev page has a card within 24 hours of release | 1 day grace, 30-day look-back | yes |
| `release-card-lag` | First discovery to first merged card | 1 day, rolling 28 days | yes |
| `release-price-lag` | First discovery to first verified offering price | 2 days, rolling 28 days | yes |
| `release-score-lag` | First discovery to first score row | 2 days, rolling 28 days | yes |
| `release-decidable-lag` | First discovery to first decision snapshot inclusion, for premier-eligible labs | 3 days, rolling 28 days | yes |
| `lab-release-feeds` | Every lab with a lineup model is a tracked lab | none | yes |
| `lineup-domain-evidence` | Every lineup model has admitted evidence in each domain its premier clauses claim | none | yes |
| `live-reading-age` | Every live board reading on a lineup model was re-read within 30 days | 30 days | yes |
| `thin-evidence` | Every lineup model has admitted evidence on at least two benchmarks | 2 benchmarks (`MIN_BENCHMARK_COUNT`) | yes |
| `unclassified-evidence` | No evidence row is kept out of the snapshot for want of a `measured_by` | none | yes |
| `lineup-facts-verified` | Every fact stated on a lineup model or offering is verified, and no guaranteed facet is missing | none | yes |
| `offering-price-age` | Every lineup offering's prices were re-read within 7 days | 7 days | yes |
| `plan-age` | Every subscription plan was re-read within 7 days, and its facts are verified | 7 days | yes |
| `premier-speed-age` | Every lineup offering has a ModelSpec speed measurement that ended within 14 days | 14 days | no: in force when the MODEL-230 pilot and baseline have run |
| `workflow-health` | The latest completed run on main of each scheduled workflow, here and in modelspec-data, succeeded, and is not overdue | 1.5 × its cron cadence | yes |
| `refresh-pr-merged` | The newest PR on each scheduled refresh branch merged within 3 days of opening | 3 days | yes |
| `determinations-freshness` | Production policy determinations bundle was generated within 30 days | 30 days | yes |

### How each target is measured

- **`new-model-cards`.** The report reads models.dev once. For each tracked
  page, a listing released between 30 days and 1 day ago is held when the
  seeder would skip it, a card with the same file slug exists under any lab,
  or a card shares its name and release day or its Hugging Face repo. Any
  other listing is a breach. A listing still waiting in an unmerged
  daily-research PR is a breach too: the target is a card on main.
- **`lab-release-feeds`.** A lab is covered when it is tracked and models.dev
  still has its page. The Grok Bot release signals (MODEL-113) are not counted
  as a feed, because they name no lab list and are switched off.
- **`lineup-domain-evidence`.** Premier domains map to registry domains in
  `domain_map` in `targets.yaml`. Evidence in any mapped domain satisfies the
  claim. The evidence must be admitted: verified, sourced and not excluded.
- **`unclassified-evidence`.** Snapshot admission keeps out any evidence row
  with no `measured_by`, under the reason `unclassified` (MODEL-239). Who
  measured a row is never inferred, and the decision contract requires it. The
  target counts those rows over the whole catalogue, not only the lineup, and
  one finding names each model that has any. The fix is on the card.
- **`lineup-facts-verified`.** A fact stated as `unknown` is honest and is not a
  breach. Any other fact the snapshot keeps out is a breach, with the
  compiler's reason (for example `quarantined (mismatch)`), and so is a
  guaranteed facet with no fact at all.
- **`offering-price-age`, `plan-age`.** One finding per offering or plan names
  how many of its facts are overdue and the oldest re-read date.
- **`workflow-health`.** Every workflow with a `schedule:` trigger in
  `turbobeest/modelspec` and `turbobeest/modelspec-data` (MODEL-421). The list
  and each cadence come from the cron lines in the workflow files, so a new
  scheduled job is watched the day it lands; nobody keeps a list. The cadence
  is the longest gap between consecutive firings: 168 hours for a weekly job,
  6 for `41 */6 * * *`. One REST call per workflow reads its ten newest runs on
  main. It is red, with the run's URL, when:
  - its newest completed run concluded anything but `success`, `skipped` or
    `neutral`. A cancelled or timed-out run is red, never skipped over;
  - or its newest run of any kind started more than 1.5 times its cadence ago
    (`stale_factor`), or it has no run on main at all.

  A `skipped` run is a job switched off by its own `if:`, which is a
  production switch, not a failure. `deploy-sites.yml` has no schedule but is
  watched under `unscheduled`, where only a red run counts.

  A workflow that is switched off is never red or overdue (MODEL-574). One
  REST call per repository (`actions/workflows`) reads each workflow's
  `state`; one whose state is not `active`, such as `disabled_manually`, is
  left out of the check, its runs are not read, and `python -m scripts.slo
  workflows` lists it as `disabled`. A private repository's disabled workflows
  appear only as a count. If the states cannot be read, the check is an error
  and every workflow is judged as enabled.

  This report, its log, its page and its issues are public, so
  `modelspec-data` never appears in them by workflow name, run URL, date or
  error text, and no raw `gh` stderr is kept for any repository. On GitHub the
  private repository is checked in a separate job, `private-health`, with
  `MODELSPEC_DATA_TOKEN` (Contents: read and Actions: read).
  It reads the private workflow files and runs through the API with no
  checkout, prints nothing, and uploads or caches nothing. It hands on only
  pass or fail, as its job result. The report job has no private access. It
  turns that word into one line: "scheduled workflow(s) red or unreadable", or
  "could not read run status" when the check was skipped or cancelled. Run
  locally with the token, the report reads the repository itself and shows
  counts only, for example "3 of 6 scheduled workflow(s) red". A missing token
  fails `private-health`, so it is never a pass.

  The detail lives in the private repository. Its own `workflow-health.yml`
  runs `python -m scripts.slo workflows --repo turbobeest/modelspec-data
  --private-detail --issue`, which names each red workflow and its run, and
  keeps one `workflow-health` issue there. That issue closes when everything is
  green. `--private-detail` is refused in any other repository's run.
  `python -m scripts.slo workflows` without it prints the public view and exits
  1 when anything is red.
- **`refresh-pr-merged`.** A refresh re-reads boards on a branch and resets
  `live-reading-age` only when its PR merges, because the report reads main.
  For each branch under `branches` in `targets.yaml` (today only
  `data/weekly-leaderboard-refresh`), one REST call reads its five newest PRs.
  The newest is a breach when it has not merged more than 3 days
  (`max_open_days`) after it opened, whether it is still open or was closed
  unmerged. A branch with no PR yet has nothing unmerged. A verified,
  score-only refresh auto-merges the day it opens, so only a blocked one waits:
  for example a quarantined row, a failed accuracy gate, or the recall ratchet
  that blocked #337. Three days gives a blocked refresh one working day before
  the alert, and the alert plus its 24-hour escalation still land before the
  next weekly run replaces the PR.
- **`determinations-freshness`.** One unauthenticated GET reads the public
  `/v1/health` endpoint on `api.modelspec.dev` and inspects its
  `determinations` object (`bound`, `loaded`, `state`, `generated_on`).
  Unreachable, non-200, or malformed responses are an `error`. When the bundle
  is not bound and loaded (`state != "loaded"`), `generated_on` is missing or
  not a strict `YYYY-MM-DD` date, `generated_on` is more than 1 day in the
  future (allowing a 1-day UTC boundary), or its age exceeds 30 days
  (`max_age_days`), the target is in breach (MODEL-676).

## Release-stage coverage

MODEL-450 adds four clocks. Each starts at the earliest retained release-watch
or signal observation matched to that release. Without a matching artifact,
the card's release date, at midnight UTC, is the fallback. The detailed table
states which clock source was used. Discoveries use the release pipeline's
`resolve_signal` against the selected revision's model cards and
`scripts/models_dev_known_identities.yaml`, including its provider-directory
matching and model-slug rules. The reader copies those files into a temporary
catalogue and removes it after resolution; working-tree changes cannot affect
the result. Artifacts may also supply an explicit catalogue `model_id`.

Ambiguous providers or model aliases remain separate unresolved discoveries,
identified by a stable `unresolved/` digest of the supplied provider and name.
Their private rows have `identity_state: unknown` and unknown stages, including
decidable because eligibility is unresolved. They increment unknown counts but
do not add history errors, contribute lags, or change other releases' clocks.

The history reader accepts a complete checkout and a ref on main's
first-parent history. A change on an unmerged branch does not stop a clock.
It observes these milestones:

- Card: the first main commit containing the card.
- Price: the first main commit containing an offering price with a counting,
  independent verification of that exact fact and value. A source date or an
  unverified price does not stop this clock.
- Score: the first main commit containing a non-null benchmark evidence score
  row. Legacy flat scores do not count. This stage measures row arrival;
  snapshot admission remains a separate stage.
- Decidable: the first retained snapshot observation whose `content.lineup`
  contains the model or its offering. Premier selection is not snapshot
  inclusion. Labs qualify when their current premier entry has a clause-1
  model, including newer releases from those labs that have not joined the
  lineup yet.

The root commit of a data import cannot establish the original merge time.
Stages already present there are unknown. Missing or stale snapshot history
also means unknown, never a successful decidable target. Cards with no usable
release date or matching discovery timestamp are counted as input errors.
The reader does not fetch source pages, contact vendors, or rebuild historical
snapshots as a substitute for observations.

Each target uses a rolling 28-day discovery window ending at the report time.
The detailed report shows p50 and p90 in fractional days, with linear
interpolation between ordered observations. Completed lags remain fixed;
pending work contributes its elapsed age as a lower bound. Pending snapshot
absence must have been observed that UTC day and uses the observation time.
Unknown times do not enter percentiles. Missing milestone history makes the
affected target an error, including when other releases were measured.
An unresolved identity alone does not change other releases' stage results;
a target with nothing measured still cannot be met. Exactly 1, 2, or 3
days meets the corresponding limit. A later completion remains a historical
breach until that release leaves the window. A stage already complete when
discovery occurs has zero lag.

The epic's four consecutive weeks of p90 time-to-decidable at most 3 days
requires four weeks of complete observations. A single report, empty cohort,
or report with unknown times cannot establish that result.

### Private detail and public counts

Run against the private data checkout locally, or inside modelspec-data's own
job. `releases` defaults to counts only in JSON, Markdown, HTML and stdout.
`--private-detail` adds release names, first timestamps, percentiles and the
per-release table. It refuses to run in another repository's Actions context.
Keep that output in the private repository, alongside workflow-health detail.

```bash
python -m scripts.slo releases --data-dir /path/to/modelspec-data --ref origin/main \
  --discovery /path/to/watch.json --snapshot /path/to/observed-snapshot.json \
  --private-detail --out /private/path/release-detail
python -m scripts.slo alert --report /private/path/release-detail/coverage.json
```

Both artifact flags are repeatable file paths. A watcher file has an
`observed_at` timestamp and `discoveries`; a signal export has `signals` with
`first_seen_at`, `received_at`, or `timestamp`. Snapshot observation files have
`content.lineup.candidates` and a timezone-bearing `observed_at`, `built_at`, or
`generated_at`. These are retained observations, not new source copies.

The alert command routes a detailed release report to modelspec-data, including
when `--apply` is supplied. Each late release/stage has its own marker and
issue. Repeated runs edit that issue, and the existing 24-hour escalation
applies. An unreadable stage preserves existing release issues and opens a
stage-level measurement-error issue. A measured stage closes issues for
releases no longer in breach, including those outside the rolling window.
Public counts never open named release issues.

Use `--counts-out /path/to/counts/coverage.json` with the private command to
write public counts from the same history and report time. The full report accepts it with
`report --release-report /path/to/counts/coverage.json --out /tmp/coverage`.
The importer copies only validated numeric counts for the four stages and
requires the current UTC day. It discards input titles, names, errors and
timings. Without release inputs, the full report marks these targets
unmeasured.

The private `release-coverage.yml` workflow runs daily at 09:07 UTC, before the
public report at 09:37. It checks out complete data history on main and the
public engine at `.engine-pin`, after verifying that pin belongs to public
main. It writes private detail and counts together, uploads only the counts
file as `release-coverage-counts`, and then applies the private breach issues.
An issue-writing failure does not discard the measurement. The workflow needs
`contents: read` and `issues: write`; `.engine-pin` must include public PR #970.
MODEL-446/data#127 owns that pin update.

The public workflow's separate `release-counts` job has the read token and
fetches the dedicated artifact from the latest main run of that private
workflow. It accepts scheduled and manually dispatched runs. It reads the ZIP
in memory, accepts only `coverage.json`, and validates the date and every
count. Artifact download requires Actions read permission, already used by
the private-health token. The storage redirect receives no GitHub token.
See [GitHub's artifact API](https://docs.github.com/en/rest/actions/artifacts).

Only the current report date, fixed stage names, a `counts_only` flag, and six
integer counts per stage cross the job boundary. Each count is between zero
and 1,000,000. The reader caps JSON at 16 KiB, the ZIP at 64 KiB and API
responses at 128 KiB. The privacy guard allows only the exact audited CLI
writer for this job output; arbitrary private outputs remain forbidden.
Private responses, metadata, errors and names never enter public logs,
artifacts, summaries or caches.

The report job receives `PRIVATE_RELEASE_COUNTS` without the private token.
`release-counts --from-env --out release-counts.json` validates it again before
`report --release-report release-counts.json` renders the public files. A missing
token, failed producer, absent artifact, old date, malformed input or failed
handoff becomes fixed error counts for all four stages. It never reuses an
older successful run. Missing historical discoveries or snapshots remain
unknown; the daily workflow does not invent observations to fill those gaps.

### Offline alert proof and historical audit

This dry run reads local history and a local empty issue list. It makes no
GitHub requests or writes:

```bash
python -m scripts.slo releases --data-dir /path/to/modelspec-data \
  --private-detail --stage-breach release-price-lag --out /private/path/staged
printf '[]\n' > /private/path/issues.json
python -m scripts.slo alert --report /private/path/staged/coverage.json \
  --issues-json /private/path/issues.json --only release-price-lag
```

`--issues-json` cannot be combined with `--apply`. Synthetic findings name
`staged-breach` and say that they are not real. For an audit of the latest ten
releases, use `releases --last 10 --window-days 3650`. That explicit wider
window is an audit override; production targets remain at 28 days. Publish
the default counts-only output, and retain no private clone after the audit.

## Statuses

Each target is `met`, `breach`, `error` or `not_in_force`.

- `error` means the target could not be measured: an input could not be read,
  or the check measured nothing. A check that saw nothing never reports `met`.
- `not_in_force` targets are measured and shown, but never open an issue and
  never count as met.
- The report is `met` only when every in-force target is `met`.

## Alerts

`python -m scripts.slo alert --apply` keeps one open issue, labelled
`coverage-slo`, per target in `breach` or `error`:

- A new breach opens an issue. Later runs edit its body in place, only when the
  findings change. An edit sends no notification.
- A breach older than 24 hours gets one comment that mentions the `notify`
  handles in `targets.yaml`. That mention is the notification path.
- When the target is met again, a run comments and closes the issue.
- A marker comment in the issue body records the target, when the breach
  began, and whether it was escalated. Duplicate issues for one target are
  closed.

## Running it

```bash
PYTHONPATH=$PWD python -m scripts.slo report --out /tmp/coverage
PYTHONPATH=$PWD python -m scripts.slo alert --report /tmp/coverage/coverage.json
```

`alert` without `--apply` prints the issue changes and makes none. To prove the
alert path without a real breach, add `--stage-breach <target>` to `report`,
then run `alert --apply --only <target>`. Add `--now` with a time more than 24
hours after the first run to prove the escalation comment. A report run
without the staged breach closes the issue. The workflow's `stage_breach`
input does the first step on GitHub.

## The audit (2026-09-29)

The first report was compared with the existing workflows. These gaps were
reported to the orchestrator for tickets:

1. **Release feeds:** eight lineup labs are not tracked: bytedance, jcorners,
   kingsoft, microsoft, querit, tencent, typesafe and zhipu. Carded labs with
   no feed include nvidia, ibm, allen-ai, tii, baai and stability.
2. **Grok Bot signals are off.** `release-signals.yml` skips every hourly run
   because `SIGNALS_ENABLED` is not `true`.
3. **Nothing re-reads prices or plans on a schedule.** Offering prices were
   last verified between 2026-09-25 and 2026-09-28, by one-off collection
   tickets. `offering-price-age` breaches on 2026-10-03 unless a scheduled
   re-read exists by then.
4. **One lineup board has no scheduled re-read.** `leaderboard-refresh.yml`
   re-reads and re-verifies the registered boards weekly, through a PR. It
   has no reader for finbenchmark.ai (`finance_benchmark_v2`), which eight
   lineup models cite, so those readings breach `live-reading-age` from
   2026-10-29. A refresh PR left unmerged also stops the clock resetting,
   because the report reads main. MODEL-232 added the reader and the
   `refresh-pr-merged` target.
5. **`accuracy-nightly.yml` has failed every night from 2026-09-26 to
   2026-09-29.**
6. **Evidence gaps on the lineup:** 19 lineup models have admitted evidence on
   fewer than two benchmarks, and two claim reasoning-and-maths with no
   admitted evidence there.
7. **Subscription plan facts are quarantined:** 13 facts on 11 plans have a
   mismatched verification.
8. **The seeder's coverage stops at models.dev.** A lab not on models.dev
   cannot be tracked by the current feed at all.

### Price re-read age guard

The private weekly `scripts/price_reread.py` job uses N = 7 days, matching
`offering-price-age` and `decision.sources.DEFAULT_INTERVALS`. It attempts
**every** eligible sourced offering price and plan on each run, including
values previously verified by an LLM. There is no recent-value filter that
could omit an older source. Successful reads refresh the dated verification;
changed values require human review of the data PR.

The report records `max_read_age_days: 7` and lists facts whose last usable verification of the current value
is older than seven days or missing in `overdue`. An overdue fact that cannot
enter the read queue also appears in `alerts`, including missing claims,
quarantined values, and pages requiring rendering. It cannot silently remain
outside the job. These reads run in the private writer workflow. Public tests
replay local fixtures and make no network requests.
