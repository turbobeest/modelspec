"""The one definition of ModelSpec's fact states (MODEL-637).

A fact is in exactly one state. ``known`` is the only state that carries a
value. The list lives here so a state is added in one place.
"""

from __future__ import annotations

from typing import Literal

AUTHORED_STATES: tuple[str, ...] = (
    "known", "unknown", "not_disclosed", "requires_contract",
)
FACT_STATES: tuple[str, ...] = AUTHORED_STATES
AuthoredFactState = Literal["known", "unknown", "not_disclosed", "requires_contract"]
FactState = AuthoredFactState


def has_value(state: object) -> bool:
    """True when the state carries a value: only ``known`` does."""
    return state == "known"


def is_state(state: object, *names: str) -> bool:
    """True when ``state`` is one of ``names``; no name, or a name that is no state, is a bug."""
    if not names:
        raise ValueError("is_state needs at least one state name")
    for name in names:
        if name not in FACT_STATES:
            raise ValueError(f"{name!r} is not a fact state")
    return state in names


def is_fact_state(state: object) -> bool:
    """True when ``state`` is one of the fact states."""
    return isinstance(state, str) and state in FACT_STATES
