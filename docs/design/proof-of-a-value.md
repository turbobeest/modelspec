# Design: proof of a value

Status: adopted on 2026-12-09 (MODEL-646). It is being built in phases, the steps of section 10. Phase 1 (step 1) is built: the registry holds the rules as data, and nothing outside the loader and its tests reads them. Everything else in this document is designed and not built yet. Section 13 says exactly what exists.

It is the second of three designs. The first is `docs/design/not-applicable-state.md`. The third, still to come, covers where to look, when to stop looking and what to read next.

## 1. Why

A trial filled "not disclosed" facts through the engine's two-reader gate. It showed five things.

- **Two readers who agree are not proof.** They agreed on values the page does not state: a "no" read from silence, an empty list, and an abbreviated size read as a binary multiple.
- **A ruled convention cannot reach the readers.** A reader is shown the fact's definition and nothing else. A ruling changes nothing that a reader is shown.
- **A miss locks the fact.** After a split, the engine accepts no new read of that fact in its epoch, on any page.
- **Readers are not stable.** A reader can change its answer on the same page moments later.
- **A check written outside the engine does not hold.** A write guard built around the gate did not tie the quoted words to the page the gate had read.

## 2. The engine today

- The reader prompt (`decision/cited_reader.py`, template `cited-reader-prompt@1`) is built from the URL, the fact's definition, the model's name and the page. The page is one string with every line break folded away. The answer is exactly `{"value": ...}`.
- A value is checked for its type only.
- At most three attempts are allowed for one model and fact in an epoch, counted across every page (`MAX_ATTEMPTS`, `decision/cited_change.py`).
- The gate keeps no copy of any page it reads.
- No engine command writes a card fact after an agreement. A data change writes it by hand (`docs/handoff/README.md`).
- Before this design's step 1, no mechanism held a convention that covers many facts; conventions were prose in `docs/handoff/README.md`. Step 1 added the registry records of section 9.2, and nothing outside the loader and its tests reads them.

## 3. Decisions this design rests on

Four conventions, ruled on 2026-12-09 and recorded under MODEL-646:

- **R1**: An abbreviated size is decimal, so 32K means 32,000 tokens and 1M means 1,000,000 tokens.
- **R2**: A "no" needs the page to say the model lacks the feature; a page that does not mention the feature states nothing.
- **R3**: A request parameter that turns thinking or reasoning on and off is an effort control.
- **R4**: The release date is the date the lab itself gives for the model's release, never a cloud provider's or reseller's date.

These sentences are the registry's own text (section 9.2), word for word.

Two standing rules in `docs/handoff/README.md` also bind:

- Rule 15: a value on a cite-only page changes only when two blind readers of different families agree.
- Rule 16: when no engine reader can read a fact, extend the engine's readers first, and add no new verification kind or contract field.

The approach is "readers quote, code decides" (section 8, approach 2).

## 4. Goals

1. A value enters only with proof: the page's own words, checked by code against the page the reader was shown, and read into a value by code under registered rules.
2. A convention is data. It is written once in the registry with its ruling reference. The reader's instructions and the code check both come from that one record.
3. One ruling covers every fact it applies to. Nobody rules fact by fact.
4. A reader that cannot find the words does not lock the fact.
5. The engine writes the fact. No tool outside it can.
6. Nothing already recorded is rewritten, and every fact already filed stays valid.

## 5. Non-goals

- **Where to look, when to stop looking, and what to read next.** Search records, the rule for recording "not disclosed", return visits and the work queue belong to the third design.
- **Which hosts may be read.** Some official hosts have no terms class yet. Classing a host is a separate decision.
- **Facts outside the ten of section 9.1.** Prices, offerings, benchmarks, speed, licence facts, and facts whose value is read from an absence (handoff rules 12 and 13) keep today's path unchanged.
- **A new verification kind or contract field** (rule 16). A fill stays a cited change or a correction, as today.

## 6. What would make this a failure

- **Code that guesses.** When the words allow two readings, the result is "cannot tell", never a value.
- **Words kept from a page we may not copy.** From a cite-only page, of a quoted span, nothing but its line number and length may be stored: no words and no hash, because a short span's hash can be guessed back to its words.
- **A weaker test than today's.** Two blind readers of different families still read every fact.
- **A rewritten log line**, or a fact filed under the old rules that stops validating.
- **A broken build on the day a new epoch opens** (section 9.11).

## 7. Constraints

- The attempt log, the refusal log, the ruling log, the held list and the queue events are append-only. Rulings and held listings point at log lines by content hash.
- `decision/held_list.py` (`_gate_shaped`) pins the exact shape of a filed block and its template.
- A new epoch opens through a fact's `epoch_versions` entry in `registry/facets.yaml`. The loader (`decision/registry.py`) requires each entry to name a definition version from 2 up to the fact's `definition_version`, with versions and days both rising. Whoever opens an epoch names a `since` day later than every record of the old epoch.
- `epoch_problem` (`decision/quarantine_clearing.py`) fails a block when its epoch records a disagreement: a complete attempt that did not agree, or a recorded answer on another value. A split that a later complete attempt by a changed reader pair set aside does not count. The build applies this test when it clears a verdict, admits a retained-page correction or confirmation, or admits a reconfirmation; it does not apply it to every filed block.
- A held listing resolves only while its evidence line is in the fact's current epoch, and one that does not resolve fails the build (`decision/held_list.py`, `decision/snapshot.py`).
- `docs/design/cite-only-sources.md` forbids keeping page bytes, text or quotes from a cite-only page.
- The public repository's frozen data image cannot change.
- `decision/registry.py` is vendored into the API Worker and loads when an isolate starts. Registry code imports no new module and never reads today's date.
- No public contract major moves. The registry's `schema_version` went from 4 to 5 in step 1.

## 8. Approaches considered

1. **Rules in the reader's instructions only.** The convention text is added to the fact's definition, which already reaches the prompt. Cheap: a registry change and a new epoch. But the prompt already says "never guess" and readers guessed. Nothing proves the page states the value, and an unstable reader stays unstable.
2. **Readers quote, code decides** (chosen). The reader's job shrinks to finding the words. Code checks that the words are on the page and reads them into the value. A ruling becomes a rule in code, applied the same way every time. Cost: a new answer shape and template, a version-aware block shape, an engine writer, and new epochs.
3. **More readers that use no model.** The engine already has table, label and model-card readers. They are the most trustworthy, but each page layout needs its own reader, and they abstain on anything unusual. They stay first, as rule 16 says. Approach 2 reuses their parsing helpers for the pages they abstain on.

## 9. The design

### 9.1 Which facts move

The template is chosen per fact. A fact moves to the new template only when code has a rule for its type and a new epoch is opened for it. Every other fact, and every other flow that uses the gate (offerings, prices, benchmark readings), stays on template `@1`, unchanged.

Version 1 moves ten facts:

| Type | Facts |
|---|---|
| Token counts | `model.context_window`, `model.max_output_tokens` |
| Yes/no features | `feature.tool_calling`, `feature.structured_output`, `feature.streaming`, `feature.batch`, `feature.effort_controls` |
| Dates | `model.release_date` |
| Sets from a fixed vocabulary | `model.input_modalities`, `model.output_modalities` |

An epoch never holds lines of both templates. A re-read epoch that already holds `@1` lines finishes under `@1`.

Built in phase 1: the ten facts carry their proof blocks. No fact has moved; that needs the epochs of section 9.11.

### 9.2 Conventions, proof blocks and relations in the registry

Built in phase 1, as data. `registry/facets.yaml` holds three records. Its header documents each key.

**Conventions** (top-level `conventions:`). Each has an id, one sentence for the reader's instructions, the id of a rule that code is to implement, and its ruling: `ruling: {by, "on", ref}`. `by` must be an owner listed in `decision/owner_ruling.py` (`OWNERS`), `on` is the ISO day of the ruling, and `ref` names where it is recorded. The registry holds R1 to R4 (section 3), with the rules `decimal_abbreviation@1`, `no_needs_denial@1`, `thinking_switch@1` and `lab_release_date@1`. Nothing exports them: `/v1/vocabulary` does not include them.

**Proof blocks** (`proof:` on a fact). A block says how a reader's quote is read into the fact's value:

| Fact | `opens` | `rule` | `conventions` | Limits |
|---|---|---|---|---|
| `model.context_window` | 3 | `tokens@1` | R1 | 1,000 to 100,000,000 |
| `model.max_output_tokens` | 2 | `tokens@1` | R1 | 100 to 10,000,000 |
| `feature.tool_calling` | 2 | `yes_no@1` | R2 | |
| `feature.structured_output` | 2 | `yes_no@1` | R2 | |
| `feature.streaming` | 2 | `yes_no@1` | R2 | |
| `feature.batch` | 2 | `yes_no@1` | R2 | |
| `feature.effort_controls` | 2 | `yes_no@1` | R2, R3 | |
| `model.release_date` | 2 | `date@1` | R4 | not before 2015-01-01 |
| `model.input_modalities` | 2 | `set@1` | | |
| `model.output_modalities` | 2 | `set@1` | | |

Every block also lists `labels`, the words a page uses for the fact. A set block adds `io` (the words that say input or output), `values` (each allowed value with the words that name it) and `kind_labels` (model-type phrases, such as "embedding model", that alone tell nothing). Its `labels` repeat its `io` words.

`opens` is the definition version whose epoch turns the block on. Each is the fact's `definition_version` plus one, so every block is pending until that epoch opens (section 9.11). `Registry.proof_open` reads it. `proof_open` says the block has its epoch, not that a record falls in it: a record is read under the block only when its own epoch root is `def<opens>`, and an epoch entered with a later `since` day makes `proof_open` true before any record falls in it.

**Relations** (top-level `relations:`). One: `model.max_output_tokens <= model.context_window`, for two values of one model.

Adding a convention is a reviewed change that carries its ruling reference, raises the fact's `definition_version` and adds an `epoch_versions` entry (section 9.11).

Not built yet (section 10, step 3): the convention sentences enter the `@2` prompt only, and the `@2` prompt hash covers them. They are never appended to the definition every reader sees (`facet_definition` in `decision/cited_reader.py`), because that would change today's `@1` prompts. A test pins that definition's hash for the ten facts.

### 9.3 What the reader sees and answers

Not built yet (section 10: the page as lines in step 2, the template in step 3).

Template `cited-reader-prompt@2`. Template `cited-reader-prompt@1` stays exactly as it is.

- **The page is shown as lines.** Block elements and table cells start a new line, and a table row keeps its cells in order. `visible_text` in `scripts/fresh_cited_read.py` does not keep lines today: it turns a block tag into a space and skips the page title. Its parser is the starting point, not a ready reader. The page hash used to detect a changed page stays the one in use today.
- **The reader is asked for the words, not the value.** The answer is exactly `{"quote", "support", "value"}`:
  - `quote`: words copied from one line that carries the value, at most 300 characters. `null` when the page does not state the fact.
  - `support`: at most two more lines that the quote needs to be understood. Version 1 allows two kinds: the header row of the quote's table, and the nearest heading above the quote.
  - `value`: the reader's own reading. It is logged and compared, and it never decides.

### 9.4 The code check

Not built yet (section 10, step 2). The rule names it will implement are fixed now: `PROOF_TYPE_RULES` and `PROOF_CONVENTION_RULES` in `decision/registry.py`.

For each reader's answer, in order:

1. **Every span is on the page.** The quote and each support line must occur in the page as that reader was shown it, after folding case, spacing and typographic quotes (`fold` in `scripts/fresh_cited_read.py`). If not: "no proof".
2. **The support is bound to the quote.** A header row must be the header of the same table, and the label is then read from the column the value sits in. A heading must be the nearest one above the quote. Anything else: "cannot tell".
3. **The words are about the fact.** The quote, or the bound header cell, holds one of the fact's registered `labels`.
4. **The words are about the model.** The quote, a support line or the page's title names the model by one of its names: its display name or the last part of its id. A span that names a different model and not this one is "no proof". No new field on a source is needed. The card has no alias list; one would be a later change of its own.
5. **Code reads the value from the quote**, by the fact's rule and conventions:
   - **Clauses.** A clause ends at `;`, at a comma followed by a space, or at the words "but", "while" or "whereas". In a sentence, a number counts for the fact only in a clause that names the fact.
   - **Token counts** (`tokens@1`). A number printed in full is itself. An abbreviated count is the decimal multiple (R1). When both appear, the full number wins. Numbers with another unit are set aside. More than one candidate left: "cannot tell".
   - **Yes/no features** (`yes_no@1`). "Yes" needs the feature named with no denial in the same clause; a thinking on/off parameter counts for effort controls (R3). "No" needs a denial of the feature in the same clause (R2). A complete capability list is not a route to "no" in version 1 (section 11).
   - **Dates** (`date@1`). Exactly one full date; the year may come from a bound heading. For a release date the quote must also hold release wording, and the source must be registered as the lab's own (its publisher is the model's lab), never a cloud provider's or reseller's (R4).
   - **Sets** (`set@1`). Each value needs one of its registered words in the quote, and the quote or its bound header must say input or output (`io`). A model-type label alone (`kind_labels`) is "cannot tell" until a convention covers it.
6. **Sanity.** The value must fall in the fact's registered limits, a date may not be in the future, and registered relations must hold. A failure is a logged refusal with its reason. It does not lock the fact. It is cleared by a reviewed change to the registered limits, or the fact stays unfilled.

A reader's result is `proved`, `silent` (a `null` quote with a `null` value) or `failed`. A failure's reason is `no_proof`, `cannot_tell` or `sanity`. Each is logged with its reason. Together they are the list from which the next conventions and binding rules are written. Version 1 will refuse some true values, by design.

### 9.5 Outcomes

Not built yet (section 10, step 4).

Two blind readers of different families, as today. The outcome is written on the attempt line as `outcome`:

| Reader A | Reader B | `outcome` |
|---|---|---|
| proved, value v | proved, value v | `filed` |
| proved, value v | proved, value w | `conflict`: held for a ruling |
| proved, value v | silent or failed | `found_by_one`: not filed (section 9.7) |
| silent | silent | `silence` on this page |
| any other pair | | `not_found`: no effect |

- A value with no valid quote counts as failed, never silent. Two guesses are therefore never a value.
- When the reader's own `value` differs from what code reads, code's reading stands and the difference is logged.
- An agreed silence keeps exactly today's effect: it can confirm a fact already filed as "not disclosed", and it files nothing new. A failed proof is never silence.

### 9.6 What a miss does

Not built yet (section 10, step 4).

Today any complete attempt that did not agree blocks every later read of that fact in the epoch, and the build fails a block filed after one where it applies the epoch test (section 7). Under the new template:

- **Only a conflict blocks**: two proved values that differ, in one attempt or across attempts and pages, in the fact's epoch. It blocks at the gate and in the build's epoch test.
- **Found by one, not found and silence do not block**, at the gate or in the build. A proof found later on the same page or on another page files normally.
- **The limit moves from the fact to the page**: at most 2 reads of one page (URL) for one fact in an epoch, and at most 5 pages for one fact in an epoch. Both are constants in code, planned for `decision/proof_gate.py` (`MAX_PAGE_READS`, `MAX_PAGES`). No limit is read from the environment, a file or an argument. `MAX_ATTEMPTS = 3` stays for every `@1` epoch.
- **A reader that never answered is not a read**, and does not count toward the page limit.

This changes the attempt limits set earlier (MODEL-552, MODEL-573). Those limits stop a re-run from reading again until two readers happen to agree. With proof, a value cannot be reached by chance agreement, because each reader's words must be on the page and carry the value under a rule.

### 9.7 Found by one

Not built yet (section 10, step 4).

When one reader proves a value and the other finds nothing, the pair reads the page once more, blind. If it is found by one again:

- The reader that missed is shown the page, the proved quote and the fact's definition, in the same call and in memory, and is asked one question (template `cited-confirm-prompt@1`): do these words state this fact for this model, yes or no?
- A yes files the value. The confirmation is its own log line, written after the second read; no earlier line is marked or rewritten. The card's block says "found by one, confirmed". A no leaves the value unfiled.

This step is not blind, so it changes handoff rule 15 for these facts.

### 9.8 What is stored

Not built yet (section 10, steps 3 and 4).

- **Attempt log, every host**: per reader, each span's line number and length, the result of each check, the rule that read the value, the value code read, and the reader's own value. Never the words. The log can never be edited, so it holds no page text from any host.
- **Span hashes**: a span's `sha256` (of the folded text) is logged only for a page whose host lets us keep copies. A short span's hash ("Yes", "128K") can be guessed back to its words, so a span hash from a cite-only page counts as keeping the words.
- **Card, page we may keep**: the filed block also holds the quoted words, so a person can review a fill by reading it.
- **Card, cite-only page**: line numbers and lengths only. The check runs in memory on the page as fetched, and the words are dropped.
- No page bytes or text are written anywhere else. A logged proof is shown again only by fetching the page again and finding the lines, on screen: by hash on a page we may keep, by line number on a cite-only page. If the page has changed, that is said.
- Relaxing this for cite-only pages is the owner's decision, taken with counsel.

### 9.9 The engine writes the fact

Not built yet (section 10, step 4).

One engine command, planned as `scripts/prove_fact.py`, reads the page, proves the answers, logs the attempt and writes the card fact with its block. Only it writes such a block. The build and the site loader bind every block filed under the new template to its logged agreement, on both kinds of page, and refuse a block that names no logged agreement. They bind a block's quoted words to its line only on a page we may keep. No hand-written or outside-written fact under the new template can pass the build.

- A proof may change a value already filed as known. The previous value is recorded beside the new one.
- The writer refuses a fact that has no row on the card. The row is added by a data change first.

### 9.10 Conflicts and rulings

Not built yet (section 10, step 4).

A conflict is the only outcome that needs a ruling. A ruling picks one of the two proved values, with a ticket, as today. The ruling step shows both lines by fetching the page again (section 9.8). If a line is no longer on the page, the conflict is stale. The gate records that from its own fresh read, as a log line, and the fact is read again. No tool outside the engine says a conflict is stale.

For a plain fact, splits logged under `@1` need no ruling under this design: once the fact's new epoch opens they no longer apply, and the fact is read again. Until then the `@1` ruling step works as it does today. A fact that already carries an old cited-change block sits in its re-read epoch, which an `epoch_versions` entry does not move. Such a fact finishes under `@1` (section 9.1) or goes to a ruling.

### 9.11 New epochs and the held list

Not built yet (section 10, step 6).

Each of the ten facts gets a new `definition_version` and an `epoch_versions` entry. That version equals the fact's `opens`, which turns its proof block on. On the entry's `since` day every plain fact of that kind moves into the new epoch. A held listing resolves only while its evidence line is in the fact's current epoch (section 7), so a listing on such a fact may stop resolving, which fails the build.

Whether a held listing can stand across an epoch opening has not been tested. The acceptance run (section 10, step 5) tests it: it opens each type's epoch on its scratch copy, builds, and counts the listings that stop resolving. If the count is not zero, a transition rule is built before step 6.

Either way, an engine change that opens an epoch names a `since` day in the future. The data change for that type, which reads its held facts again under the new template and lists each again or releases it, is reviewed and green before that day. Facts move one type at a time, never all ten at once.

### 9.12 What stays valid

Not built yet (section 10, step 3).

- Blocks filed under `@1` keep validating through a version-aware path in `decision/held_list.py` and the other readers of the block shape (`decision/reconfirmation.py`, `decision/retained_correction.py`). A record keeps the epoch its own agreement reached, as today.
- No old log line gains a key. New lines carry the new fields.
- The deterministic readers in `decision/verify.py` are unchanged and still run first. Their helpers (`parse_quantity`, `_parse_date`, `_feature_state`) are reused by the code check.

## 10. Order of work and tests

1. Registry: the conventions, the proof blocks with their labels and limits, and the relation, with the test that ties registry and code rule names together. No behaviour change. **Built.**
2. The page as lines, and the code check on those lines as a library with no reader attached, tested on a fixed corpus of invented page text built from the classes of mistake in section 1.
3. Template `@2`, the attempt log fields and the version-aware block shape. Still no fact uses them.
4. Two pull requests, in this order: first the gate outcomes of 9.5, the blocking rule and limits of 9.6, the confirmation step of 9.7 and the build's epoch test; then the engine writer of 9.9.
5. An acceptance run outside public CI: the trial's facts are read again through the new gate on a scratch copy of the data, with the logs written to the copy. On the same copy it opens each type's epoch, builds, and counts the held listings that stop resolving (section 9.11).
6. Token counts move first: the engine change that opens their epochs, then the data change that re-reads their held facts. Then yes/no features, dates and sets, each the same way.

The bar for the acceptance run:

- none of the values withdrawn as wrong after the trial is filed;
- every value that is filed equals the value an independent check confirmed on the live page;
- for each of the trial's fills, either it files again or the log names the reason it did not. The count is reported, and it is not a pass mark.

Tests that must exist:

- every wrong input in the corpus gives "no proof" or "cannot tell", never a value;
- every rule: at least one case that files, one that refuses, and one with two readings that gives "cannot tell";
- a cite-only read writes no page words and no span hash anywhere, and the attempt log holds no words for any host (a test that greps what was written);
- a block filed under `@1` still validates; a mixed log of old and new lines loads; a block under the new template that names no logged agreement fails the build;
- the outcomes of 9.5, and that only a conflict blocks, at the gate and in the build;
- on the day an epoch opens, a held listing that was read again resolves, and one that was not fails the build. The build's message gives counts only, because the build also runs in public CI. Naming the listings is the job of a tool that runs only on the private data.

Tests never call a model, a vendor or the network.

## 11. Decisions

- **A miss is not a lock** (section 9.6). Only two proved values that differ block a fact, and the attempt limit moves from the fact to the page.
- **Found by one** (section 9.7). After a second blind read, the reader that missed may confirm a proved quote with a yes or no.
- **Ten facts in version 1** (section 9.1). Everything else keeps today's path.
- **A complete capability list is not a route to "no" in version 1.** It would need a registered statement that a page is a lab's complete capability list for a model. Until then a "no" needs the page's own denial.
- **Words are kept on the card only for a page we may keep**, and never in the log. From a cite-only page, of a quoted span, nothing but its line number and length is kept (section 9.8).
- **The engine writes card facts** (section 9.9).
- **Opening the epochs means reading the held facts again** (section 9.11), one type at a time.
- **A sanity failure refuses the value and locks nothing** (section 9.4, step 6).
- **Version 1 refuses some true values.** A date in a byline apart from the release sentence, and a date from a list of posts, have no binding rule yet.

Open, outside this design: a convention for model-type labels, and the facts of section 5's non-goals.

Calls made while planning:

1. Conventions reach only the new template (9.2).
2. A fact's proof block is pending until its epoch opens; step 1 ships all ten with the version that will open them (9.2, 9.11).
3. The page as lines is built with the check, not with the template (10).
4. Step 4 is two pull requests (10).
5. The "found by one" confirmation is its own log line (9.7).
6. A stale conflict is recorded by the gate (9.10).
7. Agreed silence keeps today's effect (9.5).
8. How a clause is cut (9.4).
9. A model's names: its display name and the last part of its id (9.4).
10. The first label words and limits are in the registry (9.2).
11. A reader that never answered is not a read (9.6).
12. The build's message on an epoch-opening day stays counts only (10).

## 12. Left to the builder

- How a model's name is matched in a span, provided the corpus passes.
- How a table's header row and a heading are recognised in the line-keeping text.

Phase 1 settled the field names, the label words for each fact, the first limits and the relation (section 9.2).

## 13. As built: phase 1

What exists now:

- **The loader** (`decision/registry.py`) reads three new records: `Convention`, `Relation` and `ProofSpec` (as `Facet.proof`). `Registry.conventions()` gives the conventions by id in file order, `Registry.relations()` the relations in file order, and `Registry.proof_open(facet_id)` whether a fact's block is open. The registry `schema_version` is 5, and 4 is refused. A load that no other load overlaps parses each registry file once.
- **The loader refuses**, with every problem reported in one error: an unknown key in a proof block, a convention, a ruling or a relation; `opens` below 2, or a block that is neither pending nor open with its epoch; a rule outside `PROOF_TYPE_RULES`, or one whose kind is not the fact's; `tokens@1` on a fact whose unit is not tokens; a `proof:` key with no value; a proof that names a convention that is not registered, or names one twice; a convention id registered twice, or a convention whose rule is outside `PROOF_CONVENTION_RULES`; a ruling by someone outside `OWNERS`, a ruling day that is not an ISO day; a ruling key that YAML reads as a boolean (a bare `on:`, `yes:` or `true:`), since the day's key is written `"on":`; empty `labels` or `io`; a set value with no words, or `values` that are not exactly the fact's allowed values; `minimum` not below `maximum`; a limit, `not_before`, `io`, `values` or `kind_labels` on a rule they do not belong to; a proof on a fact whose subject is not a model, or on an identity fact, a computed fact (one with `computed_by`) or a licence fact (an id starting `licence.`); a relation whose operator is not `<=` or whose two facts are not both `tokens@1` proofs, a relation of a fact to itself, or a relation written twice. No check compares with today's date.
- **The registry holds** R1 to R4, the one relation and the ten proof blocks of section 9.2.
- **All ten blocks are pending.** Each `opens` is its fact's `definition_version` plus one, so `proof_open` is false for each. No epoch has moved: `model.context_window` stays at definition version 2 and the other nine at 1.
- **No response, schema or page changes.** Nothing outside the loader and its tests reads the three records. The definition each reader is shown is unchanged, and a test pins its hash for the ten facts. The generated schema and OpenAPI files are unchanged.

Everything else in this document is not built yet.
