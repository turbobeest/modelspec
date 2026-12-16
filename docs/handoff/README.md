# Standing rules for evidence and card work

Read this before writing a card, a benchmark page, or evidence. Entry:
[`AGENTS.md`](../../AGENTS.md). Worktrees: [`worktrees.md`](worktrees.md).
Architecture map: [`architecture-map.md`](architecture-map.md).

## The rules

Learned expensively during 2026-09-09/10.

1. **Absence is data.** A null is honest; a plausible value is a lie that
   survives review. Cards left `active_parameters`, `commercial_use` and
   `attention_type` null with stated reasons rather than guessing, and that is
   the bar.
2. **A wrong answer is worse than no answer.** `total_parameters` parsed from
   filenames produced **1,589 published "it fits" answers for hardware that
   cannot hold the weights**. A null is skipped by the fit layer; a wrong number
   is served. Hub `safetensors.total` only; never filenames.
3. *Moved to [`AGENTS.md`](../../AGENTS.md):* put limits in code. A Firecrawl
   budget given in two prompts was burned 920 of 1,000; the guard now lives in
   `scripts/benchmarks/fetch.py`.
4. *Moved to `AGENTS.md`:* verify by running, not by reading a ticket.
5. *Moved to `AGENTS.md`:* check exit codes directly, not through a pipe.
6. **Record the exact variant.** Terminal-Bench 2.1 is not `terminal_bench`.
   SWE-bench Pro is not `swe_bench_verified`. MMLU-Pro is not MMLU.
7. **A provider's table of a competitor's score is not primary evidence** for
   that competitor. Claude Mythos 5 has no benchmark evidence for this reason,
   and that is correct.
8. **Evidence dating.** A static result needs a stated day; a retrieval time is
   not a publication date. A *live leaderboard* row is dated by the observation
   (`date_type: evaluated`) — see `BENCHMARK_WRITE_RULE` in
   `scripts/build_manifest.py`.
9. **Inapplicable is not unknown** (MODEL-97). Which fields a class cannot
   answer is derived from `model_type` in `schema/applicability.py` and
   published as an `applicability` block; it is never written on a card.
   Architecture fields are never inapplicable: undisclosed is unknown.
10. **Excluded sources stay excluded.** `decision/excluded.py` lists them and
    the data-trust checks refuse them; never cite one, even second-hand.

11. **Provider-wide SOC 2 statements** (MODEL-341, Jamie 2026-10-08). A
    provider-wide SOC 2 Type 2 statement, such as Microsoft's for Azure, counts
    for an offering only when the cited page names the provider's platform
    that serves the offering (for Azure AI Foundry models: "Azure") and states
    Type 2 (or Type II). The page need not name the specific service; the YAML
    scope comment carries that. Record
    `offering.attestation.soc2` as `value: type_2`, `state: known` for each
    such offering of that provider, for example azure-ai-foundry `gpt-6-astra`
    and `gpt-5-4`. There is no `provider_wide` enum value and no contract bump.
    Where the provider gates the statement by a per-service scope list, add a
    YAML comment on the record that names the list and its URL, so a reader
    can check that the service is in scope. If the page does not cover the
    platform, leave the fact `not_disclosed`; if the scope list excludes the
    service, record `none`/`known`. The audit reader (`decision/verify.py`,
    `GovernanceProseExtractor`) matches the phrase "SOC 2 Type 2" (or "Type
    II") and does not check service scope, so it agrees with the `type_2`
    record; `test_governance_prose_reader_handles_provider_wide_statements`
    covers the reader and `test_soc2_type_2_phrase_matches_registered_enum` the
    comparison. The scope comment is the human check.

12. **Weights openness of a hosted-only model** (MODEL-490, decided by the
    owner, 2026-11-14). `model.weights_openness` is `closed_weights` as a
    lab-level fact when the lab's terms license only a hosted service and no
    registered page of the model offers weights. Required evidence: the section
    of the lab's terms that licenses a hosted service, and each of the model's
    registered pages, read and found to offer no weights. Cite those pages. It
    does not allow a guess for a lab whose terms were not read. It applies only
    to a lab whose terms license only a hosted service: for a lab that publishes
    weights for any model, this rule does not apply, and such a model needs its
    own evidence under the existing reading rule. A page not read is not an
    absence: leave the fact as it is.

    The facet's definition says this in its own words, as version 2 (MODEL-491,
    2026-11-27, with the owner's ruling of 2026-11-25 for a lab that also
    publishes weights). `definition_version` is set in `registry/facets.yaml`,
    and `tests/test_weights_definition.py` pins the text. The rule-15 readers'
    prompt is built from the current text. Each attempt keeps the hash of the
    prompt it was read under, so an attempt read under version 1 stays evidence
    for its own epoch. A new version opens no epoch: a disagreement logged under
    version 1 still blocks that epoch. A clearing epoch is named by its verdict
    alone, so a read there under version 2 is allowed.

    `model.context_window` moved to version 2 on 2026-11-27 (MODEL-491; the
    orchestrator's convention of 2026-11-25) and version 3 on 2026-12-18
    (MODEL-646 phase 7, opening its `tokens@1` proof epoch without rewording
    version 2): the context window the lab states for the model, and, when the
    lab states separate input and output token limits, the input token limit,
    never their sum. Version 1 read "input and output together".
    `tests/test_context_window_definition.py` pins the text. Unlike
    weights_openness, each of these versions opens a fresh epoch (E6):
    `epoch_versions: [{version: 2, since: 2026-11-27}, {version: 3, since: 2026-12-18}]`
    in `registry/facets.yaml` names a plain record's first epoch `def2` from
    2026-11-27 and `def3` from 2026-12-18 (`cited_reader.epoch_root(facet, at)`,
    the one helper the gate, the build and the writers use).
    `model.max_output_tokens` likewise moves to version 2 with
    `epoch_versions: [{version: 2, since: 2026-12-18}]` (MODEL-646 phase 7),
    naming its plain record's first epoch `def2` from 2026-12-18 (UTC) to open
    its `tokens@1` proof epoch. The five yes/no feature facets
    (`feature.tool_calling`, `feature.structured_output`,
    `feature.effort_controls`, `feature.batch` and `feature.streaming`)
    likewise move to version 2 with
    `epoch_versions: [{version: 2, since: 2026-12-19}]` (MODEL-646 phase 7),
    naming each plain record's first epoch `def2` from 2026-12-19 (UTC) to open
    its `yes_no@1` proof epoch. `model.release_date` likewise moves to version
    2 with `epoch_versions: [{version: 2, since: 2026-12-20}]` (MODEL-646 phase
    7), naming its plain record's first epoch `def2` from 2026-12-20 (UTC) to
    open its `date@1` proof epoch. `model.input_modalities` and
    `model.output_modalities` likewise move to version 2 with
    `epoch_versions: [{version: 2, since: 2026-12-21}]` (MODEL-646 phase 7),
    naming each plain record's first epoch `def2` from 2026-12-21 (UTC) to open
    its `set@1` proof epoch (all 10 proof facets open; 0 pending). Everything is
    judged by the version in force on
    the day it was made: a verdict by its date, a ruling by its `ruled_at` (a
    ruling is filed and read in its split's epoch), a clearing or
    reconfirmation by its agreement's time. So a record still in its first
    epoch is read under the active version, splits logged under an earlier
    version stay in that version's epoch (`initial` or `def2`), and an old
    clearing, ruling or reconfirmation is never re-judged against a newer
    version. A fact with a cited-change block keeps its page's epoch. The
    version comes from the pinned registry only, never from a data line.
13. **User cap when a provider's terms state none** (MODEL-490, decided by the
    owner, 2026-11-14). `licence.user_cap` is `unbounded`, as the facet
    definition says, when the provider's commercial terms were read in full and
    set no user, seat or monthly-active-user threshold. Cite the terms page.
    "Read in full" covers the provider's commercial terms themselves; documents
    the terms incorporate are read too when they are registered sources. When
    they are not registered, the fact is filed on the commercial terms alone and
    its citation says so. It does not allow `unbounded` when the terms mention a
    cap, a tier limit or "contact sales above N", or when the commercial terms
    were not read in full.

    **Operational usage limits are not a user cap** (MODEL-491, decided by the
    owner, 2026-11-25). Limits on use that an order form or the documentation
    sets, such as rate, token, throughput or messaging quotas, are not a
    licence user cap, even where the terms count end-user limits among them and
    forbid circumventing them. `unbounded` stands when the terms set no seat,
    user or monthly-active-user threshold. "A tier limit" above means
    a seat, user or monthly-active-user threshold that a tier sets, not an
    operational quota.
14. **Rules 12 and 13 on a cite-only source.** On a cite-only source the fact is
    filed as a cited fact, with the pages and the date they were read, and
    carries no machine verification: the engine returns `cited` and logs no
    record. Never write a verification record by hand. To file such a fact from a
    fresh read, use `scripts/fresh_cited_read.py` (MODEL-586): it reads the page
    in memory with the gate's fetch, checks the spans you read (a spans file:
    quotes, or absent phrases for a value read from an absence) on its visible
    text, and cites the one page with its sha256 and read time. When the plain
    fetch shows too little text (a page rendered by JavaScript), the tool renders
    the page once through the capped Firecrawl path (`decision/firecrawl.py`: its
    host allow-list, its balance floor, one credit a run), applies the same checks,
    and cites the rendered page's sha256 (MODEL-664). The checks show
    the spans are on the page; you still read what the facet's rules require.
    The value does not change, no page text or quote is written, and the queue
    gets `collected` and `checked` (`cited`). An `offering.*` fact takes the same
    path with `--subject` its offering id, and is written into its offering file
    instead of the card (MODEL-668); the tool refuses an offering that does not
    exist, a facet that is not an offering facet, and a filed value not of the
    facet's type, so such facts are not filed by hand. It also refuses an offering
    fact it cannot identify for sure (no stored id or subject, an id that is not
    `<offering id>#<facet>`, or one another offering fact carries); such a fact
    is filed by the hand route of this rule. Lifecycle facts are mostly
    cited from labs' deprecations pages, so the weekly rolling re-read
    (`scripts/evidence_reread.py`, `WATCHED_FACETS`) reads every page a
    `model.lifecycle` fact cites, keeps only the hash of its visible text
    (`reports/evidence-reread/watched-pages.json`), and lists the facts whose page
    changed for a person to re-read (MODEL-527). It changes no value.

15. **A cite-only page may change a value when two readers of different families
    agree** (MODEL-531, Jamie 2026-11-22). Rule 14 files a fact as cited and
    leaves its value as it is. A value changes on a cite-only page only through
    `decision.cited_change.cited_change`, and only when every condition holds:
    the host is cite-only (`forbids` or `cite-only` class); the page is
    first-party for the facet (a first-party kind the facet's
    `permitted_source_kinds` allows, with a registry publisher that is the
    subject's lab); two readers of distinct known model lineages (never
    `unknown`, `other`, `unrecorded` or an unlisted name) return the same
    normalised value; each reader's id, family and version are recorded; and no
    source registered for that subject and facet sits on a host that retains
    copies. The gate looks the registered sources up itself in the data
    directory (card, `registry/sources.yaml`, `registry/source-redirects.json`
    for a retaining-host source that now redirects to a cite-only host) and
    refuses when the lookup fails; a caller supplies none of it. Blindness is
    built: `decision.cited_reader` makes one prompt from the URL, the facet
    definition, the subject's name and the page bytes only, records each
    reader's prompt sha256 and an input manifest, and the gate rebuilds the
    prompt from the page bytes and refuses unless both match. The gate takes
    `Reader` objects and runs the harness itself, so no caller supplies answers,
    hashes or manifests. For the ten facts of rule 17, once their epochs open, the
    proof gate (`prove`) replaces this blindness for one step only, the found-by-one
    confirmation, where the reader that missed is shown the proved words. The gate
    fetches the page itself, in memory, redirects off, and refuses any hop to a
    retaining host. Every attempt is appended to
    `verification/cited-attempts.jsonl` (no page text), keyed by subject, facet
    and epoch across every page. Any disagreement among the counted attempts
    blocks (`prior_attempt_disagreed`), so a retry cannot shop for agreement; an
    agreement authorises only if made through the harness, and a seeded
    agreement from unproven reads authorises nothing while a seeded
    disagreement still blocks. A
    `registry/source-redirects.json` entry exempts a retaining-host source only
    if its `to` is a registered cite-only source URL and it was checked within 7
    days; the rolling re-read re-probes each entry and drops it unless the
    source still answers 3xx to that URL. The block's `previous_sources` keeps
    the sources the fact cited before, so later re-reads still see them. A failed condition
    is a named refusal and nothing is written. A disagreement leaves the fact as
    filed and flags it. The fact is served as cited, never verified: the record
    keeps the URL, read date, sha256, both readers' answers, prompt hashes and
    manifests under `derivation.cited_change`; no page text, no excerpt, no
    `Verification`. The rolling re-read (`scripts/evidence_reread.py`) flags each
    such fact whose page's visible text changed (`reread_required` hashes the
    normalised text in memory, so byte churn is no change), at most once in 7
    days per fact (`reread_due`, requests logged in
    `verification/cited-reread-requests.jsonl`); two readers then read it again
    (`reread`), and fewer than two flags the fact.

    **Benchmark board readings too (Jamie 2026-11-22).** `decision.cited_change.cited_reading`
    takes a subject, a benchmark id and the reading's settings
    (`model_id_as_evaluated`, `effort`, `harness`; exactly one evidence row must match)
    and applies every condition above unchanged, with one difference: first party is the
    board's own publisher, not the subject's lab. The source is the benchmark's registered
    `benchmark_author` page; its `publisher` must equal the benchmark page's internal
    `owner_id` (both present; a host match alone is not enough), and that registry id's
    URL host must be the source's host. The retaining-host check covers every source the
    reading's rows cite, their `checked_sources`, `derivation.cited_change.previous_sources`
    and the registered sources the benchmark page lists, as the fact gate does. Readers get a prompt built from the URL, the row's
    settings, the subject name and the page bytes, never the filed score; the attempts log
    is keyed by subject, `benchmark:<id>` and a hash of the settings. A changed score is
    served as cited (`state` `known`, `resolution` `cited`); `scripts/cited_reading.py`
    writes it through the refresh writer, with the `derivation.cited_change` block on the
    evidence row (the rolling re-read, `cited_change_rereads`, covers these rows too). A
    prior agreed attempt on another value blocks (`prior_attempt_disagreed`). The clock
    is the gate's own (UTC; `scripts/accuracy.py` now uses the UTC date too); a log entry
    with no time zone is refused (`bad_read_date`). A cost in a row's configuration is not
    read by the gate and keeps its own read day (`cost as of <date>`).

    **No longer published.** When both readers agree the board lists no row (or no score)
    for the reading, one such read only logs an attempt (`absence_pending`). A second
    read at least 24 h after a pending one returns `not_published`, and the writer sets
    `not_published_since` on the row to the day of the first absent read (the field and
    its freshness handling are in `docs/evidence/MODEL-482-not-published-since.md`). A read that finds
    the row ends the pending absences, and a later score clears the field. Readers that split
    on presence are a disagreement and block as above.

    **A quarantined reading is refused (MODEL-547).** `cited_reading` refuses with
    `quarantined`, before any read or attempt, a reading with an uncleared mismatch or
    unreachable verdict for any value. It uses the fact gate's predicate (`quarantine_verdicts`,
    the log parsed and ranked as the build does) with target kind `evidence`. A row's id changes
    with its score and date, so the reading owns its stored id and every id logged under
    `<model>#<benchmark>#` (for the subject and the card's `model_id`) that no other current row
    of the benchmark has.

    **Offering facts and `not_disclosed` (MODEL-544).** `cited_change` takes an offering
    fact too: the subject is the offering id (`<provider>/<lab>/<model>/<region>/<tier>` or
    `<provider>/subscription/<plan>`), the fact is looked up in the one offering file the
    loader allows, and first party is the offering's provider. Every other condition is
    unchanged. The readers' facet definition adds one sentence saying the subject is an
    offering (no value). `scripts/cited_offering.py` runs the gate with two subscription CLIs
    and writes the record into the offering file and its claim into the queue from one source
    reference, so the reference and the claim name the same copy (the MODEL-542 check). A
    change to `not_disclosed` needs `accept_not_disclosed` and both readers finding the page
    silent; each reader's finding (`not_stated`) is recorded. It is refused when the readers
    saw only part of the page (`page_truncated`), when the page shows too little text to prove
    silence (`page_too_short`), when the fact cites another page of a permitted kind
    (`other_source_unread`), or when an earlier attempt agreed on a value. Any disagreement
    files nothing. Without `clear_quarantine` the gate and the writer lift no quarantine.

    **A fresh agreement clears a mismatch quarantine (MODEL-552, Jamie 2026-11-25).** With
    `clear_quarantine` (`--clear-quarantine` in `scripts/cited_offering.py` and
    `scripts/cited_reading.py`), `cited_change` and `cited_reading` read a fact or reading with
    exactly one held `mismatch` in that verdict's clearing epoch, `<epoch>:clear:<verdict hash>`
    (`decision.quarantine_clearing`). The agreement clears it only when it is on a later UTC day
    than the verdict and in that later epoch (a log verdict records no page text hash, so the
    later epoch is the branch that can be shown), its two readers are distinct known families,
    and no disagreement is recorded in the clearing epoch or the subject's own epoch. The
    subject's epoch at the verdict comes from the claim the verdict's check covered; when no claim
    can be paired with that check, a fact that never left its first epoch by the end of the
    verdict's day is in it (`never_left_first`, MODEL-491: the 2026-09-25 first collection
    stamped its claims after its checks). That needs the record's latest claim by then to be for
    the log verdict's own value (a verdict binds its own value), and no rule-15, ruling, retired
    or undated claim on the target and no attempt for the subject and facet; queue checks never
    add eligibility. The same disqualifiers run first for a paired ordinary claim too
    (`first_epoch_disqualified`). A board reading still needs its pairing. The record
    then carries `clearings`: one line for the append-only
    `verification/quarantine-clearings.jsonl` naming the verdict (`target`, `verdict_sha256`,
    `verdict_date`) and the agreement (`agreement`: the hash of its exact line in
    `cited-attempts.jsonl`, with `subject`, `facet`, `epoch`). The block records
    `previous_epoch` (a rule-15 epoch the build re-derives) and `clearing_epoch`. The writers
    append the line. An agreement on the filed value clears too. The build holds every cited
    fact (with or without a block) and every cited board reading by a verdict on any value of
    its ids, unless its own value is independently `verified`; a sibling row claims an id only
    when it is admitted under it. It admits a held record only through a valid line: it names
    the winning verdict exactly, its agreement is a byte-identical log line that still meets
    every limit, and the fact or row is at its location and carries the block that agreement
    made, with that value, citing the agreement's registered source. An `unreachable` verdict,
    more than one held verdict and a fact that carries an owner's ruling stay blocked. A cleared
    fact is served exactly as a plain cited fact (no `derivation`) and no contract field widens. Card facts have no engine writer; a data PR writes the fact,
    its claim and the line (`quarantine_clearing.append`).

    **A cleared fact is re-read in the epochs after its clearing (MODEL-566).** The cleared
    verdict stays logged, but a valid line releases it: it no longer holds the fact or row in
    the epochs after the clearing epoch, in the gate and in the build alike
    (`quarantine_clearing.fact_released`, `reading_released`, reusing the line checks above).
    The cleared record sits in a re-read epoch named under its clearing epoch
    (`<clearing epoch>:reread:<text hash>`, `fact_epoch`, `reading_epoch`), never one a read
    before the clearing used; a changed page is read there by two readers, and their agreement
    opens the next re-read epoch. The latest valid clearing is followed: a later valid clearing
    of a newer verdict, based in such an epoch, releases the verdicts each earlier line names. The build
    admits a later block only when it is the one an agreement in such an epoch made
    (`later_agreements`: a complete agreed harness attempt by two distinct known families, on
    another page than the agreement that opened its epoch (its text hash, and its cited-region
    hash when both logged one), logged after it, at or after the clearing line's `cleared_at`
    and not after the build's day, in an epoch where no answer, complete or not, disagrees:
    an agreement on silence or absence and a later value do; `link_problem`). Every agreement
    that opens an epoch counts as its opener. The gate decides a re-read with the same
    functions: the chain that releases each verdict (`fact_chain`, `reading_chain`), its openers
    of the epoch (`openers`) and `link_problem` on the read it has just logged.
    Only the latest valid line of each verdict counts (by `cleared_at`, then line order). A
    verdict's epoch is derived only from the record's own agreement: never another setting's,
    and a clearing's only when a line names it. The gate re-reads a released record only on a
    page it fetched itself, and refuses (`quarantined`) a read of the page the record already
    rests on: a clearing is never re-litigated in its own epoch. The reading gate counts
    incomplete answers there too. A verdict newer than the clearing (on
    any value, `mismatch` or `unreachable`) is not the one the line names, so it holds the fact
    again; a forged or byte-mismatched line, a line for another value or subject, and an
    owner-ruled fact release nothing.

    **The owner's ruling past a disagreement (MODEL-551).** A complete `readers_disagree`
    attempt blocks its subject, facet and epoch for good. Only the owner can settle it, with
    one line of the append-only `verification/owner-rulings.jsonl` (`decision.owner_ruling`):
    `subject`, `facet`, `epoch`, `value`, `state`, `ruled_by` (one of `OWNERS`, in code:
    `jamie` alone), `ruled_at`, `ticket`, `source_ids`, `resolves` (the `attempt_id` of each
    disagreeing attempt) and `basis` (one short line, counts and field names only, no page
    text, no URL). `scripts/file_owner_ruling.py` files it, dry-run unless `--write`, and
    refuses unless a complete disagreement is logged for exactly that key in the fact's
    current epoch, the ruler is an owner, a ticket is named, the fact is not quarantined
    (lifting a quarantine is not a ruling), the value fits the facet's type, the stored id
    is the location id and no ruling exists for the key. It appends the line, files the
    matching claim (`collected`, `checked: cited`, latest for the fact) and rewrites the one
    fact from one source reference: the copy the disagreeing readers read (`snapshot_ref`,
    `retrieved_at`) and `derivation.owner_ruling`. Each file is read once and appended only
    if unchanged since. The build admits a fact that carries the block only when exactly
    one valid line for its own location, facet and epoch matches its value, state and
    sources; otherwise it is kept out as `invalid_citation`. A ruled fact is served as any
    cited fact (`verification: null`, the existing `citation`); the block never leaves the
    build, and no contract field widens. A ruling does not reopen its epoch to readers
    (`prior_attempt_disagreed` still holds); a fresh agreement in a later epoch follows the
    rule above.

    **A split the gate counts can be ruled on (MODEL-491).** One test,
    `decision.owner_ruling.split_status`, serves the fact gate, the filer and the build. The
    gate blocks (`prior_attempt_disagreed`) on every complete attempt that did not agree, and it
    fails closed on a malformed one. A ruling resolves only a well-formed split: `complete` true
    and `agreed` false as booleans; two readers with id, family and version of distinct known
    lineages, whose values differ; a page hash and a zoned read time, which pin the copy cited;
    and its writer's provenance, either a harness attempt's prompt hash and the gate's own fetch
    (`own_fetch`, required for attempts logged since the harness began recording it,
    `OWN_FETCH_SINCE`) or a line marked `seeded` with `harness` false. A ruling may also cite a registered cite-only page that the fact's claim
    before the ruling cites at a `sha256` copy with a zoned read time. The build checks such a
    page against that earlier claim and takes its pin from there, never from the ruled fact or
    the ruling's own claim. Board readings keep the harness-only test of MODEL-569.

    **A changed cited region reopens a ruled fact (MODEL-562).** The rolling re-read
    (`ruled_fact_rereads`, `decision.ruling_reread`) reads each page a ruling the build admits
    cites, with the host class read before any request and with the gate's own fetch
    (redirects off, every hop cite-only), so the sweep and the gate hash the same bytes. A
    source whose host now retains copies is counted, not read; an unclassed one is never
    requested. Two hashes are compared, never page text, both against what the disagreement
    the ruling resolves read (its lines in `verification/cited-attempts.jsonl`, nothing else):
    the visible-text hash, and the hash of the regions the source registers (its normaliser and
    locators, volatile text stripped, folded as rule 15 folds text), which the gate now logs
    with each attempt (`region_sha256`). That logged region hash is the only baseline; it is
    never read from the record file. A change outside the cited region (a banner, a date)
    changes nothing; a changed region appends one `reopen` line to
    `reports/evidence-reread/ruled-reopenings.jsonl` (ids and hashes only). A ruling whose
    resolved attempts logged no region hash has no baseline, and nothing reopens
    (`unbaselined`). The gate reads a ruled fact in `<ruled epoch>:reopen:<region
    hash>` only for a page it fetched itself with its own transport, for a ruling the build
    admits, on one of its sources, when the sweep recorded exactly that epoch; otherwise in the
    ruled epoch, where the disagreement still blocks. `reread` compares a ruled page with the
    ruled epoch, never with the block the fact kept. The owner may rule on a disagreement in a
    recorded reopened epoch (`file_owner_ruling`, `owner_ruling.ruled_epoch`). The report
    carries counts only. A fact a quarantine clearing (MODEL-552) made carries its own
    cited-change block and is re-read with the cited-change facts, in the epoch that block's
    text hash names.

    **The owner's ruling on a board reading (MODEL-569).** A board row split between two
    readers has no fact facet, so `file_owner_ruling` also takes `--facet benchmark:<id>` with
    `--reading` (the row's `model_id_as_evaluated`, `effort` and `harness` as JSON) and the
    row's epoch. The line has the same fields and the same limits as a fact's; the value is a
    score (`known`, a number in the board's range). `decision.board_ruling.row_problem` is the
    one test the filer, the gate (`cited_reading`) and the build (`decision.snapshot`,
    `pipeline.load`) apply: the epoch is one of the row's (settings or re-read epoch, a board
    epoch whose region every resolved attempt logged, or a reopened epoch that extends a valid
    ruling with another region); it is current (no later attempt at the reading in another
    epoch, other than a reopened epoch of the ruling's; an agreement there on another score
    supersedes it); nothing holds the row (`reading_held`: a ruling names no verdict and lifts
    none, and a held reading is refused); the score is the ruling's and each ruling source is
    cited at the copy its resolved attempt read. The filer appends the line and rewrites the
    one row (the score, dated by the resolved read, a fresh evidence id,
    `derivation.owner_ruling`); no claim is filed, as the board gate files none. A ruled row's
    old id keeps any verdict it had, so `held_row_missing` still refuses a build that drops it.
    The board owner's page check (`owner_problem`) is part of the shared test. On the re-read
    (MODEL-562's rule for facts) the sweep (`ruled_reading_rereads`) records one `reopen` line
    when the row's board region (`row_region_sha256`, the gate's own fetch) is not the one the
    resolved attempts logged; only then, and only from its own fetch, does the gate read the
    row in `<ruled epoch>:reopen:<region>`. A ruling stops standing only through an agreement
    on another score in such a recorded epoch whose logged region is the one it names; any
    other attempt is ignored, so a forged line cannot withhold the row. A row whose ruling
    stopped standing is read only in that epoch, never from caller bytes; one whose ruling does
    not stand at all is not read.

16. **A confirmed fact no engine reader can read** (MODEL-558, Jamie 2026-11-25, queue 16f).
    Extend the engine's readers first; the two readers come second, and no new verification
    kind or contract field is added. `decision/verify.py` has three deterministic readers for
    structured Hugging Face pages. Each is versioned and abstains whenever the page is in doubt
    (an abstention is no reading, never a mismatch):
    - `hf-config-context@1` reads `model.context_window` from the top-level text model's
      `max_position_embeddings` in a generative model's `config.json` (the config itself or its
      one `text_config`). It abstains on any nested encoder or decoder subconfig that states a
      window, on a window at both levels, on another window field (`n_positions`,
      `max_sequence_length` and the like) that differs, on RoPE scaling at the parent level, on
      a `rope_type` and a `type` that differ, and on any scaling other than a YaRN one that the
      stated window already reflects. The convention (Jamie, 2026-11-25): `model.context_window` stores the
      value the lab states, in prose or a spec table. A config field never overrides a stated
      value and sets the value only when the lab states none. So the reader reads only when the
      fact also cites that repository's README, the README was read, and no cited page states a
      window in any form (`lab_states_context`, a bare integer after a context label included).
    - `hf-readme-spec@1` reads it from README spec tables, bullets and HTML rows, under labels
      that mean context length only. "Max tokens", "max input tokens" and "max sequence length"
      are not read, and only exact token counts are: "256K" and "1M" are not, because decimal
      or binary is the page's own ambiguity.
    - `hf-repo-metadata@1` reads one modality from the declared task (`pipeline_tag` in the API
      JSON; a README's front matter is not read), only when the filed set is exactly that
      modality, no tag, architecture, model type or the task itself names another modality, and
      a structural signal confirms it (`hf_structural_modality`): text input needs text-model
      architectures, a tokenizer file and no processor file for another input; embedding output
      a sentence-transformers pooling module; text output `*ForCausalLM` architectures. A task
      tag alone, singleton included, verifies nothing. It reads `model.weights_openness` as
      `open_weights` only, from the weight files of a public, ungated, non-adapter repository;
      it never reads `closed_weights` (a repository with no weight file may link to weights
      elsewhere; only a gated or absent repository plus an explicit API-only statement can
      support `closed_weights`).

    For the rest, `decision.cited_change.retained_agreement` runs the rule-15 gate on a page
    whose host retains copies. Every rule-15 safeguard holds, and the attempt log and its key
    are shared, so a disagreement on either path blocks both. The epoch is the filed fact's own,
    never the caller's. An answer inside an incomplete attempt counts: one that differs blocks.
    Each subject, facet and epoch gets at most `MAX_ATTEMPTS` (3) attempts, complete or not, so
    a re-run cannot reset the retry budget. In place of the cite-only conditions:
    - the origin's current class is checked before any request, and the host and every redirect
      hop must be classed and retain copies;
    - no deterministic engine reader may find a value for the fact on any retaining source the
      fact cites (`engine_reader_reads`: the verified path wins). Each source is read through
      `StoredRegions` (so a PDF takes its own route), in the context of the fact's full cited set
      (so a reader that needs another source, such as the config reader, sees it); a source that
      cannot be read refuses;
    - it only confirms. An agreed value other than the filed, known one is refused
      (`value_differs`) and the fact is listed for the owner; an agreed absence files nothing
      (`no_value`).

    The record is the `cited_change` block with rule `two-readers-retained-agreement@1`. No
    `Verification` is written. The build and the site loader serve the fact as cited, never as
    verified, through one test (`decision.retained_correction.confirmation_citation`, MODEL-491
    E1): its first logged agreement that made the block is complete, through the harness, by two
    distinct known families, on the filed value, on a retaining host, on or before the cutoff, in
    an epoch with no disagreement, with none in the record's own re-read epoch either, and no
    later attempt in another epoch; a measurement the build finds stale keeps it out of the site
    too (`snapshot.fact_measurement_stale`); the fact is no licence
    fact or identity field, carries no ruling or clearing, and no value of it holds a verdict. When
    the fact's own winning verdict is an independent `verified`, the verified path wins; one that
    fails the test is decided as if it carried no block. The gate asks the same test of the record
    it files (`confirmation_not_admitted`). A confirmation held by one mismatch may be
    released by a MODEL-552 clearing (MODEL-491 E4): `retained_agreement(clear_quarantine=True)`
    reads it in the verdict's clearing epoch and files the clearing line with the confirmation;
    the build and the site loader admit it only when that line releases every held verdict
    (`quarantine_clearing.fact_released`, through `confirmation_problem` with the clearing lines
    and their queue history). Never with `correct`, never for a corrected fact, and only for the
    filed value. A confirmation's block moves its record to its re-read epoch
    (`reread:<text sha256>`), so the clearing extends that epoch, but only where the confirmation
    moved the record there from the epoch at the verdict (`quarantine_clearing.confirmation_move`,
    which the gate and the build share). The record must have been in its first epoch at the
    verdict, the verdict must bind the value, and the log must hold the confirmation's own
    complete harness agreement on that value. That agreement must use two distinct known
    families, be with that text hash on a retaining page, and fall on a later day than the
    verdict. The first epoch must hold no disagreement, and no claim for another value may fall
    after the verdict's day. A forged re-read epoch is no move, and an existing agreement never
    stands in for the clearing's own fresh read. What a retaining-page read filed is the kind
    the gate writes into its attempt line (`confirmation` or `correction`, under the line's
    hash; `quarantine_clearing.line_kind`). A line without one moves, clears or serves nothing,
    so a fact resting on an older line needs a fresh read through the gate. A fact that cites a
    cite-only page keeps that
    citation, so its served basis is not upgraded. The rolling
    re-read re-reads these facts while their origin still retains copies; it reads the origin's
    class first, and one whose origin is now cite-only is listed
    (`retained_agreements_now_cite_only`), not fetched.

    A correction (MODEL-573, `decision.retained_correction`): with `correct=True`, an agreed
    value other than the filed one corrects a served value, only when the agreement is in the
    fact's current epoch (counted from the agreement line's first occurrence, no attempt at the
    fact is logged after it in another epoch but the corrected record's own re-read epoch), on
    the gate's own fetch (the line records `own_fetch`, which only the gate's own transport
    sets, and the cited-region hash the block repeats), its two readers are distinct known
    families, no disagreement is logged in that epoch, the fact is no licence fact and no facet
    the registry classes as identity (`identity: true` in `registry/facets.yaml`; S15), carries
    no owner's ruling or clearing, no value of it holds a verdict (a released one included), and
    the agreement is on or before the build's cutoff in UTC. The record carries rule
    `two-readers-retained-correction@1`, the `epoch` it was read in, the `agreement` (the hash of
    the attempt's exact line) and its `region_sha256`. The gate, the snapshot build and the site
    loader decide through one test (`correction_problem`), whatever the fact's references are;
    the build serves an admitted correction as a cited fact (`verification` null, a `citation`,
    no derivation), never as verified, and keeps a failing one out. The rolling re-read keeps a
    corrected fact on the correction rule. File the record with `filed_fact`. A log line is not
    signed: these checks bind it to the gate's own records, and the data repository's review
    remains the guard against a hand-written line. A `mismatch` on the value a correction
    replaced, dated on or before its agreement and on no value the fact now has, does not hold
    the correction (MODEL-491 E2, `retained_correction.replaced_value_mismatch`). The replaced
    value is the `filed_value` the gate logs on the agreement's own attempt line, never the
    record's `previous_value`; a line logged without one releases nothing. An `unreachable`, a
    later verdict, and any verdict on another value still hold it. With `correct=True`, the gate
    reads past a hold that is only mismatches on the filed value (`mismatch_on`, the build's
    helper); a confirmation of the filed value is still refused (`quarantined`).

    **The verify gate's four changes (MODEL-603, orchestrator 2026-12-03, J11).** (1)
    `key-value-match@1` abstains unless a section names the model (and, for a claimed value,
    states the key); under the private rule its old `mismatch` rows whose diff is only "model
    name not found" no longer count (`decision.model.verification_row_counts`), which releases
    the holds that bug made. A diff that names anything else still counts. (2) An absence is no
    reading for the gate: its engine veto skips a `verified` on a null claim (the verifier's
    scoped absence rules are unchanged), and on a
    retaining page two readers' agreed absence confirms a fact filed `not_disclosed` (tagged
    `confirmation`, under `_check_silence`'s conditions and `confirmation_problem`); on a fact
    filed with a value it still files nothing (`no_value`). (3) A logged split made through the
    harness is re-read once the reader pair changed (a reader's id, family or version): a split by
    the very readers asked still blocks, a pair that split once never sets another split aside,
    a seeded or malformed split always blocks, and a ruled fact's split is the owner's
    (`quarantine_clearing.split_set_aside`, `stale_splits`, read by the gate and `epoch_problem`).
    (4) A stale `mismatch` hold is released, and the value filed, on a logged agreement by two
    distinct known families on a later UTC day than the verdict, read from a permitted,
    first-party source of the subject's lab on a classed host, with no disagreement logged for
    the fact since the verdict's day (an agreed absence is none). The record's `cited_change`
    block carries a `hold_release` block naming the verdict and the agreement's line hash, and
    the release is recorded in the verification log (a `stale-hold-release@1` row, never a
    verdict, in the month's segment). `held_rows` sets the verdict aside only when the caller
    attached the attempt log and source rows (the gate on the private data, the private build)
    and `stale_hold_release.release_problem` finds nothing. Write one with
    `scripts/release_stale_hold.py` (dry run by default, `--write`).

    **A held listing ends when its fact is re-filed (MODEL-603).** A listing in
    `verification/held.jsonl` ends, neither standing nor failing the build, only when the fact as
    filed now rests on an admitted record whose logged agreement is later than the listing (a
    cite-only gate filing or reconfirmation, a stale-hold release, a retained-page confirmation,
    a confirmed absence included, or a correction, each by the build's own test:
    `held_list.refiled_at`), and the verification log records the end: a `held-listing-end@1` row
    (never a verdict) on the listing's fact id and the fact's current value, dated on or after
    that agreement and the listing and on or before the cutoff, appended to the month's segment.
    Anything else, a listing on a fact not re-filed included, resolves or fails as before. The
    gate writer (`scripts/cited_offering.py`) and the release writer
    (`scripts/release_stale_hold.py`) append the end row themselves after each re-file
    (`held_list.end_after_refile`, MODEL-605), so a re-file of a once-listed fact, whose earlier
    end row is bound to its earlier value, does not bring the listing back; they exit 3 when a
    listing stays. After a re-file by any other writer, write the end in the same change with
    `scripts/end_held_listing.py` (dry run by default, `--write`). The data repository's
    `check_hold_rows.py` refuses a release or end row appended without its fact's re-file in the
    same change, or dated after the check's day or before the change's base.

    **A dated price's listing ends only on a re-file that keeps its dates (MODEL-605).** A
    listing on a price fact with `effective_from` or `effective_until` binds those dates in its
    value hash, and the gate's attempt line logs only the raw price. The end check proves the
    listed dates by hashing the line's price with the dates the fact is filed with now: a re-file
    that keeps the dates ends the listing; one that changes them cannot, and
    `end_held_listing.py` (and the writers) refuse with `held_list.DATED_PRICE`, leaving the
    build red. Before listing a dated price, plan its re-file to keep that row's dates: file a
    new price period as its own schedule row, never by moving the listed row's dates.

17. **A value proved from the page's own words** (MODEL-646, Jamie 2026-12-09; the design is
    [`docs/design/proof-of-a-value.md`](../design/proof-of-a-value.md)). Ten facts move to it,
    one type at a time, each once its epoch opens (`epoch_versions`, `Registry.proof_open`):
    `model.context_window`, `model.max_output_tokens`, `feature.tool_calling`,
    `feature.structured_output`, `feature.streaming`, `feature.batch`, `feature.effort_controls`,
    `model.release_date`, `model.input_modalities` and `model.output_modalities`. Every other
    fact and flow keeps rules 15 and 16. In an open epoch two readers of distinct known families
    read the page as lines under template `cited-reader-prompt@2` and each answers exactly
    `quote` (words copied from one line, at most 300 characters, or `null`), `support` (at most
    2 lines: the quote's table header row, the nearest heading above it) and `value`. Code checks
    the words against the page and reads the value by the fact's rule and conventions (R1 to R4,
    `registry/facets.yaml`); the reader's own `value` is logged and compared and never decides.
    An epoch that holds a template `@1` line finishes under `@1`.

    **Two entry conventions** (Jamie, 2026-12-12) join R1 to R4. Input and output modalities
    may be filed from a model-type label only when the label is on the lab's own page and the
    type fixes the modalities unambiguously (embedding and reranker models). When the lab's own
    release post prints no date, the date the lab's own blog index gives for that post is the
    release date; a reseller's or cloud provider's date never is. The registry holds R1 to R4,
    and those four are what the prompt and the code check read. Under `@2` the check refuses a
    model-type label (`cannot_tell`) and a date from a blog index (`no_proof`); a value filed
    under either convention is filed on the `@1` path.

    **Outcomes.** Each reader is `proved`, `silent` or `failed` (`no_proof`, `cannot_tell` or
    `sanity`), and the read's line carries one `outcome`: `filed` (both proved one value),
    `conflict` (two proved values differ), `found_by_one`, `silence` (both silent) or
    `not_found`. Only a conflict blocks: two proved values that differ, in one read or across
    reads and pages, counted in the fact's epoch and in its proof block's `epoch`. Found by one,
    not found and silence block nothing, and another page may file. A page that writes the value
    two ways is refused by both readers' checks (`not_found`), so it blocks nothing either. A
    found-by-one read reads the page once more, and a second found by one of the
    same value asks the reader that missed whether the proved words state the fact
    (`cited-confirm-prompt@1`); a yes files. Agreed silence files `not_disclosed` only with
    `--accept-not-disclosed`, on a fact filed `not_disclosed`. Before it reads, the gate fetches
    each page of a standing conflict again with its own fetch; a line whose quote is on no line
    of its page is named by a stale line, and the fact is read again. A proof may change a known
    value; the block records `previous_value`.

    **Limits**, constants in `decision/proof_gate.py`: `MAX_PAGE_READS` (2) reads of one page
    (URL) for one fact in an epoch (`page_reads_exhausted`) and `MAX_PAGES` (5) pages
    (`pages_exhausted`). A line on which no reader answered is not a read. `MAX_ATTEMPTS` (3)
    stays for every `@1` epoch.

    **What is stored.** The read's line in `verification/cited-attempts.jsonl` holds, per
    reader, each span's `role`, `line` and `length`, the check's `proof`, `reason`, `check` and
    `rule`, and code's `value`; a span's `sha256` only for a page whose host retains copies. No
    line holds a quote, a support line or page text, from any host. The card's block
    (`derivation.cited_change`, rule `proof-cited-change@1` or `proof-retained@1`) holds the
    quoted words only for a page whose host retains copies; for a cite-only page, line numbers
    and lengths only.

    **The command** for every fact on an open facet is `python -m scripts.prove_fact --data-dir
    <data checkout> --subject <model id> --facet <facet> --source <source id>
    [--accept-not-disclosed] [--no-write] [--private-data] [--upcoming-epoch]`. Only it writes a proof block: the
    card fact, its claim in the queue, then the end row of a held listing, once the filed fact
    passes the build's own test (`proof_record.proof_problem`, which the build and the site
    loader apply to every proof block). Its readers are two subscription CLIs of different
    families; one runs through a CLI completion with `max_calls=6` for one run (two reads and a
    confirmation, each with one retry). It prints one JSON line: the outcome, the reason, each
    reader's `proof`, `reason` and `check`, what was written and the listing's result; no value
    and no words of the page. Exit codes: 0 filed, or the gate refused or found nothing to write
    (the line names the gate's outcome and reason); 1 the write was refused, nothing written
    (`{"outcome": "write_refused", "reason": ...}`, a queue that cannot be read among them); 2
    bad arguments, not echoed; 3 the listing stays; 4 the write failed part way (`{"outcome":
    "write_failed", "reason": <the error's type>}`, its `written` saying whether the card was
    written). A run after a part-way write files the claim or its check that is missing, with no
    read, and a run on a proof that stands tries again to end a listing that stayed. Run one
    `prove_fact` per fact at a time: no lock is taken. A `--no-write` run still reads and logs,
    so it spends a read of the page; with one read of the page left in the fact's epoch it reads
    nothing and says why (`last_read_kept`). A fact whose proof block names this page and its
    visible text is `value_unchanged`, and no reader is asked.

    **The owner's ruling on an `@2` conflict** (`scripts/file_owner_ruling.py`). Its `resolves`
    are the conflict's line hashes (`quarantine_clearing.line_hash`), exactly the lines
    `proof.conflict` names in the epochs the gate counts the conflict in: the ruling's epoch
    and, for a re-read epoch, the epoch of the read the fact's proof block rests on
    (`owner_ruling.conflict_lines`); lines a stale line names are never resolved. A template
    `@2` line is named by the hash of its exact text in the log; the filer refuses a conflict
    that holds one written in another spelling (`registry_lookup_failed`). A conflict between a
    page on a cite-only host and a page whose host retains copies is refused until a page
    changes. Each resolved line is a harness read from the gate's own fetch, and the ruled value
    is one a reader proved. On a page whose host retains copies the ruling's `section` holds,
    folded, the proving reader's quote (its span's `length` and `sha256`); the filer cuts it
    from a fresh fetch by the gate's own fetch of that read's page, whose `text_sha256` must be
    the read's, and refuses a copy handed in; the refusals that need no fetch come first, and a
    rerun of a ruling written part way takes the filed line's section. Filing it drops the
    fact's proof block, the ruling line names the epoch, and the build tests the fact by its
    ruling (`owner_ruling.admits`). To show the lines first, `python -m scripts.show_proof
    --data-dir <data checkout> --line sha256:<hash>` fetches the page again with the gate's own
    fetch and prints each reader's spans: the line of the page each stands on, or "the page has
    changed". It prints them to the terminal only; the screen is the only place they go. It
    exits 0 when it printed, 1 when it refuses (an unclassed host, an unknown hash, a failed
    fetch), 2 on bad arguments.

    **Held for the owner.** In phase 5, a ruled, cleared or released fact on an open facet is
    refused by name (`proof_not_admitted`), and the rolling re-read flags it
    `proof_not_admitted`, held for the owner.

    **The re-read.** `cited_change.reread` reads a fact whose epoch reads under `@2` through
    `prove`: a page whose visible text is unchanged is `current`; otherwise the proved value is
    compared with the filed one (`confirmed` or `changed`), and a refusal is `flagged` with its
    reason. The rolling re-read's request (`verification/cited-reread-requests.jsonl`) for such a
    fact is filled by `prove_fact`, never by `scripts/cited_offering.py`, which refuses it
    `proof_required`. A `proof-retained@1` block is re-read while its origin retains copies and
    listed once the origin is cite-only (`retained_agreements_now_cite_only`), as rule 16's
    confirmations are.

Public PR bodies and evidence must not contain private modelspec-data commit SHAs or per-card private values. Private PR numbers, ages and clone URLs are not sensitive.

## Pytest CI shards

The required `Run pytest` check aggregates eight file-level jobs. Private
serving, social cards, agent readiness and landing each run alone and serially.
Four other jobs use stable longest-processing-time packing with the measured
per-file weights in `tests/shard_durations.json`. They keep the longest files
first with xdist's `--no-loadscope-reorder`, preserving each module's fixtures.
The splitter estimates a new file from its byte-size share of the measured
suite. Inspect the predicted balance after adding tests with:

```bash
python scripts/pytest_shards.py --shard-count 8 \
  --isolate tests/test_private_serving.py \
  --isolate tests/test_social_cards.py \
  --isolate tests/test_agent_ready.py \
  --isolate tests/test_landing.py --summary
```

The summary reports summed testcase seconds, not predicted wall time. Each
ordinary shard uses four workers, while isolated shards have one process.
Every shard logs its 25 slowest test phases and has an 80-minute timeout.

The workflow compares the combined shard node IDs with an unsharded
`pytest --collect-only -q -m "not perf"` collection. The required check fails
if a file is missing or duplicated.

Each shard uploads its JUnit timings as `pytest-shard-N-junit`. Refresh the
committed weights from a completed GitHub Actions run with:

```bash
rm -rf /tmp/modelspec-pytest-junit
mkdir -p /tmp/modelspec-pytest-junit
gh run download <run-id> -p 'pytest-shard-*-junit' -D /tmp/modelspec-pytest-junit
python scripts/refresh_shard_durations.py /tmp/modelspec-pytest-junit
```

## Three floors — not backlog (counts as of 2026-09-10)

Of ~604 unrankable cards:

* **~96 can never be ranked** under current profiles — image, video, audio, OCR,
  base models, serving quants. No profile weights a benchmark they could score on.
* **~388 are LLMs not present on the live leaderboards.** More crawling will
  never find them.
* **246 cards have no parameter count because the weights are closed.**

And the trap: **carding a missing model raises the unrankable count** until its
evidence lands. Never optimise that metric — it rewards not carding models.
