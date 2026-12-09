"""The one definition of the fact states (MODEL-637)."""

from __future__ import annotations

import typing

import pytest

from decision import fact_state, snapshot
from decision.fact_state import (
    AUTHORED_STATES,
    FACT_STATES,
    AuthoredFactState,
    FactState,
    has_value,
    is_fact_state,
    is_state,
)


def test_only_known_has_a_value():
    assert [s for s in FACT_STATES if has_value(s)] == ["known"]
    assert not has_value(None) and not has_value("Known")


def test_is_state_refuses_a_name_that_is_not_a_state():
    assert is_state("not_disclosed", "not_disclosed", "unknown")
    assert not is_state("known", "unknown")
    with pytest.raises(ValueError):
        is_state("known", "verified")
    with pytest.raises(ValueError):
        is_state("known")


def test_is_fact_state():
    assert all(is_fact_state(s) for s in FACT_STATES)
    assert not is_fact_state("verified") and not is_fact_state(None)


def test_the_snapshot_reads_the_one_list():
    assert snapshot.FACT_STATES is fact_state.FACT_STATES
    assert snapshot.FactState is fact_state.FactState


def test_each_literal_and_its_tuple_cannot_drift():
    assert set(typing.get_args(AuthoredFactState)) == set(AUTHORED_STATES)
    assert set(typing.get_args(FactState)) == set(FACT_STATES)
