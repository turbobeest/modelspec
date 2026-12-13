"""Three-valued filter (MODEL-141, design §6.2), with a fourth outcome (MODEL-638).

A condition is pass, fail or unknown for each candidate. ``all`` is Kleene AND:
a fail wins over an unknown. ``any`` is Kleene OR: a pass wins over an unknown.
``not`` swaps pass and fail and leaves unknown unknown.

A test on a fact that cannot exist for the candidate's class is not applicable.
``all`` gives fail, else not applicable, else unknown. ``any`` gives pass, else
unknown, else not applicable. ``not`` leaves it as it is. No unknown policy
touches it: at the top level it eliminates the candidate and never makes it
may qualify. A soft condition keeps the candidate and charges the full penalty.

The unknown policy comes from the condition, otherwise from the facets that
are unknown for that candidate. Capability moves the candidate to
``may_qualify``. A governance unknown does not pass. The explained row says
``eliminated: <facet label> not verified; unknown(list)``. A known ``offering.region`` that
guarantees no country is the exception: that residency constraint is
``may_qualify``, because the name is known and where inference runs is not.
A governance facet the candidate already passes does not change this. A
per-condition ``unknown`` override wins.
``soft`` does not change who remains. No condition adds a score.

``ids_where`` is called with ``= != < <= > >=`` and ``known``. A window is
``>=`` intersected with ``<=``. A set is an ``any`` of ``=``, or on a
set-valued facet one ``contains_any``. An evidence
condition calls ``evidence`` and then applies its qualifiers; ``@direct`` asks
whether the benchmark is direct for a capability the spec requests. Retired
candidates are excluded unless the resolved spec asks for lifecycle ``retired``.

A capability domain (``software_engineering``) has no fact: its value is the
capability estimate. ``facet >= best(m)`` is within ``m`` of the highest value
among the candidates feasible once every condition without ``best`` has run, so
such a condition runs after them, and the funnel lists it after them.

A model with offerings is represented by them (MODEL-159). Its bare model row
would tie with them on the evidence they inherit, so it never enters the
lineup and is not reported as eliminated. A model with no offering is its own
row only when its verified weights openness is ``open_weights``. A self-host
reach (a device, or ``own_hardware``) that holds a sold model's bare row is
the same test. A plan that reaches that row is the plan's route, and the
weights check does not remove it.

The shared snapshot protocol lives in ``decision/snapshot.py`` (MODEL-138).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from decision.contract import (
    AllOf,
    AnyOf,
    BestRef,
    Compare,
    EvidenceQualifiers,
    FunnelStep,
    InSet,
    Issue,
    Known,
    ModelRef,
    NotOf,
    SpecError,
    Window,
    render_condition,
)
from decision.fact_state import does_not_apply, has_value, is_missing
from decision.not_applicable import ELIMINATION_MARK
from decision.regions import guarantees_countries
from decision.resolve import Resolved, budget_condition

Leg = Literal["pass", "fail", "unknown", "not_applicable"]
UNVERIFIED_MAY_QUALIFY = "unverified: may qualify"
_ELIMINATED_NOT_VERIFIED = " not verified; unknown(list)"


def governance_unverified_suffix(label: str) -> str:
    """The condition note on an eliminated row whose governance fact is unknown."""
    return f": eliminated: {label}{_ELIMINATED_NOT_VERIFIED}"


def strip_unverified_condition(condition: str) -> str:
    """The condition text without an unverified or a not-applicable note, so it still parses.

    A not-applicable note is cut where the decide page cuts it: at the last ``; `` before its
    mark."""
    mark = condition.find(ELIMINATION_MARK)
    cut = -1 if mark == -1 else condition.rfind("; ", 0, mark)
    text = condition if cut == -1 else condition[:cut]
    text = text.removesuffix(": " + UNVERIFIED_MAY_QUALIFY)
    marker = ": eliminated: "
    if text.endswith(_ELIMINATED_NOT_VERIFIED):
        cut = text.rfind(marker)
        if cut != -1:
            text = text[:cut]
    return text

# Measurers that are not the model's own lab or provider.
_INDEPENDENT = frozenset({
    "benchmark_author", "independent", "independent_evaluator", "modelspec", "outcome_protocol",
})
_PROVIDER = frozenset({"provider_self_report"})

_RETIRED_CONDITION = "model.lifecycle not in {retired}"
_SELF_HOST_CONDITION = "model.weights_openness = open_weights unknown(fail)"
_FIT = "model.fits_hardware"


def _self_host_bare(reach, cid: str) -> bool:
    """The bare row is held so the caller can run it, not because a plan names it."""
    if reach is None or not reach.holds_bare(cid):
        return False
    route = reach.via.get(cid)
    if route is not None:
        return route[0] == "device"
    return _FIT in reach.unknown.get(cid, ())


#: The ``relax`` entry when no row of the profile's inventory is a candidate
#: (MODEL-662). Without it the answer named no cause.
NO_INVENTORY_CANDIDATE = ("the inventory profile holds no candidate: "
                          "no row its offerings or local name is in the lineup")


def _inventory(profile: Any, index: Any, ids: Sequence[str]) -> frozenset[str] | None:
    """The rows an inventory profile holds, or None when it lists no inventory.

    A profile that lists ``offerings`` or ``local`` is the inventory (MODEL-657):
    an offering row is held when its model and provider match an entry, and its
    region and tier too where the entry names them; a self-hosted model row is
    held when ``local`` names its model. Without either list, the whole
    catalogue is the inventory.
    """
    if profile is None or not (profile.offerings or profile.local):
        return None
    local = {entry.model for entry in profile.local}
    held = set()
    for cid in ids:
        if index.kind(cid) != "offering":
            if index.model_of(cid) in local:
                held.add(cid)
            continue
        model = index.model_of(cid)
        identity = {part: index.fact(cid, f"offering.{part}").value
                    for part in ("provider", "region", "tier")}
        for entry in profile.offerings:
            if (entry.model == model and entry.provider == identity["provider"]
                    and entry.region in (None, identity["region"])
                    and entry.tier in (None, identity["tier"])):
                held.add(cid)
                break
    return frozenset(held)


class _Missing:
    """The reference model has no known value, so the comparison is unknown.

    A reference whose own fact does not apply has no value either.
    """


_MISSING = _Missing()


@dataclass(frozen=True)
class Bits:
    """Four disjoint bitsets over ``candidates()``. A hole is unknown."""

    passing: int = 0
    failing: int = 0
    unknown: int = 0
    not_applicable: int = 0


@dataclass(frozen=True)
class FunnelCount:
    _condition: Any
    before: int
    after: int
    may_qualify: int
    models_before: int
    models_after: int
    offerings_before: int
    offerings_after: int
    models_may_qualify: int
    offerings_may_qualify: int

    @property
    def condition(self) -> str:
        if isinstance(self._condition, str):
            return self._condition
        return render_condition(self._condition)

    def as_contract(self) -> FunnelStep:
        return FunnelStep(
            condition=self.condition, before=self.before, after=self.after,
            may_qualify=self.may_qualify,
            models_before=self.models_before, models_after=self.models_after,
            offerings_before=self.offerings_before, offerings_after=self.offerings_after,
            models_may_qualify=self.models_may_qualify,
            offerings_may_qualify=self.offerings_may_qualify,
        )


@dataclass(frozen=True)
class Elimination:
    """Why one candidate left the lineup. ``value`` is theirs, ``threshold`` is the bar."""

    candidate: str
    _condition: Any
    value: Any
    threshold: Any
    facet: str | None
    unverified: bool = False
    not_applicable: bool = False

    @property
    def condition(self) -> str:
        if isinstance(self._condition, str):
            return self._condition
        return render_condition(self._condition)

    @property
    def surface(self) -> str | None:
        if self.unverified:
            return UNVERIFIED_MAY_QUALIFY
        return None


@dataclass(frozen=True)
class MayQualify:
    """A candidate removed from the ranking because a capability value is unknown."""

    candidate: str
    unknown: tuple[str, ...]


@dataclass(frozen=True)
class SoftPenalty:
    """A soft condition, for the optimiser. It did not remove anyone."""

    condition: str
    penalty: float
    failing: tuple[str, ...]
    unknown: tuple[str, ...]
    not_applicable: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilterResult:
    """Who remains after the hard conditions. There is no score here."""

    snapshot_id: str
    feasible: tuple[str, ...]
    may_qualify: tuple[MayQualify, ...]
    funnel: tuple[FunnelCount, ...]
    eliminated: tuple[Elimination, ...]
    penalties: tuple[SoftPenalty, ...]
    deprecated: tuple[str, ...]
    #: True when the profile lists an inventory and none of its rows is in the
    #: lineup, so no condition decides the answer (MODEL-662).
    inventory_holds_no_candidate: bool = False


def tri_not(leg: Leg) -> Leg:
    if leg == "pass":
        return "fail"
    if leg == "fail":
        return "pass"
    return leg


def tri_and(left: Leg, right: Leg) -> Leg:
    if left == "fail" or right == "fail":
        return "fail"
    if left == "not_applicable" or right == "not_applicable":
        return "not_applicable"
    if left == "unknown" or right == "unknown":
        return "unknown"
    return "pass"


def tri_or(left: Leg, right: Leg) -> Leg:
    if left == "pass" or right == "pass":
        return "pass"
    if left == "unknown" or right == "unknown":
        return "unknown"
    if left == "not_applicable" or right == "not_applicable":
        return "not_applicable"
    return "fail"


def bit_not(bits: Bits, universe: int) -> Bits:
    return Bits(bits.failing & universe, bits.passing & universe, bits.unknown & universe,
                bits.not_applicable & universe)


def bit_and(left: Bits, right: Bits, universe: int) -> Bits:
    passing = left.passing & right.passing & universe
    failing = (left.failing | right.failing) & universe
    if not (left.not_applicable or right.not_applicable):
        return Bits(passing, failing, universe & ~passing & ~failing)
    not_applicable = (left.not_applicable | right.not_applicable) & universe & ~failing
    return Bits(passing, failing, universe & ~passing & ~failing & ~not_applicable,
                not_applicable)


def bit_or(left: Bits, right: Bits, universe: int) -> Bits:
    passing = (left.passing | right.passing) & universe
    failing = left.failing & right.failing & universe
    if not (left.not_applicable or right.not_applicable):
        return Bits(passing, failing, universe & ~passing & ~failing)
    # Neither side passes or is unknown (a hole is unknown), and one does not apply.
    not_applicable = ((left.not_applicable | left.failing)
                      & (right.not_applicable | right.failing)
                      & (left.not_applicable | right.not_applicable) & universe)
    return Bits(passing, failing, universe & ~passing & ~failing & ~not_applicable,
                not_applicable)


def _as_bits(raw: Any, universe: int) -> Bits:
    passing = int(raw.passing) & universe
    failing = int(raw.failing) & universe
    unknown = int(raw.unknown) & universe
    not_applicable = int(raw.not_applicable) & universe
    if ((passing & failing) or (passing & unknown) or (failing & unknown)
            or not_applicable & (passing | failing | unknown)):
        raise ValueError("ids_where returned overlapping bitsets")
    unknown |= universe & ~passing & ~failing & ~not_applicable
    return Bits(passing, failing, unknown, not_applicable)


def _measurers(qualifier: str | None) -> frozenset[str] | None:
    if qualifier is None or qualifier == "any":
        return None
    if qualifier == "independent":
        return _INDEPENDENT
    if qualifier == "provider_self_report":
        return _PROVIDER
    raise ValueError(f"unknown measured_by qualifier {qualifier!r}")


def _op(op: str, left: Any, right: Any) -> bool:
    if op == "=":
        return left == right
    if op == "!=":
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    raise ValueError(f"unsupported op {op!r}")


def _judge(values: Sequence[Any], pred: Callable[[Any], bool]) -> Leg:
    if not values:
        return "unknown"
    saw_fail = False
    saw_unknown = False
    for value in values:
        try:
            ok = pred(value)
        except TypeError:
            saw_unknown = True
            continue
        if ok:
            return "pass"
        saw_fail = True
    if saw_unknown:
        return "unknown"
    return "fail" if saw_fail else "unknown"


def _shown(values: Sequence[Any], op: str | None) -> Any:
    ordered = [value for value in values if not isinstance(value, bool)]
    if not ordered:
        return None
    if op in ("<", "<="):
        return min(ordered)
    if op in (">", ">="):
        return max(ordered)
    if len(ordered) == 1:
        return ordered[0]
    return tuple(ordered)


def _collapse(bits: Bits, policy: str, universe: int) -> Bits:
    """Apply an unknown policy. A row the fact does not apply to is not unknown."""
    if policy == "pass":
        return Bits((bits.passing | bits.unknown) & universe, bits.failing & universe, 0,
                    bits.not_applicable)
    if policy == "fail":
        return Bits(bits.passing & universe, (bits.failing | bits.unknown) & universe, 0,
                    bits.not_applicable)
    return bits


def _leg_of(bits: Bits, bit: int) -> Leg:
    if bits.passing & bit:
        return "pass"
    if bits.failing & bit:
        return "fail"
    if bits.not_applicable & bit:
        return "not_applicable"
    return "unknown"


def _children(cond: Any) -> tuple[Any, ...]:
    if isinstance(cond, AnyOf):
        return tuple(cond.any)
    if isinstance(cond, AllOf):
        return tuple(cond.all)
    if isinstance(cond, NotOf):
        return (cond.not_,)
    return ()


def _has_best(cond: Any) -> bool:
    if isinstance(cond, Compare):
        return isinstance(cond.value, BestRef)
    return any(_has_best(child) for child in _children(cond))


def _numeric(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _facet_of(cond: Any) -> str | None:
    if isinstance(cond, Known):
        return cond.known
    facet = getattr(cond, "facet", None)
    return facet if isinstance(facet, str) else None


def _is_leaf(cond: Any) -> bool:
    return isinstance(cond, Compare | Window | InSet | Known)


def _keep_row(row: Any, qualifiers: EvidenceQualifiers, measured: frozenset[str] | None) -> bool:
    if not getattr(row, "admitted", getattr(row, "verified", False) or getattr(row, "cited", False)):
        return False
    if measured is not None and row.measured_by not in measured:
        return False
    if qualifiers.effort is not None and row.effort != qualifiers.effort:
        return False
    if qualifiers.harness is not None and row.harness != qualifiers.harness:
        return False
    after = qualifiers.measured_after
    return after is None or (row.date is not None and row.date > after)


class _Run:
    def __init__(self, resolved: Resolved, index: Any, reach: Any = None,
                 fact_used: Callable[[str, str, tuple[str, ...]], None] | None = None,
                 evidence_used: Callable[[str, Sequence[Any], tuple[str, ...]], None] | None = None
                 ) -> None:
        self.resolved = resolved
        self.index = index
        self.reach = reach
        self.fact_used = fact_used
        self.evidence_used = evidence_used
        self.soft_conditions: list[Any] = []
        self.facets = resolved.facets
        self.facet_cache: dict[str, Any] = {}
        self.ids = list(index.candidates())
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("snapshot candidates are not unique")
        self.n = len(self.ids)
        self.universe = (1 << self.n) - 1
        self.pos = {cid: i for i, cid in enumerate(self.ids)}
        self.cache: dict[int, Bits] = {}
        self.id_sets: dict[int, tuple[str, ...]] = {}
        self.grain_counts: dict[int, tuple[int, int]] = {}
        self.lifecycles: dict[str, str] = {}
        self.domain_values: dict[str, tuple[Any, ...]] = {}
        self.evidence_conditions: dict[int, bool] = {}
        self.unknown_leaf_facets: dict[int, tuple[str, ...]] = {}
        self.resolved_threshold: dict[int, Any] = {}
        self.penalties: list[SoftPenalty] = []
        self.path = ""
        self.lineup = 0
        #: Who ``best(m)`` is relative to: the feasible set once every
        #: condition without ``best`` has run. Fixed once, so two ``best``
        #: conditions do not depend on each other's order.
        self.anchor: int | None = None
        #: The capabilities asked about, which ``@direct`` is relative to.
        self.domains = frozenset(resolved.spec.capabilities or {})

    def _ids_of(self, bits: int) -> tuple[str, ...]:
        if bits in self.id_sets:
            return self.id_sets[bits]
        key = bits
        ids = []
        while bits:
            bit = bits & -bits
            ids.append(self.ids[bit.bit_length() - 1])
            bits ^= bit
        found = self.id_sets[key] = tuple(ids)
        return found

    def _life(self, cid: str) -> str:
        if cid in self.lifecycles:
            return self.lifecycles[cid]
        life = self.index.lifecycle(cid)
        if life not in ("active", "deprecated", "retired"):
            raise ValueError(f"lifecycle of {cid} is {life!r}, not active, deprecated or retired")
        self.lifecycles[cid] = life
        return life

    def _facet(self, facet_id: str) -> Any:
        if facet_id in self.facet_cache:
            return self.facet_cache[facet_id]
        try:
            facet = self.facets(facet_id)
            self.facet_cache[facet_id] = facet
            return facet
        except KeyError:
            raise SpecError([Issue(
                None, facet_id, f"unknown facet {facet_id!r}: not in the facet registry", self.path,
            )]) from None

    def _is_domain(self, facet_id: str) -> bool:
        try:
            facet = self._facet(facet_id)
        except SpecError:
            return False  # unregistered: the index answers, as before domains were read
        parameter = getattr(facet, "parameter", None)
        return getattr(parameter, "values_from", None) == "registry:domains"

    def _estimates(self, domain: str) -> tuple[Any, ...]:
        """Each candidate's capability estimate on ``domain``, or ``None``.

        A built snapshot holds no fact for a domain: its value is the estimate,
        read through the index this run was given so ``exclude_benchmarks``
        refits it.
        """
        if domain not in self.domain_values:
            values = []
            for cid in self.ids:
                estimate = self.index.capability_estimate(cid, domain)
                values.append(None if estimate is None else estimate.value)
            self.domain_values[domain] = tuple(values)
        return self.domain_values[domain]

    def _known_value(self, cid: str, facet_id: str) -> Any:
        """``cid``'s known value on a non-evidence facet, or ``None``."""
        if self._is_domain(facet_id):
            return self._estimates(facet_id)[self.pos[cid]]
        fact = self.index.fact(cid, facet_id)
        return fact.value if has_value(fact.state) and fact.value is not None else None

    def _where(self, facet_id: str, op: str, arg: Any) -> Bits:
        """``facet_id op arg`` for every candidate, as ``ids_where`` answers it."""
        if not self._is_domain(facet_id):
            return _as_bits(self.index.ids_where(facet_id, op, arg), self.universe)
        estimates = self._estimates(facet_id)
        if op == "known":
            known = sum(1 << i for i, value in enumerate(estimates) if value is not None)
            return Bits(known, self.universe & ~known, 0)
        passing = failing = 0
        for i, value in enumerate(estimates):
            if value is None:
                continue
            try:
                ok = _op(op, value, arg)
            except TypeError:
                continue
            if ok:
                passing |= 1 << i
            else:
                failing |= 1 << i
        return Bits(passing, failing, self.universe & ~passing & ~failing)

    def _is_evidence(self, cond: Any) -> bool:
        key = id(cond)
        if key not in self.evidence_conditions:
            facet_id = _facet_of(cond)
            self.evidence_conditions[key] = (
                getattr(cond, "qualifiers", None) is not None
                or (facet_id is not None and not isinstance(cond, Known) and (
                    self._facet(facet_id).subject == "evidence" or facet_id.startswith("evidence.")
                ))
            )
        return self.evidence_conditions[key]

    def _unknown_disposition(self, cond: Any, unk_bits: int) -> tuple[int, int, int]:
        """Split unknown bits into (treat as pass, may_qualify, unverified fail)."""
        if not unk_bits:
            return 0, 0, 0
        explicit = getattr(cond, "unknown", None)
        if explicit == "pass":
            return unk_bits, 0, 0
        if explicit == "fail" or isinstance(cond, Known):
            return 0, 0, unk_bits
        if explicit == "list":
            return 0, unk_bits, 0
        # A leaf has one unknown facet and therefore one policy for every
        # unknown row. Compound conditions still select facets per candidate.
        # offering.region is governance, but a known name with no country
        # guarantee is not a missing fact. Drop it, then judge what remains.
        # Nothing left may qualify. A governance facet that remains, or a
        # region fact that is actually absent, is an unverified fail.
        if _is_leaf(cond):
            facets = self._unknown_facets(cond, 0)
            if facets == ("offering.region",):
                return self._region_unknowns(unk_bits)
            if not facets or any(self._facet(facet_id).risk == "governance" for facet_id in facets):
                return 0, 0, unk_bits
            return 0, unk_bits, 0
        listed = failed = 0
        for cid in self._ids_of(unk_bits):
            bit = 1 << self.pos[cid]
            facets = tuple(self._unknown_facets(cond, bit))
            gap = self._region_gap(cid)
            if gap:
                facets = tuple(
                    facet_id for facet_id in facets if facet_id != "offering.region"
                )
            risks = [self._facet(facet_id).risk for facet_id in facets]
            if not risks:
                if gap:
                    listed |= bit
                else:
                    failed |= bit
            elif any(risk == "governance" for risk in risks):
                failed |= bit
            else:
                listed |= bit
        return 0, listed, failed

    def _region_gap(self, cid: str) -> bool:
        """True when ``cid``'s region name is known and guarantees no country."""
        fact = self.index.fact(cid, "offering.region")
        return (
            has_value(fact.state)
            and fact.value is not None
            and not guarantees_countries(fact.value)
        )

    def _region_unknowns(self, unk_bits: int) -> tuple[int, int, int]:
        listed = failed = 0
        for cid in self._ids_of(unk_bits):
            bit = 1 << self.pos[cid]
            if self._region_gap(cid):
                listed |= bit
            else:
                failed |= bit
        return 0, listed, failed

    def _admitted_rows(self, cid: str, cond: Any) -> list[Any]:
        qualifiers = cond.qualifiers or EvidenceQualifiers()
        if qualifiers.direct and not self.index.direct_for(cond.facet, self.domains):
            return []
        measured = _measurers(qualifiers.measured_by)
        rows = self.index.evidence(
            cid, cond.facet,
            measured_by=None if measured is None else set(measured),
            effort=qualifiers.effort,
            harness=qualifiers.harness,
            after=qualifiers.measured_after,
        )
        return [row for row in rows if _keep_row(row, qualifiers, measured)]

    def _admitted(self, cid: str, cond: Any) -> list[Any]:
        return [row.value for row in self._admitted_rows(cid, cond)]

    def _reference(self, cond: Compare) -> Any:
        assert isinstance(cond.value, ModelRef)
        ref = cond.value.model
        key = id(cond)
        if key in self.resolved_threshold:
            return self.resolved_threshold[key]
        try:
            if self._is_evidence(cond):
                values = self._admitted(ref, cond)
                got: Any = _MISSING if not values else _shown(values, cond.op)
            else:
                value = self._known_value(ref, cond.facet)
                got = _MISSING if value is None else value
        except KeyError:
            raise SpecError([Issue(
                render_condition(cond), ref, f"model {ref} is not in the snapshot", self.path,
            )]) from None
        self.resolved_threshold[key] = got
        return got

    def _best(self, cond: Compare) -> Any:
        """The highest value among the anchor candidates, less the margin."""
        assert isinstance(cond.value, BestRef) and self.anchor is not None
        key = id(cond)
        if key in self.resolved_threshold:
            return self.resolved_threshold[key]
        values = []
        for cid in self._ids_of(self.anchor):
            if self._is_evidence(cond):
                admitted = self._admitted(cid, cond)
                value = _shown(admitted, cond.op) if admitted else None
            else:
                value = self._known_value(cid, cond.facet)
            if _numeric(value):
                values.append(value)
        got = max(values) - cond.value.best if values else _MISSING
        self.resolved_threshold[key] = got
        return got

    def _evidence_bits(self, cond: Any, op: str, arg: Any) -> Bits:
        qualifiers = cond.qualifiers or EvidenceQualifiers()
        measured = _measurers(qualifiers.measured_by)
        indexed = getattr(self.index, "evidence_where", None)
        if indexed is not None:
            return _as_bits(indexed(
                cond.facet,
                op,
                arg,
                measured_by=None if measured is None else set(measured),
                effort=qualifiers.effort,
                harness=qualifiers.harness,
                after=qualifiers.measured_after,
                direct=qualifiers.direct,
                domains=self.domains,
            ), self.universe)
        passing = failing = 0
        for i, cid in enumerate(self.ids):
            try:
                values = self._admitted(cid, cond)
            except KeyError:
                raise SpecError([Issue(
                    render_condition(cond), cid, f"{cid} is not in the snapshot", self.path,
                )]) from None
            if op == "between":
                low, high = arg
                leg = _judge(values, lambda value: _op(">=", value, low)
                             and _op("<=", value, high))
            else:
                leg = _judge(values, lambda value: _op(op, value, arg))
            bit = 1 << i
            if leg == "pass":
                passing |= bit
            elif leg == "fail":
                failing |= bit
        return Bits(passing, failing, self.universe & ~passing & ~failing)

    def _compare(self, cond: Compare) -> Bits:
        if isinstance(cond.value, ModelRef | BestRef):
            threshold = (self._reference(cond) if isinstance(cond.value, ModelRef)
                         else self._best(cond))
            if threshold is _MISSING:
                not_applicable = 0 if self._is_evidence(cond) else self._where(
                    cond.facet, "known", None).not_applicable
                return Bits(0, 0, self.universe & ~not_applicable, not_applicable)
        else:
            threshold = cond.value
        if self._is_evidence(cond):
            return self._evidence_bits(cond, cond.op, threshold)
        return self._where(cond.facet, cond.op, threshold)

    def _window(self, cond: Window) -> Bits:
        low, high = cond.between
        if self._is_evidence(cond):
            return self._evidence_bits(cond, "between", (low, high))
        lo = self._where(cond.facet, ">=", low)
        hi = self._where(cond.facet, "<=", high)
        return bit_and(lo, hi, self.universe)

    def _set(self, cond: InSet) -> Bits:
        values = cond.in_ if cond.in_ is not None else cond.not_in
        if not values:
            raise ValueError("a set condition has no values")
        if self._is_evidence(cond):
            acc: Bits | None = None
            for value in values:
                bit = self._evidence_bits(cond, "=", value)
                acc = bit if acc is None else bit_or(acc, bit, self.universe)
            assert acc is not None
            bits = acc
        elif getattr(getattr(self._facet(cond.facet), "value_type", None), "kind", None) == "set":
            # A set-valued facet is in {a, b} when it holds a or b, and not in
            # {a, b} when it holds neither. Equality never matches a set.
            bits = self._where(cond.facet, "contains_any", list(values))
        else:
            acc: Bits | None = None
            for value in values:
                bit = self._where(cond.facet, "=", value)
                acc = bit if acc is None else bit_or(acc, bit, self.universe)
            assert acc is not None
            bits = acc
        if cond.not_in is not None:
            bits = bit_not(bits, self.universe)
        return bits

    def _known(self, cond: Known) -> Bits:
        bits = self._where(cond.known, "known", None)
        return Bits(bits.passing, self.universe & ~bits.passing & ~bits.not_applicable, 0,
                    bits.not_applicable)

    def _presented(self, cond: Any, raw: Bits) -> Bits:
        explicit = getattr(cond, "unknown", None)
        if explicit is None:
            return raw
        return _collapse(raw, explicit, self.universe)

    def _combine(self, children: Sequence[Any], op: Callable[[Bits, Bits, int], Bits]) -> Bits:
        parts: list[Bits] = []
        for child in children:
            if child.soft is not None:
                self._eval(child)
                continue
            parts.append(self._presented(child, self._eval(child)))
        if not parts:
            return Bits(self.universe, 0, 0)
        acc = parts[0]
        for part in parts[1:]:
            acc = op(acc, part, self.universe)
        return acc

    def _eval(self, cond: Any) -> Bits:
        key = id(cond)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        if isinstance(cond, Compare):
            bits = self._compare(cond)
        elif isinstance(cond, Window):
            bits = self._window(cond)
        elif isinstance(cond, InSet):
            bits = self._set(cond)
        elif isinstance(cond, Known):
            bits = self._known(cond)
        elif isinstance(cond, AnyOf):
            bits = self._combine(cond.any, bit_or)
        elif isinstance(cond, AllOf):
            bits = self._combine(cond.all, bit_and)
        elif isinstance(cond, NotOf):
            child = cond.not_
            if child.soft is not None:
                self._eval(child)
                bits = Bits(self.universe, 0, 0)
            else:
                bits = bit_not(self._presented(child, self._eval(child)), self.universe)
        else:
            raise TypeError(f"not a condition: {type(cond).__name__}")
        self.cache[key] = bits
        if getattr(cond, "soft", None) is not None:
            self._record_penalty(cond, bits)
        return bits

    def _record_penalty(self, cond: Any, raw: Bits) -> None:
        if self.fact_used is not None or self.evidence_used is not None:
            self.soft_conditions.append(cond)
        lineup = self.lineup
        self.penalties.append(SoftPenalty(
            condition=render_condition(cond),
            penalty=cond.soft.penalty,
            failing=self._ids_of(raw.failing & lineup),
            unknown=self._ids_of(raw.unknown & lineup),
            not_applicable=self._ids_of(raw.not_applicable & lineup),
        ))

    def _used(self, cond: Any, bits: int) -> None:
        """Report operands used for live rows, respecting Boolean short circuits.

        The bitset evaluator computes entire columns. Those reads alone do not
        mean an excluded row, or an unnecessary Boolean branch, affected an answer.
        """
        if not bits or (self.fact_used is None and self.evidence_used is None):
            return
        if isinstance(cond, NotOf):
            if cond.not_.soft is None:
                self._used(cond.not_, bits)
            return
        children = _children(cond)
        if children:
            for child in children:
                if child.soft is not None:
                    continue
                self._used(child, bits)
                shown = self._presented(child, self._eval(child))
                bits &= ~(shown.passing if isinstance(cond, AnyOf) else shown.failing)
                if not bits:
                    break
            return
        facet = _facet_of(cond)
        if facet is None:
            return
        owners = tuple(self._ids_of(bits))
        for cid in owners:
            self._used_operand(cid, cond, (cid,))
        if isinstance(cond, Compare):
            if isinstance(cond.value, ModelRef):
                self._used_operand(cond.value.model, cond, owners, reference=True)
            elif isinstance(cond.value, BestRef):
                values = {cid: (_shown(self._admitted(cid, cond), cond.op)
                                if self._is_evidence(cond) else self._known_value(cid, facet))
                          for cid in self._ids_of(self.anchor or 0)}
                highest = max((value for value in values.values() if _numeric(value)),
                              default=None)
                for cid, value in values.items():
                    if _numeric(value) and value == highest:
                        self._used_operand(cid, cond, owners, reference=True)

    def _used_operand(self, cid: str, cond: Any, owners: tuple[str, ...], *,
                      reference: bool = False) -> None:
        if self._is_evidence(cond):
            if self.evidence_used is not None:
                rows = self._admitted_rows(cid, cond)
                if reference:
                    selected = _shown([row.value for row in rows], cond.op)
                    if not isinstance(selected, tuple):
                        rows = [row for row in rows if row.value == selected]
                else:
                    raw = self._eval(cond)
                    bit = 1 << self.pos[cid]
                    if raw.unknown & bit:
                        rows = []
                    else:
                        passing = bool(raw.passing & bit)
                        rows = [row for row in rows
                                if self._operand_matches(cond, row.value) == passing]
                self.evidence_used(cid, rows, owners)
        elif self.fact_used is not None:
            self.fact_used(cid, _facet_of(cond), owners)

    def _operand_matches(self, cond: Any, value: Any) -> bool:
        if isinstance(cond, Compare):
            return _op(cond.op, value, self._threshold(cond))
        if isinstance(cond, Window):
            low, high = cond.between
            return _op(">=", value, low) and _op("<=", value, high)
        values = cond.in_ if cond.in_ is not None else cond.not_in
        return value in values if cond.in_ is not None else value not in values

    def _decisive(self, cond: Any, bit: int, leg: Leg) -> Any:
        if isinstance(cond, NotOf):
            child = cond.not_
            if child.soft is not None:
                return cond
            return self._decisive(child, bit, tri_not(leg))
        children = _children(cond)
        if not children:
            return cond
        for child in children:
            if child.soft is not None:
                continue
            shown = self._presented(child, self._eval(child))
            if _leg_of(shown, bit) == leg:
                return self._decisive(child, bit, leg)
        for child in children:
            if child.soft is not None:
                continue
            if self._eval(child).unknown & bit:
                return self._decisive(child, bit, "unknown")
        return cond

    def _unknown_facets(self, cond: Any, bit: int) -> Sequence[str]:
        key = id(cond)
        if key in self.unknown_leaf_facets:
            return self.unknown_leaf_facets[key]
        children = _children(cond)
        if children:
            found: list[str] = []
            for child in children:
                if child.soft is not None:
                    continue
                if self._presented(child, self._eval(child)).unknown & bit:
                    for facet_id in self._unknown_facets(child, bit):
                        if facet_id not in found:
                            found.append(facet_id)
            return found
        facet_id = _facet_of(cond)
        facets = (facet_id,) if facet_id else ()
        self.unknown_leaf_facets[key] = facets
        return facets

    def _value(self, cond: Any, cid: str) -> Any:
        if isinstance(cond, Known):
            if self._is_domain(cond.known):
                return "unknown" if self._known_value(cid, cond.known) is None else "known"
            try:
                return self.index.fact(cid, cond.known).state
            except KeyError:
                return None
        facet_id = _facet_of(cond)
        if facet_id is None:
            return None
        if self._is_evidence(cond):
            values = self._admitted(cid, cond)
            op = cond.op if isinstance(cond, Compare) else None
            return _shown(values, op) if values else None
        try:
            return self._known_value(cid, facet_id)
        except KeyError:
            return None

    def _threshold(self, cond: Any) -> Any:
        if isinstance(cond, Compare):
            if isinstance(cond.value, ModelRef):
                got = self.resolved_threshold.get(id(cond), _MISSING)
                if got is _MISSING:
                    got = self._reference(cond)
                return None if got is _MISSING else got
            if isinstance(cond.value, BestRef):
                got = self._best(cond)
                return None if got is _MISSING else got
            return cond.value
        if isinstance(cond, Window):
            return cond.between
        if isinstance(cond, InSet):
            return tuple(cond.in_ if cond.in_ is not None else cond.not_in or ())
        if isinstance(cond, Known):
            return "known"
        return None

    def _leaf_was_unknown(self, cond: Any, bit: int) -> bool:
        leaf = self._decisive(cond, bit, "fail")
        if not _is_leaf(leaf):
            leaf = self._decisive(cond, bit, "unknown")
        if not _is_leaf(leaf):
            return False
        return bool(self._eval(leaf).unknown & bit)

    def _cover(self, feasible: int, maybe: int, eliminated: int) -> None:
        if (feasible & maybe) or (feasible & eliminated) or (maybe & eliminated):
            raise RuntimeError("filter partition overlaps")
        if (feasible | maybe | eliminated) != self.universe:
            raise RuntimeError("filter partition does not cover the lineup")

    def _grain_counts(self, bits: int) -> tuple[int, int]:
        if bits in self.grain_counts:
            return self.grain_counts[bits]
        ids = self._ids_of(bits)
        found = self.grain_counts[bits] = (
            len({self.index.model_of(cid) for cid in ids}),
            sum(self.index.kind(cid) == "offering" for cid in ids),
        )
        return found

    def run(self) -> FilterResult:
        wanted = self.resolved.spec.snapshot
        if wanted != "latest" and wanted != self.index.snapshot_id:
            raise SpecError([Issue(
                None, "snapshot",
                f"spec asks for {wanted} but the snapshot is {self.index.snapshot_id}",
                "snapshot",
            )])
        sold = {self.index.model_of(cid) for cid in self.ids
                if self.index.kind(cid) == "offering"}
        represented = retired = outside = no_route = 0
        reach = self.reach
        inventory = _inventory(self.resolved.profile, self.index, self.ids)
        for i, cid in enumerate(self.ids):
            bit = 1 << i
            # A model the profile names under ``local`` keeps its self-hosted
            # row even when providers sell it (MODEL-657).
            local = (inventory is not None and cid in inventory
                     and self.index.kind(cid) == "model")
            if ((reach is not None and not reach.holds(cid))
                    or (inventory is not None and cid not in inventory)):
                outside |= bit
            elif (cid in sold and not local
                    and (reach is None or not reach.holds_bare(cid))):
                represented |= bit
            elif self._life(cid) == "retired":
                retired |= bit
            # A sold model is represented by its offerings, unless a self-host
            # reach or the profile's ``local`` list holds the bare row. A plan
            # that names the row is not one. Unknown or closed weights are
            # still not a self-host route.
            self_host = local or _self_host_bare(reach, cid)
            if (self.index.kind(cid) == "model" and not outside & bit
                    and (cid not in sold or self_host)):
                weights = self.index.fact(cid, "model.weights_openness")
                if (self.fact_used is not None
                        and (self.resolved.include_retired or not retired & bit)):
                    self.fact_used(cid, "model.weights_openness", (cid,))
                if not has_value(weights.state) or weights.value != "open_weights":
                    no_route |= bit
        eliminations: list[Elimination] = []
        if self.resolved.include_retired:
            self.lineup = self.universe & ~represented & ~outside & ~no_route
        else:
            self.lineup = self.universe & ~retired & ~represented & ~outside & ~no_route
            for cid in self._ids_of(retired):
                eliminations.append(Elimination(
                    candidate=cid, _condition=_RETIRED_CONDITION, value="retired",
                    threshold=("active", "deprecated"), facet="model.lifecycle",
                ))
        route_eliminations = no_route if self.resolved.include_retired else no_route & ~retired
        for cid in self._ids_of(route_eliminations):
            weights = self.index.fact(cid, "model.weights_openness")
            eliminations.append(Elimination(
                candidate=cid, _condition=_SELF_HOST_CONDITION,
                value=weights.value if has_value(weights.state) else None,
                threshold="open_weights", facet="model.weights_openness",
                unverified=is_missing(weights.state),
                not_applicable=does_not_apply(weights.state),
            ))
        # The inventory is the cause when it leaves no candidate. With a reach
        # also in force, only when the inventory holds no row at all: the reach
        # may be what emptied the lineup.
        inventory_empty = (inventory is not None and not self.lineup
                           and (reach is None or not inventory))
        feasible = self.lineup
        maybe = 0
        unknown_facets: dict[str, list[str]] = {}
        if reach is not None:
            for cid, facets in reach.unknown.items():
                bit = 1 << self.pos[cid]
                if feasible & bit:
                    feasible &= ~bit
                    maybe |= bit
                    unknown_facets[cid] = list(facets)
        eliminated = self.universe & ~self.lineup
        funnel: list[FunnelCount] = []
        profile = self.resolved.profile
        rules = 0 if profile is None else len(profile.rules)
        budget = 0 if budget_condition(profile) is None else 1
        self._cover(feasible, maybe, eliminated)

        # Stable: every condition without best(m) first, in the spec's order.
        ordered = sorted(enumerate(self.resolved.conditions), key=lambda pair: _has_best(pair[1]))
        for index, cond in ordered:
            if self.anchor is None and _has_best(cond):
                self.anchor = feasible
            self.path = (f"profile.rules[{index}]" if index < rules
                         else "profile.budget" if index < rules + budget
                         else f"where[{index - rules - budget}]")
            before = feasible.bit_count()
            models_before, offerings_before = self._grain_counts(feasible)
            if cond.soft is not None:
                self._eval(cond)
                funnel.append(FunnelCount(
                    cond, before, before, 0,
                    models_before, models_before, offerings_before, offerings_before,
                    0, 0,
                ))
                continue
            raw = self._eval(cond)
            if self.fact_used is not None or self.evidence_used is not None:
                self._used(cond, feasible | maybe)
            fe_pass, fe_fail, fe_na, fe_unk = _split(raw, feasible)
            _mb_pass, mb_fail, mb_na, mb_unk = _split(raw, maybe)
            fe_as_pass, fe_as_list, fe_as_fail = self._unknown_disposition(cond, fe_unk)
            _mb_as_pass, mb_as_list, mb_as_fail = self._unknown_disposition(cond, mb_unk)
            feasible = fe_pass | fe_as_pass
            new_maybe = fe_as_list
            drop = mb_fail | mb_as_fail | mb_na
            maybe = (maybe & ~drop) | new_maybe
            new_elim = fe_fail | fe_as_fail | fe_na | drop
            unverified_bits = fe_as_fail | mb_as_fail
            not_applicable_bits = fe_na | mb_na
            for cid in self._ids_of(new_maybe | mb_as_list):
                found = unknown_facets.setdefault(cid, [])
                for facet_id in self._unknown_facets(cond, 1 << self.pos[cid]):
                    if facet_id not in found:
                        found.append(facet_id)
            for cid in self._ids_of(drop):
                unknown_facets.pop(cid, None)
            for cid in self._ids_of(new_elim):
                bit = 1 << self.pos[cid]
                if not_applicable_bits & bit:
                    leaf = self._decisive(cond, bit, "not_applicable")
                    eliminations.append(Elimination(
                        candidate=cid, _condition=cond, value=None,
                        threshold=self._threshold(leaf), facet=_facet_of(leaf),
                        not_applicable=True,
                    ))
                    continue
                unverified = bool(unverified_bits & bit) or self._leaf_was_unknown(cond, bit)
                leg: Leg = "unknown" if unverified else "fail"
                leaf = self._decisive(cond, bit, leg)
                eliminations.append(Elimination(
                    candidate=cid, _condition=cond,
                    value=None if unverified else self._value(leaf, cid),
                    threshold=self._threshold(leaf),
                    facet=_facet_of(leaf),
                    unverified=unverified,
                ))
            eliminated |= new_elim
            models_after, offerings_after = self._grain_counts(feasible)
            models_maybe, offerings_maybe = self._grain_counts(new_maybe)
            funnel.append(FunnelCount(
                cond, before, feasible.bit_count(), new_maybe.bit_count(),
                models_before, models_after, offerings_before, offerings_after,
                models_maybe, offerings_maybe,
            ))
            self._cover(feasible, maybe, eliminated)

        for cond in self.soft_conditions:
            self._used(cond, feasible)
        may_qualify = tuple(
            MayQualify(cid, tuple(unknown_facets.get(cid, ())))
            for cid in self._ids_of(maybe)
        )
        deprecated = tuple(cid for cid in self.ids if self._life(cid) == "deprecated")
        return FilterResult(
            snapshot_id=self.index.snapshot_id,
            feasible=self._ids_of(feasible),
            may_qualify=may_qualify,
            funnel=tuple(funnel),
            eliminated=tuple(eliminations),
            penalties=tuple(self.penalties),
            deprecated=deprecated,
            inventory_holds_no_candidate=inventory_empty,
        )


def _split(raw: Bits, mask: int) -> tuple[int, int, int, int]:
    passing = raw.passing & mask
    failing = raw.failing & mask
    not_applicable = raw.not_applicable & mask
    unknown = mask & ~passing & ~failing & ~not_applicable
    return passing, failing, not_applicable, unknown


def apply(resolved: Resolved, index: Any, reach: Any = None, *,
          fact_used: Callable[[str, str, tuple[str, ...]], None] | None = None,
          evidence_used: Callable[[str, Sequence[Any], tuple[str, ...]], None] | None = None
          ) -> FilterResult:
    """Filter ``index`` by the resolved conditions. The same inputs give the same result.

    ``reach`` (``decision.estate.Reach``) restricts the lineup to the rows a
    caller's estate can use, and starts its ``unknown`` rows as may-qualify.

    ``fact_used`` optionally observes fact and capability operands affecting filtering or
    a surviving candidate's soft penalty, without observing whole-column reads.
    It receives the source candidate, facet and candidates relying on that operand.
    ``evidence_used`` receives the source candidate, admitted evidence rows and
    candidates relying on those rows, after applying the condition's qualifiers.
    """
    return _Run(resolved, index, reach, fact_used, evidence_used).run()
