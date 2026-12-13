# The decision snapshot

`decision/snapshot.py` (MODEL-138) compiles admitted facts and evidence into the
**snapshot** every decision reads (design §4.2, §5). Same inputs, same bytes.

## Build

```bash
modelspec snapshot build --out snapshot.json.gz [--premier premier/slice-1.yaml] [--as-of YYYY-MM-DD]
```

Inputs, read by `collect_repo`:

| Input | Where |
|---|---|
| Models | cards in `models/`: `lifecycle` (else v1 `status`: `deprecated`/`sunset` → `deprecated`, else `active`), v2 `facts`, `benchmarks.evidence` rows |
| Metered offerings | `offerings/<provider>/<lab>/<model>.yaml`, each a list |
| Subscription offerings | `offerings/subscriptions/<provider>.yaml`, each a list |
| Sources | `registry/sources.yaml`: `sources: [{id, url}]` (provisional, until MODEL-137 fixes the file) |
| Domains | each benchmark page's `domains` tags (MODEL-133) |
| Verification log | `verification/log.jsonl`, one MODEL-134 `Verification` per line; the latest per target wins |
| Mismatch supersessions | `verification/supersessions.jsonl`, optional and append-only, one `decision.supersession.MismatchSupersession` per line; a malformed line fails the read with its line number (MODEL-415) |

What never enters:

- a fact or evidence row without machine verification or valid cite-only
  admission; a cited score whose latest outcome is `mismatch` or `unreachable`
  also stays out;
- anything with no source, or a source ID with no registered URL;
- anything from an excluded source. The rules are parsed from
  `tests/test_removed_sources.py`, and the serialised output is scanned with
  them; a hit fails the build;
- the legacy `benchmarks.scores` block, which is never read.

Retired models and their offerings go to the `archive` section.
`content.excluded` counts what was kept out, by reason.
`content.held_back` (MODEL-224) gives the same counts per kept subject,
`{subject_id: {reason: count}}`, so one model's held-back readings can be told
apart from the snapshot-wide total. It is additive: it widens no field, and it
is present exactly when `excluded` is non-empty, so a snapshot with nothing
held back keeps its bytes. `LoadedSnapshot.held_back(cid)` returns a subject's
counts, `{}` when it has none, and `None` for a snapshot built before the key,
whose per-subject counts cannot be recovered.

## Dated price resolution

MODEL-394 resolves [dated offering price facts](decision-model.md#dated-offering-prices)
at build time. A snapshot with dated prices requires an explicit `as_of` date.
The builder selects the entry whose inclusive bounds contain `as_of`, then
applies the existing source and verification checks to that entry. The facet
column holds one scalar price. Its retained record identifies the selected
entry and includes its dates and winning verification.

The builder rejects invalid schedules and fails when no entry covers `as_of`.
A selected entry that fails verification stays out under the existing admission
rules. Missing or quarantined future entries never extend the current entry's
effective end.

Selected, admitted price entries in the lineup and kept archive determine optional signed
validity bounds in `content`. `valid_from` is the latest selected start date.
`valid_until` is one day after the earliest selected end date, so it is
exclusive. Absent bounds stay absent. Current decisions can explicitly request
retired models, so archived prices also constrain validity. Offerings outside
the kept snapshot do not shorten validity. Snapshots without dated prices keep
their existing content shape.

`LoadedSnapshot.require_current(today=None)` refuses live use before
`valid_from` or on or after `valid_until`. Without `today`, it uses the current
UTC date. A snapshot with a price through `2026-11-30` expires at the start of
`2026-12-01`, even if the next snapshot has not been published. The loader still
accepts historical snapshots, and their prices remain fixed at their `as_of`
dates for retained comparisons.

The public decision, bounded decision, and model comparison contracts keep
their existing versions. Each offering still presents one resolved price.

The private Worker bundle includes [one signed successor and its vocabulary](design/snapshot-successor.md)
when the current snapshot expires. The holder switches at midnight UTC without
a deployment. `/v1/health` reports the serving snapshot's ID and expiry, plus
whether the holder has authenticated a successor and when its prices begin.

## The completeness gate

With a premier list, the build fails unless every **guaranteed** facet is
known (or verified `not_disclosed` / `requires_contract`), sourced and verified
for each premier model and each of its offerings. A fact the build stores as
`not_applicable` from the registry's class rule (MODEL-638) is not a gap. The
error names the subject, the facet, the reason and the source. Facets with `computed_by` in the registry
(`estimate.capability`, MODEL-129) are skipped in slice 1. Retired premier
models are skipped; a premier model missing from the catalogue is a gap.

## File format

Gzipped canonical JSON (sorted keys, no whitespace, gzip `mtime=0`):

```json
{"format": "modelspec.decision-snapshot", "format_version": 2,
 "snapshot_id": "snap_<16 hex>", "content_hash": "sha256:<hex>",
 "signature": {"alg": "hmac-sha256", "value": "<hex>"} | null,
 "signatures": [{"alg": "ed25519", "key_id": "<id>", "value": "<base64>"}],
 "content": {"as_of", "facet_subjects", "lineup", "archive", "subscriptions",
             "benchmark_domains", "sources", "excluded", "held_back",
             "valid_from"?, "valid_until"?, "cited_fact_records"?,
             "cited_evidence_records"?}}
```

`content_hash` is SHA-256 over the canonical `content`; the ID is its first 16
hex digits. The private Worker signature is HMAC-SHA256 over the `content_hash`
string with `MODELSPEC_SNAPSHOT_KEY`. The public signature is Ed25519 over the
same string with `MODELSPEC_SNAPSHOT_ED25519_KEY`. Each Ed25519 signature names
its key ID. The CLI pins every accepted public key in
`decision/snapshot_keys.json`. The site publishes the same key set at
`/.well-known/modelspec-snapshot-keys.json`.

The writer derives the public key from the configured Ed25519 secret and looks
up its key ID in the pinned set. A non-empty set with no matching key fails the
write. When the set is empty, the writer warns and omits Ed25519 during initial
provisioning; an HMAC signature is still written when its key is configured.
Build-only in-memory consumers disable publisher-signature verification and
still receive the content-hash and snapshot-ID checks.

`lineup` and `archive` are columnar: `candidates` (id, kind, model, lifecycle,
sorted by id), `facets` (per facet, sparse columns `row`, `state`, `value`,
`sources`) and `evidence` (per candidate, rows of benchmark, version,
sub-category, value, unit, measured_by, effort, harness, date, source IDs,
record ID, date type, source snapshot, `interval`, `n`, and `quality_flags`).
For machine-verified evidence, the winning verification must match the
canonical evidence value. That value is the scalar score when no structured
metadata exists; otherwise it is the composite of `score`, `interval`, `n`,
and sorted `quality_flags`. A verification for the score alone cannot admit a
row carrying decision-affecting metadata.

Format 2 also admits cited benchmark evidence. Every source reference must
qualify for cite-only admission under the registered source URL or the fetcher's
validated redirect metadata. Card-authored redirect URLs can only restrict
admission. The record retains `verification: null` and `citation.status: cited`;
`cited_evidence_records` indexes those record IDs without expanding the evidence
rows. Loaded cited evidence has `verified: false` and remains usable by
conditions, ranking and capability estimates. It never counts as machine-verified
coverage. `cited_fact_records` continues to index facts only.

This is a major snapshot format change. A format 1 reader assumes every stored
evidence row is verified and must refuse format 2. The current loader accepts
both formats, preserving the verified evidence in old snapshots. The decision,
comparison and public export contracts are versioned separately.

`subscriptions` is an additive list beside `lineup` and `archive`, omitted when
there are no subscription inputs so legacy snapshots remain byte-stable. Each
row contains the plan identity and its verified facts. Subscription plans never
enter `candidates` or the decision vocabulary until MODEL-179 defines their
holder-cost semantics, so older readers ignore the field and the Worker makes
the same decisions. New readers expose it through
`SnapshotIndex.subscription_offerings()`.

## Load

`load_snapshot(path, key=…, include_archive=False)` checks the hash, then a
publisher signature. The Worker verifies HMAC when its private key is
available. Public clients verify Ed25519 against the pinned key set. Once that
set contains a key, a missing, unknown, or invalid Ed25519 signature is refused.
It returns a `SnapshotIndex`:

- `candidates()`: models and offerings in the lineup, sorted; the archive only
  when asked. A model with offerings is still a candidate here, because its
  offerings answer its facts and evidence. The filter keeps its bare row out
  of the lineup (MODEL-159): the offerings represent it, and the bare row
  would tie with them. A model with no offering, such as open weights run on
  your own hardware, ranks as its own row;
- `subscription_offerings()`: verified subscription plans and facts. These are
  considerations for callers and are not ranking candidates in MODEL-173;
- `fact(cid, facet)`: a `FactValue`. An offering answers its model's facets;
  `offering.provider`, `.region` and `.tier` come from its identity;
- `ids_where(facet, op, arg)`: a `Bitset3` (passing, failing, unknown). Any
  state but `known` is unknown. `unbounded` exceeds every number; `not_offered`
  fails ordered comparisons;
- `evidence(...)` with qualifier filters (`after` is exclusive), and
  `evidence_for_domain(...)`, which sets `directness`. An offering answers its
  model's evidence (MODEL-158): capability belongs to the model. Its own
  measurements of a benchmark, if it has any, replace its model's for that
  benchmark. This is resolved at load; the file stores evidence under its
  subject only, so the bytes do not change. Loaded evidence exposes `interval`,
  `n`, and `quality_flags` from the final three row positions.

The bitsets are built at load time from the columns, so the file cannot hold a
bitset that disagrees with its values. Evidence objects are built per candidate
on first access and cached.

Explanation provenance uses `fact_records` to link facts to retained records.
The optional `record_table` stores sorted dictionary paths, a shared pool of
canonical JSON values, and one row of pool positions per record ID. A null
position means an absent field; a position pointing to JSON `null` means an
explicit null. Every admitted field and, for machine-verified records, the
winning verification are retained. Cited facts and scores retain their citation
metadata and an explicit null verification, with no page copy.
A cited fact whose stale mismatch was superseded
([design](design/cite-only-supersession.md)) keeps `verification: null` and
adds `superseded_mismatches`: the mismatch row with `diff_sha256` in place of
its diff, the applied supersession record and that record's hash. The field is
additive and appears only on such records, so other snapshots keep their bytes.
It is snapshot provenance only; no public response carries it.
`record(id)` reconstructs and caches the original record on first access. The
loader also accepts the earlier `records` dictionary.

For canonical writer output, loading hashes the stored content bytes directly.
The JSON decoder identifies their boundary, so delimiters inside strings cannot
truncate the checked content. Other JSON encodings use the canonical semantic
hash check. All retained provenance is covered by the hash and signature before
any record or evidence is accessed.

## Publishing

`python -m pipeline.build --decision-snapshot` writes
`api/decision/snapshot.json.gz` beside the static export, linked from no page.
Off by default.

The Pages workflow uses `--decision-snapshot-if-ready`. If the signing key is
absent or the completeness gate fails, the build emits a GitHub Actions warning
and publishes the site without the Snapshot. The warning names the gap count and
the first 20 gaps. This mode never writes an unsigned or incomplete Snapshot.

## CLI cache

`modelspec snapshot fetch` downloads the published decision snapshot and
`/api/decision/vocabulary.json` from the same origin as the rank export. It
caches each matching pair as
`decision/<snapshot_id>/{snapshot.json.gz,vocabulary.json}` and atomically
replaces the text file `decision/current` to select it, under
`$MODELSPEC_CACHE`, else `$XDG_CACHE_HOME/modelspec`, else
`~/.cache/modelspec`. Readers therefore see the complete old generation or the
complete new one, and cleanup keeps the current and previous generations.

Before replacing the cache, the CLI applies the same `content_hash` and
`snapshot_id` checks as `load_snapshot`. It also requires the vocabulary's
`snapshot` field to name the downloaded snapshot. A failed check leaves the
old cache in place and names the failed check. The public CLI does not have
`MODELSPEC_SNAPSHOT_KEY`. It verifies Ed25519 offline instead. Before the first
public key is provisioned, it accepts the hash-checked snapshot and reports
`unsigned (ed25519 key not yet provisioned)`.

With neither `--snapshot-file` nor `MODELSPEC_DECISION_SNAPSHOT`,
`modelspec decide` reads this cached decision snapshot. If it is absent, the
error directs the user to run `modelspec snapshot fetch`.
