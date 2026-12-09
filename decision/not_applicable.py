"""Which class's rules apply to a model (MODEL-638).

The class comes from two signals that must agree: the model's ``model.class`` fact
and the class its ``model_type`` is placed in. In doubt the fact applies, so one
signal alone, or two that differ, give no class.

The words a decision and a comparison use for such a fact live here too (MODEL-639).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from api.classes import CLASS_BY_ID, class_for_model_type
from decision.fact_state import does_not_apply, has_value

if TYPE_CHECKING:
    from decision.snapshot import SnapshotIndex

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


def preference_text(label: str) -> str:
    """Why a preference on a fact that does not apply earned no credit."""
    return f"{label} does not apply to this model, so it earned no credit for that preference."


def comparison_text(sentence: str) -> str:
    """A comparison cell for a fact that does not apply."""
    return f"Not applicable: {sentence}."


def reason_for(snapshot: SnapshotIndex, cid: str, facet_id: str) -> str | None:
    """The sentence for ``cid``'s fact when that fact does not apply; None only when it applies.

    The build stores the state only when both class signals agree, so the model's served
    ``model.class`` fact names the class the build used. An offering answers through its model.
    A registry at decision time that names no rule for that class, or a class that is not
    known, gives ``NO_REASON_RECORDED``.
    """
    if not does_not_apply(snapshot.fact(cid, facet_id).state):
        return None
    from decision.registry import default

    klass = snapshot.fact(snapshot.model_of(cid), "model.class")
    rules = default().not_applicable_facts(_fact_class(klass.state, klass.value))
    return rules.get(facet_id, NO_REASON_RECORDED)
