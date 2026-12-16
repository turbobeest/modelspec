"""Run the slice-1 decision stages against one offline snapshot."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from math import inf, isfinite, ldexp, sqrt

from decision import bands as bands_module
from decision import estate as estate_module
from decision import plans as plans_module
from decision import reading as reading_module
from decision.citation import cited_records
from decision.coverage import for_spec as coverage_for_spec
from decision.by_model import build_by_model
from decision.computed import with_computed
from decision.contract import (
    CITE_ONLY_NOTICE,
    CITE_ONLY_WARNING,
    NOT_COLLECTED_WARNING,
    DEFAULT_TASK_TOKENS,
    Decision,
    Estimate,
    FacetLookup,
    InventoryProfile,
    Issue,
    MayQualify,
    ModelEvidence,
    OfferingRef,
    RefinementEstimate,
    Result,
    SeparatedAnswer,
    Spec,
    SpecError,
    TieBreakers,
    TiedAnswer,
    Truncated,
    spec_hash,
)
from decision.fact_state import has_value
from decision.filter import NO_INVENTORY_CANDIDATE, FilterResult, apply
from decision.not_applicable import (
    applies_to_none,
    objective_cannot_rank,
    set_aside_unrankable,
)
from decision.optimise import (
    NO_APPLICABLE_OBJECTIVE,
    NO_COMPLETE_OBJECTIVE_VALUES,
    OBJECTIVE_GAP_PREFIX,
    SPAN_EPSILON,
    EvidenceSelector,
    OptimisedResult,
    optimise,
)
from decision.refinements import RANKABLE, is_refinement_key, split_dimension
from decision.refinements import evidence_state as refinement_evidence_state
from decision.refinements import lineup as refinement_lineup
from decision.relax import (
    admits_rankable,
    binding_constraint,
    fewest,
    relaxable_conditions,
    single_gates,
    smallest_changes,
    task_tokens_hint,
)
from decision.resolve import Resolved, resolve
from decision.snapshot_loader import ExplanationIndex


def _objective_gap(spec: Spec, snapshot, rows: Iterable[str]) -> str:
    """``relax`` for ``rows``, which passed every hard condition and lack an objective value.

    A fact of the objective that applies to none of them is not a value they lack, so it
    is not named; ``gap_facts`` gives a reader the facts that are.
    """
    rows = frozenset(rows)
    names = [name.removeprefix("-") for name in _objective_names(spec)]
    names = [name for name in names if not applies_to_none(snapshot, name, rows)]
    named = ", ".join(names) if names else "the objective"
    return OBJECTIVE_GAP_PREFIX + named


def shared_unknowns(rows: list[set[str]]) -> list[str]:
    """The facets every row lacks, or, when none is shared, any row lacks."""
    if not rows:
        return []
    shared = set.intersection(*rows)
    return sorted(shared or set.union(*rows))


def _uncollected(status: str, filtered: FilterResult,
                 objective_unknown: Mapping[str, list[str]]) -> list[str]:
    """Facets whose missing values alone left nothing to rank (MODEL-628).

    Only for ``no_feasible``. When the gates left candidates, the objective
    values they lack; otherwise the facets that moved candidates to
    ``may_qualify``, when none passed. Nothing is inferred for an unknown, and
    nothing is ranked on one: this only names what ModelSpec has not recorded.
    """
    if status != "no_feasible":
        return []
    if filtered.feasible:
        rows = [set(names) for names in objective_unknown.values()]
    else:
        rows = [set(row.unknown) for row in filtered.may_qualify]
    return shared_unknowns(rows)


def _objective_names(spec: Spec) -> list[str]:
    objective = spec.optimize
    return (
        [objective.max]
        if objective.max
        else [objective.min]
        if objective.min
        else [step.facet for step in objective.lexicographic]
        if objective.lexicographic
        else list(objective.weights or objective.pareto)
    )


def offering_ref(snapshot, cid: str) -> OfferingRef:
    if snapshot.kind(cid) == "model":
        return OfferingRef(model=cid)
    ref = {
        key: snapshot.fact(cid, "offering." + key).value
        for key in ("provider", "region", "tier", "api_model_id", "router_slug")
    }
    if not isinstance(ref["region"], str | None):
        # A stored country set (MODEL-326) is not a name; the reference keeps the
        # region name from the offering's identity (MODEL-671).
        from decision.regions import identity_region

        ref["region"] = identity_region(cid)
    return OfferingRef(model=snapshot.model_of(cid), **ref)


def split_missing(ordered):
    """Rank only complete rows; a missing objective value is a capability unknown.

    Principle 1 of the design: unknown means may qualify, never ranked last
    and never dropped. Returns the ranked stage result and, per candidate
    without a value, the objective facets it is unknown on.
    """
    missing = set(ordered.missing)
    ranked = tuple(row for row in ordered.results if row.candidate_id not in missing)
    # A refinement is unknown when its parent is: report the parent's facet ID.
    return replace(ordered, results=ranked), {
        cid: list(dict.fromkeys(
            split_dimension(name)[0] for name in ordered.unknown.get(cid, ())
        ))
        for cid in ordered.missing}


def run_optimise(snapshot, filtered, spec, selectors, domains):
    penalties = {}
    for penalty in filtered.penalties:
        for cid in penalty.failing + penalty.unknown + penalty.not_applicable:
            penalties.setdefault(cid, {})[penalty.condition] = penalty.penalty
    return optimise(
        snapshot,
        filtered.feasible,
        spec.optimize,
        penalties=penalties,
        evidence_selectors=selectors,
        domains=domains,
    )


def refinement_keys(spec: Spec) -> list[str]:
    """The refinement keys in ``optimize.weights``, unsigned, in spec order."""
    return [key.removeprefix("-") for key in spec.optimize.weights or ()
            if is_refinement_key(key)]


def _check_refinements(spec: Spec, snapshot) -> None:
    """Refuse a refinement key the vocabulary would not offer as rankable."""
    keys = refinement_keys(spec)
    if not keys:
        return
    known = set(snapshot.refinement_keys())
    candidates = refinement_lineup(snapshot)
    issues = []
    for key in keys:
        if key not in known:
            reason = f"{key} is not a registered refinement in this snapshot"
        else:
            state, measured, of_models = refinement_evidence_state(
                snapshot, candidates, snapshot.refinement_benchmarks(key),
                snapshot.refinement_eligible_classes(key),
            )
            if state in RANKABLE:
                continue
            reason = (
                f"{key} is not rankable: evidence_state {state} "
                f"(measured on {measured} of {of_models} models); rank on "
                f"{split_dimension(key)[0]} instead"
            )
        issues.append(Issue(None, key, reason, "optimize.weights"))
    if issues:
        raise SpecError(issues)


def validate(
    spec: Spec,
    snapshot: ExplanationIndex,
    *,
    facets: FacetLookup | None = None,
    profiles: Mapping[str, InventoryProfile] | None = None,
    _identity: Spec | None = None,
) -> Resolved:
    """Run the decision stages through resolve, stopping before filtering."""
    if snapshot is None:
        raise ValueError("a loaded decision snapshot is required")
    if spec.exclude_benchmarks:
        known_benchmarks = set(snapshot.benchmark_ids())
        issues = [
            Issue(
                None,
                benchmark_id,
                "unknown benchmark ID in this snapshot",
                f"exclude_benchmarks[{index}]",
            )
            for index, benchmark_id in enumerate(spec.exclude_benchmarks)
            if benchmark_id not in known_benchmarks
        ]
        if issues:
            raise SpecError(issues)
    if spec.estate is not None:
        estate_module.check(spec.estate, snapshot)
    if spec.access is not None:
        plans_module.check_access(spec.access)
    snapshot = with_computed(snapshot, spec.task_tokens or DEFAULT_TASK_TOKENS)
    if spec.explain in ("summary", "full"):
        snapshot.require_explanation_records()
    resolved = resolve(spec, facets=facets, profiles=profiles)
    if resolved.profile is not None and isinstance(spec.profile, str):
        named_profile = (_identity or spec).model_copy(update={"profile": resolved.profile})
        try:
            named_profile._hardware_needs_one_device()
        except ValueError as exc:
            raise SpecError([Issue(None, "estate.devices", str(exc), "estate.devices")]) from None
    _check_refinements(spec, snapshot)
    return resolved


def _overlaps_raw_evidence(row, others, snapshot) -> bool:
    """Whether a selected measurement overlaps another model's interval."""
    model_id = snapshot.model_of(row.candidate_id)
    for contribution in row.contributions:
        if len(contribution.evidence) != 1:
            continue
        evidence = contribution.evidence[0]
        interval = evidence.interval
        if interval is None:
            continue
        for other in others:
            if snapshot.model_of(other.candidate_id) == model_id:
                continue
            for compared in other.contributions:
                if compared.dimension != contribution.dimension or len(compared.evidence) != 1:
                    continue
                other_evidence = compared.evidence[0]
                measurement_identity = (
                    evidence.benchmark_id,
                    evidence.version,
                    evidence.unit,
                    evidence.subcategory,
                    evidence.effort,
                    evidence.harness,
                )
                other_identity = (
                    other_evidence.benchmark_id,
                    other_evidence.version,
                    other_evidence.unit,
                    other_evidence.subcategory,
                    other_evidence.effort,
                    other_evidence.harness,
                )
                if measurement_identity != other_identity:
                    continue
                other_interval = other_evidence.interval
                if other_interval is not None and max(interval[0], other_interval[0]) <= min(
                    interval[1], other_interval[1]
                ):
                    return True
    return False


_INDEPENDENT_MEASURERS = frozenset({
    "benchmark_author",
    "independent",
    "independent_evaluator",
    "modelspec",
    "outcome_protocol",
})


def _known_number(snapshot, cid: str, facet: str) -> float | None:
    value = snapshot.fact(cid, facet)
    if (
        not has_value(value.state)
        or isinstance(value.value, bool)
        or not isinstance(value.value, int | float)
        or not isfinite(value.value)
    ):
        return None
    return float(value.value)


def _candidate_cost(snapshot, cid: str) -> float | None:
    return _known_number(snapshot, cid, "offering.cost_per_task")


def _offering_costs(snapshot) -> Callable[[OfferingRef], float | None]:
    """The task cost of any offering, by its reference; the snapshot is scanned on first use."""
    by_model: dict[str, list[str]] = {}

    def cost_of(ref: OfferingRef) -> float | None:
        if not by_model:
            for cid in snapshot.candidates():
                if snapshot.kind(cid) == "offering":
                    by_model.setdefault(snapshot.model_of(cid), []).append(cid)
        for cid in by_model.get(ref.model, ()):
            if offering_ref(snapshot, cid) == ref:
                return _candidate_cost(snapshot, cid)
        return None

    return cost_of


def _plan_price(snapshot, cid: str) -> float | None:
    return _known_number(snapshot, cid, plans_module.PRICE_MONTHLY)


def _representative_rows(
    rows: tuple[OptimisedResult, ...], snapshot, cost=_candidate_cost,
) -> list[OptimisedResult]:
    """One best offering per model, ordered by point score, cost, then model ID."""
    by_model: dict[str, list[OptimisedResult]] = {}
    for row in rows:
        if row.score is not None:
            by_model.setdefault(snapshot.model_of(row.candidate_id), []).append(row)

    representatives = []
    for model_id, choices in by_model.items():
        representatives.append(min(
            choices,
            key=lambda row: (
                -row.score,
                cost(snapshot, row.candidate_id)
                if cost(snapshot, row.candidate_id) is not None
                else inf,
                row.candidate_id,
            ),
        ))
    return sorted(
        representatives,
        key=lambda row: (
            -row.score,
            cost(snapshot, row.candidate_id)
            if cost(snapshot, row.candidate_id) is not None
            else inf,
            snapshot.model_of(row.candidate_id),
        ),
    )


def _unique_extreme(values: Mapping[str, float | None], *, highest: bool) -> str | None:
    known = {model_id: value for model_id, value in values.items() if value is not None}
    if not known or len(known) != len(values):
        return None
    extreme = (max if highest else min)(known.values())
    winners = sorted(model_id for model_id, value in known.items() if value == extreme)
    return winners[0] if len(winners) == 1 else None


def _independent_measurements(snapshot, model_id: str) -> tuple:
    records = {}
    for benchmark_id in snapshot.benchmark_ids():
        for row in snapshot.evidence(
            model_id, benchmark_id, measured_by=set(_INDEPENDENT_MEASURERS)
        ):
            if row.admitted and not row.quality_flags:
                records[row.record_id or (
                    row.benchmark_id,
                    row.version,
                    row.subcategory,
                    row.value,
                    row.effort,
                    row.harness,
                )] = row
    return tuple(records.values())


def _tie_breakers(rows: list[OptimisedResult], snapshot, cost=_candidate_cost) -> TieBreakers:
    by_model = {snapshot.model_of(row.candidate_id): row for row in rows}
    costs = {
        model_id: cost(snapshot, row.candidate_id)
        for model_id, row in by_model.items()
    }
    speeds = {
        model_id: _known_number(snapshot, row.candidate_id, "offering.speed.throughput")
        for model_id, row in by_model.items()
    }
    open_models = sorted(
        model_id
        for model_id in by_model
        if snapshot.fact(model_id, "model.weights_openness").value == "open_weights"
    )
    measurements = {
        model_id: _independent_measurements(snapshot, model_id)
        for model_id in by_model
    }
    most_measured = _unique_extreme(
        {model_id: float(len(records)) for model_id, records in measurements.items()}, highest=True)
    observe = getattr(snapshot, "observe_evidence", None)
    if most_measured is not None and observe is not None:
        observe(most_measured, measurements[most_measured])
    return TieBreakers(
        cheapest=_unique_extreme(costs, highest=False),
        open_weights=open_models[0] if len(open_models) == 1 else None,
        most_independently_measured=most_measured,
        fastest=_unique_extreme(speeds, highest=True),
    )


def _answer(rows: list[OptimisedResult], banded, snapshot, cost=_candidate_cost):
    """The best band as the model-level answer, members in point-score order."""
    if banded is None or banded.leader is None:
        return None
    best = {snapshot.model_of(row.candidate_id) for row in banded.best}
    members = [row for row in rows if snapshot.model_of(row.candidate_id) in best]
    model_ids = [snapshot.model_of(row.candidate_id) for row in members]
    if len(members) == 1:
        return SeparatedAnswer(
            kind="separated",
            members=model_ids,
            leader=model_ids[0],
            basis=bands_module.BASIS,
            tie_breakers=TieBreakers(),
            deterministic_order=model_ids,
        )
    return TiedAnswer(
        kind="tied",
        members=model_ids,
        basis=bands_module.BASIS,
        tie_breakers=_tie_breakers(members, snapshot, cost),
        deterministic_order=model_ids,
    )


def _score_distribution(row: OptimisedResult, shift: int = 0):
    """The weighted score posterior, with exact facets contributing zero variance.

    Its value, interval and spread are the score's divided by ``2**shift``
    (``bands.spread_shift``), which leaves every probability unchanged.
    """
    if row.score is None or row.score_interval is None:
        return None
    variance = 0.0
    has_capability = False
    for contribution in row.contributions:
        estimate = contribution.estimate
        normalisation = contribution.normalisation
        if estimate is None:
            continue
        has_capability = True
        if normalisation.zero_span():
            span = estimate.high - estimate.low
        else:
            low, high = normalisation.minimum, normalisation.maximum
            span = None if low is None or high is None else high - low
        if span is not None and span >= SPAN_EPSILON:
            weight = bands_module.scaled_weight(row, contribution.weight, shift)
            variance += (weight * estimate.sd / span) ** 2
    if not has_capability:
        return None
    from decision.capability import CapabilityEstimate

    return CapabilityEstimate(
        ldexp(row.score, -shift),
        ldexp(row.score_interval[0], -shift),
        ldexp(row.score_interval[1], -shift),
        sqrt(variance),
    )


def _refinement_estimate(key: str, found) -> RefinementEstimate | None:
    if found is None:
        return None
    parent, refinement = split_dimension(key)
    return RefinementEstimate(
        key=key,
        domain=parent,
        refinement=refinement,
        value=found.estimate.value,
        interval=(found.estimate.low, found.estimate.high),
        evidence_count=found.evidence_count,
    )


def _plan_routes(cid: str, snapshot, access, reach) -> list:
    """The plans that reach ``cid`` on ``access``, cheapest first (MODEL-200).

    None for a row the caller already holds: at the margin it has no
    pay-per-use cost to break even against."""
    if cid in reach.marginal:
        return []
    ref = offering_ref(snapshot, cid)
    where = f"{ref.model} through {ref.provider}" if ref.provider else ref.model
    cost = _candidate_cost(snapshot, cid)
    routes = [
        plans_module.route(reach.plans[plan_id], surface, coverage, access, cost, where,
                           bare=ref.provider is None)
        for plan_id, surface, coverage in reach.routes.get(cid, ())
    ]
    cited = getattr(snapshot, "cited_facts", None)
    if cited is not None:
        for route in routes:
            if cited(route.plan):
                route.basis += " " + CITE_ONLY_NOTICE
    return sorted(routes, key=lambda r: (r.price_monthly_usd is None,
                                         r.price_monthly_usd or 0, r.plan))


def _has_cited_records(snapshot, cid: str, reach=None) -> bool:
    if cited_records(snapshot, cid):
        return True
    if reach is None:
        return False
    if any(cited_records(snapshot, plan_id)
           for plan_id, _surface, _coverage in reach.routes.get(cid, ())):
        return True
    kind, hold_id = reach.via.get(cid, (None, None))
    return kind == "plan" and bool(cited_records(snapshot, hold_id))


class _CitationUse:
    """Observe cited facts and scores used by filtering and ranking."""

    def __init__(self, snapshot, reach=None):
        self.snapshot = snapshot
        self.reach = reach
        self.facts_used: set[str] = set()
        self.scores_used: set[str] = set()
        self._records: dict[str, frozenset[str]] = {}

    def __getattr__(self, name):
        return getattr(self.snapshot, name)

    def records(self, cid):
        if cid not in self._records:
            self._records[cid] = frozenset(cited_records(self.snapshot, cid))
        return self._records[cid]

    def fact(self, cid, facet):
        found = self.snapshot.fact(cid, facet)
        self.observe(cid, facet, found=found)
        return found

    def observe_evidence(self, cid, rows, used_by=()):
        owners = set(used_by or (cid,))
        if not owners <= self.scores_used and any(row.record_id in self.records(cid) for row in rows):
            self.scores_used.update(owners)

    def capability_estimate(self, cid, domain):
        found = self.snapshot.capability_estimate(cid, domain)
        if found is not None:
            self.observe_estimate(cid, domain)
        return found

    def refinement_estimate(self, cid, key):
        found = self.snapshot.refinement_estimate(cid, key)
        if found is not None:
            self.observe_estimate(cid, key)
        return found

    def observe_estimate(self, cid, dimension, used_by=()):
        owners = set(used_by or (cid,))
        if owners <= self.scores_used:
            return
        lookup = getattr(self.snapshot, "estimate_cited_records", None)
        if lookup is not None:
            cited = lookup(cid, dimension)
        else:
            drivers = (self.snapshot.refinement_drivers(cid, dimension)
                       if is_refinement_key(dimension)
                       else self.snapshot.capability_drivers(cid, dimension))
            cited = self.records(cid).intersection(driver.record_id for driver in drivers)
        if cited:
            self.scores_used.update(owners)

    def observe(self, cid, facet, used_by=(), *, found=None):
        owners = set(used_by or (cid,))
        if facet in self.snapshot.domain_ids():
            self.observe_estimate(cid, facet, used_by)
            return
        if owners <= self.facts_used:
            return
        cited = self.records(cid)
        if cited:
            found = self.snapshot.fact(cid, facet) if found is None else found
            if found.record_id in cited:
                self.facts_used.update(owners)
                return
            computed = self.snapshot.computed(cid, facet)
            if computed is not None and cited.intersection(computed.records):
                self.facts_used.update(owners)
                return
            if facet == "offering.cost_per_task" and computed is None:
                # A missing cited price can also remove a candidate from ranking.
                for price in ("offering.price.input", "offering.price.output"):
                    self.observe(cid, price, used_by)
        if facet == plans_module.PRICE_MONTHLY and self.reach is not None:
            for plan, _surface, _coverage in self.reach.routes.get(cid, ()):
                for record in self.records(plan):
                    if self.snapshot.record(record).get("facet") in {
                        "offering.subscription.price", "offering.subscription.billing_period",
                    }:
                        self.facts_used.update(owners)
                        return

    def shown(self, decision, ordered):
        recommended = {
            row.candidate_id for row in ordered.results
            if self.snapshot.model_of(row.candidate_id) in decision.answer.members
        } if decision.answer is not None else {
            row.candidate_id for row in ordered.results[:len(decision.results)]
        }
        models = {self.snapshot.model_of(cid) for cid in recommended}
        for row in ordered.results:
            if row.candidate_id in recommended:
                self.observe_evidence(row.candidate_id, (
                    item for contribution in row.contributions for item in contribution.evidence
                ))
        kinds = set()
        if self.facts_used.intersection(recommended | models):
            kinds.add("facts")
        if self.scores_used.intersection(recommended | models):
            kinds.add("benchmark scores")
        if any(CITE_ONLY_NOTICE in plan.basis
               for result, row in zip(decision.results, ordered.results)
               if row.candidate_id in recommended for plan in result.plans):
            kinds.add("facts")
        for result, row in zip(decision.results, ordered.results):
            if row.candidate_id in recommended and any(
                item.citation is not None
                for group in result.evidence for item in group.items
            ):
                kinds.add("benchmark scores")
        for shown, row in zip(decision.top, ordered.results):
            if row.candidate_id not in recommended:
                continue
            cited = self.records(row.candidate_id)
            if any(item.citation is not None
                   for group in shown.evidence for item in group.items):
                kinds.add("benchmark scores")
            if any(fact.record_id in cited or fact.citation is not None
                   or cited.intersection(fact.records)
                   for fact in shown.facts):
                kinds.add("facts")
            if any(cited.intersection(estimate.records) for estimate in shown.hardware_estimates):
                kinds.add("facts")
        return frozenset(kinds)


def decide(
    spec: Spec,
    snapshot: ExplanationIndex,
    *,
    facets: FacetLookup | None = None,
    profiles: Mapping[str, InventoryProfile] | None = None,
    evidence_selectors: Mapping[str, EvidenceSelector] | None = None,
    _filter_trace: Callable[[FilterResult], None] | None = None,
    comparison: bool = False,
    _validate_current: bool = True,
    _capture_evidence: tuple[str, Callable[[ModelEvidence], None]] | None = None,
    _capture_member_evidence: Callable[[list[tuple]], None] | None = None,
) -> Decision:
    """Return a reproducible decision. Explanation work is skipped at ``none``.

    ``comparison`` retains named facts for every returned candidate in the
    intermediate Decision. Ordinary full decisions still cap ``top`` at 20.

    A spec with an ``estate`` (MODEL-179) is answered twice: the unrestricted
    decision is computed as if the estate were absent, and ``with_estate``
    carries the same question over what the estate holds.

    A spec with an ``access`` (MODEL-200) is answered over the routes that
    serve it: plans whose surfaces match, pay-per-use offerings for a coding
    tool or the caller's own software, self-hosting for their own hardware.
    """
    if _validate_current:
        require_current = getattr(snapshot, "require_current", None)
        if require_current is not None:
            require_current()
    if spec.estate is None and spec.access is None:
        return _decide(
            spec, snapshot, facets=facets, profiles=profiles,
            evidence_selectors=evidence_selectors, _filter_trace=_filter_trace,
            comparison=comparison, _capture_evidence=_capture_evidence,
            _capture_member_evidence=_capture_member_evidence,
        )
    if spec.estate is not None:
        estate_module.check(spec.estate, snapshot)
    if spec.access is not None:
        plans_module.check_access(spec.access)
    catalogue = estate_module.Catalogue(snapshot)
    routes = (None if spec.access is None
              else estate_module.access_reach(catalogue, spec.access))
    if spec.estate is None:
        decision = _decide(
            spec, snapshot, facets=facets, profiles=profiles,
            evidence_selectors=evidence_selectors, _filter_trace=_filter_trace,
            comparison=comparison, _capture_evidence=_capture_evidence, _reach=routes,
            _capture_member_evidence=_capture_member_evidence,
        )
        decision.excluded_plans = list(routes.excluded_plans) if routes is not None else []
        return decision
    question = spec.model_copy(update={"estate": None})
    capture: dict = {}
    decision = _decide(
        question, snapshot, facets=facets, profiles=profiles,
        evidence_selectors=evidence_selectors, _filter_trace=_filter_trace,
        comparison=comparison, _capture_evidence=_capture_evidence, _capture=capture,
        _capture_member_evidence=_capture_member_evidence, _identity=spec, _reach=routes,
    )
    decision.excluded_plans = list(routes.excluded_plans) if routes is not None else []

    def run(reach, limit):
        trial = question.model_copy(update={"explain": "none", "limit": limit})
        seen: dict = {}
        answered = _decide(
            trial, snapshot, facets=facets, profiles=profiles,
            evidence_selectors=evidence_selectors, _reach=reach, _capture=seen,
            _relax_single=False, _identity=spec,
        )
        return estate_module.Ran(answered, seen["models"], seen["rows"], seen["computed"])

    unrestricted = estate_module.Ran(
        decision, capture["models"], capture["rows"], capture["computed"])
    decision.with_estate = estate_module.with_estate(
        spec.estate, snapshot, unrestricted, run, spec.limit, spec.access, catalogue, spec)
    reading_inputs = capture["reading_inputs"]
    if spec.estate.devices and (spec.access is None or spec.access.kind == "own_hardware"):
        reading_inputs["hardware_fit"] = True
    decision.reading = reading_module.for_decision(decision, **reading_inputs)
    return decision


def _decide(
    spec: Spec,
    snapshot: ExplanationIndex,
    *,
    facets: FacetLookup | None = None,
    profiles: Mapping[str, InventoryProfile] | None = None,
    evidence_selectors: Mapping[str, EvidenceSelector] | None = None,
    _filter_trace: Callable[[FilterResult], None] | None = None,
    comparison: bool = False,
    _capture_evidence: tuple[str, Callable[[ModelEvidence], None]] | None = None,
    _capture_member_evidence: Callable[[list[tuple]], None] | None = None,
    _reach=None,
    _capture: dict | None = None,
    _identity: Spec | None = None,
    _relax_single: bool = True,
) -> Decision:
    resolved = validate(spec, snapshot, facets=facets, profiles=profiles, _identity=_identity)
    if spec.exclude_benchmarks:
        from decision.capability import excluding_benchmarks

        snapshot = excluding_benchmarks(snapshot, spec.exclude_benchmarks)
    # Computed facets (offering.cost_per_task) depend on the spec, so the
    # remaining stages use the same per-decision view validation prepared for.
    from decision.hardware import HARDWARE_FACETS, requested_devices

    context_spec = _identity or spec
    devices = requested_devices(context_spec, resolved.conditions)
    snapshot = with_computed(
        snapshot, spec.task_tokens or DEFAULT_TASK_TOKENS,
        None if _reach is None else _reach.marginal,
        frozenset() if _reach is None else _reach.unpriced,
        None if _reach is None else _reach.plan_prices,
        devices=devices,
        scalar_device=(context_spec.estate.devices[0] if context_spec.estate is not None
                       and len(context_spec.estate.devices) == 1 else None),
        hardware_context=bool(context_spec.estate is not None and context_spec.estate.devices)
        or (context_spec.access is not None and context_spec.access.kind == "own_hardware"),
    )
    access = spec.access
    # A chat app route is paid by the month: order and break ties on the plan's price.
    tie_cost = (_plan_price if access is not None and access.kind == "chat_app"
                else _candidate_cost)
    domains = frozenset(snapshot.domain_ids())
    requested = frozenset(spec.capabilities or {})
    selectors = dict(evidence_selectors or {})
    names = _objective_names(spec)
    for signed in names:
        name = signed.removeprefix("-")
        if is_refinement_key(name):
            continue
        if resolved.facets(name).subject == "evidence" and name not in domains:
            selectors.setdefault(
                name,
                EvidenceSelector.from_qualifiers(
                    name, resolved.objective_qualifiers.get(name), domains=requested
                ),
            )
    citation_use = _CitationUse(snapshot, _reach)
    filtered = apply(resolved, snapshot, _reach, fact_used=citation_use.observe,
                     evidence_used=citation_use.observe_evidence)
    if _filter_trace is not None:
        _filter_trace(filtered)
    # A row a hard condition or the reach set aside goes too when the objective cannot rank it.
    # With no row set aside there is nothing to remove, and the seam is not run.
    unrankable = set_aside_unrankable(
        snapshot, spec.optimize, (row.candidate for row in filtered.may_qualify),
    ) if filtered.may_qualify else ()
    if unrankable:
        removed_aside = {cid for cid, _ in unrankable}
        filtered = replace(filtered, may_qualify=tuple(
            row for row in filtered.may_qualify if row.candidate not in removed_aside))
    ordered, objective_unknown = split_missing(
        run_optimise(citation_use, filtered, spec, selectors, domains)
    )
    if unrankable:
        ordered = replace(ordered, not_applicable=ordered.not_applicable + unrankable)
    digest = spec_hash(spec)
    identity = digest if _identity is None else spec_hash(_identity)
    objective_domains = [name.removeprefix("-") for name in names
                         if name.removeprefix("-") in domains]
    shown_domains = sorted(requested | set(objective_domains))
    shown_refinements = refinement_keys(spec)
    proxy_only_domains = {
        domain
        for domain in shown_domains
        if {
            directness
            for item in snapshot.capability_items.values()
            for tagged_domain, directness in item.get("domains", ())
            if tagged_domain == domain
        }
        == {"proxy"}
    }
    proxy_only_refinements = {
        key for key in shown_refinements
        if {directness for _, directness in snapshot.refinement_benchmarks(key)} == {"proxy"}
    }
    probabilities = {}
    unrounded = {}
    model_estimates = {}
    representative_rows = _representative_rows(ordered.results, citation_use, tie_cost)
    banded = None
    blend = []
    scalar = spec.optimize.lexicographic is None and spec.optimize.pareto is None
    # Scaled to stay finite; zero for ordinary weights (MODEL-661).
    spread_shift = bands_module.spread_shift(representative_rows)
    if scalar:
        from decision.capability import deterministic_probabilities, unrounded_probabilities

        for row in representative_rows:
            distribution = _score_distribution(row, spread_shift)
            if distribution is not None:
                model_estimates[snapshot.model_of(row.candidate_id)] = distribution
        probabilities = deterministic_probabilities(model_estimates)
        unrounded = unrounded_probabilities(model_estimates)
    if scalar and representative_rows and representative_rows[0].score_interval is not None:
        from decision.capability import deterministic_probabilities

        # Order the best band on the unrounded P(best); entries report it rounded (MODEL-624).
        p_best = {model_id: pair[0] for model_id, pair in unrounded.items()}
        banded = bands_module.band(
            representative_rows,
            {
                snapshot.model_of(row.candidate_id): bands_module.Distribution(
                    row.score if row.score is None else ldexp(row.score, -spread_shift),
                    sqrt(getattr(model_estimates.get(snapshot.model_of(row.candidate_id)),
                                 "sd", 0.0) ** 2
                         + bands_module.published_variance(row, spread_shift)),
                )
                for row in representative_rows
            },
            snapshot.model_of,
            p_best,
        )

        def dimension_p_best(spreads):
            return {model_id: pair[0] for model_id, pair
                    in deterministic_probabilities(spreads).items()}

        blend = bands_module.blend(ordered.results, snapshot.model_of, dimension_p_best)
    answer = _answer(representative_rows, banded, citation_use, tie_cost)

    returned_rows = ordered.results[: spec.limit]
    if _capture is not None:
        _capture["models"] = list(dict.fromkeys(
            snapshot.model_of(row.candidate_id) for row in ordered.results))
        _capture["rows"] = [row.candidate_id for row in returned_rows]
        _capture["computed"] = snapshot
    omitted_rows = ordered.results[spec.limit :]
    returned_models = {
        snapshot.model_of(row.candidate_id) for row in returned_rows
    }
    omitted_models = {
        snapshot.model_of(row.candidate_id) for row in omitted_rows
    } - returned_models
    truncated = Truncated(
        offerings=sum(snapshot.kind(row.candidate_id) == "offering" for row in omitted_rows),
        models=len(omitted_models),
    )

    def row_warnings(row, model_id):
        warnings = list(row.warnings)
        if _has_cited_records(snapshot, row.candidate_id, _reach):
            warnings.append(CITE_ONLY_WARNING)
        if row.candidate_id in filtered.deprecated:
            warnings.append("deprecated")
        if any(domain in proxy_only_domains and snapshot.capability_estimate(row.candidate_id, domain)
               for domain in shown_domains) or any(
            key in proxy_only_refinements and (found := snapshot.refinement_estimate(row.candidate_id, key))
            and found.evidence_count for key in shown_refinements
        ):
            warnings.append("proxy_evidence_only")
        current = model_estimates.get(model_id)
        if current is not None and any(
            other_id != model_id
            and max(current.low, other.low) <= min(current.high, other.high)
            for other_id, other in model_estimates.items()
        ):
            warnings.append("not_separable")
        if (
            len(names) == 1
            and _overlaps_raw_evidence(row, ordered.results, snapshot)
            and "not_separable" not in warnings
        ):
            warnings.append("not_separable")
        if (
            answer is not None
            and answer.kind == "tied"
            and model_id in answer.members
            and "not_separable" not in warnings
        ):
            warnings.append("not_separable")
        return warnings

    results = []
    model_ranks: dict[str, int] = {}
    for i, row in enumerate(returned_rows):
        model_id = snapshot.model_of(row.candidate_id)
        model_ranks.setdefault(model_id, len(model_ranks) + 1)
        stored_estimates = [
            (domain, snapshot.capability_estimate(row.candidate_id, domain))
            for domain in shown_domains
        ]
        estimates = [
            Estimate(domain=domain, value=estimate.value, interval=(estimate.low, estimate.high))
            for domain, estimate in stored_estimates
            if estimate is not None
        ]
        nested = [
            _refinement_estimate(key, snapshot.refinement_estimate(row.candidate_id, key))
            for key in shown_refinements
        ]
        nested = [estimate for estimate in nested if estimate is not None]
        warnings = row_warnings(row, model_id)
        p_best, top3 = probabilities.get(model_id, (None, None))
        plan_routes = (
            _plan_routes(row.candidate_id, snapshot, access, _reach)
            if access is not None and _reach is not None else []
        )
        results.append(Result(
            rank=i + 1,
            offering=offering_ref(citation_use, row.candidate_id),
            model_rank=model_ranks[model_id],
            cost_per_task=_candidate_cost(citation_use, row.candidate_id),
            estimates=estimates or None,
            refinement_estimates=nested or None,
            p_best=p_best,
            top3_stability=top3,
            soft_penalty=row.soft_penalty,
            warnings=warnings,
            plans=plan_routes,
        ))
    relax, relax_to, relax_task_tokens = [], [], None
    relax_single = None
    if ordered.status == "no_feasible":
        # An inventory profile that leaves no candidate is the cause: no
        # condition's removal admits a row it does not hold (MODEL-662).
        if filtered.inventory_holds_no_candidate:
            relax = [NO_INVENTORY_CANDIDATE]
        # Never the class or a requested domain: that would change the question.
        # fewest() reruns the filter without the reach, so a reach keeps the
        # condition that actually emptied this lineup. When the hard conditions
        # kept only rows the objective cannot rank, search relaxable removals
        # before falling back to NO_APPLICABLE_OBJECTIVE (MODEL-652).
        elif (not filtered.feasible or ordered.reason == NO_APPLICABLE_OBJECTIVE) and _reach is None:
            relax = fewest(resolved, snapshot, requested)
            if relax or not filtered.feasible:
                relax_to = smallest_changes(resolved, snapshot, requested)
                relax_task_tokens = task_tokens_hint(resolved, relax, relax_to, spec.task_tokens)
        # On the reach path, unify kept-rows and empty-lineup handling when the
        # objective cannot rank some models (MODEL-652): whenever removing a
        # single relaxable condition admits a rankable row, name those single
        # removals; when only removing all relaxable conditions together admits
        # one, name those relaxable conditions; fall back to
        # NO_APPLICABLE_OBJECTIVE only when no removal of one relaxable
        # condition or of all relaxable conditions together admits a rankable
        # row (and, when the hard conditions kept no row on the reach path, no
        # rankable row is left in may_qualify). A binding condition whose
        # removal admits a rankable row or no row at all is still named.
        # with_estate's probes (_relax_single=False) read only status, answer
        # and warnings, so skip the extra single_gates passes there.
        single = None
        if not relax and _reach is not None and _relax_single:
            if filtered.feasible and ordered.reason == NO_APPLICABLE_OBJECTIVE:
                single = single_gates(resolved, snapshot, requested, _reach)
                if single.gates:
                    relax = [gate.condition for gate in single.gates]
                elif single.together_admits:
                    relax = relaxable_conditions(resolved, requested)
                else:
                    relax = [NO_APPLICABLE_OBJECTIVE]
            elif not filtered.feasible:
                binding = binding_constraint(filtered.funnel, requested)
                cannot_rank = objective_cannot_rank(snapshot, spec.optimize)
                if cannot_rank and (
                    not binding
                    or not binding_constraint(
                        filtered.funnel, requested,
                        admits=lambda condition: admits_rankable(
                            resolved, snapshot, _reach, cannot_rank, condition),
                    )
                ):
                    single = single_gates(resolved, snapshot, requested, _reach)
                    if single.gates:
                        relax = [gate.condition for gate in single.gates]
                    elif single.together_admits:
                        relax = relaxable_conditions(resolved, requested)
                    elif binding and filtered.may_qualify:
                        relax = [binding]
                    elif binding:
                        relax = [NO_APPLICABLE_OBJECTIVE]
                if not relax and binding:
                    relax = [binding]
        # Only a missing value is a gap to name; NO_APPLICABLE_OBJECTIVE says itself.
        if not relax and filtered.feasible and ordered.reason == NO_COMPLETE_OBJECTIVE_VALUES:
            relax = [_objective_gap(spec, snapshot, ordered.missing)]
        # The hard conditions kept nothing and the objective removed every row they had
        # set aside, none left listed: no condition names a change that admits a row it
        # can rank.
        if not relax and not filtered.feasible and unrankable and not filtered.may_qualify:
            relax = [NO_APPLICABLE_OBJECTIVE]
        if not relax:
            relax = [ordered.reason or "no candidates in the snapshot"]
        # with_estate's probes read only status and answer: skip the extra passes.
        if _relax_single and (
            not filtered.feasible
            or (ordered.reason == NO_APPLICABLE_OBJECTIVE and relax != [NO_APPLICABLE_OBJECTIVE])
        ):
            relax_single = (single if single is not None
                            else single_gates(resolved, snapshot, requested, _reach))
    decision = Decision(
        decision_id="dec_"
        + hashlib.sha256((identity + snapshot.snapshot_id).encode()).hexdigest()[:24],
        spec_hash=identity,
        snapshot=snapshot.snapshot_id,
        signature_verified=getattr(snapshot, "signature_verified", False),
        explain=spec.explain,
        status="partial"
        if ordered.status == "answered" and filtered.may_qualify
        else ordered.status,
        answer=answer,
        bands=None if banded is None else bands_module.entries(
            banded, snapshot, lambda cid: offering_ref(snapshot, cid),
            lambda cid: _candidate_cost(snapshot, cid),
            {model_id: pair[0] for model_id, pair in probabilities.items()},
        ),
        blend=blend,
        results=results,
        relax=relax,
        relax_to=relax_to,
        relax_task_tokens=relax_task_tokens,
        relax_single=relax_single,
        may_qualify=[
            MayQualify(
                model=snapshot.model_of(cid),
                offering=offering_ref(snapshot, cid),
                unknown=unknown,
                warnings=[CITE_ONLY_WARNING] if _has_cited_records(snapshot, cid, _reach) else [],
            )
            for cid, unknown in sorted(
                [(m.candidate, list(m.unknown)) for m in filtered.may_qualify]
                + list(objective_unknown.items())
            )
        ],
        truncated=truncated,
        out_of_lineup=getattr(snapshot, "out_of_lineup", 0),
        coverage=coverage_for_spec(spec, snapshot, conditions=resolved.conditions),
    )
    uncollected = _uncollected(ordered.status, filtered, objective_unknown)
    if uncollected:
        decision.warnings.append(NOT_COLLECTED_WARNING)
    decision._uncollected = tuple(uncollected)
    decision._objective_not_applicable = (
        ordered.status == "no_feasible"
        and bool(filtered.feasible)
        and ordered.reason == NO_APPLICABLE_OBJECTIVE
    )
    from decision.explain import (
        eliminated_condition,
        named_facets,
        not_applicable_facets,
        objective_eliminations,
    )

    removed = objective_eliminations(spec.optimize, ordered)
    gone = {reason.candidate for reason in removed}
    decision._feasible_models = tuple(sorted({
        snapshot.model_of(cid) for cid in filtered.feasible if cid not in gone
    }))

    quality_dimensions = domains | set(snapshot.benchmark_ids()) | {"any"}
    quality_objective = all(split_dimension(name.removeprefix("-"))[0]
                            in quality_dimensions for name in names)
    reading_inputs = {
        "hardware_fit": (reading_module.HARDWARE_FIT in named_facets(resolved)
                         or (spec.access is not None and spec.access.kind == "own_hardware")),
        "quality_objective": quality_objective,
        "not_applied": sorted(requested - domains),
        "uncollected": uncollected,
        "hardware_estimates": bool(devices) and (
            spec.explain == "full" or bool(set(HARDWARE_FACETS) & named_facets(resolved))),
    }
    if _capture is not None:
        _capture["reading_inputs"] = reading_inputs
    decision.reading = reading_module.for_decision(decision, **reading_inputs)
    cost_of = _offering_costs(snapshot)
    named = named_facets(resolved)

    def not_applicable_of(ref: OfferingRef, also=()):
        return not_applicable_facets(snapshot, ref.model, sorted(named | set(also)))

    if spec.explain != "full":
        decision.by_model = build_by_model(decision, cost_of, not_applicable_of)
    if spec.explain != "none":
        from decision.explain import explain

        explain(
            decision, resolved, snapshot, filtered, ordered, selectors, domains,
            comparison=comparison, reach=_reach,
        )
        if spec.explain == "full":
            decision.by_model = build_by_model(decision, cost_of, not_applicable_of)
    decision._cited_record_kinds = citation_use.shown(decision, ordered)
    if decision._cited_record_kinds:
        decision.warnings.append(CITE_ONLY_WARNING)
    if _capture_evidence is not None:
        from decision.explain import contributions, domain_evidence

        model_id, sink = _capture_evidence
        snapshot.require_explanation_records()
        ranked = [(index, row) for index, row in enumerate(ordered.results, 1)
                  if snapshot.model_of(row.candidate_id) == model_id]
        candidates = [cid for cid in snapshot.candidates() if snapshot.model_of(cid) == model_id]
        position, row = ranked[0] if ranked else (None, None)
        cid = row.candidate_id if row is not None else candidates[0]
        unknown = sorted({facet for item in decision.may_qualify if item.model == model_id
                          for facet in item.unknown})
        reasons = [eliminated_condition(snapshot, item, item.condition)
                   for item in (*filtered.eliminated, *removed)
                   if snapshot.model_of(item.candidate) == model_id]
        inapplicable = named | {facet for _, facets in reasons for facet in facets}
        groups = domain_evidence(snapshot, cid, requested | set(objective_domains))
        sink(ModelEvidence(
            model=model_id, status="ranked" if ranked else "may_qualify" if unknown else "eliminated",
            offering=offering_ref(snapshot, cid), rank=position, evidence=groups,
            contributions=[] if row is None else contributions(snapshot, cid, row.contributions, groups),
            unknown=unknown, warnings=(
                row_warnings(row, model_id) if row is not None else
                [CITE_ONLY_WARNING] if _has_cited_records(snapshot, cid, _reach) else []
            ),
            reasons=sorted({condition for condition, _ in reasons}),
            not_applicable_facets=not_applicable_facets(snapshot, cid, sorted(inapplicable)),
        ))
    # Counts feed the estimate caveat on every bounded summary, including
    # explain none. A snapshot that did not retain records cannot be counted;
    # that answer keeps the no-leaderboard sentence instead of failing.
    # The summary names every model ``_subjects`` names, including a null
    # answer's ``results[0]`` and a top result that is not an answer member.
    if (
        _capture_member_evidence is not None
        and not getattr(snapshot, "explanation_rebuild_required", None)
    ):
        from decision.explain import ExplanationError, objective_member_records
        from decision.summary import _subjects

        members = () if decision.answer is None else tuple(decision.answer.members)
        model_ids: list[str] = []
        seen: set[str] = set()
        for model_id in (*members, *_subjects(decision)):
            if model_id in seen:
                continue
            seen.add(model_id)
            model_ids.append(model_id)
        if model_ids:
            best = {}
            for row in ordered.results:
                best.setdefault(snapshot.model_of(row.candidate_id), row)
            captured = []
            for model_id in model_ids:
                row = best.get(model_id)
                if row is None:
                    captured.append((model_id, [], {}))
                    continue
                try:
                    items, counts, proxy_names = objective_member_records(
                        snapshot, row.candidate_id, row.contributions, requested)
                except ExplanationError:
                    # explain none: an ExplanationError is N=0. Empty counts
                    # keep the no-leaderboard sentence. summary and full raise.
                    if spec.explain != "none":
                        raise
                    captured.append((model_id, [], {}))
                    continue
                captured.append((model_id, items, counts, proxy_names))
            _capture_member_evidence(captured)
    return decision
