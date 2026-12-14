"""Backward-compatible re-export of ``schema.fact_state``."""

from __future__ import annotations

from schema.fact_state import (
    AUTHORED_STATES,
    FACT_STATES,
    NOT_APPLICABLE,
    AuthoredFactState,
    FactState,
    does_not_apply,
    has_value,
    is_fact_state,
    is_missing,
    is_state,
)

__all__ = [
    "AUTHORED_STATES",
    "FACT_STATES",
    "NOT_APPLICABLE",
    "AuthoredFactState",
    "FactState",
    "does_not_apply",
    "has_value",
    "is_fact_state",
    "is_missing",
    "is_state",
]
