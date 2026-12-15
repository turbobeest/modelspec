# Design: a "not applicable" fact state

Status: adopted by the owner on 2026-12-09. It is being built in six pull requests, MODEL-636 to MODEL-641, and this document arrived with the first. Until the fourth merges, the service does not send the state. Since MODEL-640 the registry's table holds the version 1 pairs of section 8.1.

It follows `docs/design/class-and-null-semantics.md` (MODEL-97, MODEL-98), which did the same job for the old card fields and never reached the decision engine.

## 1. Why

Some facts cannot exist for a kind of model. An embedding model returns a vector, so it has no tool calling, no token stream and no maximum output length. Today the engine stores these facts the same way as facts nobody has found: as "not disclosed", or as nothing.

What that does today:

- **Customers see a gap that can never be filled.** A comparison shows "not disclosed" for an embedding model's maximum output.
- **A requirement gives the wrong answer.** Tool calling is a capability fact, and the engine's rule for a capability fact with no value is to list the model under "may qualify" (`decision/filter.py`, `_unknown_disposition`). So a request that requires tool calling lists embedding models as "may qualify", for ever.
- **Research time is wasted.** Readers are sent to look for facts that have no answer.
- **Gaps are overstated.** On the 44 lineup models, 40 of the 327 "not disclosed" facts are of this kind (12%).

## 2. What the owner decided

Decided on 2026-12-09:

1. "Not applicable" is a state in the contract, part of the analysis, never a null.
2. If someone asks for something specifically and it does not apply to a model, the answer for that model is "not applicable".
3. If someone prefers something and it does not apply, the model may still be the preferred model, and the text says what is delivered.

Proposals he approved the same day:

4. The state is derived when the data is built, from one table. It is never written on a card and never researched.
5. One shared check for fact states, used everywhere in the engine.
6. Ranking: a request that ranks on a single fact that does not apply to a model leaves that model out as "not applicable". In a weighted blend the model stays in and earns no credit for that part.
7. A preference that does not apply earns no credit, the same as for a model that lacks the feature. It is not treated as unknown.

Agreed after the question of how a stat is told "not applicable" from "not available":

8. A stat applies whenever a true answer could exist for the model, including "no", "none" or "unlimited". It is "not applicable" only when no model of that kind could have a value. A stat that no lab publishes is still "not available".
9. "Not applicable" is a rule a person writes once per stat and class. It is never a research result and never read from a blank. The fill loop may flag a stat it never finds for any model of a class; a person then rules, and the loop never marks it.

Everything else in this document is the builder's proposal. Section 11 records the calls made on the owner's behalf. One differs from the first proposal: the table is new and keyed on the verified class, and it does not extend the old field table (section 8.1).

## 3. Goals

1. `not_applicable` is a fifth fact state, next to `known`, `unknown`, `not_disclosed` and `requires_contract`. Decisions, comparisons, the CLI, the MCP server, the vocabulary and the site all show it.
2. It comes only from a rule about the model's class. No reader, agent or card can set it.
3. A hard condition on a fact that does not apply removes the model, and the reason given is "not applicable" with one sentence saying why. The model never appears in `may_qualify` for that condition.
4. A soft condition or preference on such a fact keeps the model in the ranking, gives it no credit, and labels it "not applicable" with no "unknown" warning.
5. A fact that does not apply counts as answered. No gap list and no fill queue names it.
6. No engine code can mistake the new state for unknown.

## 4. Non-goals

- **Applicability that depends on another fact.** Examples: whether a licence permits fine-tuning, on a closed-weights model (22 "not disclosed" rows on the lineup); expert counts on a model that is not a mixture of experts. These are real cases, and they need a second kind of rule ("does not apply when fact X is known to be Y"). They are left for a later design.
- **`not_offered`.** It stays a value on some price facts. It is a researched fact about one offering, not a rule about a class.
- **Benchmarks, capability estimates and class fit.** Whether a benchmark applies to a class is a different question with its own binding rule (no number orders one class above another). Nothing here changes it.
- **Stricter data-entry logic** (conventions enforced in code, quotes checked against the page). That is the next design. This one adds only the entry check in section 9.
- **The old field table** (`schema/applicability.py`). It keeps serving the model pages unchanged. See 8.1 for why it is not reused.

## 5. What would make this a failure

- **A wrong "not applicable".** It tells the customer there is nothing to know and stops research for good. So: when in doubt, the fact applies. And the build fails if any model holds a verified value on a fact the table says does not apply to its class.
- **A changed answer for a request that touches none of these facts.** Rankings, bands and scores for such requests must be identical before and after, apart from version fields.
- **The new state read as unknown somewhere.** About 25 places in the engine test `state != "known"` today.
- **A per-card switch.** Nothing a card author can edit without verification may turn a fact "not applicable".

## 6. Constraints

- Contract majors are the owner's (section 11, item 1). The rule: widening a field's range bumps that contract's major.
- Release tags are the owner's. The CLI on PyPI needs a release.
- The public repository holds a frozen data image that no pull request may change ("Data freeze"). The build must accept it as it is.
- Main deploys of the Worker embed the private data. No step may leave the private data unbuildable.
- Nothing private goes into the public repository. The table is class-level and public-safe; public text carries counts and field names only.
- The site and the Worker deploy from separate workflows. The deployed decide page refuses a decision whose major it does not know (`web/src/decide/adapter/contract.ts`), so readers must accept the new versions before the Worker sends them.
- Ranking floors, the neutrality commitment and `docs/legal/` are untouched.
- The state list is written out in four places today (`decision/model.py`, `decision/snapshot.py` twice, `decision/contract.py`) and once in the generated schema. It gets one definition.

## 7. Approaches considered

1. **Write it on every card.** A script adds "not applicable" rows to each card. Simple plumbing. But thousands of generated rows must stay in step with the rule, every rule change needs a data pull request, and a card can drift from its class.
2. **Derive it when the data is built** (chosen by the owner). One table; the build adds the facts for every model. All cards are covered at once, no data churn, nothing an agent can get wrong, and the entry check reads the same table. Cost: stale rows that cards already hold on these facts must be handled (section 8.2).
3. **Work it out only when answering.** No data change, but each of the 25 places would have to consult the table. Scattered logic of this kind is what fails today. Dropped.

## 8. The design

### 8.1 The table

The table is part of the registry: each fact in `registry/facets.yaml` may list the model classes it does not apply to, each with one plain sentence that customers see. This moves the registry schema from 3 to 4. The build and the published vocabulary already read the registry.

The key is the model's own `model.class` fact, and only when the build serves that fact as known. All 44 lineup cards hold it with sources.

That fact's check is weaker than a page read. One reader in `decision/verify.py` derives the class from terms in the model's name ("embedding", "rerank" and a few product names) and otherwise says text generator. So a second signal must agree: the class that `api/classes.py` (`class_for_model_type`) gives for the card's `model_type`. On the lineup the two agree on all 44 cards.

When the class fact is not known, or the two signals disagree, nothing is derived for the model and every fact applies. The build counts the disagreements. The card's `model_type` alone can therefore only switch "not applicable" off, never on. Reading a model's class from its own page is a later job under the proof-of-a-value design.

Why the old field table is not reused, as first proposed:

- It is keyed on the card's `model_type`, a field in the card's header that no check verifies. Editing it would switch facts off: the per-card switch this design rules out.
- It marks every type outside a set. That reading would call maximum output tokens "not applicable" for real-time audio models, which the engine classes as text generators.

Version 1, measured on the data of 2026-12-09:

| Fact | Does not apply to | Lineup rows that become "not applicable" |
|---|---|---|
| `model.max_output_tokens` | `vectoriser`, `orderer` | 8 |
| `feature.streaming` | `vectoriser`, `orderer` | 8 |
| `feature.structured_output` | `vectoriser`, `orderer` | 8 |
| `feature.tool_calling` | `vectoriser`, `orderer` | 8 |
| `feature.effort_controls` | `vectoriser`, `orderer` | 8 |

`vectoriser` is the class of embedding models (6 in the lineup) and `orderer` the class of rerankers (2). Total: 40 rows, every one "not disclosed" today, none holding a verified value. The sentence for all ten pairs: "this kind of model returns vectors or scores, not generated text".

On the repository's frozen public image (MODEL-640) the table displaces the same: 8 of the 44 lineup models are in the two classes (6 `vectoriser`, 2 `orderer`), and 40 card rows, 8 on each fact, all stored as `not_disclosed`. The build counts 0 class disagreements there.

Left out of version 1, each for a stated reason:

- **Decision models** (class `decider`). The class also holds routers, which write text. In doubt, the facts apply.
- **Context window** for classes that read no text, and **output speed** for classes that write none. No lineup model is affected.
- **Media generators, forecasters, simulators and the rest.** None is in the lineup. Each gets its rows by a reviewed change when its class enters.

How a stat and a class get into the table. A person asks three questions, in order:

1. **Could a true answer exist?** If the lab could truthfully state a value for a model of this class, the stat applies. "No", "none" and "unlimited" are values. An embedding model has no output token limit because it returns a vector, so no answer exists. Where the weights are hosted is published for 0 of the 44 lineup models, yet the weights sit somewhere, so it applies to all 44.
2. **Is the reason the kind of model, or the lab's silence?** Only the kind of model counts. For a yes/no feature the line is whether another model of the same class could have it: if one could, a model without it is "no" or "not available", never "not applicable".
3. **Does any model of the class hold a verified value?** If one does, the stat applies to the class (rule 4 below).

In doubt, the stat applies. A wrong "not available" costs a wasted search. A wrong "not applicable" hides a real gap and stops anyone looking.

Rules the table obeys:

1. A rule depends only on the model's class. (Kept from MODEL-97.)
2. A rule names classes one by one. Nothing is "not applicable" because it falls outside a set.
3. A class is named only when the rule is certain for every kind of model in the class. In doubt, the fact applies.
4. A (class, fact) pair that holds a verified value anywhere cannot be named. A test and the build both enforce it.
5. Every rule carries its sentence.
6. The table changes only by a reviewed pull request in the engine repository, and the pull request lists every card row the change displaces.

### 8.2 The build

When the snapshot is built, for each model whose class the table names (and for each of its offerings, if a rule ever names an offering fact):

- For every fact that does not apply, store the state `not_applicable` with no value, no sources, and the rule's sentence.
- If the card holds a row on that fact:
  - a verified `known` value is a build error. Either the table or the card is wrong, and a person decides.
  - any other row (not disclosed, unknown, held, quarantined) is replaced by the derived fact and counted in the build report.

This lets the frozen public image and today's private cards build unchanged.

An `unknown` fact is stored today as an absence. A "not applicable" fact must be stored as a fact, because it has to reach the answers.

### 8.3 Hard conditions

A test on a fact that does not apply to a model cannot be met by that model, whatever the form of the test.

- Every test on the fact gives "not applicable": comparisons (including `!=`), windows, `in` and `not in`, tests relative to another model or to the best, and `known()`.
- `not(...)` of "not applicable" is still "not applicable". This keeps `x != v` and `not(x = v)` the same, as they are today for unknown values.
- `all(...)`: fails if any part fails; otherwise "not applicable" if any part is; otherwise unknown if any part is unknown; otherwise passes.
- `any(...)`: passes if any part passes; otherwise unknown if any part is unknown; otherwise "not applicable" if any part is; otherwise fails.
- At the top level, "not applicable" removes the model. The elimination names the fact and carries the rule's sentence. It is distinct from a failed condition and from an unverified one.
- `unknown(pass)`, `unknown(list)` and `unknown(fail)` do not touch it: nothing is unknown. Such a model never goes to `may_qualify` for this reason.
- A customer who wants both kinds of model writes `any(model.class = vectoriser; feature.tool_calling = true)`.
- **Stated property: the two negated forms do not agree** (owner's ruling, 2026-12-09: the truth tables stay as they are). With fact A not applicable to a model and fact B unknown for it, `not(all(A; B))` eliminates the model as not applicable, while `any(not(A); not(B))` lists it under may-qualify (with `unknown(list)`, the default for a capability fact). With the same facts, `any(A; B) unknown(pass)` ranks the model. The reason: a negation never turns "does not apply" into a pass, so `not(all(...))` keeps the state `all` gave it; and `any` keeps a model while one branch is still unknown, so the unknown branch decides. No document or text may promise that `not(all(...))` and `any(not(...))` give the same answer. The filter tests pin all three cases.
- `relax` and `why_not` never suggest verifying such a fact. They say the condition does not apply to that class, and the only relaxation offered is to drop or scope the condition.

### 8.4 Soft conditions, preferences and objectives

- **Soft condition** `... soft(p)`: the model stays, the penalty `p` applies as for a model that fails the condition, and the entry is labelled "not applicable".
- **Preference**: status `not_applicable`, no credit, no `unknown_preference_value` warning.
- **`max` or `min` on one fact, and the first step of `lexicographic`**: a model the fact does not apply to is removed, whether the hard conditions kept its row or left it unknown (MODEL-649). It is reported as an elimination whose condition is the objective itself, with the "not applicable" reason. If the hard conditions kept rows and that removes every one of them, the decision is `no_feasible` and says the objective applies to none of them. If they kept none and that removes every row they had set aside, it says the same, unless removing a hard condition admits a row the objective can rank; `relax` then names that condition.
- **Later steps of `lexicographic`**: the model takes the worst place on that step.
- **`weights`**: that term contributes zero, for either direction. The contribution is labelled, and the row keeps a real score with no `missing_objective_value` warning.
- **`pareto`**: the model is worst on that dimension, labelled.
- **Normalisation**: such a row has no value, so it stays out of the fact's min–max range, as rows without a value do today. A test pins it.

### 8.5 The words

Each place below shows the fact's label and the rule's sentence:

- an elimination: "Tool calling does not apply to this model: this kind of model returns vectors or scores, not generated text."
- a preference on the picked model: "Tool calling does not apply to this model, so it earned no credit for that preference."
- a comparison row: "Not applicable: this kind of model returns vectors or scores, not generated text."

### 8.6 The contract

- **Comparisons.** The fact `state` gains `not_applicable`. A fact in that state carries the rule's sentence, and never a value or sources.
- **Decisions.** A decision has no per-fact state today; a missing value is listed under `unknown_facets`. Facts that do not apply get their own list beside it, with their sentences, and never appear under unknown.
- **Eliminations.** Today "unverified" is text added to the condition. "Not applicable" is added the same way, and the elimination also names the facts in a field of its own, so a program need not parse the text.
- `PreferenceStatus` gains `not_applicable`. Objective contributions gain the label.
- **Vocabulary.** Each fact lists the classes it does not apply to, with the sentence, so a client can know before asking. Its coverage count leaves those models out (MODEL-649).
- **Versions.** Decision contract 2.21 to 3.0; model comparison 1.3 to 2.0; registry schema 3 to 4. The bounded response moves 1.5 to 2.0, because `preference_status` widens there too. The card export schema does not change. The fields and texts as built are in `docs/decision-contract.md`, section "Facts that do not apply".
- The schema file, the OpenAPI file, the MCP version file and the web fixtures are regenerated with the change, with change-log entries.
- New guard: a test that fails when an output enum in the generated schema gains a value without a major bump. Today nothing catches a forgotten bump.

### 8.7 Clients

- **Site**: the decide page and comparison pages show "Not applicable" with the sentence. In the decide page's check list a condition on such a fact carries its own mark, "does not apply" (MODEL-649). The facet board and the coverage panel can tell that a fact applies to no model only from a vocabulary that carries counts (`of`); the display vocabulary the public page reads carries none, so there such a fact reads as not yet tracked.
- **CLI**: prints "not applicable" and the sentence. Today it prints "unknown (state)" for every state that is not `known`; older versions keep working and show "unknown (not_applicable)" for the named model comparison, and plain "unknown" for a side of the decision comparison.
- **MCP server**: types and tool descriptions.

## 9. Data entry

- The verification path (`decision/cited_change.py`) refuses to read or file a fact that does not apply to the model's class. The check runs before any reader is asked.
- Any fill queue reads the same registry table and skips these facts.
- A later fill loop reports candidates: a stat and a class for which its searches found no value on any model of the class. The report is a list for a person. A candidate becomes a rule only through the three questions of section 8.1 and a reviewed change to the table. The loop never writes the state, and a stat with no candidate rule stays "not available" and stays on the fill list.
- The 40 stale rows are removed from the private cards in one reviewed data pull request, where the build allows it. The build refuses to lose a row whose latest verdict failed, or a held listing that no longer resolves; such a row stays and is overridden as in 8.2.
- The check on the private data then holds the count of overridden rows from rising.

## 10. Order of work and tests

Order. Readers go first, the writer last:

1. Site and CLI accept the new versions and values. Deployed and released before anything sends them. The MCP server passes response bodies through unchanged and checks no version, so its types and tool descriptions change with the contract in step 4.
2. Engine: one definition of the state list and the shared state check, with no change in behaviour.
3. Engine: the registry table, the build rule, the condition and objective rules, the words.
4. Contract, schema, OpenAPI and vocabulary, with the version majors. The Worker now sends the new state.
5. Private data: remove the stale rows; then the count check.
6. Re-run the private request corpus.

A private corpus of 727 requests is run against the private data before and after. "Before" is engine main immediately before step 3 lands, on the same data commit. It is not a public CI test; public CI gets the tests below on the frozen image.

Tests that must exist:

- the table is valid against the public image, and against the private data in the private check;
- each operator, each group form, `soft`, and each objective form on a fact that does not apply;
- no such row in `may_qualify`, and none in a normalisation range;
- every corpus request that names none of the five facts returns the same ranking and scores as before;
- no module outside the shared check compares a fact state with a string;
- generated files match their generators, and the enum guard holds;
- site, CLI and MCP server render the state, and the deployed site accepts a 3.x decision.

## 11. Calls recorded for the owner

These stand as written unless the owner corrects them.

1. **Version majors.** Decision contract 3.0 and model comparison 2.0, and bounded response 2.0 if the builder finds its ranges widen.
2. **The table in 8.1.** Five facts, two classes, 40 rows. It is new and keyed on the verified class; it does not extend the old field table, as first proposed. Decision models are left out.
3. **Negative conditions.** `feature.tool_calling != true` and `not(feature.tool_calling = true)` both leave an embedding model out as "not applicable". The other possible reading is that such a model passes, because it has no tool calling.
4. **Soft conditions.** The full penalty applies when the fact does not apply.
5. **Facts that depend on another fact** are left for later (section 4). Until then they apply. The main case is the fine-tuning licence on a closed-weights model (blank on 22 of 23): some labs sell fine-tuning through their API, so a true answer can exist and a blank is "not available".

## 12. Left to the builder

- Field names and exact shapes in the contract.
- Where the shared check lives, and whether the three-valued sets in the filter grow a fourth or the state is carried another way, as long as section 8.3 holds.
- How a test relative to another model behaves when that model's own fact does not apply.
- How the objective's elimination shows in the funnel.
- Whether the bounded response version moves.
- How the work is cut into pull requests, within the order in section 10.
