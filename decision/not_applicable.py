"""Which class's rules apply to a model (MODEL-638).

The class comes from two signals that must agree: the model's ``model.class`` fact
and the class its ``model_type`` is placed in. In doubt the fact applies, so one
signal alone, or two that differ, give no class.
"""

from __future__ import annotations

from api.classes import CLASS_BY_ID, class_for_model_type
from decision.fact_state import has_value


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
