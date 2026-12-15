"""Resolve a spec before filtering (MODEL-141, design §6.1).

Validate every facet against the registry, reject a free-text ``task``, and
place the inventory profile's standing rules, then its budget, in front of
``where``. The profile's inventory (``offerings`` and ``local``) is applied by
the filter to the lineup (MODEL-657).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any

from decision.contract import (
    AllOf,
    AnyOf,
    Compare,
    EvidenceQualifiers,
    FacetLookup,
    InSet,
    InventoryProfile,
    Issue,
    NotOf,
    Spec,
    SpecError,
    TASK_REASON,
    check_facets,
)
from decision.registry import facet as registry_facet


@dataclass(frozen=True)
class Resolved:
    """A spec that has passed the registry, with profile rules and budget already in front.

    ``include_retired`` is stored from the conditions present at resolution.
    Dropping a gate goes through ``without``, which recomputes it from the
    conditions that remain. A trial that only reorders or rewrites a condition
    keeps the stored value.
    """

    spec: Spec
    profile: InventoryProfile | None
    conditions: tuple[Any, ...]
    facets: FacetLookup
    objective_qualifiers: Mapping[str, EvidenceQualifiers]
    include_retired: bool = False


def without(resolved: Resolved, indexes) -> Resolved:
    """The resolved spec without those conditions, retired admission recomputed."""
    omit = frozenset(indexes)
    conditions = tuple(
        cond for index, cond in enumerate(resolved.conditions) if index not in omit
    )
    return replace(
        resolved,
        conditions=conditions,
        include_retired=any(asks_for_retired(cond) for cond in conditions),
    )


def _is_lifecycle(facet_id: str) -> bool:
    return facet_id == "lifecycle" or facet_id.endswith(".lifecycle")


def asks_for_retired(cond: Any) -> bool:
    """True when a condition admits retired models into the lineup."""
    if isinstance(cond, AnyOf | AllOf):
        children = cond.any if isinstance(cond, AnyOf) else cond.all
        return any(asks_for_retired(child) for child in children)
    if isinstance(cond, NotOf):
        return False
    if isinstance(cond, InSet) and cond.in_ is not None and _is_lifecycle(cond.facet):
        return any(value == "retired" for value in cond.in_)
    if isinstance(cond, Compare) and cond.op == "=" and _is_lifecycle(cond.facet):
        return cond.value == "retired"
    return False


#: The facet a profile's ``budget.max_cost_per_task_usd`` bounds (MODEL-657).
BUDGET_FACET = "offering.cost_per_task"


def budget_condition(profile: InventoryProfile | None) -> Compare | None:
    """``offering.cost_per_task <= <budget>``, the condition a profile's budget applies.

    It is the same condition a ``where`` list would write, so it filters, explains
    and relaxes exactly as that condition does. An infinite budget bounds nothing
    and adds no condition.
    """
    if profile is None or profile.budget is None:
        return None
    bound = profile.budget.max_cost_per_task_usd
    if bound is None or not isfinite(bound):
        return None
    value: float | int = int(bound) if bound.is_integer() and bound < 1e15 else bound
    return Compare(facet=BUDGET_FACET, op="<=", value=value)


def profile_conditions(profile: InventoryProfile | None) -> tuple[Any, ...]:
    """The conditions a profile contributes, in order: its ``rules``, then its budget."""
    if profile is None:
        return ()
    budget = budget_condition(profile)
    return tuple(profile.rules) + (() if budget is None else (budget,))


def _loaded_profile(
    spec: Spec, profiles: Mapping[str, InventoryProfile] | None,
) -> InventoryProfile | None:
    if spec.profile is None:
        return None
    if isinstance(spec.profile, InventoryProfile):
        return spec.profile
    found = None if profiles is None else profiles.get(spec.profile)
    if not isinstance(found, InventoryProfile):
        raise SpecError([Issue(
            None, "profile",
            f"profile {spec.profile} is not loaded; write it inline or pass it to resolve",
            "profile",
        )])
    return found


def resolve(
    spec: Spec,
    *,
    facets: FacetLookup | None = None,
    profiles: Mapping[str, InventoryProfile] | None = None,
) -> Resolved:
    """Validate ``spec`` and return the condition list the filter runs, rules first."""
    lookup = facets if facets is not None else registry_facet
    issues = check_facets(spec, lookup)
    profile = _loaded_profile(spec, profiles)
    if profile is not None and not isinstance(spec.profile, InventoryProfile):
        shadow = spec.model_copy(update={"profile": profile})
        issues.extend(
            issue for issue in check_facets(shadow, lookup)
            if issue.path.startswith("profile.rules")
        )
    if spec.task is not None:
        issues.append(Issue(None, "task", TASK_REASON, "task"))
    if issues:
        raise SpecError(issues)
    conditions = profile_conditions(profile) + tuple(spec.where)
    return Resolved(
        spec=spec,
        profile=profile,
        conditions=conditions,
        facets=lookup,
        objective_qualifiers=spec.optimize.qualifiers,
        include_retired=any(asks_for_retired(cond) for cond in conditions),
    )
