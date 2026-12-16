"""MODEL-656: the checks that bind an @1 block to its logged agreement compare values exactly.

Reconfirmations, clearings, releases and retained corrections and confirmations compare the
served value with the logged agreement by one spelling (``quarantine_clearing._canonical``): a
number by its exact value with no rounding, whether JSON writes it as an integer or a float (the
owner's ruling: the @1 readers' answers keep their number type, so ``128000.0`` from two readers
is an agreement on a card filed as ``128000``); a boolean never as a number; a string exactly; a
set member by member. A card hand-edited by 1e-7 no longer matches. Every line is synthetic.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime

import pytest
from decision.cited_reader import ATTEMPTS_FILE
from decision.quarantine_clearing import (
    AttemptLog,
    _canonical,
    agreement_problem,
    epoch_problem,
    verdict_sha256,
)
from decision.reconfirmation import filed
from decision.retained_correction import confirmation_problem
from decision.stale_hold_release import release_problem, since_problem

from tests import test_held_list as held_list_tests
from tests import test_model603_verify_gate as release
from tests import test_proof_blocking as v2_lines
from tests import test_quarantine_clearing as clearing
from tests import test_reconfirmation as reconfirmation
from tests import test_retained_clearing as confirmation
from tests import test_retained_correction as correction
from tests.test_proof_blocking import families, offline  # noqa: F401  (autouse fixtures)
from tests.test_reconfirmation import data  # noqa: F401  (fixture)

NEAR = 1e-7
SET_FACET = "model.input_modalities"


def _near(value):
    return value + NEAR


def _served(index, mid, facet, value):
    shown = index.fact(mid, facet)
    return shown.state == "known" and shown.value == value


# --- the one spelling --------------------------------------------------------------------------


def test_a_number_is_its_exact_value_whatever_its_json_type():
    facet = clearing.FACET
    assert _canonical(128000, facet) == _canonical(128000.0, facet)
    assert _canonical(128000, facet) != _canonical(128000.0000004, facet)
    assert _canonical(128000.5, facet) == _canonical(128000.5, facet)
    assert _canonical(128000.5, facet) != _canonical(128000.5000001, facet)
    assert _canonical(1, facet) != _canonical(True, facet)
    assert _canonical(1.0, facet) != _canonical(True, facet)
    assert _canonical(0, facet) != _canonical(False, facet)
    assert _canonical("128000", facet) != _canonical(128000, facet)


def test_a_set_is_its_members_in_any_order():
    assert _canonical(["text", "image"], SET_FACET) == _canonical(["image", "text"], SET_FACET)
    assert _canonical(["text", "image"], SET_FACET) != _canonical(["text"], SET_FACET)
    assert _canonical(["text", "image"], SET_FACET) != _canonical(["text", "Image"], SET_FACET)


# --- the shared tests every binding check asks --------------------------------------------------


def test_an_agreement_binds_its_exact_value_in_either_number_type():
    value = clearing.VALUE
    assert agreement_problem(clearing.agreement(), value, clearing.FACET) is None
    as_floats = clearing.agreement(values=(float(value), float(value)))
    assert agreement_problem(as_floats, value, clearing.FACET) is None
    assert agreement_problem(clearing.agreement(), float(value), clearing.FACET) is None


def test_an_agreement_on_a_near_value_does_not_bind():
    near = _near(clearing.VALUE)
    assert agreement_problem(clearing.agreement(), near, clearing.FACET) is not None
    logged = clearing.agreement(values=(near, near))
    assert agreement_problem(logged, clearing.VALUE, clearing.FACET) is not None


def test_a_boolean_agreement_never_binds_a_number():
    logged = clearing.agreement(values=(True, True))
    assert agreement_problem(logged, 1, clearing.FACET) is not None
    assert agreement_problem(clearing.agreement(values=(1, 1)), True, clearing.FACET) is not None


def test_a_set_agreement_binds_member_by_member_in_any_order():
    attempt = clearing.agreement(values=(["text", "image"], ["image", "text"]), facet=SET_FACET)
    attempt.update(agreed=True)
    assert agreement_problem(attempt, ["image", "text"], SET_FACET) is None
    for other in (["text"], ["text", "image", "video"], ["text", "Image"]):
        assert agreement_problem(attempt, other, SET_FACET) is not None, other


def test_epoch_problem_sees_a_near_agreement_or_answer_as_another_value():
    value = clearing.VALUE
    for same in (value, float(value)):
        assert epoch_problem([clearing.agreement(values=(same, same))], value,
                             clearing.FACET) is None
    wrong = _near(value)
    agreed = clearing.agreement(values=(wrong, wrong))
    assert epoch_problem([agreed], value, clearing.FACET) is not None
    incomplete = dict(agreed, complete=False, agreed=None, agreed_value=None)
    assert epoch_problem([incomplete], value, clearing.FACET) is not None


def test_epoch_problem_sees_a_near_proof_as_another_value():
    small = v2_lines.SMALL
    for same in (small, float(small)):
        assert epoch_problem([v2_lines.v2("filed", (same, same))], small,
                             v2_lines.FACET) is None
    near = _near(small)
    line = v2_lines.v2("filed", (near, near))
    assert epoch_problem([line], small, v2_lines.FACET) is not None


# --- the release's condition 4 -------------------------------------------------------------------


def _log(*entries):
    return AttemptLog([json.dumps(e, sort_keys=True) for e in entries])


def test_a_release_sees_a_near_agreement_since_the_verdict_as_another_value():
    day, value = date(2026, 10, 1), clearing.VALUE
    for same in (value, float(value)):
        log = _log(clearing.agreement(values=(same, same)))
        assert since_problem(log, clearing.MID, clearing.FACET, day, value) is None
        proved = _log(v2_lines.v2("filed", (same, same), subject=clearing.MID,
                                  facet=clearing.FACET))
        assert since_problem(proved, clearing.MID, clearing.FACET, day, value) is None
    near = _near(value)
    assert since_problem(_log(clearing.agreement(values=(near, near))), clearing.MID,
                         clearing.FACET, day, value) is not None
    proved = _log(v2_lines.v2("filed", (near, near), subject=clearing.MID, facet=clearing.FACET))
    assert since_problem(proved, clearing.MID, clearing.FACET, day, value) is not None


def test_a_split_is_set_aside_only_by_a_reread_on_exactly_the_released_value():
    # ``stale_splits``' setter in condition 4: a later agreed re-read by another pair sets an
    # earlier split aside only when it agreed on the released value.
    day, value = date(2026, 10, 1), clearing.VALUE
    split = clearing.agreement(values=(value, 131072))

    def reread(agreed):
        line = clearing.agreement(values=(agreed, agreed), at="2026-10-11T09:00:00+00:00")
        for reader in line["readers"]:
            reader["version"] = "2"
        return line

    for same in (value, float(value)):
        assert since_problem(_log(split, reread(same)), clearing.MID, clearing.FACET, day,
                             value) is None
    assert since_problem(_log(split, reread(_near(value))), clearing.MID, clearing.FACET, day,
                         value) is not None


# --- each check end to end ---------------------------------------------------------------------


def test_a_reconfirmation_read_as_floats_binds_the_card_filed_as_an_integer(
    data, monkeypatch,  # noqa: F811
):
    from tests.test_reader_template_v2 import close_facet

    # Exercises @1 reconfirmation (MODEL-572); keep FACET on @1 after 2026-12-18.
    close_facet(monkeypatch, reconfirmation.FACET)
    # The engine's own path: two readers answer ``131072.0`` through ``read_page`` for a card
    # filed as ``131072``; the gate logs an agreement and the build's test admits the record.
    out = reconfirmation.run(readers=reconfirmation.pair(float(reconfirmation.FILED)))
    assert out.outcome != "refused" and out.record is not None, (out.reason, out.detail)
    logged = json.loads((data.root / ATTEMPTS_FILE).read_text().splitlines()[-1])
    assert logged["agreed"] is True and type(logged["agreed_value"]) is float
    assert all(type(r["value"]) is float for r in logged["readers"])
    fact = filed(data.fact, out.record)
    assert reconfirmation.problem(data, fact) is None
    edited = copy.deepcopy(fact)
    edited["value"] = _near(reconfirmation.FILED)
    assert reconfirmation.problem(data, edited) is not None


def test_a_reconfirmation_binds_exactly_the_agreed_value(data, monkeypatch):  # noqa: F811
    from tests.test_reader_template_v2 import close_facet

    # Exercises @1 reconfirmation (MODEL-572); keep FACET on @1 after 2026-12-18.
    close_facet(monkeypatch, reconfirmation.FACET)
    fact = reconfirmation._filed(data)
    assert reconfirmation.problem(data, fact) is None
    assert reconfirmation.problem(data, {**fact, "value": float(fact["value"])}) is None
    assert reconfirmation.problem(data, {**fact, "value": _near(fact["value"])}) is not None


def test_a_set_reconfirmation_binds_its_members_in_any_order(data, monkeypatch):  # noqa: F811
    from tests.test_reader_template_v2 import close_facet

    # Exercises @1 set reconfirmation (MODEL-656); keep SET_FACET on @1 after 2026-12-21.
    close_facet(monkeypatch, SET_FACET)
    data.fact.update(facet=SET_FACET, value=["text", "image"])
    data.write()
    out = reconfirmation.run(facet=SET_FACET, readers=reconfirmation.pair(["image", "text"]))
    assert out.record is not None, (out.reason, out.detail)
    fact = filed(data.fact, out.record)
    assert reconfirmation.problem(data, fact) is None
    assert reconfirmation.problem(data, {**fact, "value": ["image", "text"]}) is None
    for other in (["text"], ["text", "image", "video"]):
        assert reconfirmation.problem(data, {**fact, "value": other}) is not None, other


def test_a_clearing_serves_exactly_the_agreed_value_and_no_near_one():
    value = clearing.VALUE
    for readers in (value, float(value)):
        attempt = clearing.agreement(values=(readers, readers))
        index = clearing.build(clearing.cleared_row(attempt), [clearing.clearing(attempt)],
                               [attempt])
        assert _served(index, clearing.MID, clearing.FACET, value), readers
    attempt = clearing.agreement()
    index = clearing.build(clearing.cleared_row(attempt, value=_near(value)),
                           [clearing.clearing(attempt)], [attempt])
    assert index.fact(clearing.MID, clearing.FACET).state != "known"


def test_a_retained_correction_serves_exactly_the_agreed_value_and_no_near_one():
    value = correction.VALUE
    for readers in (value, float(value)):
        attempt = correction.agreement(values=(readers, readers))
        index = correction.build(correction.corrected_row(attempt), [attempt])
        assert _served(index, correction.MID, correction.FACET, value), readers
    attempt = correction.agreement()
    near = _near(value)
    index = correction.build(correction.corrected_row(attempt, value=near), [attempt])
    assert not _served(index, correction.MID, correction.FACET, near)


def test_a_correction_logging_its_own_value_as_filed_releases_no_mismatch():
    # ``replaced_value_mismatch``: a line that logged the corrected value as filed, in either
    # number type, replaced nothing, so a mismatch on that value still holds the correction.
    for filed_value in (correction.VALUE, float(correction.VALUE)):
        attempt = correction.agreement(filed_value=filed_value)
        log = [correction.OLD, correction._old_mismatch(value=correction.VALUE)]
        index = correction.build(correction.corrected_row(attempt), [attempt], log=log)
        assert not _served(index, correction.MID, correction.FACET, correction.VALUE)


def _confirmation_problem(row, attempt, as_of=confirmation.TODAY):
    from decision.snapshot import _Compiler

    log = (confirmation.VERDICT,)
    return confirmation_problem(row, confirmation.MID, log=AttemptLog([confirmation.raw(attempt)]),
                                verdicts=_Compiler._verification_log(log),
                                sources={"src-lab-docs": confirmation.URL}, cutoff=as_of,
                                clearings=[confirmation.clearing(attempt)],
                                history=confirmation.history(log))


def test_the_retained_confirmation_validator_binds_exactly_the_agreed_value():
    value = confirmation.VALUE
    for readers in (value, float(value)):
        attempt = confirmation.agreement(values=(readers, readers))
        row = confirmation.confirmed_row(attempt, value=value)
        assert _confirmation_problem(row, attempt) is None, readers
        index = confirmation.build(row, [confirmation.clearing(attempt)], [attempt])
        assert _served(index, confirmation.MID, confirmation.FACET, value), readers
    attempt = confirmation.agreement()
    row = confirmation.confirmed_row(attempt)
    row["value"] = _near(value)
    assert _confirmation_problem(row, attempt) is not None
    index = confirmation.build(row, [confirmation.clearing(attempt)], [attempt])
    assert index.fact(confirmation.MID, confirmation.FACET).state != "known"


# --- the release, by its writer and its validator -----------------------------------------------

CW, HELD, AGREED = "model.context_window", 128000, 131072


def _release_line(value, other):
    """An agreement whose two readers answered one number in two JSON types, as two @1 readers
    may: the agreed value is the first reader's."""
    line = json.loads(release.agreement_line(value=value, other=other))
    line["facet"] = CW
    return json.dumps(line, sort_keys=True)


@pytest.fixture
def held_cw(tmp_path, monkeypatch):
    store = release.Data(tmp_path / "data", monkeypatch)
    store.facts = [dict(id=f"{release.SUBJECT}#{CW}", facet=CW, value=HELD, state="known",
                       sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    store.log_rows = [release.mismatch_row([{"field": "value", "expected": HELD,
                                            "found": AGREED}], fact_id=f"{release.SUBJECT}#{CW}",
                                          value_hash="sha256:" + "f" * 64)]
    store.attempt_lines = [_release_line(AGREED, float(AGREED))]
    store.write()
    return store


def _release_problem(store, fact, *, recorded=True):
    from decision.cited_change import held_rows, stating_private
    from decision.snapshot import _Compiler
    from decision.stale_hold_release import gate_inputs

    with stating_private(True):
        (key, verdict), = held_rows(_Compiler._verification_log(store.log_rows, retire=True),
                                    (f"{release.SUBJECT}#{CW}",), fact)
    ranked = _Compiler._verification_log(store.log_rows, retire=True)
    inputs = gate_inputs(store.root)
    return release_problem(fact, release.SUBJECT, key, verdict, log=inputs.log(),
                           sources=inputs.sources, releases=ranked.releases,
                           recorded=recorded)


def test_a_release_agreed_in_two_number_types_binds_its_value_and_no_near_one(held_cw):
    from decision.stale_hold_release import prepare

    out = prepare(subject=release.SUBJECT, facet=CW, source_id=release.SID, data_dir=held_cw.root,
                  now=datetime(2026, 12, 4, tzinfo=UTC))
    assert out.problem is None, out.problem
    held_cw.facts = [out.fact]
    held_cw.log_rows.append(json.loads(out.row.model_dump_json()))
    held_cw.write()
    fact = held_cw.facts[0]
    assert fact["value"] == AGREED and type(fact["value"]) is int
    assert _release_problem(held_cw, fact) is None
    # Condition 6 binds the release row by the value's hash; without it (the writer's own test),
    # the agreement alone must refuse a value 1e-7 off.
    edited = {**fact, "value": _near(AGREED)}
    assert _release_problem(held_cw, edited) is not None
    assert _release_problem(held_cw, edited, recorded=False) is not None
    assert _release_problem(held_cw, {**fact, "value": float(AGREED)}, recorded=False) is None


# --- a non-validator caller of the shared spelling ----------------------------------------------


def test_the_held_list_takes_a_clearing_of_the_value_in_either_number_type(monkeypatch):
    import decision.quarantine_clearing as qc
    from decision.held_list import standing

    tests = held_list_tests
    split = tests.attempt()
    entry = tests.listing(split)
    verdicts = {("fact", tests.FID, tests.MISMATCH["target"]["value_hash"]):
                ("2026-10-01", 1, tests.MISMATCH)}
    monkeypatch.setattr(qc, "fact_released", lambda fact, subject, **kw: True)
    kw = dict(fact_at=lambda s, f: tests.held_fact(), log=AttemptLog([tests.raw(split)]),
              verdicts=verdicts, sources={}, history={}, cutoff=tests.AT.date())

    def cleared(value):
        line = {"subject": tests.MID, "facet": tests.FACET, "value": value,
                "verdict_sha256": verdict_sha256(tests.MISMATCH),
                "cleared_at": "2026-11-28T09:00:00+00:00"}
        return standing([entry], clearings=[line], **kw)[0]

    assert cleared(tests.VALUE) == set()
    assert cleared(float(tests.VALUE)) == set()
    assert cleared(_near(tests.VALUE)) == {(tests.MID, tests.FACET)}
