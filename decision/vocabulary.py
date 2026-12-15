"""The decision vocabulary: what a spec can name, as data (MODEL-153).

The site build writes it to ``/api/decision/vocabulary.json`` beside the
decision snapshot it describes, so a client (the decide page) never carries a
list of facets or benchmarks of its own:

* ``facets``: every registered facet except the parameterised families
  (``evidence.benchmark`` and the like, whose members are the benchmarks
  below), with its label, unit, subject, value type, the condition operators
  that type admits, whether it can be an objective, and how much of the
  snapshot's lineup knows it (``known`` of ``of``), with the values or the
  range it takes there. ``of`` leaves out the models the fact does not apply
  to (MODEL-649), so it is 0 when the fact applies to no model in the lineup.
  A facet no lineup candidate knows is listed with ``known: 0``; a client should not offer it. A facet whose lineup values
  ModelSpec measured adds ``measurement``: who measured, the method and its
  URL, the workloads, how many values, the smallest sample and the window
  (MODEL-212). An unmeasured facet has no ``measurement`` key. A fact the
  registry's table says cannot exist for some model classes adds
  ``not_applicable_to``: each such class, by ID, with its label and the rule's
  sentence (MODEL-639). Any other facet has no ``not_applicable_to`` key.
* ``benchmarks``: every benchmark with verified evidence in the snapshot, with
  its name, unit, domains and directness, how many lineup models have a
  verified row (``models``), how many have one not reported by their own lab
  (``independent_models``), and the range of those values. A benchmark with
  none is not listed.
* ``domains``: every registered domain with a listed benchmark, its capability
  estimate coverage, and its benchmarks ordered for the explicit drill-down.
* ``models``: every lineup and archive model, by ID, with the ``display_name``
  and lab (``lab``, ``lab_name``) its card gives. A name the card does not
  give is ``null``; a client shows the ID, never a name made from the slug.
* ``providers``: every registered provider's display name, by ID.
* ``estate``: the IDs a spec's ``estate`` block accepts (MODEL-179):
  ``providers`` (every registered provider ID), ``plans`` (each subscription
  plan in the snapshot: ``id``, ``provider``, ``name``) and ``devices`` (every
  hardware SKU ID).
* ``coverage``: what the lineup holds, so a client can say what an empty
  answer was measured against without writing it per question. ``models`` is
  the lineup size and ``verified`` how many of those have at least one verified
  evidence row; ``as_of`` is the snapshot date. ``classes`` lists every
  registered model class (zeros included) with the same two counts and, per
  domain, how many of its models have verified evidence there. ``domains``
  lists every registered domain with how many lineup models have verified
  evidence on any benchmark tagged to it (``verified``) and on a direct one
  (``direct``).

Operators are the compact condition forms: ``=``, ``!=``, ``<``, ``<=``,
``>``, ``>=``, ``between`` (``facet in [low, high]``), ``in`` and ``not in``
(``facet in {a, b}``), and ``known`` (``known(facet)``).
"""

from __future__ import annotations

import typing
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from decision.computed import with_computed
from decision.contract import (
    CONTRACT_VERSION,
    DEFAULT_TASK_TOKENS,
    AllOf,
    AnyOf,
    Known,
    NotOf,
    TaskType,
    parse_spec,
)
from decision.coverage import class_counts, estimate_models as _estimate_models, lineup as _lineup
from decision.engine import decide
from decision.fact_state import does_not_apply, has_value
from decision.filter import _INDEPENDENT as INDEPENDENT_MEASURERS
from decision.refinements import evidence_state as refinement_evidence_state
from decision.templates import load_catalogue

VOCABULARY_VERSION = 1
MIN_FRONTIER_COVERAGE = 0.50

_ORDERED = ("=", "!=", "<", "<=", ">", ">=", "between")
OPERATORS: Mapping[str, tuple[str, ...]] = {
    "number": (*_ORDERED, "known"),
    "date": (*_ORDERED, "known"),
    "enum": ("=", "!=", "in", "not in", "known"),
    "boolean": ("=", "!=", "known"),
    "set": ("in", "not in", "known"),
    "string": ("=", "!=", "known"),
}
_LITERALS = ("unbounded", "not_offered")


class FrontierCoverageError(ValueError):
    """A domain's default basis would leave most directly measured models unranked."""


def frontier_coverage(
    snapshot: Any,
    domain_id: str,
    *,
    benchmark: str | None = None,
) -> dict[str, float | int]:
    """Coverage of one ranking basis among lineup models with direct evidence.

    With no ``benchmark``, the basis is the stored domain capability estimate.
    Passing a benchmark measures the counterfactual single-benchmark basis used
    by the page's explicit "Measured by" drill-down.
    """
    lineup = _lineup(snapshot)
    by_model: dict[str, list[str]] = {}
    for candidate in lineup:
        by_model.setdefault(snapshot.model_of(candidate), []).append(candidate)
    direct_benchmarks = {
        benchmark_id
        for benchmark_id, tags in snapshot.benchmark_domain_tags().items()
        if (domain_id, "direct") in tags
    }
    direct = {
        model_id
        for model_id, candidates in by_model.items()
        if any(
            row.admitted and row.benchmark_id in direct_benchmarks
            for candidate in candidates
            for row in snapshot.evidence_for_domain(candidate, domain_id)
        )
    }
    if benchmark is None:
        ranked = {
            model_id
            for model_id in direct
            if any(
                snapshot.capability_estimate(candidate, domain_id) is not None
                for candidate in by_model[model_id]
            )
        }
    else:
        ranked = {
            model_id
            for model_id in direct
            if any(
                row.admitted
                for candidate in by_model[model_id]
                for row in snapshot.evidence(candidate, benchmark)
            )
        }
    ratio = len(ranked) / len(direct) if direct else 1.0
    return {"ranked": len(ranked), "direct": len(direct), "ratio": ratio}


def _estimate_benchmarks(snapshot: Any, domain_id: str) -> list[str]:
    """Benchmarks that actually drive stored lineup estimates for a domain."""
    return sorted({
        driver.benchmark_id
        for candidate in _lineup(snapshot)
        for driver in snapshot.capability_drivers(candidate, domain_id)
    })


def require_frontier_coverage(
    snapshot: Any,
    domain_id: str,
    *,
    benchmark: str | None = None,
) -> dict[str, float | int]:
    """Fail when a proposed default basis ranks less than half the frontier."""
    coverage = frontier_coverage(snapshot, domain_id, benchmark=benchmark)
    if coverage["direct"] and coverage["ratio"] < MIN_FRONTIER_COVERAGE:
        basis = benchmark or f"{domain_id} capability estimate"
        raise FrontierCoverageError(
            f"{domain_id}: default basis {basis} ranks {coverage['ranked']} of "
            f"{coverage['direct']} lineup models with direct evidence "
            f"({coverage['ratio']:.1%}); minimum is {MIN_FRONTIER_COVERAGE:.0%}"
        )
    return coverage


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _facet_row(facet: Any, snapshot: Any, subjects: Iterable[str], unit_definition: str | None,
               ) -> dict[str, Any]:
    kind = facet.value_type.kind
    subjects = list(subjects)
    values: list[Any] = []
    measured: list[Mapping[str, Any]] = []
    applies = 0
    for cid in subjects:
        fact = snapshot.fact(cid, facet.id)
        applies += not does_not_apply(fact.state)
        if has_value(fact.state) and fact.value is not None:
            values.append(fact.value)
            if fact.measurement is not None:
                measured.append(fact.measurement)
    row: dict[str, Any] = {
        "id": facet.id,
        "label": facet.label or facet.id,
        "definition": facet.definition,
        "subject": facet.subject,
        "value_type": kind,
        "unit": facet.unit,
        "unit_definition": unit_definition,
        "operators": list(OPERATORS[kind]),
        "objective": kind == "number",
        "preference": (
            {"kind": "continuous", "directions": ["max", "min"], "threshold": "where"}
            if kind == "number"
            else {
                "kind": "value",
                "term": {
                    "prefer": "boolean value" if kind == "boolean" else "enum value",
                    "weight": "positive number",
                },
            }
            if kind in ("boolean", "enum")
            else None
        ),
        "risk": facet.risk,
        "computed_by": facet.computed_by,
        "known": len(values),
        "of": applies,
    }
    if kind == "number":
        numbers = [n for n in map(_number, values) if n is not None]
        row["range"] = {"min": min(numbers), "max": max(numbers)} if numbers else None
    elif kind == "date":
        dates = sorted(str(v) for v in values)
        row["range"] = {"min": dates[0], "max": dates[-1]} if dates else None
    if measured:
        row["measurement"] = _measurement_summary(measured)
    if kind == "number":
        literals = sorted({v for v in values if v in _LITERALS})
        if literals:
            row["literals"] = literals
    elif kind in ("enum", "boolean", "set"):
        counts: Counter[Any] = Counter()
        for value in values:
            counts.update(set(value) if isinstance(value, list) else {value})
        row["values"] = [
            {"value": v, "count": counts[v],
             **({"label": label} if isinstance(v, str) and (label := facet.value_label(v))
                else {})}
            for v in sorted(counts, key=lambda v: (str(type(v)), str(v)))]
    return row


def _not_applicable_to(registry: Any) -> dict[str, list[dict[str, str]]]:
    """Facet id to the classes the fact does not apply to, by class id, each with its label
    and the rule's sentence (MODEL-639). A fact the table names for no class is absent."""
    klass = registry.facet("model.class")
    rows: dict[str, list[dict[str, str]]] = {}
    for class_id in sorted(registry.allowed_values(klass) or ()):
        for facet_id, reason in registry.not_applicable_facts(class_id).items():
            rows.setdefault(facet_id, []).append({
                "class": class_id, "label": klass.value_label(class_id) or class_id,
                "reason": reason})
    return rows


def _measurement_summary(blocks: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Who measured a facet's lineup values, by which method, and how thinly (MODEL-212)."""
    methods = sorted({(b["method"], str(b["method_url"])) for b in blocks})
    return {
        "measured_by": sorted({b["measured_by"] for b in blocks}),
        "methods": [{"id": m, "url": url} for m, url in methods],
        "workloads": sorted({b["workload"] for b in blocks}),
        "measured": len(blocks),
        "min_n": min(b["n"] for b in blocks),
        "window": {"start": min(b["window"]["start"] for b in blocks),
                   "end": max(b["window"]["end"] for b in blocks)},
    }


def _benchmark_rows(snapshot: Any, lineup: list[str], pages: Mapping[str, Mapping[str, Any]],
                    ) -> list[dict[str, Any]]:
    tags = snapshot.benchmark_domain_tags()
    rows = []
    for benchmark in snapshot.benchmark_ids():
        models: set[str] = set()
        independent: set[str] = set()
        units: Counter[str] = Counter()
        scores: list[float] = []
        for cid in lineup:
            found = [e for e in snapshot.evidence(cid, benchmark) if e.admitted]
            if found:
                models.add(snapshot.model_of(cid))
                units.update(e.unit for e in found if e.unit)
                scores.extend(e.value for e in found)
            if any(e.measured_by in INDEPENDENT_MEASURERS for e in found):
                independent.add(snapshot.model_of(cid))
        if not models:
            continue
        page = pages.get(benchmark) or {}
        metric = page.get("metric") or {}
        unit = sorted(units.items(), key=lambda item: (-item[1], item[0]))[0][0] if units else None
        rows.append({
            "id": benchmark,
            "name": str(page.get("name") or benchmark),
            "unit": unit,
            "higher_is_better": metric.get("direction", "higher_is_better") != "lower_is_better",
            "models": len(models),
            "independent_models": len(independent),
            "range": {"min": min(scores), "max": max(scores)},
            "domains": [{"id": d, "directness": k} for d, k in tags.get(benchmark, ())],
        })
    return rows


def _refinement_rows(snapshot: Any, lineup: list[str], pages: Mapping[str, Mapping[str, Any]],
                     registry: Any) -> list[dict[str, Any]]:
    tags_by_refinement: dict[str, list[dict[str, str]]] = {}
    for benchmark_id, page in pages.items():
        raw_tags = page.get("refinements") if isinstance(page, Mapping) else None
        if not isinstance(raw_tags, list):
            continue
        for raw in raw_tags:
            if not isinstance(raw, Mapping):
                continue
            id_, directness = raw.get("id"), raw.get("directness")
            if isinstance(id_, str) and directness in ("direct", "proxy"):
                tags_by_refinement.setdefault(id_, []).append({
                    "id": str(benchmark_id),
                    "directness": str(directness),
                })

    rows = []
    for refinement in registry.refinements():
        benchmark_tags = sorted(
            tags_by_refinement.get(refinement.id, []),
            key=lambda tag: (tag["id"], tag["directness"]),
        )
        evidence_state, measured, of_models = refinement_evidence_state(
            snapshot,
            lineup,
            [(tag["id"], tag["directness"]) for tag in benchmark_tags],
            refinement.eligible_classes,
        )
        rows.append({
            "id": refinement.id,
            "parent_domain": refinement.parent_domain,
            "kind": refinement.kind,
            "name": refinement.name,
            "definition": refinement.definition,
            "evidence_state": evidence_state,
            "measured_models": measured,
            "of_models": of_models,
            "benchmarks": benchmark_tags,
            "weight_key": refinement.weight_key,
        })
    return rows


def _model_rows(snapshot: Any, cards: Mapping[str, Mapping[str, Any]],
                ) -> dict[str, dict[str, Any]]:
    rows = {}
    candidates_by_model: dict[str, str] = {}
    for cid in snapshot.candidates():
        candidates_by_model.setdefault(snapshot.model_of(cid), cid)
    for mid, cid in sorted(candidates_by_model.items()):
        card = cards.get(mid) or {}
        rows[mid] = {
            "display_name": card.get("display_name") or None,
            "lab": card.get("provider") or mid.split("/", 1)[0],
            "lab_name": card.get("provider_display") or None,
            "class": snapshot.fact(cid, "model.class").value,
        }
    return rows


def _coverage(snapshot: Any, lineup: list[str], registry: Any) -> dict[str, Any]:
    counts = class_counts(snapshot)
    tags = snapshot.benchmark_domain_tags()
    class_of: dict[str, Any] = {}
    for cid in lineup:
        if snapshot.kind(cid) == "model":
            class_of[snapshot.model_of(cid)] = snapshot.fact(cid, "model.class").value
    verified: dict[str, set[str]] = {}  # model -> benchmarks with a verified row
    for cid in lineup:
        for benchmark in snapshot.benchmark_ids():
            if any(e.verified for e in snapshot.evidence(cid, benchmark)):
                verified.setdefault(snapshot.model_of(cid), set()).add(benchmark)

    def in_domain(mid: str, domain: str, *, direct: bool = False) -> bool:
        return any(d == domain and (not direct or k == "direct")
                   for b in verified.get(mid, ()) for d, k in tags.get(b, ()))

    domains = registry.domains()
    classes = []
    for class_id in sorted(registry.allowed_values(registry.facet("model.class")) or ()):
        members = [mid for mid, cls in class_of.items() if cls == class_id]
        per_domain = [{"id": d.id, "verified": n} for d in domains
                      if (n := sum(in_domain(mid, d.id) for mid in members))]
        classes.append({
            "id": class_id,
            "models": counts[class_id],
            "verified": sum(mid in verified for mid in members),
            "domains": sorted(per_domain, key=lambda row: (-row["verified"], row["id"])),
        })
    return {
        "as_of": snapshot.as_of.isoformat() if snapshot.as_of else None,
        "models": len(class_of),
        "verified": sum(mid in verified for mid in class_of),
        "classes": classes,
        "domains": [{
            "id": d.id,
            "name": d.name,
            "verified": sum(in_domain(mid, d.id) for mid in class_of),
            "direct": sum(in_domain(mid, d.id, direct=True) for mid in class_of),
        } for d in domains],
    }


def _condition_facet(condition: Any) -> str | None:
    if isinstance(condition, (AnyOf, AllOf)):
        children = condition.any if isinstance(condition, AnyOf) else condition.all
        facets = {_condition_facet(child) for child in children}
        return facets.pop() if len(facets) == 1 else None
    if isinstance(condition, NotOf):
        return _condition_facet(condition.not_)
    return condition.known if isinstance(condition, Known) else condition.facet


def _unavailable_reason(
    decision: Any, funnel: Iterable[Any], category: str, registry: Any
) -> str:
    """Describe the decision stage that left a template without an answer."""
    for step in funnel:
        if step.after or step.may_qualify:
            continue
        facet_id = _condition_facet(step._condition)
        facet = registry.facet(facet_id) if facet_id else None
        subject = facet.subject if facet else "candidate"
        label = facet.label if facet and facet.label else step.condition
        if category == "regional" and facet_id == "offering.region":
            label = "Inference region in the EU"
        before = step.offerings_before if subject == "offering" else step.models_before
        noun = subject if before == 1 else f"{subject}s"
        return f"No {subject} passes: {label} — 0 of {before} {noun}"
    if decision.relax_to:
        change = decision.relax_to[0]
        return f"No feasible result; relax {change.condition} to {change.relaxed}."
    if decision.relax:
        return f"No feasible result; relax {decision.relax[0]}."
    return "No feasible result."


def _unknown_reason(may_qualify: Iterable[Any], registry: Any) -> str:
    """Why every candidate only may qualify: the facet most of them lack."""
    rows = list(may_qualify)
    counts = Counter(facet for row in rows for facet in row.unknown)
    if not counts:
        return f"No ranked result yet — {len(rows)} candidates may qualify"
    facet_id, missing = counts.most_common(1)[0]
    facet = registry.facet(facet_id)
    label = facet.label or facet_id
    subject = facet.subject
    noun = subject if missing == 1 else f"{subject}s"
    return (f"No {subject} has a known {label} yet — {missing} {noun} may qualify "
            f"once it is published")


def _template_rows(snapshot: Any, registry: Any, templates: list[dict[str, Any]],
                   ) -> list[dict[str, Any]]:
    """Templates plus answerability at the snapshot's build date."""
    rows = []
    for template in templates:
        spec = parse_spec(template["spec"] | {"explain": "none"}, facets=registry.facet)
        trace = []
        decision = decide(spec, snapshot, facets=registry.facet, _filter_trace=trace.append,
                          _validate_current=False)
        # A starting point must rank something: a decision whose candidates all
        # only may qualify has no answer to show (MODEL-204).
        available = bool(decision.results)
        if available:
            reason = None
        elif decision.may_qualify:
            reason = _unknown_reason(decision.may_qualify, registry)
        else:
            reason = _unavailable_reason(decision, trace[0].funnel, template["category"], registry)
        rows.append(template | {"available": available, "unavailable_reason": reason})
    return rows


def _plan_record(plan: Any) -> dict[str, Any]:
    """A plan as the engine reads it (MODEL-200): each part null when not known."""
    return {
        "id": plan.id, "provider": plan.provider, "name": plan.name,
        **({"availability": plan.availability} if plan.availability is not None else {}),
        "price": None if plan.price is None else plan.price.model_dump(mode="json"),
        "surfaces": None if plan.surfaces is None else sorted(plan.surfaces),
        "coverage": None if plan.coverage is None else [
            entry.model_dump(mode="json") for entry in plan.coverage],
        "allowance": plan.allowance.model_dump(mode="json"),
    }


def _estate_ids(snapshot: Any, registry: Any) -> dict[str, Any]:
    from decision.contract import CITE_ONLY_WARNING
    from decision.plans import AVAILABILITY, load_plans

    fits = registry.allowed_values(registry.facet("model.fits_hardware")) or frozenset()
    plans = load_plans(snapshot, registry)
    plan_records = [_plan_record(plans[plan_id]) for plan_id in sorted(plans)]
    cited = getattr(snapshot, "cited_facts", None)
    if cited is not None:
        for plan in plan_records:
            citations = {
                record["facet"]: record["citation"]
                for rid in cited(plan["id"])
                for record in [snapshot.record(rid)]
            }
            if citations:
                plan["citations"] = citations
                plan["warnings"] = [CITE_ONLY_WARNING]
    availability = registry.facet(AVAILABILITY)
    return {
        "providers": sorted(p.id for p in registry.providers()),
        "plans": plan_records,
        "devices": sorted(fits),
        "plan_facets": [{
            "id": availability.id, "name": availability.label,
            "definition": availability.definition, "value_type": availability.value_type.kind,
            "allowed_values": sorted(registry.allowed_values(availability)),
            "addressable": False,
        }],
    }


def build_vocabulary(snapshot: Any, *, pages: Mapping[str, Mapping[str, Any]] | None = None,
                     registry: Any = None, cards: Mapping[str, Mapping[str, Any]] | None = None,
                     enforce_frontier_coverage: bool = False,
                     ) -> dict[str, Any]:
    """The vocabulary of ``snapshot``. ``pages`` maps benchmark IDs to their page
    front matter (for names and metric direction); ``cards`` maps model IDs to
    their card front matter (for display and lab names); ``registry`` defaults
    to the repository's own. Load ``snapshot`` with its archive to name
    archived models too."""
    if registry is None:
        from decision.registry import default

        registry = default()
    view = with_computed(snapshot, DEFAULT_TASK_TOKENS)
    lineup = _lineup(view)
    by_kind = {kind: [cid for cid in lineup if view.kind(cid) == kind]
               for kind in ("model", "offering")}
    not_applicable = _not_applicable_to(registry)
    facets = []
    for facet in registry.facets():
        # offering.plan.price_monthly exists only for a spec with access (MODEL-200).
        if not facet.addressable or facet.id.startswith("offering.plan."):
            continue
        if facet.parameter is not None:
            continue
        unit = registry.unit(facet.unit).definition if facet.unit else None
        row = _facet_row(facet, view, by_kind[facet.subject], unit)
        if facet.better is not None:
            # MODEL-297: which way is better, so Prefer minimises a price.
            row["better"] = facet.better
        allowed = registry.allowed_values(facet)
        if allowed is not None or facet.value_type.kind == "boolean":
            row["allowed_values"] = [True, False] if facet.value_type.kind == "boolean" else sorted(allowed)
        if facet.id in not_applicable:
            row["not_applicable_to"] = not_applicable[facet.id]
        facets.append(row)
    benchmarks = _benchmark_rows(view, lineup, pages or {})
    covered = {row["id"]: row for row in benchmarks}
    domains = []
    for domain in registry.domains():
        members = [b for b in covered.values()
                   if any(tag["id"] == domain.id for tag in b["domains"])]
        if not members:
            continue

        estimate_coverage = (
            require_frontier_coverage(snapshot, domain.id)
            if enforce_frontier_coverage
            else frontier_coverage(snapshot, domain.id)
        )

        # The registry preference leads the explicit drill-down only when it
        # has verified lineup evidence. The domain estimate remains default.
        default = (domain.default_benchmark
                   if any(b["id"] == domain.default_benchmark and b["models"] > 0
                          for b in members) else None)

        def order(row: Mapping[str, Any], domain_id: str = domain.id,
                  default: str | None = default) -> tuple[Any, ...]:
            direct = any(t == {"id": domain_id, "directness": "direct"} for t in row["domains"])
            return (row["id"] != default, not direct, -row["models"], row["id"])

        domains.append({
            "id": domain.id,
            "name": domain.name,
            "proxy_only": domain.proxy_only,
            "default_basis": "capability_estimate",
            "estimate_models": _estimate_models(snapshot, domain.id),
            "estimate_benchmarks": _estimate_benchmarks(snapshot, domain.id),
            "direct_models": estimate_coverage["direct"],
            # Kept only to preselect the explicit benchmark drill-down. It is
            # never the domain's default ranking basis.
            "default_benchmark": default,
            "benchmarks": [row["id"] for row in sorted(members, key=order)],
        })
    coverage = _coverage(view, lineup, registry)
    catalogue = load_catalogue(registry=registry)
    refinements = _refinement_rows(view, lineup, pages or {}, registry)
    return {
        "vocabulary_version": VOCABULARY_VERSION,
        "contract_version": CONTRACT_VERSION,
        "snapshot": snapshot.snapshot_id,
        "default_task_tokens": {"input": DEFAULT_TASK_TOKENS.input,
                                "output": DEFAULT_TASK_TOKENS.output},
        "task_types": list(typing.get_args(TaskType)),
        "facets": facets,
        "benchmarks": benchmarks,
        "domains": domains,
        "refinements": refinements,
        "models": _model_rows(view, cards or {}),
        "providers": {p.id: p.name for p in registry.providers()},
        # Subscription-only vendors (MODEL-205): they name plans, never a
        # pay-per-use account, so they are kept out of ``providers``.
        "vendors": {v.id: v.name for v in registry.vendors()},
        "estate": _estate_ids(snapshot, registry),
        "coverage": coverage,
        "template_categories": catalogue["categories"],
        "template_tiers": catalogue["tiers"],
        "templates": _template_rows(snapshot, registry, catalogue["templates"]),
    }
