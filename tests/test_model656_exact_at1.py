"""MODEL-656: the checks that bind an @1 block to its logged agreement compare values exactly.

Reconfirmations, clearings, releases and retained corrections compare the served value with the
logged agreement as the proof path does (``decision.proof.value_key``): the same JSON type and
the same value, with no rounding, and a set member by member. A card hand-edited by 1e-7 no
longer matches, and ``128000`` and ``128000.0`` are two values. Every line here is synthetic.
"""

from __future__ import annotations

import copy
import json
from datetime import date

import pytest
from decision.quarantine_clearing import AttemptLog, agreement_problem, epoch_problem
from decision.stale_hold_release import since_problem

from tests import test_proof_blocking as v2_lines
from tests import test_quarantine_clearing as clearing
from tests import test_reconfirmation as reconfirmation
from tests import test_retained_correction as correction
from tests.test_proof_blocking import families, offline  # noqa: F401  (autouse fixtures)
from tests.test_reconfirmation import data  # noqa: F401  (fixture)

NEAR = 1e-7
SET_FACET = "model.input_modalities"


def _near(value):
    return value + NEAR


# --- the shared tests every binding check asks ---------------------------------------------------


def test_an_agreement_on_exactly_the_value_binds():
    attempt = clearing.agreement()
    assert agreement_problem(attempt, clearing.VALUE, clearing.FACET) is None


@pytest.mark.parametrize("value", [_near(clearing.VALUE), float(clearing.VALUE)])
def test_an_agreement_on_a_near_value_or_another_type_does_not_bind(value):
    attempt = clearing.agreement()
    assert agreement_problem(attempt, value, clearing.FACET) is not None
    # And the other way round: an agreement logged on the near value binds no exact card.
    logged = clearing.agreement(values=(value, value))
    assert agreement_problem(logged, clearing.VALUE, clearing.FACET) is not None


def test_a_set_binds_member_by_member_in_any_order():
    attempt = clearing.agreement(values=(["text", "image"], ["image", "text"]), facet=SET_FACET)
    attempt.update(agreed=True)
    assert agreement_problem(attempt, ["image", "text"], SET_FACET) is None
    for other in (["text"], ["text", "image", "video"], ["text", "Image"]):
        assert agreement_problem(attempt, other, SET_FACET) is not None, other


def test_epoch_problem_sees_a_near_agreement_or_answer_as_another_value():
    value = clearing.VALUE
    assert epoch_problem([clearing.agreement()], value, clearing.FACET) is None
    for wrong in (_near(value), float(value)):
        agreed = clearing.agreement(values=(wrong, wrong))
        assert epoch_problem([agreed], value, clearing.FACET) is not None, wrong
        incomplete = dict(clearing.agreement(values=(wrong, wrong)), complete=False,
                          agreed=None, agreed_value=None)
        assert epoch_problem([incomplete], value, clearing.FACET) is not None, wrong


def test_epoch_problem_sees_a_near_proof_as_another_value():
    small = v2_lines.SMALL
    assert epoch_problem([v2_lines.v2("filed")], small, v2_lines.FACET) is None
    for wrong in (_near(small), float(small)):
        line = v2_lines.v2("filed", (wrong, wrong))
        assert epoch_problem([line], small, v2_lines.FACET) is not None, wrong


# --- the release's condition 4 -------------------------------------------------------------------


def _log(*entries):
    return AttemptLog([json.dumps(e, sort_keys=True) for e in entries])


def test_a_release_sees_a_near_agreement_since_the_verdict_as_another_value():
    day = date(2026, 10, 1)
    value = clearing.VALUE
    exact = _log(clearing.agreement())
    assert since_problem(exact, clearing.MID, clearing.FACET, day, value) is None
    for wrong in (_near(value), float(value)):
        near = _log(clearing.agreement(values=(wrong, wrong)))
        assert since_problem(near, clearing.MID, clearing.FACET, day, value) is not None, wrong
        line = v2_lines.v2("filed", (wrong, wrong), subject=clearing.MID, facet=clearing.FACET)
        proved = _log(line)
        assert since_problem(proved, clearing.MID, clearing.FACET, day, value) is not None


# --- each check, as the build asks it ------------------------------------------------------------


def _served(index, mid, facet, value):
    shown = index.fact(mid, facet)
    return shown.state == "known" and json.dumps(shown.value) == json.dumps(value)


def test_a_clearing_serves_exactly_the_agreed_value_and_no_near_one():
    attempt = clearing.agreement()
    exact = clearing.build(clearing.cleared_row(attempt), [clearing.clearing(attempt)], [attempt])
    assert _served(exact, clearing.MID, clearing.FACET, clearing.VALUE)
    for wrong in (_near(clearing.VALUE), float(clearing.VALUE)):
        index = clearing.build(clearing.cleared_row(attempt, value=wrong),
                               [clearing.clearing(attempt)], [attempt])
        assert index.fact(clearing.MID, clearing.FACET).state != "known", wrong


def test_a_retained_correction_serves_exactly_the_agreed_value_and_no_near_one():
    attempt = correction.agreement()
    exact = correction.build(correction.corrected_row(attempt), [attempt])
    assert _served(exact, correction.MID, correction.FACET, correction.VALUE)
    for wrong in (_near(correction.VALUE), float(correction.VALUE)):
        index = correction.build(correction.corrected_row(attempt, value=wrong), [attempt])
        assert not _served(index, correction.MID, correction.FACET, wrong), wrong


def test_a_reconfirmation_binds_exactly_the_agreed_value(data):  # noqa: F811
    fact = reconfirmation._filed(data)
    assert reconfirmation.problem(data, fact) is None
    for wrong in (_near(reconfirmation.FILED), float(reconfirmation.FILED)):
        edited = copy.deepcopy(fact)
        edited["value"] = wrong
        assert reconfirmation.problem(data, edited) is not None, wrong
