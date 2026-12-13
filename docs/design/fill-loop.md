# Design: the standing fill loop

Status: approved, 2026-12-09. Step 1 of section 10 (find only) is built in MODEL-645: the command `python -m scripts.fill_loop` (package `scripts/fill_loop/`), its vocabulary in `registry/fill-loop.yaml` and its limits in `scripts/fill_loop/limits.py`. Steps 2 to 5 are not built yet. Where step 1 differs from the design, this document describes the code, and section 13 lists the calls made while planning it.

It is the third of three designs: (1) the "not applicable" state (`docs/design/not-applicable-state.md`), (2) proof of a value (MODEL-646, not yet in this repository), (3) this one. It holds counts and field names only.

## 1. Why

A missing fact today is worked once, by hand, and then left.

- **Nothing fills facts on cards that exist.** The daily research job only makes new cards. Every other scheduled job re-reads, measures or reports.
- **"Not disclosed" often means "looked at one page".** The 44 lineup models carry 327 "not disclosed" facts. 176 of them were recorded after one stored source.
- **The engine does not remember a search.** The gate logs a read and a refusal. It keeps no record of a page that was found and not read, or of a search that found nothing. Nothing says "come back later".
- **A pilot showed the work is possible and that it cannot be done by hand.** 71 rows on six models became 20 known, 14 not disclosed, 17 held and 20 blocked. It needed tools outside the engine, and 8 fills were withdrawn in review.
- **Outside the lineup almost nothing is checked.** 124 of 1,373 other cards hold any verified fact.

## 2. The rules this design follows

- The loop keeps working a missing fact. It does not give up and leave it null.
- One part finds pages. Another part, the gate, validates what was found.
- Data entry gets more logic, and that logic is code.
- Firecrawl is used for search, under limits written in code.
- The owner hears how it is going, on one page a week.
- Standing rules this design touches: limits live in code, not in prompts; a scheduled job needs the owner's approval by ticket and a monthly cap in code; a host's terms class is the owner's call; nothing is kept from a cite-only page; an excluded source (`decision/excluded.py`) is never a source; a different model family reviews a pull request before it is ready; the operator's machine is shared, so each run is small and bounded.

## 3. Goals

1. **No fact is dropped.** Every missing fact in scope is in exactly one named state, with a reason, a next step and a date.
2. **"Not disclosed" is a finding, not a default.** It is recorded only when a search record shows where the loop looked and the official pages were read and were silent.
3. **The loop comes back.** A fact that was not found is searched again on a date, and sooner when something changes.
4. **It runs unattended inside limits written in code.** No vendor API spend. Readers are the subscription CLIs. Firecrawl runs under a monthly cap.
5. **It asks the owner only for what is his.** Conflicts between two proved values, a host's terms class, and candidate rules reach him as short lists. Fills reach him as one reviewable pull request a week.
6. **It tells him how it is going** in one page, updated each week.

## 4. Non-goals

- **How a value is proved.** Design 2. The loop never judges a value; it hands pages to the gate.
- **The "not applicable" state.** Design 1. The loop skips those facts and reports candidates.
- **Facts that looking harder cannot fill.** Where weights are hosted, base-model lineage, licence facts and lab jurisdiction: 164 of the 327. They wait for rules or for the owner.
- **Facts on the held list.** Design 2 reads each of them again when its fact's epoch opens. A fact released there joins the loop's list.
- **Prices, benchmark scores and speed.** The weekly re-reads and the leaderboard refresh own the first two. Speed is out of scope.
- **New cards.** The daily research job and the release watch.
- **Merging.** Section 8.10 and decision 2 of section 11.
- **Any page built from the results.** This loop fills facts; what is built from them is designed separately.

## 5. What would make this a failure

- **A loop that reads the same unchanged page again and again**, or spends reader quota with nothing new to learn.
- **"Not disclosed" recorded because nobody looked**, or because the one page that would say so could not be read.
- **Work that disappears**: a fact that leaves the list without a value, a finding or a named block.
- **More pull requests than a person can review.**
- **Anything kept from a page we may not copy**: search results hold addresses only.
- **A request to a host with no terms class**, or a page fetched for us by a third party.
- **A limit that lives in a prompt.**
- **A value the loop wrote itself.** Only the gate files a value or a "not disclosed".

## 6. Constraints

- The gate's logs are append-only, and a filed fact points at its log line by hash (design 2).
- A host with no class in the terms register is never requested (`host_unclassed`). When the design was written the register held 119 hosts, 74 of them classed `forbids` or `cite-only`.
- The gate reads only a registered page, of a source kind the fact permits, whose `publisher` is the model's lab. When the design was written only 104 of 870 registered pages carried a `publisher`.
- The two readers are CLI logins on the operator's machine. They are not available in GitHub Actions without paid keys, so the loop runs on the operator's machine.
- Reading and filing depend on design 2. Until a fact's new epoch opens, a miss still locks that fact (today's rule), so the loop must not read it.
- Today a silence is accepted on one page only, and only to confirm a row that already says "not disclosed" (`_check_silence`). Nothing writes a "not disclosed" across several pages.
- The operator's machine is shared with other work and other agent sessions.
- A search is charged 2 credits (`SEARCH_CHARGE`).

## 7. Approaches considered

1. **A record in the data, a runner in the engine, a timer on the operator's machine** (chosen). The list of work is computed from the data. What happened to each fact is an append-only log beside the gate's logs. Code decides the next step for each fact. Agents do two jobs only: find pages and read them. A timer runs one bounded batch a day.
2. **A standing agent session** told to keep filling. Quick to start. But its memory is a conversation, its limits are a prompt, and it ends when the session does. The pilot was this, and it needed tools outside the engine.
3. **A GitHub workflow**, like the weekly re-reads. Scheduling and pull requests come free. But the readers cannot run there without paid keys.
4. **One coding-agent ticket per item.** A coding agent's run takes one ticket, does not use Firecrawl and has no place for a script. It does not fit.

## 8. The design

### 8.1 The work list

- **A work item** is one fact on one model.
- **It is computed, never stored.** The command builds the private data with the engine's own calls (`scripts/fill_loop/build.py`) and lists every fact in scope that is served with no value (`scripts/fill_loop/worklist.py`). The item's `row` says what the build holds: `not_disclosed` or `unknown` for a stored row of that state; `unknown` when the build rejected the fact because the card states unknown; `rejected`, with the build's reason, for any other rejection; `none` when there is no row.
- **Left out**: a fact with a value; a fact the build holds as not applicable to the model's class (design 1); a fact the build holds as listed (the held list); a row in the state `requires_contract`; offering rows; models that are not in the lineup, retired models included. Computed facts cannot be in scope: the vocabulary refuses one. A data checkout with no `registry/sources.yaml` does not build: the commands exit 2 rather than read it as a registry with no sources.
- **Scope is a list in `registry/fill-loop.yaml` with two switches for each fact.** `searched`: the fact has a source ladder (8.3). `read`: the fact's entry path is ready (design 2 has opened its epoch). Step 1 turns on only `searched`, and a test fails if any fact has `read` on.
- **Version 1** is the ten facts of design 2 on the lineup models. When the design was approved they held 159 "not disclosed" rows, 40 of them on facts that do not apply, which left 119. When step 1 was planned the work list held 117 facts on 28 lineup models; 44 facts on the held list and the 40 that do not apply were left out.
- **The pairs come from design 1's table** in the registry. The loop keeps no list of its own: a fact the build holds as not applicable is left out of the work list, whichever pairs the table names.
- **Order** (as built): searches are made model by model. Labs take turns, in id order, so a run does not lean on one host. Inside a lab, the models with a rung to search that was never started come first, by id; then the rest, the model whose rungs to search were last started longest ago first (the earliest of their latest `search_started` lines), then by id.

### 8.2 The states of a work item

Each item is in exactly one state (`scripts/fill_loop/states.py`, `place`). The state is worked out each run from the record, the vocabulary, the terms register and the build. There is no status file to drift.

| State | Meaning | What happens next |
|---|---|---|
| `to_search` | A rung of its ladder has no finished search that stands: none newer than 90 days, or the newest one holds an address skipped as `host_unclassed` on a host that has a class today | The finder searches the rungs that are missing |
| `to_read` | Pages were found and not yet read | The gate reads them, in ladder order (step 2) |
| `filed` | The gate filed a value on the loop's branch | Off the list; counted as waiting for review until it merges |
| `conflict` | Two proved values differ | The owner rules (design 2) |
| `found_by_one` | One reader proved a value, the other did not | Design 2 |
| `withdrawn` | A person withdrew a fill in review | 8.10; the fact goes back to "to read" on its other pages, or to "blocked" |
| `resting` | The ladder is covered and nothing was found | Returns when a search is older than 90 days; dates and triggers come with step 3 (8.7) |
| `blocked` | Something outside the loop is needed | Listed for the owner, with the reason |

Reasons for `blocked`: `no_first_party_host` (the lab has no location, 8.3); `host_unclassed` (the lab's locations, or a page found or registered inside one, are on a host with no terms class); `no_ladder` (the fact has no ladder or is not searched); `login` (the page needs a login); `convention_missing` (a ruled convention is missing); `earlier_verdict` (an earlier verdict holds the fact).

Step 1 reaches `to_search`, `to_read`, `resting` and `blocked`, and of the reasons only `no_ladder`, `no_first_party_host` and `host_unclassed`. The other names exist so the sets do not change when later steps read pages. The first rule that fits decides:

1. no ladder: `blocked`, `no_ladder`;
2. the lab has no location: `blocked`, `no_first_party_host`;
3. the lab has locations and none is on a classed host: `blocked`, `host_unclassed`;
4. a rung of the ladder has no finished search that stands (none newer than 90 days, or the newest one holds an address skipped as `host_unclassed` on a host that has a class today): `to_search`;
5. the newest lines for the model hold a `known` or `candidate` address on a classed host: `to_read`;
6. they hold an address skipped as `host_unclassed`, or a `known` or `candidate` address on a host with no terms class: `blocked`, `host_unclassed`;
7. else `resting`.

Rules 5 and 6 judge a `known` or `candidate` address by today's terms register, not by the `classed` flag its line was written with, which records only what was true then. An address skipped as `host_unclassed` was never judged as a candidate, so its host gaining a class does not open it. Its search no longer stands instead, and the next run makes it again, at the fixed charge and under the limits of 8.9: for a rung of the ladder the item is `to_search`; for the discovery search the item stays blocked until that search is made.

A "not disclosed" row with no search record is `to_search`. Nothing reads in step 1, so a `to_read` item stays there until its searches are older than 90 days, or a host the last finished search of one of its rungs skipped as `host_unclassed` has gained a class, and are made again.

### 8.3 Where to look: the source ladder

- **A ladder per fact**, in `registry/fill-loop.yaml`, written once. Each rung has an id, a source kind and the words of its search. A rung whose kind the fact does not permit is a vocabulary error, as are a rung named twice in one ladder, a rung id that is not a plain id or is `registered` or `discovery`, and a template that holds a field other than its own or the search syntax `site:` or `OR`.
- **The rungs, as built**: `model_page`, `api_reference`, `release_post` and `model_list`. The design's fifth rung, the model card on the weights host, is left out (section 13, call 2).
- **Two ways to fill a rung.** First, pages already registered for the model: the run writes one `registered` line for each model with the model's cited sources that its lab publishes, each marked `known`, and writes it again once it is older than 90 days. An address is written without its fragment (the part from `#`). The run makes the checks of section 14 before a model's `registered` line as it does before each search; when one of them stops the run there, the line is not written. Second, a search limited to the lab's locations. A query holds at most 500 characters, so a lab with more site terms than fit is searched under its leading locations (section 14).
- **A lab's locations** (`scripts/fill_loop/hosts.py`, `locations`) come from registered rows of the kinds `lab_documentation` and `lab_announcement` whose `publisher` is that lab. A whole host is a location when no other named publisher uses it. On a shared host (section 13, call 3), or a subdomain of one, a location is the path prefix the lab owns there; a first path segment listed in `not_lab_segments`, or one that holds a percent-escape, is never a lab's, and a prefix that two named publishers give, under any spelling of the shared host, is nobody's. A row with no `publisher` names nobody. A lab with no location is `blocked`, on a list for a person.
- **First-party only.** An address is a candidate only when it is inside one of the lab's locations, on a classed host, on a path no rule of `never_paths` marks as not lab-authored. An address on any other site is never a candidate.
- **One open search per model** (section 13, call 1). Its results outside the lab's locations are recorded as `new_host` and are never candidates.
- **A new page on a host that a merged registry row already ties to the lab** may be registered and read in the same run (decision 3 of section 11). That is step 2 and is not built yet.
- **A page on a host with no terms class** is not requested. A lab whose locations are all on such hosts has its items blocked (`host_unclassed`) before any search of their ladders. A page a search finds on such a host is recorded `skipped` with `host_unclassed`, and a registered page there is recorded `known` with `classed` false; the item is blocked for either unless a `known` or `candidate` address on a classed host was also found (8.2, rules 5 and 6). A candidate whose host has since lost its class blocks the item as a `known` one does. The weekly page lists such hosts as having no terms class. A registered page whose row gives the lab no location (a first path segment that is never a lab's or holds a percent-escape, a path with too few segments for its shared host, or a prefix or host that two publishers give) is not on that list, and its item is still listed under blocked with `host_unclassed`.
- **Excluded sources are dropped first** (`decision/excluded.py`).
- **A model's name is data.** Quotes in it become spaces and it is searched as one quoted phrase, so a name cannot widen a search; code still checks every result against the lab's locations. A lab id that is `AND`, `OR` or `NOT`, in any letter case, is refused, and its models are skipped.

### 8.4 The search record

One append-only file in the private data: `verification/fill-searches.jsonl` (`scripts/fill_loop/record.py`). Its name is permanent: once it is on the data's main branch it is never renamed or deleted. A search step is one rung for one model; every fact of that model shares it.

Each line is one of five shapes, with closed key sets:

| `step` | Keys besides `schema`, `step`, `at` and `run` |
|---|---|
| `registered` | `model`, `addresses` |
| `search_started` | `search`, `model`, `rung`, `query`, `charged` |
| `search_done` | `search`, `model`, `rung`, `addresses`, `dropped`, `credits` |
| `search_failed` | `search`, `model`, `rung`, `failure`, `credits` |
| `run` | `balance_before`, `balance_after`, `charged`, `searches`, `stopped`, `items` |

An address entry has exactly the keys `address`, `host`, `classed`, `decision` (`candidate`, `known` or `skipped`), `reason` (`excluded_source`, `new_host`, `host_unclassed`, `not_lab_authored`, `over_rung_limit`, or null) and `source_id`. `classed` says whether the host has a terms class, not which class (section 13, call 5). A `failure` is one of `missing`, `timeout`, `exit` and `output`.

- It holds addresses only: no titles, no excerpts, no page text, from any host. `record.append` refuses a key outside a line's shape, a missing key and a value of the wrong kind, and its errors never quote the refused value. An address is written only when it is a plain http(s) address of 1 to 2,000 URL characters with a dotted host and no empty port, that holds no escaped `#` before its first `#` and no fragment directive (`:~:`) anywhere, as written or after percent-decoding. A result's address is cut at its first `#` before that check, so a fragment, which can quote the page, is never written. A result whose address is anything else is counted in `dropped` and not written.
- `record.read` refuses a line that `append` would have refused, a line that gives a key twice, a line with any byte before or after its one JSON object, and a last line with no newline, naming the line's number. The `items` of a `run` line hold counts under the eight state names of 8.2 only.
- It is a log under the append-only guard (`scripts/append_only_guard.py`), and it has one writer: the run. The readers rely on the lines alone, so a merge by git's `union` rule leaves them right. The guard passes such a merge only while main's copy of the record is a prefix of the branch's: once a second branch has appended to it and reached main first, the guard refuses the merge.
- It is not tied to a fact's epoch, because where a page lives does not change when a fact's definition does. So the searches of step 1 still count after design 2 opens the new epochs.
- A finished search covers its rung for 90 days (`SEARCH_MAX_AGE_DAYS`). A started or failed search does not cover. A rung that is covered is still searched again when its finished search no longer stands (8.2, rule 4).

### 8.5 Reading

Reading is step 2 and is not built yet. As designed:

- The loop hands each candidate page to the engine's one entry command (design 2). The outcome is the gate's.
- **A page version is read at most twice for a fact**: once, and once more only as design 2's "found by one" step. A page version is the address and the hash of its text. This replaces design 2's limit of five pages for a fact.
- **A reader that never answered is not a read** (decision 5). A CLI error, a timeout or an exhausted quota stops the run.

Built in step 1:

- **A search keeps at most three pages.** In each search's results, in their order, the first three addresses that pass every rule are kept as `known` or `candidate`; the rest are `skipped` with `over_rung_limit` (`MAX_PAGES_PER_RUNG`).
- **No page is requested.** The only calls to the outside are `firecrawl search` and `firecrawl credit-usage`. The finder never asks Firecrawl to fetch or map a page.

### 8.6 When to stop: the rule for "not disclosed"

This is step 3 and is not built yet. As designed, a fact is recorded "not disclosed" only when all of these hold:

1. Every rung of its ladder has a search for the model that is no older than 90 days.
2. The page found for the first rung, the lab's own page for the model, was read, and at least two official pages in all were read, in the fact's current epoch.
3. Each of those reads ended in an agreed silence (design 2). A page that was cut short or too short is not a read.
4. No page on the ladder is blocked for a reason that could hide the value. If one is, the state is "blocked", not "not disclosed".
5. Nothing is waiting: no conflict and no value found by one.

**The gate writes it, not the loop** (decision 4). The entry command gains one action: record "not disclosed" for a fact from the logged silences. It checks the five conditions in code and writes the row with every page read and the date. Two changes to the gate follow, and they belong in the build of design 2:

- a silence may cite more than one page;
- when the gate refuses a silence because the page was cut short or too short, it logs that reason. Today it logs nothing, so condition 3 cannot be checked.

The fact then rests and comes back (8.7). A "not disclosed" row that exists today with no search record counts as never searched; step 1 already places it `to_search`.

### 8.7 Coming back

Dates and triggers are step 3 and are not built yet. In step 1 a rung comes back only when its last finished search is older than 90 days, or a host its last finished search skipped as `host_unclassed` has gained a class.

As designed, a resting fact is worked again:

- **On a date**: 30 days after it first rested, then every 90 days. The ladder is searched again.
- **Sooner, on a trigger**: a page on its ladder changed; a new source was registered for the lab; the fact's epoch changed; a host on its ladder gained a terms class.

Coming back means searching again and reading what is new. A page that has not changed is not read again. Triggers are worked out by comparing the registry, the terms register and the logs with the last run. A weekly plain request checks whether each first-rung page changed, and keeps only its text hash. It uses no reader and no credit.

The release watch is not a trigger in version 1: it reports new models to the Worker, and nothing on the operator's machine records its findings.

### 8.8 Who does what

- **The finder** proposes pages. It never proposes a value. In step 1 it is code only: registered pages, then Firecrawl searches. No model picks among the addresses (section 13, call 4).
- **The validator** is the gate of design 2: two blind readers of different families quote the page, and code decides. Step 2.
- **The reviewer** is a different model family that reads the pull request before it is offered for merge.
- **The loop itself** is plain code: the list, the states, the limits, the record.

### 8.9 One run, and its limits

One command makes one bounded batch and exits: `python -m scripts.fill_loop run --data-dir D --state-dir S [--dry-run]`. A wrapper in private operations starts it once a day. `--state-dir` is required and has no default. It must be a directory of the caller's that group and others may not write; it is made with mode 0700 when absent, and a symbolic link is refused. A lock file in it, opened without following a symbolic link and made with mode 0600, lets one run at a time hold that directory; a second run exits 4.

The limits are constants in `scripts/fill_loop/limits.py`. None is read from the environment, a file or an argument, and a test pins each value.

| Limit | Value | In step 1 |
|---|---|---|
| Credits one search is charged (`SEARCH_CHARGE`) | 2 | yes |
| Firecrawl credits in a run (`MAX_CREDITS_PER_RUN`) | 40 | yes |
| Firecrawl credits in a calendar month, UTC (`MAX_CREDITS_PER_MONTH`) | 400 | yes |
| Balance floor (`MIN_BALANCE`) | 500 | yes |
| Results asked of one search (`SEARCH_RESULTS`) | 8 | yes |
| One search (`SEARCH_TIMEOUT_SECONDS`) | 120 seconds | yes |
| Time after which no new search starts, on the monotonic clock (`MAX_RUN_SECONDS`) | 5,400 seconds | yes |
| Pages kept for one search (`MAX_PAGES_PER_RUNG`) | 3 | yes |
| Age past which a finished search no longer covers its rung (`SEARCH_MAX_AGE_DAYS`) | 90 days | yes |
| Facts worked in a run | 8 | step 2 |
| Pages requested in a run | 30 | step 2 |
| Reader pairs asked in a run | 30 | step 2 |
| Requests to one host in a run | 12, at least 5 seconds apart | step 2 |
| One reader call | 5 minutes | step 2 |
| Fills waiting for review | 40 (8.10) | step 2 |

- The monthly credit count is read from the record itself (`record.charged_in_month`). There is no other ledger.
- The run reads the live balance before its first search and after its last. Its `run` line records the first as `balance_before` and the second as `balance_after`, which is null when the closing read fails, or the run ended on an error or was interrupted.
- The search child gets only the caller's `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_CACHE_HOME`, each when it is set (`search.CHILD_ENV`), and `FIRECRAWL_NO_ENDPOINT_FEEDBACK=1`. No key or other credential reaches it: the CLI uses its stored login. The loop stores no key.
- Section 14 says what these limits do and do not hold.

### 8.10 What comes out: one pull request a week

This is step 2 and is not built yet. Step 1 writes only appended lines to the record; the wrapper keeps them on one branch of the private data and opens one pull request for the whole first pass (section 13, call 7). As designed:

- Each run first takes in `main`, then commits to one branch in the private data: fills, proposed registry rows and log lines.
- **One draft pull request a week.** Its description gives counts by state and a table of the fills. For a page we may keep, each fill shows the quoted words.
- The private check must pass. A different model family reviews it.
- **A fill is withdrawn by a new line, never by deleting one.** An engine command appends a withdrawal that names the gate's log line and the reason, and removes the card row. The gate never files from a withdrawn line again. The log lines stay, so the loop keeps its memory.
- **The week's pull request is not closed unmerged.** If someone closes it, the loop stops and raises it; it does not carry on from a memory that was thrown away.
- **A review debt limit.** When 40 fills are waiting unmerged, the loop stops filing and says so.
- Because the logs are the loop's memory, the next week's branch starts from the last one until that one merges.

### 8.11 Telling the owner

One private page, updated each week. Step 1 builds it as the `digest` command; section 15 describes what it holds. As designed, later steps add fills, conflicts that need a ruling and reader calls. A conflict or a stopped loop is also raised to the owner once, in the usual way.

### 8.12 Candidates it reports

This is step 4 and is not built yet.

- **"Not applicable" candidates**: a fact and a model class where every model of the class in scope is resting with its ladder covered, at least five models, and no value was ever found. A list for a person; the loop never writes the state (design 1).
- **Convention candidates**: a fact where readers' quotes keep failing the same rule. Counts only.

### 8.13 Where the code lives

- **Engine repository (public)**: the package `scripts/fill_loop/` (`limits`, `config`, `build`, `worklist`, `hosts`, `states`, `record`, `search`, `run`, `digest`, and the command in `__main__`), the vocabulary `registry/fill-loop.yaml`, and the tests `tests/test_fill_loop_*.py`. No private data. No test reaches the network or the real CLI; each injects its runner.
- **Private data**: the search record. Later steps add the page-hash store, the gate's new logs and the weekly branch.
- **Private operations**: the timer and the wrapper that isolates the environment.

## 9. What this will and will not fill

- Version 1 works the facts design 2 can prove, on the lineup: 119 when the design was approved.
- The pilot's rate is the only measure there is: 20 of 71 rows reached a value and 14 ended "not disclosed" with evidence. The other 37 were held or blocked.
- 20 of the pilot's 71 rows were blocked by seven official hosts with no terms class. The loop makes that list visible and ranked; it cannot shorten it.
- The 164 facts of section 4 stay untouched.

## 10. Order of work

1. **Find only.** Built in MODEL-645: the work list, the states, the ladders, the search record, the finder, the limits and the weekly page. No read and no fill. It needs nothing from design 2, and design 1's table only as the state the work list of 8.1 reads. It gives the list of hosts found for a lab and not registered for it, the labs with no first-party page, and the candidate pages for every fact.
2. **Read and file**, one fact type at a time, as design 2 opens each fact's epoch. The reader timeouts, the page-version limit and the withdrawal line. The weekly pull request. Not built yet.
3. **"Not disclosed" and coming back**: the gate's new action and its two changes (8.6), the page-hash store, dates and triggers. Not built yet.
4. **Candidates**: "not applicable" and conventions. Not built yet.
5. **Wider scope**: offering facts, then models outside the lineup. Not built yet.

Tests that must exist by the end of step 5:

- every item is in exactly one state, for a fixture that holds each case (step 1 has it);
- a fact with a "not disclosed" row and no search record is "to search" (step 1 has it);
- the rule of 8.6: each of its five conditions, missing alone, keeps the fact out of "not disclosed";
- an unclassed host is never requested, an excluded source is never a candidate, and a page on a new host for a lab is not read before review;
- the search record holds no title, excerpt or page text (step 1 has a test that searches what was written);
- each limit of 8.9 stops the run (step 1 has it for its limits), and a reader that never answered counts as no read;
- a page version already read twice for a fact is not read again;
- a withdrawn fill is not filed again from the same log line;
- a run that is killed half way leaves logs the next run can continue from (step 1 has it for searches).

## 11. Decisions

Approved, 2026-12-09. Decision 1 is the approval step 1 runs under. Decisions 2, 3 and 5 apply from step 2 and decision 4 from step 3, the steps that build what they govern; none of them is built yet.

1. **The loop may run unattended on a timer on the operator's machine**, under the limits of 8.9, with 400 Firecrawl credits a month. This is the approval a scheduled job needs.
2. **The weekly pull request.** The owner reviews and merges the first four. After that, a pull request that holds only fills proved by both readers on pages we may keep may be marked ready once the private check and the cross-family review pass. Conflicts, new registry rows and fills from cite-only pages stay his.
3. **The loop may read a page it registered itself**, when the page is on a host that a merged registry row already ties to that lab (8.3). A page on a new host for the lab waits for review before any read.
4. **The rule for "not disclosed"** (8.6), written by the gate from silences on two or more pages, and the return dates (8.7), as written.
5. **A reader that never answered is not a read** (8.5). A reader that did answer still counts in full.

## 12. Choices made in the design

- **Version 1 is the ten facts on the lineup** (8.1). Wider scope is step 5.
- **The loop reads nothing until design 2 opens a fact's epoch** (section 6). Step 1 is still useful alone.
- **Firecrawl is used for search only.** It returns addresses. The loop never asks it to fetch or map a page, so no third party holds a copy of a page for us. Whether it may do more on some hosts is a terms question.
- **The loop uses the Firecrawl CLI's stored login**, as it uses the readers' logins. The search child's environment is an allowlist with no vendor key or other credential in it, and the loop stores none.
- **From step 2, a page version is to be read at most twice** (8.5), in place of design 2's five-page limit. Not built yet.
- **Searches are not tied to an epoch** (8.4).
- **Held facts are not the loop's** (section 4).
- **A "not disclosed" row with no search record counts as never searched** (8.6). So in step 1 such a fact is `to_search` until its ladder has been searched, unless it is blocked first (8.2, rules 1 to 3); a blocked item's ladder is not searched, and its model gets only the discovery search when none of its items needs a rung.
- **First-party pages only** (8.3).
- **The release watch is not a trigger yet** (8.7).
- **The numbers of 8.9.**

## 13. Step 1 as built

What the command does, in one run: it takes the state directory's lock, reads the record and the balance, builds the private data, places every work item, and searches each model's missing rungs in the order of 8.1 until nothing is left or a stop holds. It writes appended lines to the record and nothing else in the data. It reads no page and changes no card, registry row or value. `--dry-run` builds and plans, then searches nothing, reads no balance and writes nothing to the data.

The command has two more subcommands: `worklist --data-dir D [--date DAY]` prints the work list as one JSON line, and `digest --data-dir D --out FILE [--date DAY]` writes the weekly page (section 15). Both search nothing. The work list names models, so its output is private.

The calls made while planning step 1:

1. **One open search for each model, as well as the limited ones.** The `discovery` search (`"{name}" {lab} official documentation`) has no site terms. Its results outside the lab's locations are never candidates. They are recorded as `new_host`, so a person can see official hosts that are not registered, and so the hosts with no terms class are listed. A lab with no location, or none on a classed host, gets only this search.
2. **The weights-host rung is left out.** The gate refuses that kind of page as not first-party today, so the loop would find pages it could never read. It can be added when the gate changes.
3. **Shared hosts.** On a host that several labs use, a lab's own pages are the ones under its organisation's path. `registry/fill-loop.yaml` lists four shared hosts: `huggingface.co`, `github.com`, `raw.githubusercontent.com` and `arxiv.org`. arXiv has no path of a lab's own, so no lab has a location there and no search is limited to it.
4. **No model chooses pages in step 1.** Code keeps the first three allowed addresses of a search, in the search's own order. A model would spend reader quota for little gain before anything is read.
5. **The record says whether a host is classed, not which class.** The gate decides what a class permits when it reads.
6. **Credits are counted by calendar month (UTC), and charged before each search**, so a run that is killed part way still counts each search it started, at the fixed charge of 2 at least. When a run is interrupted, what the tool had reported above 2 for the search in flight is counted, if the run already held that figure; a search interrupted while the tool still runs is closed with no figure and counts at 2. When a run is killed outright, nothing above 2 is counted for the search in flight (section 14).
7. **One pull request for the whole first pass, not one a week.** Nothing in step 1 needs a weekly review. The wrapper pushes the record's branch after each run as a backup and opens one draft pull request in the private data when the pass ends. The weekly pull requests, and the owner's review of the first four, start with step 2.
8. **The job runs the engine commit that the private data pins** (`.engine-pin`), so it builds the data with the same code as the data's own checks. After the engine pull request merges, one small data pull request moves the pin.
9. **A stopped loop opens one issue in the private data repository** after three failed runs in a row. A scheduled job cannot send a push notification; the repository's own notice stands in for it.
10. **The weekly page.** The wrapper writes it to a file after each run, and a person shares it privately. An unattended publish is not built in step 1.
11. **The reading limits come with step 2** (8 facts, 30 pages and 30 reader pairs a run, 12 requests to a host, 5 minutes a reader call, 40 fills waiting). Nothing reads in step 1, so they would be dead code now.

## 14. What the limits do and do not hold

This section is written from `scripts/fill_loop/run.py`, `record.py`, `limits.py` and `__main__.py`.

### Before every search

The run checks, in this order:

1. **Time.** If 5,400 seconds (`MAX_RUN_SECONDS`) have passed on the monotonic clock since the run began, no new search starts and the run stops with `time`. The balance read and the build before the first check count toward the 5,400 seconds.
2. **Credits in the run.** A search starts only if 40 (`MAX_CREDITS_PER_RUN`) less what this run has charged leaves at least 2 (`SEARCH_CHARGE`). Else the run stops with `credits_run`.
3. **Credits in the month.** A search starts only if 400 (`MAX_CREDITS_PER_MONTH`) less what the record charged in the run's month before the run began, less what this run has charged, leaves at least 2. Else `credits_month`.
4. **The balance floor.** A search starts only if the balance read before the first search, less what this run has charged, leaves at least 2 above 500 (`MIN_BALANCE`). Else `balance_floor`.

The first of the three credit limits that fails names the stop. A balance that cannot be read before the first search ends the run with exit 2, before any search. One search waits at most 120 seconds (`SEARCH_TIMEOUT_SECONDS`) for the tool; then the tool and its process group are killed and the search fails as `timeout`. A tool that has exited while a process it started still holds its output open is read as finished: that process is killed with the group and the output the tool wrote is used. When the output is held open from outside the group, the search fails as `timeout`.

### How a search is counted

A search counts once its `search_started` line is written. That line is written before the tool runs and carries `charged: 2`. The search then counts at the larger of that charge and the credits the tool reported, on its `search_done` or `search_failed` line. A reported figure is rounded up to a whole number; one that is not a finite number of zero or more is no figure. A search whose started line could not be written was not made and is not counted. When that line's write lands and its `fsync` fails, the record counts the search and the run's summary does not.

So every search counts at least 2, and a run makes at most `MAX_CREDITS_PER_RUN // SEARCH_CHARGE` searches: 20.

### What the limits do not hold

- **The time limit does not bound the run's length.** It is checked only before each search. The build before the first check has no time limit of its own; the balance read before it waits at most 120 seconds for the tool. Once the last check passes, one search and the closing balance read still run, the tool waited on for at most 120 seconds (`SEARCH_TIMEOUT_SECONDS`) each, besides the time to write the record and count the items.
- **A search the tool reports above the fixed charge.** The charge is known only after the search. When the record holds what the tool reported, a run can pass 40, the month 400 and the floor 500 by that one search's excess over 2, and the next check in that run stops it. Excess the record does not hold (the next point, and the interrupt and kill points below) is not counted at all, in that run or a later one. The balance floor reads the live balance at the start of each run, so it sees all spending on the account up to that read.
- **A record that cannot be written.** When only a search's `search_done` line is refused, a `search_failed` line holding the credits the tool reported takes its place, so the record holds them. If no closing line can be written for a search after its start line was written, the record holds that search at its fixed charge of 2. Anything the tool reported above 2 is then in the run's printed JSON line, and in the `run` line's `charged` if that line can be written; the month's count reads neither.
- **Nothing the tool says confirms the fixed charge.** A search counts at the larger of the fixed charge of 2 and the credits the tool reported, so a tool that reports no figure, or too small a one, is counted at 2 whatever it cost. The weekly page therefore compares, for each run that read the balance before and after, how far the balance moved with the credits the run charged (section 15). A difference shows a price the tool does not report; other spending on the account during the run shows there too.
- **The host's clock.** The run reads the wall clock once, at its start. The run's day, its month and the 90-day window in which a finished search covers its rung all come from that one reading; each line's `at` is that start plus the time elapsed on the monotonic clock. A wrong clock at the start dates the whole run wrongly, and nothing in the run can detect it. A finished search that a wrong clock dated ahead of today stays the newest for its model and rung until that date has passed: if it skipped an address as `host_unclassed` and the host has since gained a class, each run makes that search again until then, at the fixed charge and under the limits. The balance floor does not depend on the clock.
- **A run that crosses the end of a UTC month** checks its limits against the month it started in, and each line is counted in the month of its own `at`. So the charges it makes after midnight are counted in the new month without being checked against it. The new month's limit still holds unless the new month already held charges when the run crossed into it, which needs lines dated ahead by a wrong clock or a second run at the same time (next points).
- **The balance is read once before the first search.** Credits spent on the same account by anything else during the run are not seen by the floor.
- **An absent record reads as nothing charged.** A data checkout on a branch that does not hold `verification/fill-searches.jsonl` starts the month at 0 and searches every rung again; only the balance floor still holds. The run says so in one line on stderr.
- **A query string stays in an address.** It is part of the address a site serves, and dropping it would cite a different page, so it is written with the address; no search result is known to carry page text there. An escaped `#` before the first `#`, or a fragment directive (`:~:`) as written or percent-escaped, makes an address not plain, and the result is dropped.
- **A lab with many locations.** A query holds at most 500 characters. When a lab's site terms would make a query longer, the query holds the terms of the lab's leading locations, in the sorted order `locations` gives, as many as fit. The run says on stderr how many models were searched that way, and it exits 0. The lab's other locations are then reached only by the open discovery search, whose results are still judged against every location. A query that does not fit with one site term, because the model's name is very long, skips the model, and the run exits 2.
- **The lock holds one state directory.** Two runs given different state directories are not kept apart, and each checks the month against the record as it read it at its start.
- **An interrupt during a run.** An interrupt is Ctrl-C or SIGTERM. The `run` command handles SIGTERM only while `run_once` runs, and only when the signal had its default action: for that time it turns the signal into a Python exception. An interrupt while the command starts or parses its arguments is not handled: Ctrl-C ends with a traceback and another code, and SIGTERM has its default action. SIGTERM also has its default action while the JSON line is printed; the run has finished writing the record by then, and the JSON line may be absent. After the arguments are parsed, Ctrl-C, or SIGTERM while it is handled, ends the run with exit 2. Once the run has built the data and begun its searches, such an interrupt kills the search tool with its process group, closes the search in flight with a `search_failed` line holding the credits the tool reported (null when the tool had not returned), writes the `run` line with `stopped: error`, and prints the JSON line, so the record and the line hold the charge. What remains: a search interrupted while the tool runs is closed with no figure and counts at 2, whatever the tool charged; an interrupt that lands after the tool exited and before the run holds its parsed result loses what the tool reported above 2; an interrupt that lands while the tool is being started, or in the instant before its process group is killed, can leave the tool running in its own session, where it may still spend; a second interrupt while the first is being recorded ends the run with the lines written so far and may print no JSON line; and an interrupt before the searches begin (while the record or the balance is read, or the data is built) writes no line and prints no JSON line.
- **A run killed outright** (SIGKILL, a signal the command does not handle, or the machine going down) writes no `run` line. Each search it started is in the record at its fixed charge of 2 at least; the next run counts those charges and searches again the rungs that have no `search_done` line. For a search in flight only the `search_started` line is written, so anything the tool charged above 2 for it is in no record line, and the next run does not see it. A search child already started runs in its own session and may keep running after the run is killed, and may still spend. The weekly page shows such a run (section 15).

### Exit codes

The `run` command decides one of three codes:

- **0**: done. The run finished, stopped on a limit or on time, or had nothing to do. The one JSON line on stdout is its summary.
- **2**: a person is needed. A search failed; a model was skipped because its search words could not be made or its `registered` line was refused; the record, the balance read before the first search, or the data could not be read; the record could not be written; the state directory is inside the data directory, or is refused, or its lock file is a symbolic link (8.9); the arguments were bad, `--state-dir` included; stdout could not be written; or an unexpected error, or an interrupt the command handles (the interrupt point above). The record may hold this run's lines and must be kept: it is the only account of the credits charged. A caller counts it as a failed run. The JSON line may be absent, so a caller reads it only on exit 0.
- **4**: another run holds the lock. This run searched nothing and wrote nothing.

A process killed by a signal ends with another code, which `main` cannot decide because no Python code runs then. A caller must treat any code other than 0, 2 and 4 as a failed run.

### The `stopped` value

The `run` line's `stopped` is null when no stop held: the run went through every model it planned to search, or had none. That includes a run that skipped models because their search words could not be made or their `registered` line was refused; such a run exits 2, and the weekly page counts it as finished. Otherwise `stopped` is one of `record.STOPS`: `credits_run`, `credits_month`, `balance_floor`, `time`, `search_failed` and `error`. `error` means the run ended on an error or was interrupted, and needs a person. When the `run` line can be written, it still holds the searches the run made and their charge.

### Standard output and standard error

While the run works, everything it would print to stdout, including anything a child process writes to descriptor 1, goes to stderr. Stdout holds only the one JSON line, with the keys `run`, `searches`, `charged`, `stopped` and `items`. The lines the command writes to stderr hold counts, limit names, type names, field names and line numbers only, but the engine's own build may write model names there. So a caller keeps the error stream in a file only its own user can read, and never copies it anywhere else.

## 15. The weekly page

`python -m scripts.fill_loop digest --data-dir D --out FILE [--date DAY]` (`scripts/fill_loop/digest.py`).

- **What it is computed from**: the private build (the work list, the labs' locations, the terms classes), `registry/fill-loop.yaml` and the record's lines, for the day `--date` (default: today, UTC). It searches nothing and reads no balance.
- **What it writes**: nothing but its `--out` file, apart from the build's temporary directory, which is removed. The file is created with mode 0600 beside the target and renamed over it, so an old page is replaced whole. The command refuses an `--out` inside the engine checkout or the data directory, and then writes nothing. It prints the items' counts by state as one JSON line on stdout. It exits 2, writing nothing, when `--out` is refused, the record cannot be read, the data does not build, the page cannot be made or the page cannot be written.
- **Private**: run on real data, the page names models, labs and hosts. It must never be committed to a repository, and it is shared only privately. The command keeps it out of the two checkouts it knows; anywhere else that rule is the caller's.

Its sections, in order:

1. **Items by state**: the count of every state, then the `resting` and `blocked` items, each with its model, fact, row, the build's reason and the block reason.
2. **Blocked items by reason**: the count for each of the six reasons.
3. **Lineup ids with no card.**
4. **Labs with no first-party page registered**, each with its count of items.
5. **Hosts found for a lab and not registered for it**: hosts that searches judged `new_host` for a lab's model, less those that are now the host of one of the lab's locations; hosts with no terms class first, then by the number of models, then by name. Then the count of addresses whose host is not shown.
6. **Where each lab publishes**: each lab's locations, each marked classed or not; then the shared hosts that need a rule, and the shared-host prefixes that more than one lab gives.
7. **Candidates by fact**: for each searched fact, the items with a new candidate, the count of new addresses and the count of known addresses on a classed host, each address counted once.
8. **The first pass**: search steps done of the total, in all and by lab.
9. **Credits charged in the month**, of 400: the last balance read, marked when it is the one read before the run; the searches whose reported credits differ from their charge, and the difference; the searches cut off before their end, and the credits they are counted at; the runs of the month whose balance, read before and after, moved by other than their charge, of the runs with both readings, and the difference.
10. **Runs in the 8 days to the day**: the count by how each ended (finished, stopped by each value of `record.STOPS`, or ended without a `run` line); the runs that ended on an error and those with no `run` line, by run id and start; the days before the page's day on which the record holds no line; and the last run.

A host from the record is printed only when `https://<host>/` passes the record's plain-address rule; the others are only counted. The page prints no query and no address from the record. A run is dated by its first line in the record. A run with no `run` line, killed or still going, is counted under "ended without a run line", and it can be the last run. A run that ended before it wrote any line (at the balance read, on a record it could not read, on data that did not build, on a refused state directory or on a held lock) is not a run on the page. Its night is named under "Days with no run in the record": each of the seven days before the page's day, from the day of the record's earliest line on, on which the record holds no line. The page's own day is never named there, because its run may be still to come; the next page covers it. The window is eight days so that a run made on a page's day after the page was written is on the next week's page; a run on that day can be on both. "The last run" and "last balance" both follow the order of the lines in the record.
