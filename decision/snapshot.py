"""The snapshot: verified facts and evidence, compiled, hashed and signed (MODEL-138).

A decision reads one snapshot and nothing else (design §4.2, §6). This module
builds it, gates it and loads it:

* ``build_snapshot`` compiles models, offerings and evidence into a columnar
  snapshot. Values enter with independent verification, or as explicitly cited
  facts or scores when source retention policy forbids a copied page. Every source must
  resolve to a registered URL that is not an
  excluded source. A ``verified`` from the collector's own model family is not
  a second key (MODEL-159): it is skipped as if never logged, while a
  same-family mismatch still counts. Retired models and their offerings go to
  a separate ``archive`` section. With a premier list, the ``lineup`` holds only the
  premier models and their offerings; other active models are counted in
  ``out_of_lineup`` and left out (MODEL-157). The legacy flat
  ``benchmarks.scores`` block is never read.
* The **completeness gate** fails the build when a guaranteed facet is unknown
  or lacks admitted provenance for a premier model or one of its offerings, naming the
  subject, the facet and the source. Computed facets (``computed_by`` in the
  registry, such as ``estimate.capability``) are skipped: slice 1 does not
  compute them.
* ``Snapshot.write`` serialises canonical JSON, gzips it with a fixed header,
  and signs the content hash with HMAC-SHA256 for the Worker and Ed25519 for
  public clients when their respective keys are set. The same inputs and keys
  give the same bytes.
* ``load_snapshot`` checks the hash and verifies either the Worker's HMAC or a
  pinned Ed25519 signature, then builds the in-memory index: disjoint pass,
  fail, unknown and not-applicable bitsets over the candidates, per facet value.

Inputs are MODEL-134's records (``decision.model``) or their serialised dicts;
the builder reads them by field name, so either works.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import json
import logging
import math
import os
import warnings
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import yaml

from decision.excluded import (
    ExcludedSources,
    excluded_in,
    excluded_sources,
    removed_text_hit,
)
from decision.fact_state import (
    AUTHORED_STATES,
    FACT_STATES,
    NOT_APPLICABLE,
    FactState,
    does_not_apply,
    has_value,
    is_state,
)
from decision.json_stream import JSONStreamReader
from decision.citation import fact_citation, ref_states
from decision.model import (
    DERIVED_FACETS,
    DERIVED_RECOMPUTE_METHOD,
    Fact,
    Measurement,
    SourceRef,
    evidence_verification_value,
    exceeds_legacy_orderings,
    fact_verification_value,
    matching_value_hashes,
    unordered_facet,
    validate_price_schedules,
    value_hash,
    verification_row_counts,
)

logger = logging.getLogger(__name__)

FORMAT = "modelspec.decision-snapshot"
FORMAT_VERSION = 2
KEY_ENV = "MODELSPEC_SNAPSHOT_KEY"
SIGNATURE_ALG = "hmac-sha256"
ED25519_KEY_ENV = "MODELSPEC_SNAPSHOT_ED25519_KEY"
ED25519_SIGNATURE_ALG = "ed25519"
PUBLIC_KEY_SET_PATH = Path(__file__).with_name("snapshot_keys.json")
UNPROVISIONED_SIGNATURE_STATUS = "unsigned (ed25519 key not yet provisioned)"

Lifecycle = Literal["active", "deprecated", "retired"]
Directness = Literal["direct", "proxy"]
LIFECYCLES = ("active", "deprecated", "retired")

#: A number facet may hold these literals instead of a number (MODEL-133).
UNBOUNDED = "unbounded"
NOT_OFFERED = "not_offered"


# ── errors ─────────────────────────────────────────────────────────────────


class SnapshotError(ValueError):
    """A snapshot could not be built or read."""


class SnapshotBuildError(SnapshotError):
    """The inputs cannot make a snapshot."""


class SnapshotIntegrityError(SnapshotError):
    """A snapshot file failed its format, hash or signature check."""


@dataclass(frozen=True)
class Gap:
    """One guaranteed facet a premier subject lacks."""

    model: str
    subject: str
    facet: str
    reason: str
    sources: tuple[str, ...] = ()

    def __str__(self) -> str:
        where = ", ".join(self.sources) if self.sources else "no source recorded"
        return f"{self.subject}: {self.facet} is {self.reason}; source: {where}"


@dataclass(frozen=True)
class JurisdictionCoverage:
    """Premier models with a known lab set, an explicit null, or neither."""

    known: int
    explicit_null: int
    gap: int
    gap_models: tuple[str, ...] = ()
    gap_labs: tuple[str, ...] = ()

    def __str__(self) -> str:
        premier_gap_labs = {model.split("/", 1)[0] for model in self.gap_models}
        outside = [lab for lab in self.gap_labs if lab not in premier_gap_labs]
        listed = ", ".join(outside)
        tail = f": {listed}" if listed else ":"
        return (f"premier models: known {self.known}, "
                f"explicit null {self.explicit_null}, gap {self.gap}; "
                f"gap labs outside premier{tail}")


class CompletenessError(SnapshotBuildError):
    """The premier-set completeness gate failed (design §5)."""

    def __init__(self, gaps: Sequence[Gap], *,
                 coverage: JurisdictionCoverage | None = None):
        self.gaps = tuple(gaps)
        self.coverage = coverage
        lines = "\n  ".join(str(g) for g in self.gaps)
        extra = f"\n{coverage}" if coverage is not None else ""
        super().__init__(f"completeness gate: {len(self.gaps)} guaranteed fact(s) missing "
                         f"for the premier set:\n  {lines}{extra}")


# ── the values an index returns ────────────────────────────────────────────


@dataclass(frozen=True)
class FactValue:
    state: FactState
    value: Any = None
    sources: tuple[str, ...] = ()
    record_id: str | None = field(default=None, compare=False)
    #: The fact's ``measurement`` block when ModelSpec measured it (MODEL-212).
    measurement: Mapping[str, Any] | None = field(default=None, compare=False)

    @property
    def interval(self) -> tuple[float, float] | None:
        """The 95% interval of a measured median, or ``None``."""
        if self.measurement is None:
            return None
        low, high = self.measurement["interval"]
        return float(low), float(high)


UNKNOWN = FactValue("unknown")


@dataclass(frozen=True)
class EvidenceValue:
    benchmark_id: str
    version: str | None
    subcategory: str | None
    value: float
    unit: str | None
    measured_by: str | None
    effort: str | None
    harness: str | None
    #: The evidence date; ``None`` when the source gave less than a full date.
    date: date | None
    source_ids: tuple[str, ...]
    verified: bool = True
    #: Set by ``evidence_for_domain`` only: how directly the benchmark measures
    #: the domain asked about. An addition to the agreed field list.
    directness: Directness | None = None
    record_id: str | None = field(default=None, compare=False)
    date_type: str | None = None
    source_snapshot: str | None = None
    interval: tuple[float, float] | None = None
    n: int | None = None
    quality_flags: tuple[str, ...] = ()
    cited: bool = False

    @property
    def admitted(self) -> bool:
        return self.verified or self.cited


@dataclass(frozen=True)
class CapabilityEstimateValue:
    value: float
    low: float
    high: float
    sd: float


@dataclass(frozen=True)
class CapabilityDriverValue:
    record_id: str
    benchmark_id: str
    version: str | None
    loading: float
    weight: float
    recency_weight: float


@dataclass(frozen=True)
class RefinementEstimateValue:
    """A nested refinement estimate and how many tagged measurements moved it."""

    estimate: CapabilityEstimateValue
    #: 0 means no refinement evidence: the parent estimate, widened.
    evidence_count: int


def refinement_fallback_value(base: Any, prior_sd: float) -> RefinementEstimateValue:
    from decision.capability import refinement_fallback

    fallback = refinement_fallback(base, prior_sd)
    return RefinementEstimateValue(
        CapabilityEstimateValue(fallback.value, fallback.low, fallback.high, fallback.sd), 0
    )


class _Drivers(dict[tuple[str, str], tuple[CapabilityDriverValue, ...]]):
    """Materialise provenance only for a model/dimension being explained."""

    def __init__(self, raw: Mapping[str, Mapping[str, Any]] | None):
        super().__init__()
        self._raw = raw or {}

    def __missing__(self, pair):
        model_id, key = pair
        value = tuple(
            CapabilityDriverValue(
                record_id=row[0], benchmark_id=row[1], version=row[2],
                loading=float(row[3]), weight=float(row[4]),
                recency_weight=float(row[5]),
            )
            for row in self._raw.get(model_id, {}).get(key, ())
        )
        self[pair] = value
        return value


@dataclass(frozen=True)
class Bitset3:
    """Disjoint bitsets over ``candidates()``: bit ``i`` is candidate ``i``.

    ``not_applicable`` holds the candidates the fact cannot exist for (MODEL-638): a test on
    it neither passes, fails nor is unknown for them.
    """

    passing: int
    failing: int
    unknown: int
    not_applicable: int = 0

    def __post_init__(self) -> None:
        if (self.passing & self.failing or self.passing & self.unknown
                or self.failing & self.unknown
                or self.not_applicable & (self.passing | self.failing | self.unknown)):
            raise ValueError("a Bitset3's sets must be disjoint")


@runtime_checkable
class SnapshotIndex(Protocol):
    snapshot_id: str

    def candidates(self) -> Sequence[str]: ...

    def lifecycle(self, cid: str) -> Lifecycle: ...

    def fact(self, cid: str, facet_id: str) -> FactValue: ...

    def ids_where(self, facet_id: str, op: str, arg: Any) -> Bitset3: ...

    def evidence(self, cid: str, benchmark_id: str, *, measured_by: set[str] | None = None,
                 effort: str | None = None, harness: str | None = None,
                 after: date | None = None) -> Sequence[EvidenceValue]: ...

    def evidence_where(
        self,
        benchmark_id: str,
        op: str,
        arg: Any,
        *,
        measured_by: set[str] | None = None,
        effort: str | None = None,
        harness: str | None = None,
        after: date | None = None,
        direct: bool = False,
        domains: Iterable[str] = (),
    ) -> Bitset3: ...

    def direct_for(self, benchmark_id: str, domains: Iterable[str] = ()) -> bool: ...

    def evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[EvidenceValue]: ...

    def capability_estimate(
        self, cid: str, domain_id: str
    ) -> CapabilityEstimateValue | None: ...

    def capability_drivers(
        self, cid: str, domain_id: str
    ) -> Sequence[CapabilityDriverValue]: ...

    def evidence_record(self, cid: str, record_id: str) -> EvidenceValue | None: ...

    def kind(self, cid: str) -> Literal["model", "offering"]: ...

    def model_of(self, cid: str) -> str: ...

    def subscription_offerings(self) -> Sequence[Mapping[str, Any]]: ...


@runtime_checkable
class ExplanationIndex(SnapshotIndex, Protocol):
    """Snapshot metadata and retained records needed to transport a decision."""

    def require_explanation_records(self) -> None: ...
    def source_url(self, source_id: str) -> str: ...
    def record(self, record_id: str) -> Mapping[str, Any]: ...
    def facet_ids(self) -> tuple[str, ...]: ...
    def domain_ids(self) -> tuple[str, ...]: ...
    def benchmark_ids(self) -> tuple[str, ...]: ...
    def corpus_evidence(self) -> Iterator[tuple[str, EvidenceValue]]: ...
    def benchmark_domain_tags(self) -> dict[str, tuple[tuple[str, str], ...]]: ...
    def hardware_device(self, device_id: str) -> Mapping[str, Any] | None: ...
    def hardware_fit_records(self, model: str, sku: str) -> Sequence[Mapping[str, Any]]: ...


# ── inputs ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SnapshotInputs:
    """What a snapshot is compiled from. Records may be MODEL-134 objects or dicts."""

    models: Sequence[Any] = ()
    offerings: Sequence[Any] = ()
    subscriptions: Sequence[Any] = ()
    evidence: Sequence[Any] = ()
    #: Registered source ID -> URL.
    sources: Mapping[str, str] = field(default_factory=dict)
    #: Benchmark ID -> ((domain ID, directness), ...), from the benchmark pages.
    benchmark_domains: Mapping[str, Sequence[Sequence[str]]] = field(default_factory=dict)
    #: Benchmark measurement metadata used by the build-time capability fit.
    benchmark_metadata: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Benchmark ID -> ((refinement ID, directness), ...), from the benchmark
    #: pages (MODEL-189). IDs are registered in ``registry/refinements.yaml``.
    benchmark_refinements: Mapping[str, Sequence[Sequence[str]]] = field(default_factory=dict)
    #: The verification log. The latest verification of a target wins, over an
    #: inline one too.
    verifications: Sequence[Any] = ()
    #: Append-only records that supersede a cite-only fact's stale mismatch
    #: (MODEL-415, ``decision.supersession``). Empty: nothing is superseded.
    supersessions: Sequence[Any] = ()
    #: The owner's rulings past a recorded rule-15 disagreement (MODEL-551,
    #: ``decision.owner_ruling``) and the attempt log they resolve. A fact that carries
    #: ``derivation.owner_ruling`` is admitted only on a valid ruling.
    owner_rulings: Sequence[Mapping[str, Any]] = ()
    cited_attempts: Sequence[Mapping[str, Any]] = ()
    #: Fact id -> its latest filed claim, for facts whose latest claim is a ruling's
    #: (``decision.owner_ruling.latest_ruling_claims``): a ruling stands only while it is.
    owner_ruling_claims: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Fact id -> its queue events, for the same facts: a ruling stands at a build's cutoff
    #: only once its claim line is filed and checked by then (``owner_ruling.stands_at``).
    owner_ruling_history: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    #: ``(fact id, epoch)`` of the reopened epochs the rolling re-read recorded (MODEL-562): a
    #: ruling in a reopened epoch is admitted only on one (``owner_ruling.admits``).
    owner_ruling_reopened: frozenset[tuple[str, str]] = frozenset()
    #: ``owner_ruling.RulingInputs.legacy``: the untagged legacy splits a ruling may rest on.
    owner_ruling_legacy: frozenset[str] = frozenset()
    #: The board-owner registries (``decision.board_ruling.BoardRegistry``: source rows,
    #: publishers, benchmark owners) a ruled board row's sources are checked against (MODEL-569).
    #: ``None``: no ruled board row is admitted.
    board_registry: Any = None
    #: Append-only lines that clear one held mismatch on a fresh two-reader agreement (MODEL-552,
    #: ``decision.quarantine_clearing``), checked against ``cited_attempts``. A cited fact or
    #: board reading held by a mismatch is admitted only through a valid line.
    quarantine_clearings: Sequence[Mapping[str, Any]] = ()
    #: The rule-15 attempt log's raw lines: a clearing names its agreement by the hash of its
    #: exact line (``decision.quarantine_clearing.line_hash``), so a re-spelled row is no match.
    cited_attempt_lines: Sequence[str] = ()
    #: Verdict target id -> its queue events (``decision.quarantine_clearing.queue_history``), for
    #: the targets clearing lines name and every evidence id with a failed latest verdict: the
    #: record as filed at the verdict decides its epoch, and which reading the verdict is on.
    clearing_history: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    #: Target kind -> the verdict hashes of the reviewed grandfather list in the data
    #: (``verification/held-row-grandfather.json``): failed verdicts on row ids that were
    #: already gone when the ``held_row_missing`` check began. The list may only shrink.
    held_row_grandfather: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: Whether the build refuses a failed verdict on a vanished row id (``held_row_missing``).
    #: ``collect_repo`` turns it on, as on main, for every build from the private data checkout
    #: (the one that carries ``.engine-pin``), and for any build whose caller states the data is
    #: private; the engine's frozen public image and hand-built test inputs that name only a few
    #: records leave it off.
    check_held_rows: bool = False
    #: Rows the data has that a narrowed build leaves out on purpose (``narrow``): input field
    #: name -> the dropped rows. ``held_row_missing`` counts the ids the compiler would record for
    #: them in a whole build as present, so a narrowed build neither refuses a hold on a row that
    #: still exists nor hides a hold on a row a whole build would not see (MODEL-601).
    narrowed_rows: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)
    #: Whether ``retained-source-proof@1`` rows and a round-1 label matcher's rows on a null value
    #: stop counting (MODEL-491, ``decision.model.verification_row_counts``): on for every build
    #: from the private data, off for the engine's frozen public image, which builds as it was
    #: filed. Off by default; ``collect_repo(root, private=True)`` and every private-data entry
    #: point turn it on, from their own explicit argument, never from the environment.
    retire_rsp: bool = False
    #: MODEL-603: the source registry rows (``url``, ``kind``, ``publisher``) a stale-hold
    #: release is checked against (``decision.stale_hold_release``). Read by ``collect_repo``
    #: for private data that carries a release; empty: no release is honoured.
    release_sources: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: The listed held facts (``decision.held_list``, ``verification/held.jsonl``): a standing
    #: listing is served as held, never cited, and is not a gap; one that does not resolve fails
    #: the build (MODEL-491).
    held: Sequence[Mapping[str, Any]] = ()
    #: MODEL-491: the attempt log's pinned legacy prefix (``hold_evidence.read_legacy``) and
    #: the gate's refusal log lines (``hold_evidence.REFUSALS_FILE``), for the held list.
    cited_attempt_legacy: Sequence[str] = ()
    cited_refusal_lines: Sequence[str] = ()
    #: Lab id -> ``decision.labs.Lab``. Empty when the checkout has no lab registry.
    labs: Mapping[str, Any] = field(default_factory=dict)
    #: Sourced hardware YAML records. Metadata, never ranking candidates.
    hardware: Sequence[Mapping[str, Any]] = ()
    #: Exact workload measurements and estimate inputs, independently verified.
    hardware_fit_records: Sequence[Mapping[str, Any]] = ()


def _as_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    if hasattr(record, "model_dump"):
        return record.model_dump(mode="json", by_alias=True)
    raise SnapshotBuildError(f"not a record: {record!r}")


class RankedLog(dict):
    """``_Compiler._verification_log``'s ranked verdicts, carrying the rule they were ranked
    under (``retire``), so a function handed them checks a fact's inline record by the same rule,
    from its caller, never by looking the switch up (MODEL-491)."""

    retire: bool = False
    #: MODEL-603: the release records (``decision.stale_hold_release``) in log order. They are
    #: never verdicts; ``held_rows`` reads them only with ``release_inputs`` attached.
    releases: tuple[dict[str, Any], ...] = ()
    #: MODEL-603: the held-listing end records (``decision.held_list.is_end_row``) in log order.
    #: Never verdicts; ``held_list.standing`` reads them.
    ends: tuple[dict[str, Any], ...] = ()
    release_inputs: Any = None
    #: MODEL-603: the latest key-value "name not found" mismatch per key that the private rule
    #: no longer counts (``decision.model.name_not_found_row``). Never a verdict: kept only so a
    #: held listing read in such a verdict's clearing epoch still resolves (``held_list``).
    abstained: dict[tuple[str, str, str], dict[str, Any]] = {}


def _recompute_row(v: Mapping[str, Any]) -> bool:
    """Whether a logged row is a derived recompute (MODEL-577), by its method or verifier's."""
    verifier = v.get("verifier")
    methods = {v.get("method"), verifier.get("method") if isinstance(verifier, Mapping) else None}
    return DERIVED_RECOMPUTE_METHOD in methods


def _counts(v: Mapping[str, Any], *, retire: bool = False) -> bool:
    """Whether a logged row decides its value (``decision.model.verification_row_counts``): a
    same-family ``verified``, a retired method's row (``retained-source-proof@1``) and a label
    matcher's ``verified`` on a null value neither admit nor displace (MODEL-491)."""
    return verification_row_counts(v, retire=retire)


def bound_verdict(log: RankedLog, kind: str, rid: Any, inline: Any, value: Any, *,
                  unordered: bool, facet: Any = None,
                  logged: Sequence[str] | None = None) -> tuple[dict | None, bool]:
    """The winning verification record of ``value`` (or ``None``), and whether it is unsure,
    over ``log`` (``_Compiler._verification_log``): the build's own test, which the rule-15 gate
    asks too (MODEL-638). ``logged`` is the value hashes ``log`` holds for ``(kind, rid)``,
    when the caller has them indexed.

    A record counts when its ``value_hash`` binds ``value``; for an
    unordered facet, any order of the same members (MODEL-416). Past
    ``LEGACY_ORDERINGS_MAX_MEMBERS`` a legacy hash of another order cannot
    be found, so a newer failed outcome on a hash that does not bind might
    still be this set's: the verdict is then unsure, and the value is held.
    """
    inline_record = None if inline is None else _as_dict(inline)
    if inline_record is not None:
        target = inline_record.get("target") or {}
        if (rid is None or target.get("kind") != kind or target.get("id") != rid
                or not _counts(inline_record, retire=log.retire)):
            inline_record = None
    inline_hash = (None if inline_record is None
                   else inline_record.get("target", {}).get("value_hash"))
    if logged is None:
        logged = ([] if rid is None else
                  [h for k, i, h in log if k == kind and i == str(rid)])
    bound = matching_value_hashes(
        value, [*logged, *([inline_hash] if inline_hash else [])], unordered=unordered)
    entries = [] if inline_record is None else [
        (str(inline_record["date"]), 0, inline_record, inline_hash in bound)]
    entries += [(*log[(kind, str(rid), h)], h in bound) for h in logged]
    # MODEL-577: a derived-recompute row decides only a derived facet, by the fact's own
    # facet, not only its id: on a page fact it is never a second key, whatever the id says.
    entries = [entry for entry in entries
               if not _recompute_row(entry[2]) or (kind == "fact" and facet in DERIVED_FACETS)]
    best = None
    for entry in entries:
        if entry[3] and (best is None or entry[:2] >= best[:2]):
            best = entry
    unsure = exceeds_legacy_orderings(value, unordered=unordered) and any(
        not entry[3] and entry[2]["outcome"] != "verified"
        and (best is None or entry[:2] > best[:2])
        for entry in entries)
    return (None if best is None else best[2]), unsure


def fact_measurement_stale(fact: Mapping[str, Any], as_of: date | None) -> bool:
    """Whether a fact's measurement is stale on ``as_of``: the build's ``stale_measurement``
    test, which the site loader asks too (MODEL-491 review). No measurement, or no day, is never
    stale."""
    raw = fact.get("measurement") if isinstance(fact, Mapping) else None
    if raw is None or as_of is None:
        return False
    return Measurement.model_validate(_as_dict(raw)).stale(as_of)


#: The rejection a standing listed held fact gets (``decision.held_list``): never a gap.
HELD_LISTED = "held (listed)"


def _offering_id(o: Mapping[str, Any]) -> str:
    return f"{o['provider']}/{o['model']}/{o['region']}/{o['tier']}"


#: The row-bearing inputs ``narrow`` may drop rows from (``_Compiler.narrowed_seen_ids`` knows
#: how each one's verdict target ids are recorded). A field not named here cannot be narrowed.
#: Evidence is not narrowable: a hold on a board reading's earlier id is carried by the current
#: rows of its model and benchmark (``missing_holds``), which a narrowed build would not have.
#: Models are narrowable for the held list (``_Compiler.held_listed``) only: the held-row replay
#: records nothing for a dropped model (its jurisdiction inheritance is not replayed), so a
#: failed verdict on one of its facts is still reported missing; a narrowed build is never more
#: lenient than a whole build (MODEL-601).
NARROWABLE = ("models", "offerings", "subscriptions", "hardware", "hardware_fit_records")


def _row_key(row: Any) -> str:
    return json.dumps(_as_dict(row), sort_keys=True, default=str)


def _card_identity(name: str, row: Any) -> str | None:
    """The subject a row of input ``name`` files under, or ``None`` when it names none."""
    try:
        r = _as_dict(row)
        if name == "models":
            return str(r["id"])
        if name == "offerings":
            return _offering_id(r)
        if name == "subscriptions":
            return f"{r['provider']}/subscription/{r['plan']}"
        return str(r["id"])
    except (KeyError, TypeError, SnapshotBuildError):
        return None


def narrow(inputs: SnapshotInputs, **kept: Sequence[Any]) -> SnapshotInputs:
    """``inputs`` with only the ``kept`` rows of each named field, for a build that serves a part
    of the data (the premier lineup's, the admission drafter's one-model audit). Every row left
    out joins ``narrowed_rows``, so the held-row check still counts the ids a whole build would
    record for it as present: a failed verdict on a row the data has is neither reported missing
    nor released by the narrowing, and one on a row a whole build would not see is still
    reported. The held list resolves its listings on dropped cards against the dropped rows, as a
    whole build would (MODEL-601). Raises ``ValueError`` for a field ``narrow`` cannot narrow."""
    unknown = set(kept) - set(NARROWABLE)
    if unknown:
        raise ValueError(f"narrow cannot drop rows of {sorted(unknown)}")
    narrowed = {name: tuple(rows) for name, rows in inputs.narrowed_rows.items()}
    for name, rows in kept.items():
        keep = {_row_key(row) for row in rows}
        # A row the build keeps in another version (a drafted card) supersedes every earlier
        # version of that card: none of them stays behind to be resolved or replayed, now or
        # after a later narrowing (MODEL-601).
        superseded = {i for row in rows if (i := _card_identity(name, row)) is not None}
        dropped = tuple(row for row in getattr(inputs, name) if _row_key(row) not in keep
                        and _card_identity(name, row) not in superseded)
        earlier = tuple(row for row in narrowed.get(name, ())
                        if _card_identity(name, row) not in superseded)
        if earlier or dropped:
            narrowed[name] = (*earlier, *dropped)
        else:
            narrowed.pop(name, None)
    return replace(inputs, **{name: tuple(rows) for name, rows in kept.items()},
                   narrowed_rows=narrowed)


def check_identity_region(region: str) -> None:
    """Refuse an offering region that is neither registered nor an ISO alpha-2 code."""
    from decision.regions import require_identity_region

    try:
        require_identity_region(region)
    except ValueError as exc:
        raise SnapshotError(str(exc)) from exc


def check_stored_region(oid: str, value: Any, error: type[SnapshotError] = SnapshotError) -> None:
    """Refuse a known ``offering.region`` value that is neither a registered name
    nor a country set (MODEL-326, MODEL-671), naming the offering and the facet."""
    from decision.regions import stored_region_error

    reason = stored_region_error(value)
    if reason is not None:
        raise error(f"offering {oid}: offering.region {reason}")
    if isinstance(value, str):
        check_identity_region(value)


def check_snapshot_offering_regions(content: Mapping[str, Any]) -> None:
    """Refuse a snapshot whose offering identity region is not registered.

    Lineup and archive are both checked, so a load that skips the archive
    still refuses a bad region stored there. A known string fact is checked
    too: the identity name and a sourced region name must each be registered.
    A list of alpha-2 codes is a country set, not an identity name (MODEL-326).
    Any other known value is malformed and refused (MODEL-671).
    """
    from decision.regions import identity_region

    for section_name in ("lineup", "archive"):
        section = content.get(section_name) or {}
        candidates = section.get("candidates") or ()
        column = (section.get("facets") or {}).get("offering.region") or {}
        by_local = {
            row: (state, value)
            for row, state, value in zip(
                column.get("row") or (), column.get("state") or (), column.get("value") or (),
            )
        }
        for local, cand in enumerate(candidates):
            if cand.get("kind") != "offering":
                continue
            oid = str(cand.get("id") or "")
            check_identity_region(identity_region(oid))
            stored = by_local.get(local)
            if stored is not None and has_value(stored[0]):
                check_stored_region(oid, stored[1])


# ── canonical form, hash and signature ─────────────────────────────────────


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def content_hash(content: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(content)).hexdigest()


def snapshot_id_for(digest: str) -> str:
    return "snap_" + digest.removeprefix("sha256:")[:16]


def _key_bytes(key: bytes | str | None) -> bytes | None:
    if key is None or key == "" or key == b"":
        return None
    return key.encode("utf-8") if isinstance(key, str) else key


def _sign(digest: str, key: bytes) -> str:
    return hmac.new(key, digest.encode("ascii"), hashlib.sha256).hexdigest()


_FROM_ENV: Any = object()


def env_key() -> bytes | None:
    """The signing key from ``MODELSPEC_SNAPSHOT_KEY``, or ``None``."""
    return _key_bytes(os.environ.get(KEY_ENV))


@dataclass(frozen=True)
class Ed25519Signer:
    """One build-time signing key and the public key ID written beside it."""

    key_id: str
    private_key: bytes | str

    def sign(self, digest: str) -> str:
        key = _load_ed25519_private_key(self.private_key)
        signature = key.sign(digest.encode("ascii"))
        return base64.b64encode(signature).decode("ascii")


def _load_ed25519_private_key(value: bytes | str):
    """Parse an Ed25519 private key from PEM, raw bytes, or raw base64."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    encoded = value.encode("ascii") if isinstance(value, str) else value
    if encoded.lstrip().startswith(b"-----BEGIN"):
        key = serialization.load_pem_private_key(encoded, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise SnapshotBuildError("the snapshot signing key is not an Ed25519 private key")
        return key
    if len(encoded) != 32:
        try:
            encoded = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise SnapshotBuildError(
                "the Ed25519 private key must be PEM or raw base64"
            ) from exc
    if len(encoded) != 32:
        raise SnapshotBuildError("the raw Ed25519 private key must contain 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(encoded)


def load_public_keys(path: str | Path | None = None) -> dict[str, bytes]:
    """Read the pinned Ed25519 key set shipped by the CLI and public site."""
    path = PUBLIC_KEY_SET_PATH if path is None else path
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise SnapshotIntegrityError(f"could not read the pinned snapshot keys: {exc}") from exc
    if (not isinstance(raw, dict) or raw.get("format") != "modelspec.snapshot-keys"
            or raw.get("version") != 1 or not isinstance(raw.get("keys"), list)):
        raise SnapshotIntegrityError("the pinned snapshot key set has an invalid format")
    keys: dict[str, bytes] = {}
    for row in raw["keys"]:
        try:
            if row["alg"] != ED25519_SIGNATURE_ALG:
                raise ValueError("unsupported algorithm")
            key_id = str(row["key_id"])
            public = base64.b64decode(row["public_key"], validate=True)
            if not key_id or len(public) != 32 or key_id in keys:
                raise ValueError("invalid key")
        except (KeyError, TypeError, ValueError) as exc:
            raise SnapshotIntegrityError(
                "the pinned snapshot key set contains an invalid key"
            ) from exc
        keys[key_id] = public
    return keys


def env_ed25519_signer() -> Ed25519Signer | None:
    """Match the CI private key to its ID in the pinned public key set."""
    value = os.environ.get(ED25519_KEY_ENV)
    if not value:
        return None
    key = _load_ed25519_private_key(value)
    from cryptography.hazmat.primitives import serialization

    public = key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    public_keys = load_public_keys()
    if not public_keys:
        warnings.warn(
            f"{ED25519_KEY_ENV} is set but {PUBLIC_KEY_SET_PATH.name} contains no keys; "
            "skipping Ed25519 signing",
            RuntimeWarning,
            stacklevel=2,
        )
        return None
    for key_id, candidate in public_keys.items():
        if hmac.compare_digest(public, candidate):
            return Ed25519Signer(key_id, value)
    raise SnapshotBuildError(
        f"the {ED25519_KEY_ENV} public key is not in {PUBLIC_KEY_SET_PATH.name}"
    )


VOCABULARY_SIGNATURES_FIELD = "signatures"
_VOCABULARY_DOMAIN = "modelspec.vocabulary\n"


def vocabulary_digest(vocabulary: Mapping[str, Any]) -> str:
    """SHA-256 of the vocabulary with its own ``signatures`` block left out."""
    body = {k: v for k, v in vocabulary.items() if k != VOCABULARY_SIGNATURES_FIELD}
    return "sha256:" + hashlib.sha256(canonical_json(body)).hexdigest()


def _vocabulary_message(vocabulary: Mapping[str, Any]) -> bytes:
    return (_VOCABULARY_DOMAIN + vocabulary_digest(vocabulary)).encode("ascii")


def sign_vocabulary(vocabulary: Mapping[str, Any], signer: Ed25519Signer) -> dict[str, Any]:
    """Return the vocabulary with an Ed25519 signature made by the snapshot's key (MODEL-227).

    The signed message is domain-separated from the snapshot's, so a snapshot
    signature can never be replayed as a vocabulary signature. The vocabulary's
    own ``snapshot`` field is inside the digest, which ties it to one snapshot.
    """
    key = _load_ed25519_private_key(signer.private_key)
    value = base64.b64encode(key.sign(_vocabulary_message(vocabulary))).decode("ascii")
    signed = {k: v for k, v in vocabulary.items() if k != VOCABULARY_SIGNATURES_FIELD}
    signed[VOCABULARY_SIGNATURES_FIELD] = [
        {"alg": ED25519_SIGNATURE_ALG, "key_id": signer.key_id, "value": value}
    ]
    return signed


def verify_vocabulary(vocabulary: Mapping[str, Any]) -> str:
    """Check a vocabulary against the pinned Ed25519 key set.

    Returns ``"verified"``, ``"unsigned"`` (no signature block: a vocabulary
    published before MODEL-227) or ``"unpinned"`` (the pinned set is empty, the
    same hash-only mode the snapshot loader allows). Raises
    ``SnapshotIntegrityError`` when a signature block is present and none of its
    signatures verifies.
    """
    signatures = vocabulary.get(VOCABULARY_SIGNATURES_FIELD)
    if signatures is None:
        return "unsigned"
    public_keys = load_public_keys()
    if not public_keys:
        return "unpinned"
    if not isinstance(signatures, list) or not signatures:
        raise SnapshotIntegrityError("the vocabulary signature block is malformed")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    message = _vocabulary_message(vocabulary)
    for row in signatures:
        try:
            if row["alg"] != ED25519_SIGNATURE_ALG:
                continue
            public = public_keys.get(str(row["key_id"]))
            if public is None:
                continue
            Ed25519PublicKey.from_public_bytes(public).verify(
                base64.b64decode(row["value"], validate=True), message
            )
        except (KeyError, TypeError, ValueError, InvalidSignature):
            continue
        return "verified"
    raise SnapshotIntegrityError(
        "the vocabulary has no valid Ed25519 signature from a pinned key"
    )


def _record_fields(
    record: Mapping[str, Any], prefix: tuple[str, ...] = (),
) -> Iterable[tuple[tuple[str, ...], Any]]:
    for key, value in record.items():
        path = (*prefix, key)
        if isinstance(value, dict) and value:
            yield from _record_fields(value, path)
        else:
            yield path, value


def _pack_records(records: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Intern repeated provenance values, including verification and source data.

    Nested dictionary paths preserve absent fields, explicit nulls and empty
    dictionaries distinctly. Values stay JSON until a record is requested.
    """
    flattened = {rid: dict(_record_fields(record)) for rid, record in records.items()}
    fields = sorted({path for record in flattened.values() for path in record})
    values: list[str] = []
    positions: dict[bytes, int] = {}
    rows = {}
    for rid, record in sorted(flattened.items()):
        row = []
        for path in fields:
            if path not in record:
                row.append(None)
                continue
            encoded = canonical_json(record[path])
            if encoded not in positions:
                positions[encoded] = len(values)
                values.append(encoded.decode("utf-8"))
            row.append(positions[encoded])
        rows[rid] = row
    return {"fields": fields, "values": values, "rows": rows}


def _pack_row(row: Any) -> Any:
    """One record-table row as an array of shifted positions, or the row as loaded.

    A JSON row holds ``None`` or an int object for every field, several
    hundred bytes per record in the Worker. Packed, position ``p`` is stored
    as ``p + 1`` and an absent field as 0, in two bytes per field (four when a
    position needs them). ``_unpack_record`` reads back exactly the loaded
    row. A row that is not a list of ``None`` and non-negative ints is
    returned unchanged (MODEL-417).
    """
    if type(row) is not list or -1 in row:
        return row
    try:
        shifted = [0 if position is None else position + 1 for position in row]
        try:
            return array("H", shifted)
        except OverflowError:
            return array("I", shifted)
    except (TypeError, OverflowError):
        return row


#: The streaming loader packs each row as soon as it is decoded, so the JSON
#: lists of a whole table are never held at once (MODEL-417).
_RECORD_TABLE_TRANSFORMS = {"rows": {"*": {None: _pack_row}}}
_SNAPSHOT_TRANSFORMS = {"record_table": _RECORD_TABLE_TRANSFORMS,
                        "hardware_fit_record_table": _RECORD_TABLE_TRANSFORMS}


def _unpack_record(table: Mapping[str, Any], rid: str) -> dict[str, Any]:
    record: dict[str, Any] = {}
    row = table["rows"][rid]
    if type(row) is array:
        row = [None if position == 0 else position - 1 for position in row]
    for path, position in zip(table["fields"], row):
        if position is None:
            continue
        target = record
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = json.loads(table["values"][position])
    return record


# ── the built snapshot ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Snapshot:
    content: Mapping[str, Any]
    content_hash: str
    snapshot_id: str

    def envelope(self, key: bytes | str | None = _FROM_ENV,
                 ed25519_signer: Ed25519Signer | None | Any = _FROM_ENV) -> dict[str, Any]:
        key = env_key() if key is _FROM_ENV else _key_bytes(key)
        signature = None if key is None else {"alg": SIGNATURE_ALG,
                                              "value": _sign(self.content_hash, key)}
        signer = env_ed25519_signer() if ed25519_signer is _FROM_ENV else ed25519_signer
        signatures = [] if signer is None else [{
            "alg": ED25519_SIGNATURE_ALG,
            "key_id": signer.key_id,
            "value": signer.sign(self.content_hash),
        }]
        return {"format": FORMAT, "format_version": FORMAT_VERSION,
                "snapshot_id": self.snapshot_id, "content_hash": self.content_hash,
                "signature": signature, "signatures": signatures, "content": self.content}

    def to_bytes(self, key: bytes | str | None = _FROM_ENV,
                 ed25519_signer: Ed25519Signer | None | Any = _FROM_ENV) -> bytes:
        buf = io.BytesIO()
        # A fixed mtime and no file name keep the gzip header deterministic.
        with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
            gz.write(canonical_json(self.envelope(key, ed25519_signer)))
        return buf.getvalue()

    def write(self, path: str | Path, *, key: bytes | str | None = _FROM_ENV,
              ed25519_signer: Ed25519Signer | None | Any = _FROM_ENV) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.to_bytes(key, ed25519_signer))
        return path


# ── building ───────────────────────────────────────────────────────────────


class _Compiler:
    def __init__(self, inputs: SnapshotInputs, registry: Any, guard: ExcludedSources | None,
                 as_of: date | None = None, allow_fixture_measurements: bool = False,
                 source_cache: Any = None):
        self.inputs = inputs
        self.as_of = as_of
        self.allow_fixture_measurements = allow_fixture_measurements
        self.source_cache = source_cache
        self.registry = registry
        self.guard = guard
        self.sources = {str(k): str(v) for k, v in inputs.sources.items()}
        #: subject id (``None`` when a record names none) -> why its records stayed out.
        self.excluded: dict[str | None, Counter[str]] = {}
        #: (subject, facet) -> (reason, source URLs), for the gate's messages.
        self.rejected: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {}
        self.retire = inputs.retire_rsp
        self.log = self._verification_log(inputs.verifications, retire=self.retire)
        if self.retire and inputs.release_sources:
            # MODEL-603: on the private data, a stale mismatch a new two-family agreement
            # released is checked against the attempt log and the source registry rows.
            from decision.stale_hold_release import ReleaseInputs, attach

            attach(self.log, ReleaseInputs(lambda: self._clearing_log(),
                                           dict(inputs.release_sources),
                                           self._clearing_cutoff()))
        #: (subject, facet) of each standing listed held fact (``decision.held_list``), resolved
        #: on first use, once every attempt and clearing input is set.
        self._held_listed: set[tuple[str, str]] | None = None
        #: (kind, id) -> the value hashes the log holds a counting row for.
        self.logged_hashes: dict[tuple[str, str], list[str]] = {}
        for log_kind, log_id, log_hash in self.log:
            self.logged_hashes.setdefault((log_kind, log_id), []).append(log_hash)
        #: Supersession records by (fact id, value hash). Every row is validated
        #: here, so a malformed store fails the build even when no fact needs it.
        #: Only a compile with records imports ``decision.supersession``; the
        #: Worker never compiles, so the module stays unimported there.
        self._supersessions = self._supersession_index(inputs.supersessions)
        self.owner_rulings = tuple(dict(r) for r in inputs.owner_rulings)
        self.cited_attempts = tuple(dict(a) for a in inputs.cited_attempts)
        self.owner_ruling_claims = {str(k): dict(v) for k, v in inputs.owner_ruling_claims.items()}
        self.owner_ruling_history = {str(k): tuple(v)
                                     for k, v in inputs.owner_ruling_history.items()}
        self.owner_ruling_reopened = frozenset(inputs.owner_ruling_reopened)
        self.owner_ruling_legacy = frozenset(inputs.owner_ruling_legacy)
        self.quarantine_clearings = tuple(dict(r) for r in inputs.quarantine_clearings)
        self._attempt_log: Any = None
        #: Retained-page corrections the build's test refused (MODEL-573); a count, no ids.
        self.refused_corrections = 0
        #: (kind, id) of every fact and board row the data has, admitted or not (MODEL-552).
        self.seen_ids: set[tuple[str, str]] = set()
        #: Every board row the data has, for the queue-proven predecessor test.
        self.evidence_rows: list[dict[str, Any]] = []
        #: Hashes of the verdicts a clearing line admitted a row through.
        self.cleared_verdicts: set[str] = set()
        #: record ID -> the mismatches a supersession retired, for provenance.
        self.superseded: dict[str, list[dict[str, Any]]] = {}
        #: subject id -> {"kind", "model", "lifecycle"}
        self.subjects: dict[str, dict[str, Any]] = {}
        #: subject id -> facet -> [state, value, source ids]
        self.facts: dict[str, dict[str, list[Any]]] = {}
        #: subject id -> facet -> the admitted fact's measurement block.
        self.measurements: dict[str, dict[str, dict[str, Any]]] = {}
        self.facet_subject: dict[str, str] = {}
        self.evidence: dict[str, list[list[Any]]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.fact_records: dict[str, dict[str, str]] = {}
        self.price_periods: dict[str, list[tuple[date | None, date | None]]] = {}
        self.labs: Mapping[str, Any] = inputs.labs
        self.hardware: dict[str, dict[str, Any]] = {}
        #: Counts only: cards with unregistered sources, and those URLs.
        self.unregistered_hardware = [0, 0]
        #: Refused mismatch supersessions by fixed reason wording; no record ids.
        self.refused_supersessions: Counter[str] = Counter()
        self.hardware_fit: list[dict[str, Any]] = []
        #: Premier models whose lab recorded a sourced null jurisdiction.
        self.jurisdiction_null_ok: set[str] = set()
        #: Facet -> card rows (admitted or rejected) a derived ``not_applicable`` replaced
        #: (MODEL-638). Counts for the audit and the log, never the content.
        self.not_applicable_overrode: Counter[str] = Counter()
        #: Models whose ``model.class`` fact and ``model_type`` name two different classes,
        #: counted only when the registry names a pair.
        self.class_signals_disagree = 0
        #: Whether the registry names any (facet, class) pair, read on the first model.
        self._names_a_pair: bool | None = None

    # verification ------------------------------------------------------------

    @staticmethod
    def _verification_log(
        rows: Iterable[Any], *, retire: bool = False,
    ) -> RankedLog:
        from decision.model import name_not_found_row
        from decision.held_list import is_end_row
        from decision.stale_hold_release import is_release_row

        latest = RankedLog()
        latest.retire = retire
        releases = []
        ends = []
        abstained: dict[tuple[str, str, str], tuple[str, int, dict[str, Any]]] = {}
        for i, raw in enumerate(rows):
            v = _as_dict(raw)
            if is_release_row(v):
                releases.append(v)  # a release record, never a verdict (MODEL-603)
            if is_end_row(v):
                ends.append(v)  # a held-listing end record, never a verdict (MODEL-603)
            if not _counts(v, retire=retire):
                if retire and name_not_found_row(v):
                    target = v["target"]
                    akey = (target["kind"], target["id"], str(target.get("value_hash") or ""))
                    if akey not in abstained or (str(v["date"]), i + 1) >= abstained[akey][:2]:
                        abstained[akey] = (str(v["date"]), i + 1, v)
                continue
            target = v["target"]
            key = (target["kind"], target["id"], str(target.get("value_hash") or ""))
            entry = (str(v["date"]), i + 1, v)
            if key not in latest or entry[:2] >= latest[key][:2]:
                latest[key] = entry
        latest.releases = tuple(releases)
        latest.ends = tuple(ends)
        latest.abstained = {key: row for key, (_, _, row) in abstained.items()}
        return latest

    def _unordered(self, kind: str, facet_id: Any) -> bool:
        """An unordered set facet's verifications bind its members, not their order.

        Without a registry, the repository's own decides, as ``Fact`` validation does.
        """
        if kind != "fact" or facet_id is None:
            return False
        registry = self.registry if self.registry is not None else default_registry()
        try:
            return unordered_facet(registry.facet(str(facet_id)))
        except KeyError:
            return False

    def _repeats_a_member(self, facet_id: str, value: Any) -> bool:
        """A set value names each member once, on every path, cited or not (MODEL-416)."""
        if not isinstance(value, list):
            return False
        registry = self.registry if self.registry is not None else default_registry()
        try:
            value_type = registry.facet(facet_id).value_type
        except KeyError:
            return False
        if getattr(value_type, "kind", value_type) != "set":
            return False
        members = [json.dumps(member, sort_keys=True) for member in value]
        return len(set(members)) != len(members)

    def _names_a_non_country(self, facet_id: str, value: Any) -> bool:
        """A country-code set names only assigned ISO 3166-1 alpha-2 codes, on every path,
        cited or not (MODEL-663): a spec refuses any other value, so none may be served.
        ``offering.region`` also takes a provider's region name, which the identity check reads.
        """
        if facet_id == "offering.region" or not isinstance(value, list):
            return False
        registry = self.registry if self.registry is not None else default_registry()
        try:
            value_type = registry.facet(facet_id).value_type
        except KeyError:
            return False
        if getattr(value_type, "values_from", None) != "iso_3166_1_alpha_2":
            return False
        from decision.regions import is_country_code

        return any(not isinstance(member, str) or not is_country_code(member) for member in value)

    def _verdicts(self, kind: str, rid: Any, inline: Any, value: Any,
                  facet: Any = None) -> tuple[dict | None, bool]:
        """The winning verification record (or ``None``), and whether it is unsure: see
        ``bound_verdict``."""
        logged = (self.logged_hashes.get((kind, str(rid)), [])
                  if rid is not None else [])
        return bound_verdict(self.log, kind, rid, inline, value,
                             unordered=self._unordered(kind, facet), facet=facet, logged=logged)

    def _verification(self, kind: str, rid: Any, inline: Any, value: Any,
                      facet: Any = None) -> dict | None:
        """The winning verification record, or ``None``. See ``_verdicts``."""
        return self._verdicts(kind, rid, inline, value, facet)[0]

    def _outcome(self, kind: str, rid: Any, inline: Any, value: Any, facet: Any = None) -> str:
        record, unsure = self._verdicts(kind, rid, inline, value, facet)
        if unsure:
            return "unbound"
        return "unverified" if record is None else str(record["outcome"])

    def _retain(self, kind: str, record: dict, citation: dict | None = None) -> str:
        if kind == "evidence" and "baseline" in record:
            # MODEL-537: the baseline is internal and never enters a snapshot or its record_table.
            record = {k: v for k, v in record.items() if k != "baseline"}
        if kind == "evidence" and "derivation" in record:
            # The cited-change derivation (readers, prompt hashes, manifests) is internal: it
            # never enters a snapshot or its record_table.
            record = {k: v for k, v in record.items() if k != "derivation"}
        if kind == "fact" and isinstance(record.get("derivation"), Mapping):
            # The owner's ruling (MODEL-551) is internal, and so is the cited-change block a
            # ruled re-read fact keeps, a clearing made (MODEL-552) or a retained-page correction
            # made (MODEL-573): one served form, shared with the site exports.
            from decision.owner_ruling import has_internal, served_fact

            if has_internal(record):
                record = served_fact(record)
        rid = str(record.get("id") or content_hash(record))
        value = (
            fact_verification_value(record)
            if kind == "fact"
            else evidence_verification_value(record)
        )
        retained = dict(record)
        retained.pop("citation", None)
        retained["verification"] = self._verification(
            kind, record.get("id"), record.get("verification"), value, record.get("facet"))
        if citation is not None:
            retained.update(verification=None, citation=citation)
            if rid in self.superseded:
                retained["superseded_mismatches"] = self.superseded[rid]
        if rid in self.records and self.records[rid] != retained:
            raise SnapshotBuildError(f"duplicate record ID {rid}")
        self.records[rid] = retained
        return rid

    # admission ---------------------------------------------------------------

    @staticmethod
    def _source_ids(refs: Iterable[Any]) -> list[str]:
        return sorted({str(_as_dict(r)["source_id"]) for r in refs or ()})

    def _admit(self, kind: str, rid: Any, inline: Any, value: Any, source_ids: list[str],
               extra_urls: Iterable[Any] = (), benchmark: Any = None,
               citation: dict | None = None, facet: Any = None,
               refs: Sequence[Any] = (), record: Mapping[str, Any] | None = None,
               subject: str | None = None) -> str | None:
        """Why a record stays out, or ``None`` when it enters.

        A cited fact's mismatch can be superseded (MODEL-415): see
        ``_supersede``. The fact then enters as cited, never as verified. A cited
        fact's mismatch can also be cleared by a fresh two-reader agreement
        (MODEL-552): see ``_cleared_fact``. A cited board reading whose earlier ids
        hold a verdict enters only once each is cleared (``_reading_hold``).
        """
        if rid is not None:
            self.seen_ids.add((kind, str(rid)))
        urls = [self.sources[s] for s in source_ids if s in self.sources]
        if self.guard is not None and (any(self.guard.url(u) for u in [*urls, *extra_urls])
                                       or (benchmark is not None
                                           and self.guard.benchmark(benchmark))):
            return "excluded_source"
        outcome = self._outcome(kind, rid, inline, value, facet)
        if outcome == "unbound":
            return "quarantined (unbound set verification)"
        if kind == "fact" and citation is not None and outcome == "mismatch":
            refused = self._supersede(rid, inline, value, refs, facet)
            if refused is not None and not self._cleared_fact(
                    subject, record, rid, inline, value, facet):
                return refused
        elif citation is not None and outcome in {"mismatch", "unreachable"} \
                and not (kind == "evidence" and outcome == "mismatch" and record is not None
                         and subject is not None and self.quarantine_clearings):
            # A cited board row whose own id and value hold a mismatch goes on to
            # ``_reading_hold``, which admits it only through a clearing line (MODEL-552).
            return f"quarantined ({outcome})"
        if citation is None and outcome != "verified":
            return f"quarantined ({outcome})"
        if not source_ids:
            return "unsourced"
        if len(urls) != len(source_ids):
            return "unresolved_source"
        if kind == "evidence" and citation is None:
            from decision.retention import is_cite_only_restrictive

            if any(is_cite_only_restrictive(url) for url in [*urls, *extra_urls]):
                return "quarantined (cited)"
        if kind == "evidence" and citation is not None and record is not None \
                and subject is not None:
            return self._reading_hold(subject, record)
        if kind == "fact" and citation is not None and record is not None \
                and subject is not None:
            return self._fact_hold(subject, record, rid, inline, value, facet)
        return None

    # quarantine clearing (MODEL-552) ------------------------------------------

    def held_listed(self) -> set[tuple[str, str]]:
        """The standing listed held facts (``decision.held_list.standing``). A listing that does
        not resolve fails the build, by counts and fixed phrases only."""
        if self._held_listed is None:
            if not self.inputs.held:
                self._held_listed = set()
            else:
                from decision.held_list import standing, summary
                from decision.retention import TermsRegisterUnreadable, require_terms_register
                from schema import private_data

                if private_data():  # MODEL-669: refuse up front, not as an ended-listing problem
                    try:
                        require_terms_register()
                    except TermsRegisterUnreadable as error:
                        raise SnapshotBuildError(str(error)) from None
                facts: dict[tuple[str, str], dict] = {}

                def card_facts(rows: Iterable[Any], owner: Callable[[Any], str | None] | None = None
                               ) -> dict[tuple[str, str], dict]:
                    found: dict[tuple[str, str], dict] = {}
                    for raw in rows:
                        card = owner(raw) if owner is not None else None
                        for f in _as_dict(raw).get("facts") or ():
                            f = _as_dict(f)
                            subject = (f.get("subject") or {}).get("id")
                            # A dropped card's fact counts only on its own card: a whole build
                            # refuses a fact that names another owner (``_authored_facts``).
                            if isinstance(subject, str) and (owner is None or subject == card):
                                found[(subject, str(f.get("facet")))] = f
                    return found

                kept = card_facts([*self.inputs.models, *self.inputs.offerings,
                                   *self.inputs.subscriptions])
                # A listing on a card a narrowed build left out (``narrow``) resolves against
                # that card's rows, as in a whole build; a card this build keeps, even in another
                # version (a drafted model), resolves only against the kept version (MODEL-601).
                kept_subjects = {subject for subject, _ in kept} | {
                    i for name in ("models", "offerings", "subscriptions")
                    for row in getattr(self.inputs, name)
                    if (i := _card_identity(name, row)) is not None}
                narrowed = self.inputs.narrowed_rows
                for name in ("models", "offerings", "subscriptions"):
                    facts.update({key: f for key, f in card_facts(
                        narrowed.get(name, ()), lambda r, n=name: _card_identity(n, r)).items()
                        if key[0] not in kept_subjects})
                facts.update(kept)
                # MODEL-660: a lab-level record (``decision.labs``) is listed at its own location,
                # ``lab:<id>``, never at a model that inherits it.
                for key, record in self._lab_records().items():
                    facts.setdefault(key, record)
                # MODEL-607: a ruled fact's listing ends on its ruling, by the same test.
                try:
                    self.log.ruling_inputs = self._ruling_inputs()
                except AttributeError:
                    pass  # a plain mapping carries none: a ruled listing stands
                listed, problems = standing(
                    self.inputs.held, fact_at=lambda s, fa: facts.get((s, fa)),
                    log=self._clearing_log(), verdicts=self.log,
                    clearings=self.quarantine_clearings, sources=self.sources,
                    history=self.inputs.clearing_history, cutoff=self._clearing_cutoff(),
                    refusals=self.inputs.cited_refusal_lines,
                    legacy=self.inputs.cited_attempt_legacy)
                if problems:
                    raise SnapshotBuildError(
                        f"held list: {len(problems)} listing(s) do not resolve "
                        f"({summary(problems)})")
                self._held_listed = listed
        return self._held_listed

    def _lab_records(self) -> dict[tuple[str, str], dict]:
        """Each known lab-level record (``decision.labs.Lab.fact``) by its own subject and facet."""
        out: dict[tuple[str, str], dict] = {}
        for lab in self.labs.values():
            if lab.codes is None:
                continue
            record = lab.fact()
            out[(str(record["subject"]["id"]), str(record["facet"]))] = record
        return out

    def _holder(self, sid: str, record: Mapping[str, Any]) -> str:
        """The subject a hold must name to hold ``record`` as filed at ``sid`` (MODEL-660).

        A card's own fact names its card (``_authored_facts`` refuses any other subject), so its
        holder is ``sid``. A lab-level record the model inherits (``_inherit_jurisdiction``)
        names its lab, ``lab:<id>``: a hold on the model's own fact does not hold it, and a hold
        that names the lab record holds it on every model that inherits it."""
        from decision.labs import FACET, lab_id_of

        subject = (record.get("subject") or {}).get("id")
        if (record.get("facet") == FACET and subject == f"lab:{lab_id_of(sid)}"
                and lab_id_of(sid) in self.labs):
            return str(subject)
        return sid

    def _held_at_cutoff(self, sid: str, facet_id: str) -> bool:
        """Whether a held listing of this fact stands at this build's cutoff
        (``held_listed``) and its latest listing, the one ``held_list.standing`` decides on,
        was recorded on or before that cutoff (UTC day). A listing recorded later is unknown
        to this build and holds nothing in it (MODEL-610)."""
        if (sid, facet_id) not in self.held_listed():
            return False
        from decision.held_list import _at

        latest = None
        for entry in self.inputs.held or ():
            entry = _as_dict(entry)
            if (str(entry.get("subject")), str(entry.get("facet"))) == (sid, facet_id):
                latest = entry
        at = _at((latest or {}).get("recorded_at"))
        return at is not None and at.astimezone(UTC).date() <= self._clearing_cutoff()

    def _clearing_cutoff(self) -> date:
        from decision.owner_ruling import ruling_cutoff

        return ruling_cutoff(self.as_of)

    def _note_cleared(self, verdict: Mapping[str, Any]) -> None:
        from decision.quarantine_clearing import verdict_sha256

        self.cleared_verdicts.add(verdict_sha256(verdict))

    def held_row_missing(self) -> Counter[str]:
        """``missing_holds`` counted by target kind."""
        return Counter(kind for kind, _ in self.missing_holds())

    def missing_holds(self) -> list[tuple[str, str]]:
        """Failed latest verdicts (``mismatch``, ``unreachable``) on a fact or board-row id the
        data no longer has, by target kind: a hold must not disappear silently (MODEL-552
        follow-up). A verdict is accounted for when a clearing line admitted a row through it,
        when it holds a current board row as that row's queue-proven predecessor
        (``quarantine_clearing.reading_holds``), or when the reviewed grandfather list in the
        data names its exact hash (``held_row_grandfather``). ``(kind, verdict hash)`` pairs."""
        from decision.quarantine_clearing import reading_held, verdict_sha256

        grandfather = self.inputs.held_row_grandfather
        narrowed = self.narrowed_seen_ids()
        missing: list[tuple[str, str]] = []
        carried: dict[tuple[str, str], set[tuple[str, str, str]]] = {}

        def holds_a_current_row(key: tuple[str, str, str]) -> bool:
            """The verdict holds a current board row of its model and benchmark, by the one
            predicate the gate and the build use (``reading_held``, the card's model id)."""
            scopes = {(str((e.get("subject") or {}).get("id") or ""), str(e.get("benchmark_id")))
                      for e in self.evidence_rows}
            for scope in scopes:
                if not key[1].startswith(f"{scope[0]}#{scope[1]}#"):
                    continue
                if scope not in carried:
                    carried[scope] = {
                        k for e in self.evidence_rows
                        if (str((e.get("subject") or {}).get("id") or ""),
                            str(e.get("benchmark_id"))) == scope
                        for k, _ in reading_held(self.log, e, model_id=scope[0],
                                                 history=self.inputs.clearing_history)}
                if key in carried[scope]:
                    return True
            return False

        for key, (_, _, row) in self.log.items():
            kind, rid = key[0], key[1]
            if kind not in ("fact", "evidence") or row.get("outcome") == "verified" \
                    or (kind, rid) in self.seen_ids or (kind, rid) in narrowed:
                continue
            sha = verdict_sha256(row)
            if sha in self.cleared_verdicts or sha in grandfather.get(kind, ()):
                continue
            if kind == "evidence" and holds_a_current_row(key):
                continue
            missing.append((kind, sha))
        return sorted(missing)

    def narrowed_seen_ids(self) -> set[tuple[str, str]]:
        """The ``(kind, id)`` pairs a whole build would record in ``seen_ids`` for the rows a
        narrowed build left out (``narrow``), by the steps that record them: an offering whose
        region is refused or whose model is unknown, a subscription whose plan has no owner, an
        invalid hardware-fit record, and a price schedule entry not in force at ``as_of`` record
        nothing, so a hold on them is still missing (MODEL-601)."""
        from pydantic import ValidationError

        from decision.hardware_fit import RECORD_ADAPTER

        seen: set[tuple[str, str]] = set()
        rows = self.inputs.narrowed_rows

        def facts(sid: str, raw: Any) -> None:
            try:
                resolved = self._resolve_prices(sid, self._authored_facts(sid, "offering", raw))
                # ``_add_facts`` reads a fact's facet and state before it records its ids.
                ids = [(str(f["facet"]), str(f["state"]), f.get("id")) for f in resolved]
            except (SnapshotBuildError, KeyError, TypeError):
                return
            for facet_id, _, fid in ids:
                seen.add(("fact", f"{sid}#{facet_id}"))
                # Only what ``_add_facts`` records for every fact, before any path that skips
                # ``_admit``: a falsy id is recorded only if ``_admit`` is reached, so it is not
                # counted here (a narrowed build is never more lenient than a whole build).
                if fid:
                    seen.add(("fact", str(fid)))

        # A subject the whole build refuses as a duplicate records nothing the second time.
        # Models are added first: a dropped model's id takes its subject even though the replay
        # records none of its facts.
        replayed: set[str] = {i for row in rows.get("models", ())
                              if (i := _card_identity("models", row)) is not None}
        for raw in rows.get("offerings", ()):
            o = _as_dict(raw)
            try:
                check_identity_region(str(o["region"]))
                oid, mid = _offering_id(o), str(o["model"])
            except (SnapshotBuildError, ValueError, KeyError):
                continue
            if mid in self.subjects and oid not in self.subjects and oid not in replayed:
                replayed.add(oid)
                facts(oid, o.get("facts"))
        for raw in rows.get("subscriptions", ()):
            sub = _as_dict(raw)
            try:
                sid = f"{sub['provider']}/subscription/{sub['plan']}"
                if sid in self.subjects or sid in replayed:
                    continue
                if self.registry is not None:
                    self.registry.plan_owner(str(sub["provider"]))
                str(sub["name"])  # ``add_subscription`` reads it before the facts
            except KeyError:
                continue
            replayed.add(sid)
            facts(sid, sub.get("facts"))
        for raw in rows.get("hardware_fit_records", ()):
            try:
                seen.add(("fact", str(RECORD_ADAPTER.validate_python(raw).id)))
            except ValidationError:
                continue
        # Hardware devices record no verdict target id (``add_hardware``).
        return seen

    def _clearing_log(self):
        if self._attempt_log is None:
            from decision.quarantine_clearing import AttemptLog

            try:
                self._attempt_log = AttemptLog(self.inputs.cited_attempt_lines)
            except ValueError as exc:
                raise SnapshotBuildError(f"rule-15 attempt log: {type(exc).__name__}") from None
        return self._attempt_log

    def _correction(self, sid: str, fact: Mapping[str, Any]) -> dict | None:
        """The citation of a retained-page correction the gate's own test admits
        (``decision.retained_correction.correction_problem``, MODEL-573), or ``None`` when it
        fails the test (counted, by no id)."""
        from decision.retained_correction import correction_citation, correction_problem

        problem = correction_problem(fact, sid, log=self._clearing_log(), verdicts=self.log,
                                     sources=self.sources, cutoff=self._clearing_cutoff(),
                                     history=self.inputs.clearing_history)
        if problem is not None:
            self.refused_corrections += 1
            return None
        return correction_citation(fact, self.sources)

    def _confirmation(self, sid: str, fact: Mapping[str, Any]) -> tuple[str, dict | None]:
        """The shared decision for a fact that carries a rule-16 block: served as cited, left to
        its verified verdict, or refused (``decision.retained_correction.confirmation_decision``,
        MODEL-491 E1)."""
        from decision.retained_correction import confirmation_decision

        return confirmation_decision(fact, sid, log=self._clearing_log(), verdicts=self.log,
                                     sources=self.sources, cutoff=self._clearing_cutoff(),
                                     clearings=self.quarantine_clearings,
                                     history=self.inputs.clearing_history)

    def _cleared_fact(self, subject: str | None, record: Mapping[str, Any] | None, rid: Any,
                      inline: Any, value: Any, facet: Any) -> bool:
        """Whether a cited fact's winning mismatch is released by a valid clearing line naming
        exactly that verdict, whose agreement made the fact's cited-change block, or whose
        clearing epoch a later agreement that made it comes after (MODEL-566)."""
        if not self.quarantine_clearings or record is None or subject is None:
            return False
        winner = self._verification("fact", rid, inline, value, facet)
        if winner is None or winner.get("outcome") != "mismatch":
            return False
        from decision.cited_change import held_rows

        ids = tuple(dict.fromkeys(i for i in (rid, f"{subject}#{facet}")
                                  if isinstance(i, str) and i))
        try:
            held = [row for _, row in held_rows(self.log, ids, record)]
        except (KeyError, TypeError, AttributeError):
            return False
        released = self._fact_released(subject, record, winner, held)
        if released:
            self._note_cleared(winner)
        return released

    def _fact_released(self, subject: str, record: Mapping[str, Any],
                       verdict: Mapping[str, Any], held: Sequence[Mapping[str, Any]]) -> bool:
        """``decision.quarantine_clearing.fact_released``, as the gate asks it, with every
        verdict that holds the fact (a later clearing of one is followed, MODEL-566)."""
        from decision.quarantine_clearing import fact_released

        return verdict.get("outcome") == "mismatch" and fact_released(
            record, subject, verdict=verdict, clearings=self.quarantine_clearings,
            log=self._clearing_log(), sources=self.sources,
            history=self.inputs.clearing_history, cutoff=self._clearing_cutoff(), held=held)

    def _fact_hold(self, subject: str, record: Mapping[str, Any], rid: Any, inline: Any,
                   value: Any, facet: Any) -> str | None:
        """Why a cited fact stays out: a verdict that is not ``verified`` on any value its
        location id (or stored id) has ever had a verdict on, as the gate's own refusal reads
        them, that no clearing line clears for it. Every cited fact is held so, whether or not it
        carries a ``derivation.cited_change`` block: removing the block is no way around it. A
        superseded mismatch (MODEL-415) is resolved. A fact whose own value the log verifies
        (its winning verdict, bound to this value, is an independent ``verified``) is the value
        the verifier confirmed, not a replacement around another value's verdict: the verdicts
        on that id's other values do not hold it."""
        from decision.cited_change import held_rows

        ids = tuple(dict.fromkeys(i for i in (rid, f"{subject}#{facet}")
                                  if isinstance(i, str) and i))
        try:
            held = held_rows(self.log, ids, record)
        except (KeyError, TypeError, AttributeError):
            return "quarantined (invalid verification)"
        if str(rid) in self.superseded:
            winner = self._verification("fact", rid, inline, value, facet)
            held = [h for h in held if h[1] != winner]
        if held:
            # An admitted correction is not held by a mismatch on the value it replaced
            # (MODEL-491 E2, ``retained_correction.replaced_value_mismatch``).
            from decision.retained_correction import replaced_value_mismatch

            held = [h for h in held
                    if not replaced_value_mismatch(record, h[0], h[1], log=self._clearing_log(),
                                                   subject=subject)]
        if held and self._outcome("fact", rid, inline, value, facet) == "verified":
            held = [h for h in held if h[0][1] != str(rid)]
        if held and self.quarantine_clearings:
            # A verdict a valid clearing line released holds the fact no more: not the block the
            # clearing made, nor one a later agreement made after its epoch (MODEL-566). Any
            # other verdict, a newer one included, still holds it.
            rows = [h[1] for h in held]
            kept = []
            for h in held:
                if self._fact_released(subject, record, h[1], rows):
                    self._note_cleared(h[1])  # accounted for, should its row id vanish
                else:
                    kept.append(h)
            held = kept
        if not held:
            return None
        return f"quarantined ({held[0][1].get('outcome')})"

    def _reading_hold(self, subject: str, e: Mapping[str, Any]) -> str | None:
        """Why a cited board reading stays out: a verdict that is not ``verified`` on its own id
        (any value), or on an earlier id under ``<model>#<benchmark>#`` whose verdict's queue
        claim shows the same reading (same settings, source and measurer:
        ``decision.quarantine_clearing.reading_holds``), not cleared by a valid clearing line for
        that exact verdict and this row. A current sibling row never takes or inherits a verdict:
        a decoy carrying an earlier id diverts nothing, and another reading's verdict (a provider's
        self-report beside a board's own row) never holds this one. A reading's id changes with its
        score and date, so a new score never carries the verdict its old id holds; the gate refuses
        it, and the build admits it only through a clearing."""
        from decision.quarantine_clearing import reading_held

        try:
            held = reading_held(self.log, e, model_id=subject,
                                history=self.inputs.clearing_history)
        except (KeyError, TypeError, AttributeError):
            return "quarantined (invalid verification)"
        holding = {key[1] for key, _ in held}

        def owns(logged: str) -> bool:
            return logged in holding

        if held and self.quarantine_clearings:
            from decision.quarantine_clearing import reading_released

            # As for a fact (MODEL-566): a released verdict holds the row no more.
            rows = [h[1] for h in held]
            kept = []
            for h in held:
                if h[1].get("outcome") == "mismatch" and reading_released(
                        e, subject, verdict=h[1], owns=owns, clearings=self.quarantine_clearings,
                        log=self._clearing_log(), sources=self.sources,
                        history=self.inputs.clearing_history, cutoff=self._clearing_cutoff(),
                        held=rows):
                    self._note_cleared(h[1])
                else:
                    kept.append(h)
            held = kept
        if not held:
            return None
        return f"quarantined ({held[0][1].get('outcome')})"

    @staticmethod
    def _supersession_index(rows: Sequence[Any]) -> dict:
        if not rows:
            return {}
        from decision import supersession

        try:
            return supersession.index(rows)
        except supersession.StoreError as exc:
            raise SnapshotBuildError(str(exc)) from None

    def _supersede(self, rid: Any, inline: Any, value: Any, refs: Sequence[Any],
                   facet: Any = None) -> str | None:
        """Why a cited fact's winning mismatch still holds, or ``None`` once superseded.

        Only an append-only record naming this mismatch, a different region the
        fact now cites, and a newer cite-only read of it supersedes. See
        ``docs/design/cite-only-supersession.md``.
        """
        if not self._supersessions:
            return "quarantined (mismatch)"
        from decision import supersession

        # A record names the winning mismatch row by that row's own value hash.
        # For an unordered facet the row may bind another order of the same
        # members (MODEL-416); _verification has already matched it to value.
        winner = self._verification("fact", rid, inline, value, facet)
        expected = str(((winner or {}).get("target") or {}).get("value_hash")
                       or value_hash(value))
        candidates = self._supersessions.get((str(rid), expected), ())
        entry, refused = supersession.supersede(
            candidates, winner, expected,
            [_as_dict(ref) for ref in refs], self.sources)
        if entry is None:
            if refused:
                self.refused_supersessions[str(refused)] += 1
                return f"quarantined (mismatch; supersession refused: {refused})"
            return "quarantined (mismatch)"
        self.superseded[str(rid)] = [entry]
        return None

    def _exclude(self, sid: str | None, reason: str) -> None:
        kind = "quarantined" if reason.startswith("quarantined") else reason
        self.excluded.setdefault(sid, Counter())[kind] += 1

    def _reject(self, key: tuple[str, str], reason: str, source_ids: list[str]) -> None:
        self._exclude(key[0], reason)
        urls = tuple(self.sources.get(s, s) for s in source_ids)
        self.rejected[key] = (reason, urls)

    # subjects ----------------------------------------------------------------

    @staticmethod
    def _authored_facts(sid: str, kind: str, facts: Iterable[Any] | None) -> list[dict]:
        records = [_as_dict(raw) for raw in facts or ()]
        for record in records:
            subject = record.get("subject") or {}
            if subject.get("kind") != kind or subject.get("id") != sid:
                raise SnapshotBuildError(
                    f"{sid}: fact {record.get('id')!r} must name its actual owner as subject")
        return records

    def _check_facet(self, facet_id: str, kind: str) -> None:
        if self.registry is not None:
            try:
                registered = self.registry.facet(facet_id)
            except KeyError as exc:
                raise SnapshotBuildError(f"facet {facet_id!r} is not registered") from exc
            if getattr(registered, "computed_by", None):
                raise SnapshotBuildError(
                    f"facet {facet_id!r} is computed ({registered.computed_by}), never authored")
        seen = self.facet_subject.setdefault(facet_id, kind)
        if seen != kind:
            raise SnapshotBuildError(f"facet {facet_id!r} is used on both a {seen} and a {kind}")

    def _add_facts(self, sid: str, kind: str, facts: Iterable[Any]) -> None:
        from decision.citation import citation_of
        from decision.owner_ruling import retaining_ruling
        from decision.proof_record import claims_proof, proof_problem
        from decision.reconfirmation import is_reconfirmation, reconfirmation_problem
        from decision.retained_correction import is_confirmation, is_correction

        row = self.facts.setdefault(sid, {})
        for f in self._resolve_prices(sid, facts):
            facet_id, state = str(f["facet"]), str(f["state"])
            # Holds are keyed by the record's own subject: a lab record a model inherits is held
            # by a hold that names the lab, not by one on the model's own fact (MODEL-660).
            holder = self._holder(sid, f)
            self.seen_ids.add(("fact", f"{sid}#{facet_id}"))
            if f.get("id"):
                self.seen_ids.add(("fact", str(f["id"])))
            if not self._ruling_known(sid, f):
                if self._held_at_cutoff(holder, facet_id):
                    # A listing recorded by this build's cutoff that stands at it (#1242) wins
                    # (MODEL-610): the fact is held as of that date, not a gap. Its sources are
                    # never read, as for the gap below.
                    self._check_facet(facet_id, kind)
                    if state not in AUTHORED_STATES:
                        raise SnapshotBuildError(
                            f"{sid}: {facet_id} has an unknown state {state!r}")
                    if facet_id in row or (sid, facet_id) in self.rejected:
                        raise SnapshotBuildError(f"{sid}: {facet_id} is stated twice")
                    self._reject((sid, facet_id), HELD_LISTED, [])
                    continue
                # A ruled fact this build does not know yet (MODEL-551) is withheld before its
                # citation is read, so its gap names the facet and a count, never a source.
                self._reject((sid, facet_id), "invalid_citation", [])
                continue
            if f.get("effective_from") is not None or f.get("effective_until") is not None:
                subject = f.get("subject") or {}
                if (self.subjects[sid]["kind"] != "offering"
                        or subject.get("kind") != "offering" or subject.get("id") != sid):
                    raise SnapshotBuildError(
                        f"{sid}: a dated price must belong to its actual metered offering owner")
            self._check_facet(facet_id, kind)
            if state not in AUTHORED_STATES:
                raise SnapshotBuildError(f"{sid}: {facet_id} has an unknown state {state!r}")
            if facet_id in row or (sid, facet_id) in self.rejected:
                raise SnapshotBuildError(f"{sid}: {facet_id} is stated twice")
            source_ids = self._source_ids(f.get("sources"))
            if (holder, facet_id) in self.held_listed():
                # A listed held fact (MODEL-491, ``decision.held_list``) is served as held: never
                # cited or verified, whatever its references or verdicts; not a gap.
                self._reject((sid, facet_id), HELD_LISTED, source_ids)
                continue
            if is_state(state, "unknown"):
                self.rejected[(sid, facet_id)] = ("unknown", tuple(
                    self.sources.get(s, s) for s in source_ids))
                continue
            if has_value(state) and self._repeats_a_member(facet_id, f.get("value")):
                self._reject((sid, facet_id), "quarantined (repeated member)", source_ids)
                continue
            if has_value(state) and self._names_a_non_country(facet_id, f.get("value")):
                self._reject((sid, facet_id), "quarantined (not a country code)", source_ids)
                continue
            if is_reconfirmation(f) and reconfirmation_problem(
                    f, sid, log=self._clearing_log(), verdicts=self.log, sources=self.sources,
                    cutoff=self._clearing_cutoff()) is not None:
                # A block that claims a reconfirmation (MODEL-572) stands only on the gate's own
                # test, against its logged agreement and the build's hold: a value, state or
                # reader edited under it, or a later unresolved verdict, keeps the fact out.
                self._reject((sid, facet_id), "quarantined (reconfirmation)", source_ids)
                continue
            if claims_proof(f) and proof_problem(
                    f, sid, log=self._clearing_log(), verdicts=self.log, sources=self.sources,
                    cutoff=self._clearing_cutoff()) is not None:
                # A proof block (MODEL-646) stands only on its logged line: one that names no
                # logged read, or whose words, values or spans are not the line's, keeps the
                # fact out, on both kinds of page.
                self._reject((sid, facet_id), "quarantined (proof)", source_ids)
                continue
            measurement = self._measurement(sid, facet_id, f.get("measurement"))
            try:
                if claims_proof(f):
                    # A proof is served as cited through its block alone, on both kinds of page,
                    # as a correction is (``retained_correction.correction_citation``).
                    citation = citation_of(f, self.sources)
                elif is_correction(f):
                    # A retained-page correction (MODEL-573) is served, as cited, only through
                    # the gate's own test, whatever its references are; one that fails it stays
                    # out, even beside a cite-only reference or a verified verdict.
                    citation = self._correction(sid, f)
                    if citation is None:
                        self._reject((sid, facet_id), "quarantined (correction)", source_ids)
                        continue
                elif is_confirmation(f):
                    # A rule-16 retained-page agreement (MODEL-491 E1) is served as cited only
                    # through the shared test, whatever its references are, unless its own
                    # verified verdict decides it; one that fails stays out, even beside a
                    # cite-only reference (Codex review of #1203).
                    decision, confirmed = self._confirmation(sid, f)
                    if decision == "refused":
                        self._reject((sid, facet_id), "quarantined (confirmation)", source_ids)
                        continue
                    citation = confirmed if decision == "cited" \
                        else fact_citation(f, self.sources, self.source_cache)
                else:
                    citation = fact_citation(f, self.sources, self.source_cache)
                    if citation is None and retaining_ruling(f):
                        # A ruling on a retaining page (MODEL-607) is cited through its ruling
                        # only: ``_ruling_refused`` below asks the ruling's own test.
                        citation = citation_of(f, self.sources, self.source_cache)
                if citation is not None:
                    Fact.model_validate({**f, "verification": None},
                                        context={"registry": self.registry})
            except ValueError:
                self._reject((sid, facet_id), "invalid_citation", source_ids)
                continue
            if self._ruling_refused(sid, f, citation):
                # A ruling is the owner's, past a rule-15 disagreement on a cite-only page
                # (MODEL-551): one that does not stand at this build's cutoff keeps the fact
                # out, as a bad citation. Its gap names the facet and a count, never a source.
                self._reject((sid, facet_id), "invalid_citation", [])
                continue
            if citation is not None and facet_id in {"offering.api_model_id", "offering.router_slug"}:
                self._reject((sid, facet_id), "quarantined (cited identifier)", source_ids)
                continue
            reason = (
                "stale_measurement"
                if measurement is not None and fact_measurement_stale(f, self.as_of)
                else self._admit(
                    "fact", f.get("id"), f.get("verification"),
                    fact_verification_value(f), source_ids, citation=citation, facet=facet_id,
                    refs=f.get("sources") or (), record=f, subject=holder,
                    extra_urls=[url for ref in f.get("sources") or ()
                                for url in ref.get("resolved_urls") or ()])
            )
            if reason is not None:
                self._reject((sid, facet_id), reason, source_ids)
                continue
            self.fact_records.setdefault(sid, {})[facet_id] = self._retain("fact", f, citation)
            if measurement is not None:
                self.measurements.setdefault(sid, {})[facet_id] = measurement.model_dump(
                    mode="json")
            row[facet_id] = [state, f.get("value") if has_value(state) else None, source_ids]
            if f.get("effective_from") is not None or f.get("effective_until") is not None:
                self.price_periods.setdefault(sid, []).append((
                    _date(f.get("effective_from")), _date(f.get("effective_until")),
                ))

    def _ruling_inputs(self):
        from decision.owner_ruling import RulingInputs

        return RulingInputs(self.owner_rulings, self.cited_attempts, self.owner_ruling_claims,
                            self.log, self.owner_ruling_history, self.owner_ruling_reopened,
                            self.owner_ruling_legacy)

    def _ruling_known(self, sid: str, fact: Mapping[str, Any]) -> bool:
        """False for a fact that carries ``derivation.owner_ruling`` whose ruling or claim line
        is dated after this build's cutoff (``decision.owner_ruling.stands_at``); true for any
        other fact. It runs first, before any citation is parsed."""
        derivation = fact.get("derivation")
        if not isinstance(derivation, Mapping) or "owner_ruling" not in derivation:
            return True
        from decision.owner_ruling import ruling_cutoff, stands_at

        return stands_at(fact, sid, ruling_cutoff(self.as_of), self._ruling_inputs())

    def _ruling_refused(self, sid: str, fact: Mapping[str, Any], citation: dict | None) -> bool:
        """A fact that carries ``derivation.owner_ruling`` and is not cited, or whose ruling
        does not stand (``decision.owner_ruling.admits``, with the filer's quarantine test on
        every value of the fact over this build's verification log). Others are not affected."""
        derivation = fact.get("derivation")
        if not isinstance(derivation, Mapping) or "owner_ruling" not in derivation:
            return False
        from decision.owner_ruling import ruling_refused

        # Withheld unless the ruling and its checked claim line are dated on or before this
        # build's cutoff, min(as_of, the UTC day): later knowledge never enters a past build.
        return ruling_refused(fact, sid, cited=citation is not None, inputs=self._ruling_inputs(),
                              sources=self.sources, as_of=self.as_of)

    def _reading_ruling_refused(self, sid: str, e: Mapping[str, Any],
                                citation: dict | None) -> bool:
        """A board row that carries ``derivation.owner_ruling`` (MODEL-569) and is not cited, or
        whose ruling does not stand at this build's cutoff (``decision.board_ruling.row_problem``,
        the filer's and the gate's own test, with the verdicts ``reading_held`` finds). Rows that
        claim no ruling are not affected."""
        from decision.owner_ruling import has_ruling

        if not has_ruling(e):
            return False
        from decision.board_ruling import row_refused
        from decision.quarantine_clearing import reading_held

        try:
            held = reading_held(self.log, e, model_id=sid, history=self.inputs.clearing_history)
        except (KeyError, TypeError, AttributeError):
            return True
        metric = self.inputs.benchmark_metadata.get(str(e.get("benchmark_id")), {})
        return row_refused(e, sid, cited=citation is not None, rulings=self.owner_rulings,
                           attempts=self.cited_attempts, sources=self.sources,
                           max_score=metric.get("max_score"), held=held, as_of=self.as_of,
                           registry=self.inputs.board_registry,
                           reopened=self.owner_ruling_reopened)

    def _resolve_prices(self, sid: str, facts: Iterable[Any]) -> list[dict[str, Any]]:
        facts = [_as_dict(raw) for raw in facts or ()]
        try:
            validate_price_schedules(facts)
        except ValueError as exc:
            raise SnapshotBuildError(f"{sid}: {exc}") from exc
        selected: list[dict[str, Any]] = []
        scheduled: set[str] = set()
        active: set[str] = set()
        for fact in facts:
            for key in ("effective_from", "effective_until"):
                if fact.get(key) is None:
                    fact.pop(key, None)
                else:
                    fact[key] = _date(fact[key]).isoformat()
            start, until = _date(fact.get("effective_from")), _date(fact.get("effective_until"))
            if start is None and until is None:
                selected.append(fact)
                continue
            if self.as_of is None:
                raise SnapshotBuildError(f"{sid}: scheduled prices require as_of")
            facet = str(fact["facet"])
            scheduled.add(facet)
            if (start is None or start <= self.as_of) and (until is None or self.as_of <= until):
                selected.append(fact)
                active.add(facet)
        if missing := scheduled - active:
            raise SnapshotBuildError(
                f"{sid}: no scheduled price entry covers as_of {self.as_of} for {sorted(missing)}")
        return selected

    def _measurement(self, sid: str, facet_id: str, raw: Any) -> Measurement | None:
        """A fact's measurement, checked before anything else: a fixture number is a bug."""
        if raw is None:
            return None
        measurement = Measurement.model_validate(_as_dict(raw))
        if measurement.provenance == "fixture" and not self.allow_fixture_measurements:
            raise SnapshotBuildError(
                f"{sid}: {facet_id} is a fixture measurement ({measurement.run_id}); "
                "fixture numbers never enter a published snapshot")
        return measurement

    def add_model(self, raw: Any) -> None:
        m = _as_dict(raw)
        mid, lifecycle = str(m["id"]), str(m.get("lifecycle"))
        if lifecycle not in LIFECYCLES:
            raise SnapshotBuildError(f"{mid}: lifecycle {lifecycle!r} is not one of {LIFECYCLES}")
        if mid in self.subjects:
            raise SnapshotBuildError(f"model {mid} appears twice")
        self.subjects[mid] = {"kind": "model", "model": mid, "lifecycle": lifecycle}
        facts = self._inherit_jurisdiction(
            mid, self._authored_facts(mid, "model", m.get("facts")))
        self._add_facts(mid, "model", facts)
        self._derive_not_applicable(mid, m)

    def _derive_not_applicable(self, mid: str, raw: Any) -> None:
        """Store ``not_applicable`` for each fact the registry says cannot exist for this
        model's class (MODEL-638, ``decision.not_applicable``).

        The class counts only when the served ``model.class`` fact and the card's
        ``model_type`` name the same one. A verified value on such a fact fails the build:
        the table or the card is wrong. Any other row, admitted or rejected, is replaced and
        counted; its rejection stays recorded. An offering answers through its model. A
        registry that names no pair derives, counts and reads nothing.
        """
        if self.registry is None:
            return
        if self._names_a_pair is None:
            from api.classes import CLASS_BY_ID

            self._names_a_pair = any(self.registry.not_applicable_facts(class_id)
                                     for class_id in CLASS_BY_ID)
        if not self._names_a_pair:
            return
        from decision.not_applicable import rule_class, signals_disagree

        row = self.facts[mid]
        state, value = (row["model.class"][:2] if "model.class" in row
                        else ("unknown", None))
        model_type = _as_dict(raw).get("model_type")
        model_type = model_type if isinstance(model_type, str) else None
        if signals_disagree(state, value, model_type):
            self.class_signals_disagree += 1
        rules = self.registry.not_applicable_facts(rule_class(state, value, model_type))
        for facet_id in sorted(rules):
            stored = row.get(facet_id)
            if stored is not None and has_value(stored[0]):
                raise SnapshotBuildError(
                    f"{mid}: {facet_id} holds a verified value, but the registry says it does "
                    "not apply to this model's class; fix the table or the card")
            self._check_facet(facet_id, "model")
            if stored is not None or (mid, facet_id) in self.rejected:
                self.not_applicable_overrode[facet_id] += 1
            row[facet_id] = [NOT_APPLICABLE, None, []]
            self.fact_records.get(mid, {}).pop(facet_id, None)
            self.measurements.get(mid, {}).pop(facet_id, None)

    def _inherit_jurisdiction(self, mid: str, facts: list[Any]) -> list[Any]:
        """Copy the lab's jurisdiction onto this model, or fail if they disagree.

        A known model value that is not the lab's set raises. The same set, or
        no known set, is replaced by the lab fact when that fact verifies.
        When the lab fact does not verify, an agreeing model fact is left in
        place. An explicit sourced null is not copied; the model is exempt.
        """
        from decision.labs import FACET, lab_id_of, stated_codes

        lab = self.labs.get(lab_id_of(mid))
        if lab is None:
            return facts
        existing = [
            _as_dict(fact) for fact in facts if str(_as_dict(fact).get("facet")) == FACET
        ]
        model_codes = stated_codes(existing[0]) if existing else None
        lab_codes = lab.codes
        if model_codes is not None and model_codes != (lab_codes or frozenset()):
            raise SnapshotBuildError(
                f"{mid}: {FACET} {sorted(model_codes)} disagrees with lab "
                f"{lab.id} {None if lab_codes is None else sorted(lab_codes)}"
            )
        if lab_codes is None:
            if lab.explicit_null:
                self.jurisdiction_null_ok.add(mid)
            return facts
        shared = lab.fact()
        source_ids = self._source_ids(shared.get("sources"))
        reason = self._admit(
            "fact", shared.get("id"), shared.get("verification"), shared.get("value"), source_ids,
            facet=shared.get("facet", FACET),
        )
        if reason is not None:
            return facts
        kept = [fact for fact in facts if str(_as_dict(fact).get("facet")) != FACET]
        kept.append(shared)
        return kept

    def add_offering(self, raw: Any) -> None:
        o = _as_dict(raw)
        check_identity_region(str(o["region"]))
        oid, mid = _offering_id(o), str(o["model"])
        if mid not in self.subjects:
            raise SnapshotBuildError(f"offering {oid} names model {mid}, which is not in the catalogue")
        if oid in self.subjects:
            raise SnapshotBuildError(f"offering {oid} appears twice")
        self.subjects[oid] = {"kind": "offering", "model": mid,
                              "lifecycle": self.subjects[mid]["lifecycle"]}
        self._add_facts(oid, "offering", self._authored_facts(oid, "offering", o.get("facts")))
        # An offering's identity is its provider, region and tier: structural,
        # not a sourced claim, so they carry no source. They still name
        # registered values (MODEL-324). The stored region stays the
        # provider's region name; residency reads the country map from it
        # (MODEL-326).
        row = self.facts[oid]
        for part in ("provider", "region", "tier"):
            facet_id, value = f"offering.{part}", str(o[part])
            self._check_facet(facet_id, "offering")
            self._check_identity(oid, facet_id, value)
            row.setdefault(facet_id, ["known", value, []])
        stored = row.get("offering.region")
        if stored is not None and has_value(stored[0]):
            check_stored_region(oid, stored[1], SnapshotBuildError)

    def _check_identity(self, oid: str, facet_id: str, value: str) -> None:
        if self.registry is None:
            return
        allowed = self.registry.allowed_values(self.registry.facet(facet_id))
        if allowed is not None and value not in allowed:
            raise SnapshotBuildError(
                f"offering {oid}: {facet_id} {value!r} is not registered; "
                f"use one of {sorted(allowed)}")

    def add_subscription(self, raw: Any) -> None:
        subscription = _as_dict(raw)
        sid = f"{subscription['provider']}/subscription/{subscription['plan']}"
        if sid in self.subjects:
            raise SnapshotBuildError(f"subscription offering {sid} appears twice")
        if self.registry is not None:
            try:
                self.registry.plan_owner(str(subscription["provider"]))
            except KeyError as exc:
                raise SnapshotBuildError(f"subscription offering {sid}: {exc}") from exc
        self.subjects[sid] = {
            "kind": "subscription",
            "provider": str(subscription["provider"]),
            "plan": str(subscription["plan"]),
            "name": str(subscription["name"]),
        }
        self._add_facts(
            sid, "offering", self._authored_facts(sid, "offering", subscription.get("facts")))

    def add_evidence(self, raw: Any) -> None:
        e = _as_dict(raw)
        if e.get("id"):
            self.seen_ids.add(("evidence", str(e["id"])))
        self.evidence_rows.append(e)
        subject = e.get("subject") or {}
        sid = subject.get("id")
        if sid is None:
            self._exclude(None, "quarantined")  # no subject: cannot be v2-verified
            return
        if sid not in self.subjects:
            raise SnapshotBuildError(f"evidence {e.get('id')!r} names {sid}, which is not in the catalogue")
        source_ids = self._source_ids(e.get("sources"))
        try:
            citation = fact_citation(e, self.sources, self.source_cache)
            # A card's own redirect to a cite-only host only adds this refusal.
            states = ref_states(e, self.sources, self.source_cache)
            if citation is not None:
                from decision.retention import cite_only_status, require_source_url

                url = require_source_url(e.get("source_url"))
                if cite_only_status(url) is None:
                    raise ValueError("invalid evidence source URL")
                for ref in e.get("sources") or ():
                    SourceRef.model_validate(ref)
        except ValueError:
            self._exclude(sid, "invalid_citation")
            return
        if citation is None and any(state != "open" for state in states):
            self._exclude(sid, "quarantined (cited)")
            return
        if self._reading_ruling_refused(str(sid), e, citation):
            # A board row that claims an owner's ruling (MODEL-569) enters only through a valid
            # ruling line; one that does not stand at this build's cutoff stays out.
            self._exclude(sid, "invalid_citation")
            return
        reason = self._admit(
            "evidence",
            e.get("id"),
            e.get("verification"),
            evidence_verification_value(e),
            source_ids,
            extra_urls=[e.get("source_url"), *(url for ref in e.get("sources") or ()
                                             for url in ref.get("resolved_urls") or ())],
            benchmark=e.get("benchmark_id"),
            citation=citation, record=e, subject=str(sid))
        if reason is None:
            from schema.benchmark_values import validate_value

            metric = self.inputs.benchmark_metadata.get(str(e["benchmark_id"]), {})
            try:
                validate_value(e.get("score"), e.get("unit"), metric)
            except ValueError:
                reason = "invalid_benchmark_value"
        if reason is None and not e.get("measured_by"):
            # Who measured a row is never inferred (MODEL-239): the decision
            # contract requires it, so a row without it would fail every
            # decision that cites it.
            reason = "unclassified"
        if reason is not None:
            self._exclude(sid, reason)
            return
        self.evidence.setdefault(sid, []).append([
            str(e["benchmark_id"]), e.get("benchmark_version") or None, e.get("subcategory"),
            float(e["score"]), e.get("unit"), e.get("measured_by"), e.get("effort"),
            e.get("harness"), str(e.get("evidence_date") or "") or None, source_ids,
            self._retain("evidence", e, citation), e.get("date_type"),
            next((r.get("snapshot_ref") for r in e.get("sources", [])
                  if r["source_id"] == source_ids[0]), None),
            e.get("interval"), e.get("n"), sorted(e.get("quality_flags") or []),
        ])

    # output ------------------------------------------------------------------

    def prefer_verified_evidence(self) -> None:
        """A verified reading supersedes only a cited duplicate of itself.

        The key is (model, benchmark, measured_by). A cited row is dropped only
        when a verified row for the same model and benchmark from the same
        measurer exists: a true duplicate. A cited reading from another
        measurer is an independent reading and stays, labelled with its measurer
        and its cited status. A missing or empty ``measured_by`` compares as the
        empty string, so it matches only another empty one; ``add_evidence``
        already refuses such rows (``unclassified``), so none reaches here.
        """
        def key(sid: str, row: list[Any]) -> tuple[str, str, str]:
            return (self.subjects[sid]["model"], row[0], str(row[5] or ""))

        verified = {
            key(sid, row)
            for sid, rows in self.evidence.items() for row in rows
            if "citation" not in self.records[row[10]]
        }
        self.evidence = {
            sid: [row for row in rows
                  if "citation" not in self.records[row[10]]
                  or key(sid, row) not in verified]
            for sid, rows in self.evidence.items()
        }

    def _section(self, ids: list[str]) -> dict[str, Any]:
        index = {sid: i for i, sid in enumerate(ids)}
        columns: dict[str, dict[str, list[Any]]] = {}
        for sid in ids:
            for facet_id, (state, value, sources) in self.facts.get(sid, {}).items():
                col = columns.setdefault(facet_id, {"row": [], "state": [], "value": [],
                                                    "sources": []})
                col["row"].append(index[sid])
                col["state"].append(state)
                col["value"].append(value)
                col["sources"].append(sources)
        # A measured facet adds a parallel column; an unmeasured one keeps its bytes.
        for facet_id, col in columns.items():
            measured = [self.measurements.get(ids[r], {}).get(facet_id) for r in col["row"]]
            if any(m is not None for m in measured):
                col["measurement"] = measured
        return {
            "candidates": [{"id": sid, **self.subjects[sid]} for sid in ids],
            "facets": columns,
            "evidence": {sid: sorted(self.evidence[sid], key=lambda r: (
                r[0], r[8] or "", r[3], canonical_json(r))) for sid in ids if sid in self.evidence},
        }

    def refinements(self) -> dict[str, dict[str, Any]]:
        """Each registered refinement's classes and benchmark tags, by weight key.

        Empty without tags, so a snapshot built without refinement data keeps
        its content. With tags, every registered refinement is listed, so the
        engine can tell a refinement nothing measures from an unknown key.
        """
        if not self.inputs.benchmark_refinements:
            return {}
        registry = self.registry if self.registry is not None else default_registry()
        by_id: dict[str, list[Any]] = {}
        out: dict[str, dict[str, Any]] = {}
        for refinement in sorted(registry.refinements(), key=lambda r: r.weight_key):
            by_id.setdefault(refinement.id, []).append(refinement)
            out[refinement.weight_key] = {
                "eligible_classes": sorted(refinement.eligible_classes),
                "benchmarks": [],
            }
        for bench, tags in sorted(self.inputs.benchmark_refinements.items()):
            if self.guard is not None and self.guard.benchmark(bench):
                continue
            for refinement_id, directness in tags:
                if str(directness) not in ("direct", "proxy"):
                    raise SnapshotBuildError(
                        f"{bench}: invalid refinement directness {directness!r}"
                    )
                if refinement_id not in by_id:
                    raise SnapshotBuildError(f"{bench}: unregistered refinement {refinement_id!r}")
                for refinement in by_id[refinement_id]:
                    out[refinement.weight_key]["benchmarks"].append([str(bench), str(directness)])
        for row in out.values():
            row["benchmarks"].sort()
        return out

    def add_hardware(self, raw: Mapping[str, Any]) -> None:
        """Retain vendor specifications without inventing a fact verification."""
        from urllib.parse import urlsplit

        device_id = raw["id"]
        memory = raw["memory"]
        capacities = memory.get("capacity_options_gb") or [memory.get("capacity_gb")]

        def positive(value):
            return (isinstance(value, int | float) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0)

        bandwidth = memory.get("bandwidth_gb_s")
        if not all(positive(value) for value in capacities) or (
            bandwidth is not None and not positive(bandwidth)
        ):
            raise SnapshotBuildError(f"{device_id}: hardware memory must be positive and finite")
        single = raw.get("single_device_fit", True)
        reason = raw.get("single_device_fit_reason")
        if not isinstance(single, bool) or (not single and not reason):
            raise SnapshotBuildError(f"{device_id}: refused single-device fit needs a reason")
        if raw.get("figures_are") != "vendor-specification" or _date(raw.get("verified_at")) is None:
            raise SnapshotBuildError(f"{device_id}: hardware needs dated vendor specifications")
        urls = raw.get("sources") or []
        if not urls or any(urlsplit(url).scheme not in ("http", "https")
                           or not urlsplit(url).netloc for url in urls):
            raise SnapshotBuildError(f"{device_id}: hardware needs http(s) sources")
        if self.guard is not None and any(self.guard.url(url) for url in urls):
            self.hardware[device_id] = {
                "unknown_reason": "device memory source is excluded by the snapshot source policy",
                "record_id": None, "source_ids": [],
            }
            return
        registered = {url: sid for sid, url in sorted(self.sources.items(), reverse=True)}
        unregistered = sorted(set(urls) - registered.keys())
        if unregistered:
            self.unregistered_hardware[0] += 1
            self.unregistered_hardware[1] += len(unregistered)
            self.hardware[device_id] = {
                "unknown_reason": f"{len(unregistered)} hardware source URLs are not registered",
                "record_id": None, "source_ids": [],
            }
            return
        source_ids = sorted({registered[url] for url in urls})
        rid = f"hardware:{device_id}#memory"
        device = {
            "memory_capacity_gb": float(max(capacities)),
            "memory_bandwidth_gb_s": None if bandwidth is None else float(bandwidth),
            "single_device_fit": single,
            "refusal_reason": reason,
            "record_id": rid,
            "source_ids": sorted(source_ids),
        }
        self.hardware[device_id] = device
        self.records[rid] = {
            "id": rid, "kind": "hardware", "device": device_id,
            "memory": dict(memory), "figures_are": raw["figures_are"],
            "verified_at": str(raw["verified_at"]),
            "single_device_fit": single, "single_device_fit_reason": reason,
            "sources": [{"source_id": sid} for sid in sorted(source_ids)],
        }

    def add_hardware_fit(self, raw: Mapping[str, Any]) -> None:
        """Admit a complete workload row using its value-bound second verification."""
        from pydantic import ValidationError

        from decision.hardware_fit import RECORD_ADAPTER, numeric_inputs

        try:
            record = RECORD_ADAPTER.validate_python(raw)
        except ValidationError:
            self._exclude(raw.get("model"), "quarantined (invalid hardware-fit record)")
            return
        value = record.model_dump(mode="json", exclude={"verification"}, exclude_none=True)
        numbers = numeric_inputs(record)
        source_ids = sorted(set(record.source_ids) | {
            sid for number in numbers for sid in number.source_ids})
        inline = record.verification
        if inline is not None and (inline.target.kind != "fact" or inline.target.id != record.id):
            inline = None
        reason = self._admit("fact", record.id, inline, value, source_ids)
        if reason is None and self.as_of is not None and record.observed_at > self.as_of:
            reason = "quarantined (future hardware-fit record)"
        if reason is None and (record.model not in self.subjects
                               or self.subjects[record.model]["kind"] != "model"):
            reason = "quarantined (unknown model)"
        if reason is None and record.sku not in self.hardware:
            reason = "quarantined (unknown SKU)"
        if reason is not None:
            self._exclude(record.model, reason)
            return
        winning = self._verification("fact", record.id, inline, value)
        retained = {**value, "verification": winning}
        if record.id in self.records and self.records[record.id] != retained:
            raise SnapshotBuildError(f"duplicate record ID {record.id}")
        self.records[record.id] = retained
        for number in numbers:
            shared = {"id": number.record_id, "kind": "hardware_fit_input", "value": number.value,
                      "sources": [{"source_id": sid} for sid in sorted(set(number.source_ids))]}
            existing = self.records.get(number.record_id)
            parents = set()
            if existing is not None:
                identity = {key: item for key, item in existing.items() if key != "verified_by_records"}
                if identity != shared:
                    raise SnapshotBuildError(f"duplicate record ID {number.record_id}")
                parents.update(existing["verified_by_records"])
            parents.add(record.id)
            self.records[number.record_id] = {**shared, "verified_by_records": sorted(parents)}
        self.hardware_fit.append(retained)

    def content(self, as_of: date | None, premier: Iterable[str] | None = None) -> dict[str, Any]:
        """The snapshot content. With ``premier``, the lineup is the premier set.

        Retired models always go to the archive. Active and deprecated models
        outside the premier set leave the snapshot, with their offerings,
        evidence and records; only their number is kept, as ``out_of_lineup``.
        """
        wanted = None if premier is None else set(premier)
        candidate_subjects = {
            s: v for s, v in self.subjects.items() if v["kind"] != "subscription"
        }
        subscription_ids = sorted(
            s for s, v in self.subjects.items() if v["kind"] == "subscription"
        )
        archive = sorted(s for s, v in candidate_subjects.items() if v["lifecycle"] == "retired")
        lineup = sorted(s for s, v in candidate_subjects.items() if v["lifecycle"] != "retired"
                        and (wanted is None or v["model"] in wanted))
        kept = {*lineup, *archive}
        out_of_lineup = sum(1 for s, v in self.subjects.items()
                            if v["kind"] == "model" and s not in kept)
        sources: set[str] = set()
        record_ids: set[str] = set()
        for sid in kept:
            for _state, _value, source_ids in self.facts.get(sid, {}).values():
                sources.update(source_ids)
            record_ids.update(self.fact_records.get(sid, {}).values())
            for row in self.evidence.get(sid, ()):
                sources.update(row[9])
                record_ids.add(row[10])
        for sid in subscription_ids:
            for _state, _value, source_ids in self.facts.get(sid, {}).values():
                sources.update(source_ids)
            record_ids.update(self.fact_records.get(sid, {}).values())
        for device in self.hardware.values():
            sources.update(device["source_ids"])
            if device["record_id"] is not None:
                record_ids.add(device["record_id"])
        hardware_fit = sorted((row for row in self.hardware_fit if row["model"] in kept),
                              key=lambda row: row["id"])
        for row in hardware_fit:
            sources.update(row["source_ids"])
            record_ids.add(row["id"])
            from decision.hardware_fit import RECORD_ADAPTER, numeric_inputs

            for number in numeric_inputs(RECORD_ADAPTER.validate_python(row)):
                sources.update(number.source_ids)
                record_ids.add(number.record_id)
        excluded: Counter[str] = Counter()
        for sid, counts in self.excluded.items():
            if sid is None or sid in kept or sid in subscription_ids:
                excluded.update(counts)
        # The same counts per kept subject (MODEL-224), so one model's
        # held-back readings can be told apart from the snapshot-wide total.
        held_back = {
            sid: dict(sorted(counts.items()))
            for sid, counts in sorted(self.excluded.items())
            if sid is not None and sid in kept
        }
        domains = {}
        for bench, tags in sorted(self.inputs.benchmark_domains.items()):
            if self.guard is not None and self.guard.benchmark(bench):
                continue
            domains[str(bench)] = sorted([str(d), str(k)] for d, k in tags)
        refinements = self.refinements()
        refinement_tags: dict[str, list[tuple[str, str]]] = {}
        for key, row in refinements.items():
            for bench, directness in row["benchmarks"]:
                refinement_tags.setdefault(bench, []).append((key, directness))
        capability: dict[str, Any] = {}
        if self.inputs.benchmark_metadata and as_of is not None:
            from decision.capability import (
                BenchmarkSpec,
                CapabilityObservation,
                fit_capabilities,
            )

            observations = []
            fitted_models = {self.subjects[sid]["model"] for sid in kept}
            for subject, evidence_rows in sorted(self.evidence.items()):
                model_id = self.subjects[subject]["model"]
                if model_id not in fitted_models:
                    continue
                for row in evidence_rows:
                    evidence_date = _date(row[8])
                    tag_rows: list[tuple[str, Directness]] = []
                    for domain_id, raw_directness in self.inputs.benchmark_domains.get(row[0], ()):
                        directness = str(raw_directness)
                        if directness not in ("direct", "proxy"):
                            raise SnapshotBuildError(
                                f"{row[0]}: invalid capability directness {directness!r}"
                            )
                        tag_rows.append((str(domain_id), directness))
                    tags = tuple(tag_rows)
                    if evidence_date is None or not (tags or row[0] in refinement_tags):
                        continue
                    observations.append(CapabilityObservation(
                        model_id=model_id,
                        benchmark_id=row[0],
                        value=float(row[3]),
                        unit=row[4],
                        measured_by=str(row[5] or ""),
                        date=evidence_date,
                        record_id=row[10],
                        version=row[1],
                        domains=tags,
                        refinements=tuple(refinement_tags.get(row[0], ())),
                    ))
            specs = {
                benchmark: BenchmarkSpec(
                    random_baseline=metadata.get("random_baseline"),
                    sample_size=metadata.get("sample_size"),
                    direction=metadata.get("direction", "higher_is_better"),
                )
                for benchmark, metadata in self.inputs.benchmark_metadata.items()
            }
            fit = fit_capabilities(observations, specs, as_of=as_of)
            capability = fit.to_payload(
                self.subjects[sid]["model"] for sid in kept
                if self.subjects[sid]["kind"] == "model"
            )
            cited = {rid for rid, record in self.records.items()
                     if record.get("citation", {}).get("status") == "cited"}
            cited_estimates = {}
            for model_id in sorted(fitted_models):
                for dimension in (*fit.domain_sd, *refinements):
                    benchmarks = [benchmark for benchmark, _ in
                                  refinements.get(dimension, {}).get("benchmarks", ())]
                    records = fit.cited_records(model_id, dimension, cited, benchmarks)
                    if records:
                        cited_estimates.setdefault(model_id, {})[dimension] = list(records)
            if cited_estimates:
                capability["cited_records"] = cited_estimates
        retained_fit_ids = {row["id"] for row in hardware_fit}
        retained_records = {}
        retained_fit_records = {}
        for rid in record_ids:
            record = self.records[rid]
            if record.get("kind") == "hardware_fit_input":
                record = {**record, "verified_by_records": sorted(
                    set(record["verified_by_records"]) & retained_fit_ids)}
            if rid in retained_fit_ids or record.get("kind") == "hardware_fit_input":
                retained_fit_records[rid] = record
            else:
                retained_records[rid] = record
        content = {
            "format_version": FORMAT_VERSION,
            "as_of": as_of.isoformat() if as_of else None,
            "facet_subjects": dict(sorted(self.facet_subject.items())),
            "lineup": self._section(lineup),
            "archive": self._section(archive),
            "out_of_lineup": out_of_lineup,
            "benchmark_domains": domains,
            "capability": capability,
            **({"hardware": dict(sorted(self.hardware.items()))} if self.hardware else {}),
            **({"hardware_fit_record_ids": [row["id"] for row in hardware_fit],
                "hardware_fit_record_table": _pack_records(retained_fit_records)}
               if hardware_fit else {}),
            **({"refinements": refinements} if refinements else {}),
            "sources": {s: self.sources[s] for s in sorted(sources)},
            "excluded": dict(sorted(excluded.items())),
            # Present whenever anything was held back, even when none of it
            # belongs to a kept subject, so a reader can tell "none of this
            # model's" from a snapshot that predates the key.
            **({"held_back": held_back} if excluded else {}),
            "record_table": _pack_records(retained_records),
            "fact_records": {
                sid: rows
                for sid, rows in self.fact_records.items()
                if sid in kept or sid in subscription_ids
            },
        }
        for kind, key in (("facet", "cited_fact_records"),
                          ("benchmark_id", "cited_evidence_records")):
            cited_records = sorted(rid for rid, record in retained_records.items()
                                   if kind in record
                                   and record.get("citation", {}).get("status") == "cited")
            if cited_records:
                content[key] = cited_records
        periods = [period for sid in kept for period in self.price_periods.get(sid, ())]
        starts = [start for start, _until in periods if start is not None]
        ends = [until for _start, until in periods if until is not None and until < date.max]
        if starts:
            content["valid_from"] = max(starts).isoformat()
        if ends:
            content["valid_until"] = (min(ends) + timedelta(days=1)).isoformat()
        if subscription_ids:
            content["subscriptions"] = [
                {
                    "id": sid,
                    "provider": self.subjects[sid]["provider"],
                    "plan": self.subjects[sid]["plan"],
                    "name": self.subjects[sid]["name"],
                    "facts": {
                        facet_id: [state, value, source_ids]
                        for facet_id, (state, value, source_ids) in sorted(
                            self.facts.get(sid, {}).items()
                        )
                    },
                }
                for sid in subscription_ids
            ]
        return content

    # the gate ----------------------------------------------------------------

    def gaps(self, premier: Iterable[str]) -> list[Gap]:
        if self.registry is None:
            raise SnapshotBuildError("the completeness gate needs the facet registry")
        guaranteed = [f for f in self.registry.facets()
                      if f.tier == "guaranteed" and not getattr(f, "computed_by", None)
                      and f.subject in ("model", "offering")]
        out: list[Gap] = []
        for mid in sorted(set(premier)):
            subject = self.subjects.get(mid)
            if subject is None:
                out.append(Gap(mid, mid, "(model)", "not in the catalogue"))
                continue
            if subject["lifecycle"] == "retired":
                continue  # retired models leave the premier set (design §5)
            offerings = sorted(s for s, v in self.subjects.items()
                               if v["kind"] == "offering" and v["model"] == mid)
            for f in sorted(guaranteed, key=lambda f: f.id):
                for sid in ([mid] if f.subject == "model" else offerings):
                    if self._jurisdiction_satisfied(sid, f.id):
                        continue
                    if f.id in self.facts.get(sid, {}) and not self._jurisdiction_required(sid, f.id):
                        continue
                    reason, urls = self.rejected.get((sid, f.id), ("unknown (no fact)", ()))
                    if reason == HELD_LISTED:
                        continue  # a listed held fact is served as held and is not a gap
                    if reason == "unknown":
                        reason = "unknown (stated as unknown)"
                    out.append(Gap(mid, sid, f.id, reason, urls))
        return out

    def _jurisdiction_required(self, sid: str, facet_id: str) -> bool:
        """True when this subject's lab registry makes a null jurisdiction a gap. A fact that
        does not apply to the model (MODEL-638) is never required."""
        from decision.labs import FACET, lab_id_of

        if facet_id != FACET or sid not in self.subjects:
            return False
        if self.subjects[sid]["kind"] != "model":
            return False
        stored = self.facts.get(sid, {}).get(facet_id)
        if stored is not None and does_not_apply(stored[0]):
            return False
        return lab_id_of(sid) in self.labs

    def _jurisdiction_satisfied(self, sid: str, facet_id: str) -> bool:
        """A known set, or an explicit sourced null, satisfies the lab gate."""
        if not self._jurisdiction_required(sid, facet_id):
            return False
        if sid in self.jurisdiction_null_ok:
            return True
        stored = self.facts.get(sid, {}).get(facet_id)
        return bool(stored and has_value(stored[0]) and stored[1])

    def jurisdiction_coverage(self, premier: Iterable[str]) -> JurisdictionCoverage:
        """Count premier models whose lab jurisdiction is known, an explicit null, or a gap.

        A gap lab with no premier model is still named. The gate is unchanged:
        a gap model is still a missing guaranteed fact.
        """
        from decision.labs import FACET

        known = explicit = gap = 0
        gap_models: list[str] = []
        for mid in sorted(set(premier)):
            if not self._jurisdiction_required(mid, FACET):
                continue
            if mid in self.jurisdiction_null_ok:
                explicit += 1
                continue
            stored = self.facts.get(mid, {}).get(FACET)
            if stored and has_value(stored[0]) and stored[1]:
                known += 1
                continue
            gap += 1
            gap_models.append(mid)
        gap_labs = tuple(sorted(
            lab.id for lab in self.labs.values()
            if lab.codes is None and not lab.explicit_null
        ))
        return JurisdictionCoverage(known, explicit, gap, tuple(gap_models), gap_labs)


def default_registry() -> Any:
    try:
        from decision import registry
    except ImportError as exc:  # MODEL-133 not present
        raise SnapshotBuildError(f"the facet registry is not available: {exc}") from exc
    return registry.default()


def build_snapshot(inputs: SnapshotInputs, *, registry: Any = None,
                   premier: Iterable[str] | None = None, as_of: date | None = None,
                   guard: ExcludedSources | None = None, gate: bool = True,
                   allow_fixture_measurements: bool = False,
                   source_cache: Any = None) -> Snapshot:
    """Compile ``inputs``. With ``premier``, the lineup is the premier set.

    With ``premier`` and ``gate`` (the default), the completeness gate runs
    first. ``gate=False`` keeps the premier lineup but skips the gate, for an
    audit that must run while facts are still missing (MODEL-146).
    ``registry`` validates facet IDs and names the guaranteed facets; the gate
    requires it. ``guard`` drops excluded sources and scans the output;
    ``build_from_repo`` always passes it. ``allow_fixture_measurements`` lets a
    test compile fixture speed numbers; ``build_from_repo`` never passes it.
    A measurement older than its staleness limit at ``as_of`` stays out.
    ``source_cache`` is the fetcher's ``CopyStore``. Its citation records can
    make a ref cited through a recorded redirect; without it only registered
    URLs can, which is never less strict (``decision/citation.py``).
    """
    c = _compile(inputs, registry, guard, as_of, allow_fixture_measurements, source_cache)
    premier = None if premier is None else tuple(premier)
    if premier is not None and gate:
        coverage = c.jurisdiction_coverage(premier)
        gaps = c.gaps(premier)
        if gaps:
            raise CompletenessError(gaps, coverage=coverage)
        logger.info("%s", coverage)
    return _finish(c, as_of, premier, guard)


@dataclass(frozen=True)
class BuildAudit:
    """What a premier build admitted, and what it kept out and why (MODEL-215).

    ``rejected`` maps (subject, facet) to the reason a fact stayed out: the
    same reasons the completeness gate prints, for every facet, not only the
    guaranteed ones. ``excluded`` counts every record kept out, by subject.
    ``not_applicable_overrode`` counts, by facet, the card rows a derived
    ``not_applicable`` replaced, and ``class_signals_disagree`` the models whose
    ``model.class`` fact and ``model_type`` name different classes (MODEL-638). Both are
    taken only when the registry names a pair; with none they stay empty and zero.
    """

    snapshot: Snapshot
    gaps: tuple[Gap, ...]
    rejected: Mapping[tuple[str, str], str]
    excluded: Mapping[str | None, Mapping[str, int]]
    not_applicable_overrode: Mapping[str, int] = field(default_factory=dict)
    class_signals_disagree: int = 0


def audit_build(inputs: SnapshotInputs, *, registry: Any, premier: Iterable[str],
                as_of: date | None, guard: ExcludedSources | None) -> BuildAudit:
    """Compile a premier build without the gate and keep the compiler's reasons."""
    c = _compile(inputs, registry, guard, as_of, False)
    premier = tuple(premier)
    gaps = tuple(c.gaps(premier))
    return BuildAudit(
        snapshot=_finish(c, as_of, premier, guard),
        gaps=gaps,
        rejected={key: reason for key, (reason, _urls) in c.rejected.items()},
        excluded={sid: dict(counts) for sid, counts in c.excluded.items()},
        not_applicable_overrode=dict(sorted(c.not_applicable_overrode.items())),
        class_signals_disagree=c.class_signals_disagree,
    )


def _compile(inputs: SnapshotInputs, registry: Any, guard: ExcludedSources | None,
             as_of: date | None, allow_fixture_measurements: bool,
             source_cache: Any = None) -> _Compiler:
    c = _Compiler(inputs, registry, guard, as_of, allow_fixture_measurements, source_cache)
    for m in inputs.models:
        c.add_model(m)
    for o in inputs.offerings:
        c.add_offering(o)
    for subscription in inputs.subscriptions:
        c.add_subscription(subscription)
    for e in inputs.evidence:
        c.add_evidence(e)
    c.prefer_verified_evidence()
    for device in inputs.hardware:
        c.add_hardware(device)
    for record in inputs.hardware_fit_records:
        c.add_hardware_fit(record)
    # A card a narrowed build left out (``narrow``) that shares a subject with a kept card stops
    # the whole build as a duplicate; the narrowed build stops too (MODEL-601).
    for name in ("models", "offerings", "subscriptions"):
        for row in inputs.narrowed_rows.get(name, ()):
            if (i := _card_identity(name, row)) is not None and i in c.subjects:
                raise SnapshotBuildError(f"a left-out {name[:-1]} shares subject {i} with a kept "
                                         "card")
    if inputs.check_held_rows:
        missing = c.held_row_missing()
        if missing:
            # Counts and field names only: never an id or a value.
            raise SnapshotBuildError(
                f"held_row_missing: {sum(missing.values())} failed verdict(s) on row ids the "
                "data no longer has ("
                + ", ".join(f"{kind} {n}" for kind, n in sorted(missing.items()))
                + "); each needs a clearing line or an entry in "
                "verification/held-row-grandfather.json")
    if c.refused_supersessions:
        # Counts and fixed reason wording only: never a record id.
        logger.warning(
            "%d mismatch supersessions refused (%s)",
            sum(c.refused_supersessions.values()),
            "; ".join(f"{n} x {reason}" for reason, n in sorted(c.refused_supersessions.items())))
    if c.unregistered_hardware[0]:
        # Public CI logs carry counts only: never a card id or a source URL.
        logger.warning("%d hardware cards cite %d unregistered source URLs",
                       *c.unregistered_hardware)
    if c.not_applicable_overrode:
        # Counts and facet ids only: never a model id.
        logger.info(
            "%d card rows replaced by not_applicable (%s)",
            sum(c.not_applicable_overrode.values()),
            "; ".join(f"{facet} {n}" for facet, n in sorted(c.not_applicable_overrode.items())))
    if c.class_signals_disagree:
        logger.warning("%d models whose model.class fact and model_type name different classes; "
                       "nothing is derived for them", c.class_signals_disagree)
    return c


def _finish(c: _Compiler, as_of: date | None, premier: tuple[str, ...] | None,
            guard: ExcludedSources | None) -> Snapshot:
    content = c.content(as_of, premier)
    if guard is not None:
        hit = removed_text_hit(content)
        publisher = excluded_in(content)
        bad = [u for u in content["sources"].values() if guard.url(u)]
        if hit or publisher or bad:
            if hit:
                detail = hit.group(0)
            elif bad:
                detail = repr(bad[0])
            else:
                detail = "'removed publisher'"
            raise SnapshotBuildError(f"excluded source in the snapshot output: {detail}")
    digest = content_hash(content)
    return Snapshot(content=content, content_hash=digest, snapshot_id=snapshot_id_for(digest))


# ── reading the repository ─────────────────────────────────────────────────


_LIFECYCLE_FROM_STATUS = {"deprecated": "deprecated", "sunset": "deprecated"}
_PRIMARY_PROVIDER_ALIASES = {"typesafe": ("TypeSafe AI",), "zai": ("Z.ai",)}


def _card_identifier_candidates(offering: dict, availability: Mapping[str, Any]) -> None:
    """Copy legacy identifiers into unverified, unsourced offering claims.

    Legacy availability has no retained-copy citations. A sourced offering
    fact must replace the candidate before it can pass normal admission.
    """
    provider = offering["provider"]
    primary = availability.get("primary_provider") or {}
    provider_names = {provider.casefold()} | {
        p.name.casefold() for p in default_registry().providers() if p.id == provider}
    provider_names.update(name.casefold() for name in _PRIMARY_PROVIDER_ALIASES.get(provider, ()))
    primary_id = (primary.get("model_id_on_platform")
                  if str(primary.get("name", "")).casefold() in provider_names else None)
    platform = availability.get(provider.replace("-", "_")) or {}
    api_id = platform.get("model_id") if platform.get("available") is True else None
    router = availability.get("openrouter") or {}
    slug = router.get("model_id") if router.get("available") is True else None
    candidates = {"offering.api_model_id": api_id or primary_id,
                  "offering.router_slug": slug or (
                      primary_id if provider == "openrouter" else None)}
    authored = {f["facet"] for f in offering["facts"]}
    oid = _offering_id(offering)
    for facet_id, value in candidates.items():
        if facet_id not in authored and isinstance(value, str) and value.strip():
            offering["facts"].append({
                "subject": {"kind": "offering", "id": oid},
                "id": f"{oid}#{facet_id}", "facet": facet_id,
                "value": value, "state": "known", "sources": [],
            })


def _fact_yaml(path: Path) -> Any:
    """An offering file, read by the build's one fact-YAML loader (``pipeline.load`` reads
    cards and benchmark pages with it): a repeated key is refused, never last-key-wins."""
    from schema.yaml_loader import DuplicateKeyError, load_yaml_unique

    try:
        return load_yaml_unique(path.read_text(encoding="utf-8"))
    except DuplicateKeyError as exc:
        raise SnapshotBuildError(f"{path}: {exc}") from None


def collect_repo(root: Path, *, private: bool = False) -> SnapshotInputs:
    """Read the snapshot's inputs from a repository checkout. ``private`` says the caller builds
    the private data: MODEL-491's rules apply (``SnapshotInputs.retire_rsp``). The caller states
    it from its own argument; the public image's build leaves it off.

    * Cards (``models/``): ``lifecycle`` (else the v1 ``status``: deprecated and
      sunset map to ``deprecated``, everything else to ``active``), v2 ``facts``,
      ``model_type`` (``decision.not_applicable``'s second signal) and
      ``benchmarks.evidence`` rows. ``benchmarks.scores`` is never read.
    * Metered offerings: ``offerings/<provider>/<lab>/<model>.yaml``, each a list.
    * Subscription offerings: ``offerings/subscriptions/<provider>.yaml``, each a list.
    * Sources: canonical ``registry/sources.yaml``; see ``verification/README.md``.
    * Domains: each benchmark page's ``domains`` tags.
    * The verification log: ``verification/log.jsonl``, then its monthly segments
      ``verification/log-YYYY-MM.jsonl`` in name order (MODEL-599).
    * A log row, card, benchmark page or offering file that repeats a key, in any
      spelling, is refused with ``SnapshotBuildError`` or ``LoadError`` (MODEL-554; the
      frozen public image's ten known pages warn, ``pipeline.load.FROZEN_DUPLICATE_PAGES``).
    * Mismatch supersessions: ``verification/supersessions.jsonl`` (MODEL-415).
    * Owner rulings: ``verification/owner-rulings.jsonl`` and, when it holds any, the
      rule-15 attempt log ``verification/cited-attempts.jsonl`` and the facts whose latest
      claim in ``verification/queue/events.jsonl`` is a ruling's (MODEL-551).
    * Hardware: dated vendor memory specifications in ``hardware/*.yaml``.
    """
    from pipeline.load import load_benchmarks, load_models

    root = Path(root)
    models, evidence = [], []
    availability = {}
    for card in load_models(root, private=private):
        mid = card.model_id
        front = card.front
        availability[mid] = front.get("availability") or {}
        lifecycle = front.get("lifecycle") or _LIFECYCLE_FROM_STATUS.get(
            str(front.get("status") or ""), "active")
        facts = []
        for f in front.get("facts") or []:
            facts.append({"subject": {"kind": "model", "id": mid},
                          "id": f"{mid}#{f.get('facet')}", **f})
        models.append({"id": mid, "lifecycle": lifecycle, "facts": facts,
                       "model_type": front.get("model_type")})
        for row in card.evidence:
            evidence.append({"subject": {"kind": "model", "id": mid}, **row})
    offerings = []
    for path in sorted((root / "offerings").glob("*/*/*.yaml")):
        rows = _fact_yaml(path) or []
        if not isinstance(rows, list):
            raise SnapshotBuildError(f"{path}: an offering file is a list")
        for o in rows:
            oid = _offering_id(o)
            o = dict(o)
            o["facts"] = [{"subject": {"kind": "offering", "id": oid},
                           "id": f"{oid}#{f.get('facet')}", **f} for f in o.get("facts") or []]
            _card_identifier_candidates(o, availability.get(o["model"], {}))
            offerings.append(o)
    subscriptions = []
    for path in sorted((root / "offerings" / "subscriptions").glob("*.yaml")):
        rows = _fact_yaml(path) or []
        if not isinstance(rows, list):
            raise SnapshotBuildError(f"{path}: a subscription offering file is a list")
        for subscription in rows:
            subscription = dict(subscription)
            sid = f"{subscription['provider']}/subscription/{subscription['plan']}"
            subscription["facts"] = [
                {
                    "subject": {"kind": "offering", "id": sid},
                    "id": f"{sid}#{fact.get('facet')}",
                    **fact,
                }
                for fact in subscription.get("facts") or []
            ]
            subscriptions.append(subscription)
    from decision.sources import load_sources

    sources = {
        source_id: str(source.url)
        for source_id, source in load_sources(root / "registry" / "sources.yaml").items()
    }
    domains = {}
    refinements = {}
    metadata = {}
    for b in load_benchmarks(root):
        tags = b.front.get("domains") or []
        if tags:
            domains[b.benchmark_id] = tuple((str(t["id"]), str(t["directness"])) for t in tags)
        refinement_tags = b.front.get("refinements") or []
        if refinement_tags:
            refinements[b.benchmark_id] = tuple(
                (str(t["id"]), str(t["directness"])) for t in refinement_tags
            )
        metric = b.front.get("metric") or {}
        dataset = b.front.get("dataset") or {}
        metadata[b.benchmark_id] = {
            "min_score": metric.get("min_score", 0),
            "max_score": metric.get("max_score"),
            "unit": metric.get("unit"),
            "random_baseline": metric.get("random_baseline"),
            "sample_size": dataset.get("size"),
            "direction": metric.get("direction", "higher_is_better"),
        }
    from decision.owner_ruling import RepeatedKeyError, read_json_log

    verification_log = root / "verification" / "log.jsonl"
    try:
        # A row that repeats a key, in any spelling, is refused (MODEL-554): a repeated
        # ``outcome`` would read as its last value and could hide a mismatch. The legacy file,
        # then its monthly segments in name order (MODEL-599).
        verifications = read_json_log(verification_log)
    except RepeatedKeyError as exc:
        raise SnapshotBuildError(str(exc)) from None
    supersessions = []
    supersession_store = root / "verification" / "supersessions.jsonl"
    if supersession_store.is_file():
        from decision.supersession import read_store

        supersessions = read_store(supersession_store)
    owner_rulings, cited_attempts, ruling_claims, ruling_history = [], [], {}, {}
    board_registry = None
    ruling_reopened: frozenset[tuple[str, str]] = frozenset()
    ruling_legacy: frozenset[str] = frozenset()
    clearings_store = root / "verification" / "quarantine-clearings.jsonl"
    quarantine_clearings: list[dict[str, Any]] = []
    if clearings_store.is_file():
        from decision.quarantine_clearing import read_clearings

        try:
            quarantine_clearings = read_clearings(clearings_store)
        except ValueError as exc:
            raise SnapshotBuildError(f"{clearings_store}: {type(exc).__name__}") from exc
    rulings_store = root / "verification" / "owner-rulings.jsonl"
    if rulings_store.is_file():
        from decision.owner_ruling import read_ruling_inputs

        try:
            # The verification log is ranked by the compiler itself.
            ruling_inputs = read_ruling_inputs(root, verdicts=False)
        except (ValueError, KeyError, TypeError) as exc:
            raise SnapshotBuildError(f"{rulings_store}: {exc}") from exc
        owner_rulings = list(ruling_inputs.rulings)
        cited_attempts = list(ruling_inputs.attempts)
        from decision.board_ruling import BoardRegistry, is_board_facet

        if any(is_board_facet(r.get("facet")) for r in owner_rulings):
            try:
                board_registry = BoardRegistry.read(root)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise SnapshotBuildError(f"board registry: {type(exc).__name__}") from None
        ruling_claims = dict(ruling_inputs.claims)
        ruling_history = dict(ruling_inputs.history)
        ruling_reopened = ruling_inputs.reopened
        ruling_legacy = ruling_inputs.legacy
    attempt_lines: list[str] = []
    clearing_history: dict[str, list[dict[str, Any]]] = {}
    from decision.held_list import HELD_FILE
    from decision.held_list import read as read_held
    from decision.proof_record import claims_proof
    from decision.reconfirmation import is_reconfirmation
    from decision.retained_correction import is_confirmation, is_correction

    # A retained-page correction (MODEL-573), a confirmation (MODEL-491 E1), a reconfirmation
    # (MODEL-572), a proof (MODEL-646) or a held listing (MODEL-491) is checked against its line
    # in the attempt log, so the log is read whenever the data carries one.

    # The held list is MODEL-491's: read only when the caller states the data is private. With
    # the flag off, the build is main's, and ``held.jsonl`` is not read at all.
    try:
        held = read_held(root / HELD_FILE) if private else []
    except ValueError as exc:
        raise SnapshotBuildError(f"{HELD_FILE}: {type(exc).__name__}") from exc
    held_legacy: tuple[str, ...] = ()
    held_refusals: list[str] = []
    if held:
        from decision.hold_evidence import REFUSALS_FILE, read_legacy, read_refusals

        held_legacy = read_legacy(root)
        held_refusals = read_refusals(root / REFUSALS_FILE)
    from decision.stale_hold_release import release_block

    # MODEL-603: a stale-hold release is honoured only on the private data, against the attempt
    # log and the source registry rows.
    releases = private and any(release_block(f) is not None
                               for row in [*models, *offerings, *subscriptions]
                               for f in row.get("facts") or [] if isinstance(f, Mapping))
    release_sources: dict[str, dict[str, Any]] = {}
    if releases:
        try:
            rows = yaml.safe_load((root / "registry" / "sources.yaml").read_text("utf-8"))
            release_sources = {str(r["id"]): dict(r) for r in rows["sources"]
                               if isinstance(r, dict)}
        except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
            raise SnapshotBuildError(f"source registry: {type(exc).__name__}") from None
    corrections = bool(held) or releases or any(
        is_correction(f) or is_confirmation(f) or is_reconfirmation(f) or claims_proof(f)
        for row in [*models, *offerings, *subscriptions]
        for f in row.get("facts") or [] if isinstance(f, Mapping))
    if corrections and not quarantine_clearings:
        from decision.cited_reader import ATTEMPTS_FILE
        from decision.quarantine_clearing import AttemptLog

        try:
            attempt_lines = list(AttemptLog.read(root / ATTEMPTS_FILE).lines)
        except ValueError as exc:
            raise SnapshotBuildError(f"{ATTEMPTS_FILE}: {type(exc).__name__}") from exc
    if quarantine_clearings:
        from decision.cited_reader import ATTEMPTS_FILE
        from decision.quarantine_clearing import QUEUE_FILE, AttemptLog, queue_history

        try:
            log = AttemptLog.read(root / ATTEMPTS_FILE)
            targets = {str((c.get("target") or {}).get("id")) for c in quarantine_clearings
                       if isinstance(c.get("target"), Mapping)}
            clearing_history = queue_history(root / QUEUE_FILE, targets)
        except ValueError as exc:
            raise SnapshotBuildError(f"{ATTEMPTS_FILE}: {type(exc).__name__}") from exc
        attempt_lines = list(log.lines)
    from decision.quarantine_clearing import GRANDFATHER_FILE, read_grandfather

    try:
        held_row_grandfather = read_grandfather(root / GRANDFATHER_FILE)
    except ValueError as exc:
        raise SnapshotBuildError(f"{GRANDFATHER_FILE}: {exc}") from None
    # Which reading a failed evidence verdict is on comes from the claim it checked (MODEL-552
    # follow-up): the queue trail of every evidence id whose latest counting verdict failed.
    # Only well-formed verdict objects are ranked here; the compile refuses a malformed row.
    shaped = [v for v in verifications if isinstance(v, Mapping)
              and isinstance(v.get("target"), Mapping) and isinstance(v.get("collector"), Mapping)
              and isinstance(v.get("verifier"), Mapping) and "outcome" in v and "date" in v]
    failed = {key[1] for key, (_, _, row) in
              _Compiler._verification_log(shaped, retire=private).items()
              if key[0] == "evidence" and row.get("outcome") != "verified"}
    if failed - set(clearing_history):
        from decision.quarantine_clearing import QUEUE_FILE as _QUEUE, queue_history as _history

        try:
            clearing_history = {**_history(root / _QUEUE, failed - set(clearing_history)),
                                **clearing_history}
        except ValueError as exc:
            raise SnapshotBuildError(f"{_QUEUE}: {type(exc).__name__}") from exc
    from decision.labs import load_labs

    fit_path = root / "hardware" / "fit" / "records.yaml"
    fit_records = yaml.safe_load(fit_path.read_text(encoding="utf-8")) if fit_path.is_file() else []
    if fit_records is None:
        fit_records = []
    if not isinstance(fit_records, list) or any(not isinstance(row, dict) for row in fit_records):
        raise SnapshotBuildError(f"{fit_path}: hardware-fit records must be a list of objects")
    return SnapshotInputs(models=models, offerings=offerings, subscriptions=subscriptions,
                          evidence=evidence, sources=sources,
                          benchmark_domains=domains, benchmark_metadata=metadata,
                          benchmark_refinements=refinements,
                          verifications=verifications,
                          supersessions=supersessions,
                          owner_rulings=owner_rulings, cited_attempts=cited_attempts,
                          owner_ruling_claims=ruling_claims,
                          owner_ruling_history=ruling_history,
                          owner_ruling_reopened=ruling_reopened,
                          owner_ruling_legacy=ruling_legacy,
                          board_registry=board_registry, release_sources=release_sources,
                          quarantine_clearings=quarantine_clearings,
                          held=held, cited_attempt_legacy=held_legacy,
                          cited_refusal_lines=held_refusals,
                          cited_attempt_lines=attempt_lines,
                          clearing_history=clearing_history,
                          held_row_grandfather=held_row_grandfather,
                          # MODEL-552, as on main: the private data checkout (it carries
                          # ``.engine-pin``, which its CI requires) refuses a vanished hold; the
                          # engine's frozen public image has no pin and is not re-checked. A
                          # caller that states the data is private gets the check too.
                          check_held_rows=private or (root / ".engine-pin").is_file(),
                          retire_rsp=private,
                          labs=load_labs(root), hardware_fit_records=fit_records,
                          hardware=[yaml.safe_load(path.read_text(encoding="utf-8"))
                                    for path in sorted((root / "hardware").glob("*.yaml"))
                                    if not path.name.startswith("_")])


def load_premier(path: str | Path) -> tuple[str, ...]:
    """The premier model IDs from a YAML file: a list, or ``models:`` a list.

    Each item is an ID or a mapping with ``id`` or ``model_id``.
    """
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SnapshotBuildError(f"cannot read the premier list {path}: {exc}") from exc
    items = data.get("models") if isinstance(data, Mapping) else data
    ids = set()
    for item in items or []:
        mid = item.get("id") or item.get("model_id") if isinstance(item, Mapping) else item
        if not isinstance(mid, str) or not mid:
            raise SnapshotBuildError(f"{path}: premier entry {item!r} has no model id")
        ids.add(mid)
    if not ids:
        raise SnapshotBuildError(f"{path}: no premier models listed")
    return tuple(sorted(ids))


def build_from_repo(root: Path, *, premier: str | Path | None, as_of: date | None,
                    registry: Any = None, gate: bool = True, private: bool = False,
                    prepare: Callable[[SnapshotInputs], SnapshotInputs] | None = None) -> Snapshot:
    """The production build: collect, guard, gate and compile.

    The fetcher's copy store joins only when ``MODELSPEC_SOURCE_CACHE`` names
    it, so a build never depends on an unconfigured home-directory cache.

    ``prepare`` adjusts the collected inputs before compilation. The public site passes
    ``decision.lifecycle_notices.public_filter``, which drops the metered offerings a
    provider lifecycle notice withdraws on the build day (MODEL-629). ``None`` keeps them all.
    """
    from decision.sources import configured_copy_store

    root = Path(root)
    store = configured_copy_store()
    inputs = collect_repo(root, private=private)
    if prepare is not None:
        inputs = prepare(inputs)
    return build_snapshot(
        inputs,
        registry=registry if registry is not None else default_registry(),
        premier=load_premier(premier) if premier is not None else None,
        as_of=as_of,
        guard=excluded_sources(),
        gate=gate,
        source_cache=store,
    )


# ── loading ────────────────────────────────────────────────────────────────


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _key(value: Any) -> tuple[str, Any]:
    if isinstance(value, str):
        return "str", value
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, int | float):
        return "number", value
    return "json", json.dumps(value, sort_keys=True)


def _ordered(value: Any) -> Any:
    if value == UNBOUNDED:
        return math.inf
    if isinstance(value, date):
        return value.isoformat()
    return value


def _holds(value: Any, op: str, arg: Any) -> bool:
    """Whether a known value satisfies ``op arg``."""
    if op in ("=", "=="):
        if isinstance(value, list):
            return isinstance(arg, (list, tuple, set, frozenset)) and sorted(value) == sorted(arg)
        return _ordered(value) == _ordered(arg)
    if op == "!=":
        return not _holds(value, "=", arg)
    if op in ("in", "not_in"):
        members = {_key(_ordered(a)) for a in arg}
        found = (any(_key(v) in members for v in value) if isinstance(value, list)
                 else _key(_ordered(value)) in members)
        return found if op == "in" else not found
    if op == "contains":
        return isinstance(value, list) and arg in value
    if op == "contains_all":
        return isinstance(value, list) and set(arg) <= set(value)
    if op == "contains_any":
        return isinstance(value, list) and bool(set(arg) & set(value))
    if op in ("<", "<=", ">", ">=", "between"):
        if value == NOT_OFFERED or isinstance(value, (list, bool)):
            return False
        v = _ordered(value)
        try:
            if op == "between":
                low, high = arg
                return _ordered(low) <= v <= _ordered(high)
            a = _ordered(arg)
            return {"<": v < a, "<=": v <= a, ">": v > a, ">=": v >= a}[op]
        except TypeError as exc:
            raise SnapshotError(f"cannot compare {value!r} {op} {arg!r}") from exc
    raise SnapshotError(f"unknown operator {op!r}")


def _or_all(masks: Iterable[int]) -> int:
    combined = 0
    for mask in masks:
        combined |= mask
    return combined


def _equality_key(value: Any) -> tuple[str, Any]:
    ordered = _ordered(value)
    if isinstance(ordered, list):
        return "list", tuple(sorted(_key(_ordered(member)) for member in ordered))
    return "scalar", _key(ordered)


class _FacetBitsets:
    """Bitsets for one facet, built once from its known values."""

    def __init__(self, rows: Iterable[tuple[int, Any]], *, alternatives: bool = False):
        self.alternatives = alternatives
        self.known = 0
        self.collections = 0
        self.exact: dict[tuple[str, Any], int] = {}
        self.members: dict[tuple[str, Any], int] = {}
        self.contains: dict[tuple[str, Any], int] = {}
        ordered: dict[Any, int] = {}
        self._ordered_usable = True
        for row, raw in rows:
            bit = 1 << row
            self.known |= bit
            values = raw if alternatives else (raw,)
            for value in values:
                key = _equality_key(value)
                self.exact[key] = self.exact.get(key, 0) | bit
                members = value if isinstance(value, list) and not alternatives else (value,)
                if isinstance(value, list) and not alternatives:
                    self.collections |= bit
                for member in members:
                    member_key = _key(_ordered(member))
                    self.members[member_key] = self.members.get(member_key, 0) | bit
                    if isinstance(value, list) and not alternatives:
                        self.contains[member_key] = self.contains.get(member_key, 0) | bit
                if value == NOT_OFFERED or isinstance(value, (list, bool)):
                    continue
                try:
                    ordered_value = _ordered(value)
                    ordered[ordered_value] = ordered.get(ordered_value, 0) | bit
                except (TypeError, ValueError):
                    self._ordered_usable = False
        try:
            self.ordered_values = tuple(sorted(ordered))
        except TypeError:
            self._ordered_usable = False
            self.ordered_values = ()
        prefixes = [0]
        for value in self.ordered_values:
            prefixes.append(prefixes[-1] | ordered[value])
        self.prefixes = tuple(prefixes)

    def _ordered(self, op: str, arg: Any) -> int | None:
        if not self._ordered_usable:
            return None
        try:
            if op == "between":
                low, high = (_ordered(value) for value in arg)
                left = bisect_left(self.ordered_values, low)
                right = bisect_right(self.ordered_values, high)
                return 0 if left > right else self.prefixes[right] & ~self.prefixes[left]
            value = _ordered(arg)
            if op == "<":
                return self.prefixes[bisect_left(self.ordered_values, value)]
            if op == "<=":
                return self.prefixes[bisect_right(self.ordered_values, value)]
            if op == ">":
                return self.prefixes[-1] & ~self.prefixes[bisect_right(self.ordered_values, value)]
            if op == ">=":
                return self.prefixes[-1] & ~self.prefixes[bisect_left(self.ordered_values, value)]
        except (TypeError, ValueError):
            return None
        return None

    def passing(self, op: str, arg: Any) -> int | None:
        if op in ("=", "=="):
            return self.exact.get(_equality_key(arg), 0)
        if op == "!=":
            key = _equality_key(arg)
            if self.alternatives:
                passing = 0
                for value_key, bits in self.exact.items():
                    if value_key != key:
                        passing |= bits
                return passing
            return self.known & ~self.exact.get(key, 0)
        if op in ("in", "not_in"):
            hit = 0
            for value in arg:
                hit |= self.members.get(_key(_ordered(value)), 0)
            return self.known & (hit if op == "in" else ~hit)
        if op == "contains":
            return self.contains.get(_key(_ordered(arg)), 0)
        if op in ("contains_all", "contains_any"):
            values = tuple(arg)
            if op == "contains_all":
                if not values:
                    return self.collections
                passing = self.known
                for value in values:
                    passing &= self.contains.get(_key(_ordered(value)), 0)
                return passing
            passing = 0
            for value in values:
                passing |= self.contains.get(_key(_ordered(value)), 0)
            return passing
        if op in ("<", "<=", ">", ">=", "between"):
            return self._ordered(op, arg)
        return None


class _Evidence(dict[str, tuple[EvidenceValue, ...]]):
    """Materialise one candidate's evidence on first access.

    An offering answers its model's evidence: capability belongs to the model,
    and an offering is that model as one provider sells it. The offering's own
    measurements of a benchmark, when it has any, replace its model's for that
    benchmark. The stored snapshot keeps evidence under its subject only.
    """

    def __init__(self, rows: Mapping[str, Sequence[Sequence[Any]]],
                 model_of: Mapping[str, str], cited: frozenset[str] = frozenset()):
        super().__init__()
        self.rows = rows
        self.model_of = model_of
        self.cited = cited
        self._parsed_records: dict[tuple[str, str], EvidenceValue] = {}
        self.records = {
            (model_of.get(cid, cid), row[10]): row
            for cid, candidate_rows in rows.items()
            for row in candidate_rows
            if len(row) > 10 and row[10] is not None
        }

    @staticmethod
    def _value(row: Sequence[Any], cited: frozenset[str] = frozenset()) -> EvidenceValue:
        is_cited = len(row) > 10 and row[10] in cited
        return EvidenceValue(
            benchmark_id=row[0], version=row[1], subcategory=row[2], value=row[3],
            unit=row[4], measured_by=row[5], effort=row[6], harness=row[7],
            date=_date(row[8]), source_ids=tuple(row[9]),
            record_id=row[10] if len(row) > 10 else None,
            date_type=row[11] if len(row) > 11 else None,
            source_snapshot=row[12] if len(row) > 12 else None,
            interval=tuple(row[13]) if len(row) > 13 and row[13] is not None else None,
            n=row[14] if len(row) > 14 else None,
            quality_flags=tuple(row[15]) if len(row) > 15 else (),
            verified=not is_cited, cited=is_cited,
        )

    def record(self, cid: str, record_id: str) -> EvidenceValue | None:
        key = self.model_of.get(cid, cid), record_id
        row = self.records.get(key)
        if row is None:
            return None
        if key not in self._parsed_records:
            self._parsed_records[key] = self._value(row, self.cited)
        return self._parsed_records[key]

    def _rows(self, cid: str) -> list[Sequence[Any]]:
        own = list(self.rows.get(cid, ()))
        model = self.model_of.get(cid, cid)
        if model == cid:
            return own
        measured = {r[0] for r in own}
        inherited = [r for r in self.rows.get(model, ()) if r[0] not in measured]
        return sorted(own + inherited, key=lambda r: (r[0], r[8] or "", r[3], canonical_json(r)))

    def __missing__(self, cid: str) -> tuple[EvidenceValue, ...]:
        self[cid] = tuple(self._value(row, self.cited) for row in self._rows(cid))
        return self[cid]


class LoadedSnapshot:
    """The in-memory index over one snapshot. Implements ``SnapshotIndex``."""

    def __init__(self, envelope: Mapping[str, Any], *, include_archive: bool,
                 signature_verified: bool, signature_status: str | None = None,
                 signature_key_id: str | None = None):
        content = envelope["content"]
        check_snapshot_offering_regions(content)
        self.snapshot_id: str = envelope["snapshot_id"]
        self.content_hash: str = envelope["content_hash"]
        self.signature_verified = signature_verified
        self.signature_status = signature_status or (
            "verified" if signature_verified else UNPROVISIONED_SIGNATURE_STATUS
        )
        self.signature_key_id = signature_key_id
        self.publisher_signature = envelope.get("signature")
        self.as_of = _date(content.get("as_of"))
        self.valid_from = _date(content.get("valid_from"))
        self.valid_until = _date(content.get("valid_until"))
        self.excluded: dict[str, int] = dict(content.get("excluded") or {})
        #: Per kept subject, the ``excluded`` counts (MODEL-224); ``None`` when
        #: the snapshot predates the key and held anything back.
        self._held_back: dict[str, dict[str, int]] | None = (
            content["held_back"] if "held_back" in content
            else None if self.excluded else {}
        )
        #: Active models the build left out because they are not in the premier set.
        self.out_of_lineup: int = int(content.get("out_of_lineup") or 0)
        self._subscription_offerings = tuple(
            {
                "id": row["id"],
                "provider": row["provider"],
                "plan": row["plan"],
                "name": row["name"],
                "facts": {
                    facet_id: FactValue(
                        state, value, tuple(sources),
                        content.get("fact_records", {}).get(row["id"], {}).get(facet_id),
                    )
                    for facet_id, (state, value, sources) in row.get("facts", {}).items()
                },
            }
            for row in content.get("subscriptions", ())
        )
        self._sources: dict[str, str] = dict(content["sources"])
        self._hardware = content.get("hardware") or {}
        self._hardware_fit_record_ids = tuple(content.get("hardware_fit_record_ids") or ())
        self._hardware_fit = (None if self._hardware_fit_record_ids
                              else tuple(content.get("hardware_fit_records") or ()))
        self._hardware_fit_record_table = content.get("hardware_fit_record_table")
        self._records = content.get("records", {})
        self._record_table = content.get("record_table")
        self._cited_fact_records = frozenset(content.get("cited_fact_records", ()))
        self._cited_evidence_records = frozenset(content.get("cited_evidence_records", ()))
        self.explanation_rebuild_required = (
            None
            if "fact_records" in content and ("record_table" in content or "records" in content)
            else "snapshot predates retained verification records; rebuild it before explaining"
        )
        self._corpus_sections = (content["lineup"], content["archive"])
        sections = [content["lineup"]] + ([content["archive"]] if include_archive else [])

        rows: list[tuple[dict[str, Any], dict[str, Any], int]] = []
        for section in sections:
            for i, cand in enumerate(section["candidates"]):
                rows.append((cand, section, i))
        rows.sort(key=lambda r: r[0]["id"])
        self._ids: tuple[str, ...] = tuple(r[0]["id"] for r in rows)
        self._row = {cid: i for i, cid in enumerate(self._ids)}
        self._meta = {r[0]["id"]: r[0] for r in rows}
        self._all = (1 << len(self._ids)) - 1

        facts: dict[str, dict[int, FactValue]] = {}
        for section in sections:
            local = [c["id"] for c in section["candidates"]]
            for facet_id, col in section["facets"].items():
                target = facts.setdefault(facet_id, {})
                measured = col.get("measurement") or [None] * len(col["row"])
                for r, state, value, srcs, measurement in zip(
                        col["row"], col["state"], col["value"], col["sources"], measured):
                    target[self._row[local[r]]] = FactValue(
                        state, value, tuple(srcs),
                        content.get("fact_records", {}).get(local[r], {}).get(facet_id),
                        measurement)
        # An offering is its model as sold: it answers its model's facets.
        subjects = content.get("facet_subjects") or {}
        for facet_id, by_row in facts.items():
            if subjects.get(facet_id) != "model":
                continue
            for cid, meta in self._meta.items():
                if meta["kind"] == "offering":
                    row, model_row = self._row[cid], self._row.get(meta["model"])
                    if row not in by_row and model_row in by_row:
                        by_row[row] = by_row[model_row]
        self._facts = facts

        self._facet_bits = {
            facet_id: _FacetBitsets(
                (row, fv.value) for row, fv in by_row.items() if has_value(fv.state)
            )
            for facet_id, by_row in facts.items()
        }
        #: Facet -> the rows it does not apply to (MODEL-638), offerings included.
        self._not_applicable: dict[str, int] = {}
        for facet_id, by_row in facts.items():
            bits = _or_all(1 << row for row, fv in by_row.items() if does_not_apply(fv.state))
            if bits:
                self._not_applicable[facet_id] = bits

        self._evidence = _Evidence({cid: rows for section in sections
                                    for cid, rows in section["evidence"].items()},
                                   {cid: meta["model"] for cid, meta in self._meta.items()},
                                   self._cited_evidence_records)
        self._evidence_bits: dict[tuple[Any, ...], _FacetBitsets] = {}
        self._benchmarks = tuple(sorted(content["benchmark_domains"]))
        capability = content.get("capability") or {}
        # Parse the learned lookup once.  Domain objectives are the page's
        # default, so reconstructing these values throughout filtering,
        # optimisation and explanation made the first Worker request pay the
        # same JSON-to-object cost repeatedly.
        self._capability_estimates = {
            (model_id, domain_id): CapabilityEstimateValue(*map(float, row))
            for model_id, domains in (capability.get("estimates") or {}).items()
            for domain_id, row in domains.items()
        }
        self._capability_drivers = _Drivers(capability.get("drivers"))
        self._estimate_cited_records = capability.get("cited_records") or {}
        # Refinements (MODEL-190): stored estimates exist only where a model
        # has refinement evidence; everyone else falls back at read time.
        self._refinements: Mapping[str, Mapping[str, Any]] = content.get("refinements") or {}
        self._refinement_prior_sd = {
            key: float(value)
            for key, value in (capability.get("refinement_prior_sd") or {}).items()
        }
        self._refinement_estimates = {
            (model_id, key): (CapabilityEstimateValue(*map(float, row[:4])), int(row[4]))
            for model_id, keys in (capability.get("refinement_estimates") or {}).items()
            for key, row in keys.items()
        }
        self._refinement_drivers = _Drivers(capability.get("refinement_drivers"))
        self._fitted_models = frozenset(model for model, _ in self._capability_estimates)
        self.capability_method = capability.get("method")
        self.capability_items = capability.get("items") or {}
        self.capability_source_offsets = capability.get("source_offsets") or {}
        self._domains: dict[str, list[tuple[str, str]]] = {}
        for bench, tags in content["benchmark_domains"].items():
            for domain_id, directness in tags:
                self._domains.setdefault(domain_id, []).append((bench, directness))
        self._benchmark_domain_tags = {
            benchmark: tuple(sorted(tuple(tag) for tag in content["benchmark_domains"][benchmark]))
            for benchmark in self._benchmarks
        }

    # SnapshotIndex -----------------------------------------------------------

    def require_current(self, today: date | None = None) -> None:
        """Refuse live use outside the price periods resolved into this snapshot."""
        today = datetime.now(UTC).date() if today is None else today
        if self.valid_from is not None and today < self.valid_from:
            raise SnapshotError(
                f"snapshot {self.snapshot_id} is not yet valid; prices start {self.valid_from}")
        if self.valid_until is not None and today >= self.valid_until:
            raise SnapshotError(
                f"snapshot {self.snapshot_id} expired at {self.valid_until}; rebuild its prices")

    def candidates(self) -> Sequence[str]:
        return self._ids

    def subscription_offerings(self) -> Sequence[Mapping[str, Any]]:
        return self._subscription_offerings

    def _check(self, cid: str) -> int:
        try:
            return self._row[cid]
        except KeyError:
            raise KeyError(f"{cid!r} is not a candidate in snapshot {self.snapshot_id}") from None

    def lifecycle(self, cid: str) -> Lifecycle:
        self._check(cid)
        return self._meta[cid]["lifecycle"]

    def fact(self, cid: str, facet_id: str) -> FactValue:
        return self._facts.get(facet_id, {}).get(self._check(cid), UNKNOWN)

    def cited_facts(self, cid: str) -> tuple[str, ...]:
        """Cited fact records for a candidate, including inherited model facts or a plan."""
        if cid in self._row:
            row = self._row[cid]
            facts = (column[row] for column in self._facts.values() if row in column)
        else:
            plan = next((plan for plan in self._subscription_offerings if plan["id"] == cid), None)
            if plan is None:
                return ()
            facts = iter(plan["facts"].values())
        return tuple(sorted({fact.record_id for fact in facts
                             if fact.record_id in self._cited_fact_records}))

    def cited_evidence(self, cid: str) -> tuple[str, ...]:
        """Cited scores used by this candidate, respecting offering overrides."""
        if not self._cited_evidence_records or cid not in self._row:
            return ()
        return tuple(sorted(row.record_id for row in self._evidence[cid] if row.cited))

    def ids_where(self, facet_id: str, op: str, arg: Any) -> Bitset3:
        """Candidates passing, failing, unknown or not applicable on ``facet op arg``.

        Operators: ``=`` (or ``==``), ``!=``, ``<``, ``<=``, ``>``, ``>=``,
        ``between`` (a (low, high) pair, inclusive), ``in``, ``not_in``,
        ``contains``, ``contains_all``, ``contains_any`` (on set facets) and
        ``known``. A ``not_applicable`` row is in ``not_applicable`` for every
        operator, ``known`` included; any other state but ``known`` is unknown;
        ``known`` itself is never unknown. ``unbounded`` exceeds every number;
        ``not_offered`` fails every ordered comparison.

        Membership on ``offering.region`` compares a requested region name with
        the stored name, as ``=`` does, and a requested country code with the
        countries the stored name guarantees. A name that guarantees none is
        unknown on a code, not a fail. ``known``, ``=`` and ``!=`` compare the
        identity name. A stored country set reads as ``decision.regions`` says
        (MODEL-326, MODEL-671).
        """
        if facet_id == "offering.region":
            from decision.regions import is_membership_op

            if is_membership_op(op):
                return self._region_membership(op, arg)
            if op in ("=", "!="):
                return self._region_equality(op, arg)
        column = self._facet_bits.get(facet_id)
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get(facet_id, 0)
        if op == "known":
            return Bitset3(known, self._all & ~known & ~not_applicable, 0, not_applicable)
        passing = None if column is None else column.passing(op, arg)
        if passing is None:
            passing = 0
            by_row = self._facts.get(facet_id, {})
            for row in self._rows(known):
                if _holds(by_row[row].value, op, arg):
                    passing |= 1 << row
        failing = known & ~passing
        unknown = self._all & ~known & ~not_applicable
        if facet_id == "model.fits_hardware" and op in {
            "contains", "contains_all", "contains_any",
        }:
            indeterminate = (self._hardware_indeterminate(column, op, arg)
                             & ~passing & ~not_applicable)
            unknown |= indeterminate
            failing &= ~indeterminate
        return Bitset3(passing, failing, unknown, not_applicable)

    def _region_equality(self, op: str, arg: Any) -> Bitset3:
        """``=`` or ``!=`` on ``offering.region``: a stored name compares the name; a
        stored country set is the name only when it proves it, and is unknown when it
        only partly overlaps what the name guarantees (MODEL-671)."""
        from decision.regions import region_equals

        column = self._facet_bits.get("offering.region")
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get("offering.region", 0)
        by_row = self._facts.get("offering.region", {})
        passing = failing = undecided = 0
        for row in self._rows(known):
            bit = 1 << row
            equal = region_equals(by_row[row].value, arg)
            if equal is None:
                undecided |= bit
            elif equal is (op == "="):
                passing |= bit
            else:
                failing |= bit
        unknown = (self._all & ~known & ~not_applicable) | undecided
        return Bitset3(passing, failing, unknown, not_applicable)

    def _region_membership(self, op: str, arg: Any) -> Bitset3:
        """Pass, fail, unknown or not applicable for a membership test on ``offering.region``.

        A missing fact stays unknown, and one that does not apply stays not applicable. A
        requested region name matches the stored name (MODEL-659). On a requested country
        code, a known name with no country guarantee is unknown too, so a global offering
        is not eliminated, and a known country set that misses the request fails.
        """
        from decision.regions import countries_of, region_matches

        column = self._facet_bits.get("offering.region")
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get("offering.region", 0)
        by_row = self._facts.get("offering.region", {})
        passing = failing = unguaranteed = 0
        for row in self._rows(known):
            bit = 1 << row
            stored = by_row[row].value
            matched = region_matches(stored, countries_of(stored), op, arg)
            if matched is None:
                unguaranteed |= bit
            elif matched:
                passing |= bit
            else:
                failing |= bit
        unknown = (self._all & ~known & ~not_applicable) | unguaranteed
        return Bitset3(passing, failing, unknown, not_applicable)

    def _hardware_indeterminate(self, fits: _FacetBitsets | None, op: str, arg: Any) -> int:
        """Rows whose fit on a named device is unknown and could still satisfy ``op``.

        A device a row fits counts as passing, one it is indeterminate on as
        unknown, so ``contains_all`` stays may-qualify when every named device
        is one or the other and at least one is unknown.
        """
        values = [arg] if op == "contains" else list(arg)
        refused = self._facet_bits.get("model.hardware_fit_indeterminate")

        def bits(column: _FacetBitsets | None, value: Any) -> int:
            return 0 if column is None else column.passing("contains", value) or 0

        if op != "contains_all":
            return _or_all(bits(refused, value) for value in values)
        if not values:
            return 0
        reachable = self._all
        for value in values:
            reachable &= bits(fits, value) | bits(refused, value)
        return reachable

    def evidence_where(
        self,
        benchmark_id: str,
        op: str,
        arg: Any,
        *,
        measured_by: set[str] | None = None,
        effort: str | None = None,
        harness: str | None = None,
        after: date | None = None,
        direct: bool = False,
        domains: Iterable[str] = (),
    ) -> Bitset3:
        """Three-valued evidence condition, indexed lazily per qualifier set.

        ``direct`` admits the benchmark only when it is direct for one of
        ``domains``, the capabilities asked about (see ``direct_for``).
        """
        admits = not direct or self.direct_for(benchmark_id, domains)
        key = (
            benchmark_id,
            None if measured_by is None else frozenset(measured_by),
            effort,
            harness,
            after,
            admits,
        )
        column = self._evidence_bits.get(key)
        if column is None:
            admitted = []
            for row, cid in enumerate(self._ids if admits else ()):
                values = tuple(
                    evidence.value
                    for evidence in self.evidence(
                        cid,
                        benchmark_id,
                        measured_by=measured_by,
                        effort=effort,
                        harness=harness,
                        after=after,
                    )
                )
                if values:
                    admitted.append((row, values))
            column = _FacetBitsets(admitted, alternatives=True)
            self._evidence_bits[key] = column
        passing = column.passing(op, arg)
        if passing is None:
            passing = 0
            for row, cid in enumerate(self._ids if admits else ()):
                values = self.evidence(
                    cid,
                    benchmark_id,
                    measured_by=measured_by,
                    effort=effort,
                    harness=harness,
                    after=after,
                )
                if any(_holds(value.value, op, arg) for value in values):
                    passing |= 1 << row
        return Bitset3(passing, column.known & ~passing, self._all & ~column.known)

    def evidence(self, cid: str, benchmark_id: str, *, measured_by: set[str] | None = None,
                 effort: str | None = None, harness: str | None = None,
                 after: date | None = None) -> Sequence[EvidenceValue]:
        """Evidence for one benchmark; ``after`` is exclusive. Unknown dates never pass it."""
        self._check(cid)
        return tuple(
            e for e in self._evidence[cid]
            if e.benchmark_id == benchmark_id
            and (measured_by is None or e.measured_by in measured_by)
            and (effort is None or e.effort == effort)
            and (harness is None or e.harness == harness)
            and (after is None or (e.date is not None and e.date > after)))

    def direct_for(self, benchmark_id: str, domains: Iterable[str] = ()) -> bool:
        """Whether ``benchmark_id`` directly measures a capability asked about.

        Directness is relative to the request (design §4.1): the benchmark must
        be tagged ``direct`` for one of ``domains``. With no domain asked
        about, a ``direct`` tag for any domain is enough.
        """
        return any((benchmark_id, "direct") in self._domains.get(domain_id, ())
                   for domain_id in (set(domains) or self._domains))

    def evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[EvidenceValue]:
        self._check(cid)
        directness = dict(self._domains.get(domain_id, ()))
        return tuple(
            EvidenceValue(**{**e.__dict__, "directness": directness[e.benchmark_id]})
            for e in self._evidence[cid] if e.benchmark_id in directness)

    def capability_estimate(
        self, cid: str, domain_id: str
    ) -> CapabilityEstimateValue | None:
        self._check(cid)
        model_id = self._meta[cid]["model"]
        return self._capability_estimates.get((model_id, domain_id))

    def capability_drivers(
        self, cid: str, domain_id: str
    ) -> Sequence[CapabilityDriverValue]:
        self._check(cid)
        model_id = self._meta[cid]["model"]
        return self._capability_drivers[model_id, domain_id]

    def estimate_cited_records(self, cid: str, dimension: str) -> tuple[str, ...]:
        """All citations used by the fitted estimate, including unshown drivers."""
        return tuple(self._estimate_cited_records.get(self.model_of(cid), {}).get(dimension, ()))

    def refinement_keys(self) -> tuple[str, ...]:
        """Every registered refinement's weight key, when the snapshot carries them."""
        return tuple(self._refinements)

    def refinement_benchmarks(self, key: str) -> tuple[tuple[str, str], ...]:
        """The (benchmark, directness) tags of one refinement."""
        return tuple((b, d) for b, d in self._refinements[key]["benchmarks"])

    def refinement_eligible_classes(self, key: str) -> tuple[str, ...]:
        return tuple(self._refinements[key]["eligible_classes"])

    def refinement_eligible(self, cid: str, key: str) -> bool:
        classes = self.refinement_eligible_classes(key)
        return self.fact(self.model_of(cid), "model.class").value in classes

    def refinement_estimate(self, cid: str, key: str) -> RefinementEstimateValue | None:
        """The nested estimate, or the parent estimate widened when unmeasured."""
        from decision.capability import ANY_PARENT, population_prior, refinement_parent

        if key not in self._refinements or not self.refinement_eligible(cid, key):
            return None
        stored = self._refinement_estimates.get((self.model_of(cid), key))
        if stored is not None:
            return RefinementEstimateValue(stored[0], stored[1])
        prior_sd = self._refinement_prior_sd.get(key)
        if prior_sd is None:
            return None
        parent = refinement_parent(key)
        if parent == ANY_PARENT:
            base = population_prior() if self.model_of(cid) in self._fitted_models else None
        else:
            base = self.capability_estimate(cid, parent)
        return None if base is None else refinement_fallback_value(base, prior_sd)

    def refinement_drivers(self, cid: str, key: str) -> Sequence[CapabilityDriverValue]:
        self._check(cid)
        return self._refinement_drivers[self.model_of(cid), key]

    def evidence_record(self, cid: str, record_id: str) -> EvidenceValue | None:
        """Return retained model evidence by record ID in constant time."""
        self._check(cid)
        return self._evidence.record(self._meta[cid]["model"], record_id)

    # beyond the protocol -----------------------------------------------------

    def require_explanation_records(self) -> None:
        """Refuse explanations from a snapshot built before provenance retention."""
        if self.explanation_rebuild_required is not None:
            raise SnapshotError(self.explanation_rebuild_required)

    def held_back(self, cid: str) -> dict[str, int] | None:
        """Why ``cid``'s own records stayed out, by reason, or ``None`` when unknown.

        ``None`` means the snapshot predates ``content.held_back`` and held
        something back, so a subject's share cannot be recovered. A subject
        with nothing held back gets ``{}``.
        """
        if self._held_back is None:
            return None
        return dict(self._held_back.get(cid, {}))

    def kind(self, cid: str) -> Literal["model", "offering"]:
        self._check(cid)
        return self._meta[cid]["kind"]

    def model_of(self, cid: str) -> str:
        self._check(cid)
        return self._meta[cid]["model"]

    def record(self, record_id: str) -> Mapping[str, Any]:
        """The admitted record with its winning verification, retained verbatim."""
        if record_id not in self._records:
            table = self._record_table
            if (self._hardware_fit_record_table is not None
                    and record_id in self._hardware_fit_record_table["rows"]):
                table = self._hardware_fit_record_table
            if table is not None:
                self._records[record_id] = _unpack_record(table, record_id)
        return self._records[record_id]

    def hardware_device(self, device_id: str) -> Mapping[str, Any] | None:
        """Sourced memory metadata, unknown for snapshots built before MODEL-348."""
        return self._hardware.get(device_id)

    def hardware_fit_records(self, model: str, sku: str) -> tuple[Mapping[str, Any], ...]:
        """Admitted measurements and inputs for one model/SKU, without guessing defaults."""
        if self._hardware_fit is None:
            self._hardware_fit = tuple(self.record(rid) for rid in self._hardware_fit_record_ids)
        return tuple(row for row in self._hardware_fit if row["model"] == model and row["sku"] == sku)

    def facet_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._facts))

    def domain_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._domains))

    def benchmark_ids(self) -> tuple[str, ...]:
        return self._benchmarks

    def corpus_evidence(self) -> Iterator[tuple[str, EvidenceValue]]:
        """Every stored evidence row of the snapshot, lineup and archive, as (model, row).

        The fit that built the snapshot read this whole corpus, so a refit must
        too: it must not change with ``include_archive``.
        """
        for section in self._corpus_sections:
            model_of = {c["id"]: c["model"] for c in section["candidates"]}
            for subject in sorted(section["evidence"]):
                for row in section["evidence"][subject]:
                    yield model_of[subject], _Evidence._value(row, self._cited_evidence_records)

    def benchmark_domain_tags(self) -> dict[str, tuple[tuple[str, str], ...]]:
        """Each benchmark's (domain, directness) tags, sorted by domain."""
        return dict(self._benchmark_domain_tags)

    def source_url(self, source_id: str) -> str:
        return self._sources[source_id]

    def ids(self, bits: int) -> tuple[str, ...]:
        """The candidate IDs a bitset names."""
        return tuple(self._ids[r] for r in self._rows(bits))

    @staticmethod
    def _rows(bits: int) -> Iterable[int]:
        row = 0
        while bits:
            if bits & 1:
                yield row
            bits >>= 1
            row += 1


def verify_hmac_signature(digest: str, signature: Mapping[str, Any] | None,
                          key: bytes | str | None, *, source: str) -> None:
    """Authenticate an already checked content hash with the publisher's key."""
    key = _key_bytes(key)
    if not signature:
        raise SnapshotIntegrityError(f"{source}: unsigned snapshot, but a key was given")
    if (key is None or signature.get("alg") != SIGNATURE_ALG
            or not hmac.compare_digest(str(signature.get("value")), _sign(digest, key))):
        raise SnapshotIntegrityError(f"{source}: signature does not verify with this key")


def _stream_canonical_envelope(data: bytes) -> tuple[dict[str, Any], str] | None:
    prefix = '{"content":{'
    with io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(data)),
                          encoding="utf-8", newline="") as stream:
        if stream.read(len(prefix)) != prefix:
            return None
        digest = hashlib.sha256()
        reader = JSONStreamReader(stream, initial="{", digest=digest,
                                  transforms=_SNAPSHOT_TRANSFORMS)
        content = reader.read_value()
        suffix = reader.remainder().lstrip()
        envelope = json.loads("{" + suffix[1:]) if suffix.startswith(",") else {}
        if "content" in envelope:
            raise ValueError("duplicate content member")
        envelope["content"] = content
        return envelope, "sha256:" + digest.hexdigest()


def load_snapshot_bytes(
    data: bytes,
    *,
    key: bytes | str | None = _FROM_ENV,
    public_keys: Mapping[str, bytes] | None | Any = _FROM_ENV,
    include_archive: bool = False,
    source: str = "snapshot bytes",
) -> LoadedSnapshot:
    """Check and index a gzipped snapshot already held in memory."""
    try:
        try:
            streamed = _stream_canonical_envelope(data)
        except RecursionError:
            # Preserve the standard decoder's greater depth for legacy files.
            streamed = None
        if streamed is not None and streamed[1] != streamed[0].get("content_hash"):
            # Only canonical writer output is checked by its streamed digest.
            # Any other encoding is hashed from its decoded content, which must
            # not hold the streaming loader's packed rows.
            streamed = None
        if streamed is not None:
            envelope, stored_digest = streamed
        else:
            text = gzip.decompress(data).decode("utf-8")
            if text.startswith('{"content":{'):
                content, end = json.JSONDecoder().raw_decode(text, len('{"content":'))
                suffix = text[end:].lstrip()
                envelope = json.loads("{" + suffix[1:]) if suffix.startswith(",") else {}
                if "content" in envelope:
                    raise ValueError("duplicate content member")
                envelope["content"] = content
            else:
                envelope = json.loads(text)
            stored_digest = None
            del text
    except (OSError, EOFError, ValueError) as exc:
        raise SnapshotIntegrityError(f"{source}: not a gzipped JSON snapshot: {exc}") from exc
    if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
        raise SnapshotIntegrityError(f"{source}: not a {FORMAT} file")
    if envelope.get("format_version") not in {1, FORMAT_VERSION}:
        raise SnapshotIntegrityError(
            f"{source}: format version {envelope.get('format_version')!r}, "
            f"expected {FORMAT_VERSION}"
        )
    # Canonical writer output can be checked directly. Other JSON encodings
    # retain the original semantic hash check, including the signature check.
    digest = stored_digest
    if digest != envelope.get("content_hash") or digest is None:
        digest = content_hash(envelope["content"])
    if digest != envelope.get("content_hash"):
        raise SnapshotIntegrityError(f"{source}: content hash mismatch: the snapshot was altered")
    if envelope.get("snapshot_id") != snapshot_id_for(digest):
        raise SnapshotIntegrityError(f"{source}: snapshot ID does not match its content hash")
    key = env_key() if key is _FROM_ENV else _key_bytes(key)
    verified = False
    signature_status = UNPROVISIONED_SIGNATURE_STATUS
    signature_key_id = None
    if key is not None:
        verify_hmac_signature(digest, envelope.get("signature"), key, source=source)
        verified = True
        signature_status = "verified (hmac-sha256)"
    else:
        pinned = load_public_keys() if public_keys is _FROM_ENV else dict(public_keys or {})
        if pinned:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            signatures = envelope.get("signatures")
            if not isinstance(signatures, list):
                raise SnapshotIntegrityError(f"{source}: Ed25519 signature is missing")
            known_signature = False
            for signature in signatures:
                if not isinstance(signature, Mapping):
                    continue
                key_id = str(signature.get("key_id") or "")
                if signature.get("alg") != ED25519_SIGNATURE_ALG or key_id not in pinned:
                    continue
                known_signature = True
                try:
                    value = base64.b64decode(str(signature.get("value") or ""), validate=True)
                    Ed25519PublicKey.from_public_bytes(pinned[key_id]).verify(
                        value, digest.encode("ascii")
                    )
                except (ValueError, TypeError, InvalidSignature):
                    continue
                verified = True
                signature_key_id = key_id
                signature_status = f"verified (ed25519 key {key_id})"
                break
            if not verified:
                reason = "does not verify" if known_signature else "uses no pinned key"
                raise SnapshotIntegrityError(f"{source}: Ed25519 signature {reason}")
    return LoadedSnapshot(
        envelope,
        include_archive=include_archive,
        signature_verified=verified,
        signature_status=signature_status,
        signature_key_id=signature_key_id,
    )


def load_built_snapshot(
    snapshot: Snapshot,
    *,
    include_archive: bool = False,
    source: str = "repository build",
) -> LoadedSnapshot:
    """Load a trusted in-process build without publisher credentials.

    The loader still checks the content hash and snapshot ID. Public snapshot
    readers must use ``load_snapshot`` or ``load_snapshot_bytes`` so they verify
    the configured HMAC or a pinned Ed25519 signature.
    """
    return load_snapshot_bytes(
        snapshot.to_bytes(key=None, ed25519_signer=None),
        key=None,
        public_keys={},
        include_archive=include_archive,
        source=source,
    )


def load_snapshot(path: str | Path, *, key: bytes | str | None = _FROM_ENV,
                  public_keys: Mapping[str, bytes] | None | Any = _FROM_ENV,
                  include_archive: bool = False) -> LoadedSnapshot:
    """Read, check and index a snapshot.

    The content hash is always checked. The HMAC key defaults to
    ``MODELSPEC_SNAPSHOT_KEY``. Without an HMAC key, the loader uses the pinned
    Ed25519 public key set. Retired models are left out unless
    ``include_archive``.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SnapshotIntegrityError(f"{path}: not a gzipped JSON snapshot: {exc}") from exc
    return load_snapshot_bytes(
        data,
        key=key,
        public_keys=public_keys,
        include_archive=include_archive,
        source=str(path),
    )
