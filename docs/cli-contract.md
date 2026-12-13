# The ModelSpec CLI contract

MODEL-307. `modelspec-dev` 1.2.0 is a thin keyed client for the hosted API.
The command is `modelspec`. Version 0.2.0 was yanked. Release publication is
an operator step after review; this repository does not publish to PyPI.

<!-- entity:one-sentence -->

ModelSpec is an analysis of alternatives for AI models: it decides which models fit a job from your requirements, sourced benchmarks, and real costs, and shows its work.

<!-- /entity:one-sentence -->

There are three ways in: this CLI, [remote MCP](https://api.modelspec.dev/mcp),
and the [HTTP API](https://api.modelspec.dev/v1/decide).
Only human lookup on the [board](https://modelspec.dev/decide/details/) is free.
Decisions require a ModelSpec API key. No data download and no local decision
cache. The CLI does not include the engine, registry, model cards, or offline
and snapshot commands. Repository tooling retains the
[historical offline contract](history/offline-cli-contract.md), unchanged under
its own versions, through `python -m cli.modelspec.legacy`.

## Install and orient

```sh
uvx --from modelspec-dev modelspec
pipx install modelspec-dev
pip install modelspec-dev
```

`pip install modelspec` is an unrelated project. Use `modelspec-dev`.

```sh
modelspec
modelspec --json
modelspec help agent
modelspec help agent --json
modelspec key --json
modelspec setup mcp --client claude-desktop
modelspec auth set
modelspec auth set --stdin
```

With no arguments, and with `help agent`, the CLI gives the same compact agent
orientation: the entity sentence, aggregate coverage counts dated to the bundled
public image, what it can answer, the three ways in, key procurement, install
paths, and a neutral message to relay to the human. It returns no model data,
rankings, vocabulary, or decisions. These commands work without a network.

The price data comes from `pipeline.pricing.procurement_data` and the site's
`api/worker/tiers.json`. At the current published prices the cheapest answer is
from $0.0053. `modelspec key` explains existing keys, plans, packs, checkout
availability and contact for access or invoicing. It does not promise that a
payment rail is enabled. Its human message offers an existing key, the pricing
page, and manual lookup, without urgency or persuasion.

## MCP setup

`modelspec setup mcp --client CLIENT [--config FILE] [--write] [--yes] [--json]`
supports `claude-code`, `claude-desktop`, `codex`, `gemini`, `grok`, `cursor`,
and `generic`. It prints that client's native snippet or command, its source,
and the guide link. Keys remain placeholders or environment references.
Claude Desktop uses the `mcp-remote` stdio bridge, not an unsupported native
HTTP entry. It needs Node.js/npx and `MODELSPEC_AUTH_HEADER` in Desktop's
server `env` block, with the placeholder `Bearer <MODELSPEC_API_KEY>`.
macOS GUI apps do not inherit the shell environment. Explicitly replace the
placeholder with the key to configure Desktop; doing so stores the key in
that config. Setup never copies a saved or environment key into the config.

Without `--write`, no file is read or changed. With `--write`, the CLI reads
the target JSON or TOML config, prepares a change to only `modelspec`, and
prints a unified diff of the parsed `modelspec` entry to stderr, with credential
values redacted. The review uses a JSON representation for both JSON and TOML
configs and excludes unrelated entries. Redaction affects the display only.
It writes atomically after interactive
confirmation or `--yes`. JSON mode requires `--yes` to write; it keeps stdout a
single JSON document. Other servers and settings retain their values and bytes.
An unusual inline TOML definition is refused with manual setup as the next step.
A config that changes after the diff is prepared is refused. Generic clients
need `--config FILE` to write. The CLI never invokes a client management command.

Before replacing an existing config, `--write` saves its exact original bytes
in a sibling `<name>.modelspec-bak` with mode 0600. If that backup exists,
the new backup gets a UTC timestamp suffix; existing backups are never
overwritten. The text output reports the backup path. Successful JSON writes
include `backup`, the path or `null` when creating a new config. Cancelled and
unchanged configurations create no backup. If creating a backup fails, the
original config stays unchanged.

MCP clients must receive the referenced environment variables themselves.
`auth set` configures this CLI and does not change another client's environment.
Grok expands its environment reference when loading the config. Generic clients
use an explicit credential placeholder; complete it in the client's secret settings.

## Credentials and privacy

`MODELSPEC_API_KEY` takes precedence, including when set to an empty value.
Otherwise the CLI reads `api-key` under the user's config directory: XDG when
set, `~/Library/Application Support/modelspec` on macOS, `%APPDATA%/modelspec`
on Windows, and `~/.config/modelspec` on other platforms. A stored key must be a
regular file. Nonregular files are refused without waiting for a writer.
POSIX requires mode 0600; Windows relies on the user-profile
directory ACL because it cannot report POSIX modes. `auth set` accepts a
hidden prompt or `--stdin`, writes atomically with 0600 permissions where
supported, and never echoes the key. There is no key
argument to put in command history. API keys travel only in an Authorization
header, never a URL. The client follows no redirects.

No telemetry. The CLI never uses, sends or logs your provider API keys. It writes no decision,
vocabulary, outcome log, or snapshot, and sends no installation or machine
identifier. Legal files remain subject to Jamie's approval; the MODEL-307 report
lists sentences that describe the former CLI and need review before release.

## Keyed commands

```sh
modelspec decide --spec FILE.yaml --json
modelspec decide --spec - --json
modelspec decide --template ID --json
modelspec decide --spec FILE.yaml --emit-router-config litellm|openrouter|json
                 [--out PATH] [--include-rest] [--include-thin]
modelspec compare LAB/MODEL LAB/MODEL [LAB/MODEL LAB/MODEL] [--json]
modelspec compare --spec FILE|- --to SNAP [--json]
modelspec compare --template ID --to SNAP [--json]
modelspec vocab [SECTION] [--section SECTION] [--search TEXT] [--id ID]
                [--ids ID ...] [--detail compact|full] [--offset N] [--limit 1..20] [--json]
modelspec feedback [DECISION_ID] --rating RATING [--note TEXT]
                  [--trying-to-decide TEXT] [--template ID] [--json]
```

All four require a key before reading the Spec or contacting the API.
`decide` requires exactly one of `--spec` and `--template`. It parses JSON or
YAML, validates structure against the bundled published
[`DecideRequest` schema](decision-contract.schema.json), and sends that
Spec as the body of `POST /v1/decide`. It injects no constraints,
weights, task text, or wrapper. When the Spec omits `fields`, the CLI adds
the bounded row list (`model_rank`, `cost_per_task`, `estimates`, `p_best`,
plus `contributions` and `evidence` when `explain` is omitted, `summary`, or
`full`). An omitted `explain` is the server default, summary. An explicit
`fields` value, including null, is sent unchanged. The server validates
semantics and is the authority. Spec input and the final UTF-8 request body are
each at most 64 KiB, or 65,536 bytes. The CLI checks the serialized body after
adding defaults, router controls or the snapshot-comparison wrapper, before
sending it. Overflow returns `spec_too_large`, exit 1. A template comes
from a keyed
`GET /v1/vocabulary?section=templates&id=ID&detail=full`, never a bundled or
cached registry. Its Spec is validated the same way, and `fields` is added
only when that Spec omits it.

`decide --emit-router-config litellm|openrouter|json` adds the HTTP-only
`router_config` control to that keyed request. The Worker renders from the
complete decision before trimming its bounded response. LiteLLM uses verified
provider API IDs, OpenRouter uses separately verified router slugs, and a
missing ID stays a fail-closed `<...>` placeholder with its reason. The
best band is always included. `--include-rest` adds the rest band and
`--include-thin` adds models explicitly labelled as not enough evidence yet.
Each model lists its ranked routes, with the band's offering first.
There is no inference or router call, provider credential, or local engine.

Without `--out`, stdout is the configuration text. With `--out PATH`, the
CLI writes UTF-8 configuration there, reports the path on stderr, and prints
the Worker response on stdout, including its `router_config` string. `--json`
at either command level requires `--out`. An invalid format, or `--out`,
`--include-rest` or `--include-thin` without `--emit-router-config`, returns
`router_config_usage`, exit 1, before reading the Spec or making a request.
A missing key still exits 5 first. An unwritable output returns `unwritable`,
exit 1. Missing rendered text returns `unexpected_response`, exit 1, and
writes nothing. Renderer refusals retain `no_qualifying_models`, `no_bands`
or `empty_allow_list`, exit 1. A configuration that cannot fit the bounded
16,384-byte budget is refused with `invalid_spec`; it is never truncated.
These options also work with `--template` and do not add a local cache.

`compare A B [C D]` puts 2 to 4 distinct model IDs side by side. Each ID
is at most 128 characters and matches
`^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$`. The CLI requires a key
before validating those IDs, exactly as `decide` does. This form cannot use
`--spec`, `--template` or `--to`. It sends exactly `{"models": [A, B, ...]}`
to `POST /v1/compare-models`; no Spec or defaults are added. Its response has
the independent `comparison_version: "2.0"`, with no `contract_version`.
The shared Decision contract is 3.0 and the bounded projection is 2.0.
The CLI error contract stays 2.0. It returns models in request order with
sourced facts, offering facts and benchmark evidence from the current signed snapshot.
It computes no ranking or winner. Human output uses one column per model,
shows lifecycle and explicit unknown values (a fact that does not apply prints as not applicable with its reason), labels absent response records
"not shown", keeps evidence with different measurement conditions on separate
rows, and lists source URLs and omitted record counts.
JSON output preserves the server body unchanged. This form is present in the
repository; its package metadata is 1.2.0. Release publication requires operator
review and is not established by the repository version.

The snapshot form of `compare` requires exactly one of `--spec` and
`--template`, using the same Spec loading, validation and keyed template
lookup as `decide`. `--to` is required for this form and must match
`^snap_[A-Za-z0-9:._-]+$`; invalid IDs are refused
locally before reading the Spec or making a request. It sends exactly
`{"compare_to": SNAP, "spec": Spec}` to `POST /v1/compare`, with no injected
Spec fields. The server compares that Spec across the retained and current
signed snapshots. Human output lists the old and new snapshot IDs and statuses,
change counts, and one block per changed model with entered, departed or changed,
the changed values and their record IDs. A value side that carries
`not_applicable_reason` (a fact that does not apply to the model's class)
prints as `not applicable (<reason>)`, never as unknown. JSON output is the server body
unchanged, without a CLI envelope. Unchanged comparisons exit 0.
The origin does not host retained snapshots yet; a
`409 comparison_snapshot_unavailable` adds next steps explaining that and
suggesting `modelspec decide` for the current answer. This command is additive;
the CLI error contract stays at 2.0.

`vocab` calls keyed `GET /v1/vocabulary`, using the MCP lookup parameters.
The default section is `starter`. `--ids` may repeat and also accepts commas.
There are at most 100 IDs; offset is nonnegative and compact limit is 1 to 20.
There is no public-export fallback and no local vocabulary cache.

With `--search`, `--id` or `--ids`, the default or explicit `starter` section
searches every vocabulary section except the coverage summary. An explicit
non-starter section keeps the lookup scoped to that section. Search covers ids,
labels and names, definitions and purposes, template categories and tiers,
facet values, and a fixed synonym table (British and US spellings, plus phrases
such as residency, MacBook, quantisation, and software engineering). It ignores
case and treats runs of underscores, hyphens, dots, slashes and whitespace as
one space. Benchmark domain links are excluded. IDs remain exact and
case-sensitive. A requested id that is not an exact id in the searched sections
is listed in `unknown_ids`. The field is absent when every requested id matched.
An id can match another section: `coding` is a template category, so a starter
lookup does not list it as unknown, and the same id in `section=domains` does.
Combining search with IDs intersects the two filters.

Lookup responses add `matches`, `total` and `searched`. A hit where every query
token matches ranks above a hit that matches only some of them. Exact ids lead.
Inside the all-token tier, kind order is id, then label, then definition, then
value; ties use section order, then source order. Stopwords (`use`, `for`,
`the`, `a`, `and`, `of`, `with`, `on`, `in`, `to`) and one-character tokens
count toward the all-token tier and are ignored for a subset hit. A character
is one Unicode code point. Subset matching uses the first 8 unique content
tokens, in query order. A repeated content token counts once. Tokens after
those 8 still count toward the all-token tier. Subset hits are interleaved so
each content token's best hit appears before that token's later hits. `total`
counts all-token hits, subset hits and
in-section synonym hits, and is zero only when nothing matched. A synonym hit
keeps `matched` as `label` and sets optional `via` to `synonym`. A subset hit
adds optional `matched_tokens`, the content tokens it matched, in query order.
`matched` stays `id`, `label`, `definition` or `value`. These fields are
additive. `vocabulary_version` stays 1. The lookup response has no separate
schema version.

Cross-section `--offset` and `--limit` page those matches, including with full
detail or IDs; each section contains only its rows on that page. `starter`
retains starter facets on that page and its minimal Spec. Compact facets retain
every allowed value. Section-scoped rows keep their source order and existing
full-detail pagination behavior. An empty lookup adds up to five `suggestions`
from all sections and a `message` that explains the search, with a next hint to
retry. A suggestion drawn from a facet value names the facet in `id` and the
value in `value`, so retrying with that `id` resolves. Search text and each ID
are at most 128 characters. A search of only separators matches nothing and
suggests nothing. Any other miss returns the nearest ids. Suggestions score
each of the first 8 tokens, cut to 32 characters, against normalized ids, id
segments and labels, and against synonym targets. A synonym id scores 1 for a
token it covers. Scores of at least 0.4 are kept; when none reach 0.4 the best
scores above zero are kept. Ties break by section order, then id. The pass
stops after 300,000 edit-distance cells, so a long miss may draw its
suggestions only from the earlier sections. Plain vocabulary requests and a
plain starter request keep their existing bodies.

`feedback` accepts the MCP fields, with `client: "cli"`. The published feedback
schema supplies rating, identifier and text limits. It requires a key locally;
like the MCP feedback tool, it forwards no Authorization to the feedback
endpoint, which reads no key. Feedback storage and its existing flags are
unchanged. The API's `recorded` or `not_recorded` response is passed through.

## Output and recovery

`--json` works before the command or on the command. Successful keyed output
is the API response body itself, without an envelope or extra fields. A Spec
that omitted `fields` is answered in the bounded representation.
`explanation.omitted` counts records left out of that answer, and
`explanation.fetch`, when present, says how to request the complete Decision.
CLI-owned
orientation and procurement are guidance objects with `guide_version` and
`next`. CLI-owned errors use `schema_version: "2.0"`, `command`, `error`, and
`next: [...]` on stdout. Hosted refusals keep the API body and add `next`.
Human errors and their next steps go to stderr. Every failure, including usage,
validation, key storage, config writing, non-JSON HTTP errors and network errors,
ends with an actionable next step.

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | Guidance or a successful API answer. A 200 decision with status `answered` or `partial` and no `coverage` is printed as the body | Act on the response's evidence and limits |
| 1 | Usage, validation, local file, network, server or upgrade error | Follow `next` |
| 2 | Out of coverage or no matching answer. A 200 `no_feasible` decision, and a 200 decision that carries `coverage`, exit 2 and the decision body is printed | State the unsupported requirement; read coverage and guide |
| 5 | Missing, unreadable, invalid or refused key | `modelspec key`, then `auth set` or MODELSPEC_API_KEY; relay the human message |
| 6 | HTTP 402 or 429 | Credits and pricing; honor Retry-After |

Network failures link to `https://api.modelspec.dev/v1/health`. Coverage
refusals include what ModelSpec can answer, aggregate bundled counts and
`https://modelspec.dev/api/coverage.json` and `https://modelspec.dev/agents.md`.
The API's additive `coverage` explanation is retained on refusals and uses exit 2,
including when the existing status is `partial` or error code is `invalid_spec`.
A 200 decision (`decision_id` present, no `error` object) with status
`no_feasible`, or any 200 decision that carries `coverage`, exits 2 and stdout
is that decision body: no `error.code`, and not the hosted-refusal message.
`http_error` is only a real HTTP failure that did not name its own code. A body
that is not a decision stays a refusal: the API body is kept, `next` is added,
and the exit is 2. Exit 2 keeps its meaning: out of coverage or no matching
answer. This is not a change to that meaning, and the CLI error contract stays
at 2.0. Key errors include procurement and the neutral
human message. Old-version refusals include upgrade commands.

All new agent-facing CLI text comes from `pipeline/agent_copy.py`. Run
`python -m pipeline.agent_copy write` to generate the MCP copy, agent guide,
Worker constants, and CLI bundle. The build refuses a stale bundle. Each API
response's `x-modelspec-guide-version` is compared with the bundled version.
A mismatch adds an upgrade and guide-refresh suggestion on stderr, as a JSON
notice in JSON mode, without changing a successful API body. HTTP error `next`
also contains the upgrade suggestion when versions differ.

```sh
uvx --refresh --from modelspec-dev modelspec
pipx upgrade modelspec-dev
pip install --upgrade modelspec-dev
```

Guide: https://modelspec.dev/agents.md. OpenAPI: https://modelspec.dev/openapi.yaml.
Pricing and keys: https://modelspec.dev/pricing/.

## Contract versioning, MODEL-59

A change that widens a field's range, such as nullable, a new enum value, or a
field becoming optional, bumps that contract's major version. New fields may be
added. Renaming or removing a field, changing its type or units, changing an
exit code's meaning, or changing the result shape also requires a major bump.

MODEL-318 refuses a condition or preference value outside its facet's
vocabulary with HTTP 400 `invalid_spec`. Before, `= proprietary` on
`model.weights_openness` answered 200 `no_feasible`. This change needs no
version bump of its own; the decision contract stays at 2.14. Jamie accepted
the exception below on 2026-10-04 at 11:21 ET, when the contract was at 2.13:

- The response side is additive. `error.code` stays `invalid_spec` and the
  status stays 400. Such an issue gains the optional keys `value`,
  `value_type`, `allowed_values` and `next`, and MODEL-59 allows new fields.
  Successful responses do not change.
- The input side is an exception to the rule that refusing a spec that used
  to be accepted is a major change. Every sourced snapshot fact is checked
  against the registry when the snapshot is built, so an unregistered value
  matches no model. Offering identity facets (provider, region, tier) are the
  one gap, and a follow-up closes it; MODEL-659 closes it for region. The
  ISO 3166-1 alpha-2 origin facets were a second gap, as the build did not
  check their codes; MODEL-663 closes it. `=` and `in` with such a value matched nothing, `!=`
  and `not in` matched every model and so constrained nothing, and a
  non-number on a number facet raised a server error. A client that sent one
  got an answer that ignored or misread its requirement. The vocabulary always
  listed the allowed values, and an unregistered enum preference was already
  refused. `offering.provider` accepts registered providers and vendors,
  because a subscription's provider is its plan owner.
- A major bump would make every 2.x decoder, the decide page's included,
  refuse every answer, to cover input no correct client sends. A minor bump
  signals an addition, which this is not. `error.recovery` (MODEL-285) set the
  precedent of adding optional error keys without a bump.

MODEL-661 refuses a spec past the decision contract's size limits with HTTP
400 `invalid_spec`, naming the path: conditions nested more than 8 levels
deep, more than 64 conditions in `where` and an inline profile's `rules`
together, more than 256 values across a spec's sets, more than 64
lexicographic steps, or a `task_tokens` count larger than a float can hold.
Before, a spec past one of these limits answered. This change needs no
version bump of its own; the decision contract stays at 3.0. Jamie accepted
the exception below on 2026-12-12:

- The response side is unchanged. `error.code` stays `invalid_spec`, the
  status stays 400, and an issue carries no new key. Successful responses do
  not change.
- The input side is an exception to the rule that refusing a spec that used
  to be accepted is a major change, as MODEL-318's is. The limits keep every
  spec answered in bounded time. Each is far above any published template or
  test spec, and no correct client comes near one.
- A major bump would make every 3.x decoder refuse every answer, to cover
  input no correct client sends.

The new client error contract is 2.0 because it replaces the retired offline
CLI. It does not change the decision API contract, the legacy CLI envelope
1.0, or `build.export_schema_version` 3.0. Those remain separately versioned.

`modelspec-dev` 1.0.0 changes the default `decide --json` body. When the Spec
omits `fields`, the CLI asks for the bounded representation instead of the
complete Decision. MODEL-59 counts that result-shape change as a major bump
of this package. Exit codes and the error object are unchanged, so the CLI
error contract stays at 2.0. The decision API contract is unchanged. The
server already returned this representation when a request set `fields`.

## Release notes

### 1.2.0

A minor release: `modelspec compare` prints `not applicable (<reason>)`, or `not applicable` when no reason is given, for a comparison fact in the `not_applicable` state. The snapshot form (`--to`) prints a compared value that carries `not_applicable_reason` the same way, never as unknown. The service does not send that state yet, so no output changes today. Older versions, the published 1.1.0 included, print plain `unknown` for a side of a decision comparison that carries only `not_applicable_reason`; they print `unknown (not_applicable)` for the named model comparison only. The CLI error contract stays at 2.0.

### 1.1.0

A minor release: new router-config output from `decide`, and hardening. The CLI error contract stays at 2.0, and no default output shape changes.

- `modelspec decide --emit-router-config litellm|openrouter|json` returns the best band as a router configuration rendered by the service. `--out PATH` writes it to a file; `--json` needs `--out`. `--include-rest` adds the other models that passed every Must, and `--include-thin` adds models with too little evidence yet, labelled thin (MODEL-381, #738).
- `modelspec compare` labels a cited benchmark score "Cited, not machine-verified" in human output (MODEL-437, #889).
- `modelspec setup mcp --write` shows only the ModelSpec server entry in its review diff, with credential values masked (MODEL-458, #1009).
- Output and credential handling are hardened, and a request over the 64 KB limit is refused before it is sent (MODEL-458, #1009).
- The agent bundle carries the revised description (MODEL-470, #1054), the free board link `https://modelspec.dev/decide/details/` (MODEL-404, #814), catalogue counts labelled as the frozen public catalogue (MODEL-397, #766), and the router-config help and messages.

### 1.0.0

A major release. The default `decide --json` body is the bounded representation when the Spec omits `fields`.

- When the Spec omits `fields`, `modelspec decide` sends `model_rank`, `cost_per_task`, `estimates`, and `p_best`. Omitted `explain`, `summary`, and `full` also send `contributions` and `evidence`. An explicit `fields` value, including null, is sent unchanged (MODEL-337).
- The printed answer carries `explanation.omitted`. When records were left out, it also carries `explanation.fetch`.
- The CLI error contract stays at 2.0. The decision API contract is unchanged. A missing key still refuses before any request.

### 0.4.0

A minor release: one new command and two behaviour changes to decision output.

- New `modelspec compare --spec FILE|- | --template ID --to SNAP [--json]` wraps `/v1/compare` and needs a key (MODEL-348, #672).
- A `no_feasible` decision, or any decision that carries `coverage`, prints as the decision body and exits 2 instead of an `http_error` envelope; `answered` and `partial` without coverage still exit 0 (MODEL-347, #638).
- The request schema accepts a bare `access` kind such as `"chat_app"`, and a wrong `access` value names the accepted forms (MODEL-347, #638).

### 0.3.1

Fixes `DecodingError` on gzip responses (MODEL-343, #634).

### 0.3.0

The thin keyed client that replaced the yanked 0.2.0 (MODEL-307).
