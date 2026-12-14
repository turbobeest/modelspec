"""Which class's rules apply to a model (MODEL-638).

The class comes from two signals that must agree: the model's ``model.class`` fact
and the class its ``model_type`` is placed in. In doubt the fact applies, so one
signal alone, or two that differ, give no class.

The words a decision and a comparison use for such a fact live here too (MODEL-639).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from schema.classes import CLASS_BY_ID, class_for_model_type
from decision.fact_state import does_not_apply, has_value

if TYPE_CHECKING:
    from decision.contract import Objective
    from decision.snapshot_loader import SnapshotIndex

#: The decide page splits an elimination's condition here; keep the two in step.
ELIMINATION_MARK = " does not apply to this model: "

#: The sentence for a fact in the state whose class the registry names no rule for.
NO_REASON_RECORDED = "no reason is recorded for this kind of model"


def _fact_class(class_state: object, class_value: object) -> str | None:
    """The class a known ``model.class`` fact names, or None."""
    if not has_value(class_state) or not isinstance(class_value, str):
        return None
    return class_value if class_value in CLASS_BY_ID else None


def rule_class(class_state: object, class_value: object, model_type: str | None) -> str | None:
    """The class id whose rules apply, only when both signals name the same class."""
    from_fact = _fact_class(class_state, class_value)
    from_type = class_for_model_type(model_type)
    return from_fact if from_fact is not None and from_fact == from_type else None


def signals_disagree(class_state: object, class_value: object, model_type: str | None) -> bool:
    """True when both signals name a class and the two differ."""
    from_fact = _fact_class(class_state, class_value)
    from_type = class_for_model_type(model_type)
    return from_fact is not None and from_type is not None and from_fact != from_type


def elimination_suffix(label: str, sentence: str) -> str:
    """What an elimination's condition ends with when its fact does not apply."""
    return f"; {label}{ELIMINATION_MARK}{sentence}."


def has_elimination_suffix(condition: str) -> bool:
    """True when ``condition`` ends with ``elimination_suffix``: its fact does not apply."""
    return ELIMINATION_MARK in condition


def preference_text(label: str) -> str:
    """Why a preference on a fact that does not apply earned no credit."""
    return f"{label} does not apply to this model, so it earned no credit for that preference."


def comparison_text(sentence: str) -> str:
    """A comparison cell for a fact that does not apply."""
    return f"Not applicable: {sentence}."


def comparison_heading(model: str) -> str:
    """The comparison page heading over the facts that do not apply to ``model``."""
    return f"Facts that do not apply to {model}"


def why_not_text(label: str, model: str, sentence: str, class_id: str | None,
                 condition: str) -> str:
    """Why ``model`` left a decision on a condition whose fact does not apply to it.

    Without ``class_id`` the sentence stops before the scoping clause it cannot name.
    """
    text = f"{label} does not apply to {model}: {sentence}. Drop the condition"
    if class_id is not None:
        text += f", or scope it with any(model.class = {class_id}; {condition})"
    return text + "."


def why_not_objective_text(label: str, model: str, sentence: str, objective: str) -> str:
    """Why ``model`` left a decision whose objective ranks on a fact that does not apply."""
    return (f"{label} does not apply to {model}: {sentence}. "
            f"The objective {objective} cannot rank it.")


def rule_class_of(snapshot: SnapshotIndex, cid: str) -> str | None:
    """The class whose rules the build applied to ``cid``'s model, or None.

    The build stores the state only when both class signals agree, so the model's served
    ``model.class`` fact names the class the build used. An offering answers through its model.
    """
    klass = snapshot.fact(snapshot.model_of(cid), "model.class")
    return _fact_class(klass.state, klass.value)


def reason_for(snapshot: SnapshotIndex, cid: str, facet_id: str) -> str | None:
    """The sentence for ``cid``'s fact when that fact does not apply; None only when it applies.

    A registry at decision time that names no rule for the model's class, or a class that is
    not known, gives ``NO_REASON_RECORDED``.
    """
    if not does_not_apply(snapshot.fact(cid, facet_id).state):
        return None
    from decision.registry import default

    rules = default().not_applicable_facts(rule_class_of(snapshot, cid))
    return rules.get(facet_id, NO_REASON_RECORDED)


def ranking_fact(objective: Objective) -> str | None:
    """The one fact ``max``, ``min`` or the first lexicographic step ranks on, else None.

    A weighted or Pareto objective ranks on no single fact and so removes no row
    (``decision.optimise``).
    """
    if objective.max or objective.min:
        return objective.max or objective.min
    if objective.lexicographic:
        first = objective.lexicographic[0]
        return first.max or first.min
    return None


def objective_cannot_rank(snapshot: SnapshotIndex, objective: Objective) -> frozenset[str]:
    """The candidates ``objective`` cannot rank, because its ranking fact does not apply to them.

    The optimiser removes exactly these rows from those it is given. Empty, without reading a
    row, when no candidate holds that fact in the state.
    """
    facet_id = ranking_fact(objective)
    return frozenset() if facet_id is None else _cannot_rank(snapshot, facet_id)


def _cannot_rank(snapshot: SnapshotIndex, facet_id: str) -> frozenset[str]:
    """The candidates ``facet_id`` does not apply to; empty, without reading a row, when none."""
    if not snapshot.ids_where(facet_id, "known", None).not_applicable:
        return frozenset()
    return frozenset(cid for cid in snapshot.candidates()
                     if does_not_apply(snapshot.fact(cid, facet_id).state))


def applies_to_none(snapshot: SnapshotIndex, facet_id: str, rows: Iterable[str]) -> bool:
    """True when ``facet_id`` does not apply to any of ``rows``, and there is a row.

    False without reading the index for a computed fact, which no rule can name
    (``decision.registry``), and without reading a row when no candidate holds the fact in
    the state.
    """
    from decision.computed import COMPUTED_FACETS

    rows = frozenset(rows)
    if not rows or facet_id in COMPUTED_FACETS:
        return False
    return rows <= _cannot_rank(snapshot, facet_id)


def set_aside_unrankable(snapshot: SnapshotIndex, objective: Objective,
                         set_aside: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """The set-aside candidates ``objective`` cannot rank, each with its ranking fact, in
    the order given.

    Empty, without reading the index, when no row is set aside, when the objective ranks on
    no single fact, or when its ranking fact is computed: a rule cannot name a computed fact
    (``decision.registry``), so no candidate holds one in the state. Otherwise empty, without
    reading a row, when no candidate holds the ranking fact in the state.
    """
    from decision.computed import COMPUTED_FACETS

    set_aside = tuple(set_aside)
    facet_id = ranking_fact(objective)
    if not set_aside or facet_id is None or facet_id in COMPUTED_FACETS:
        return ()
    cannot = _cannot_rank(snapshot, facet_id)
    return tuple((cid, facet_id) for cid in set_aside if cid in cannot)
