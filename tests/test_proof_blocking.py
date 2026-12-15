"""MODEL-646, phase 4: under template @2 only a conflict blocks (docs/design/proof-of-a-value.md,
9.6, 9.10).

Every reader of attempt lines that matches by subject and facet tells a template @1 line from a
template @2 line. An @2 line blocks the gate or counts as a disagreement only when it is a
conflict: two proved values that differ. Found by one, not found and silence never do. An @2 line
never sets a verdict's epoch. A held listing rests on an @2 conflict (``split``) or an @2 agreed
silence (``silent``, as under @1); a listing is not a block. Each changed function keeps one @1
result pinned here.

Every line is synthetic and built here; no reader, page or network is used.
"""

from __future__ import annotations

import json
import socket
from datetime import date

import pytest

from decision import proof
from decision.cited_reader import CONFIRM_TEMPLATE, TEMPLATE_V2, canonical, epoch_root
from decision.hold_evidence import hold_kind
from decision.owner_ruling import (
    FIELDS,
    attempt_id,
    blocks_rule_15,
    ruling_problem,
    split_status,
)
from decision.quarantine_clearing import (
    AttemptLog,
    epoch_problem,
    line_hash,
    reader_pair,
    reread_epoch,
    split_set_aside,
    stale_splits,
    verdict_epoch,
)

SUBJECT = "acme/widget-7b"
FACET = "model.context_window"
URL = "https://docs.acme.example/widget-7b/models"
SMALL, LARGE = 128000, 262144
AT = "2026-12-12T09:00:00+00:00"
EARLY = "2026-10-10T08:00:00+00:00"  # before the harness recorded own_fetch
PAGE, TEXT, PROMPT = "1" * 64, "2" * 64, "3" * 64
EPOCH = "def3"
#: Each outcome's reader results, as ``decision.proof.outcome_of`` pairs them.
PROOFS = {"filed": ("proved", "proved"), "conflict": ("proved", "proved"),
          "found_by_one": ("proved", "silent"), "silence": ("silent", "silent"),
          "not_found": ("failed", "failed")}
AGREED = {"filed": True, "silence": True, "conflict": False}
KINDS = {"conflict": "split", "silence": "silent"}
#: The ``kind`` of the gate's stale line (``decision.proof.STALE_KIND``).
STALE = "stale"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def families(monkeypatch):
    """Two invented reader lineages the @1 gate's identity test knows."""
    import decision.cited_change as gate

    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


def raw(entry):
    """The line as ``read_page_v2`` and ``log_attempt`` write it."""
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def _reader(rid, family, result, value):
    proved = result == "proved"
    return {"reader_id": rid, "family": family, "version": "1.0",
            "value": value if proved else None, "reader_value": value if proved else None,
            "proof": result, "reason": "no_proof" if result == "failed" else None,
            "check": "about_fact" if result == "failed" else None,
            "rule": "tokens@1" if proved else None,
            "spans": [{"role": "quote", "line": 4, "length": 24}] if proved else []}


def v2(outcome, values=None, *, families=("family-a", "family-b"), **kw):
    """A complete template @2 read as ``read_page_v2`` logs it."""
    if values is None:
        values = (SMALL, LARGE) if outcome == "conflict" else (SMALL, SMALL)
    first, second = PROOFS[outcome]
    entry = {"template": TEMPLATE_V2, "subject": SUBJECT, "facet": FACET, "url": URL,
             "epoch": EPOCH, "page_sha256": PAGE, "text_sha256": TEXT, "prompt_sha256": PROMPT,
             "at": AT, "complete": True, "harness": True, "agreed": AGREED.get(outcome),
             "outcome": outcome, "own_fetch": True,
             "agreed_value": values[0] if outcome == "filed" else None,
             "readers": [_reader("reader-a", families[0], first, values[0]),
                         _reader("reader-b", families[1], second, values[1])]}
    if outcome in KINDS:
        entry["kind"] = KINDS[outcome]
    entry.update(kw)
    return entry


def incomplete(value=LARGE):
    """A template @2 read whose second reader gave no usable answer."""
    entry = v2("found_by_one", (value, None), complete=False, agreed=None, kind="refused",
               error="ReaderError")
    entry.update(outcome=None, readers=entry["readers"][:1])
    return entry


def stale(*lines, **kw):
    """The gate's stale line naming each of ``lines``, from the gate's own fetch."""
    entry = {"template": TEMPLATE_V2, "kind": STALE, "subject": SUBJECT,
             "facet": FACET, "url": URL, "epoch": EPOCH, "at": AT, "harness": True,
             "own_fetch": True, "stale": [line_hash(raw(line)) for line in lines]}
    entry.update(kw)
    return entry


def confirm(line, states=True):
    return {"template": CONFIRM_TEMPLATE, "kind": "confirm", "subject": SUBJECT, "facet": FACET,
            "url": URL, "epoch": EPOCH, "page_sha256": PAGE, "text_sha256": TEXT,
            "prompt_sha256": PROMPT, "at": AT, "read": line_hash(raw(line)), "states": states,
            "confirmer": {"reader_id": "reader-b", "family": "family-b", "version": "1.0"}}


def v1(values=(SMALL, LARGE), *, epoch="initial", at=EARLY, ids=("a", "b"), version="1",
       **kw):
    """A complete template @1 attempt as ``read_page`` logs it."""
    agreed = values[0] == values[1]
    entry = {"subject": SUBJECT, "facet": FACET, "epoch": epoch, "url": URL, "complete": True,
             "agreed": agreed, "agreed_value": values[0] if agreed else None, "harness": True,
             "page_sha256": PAGE, "text_sha256": TEXT, "prompt_sha256": PROMPT, "at": at,
             "readers": [{"reader_id": ids[0], "family": "family-a", "version": version,
                          "value": values[0]},
                         {"reader_id": ids[1], "family": "family-b", "version": "1",
                          "value": values[1]}]}
    entry.update(kw)
    return entry


def conflict_of(*lines):
    return proof.conflict(list(lines), FACET, raws=[raw(line) for line in lines])


# --- the helpers ---------------------------------------------------------------------------------


def test_a_template_2_line_is_told_from_a_template_1_line():
    assert proof.is_v2(v2("filed")) and proof.is_v2(stale(v2("conflict")))
    assert not proof.is_v2(v1())
    assert not proof.is_v2(confirm(v2("found_by_one")))
    assert not proof.is_v2(raw(v2("filed")))  # a line's text is not its entry


def test_proved_values_are_the_proved_readers_values_in_one_spelling():
    small, large = canonical(SMALL, FACET), canonical(LARGE, FACET)
    assert proof.proved_values(v2("filed"), FACET) == (small, small)
    assert proof.proved_values(v2("filed", (SMALL, float(SMALL))), FACET) == (small, small)
    assert proof.proved_values(v2("conflict"), FACET) == (small, large)
    assert proof.proved_values(v2("found_by_one"), FACET) == (small,)
    for outcome in ("silence", "not_found"):
        assert proof.proved_values(v2(outcome), FACET) == ()


@pytest.mark.parametrize("line", [
    incomplete(),
    v2("filed", complete=False),
    {**v2("filed"), "outcome": None},
    {**v2("filed"), "outcome": "agreed"},
    v2("filed", harness=False),
    v2("filed", families=("family-a", "family-a")),
    v2("filed", families=("family-a", "family-c")),  # a lineage the identity test does not know
    {**v2("filed"), "readers": v2("filed")["readers"][:1]},
    stale(v2("conflict")),
    confirm(v2("found_by_one")),
    v1((SMALL, SMALL)),
])
def test_a_line_that_does_not_count_proves_nothing(line):
    assert proof.proved_values(line, FACET) == ()


def test_stale_lines_are_the_hashes_a_harness_stale_line_names():
    assert proof.STALE_KIND == STALE
    split = v2("conflict")
    assert proof.stale_lines([split, stale(split)]) == {line_hash(raw(split))}
    assert proof.stale_lines([split]) == frozenset()
    unfetched = stale(split)
    del unfetched["own_fetch"]
    for forged in (stale(split, harness=False), {**stale(split), "template": None},
                   stale(split, kind="split"), stale(split, stale=line_hash(raw(split))),
                   stale(split, stale=["sha256:short", 7, None]), unfetched,
                   stale(split, own_fetch=None), stale(split, own_fetch="true")):
        assert proof.stale_lines([split, forged]) == frozenset()


def test_a_stale_line_not_from_the_gates_own_fetch_unblocks_no_conflict():
    split = v2("conflict")
    unfetched = stale(split)
    del unfetched["own_fetch"]
    assert conflict_of(split, unfetched) == (line_hash(raw(split)),)
    assert epoch_problem([split, unfetched], LARGE, FACET) is not None


def test_a_conflict_is_two_proved_values_that_differ_in_one_line_or_across_lines():
    split = v2("conflict")
    assert conflict_of(split) == (line_hash(raw(split)),)
    one, other = v2("found_by_one", (SMALL, None)), v2("filed", (LARGE, LARGE), url=URL + "/2")
    assert conflict_of(one, other) == (line_hash(raw(one)), line_hash(raw(other)))
    same = v2("filed")
    assert conflict_of(one, same) is None
    assert conflict_of(one, same, v2("silence"), v2("not_found")) is None
    assert conflict_of() is None
    assert conflict_of(one, one, other) == (line_hash(raw(one)), line_hash(raw(other)))


def _proved(value):
    return proof.Checked("proved", None, None, "tokens@1", value, ())


@pytest.mark.parametrize("one, other, facet, outcome", [
    (SMALL, SMALL, FACET, "filed"),
    (SMALL, float(SMALL), FACET, "conflict"),
    (SMALL, SMALL + 0.0000004, FACET, "conflict"),
    (SMALL, str(SMALL), FACET, "conflict"),
    (True, 1, "feature.streaming", "conflict"),
    (True, True, "feature.streaming", "filed"),
    ("2026-03-05", "2026-03-05", "model.release_date", "filed"),
    (["text", "image"], ["image", "text"], "model.input_modalities", "filed"),
    (["text", "image"], ["text"], "model.input_modalities", "conflict"),
])
def test_two_proved_values_are_one_value_only_when_exactly_alike(one, other, facet, outcome):
    assert proof.outcome_of([_proved(one), _proved(other)], facet) == outcome
    same = proof.value_key(one, facet) == proof.value_key(other, facet)
    assert same is (outcome == "filed")


def test_an_int_and_its_float_on_two_lines_are_a_conflict():
    one = v2("filed")
    for other in (float(SMALL), SMALL + 0.0000004):
        line = v2("filed", (other, other), url=URL + "/2")
        assert conflict_of(one, line) == (line_hash(raw(one)), line_hash(raw(line)))
        assert conflict_of(v2("found_by_one", (SMALL, None)),
                           v2("found_by_one", (other, None), url=URL + "/2")) is not None
    sets = [v2("filed", (["text", "image"], ["image", "text"]), facet="model.input_modalities"),
            v2("filed", (["image", "text"],) * 2, facet="model.input_modalities", url=URL + "/2")]
    assert proof.conflict(sets, "model.input_modalities", raws=[raw(s) for s in sets]) is None


def test_found_by_one_not_found_and_silence_are_never_a_conflict():
    assert conflict_of(v2("found_by_one"), v2("silence"), v2("not_found"),
                       v2("found_by_one", (SMALL, None), url=URL + "/2")) is None


def test_a_conflict_whose_line_a_stale_line_names_does_not_count():
    split = v2("conflict")
    assert conflict_of(split, stale(split)) is None
    assert conflict_of(split, stale(split, harness=False)) == (line_hash(raw(split)),)
    one = v2("found_by_one", (LARGE, None))
    assert conflict_of(v2("filed"), one, stale(one)) is None
    assert conflict_of(v2("filed"), one, stale(split)) is not None


def test_lines_that_do_not_count_never_make_a_conflict():
    assert conflict_of(v2("filed"), incomplete(LARGE)) is None
    assert conflict_of(v2("filed"), v2("filed", (LARGE, LARGE), harness=False)) is None
    assert conflict_of(v2("filed"), v2("conflict", families=("family-a", "family-a"))) is None
    assert conflict_of(v2("filed"), confirm(v2("found_by_one", (LARGE, None)))) is None
    assert conflict_of(v2("filed"), v1((SMALL, LARGE))) is None  # an @1 split is the @1 rule's


def test_conflict_takes_each_entrys_exact_line():
    line = v2("conflict")
    with pytest.raises(ValueError):
        proof.conflict([line], FACET, raws=[])
    with pytest.raises(ValueError):
        proof.conflict([line], FACET, raws=raw(line))
    with pytest.raises(ValueError):
        proof.conflict([line], FACET, raws=[raw(v2("filed"))])


# --- owner_ruling: split_status, blocks_rule_15, ruling_problem ----------------------------------


def test_blocks_rule_15_keeps_its_template_1_result():
    # Pinned from tests/test_owner_ruling.py: a complete line that did not agree blocks.
    assert blocks_rule_15(v1())
    assert blocks_rule_15({**v1(), "agreed": None})
    assert not blocks_rule_15(v1((SMALL, SMALL)))
    assert not blocks_rule_15({**v1(), "complete": False})


@pytest.mark.parametrize("line", [v2("filed"), v2("found_by_one"), v2("silence"),
                                  v2("not_found"), incomplete(), stale(v2("conflict")),
                                  confirm(v2("found_by_one"))])
def test_found_by_one_not_found_and_silence_do_not_block(line):
    assert not blocks_rule_15(line)
    assert split_status(line, FACET) is None


def test_a_conflict_blocks_and_is_a_ruleable_split():
    split = v2("conflict")
    assert blocks_rule_15(split) and split_status(split, FACET) == "split"
    for other in (float(SMALL), SMALL + 0.0000004):
        assert split_status(v2("conflict", (SMALL, other)), FACET) == "split"


def test_split_status_keeps_its_template_1_result():
    # Pinned from tests/test_owner_ruling.py: a harness split read before own_fetch was
    # recorded is a split; one since, through a caller's transport, is malformed.
    assert split_status(v1(), FACET) == "split"
    assert split_status(v1(at=AT), FACET) == "malformed"
    assert split_status(v1(at=AT, own_fetch=True), FACET) == "split"
    assert split_status(v1((SMALL, SMALL)), FACET) is None


@pytest.mark.parametrize("change", [
    {"own_fetch": None}, {"own_fetch": "true"}, {"harness": False}, {"seeded": True},
    {"complete": "true"}, {"prompt_sha256": None}, {"page_sha256": "short"},
    {"text_sha256": None}, {"at": None}, {"at": "2026-12-12T09:00:00"}, {"outcome": "filed"},
    {"readers": v2("found_by_one", (SMALL, LARGE))["readers"]},
    {"readers": v2("conflict", families=("family-a", "family-a"))["readers"]},
    {"readers": v2("conflict", families=("family-a", "family-c"))["readers"]},
    {"readers": v2("conflict", (SMALL, SMALL))["readers"]},
])
def test_a_template_2_line_that_is_not_a_well_formed_conflict_is_no_split(change):
    line = {**v2("conflict"), **change}
    assert split_status(line, FACET) is None
    assert blocks_rule_15(line) is (line.get("outcome") == "conflict")


def _ruling(entry, **kw):
    line = {"subject": SUBJECT, "facet": FACET, "epoch": entry["epoch"], "value": LARGE,
            "state": "known", "ruled_by": "jamie", "ruled_at": "2026-12-12", "ticket": "MODEL-1",
            "source_ids": ["acme-docs"], "resolves": [attempt_id(entry)],
            "basis": "two token counts beside the context wording"}
    line.update(kw)
    assert set(line) == set(FIELDS)
    return line


def test_a_ruling_on_a_template_2_conflict_resolves_its_line_hash_never_its_attempt_id():
    split = v2("conflict")
    problem = ruling_problem(_ruling(split), attempts=[split], sources={},
                             today=date(2026, 12, 12))
    assert problem is not None and problem[0] == "no_disagreement"
    by_hash = _ruling(split, resolves=[line_hash(raw(split))])
    problem = ruling_problem(by_hash, attempts=[split], sources={}, today=date(2026, 12, 12))
    assert problem is not None and problem[0] == "source_mismatch"  # it goes on to its sources


def test_ruling_problem_keeps_its_template_1_result():
    # Pinned from tests/test_owner_ruling.py: a tagged @1 split is one a ruling resolves, so the
    # ruling goes on to its sources (here none is registered).
    split = v1(kind="split")
    problem = ruling_problem(_ruling(split), attempts=[split], sources={},
                             today=date(2026, 12, 12))
    assert problem is not None and problem[0] == "source_mismatch"


# --- quarantine_clearing: split_set_aside, stale_splits, epoch_problem, verdict_epoch ------------


def test_split_set_aside_and_stale_splits_keep_their_template_1_results():
    # Pinned from tests/test_model603_verify_gate.py: a split is set aside by a complete re-read
    # by a changed pair, never by the same pair.
    split = v1()
    same = v1((LARGE, LARGE))
    changed = v1((LARGE, LARGE), version="2")
    assert stale_splits([split, changed]) == {0}
    assert stale_splits([split, same]) == set()
    assert split_set_aside(split, reader_pair(changed["readers"]))
    assert not split_set_aside(split, reader_pair(same["readers"]))


def test_a_template_2_line_is_never_set_aside_and_never_sets_one_aside():
    split = v2("conflict")
    other = reader_pair(v1((LARGE, LARGE), version="2")["readers"])
    assert other is not None and other != reader_pair(split["readers"])
    assert not split_set_aside(split, other)
    changed = v2("filed", (LARGE, LARGE))
    changed["readers"][0]["version"] = "2.0"
    assert stale_splits([split, changed]) == set()
    assert stale_splits([v1(), changed]) == set()  # an @2 read sets no @1 split aside
    assert stale_splits([split, v1((LARGE, LARGE), version="2")]) == set()


def test_epoch_problem_keeps_its_template_1_result():
    # Pinned from tests/test_model603_verify_gate.py.
    split = v1()
    same = v1((LARGE, LARGE))
    changed = v1((LARGE, LARGE), version="2")
    assert epoch_problem([split, same], LARGE, FACET) is not None
    assert epoch_problem([split, changed], LARGE, FACET) is None
    assert epoch_problem([changed, split], LARGE, FACET) is not None


@pytest.mark.parametrize("line", [
    v2("filed", (LARGE, LARGE)), v2("found_by_one", (LARGE, None)), v2("silence"),
    v2("not_found"), incomplete(SMALL), confirm(v2("found_by_one")),
    v2("filed", (SMALL, SMALL), harness=False),
])
def test_silence_not_found_and_found_by_one_on_the_value_are_no_disagreement(line):
    assert epoch_problem([v2("filed", (LARGE, LARGE)), line], LARGE, FACET) is None


@pytest.mark.parametrize("line", [v2("found_by_one", (SMALL, None)), v2("filed"),
                                  v2("conflict")])
def test_a_proof_of_another_value_is_an_epoch_problem(line):
    assert epoch_problem([v2("filed", (LARGE, LARGE)), line], LARGE, FACET) is not None


def test_a_proof_whose_line_a_stale_line_names_is_no_epoch_problem():
    split = v2("conflict")
    assert epoch_problem([split, stale(split)], LARGE, FACET) is None
    assert epoch_problem([split, stale(split, harness=False)], LARGE, FACET) is not None
    assert epoch_problem([split, stale(v2("conflict", (SMALL, 65536)))], LARGE, FACET) \
        is not None


# --- stale_hold_release: since_problem -----------------------------------------------------------

VERDICT_DAY = date(2026, 12, 1)


def since(*lines, value=SMALL):
    from decision.stale_hold_release import since_problem

    return since_problem(_log(*lines), SUBJECT, FACET, VERDICT_DAY, value)


def test_two_found_by_one_reads_of_two_values_since_the_verdict_are_a_conflict():
    one = v2("found_by_one", (SMALL, None))
    other = v2("found_by_one", (LARGE, None), url=URL + "/2")
    assert conflict_of(one, other) is not None
    assert since(one, other) == "a conflict since the verdict"
    assert since(one, other, stale(other, url=URL + "/2")) is None


def test_two_filed_reads_of_two_values_since_the_verdict_are_a_conflict():
    one, other = v2("filed"), v2("filed", (LARGE, LARGE), url=URL + "/2")
    assert since(one, other) == "a conflict since the verdict"
    assert since(one, other, value=LARGE) == "a conflict since the verdict"


def test_one_read_since_the_verdict_proving_another_value_disagrees():
    assert since(v2("filed", (LARGE, LARGE))) == "a proof since the verdict is of another value"
    assert since(v2("found_by_one", (LARGE, None))) \
        == "a proof since the verdict is of another value"
    other = v2("filed", (LARGE, LARGE))
    assert since(other, stale(other)) is None
    unfetched = stale(other)
    del unfetched["own_fetch"]
    assert since(other, unfetched) == "a proof since the verdict is of another value"


@pytest.mark.parametrize("line", [
    {**v2("filed"), "outcome": "conflict"},
    v2("conflict", families=("family-a", "family-a")),
    v2("conflict", harness=False),
    v2("conflict", complete=False),
])
def test_a_line_labelled_conflict_that_proves_no_two_values_counts_for_nothing(line):
    assert since(line) is None


@pytest.mark.parametrize("line", [v2("filed"), v2("found_by_one"), v2("silence"),
                                  v2("not_found"), incomplete(SMALL),
                                  confirm(v2("found_by_one"))])
def test_a_read_since_the_verdict_on_the_value_or_proving_nothing_keeps_the_release(line):
    assert since(v2("filed"), line) is None


def test_since_problem_reads_the_lines_from_the_verdict_day_on():
    early = "2026-11-30T09:00:00+00:00"
    assert since(v2("filed", (LARGE, LARGE), at=early)) is None
    assert since(v2("filed", at=early), v2("filed", (LARGE, LARGE), url=URL + "/2", at=early)) \
        is None
    assert since(v2("filed", (LARGE, LARGE), at="2026-12-01T00:00:00+00:00")) \
        == "a proof since the verdict is of another value"


def _trail(verdict_day="2026-10-12"):
    """A verdict on LARGE and its queue trail: the rule-15 claim it checked, filed the day
    before, citing PAGE."""
    from tests.snapshot_records import verification

    verdict = verification("fact", f"{SUBJECT}#{FACET}", "mismatch", day=verdict_day,
                           value=LARGE)
    target = {"kind": "fact", "id": f"{SUBJECT}#{FACET}"}
    claim = {"target": target, "subject": SUBJECT, "field": FACET, "value": LARGE,
             "sources": [{"source_id": "acme-docs", "snapshot_ref": f"sha256:{PAGE}"}],
             "collector": {"agent": "collector-a", "model_family": "family-a",
                           "method": "two-readers-cited-change@3"}}
    return verdict, [{"event": "collected", "at": "2026-10-11T09:00:00+00:00", "claim": claim},
                     {"event": "checked", "at": f"{verdict_day}T21:00:00+00:00",
                      "target": target, "outcome": "mismatch"}]


def test_verdict_epoch_keeps_its_template_1_result():
    # Pinned from tests/test_cleared_reread.py: the agreement on the claim's value, on the copy
    # the claim cites, sets the record's epoch.
    verdict, history = _trail()
    kw = dict(history=history, subject=SUBJECT, facet=FACET, first="initial")
    same = v1((LARGE, LARGE), at="2026-10-10T09:00:00+00:00")
    assert verdict_epoch(verdict, log=AttemptLog([raw(same)]), **kw) \
        == reread_epoch("initial", TEXT)
    other = v1((65536, 65536), at="2026-10-10T09:00:00+00:00")
    assert verdict_epoch(verdict, log=AttemptLog([raw(other)]), **kw) is None


def test_a_template_2_line_never_sets_a_verdicts_epoch():
    verdict, history = _trail()
    kw = dict(history=history, subject=SUBJECT, facet=FACET, first="initial")
    for outcome in ("filed", "silence"):
        read = v2(outcome, (LARGE, LARGE), epoch="initial", at="2026-10-10T09:00:00+00:00")
        assert read["agreed"] is True
        assert verdict_epoch(verdict, log=AttemptLog([raw(read)]), **kw) is None
    same = v1((LARGE, LARGE), at="2026-10-10T08:00:00+00:00")
    later = v2("filed", (LARGE, LARGE), epoch=epoch_root(FACET), at="2026-10-10T09:00:00+00:00",
               text_sha256="5" * 64)
    assert verdict_epoch(verdict, log=AttemptLog([raw(same), raw(later)]), **kw) \
        == reread_epoch("initial", TEXT)


# --- hold_evidence: hold_kind, which a held listing rests on -------------------------------------


def _log(*lines):
    return AttemptLog([raw(line) for line in lines])


def test_hold_kind_keeps_its_template_1_result():
    # Pinned from tests/test_held_list.py: a tagged read shows what its tag says.
    split, silent = v1(kind="split"), v1((None, None), kind="silent")
    log = _log(split, silent)
    assert hold_kind(log, raw(split)) == "split"
    assert hold_kind(log, raw(silent)) == "silent"
    assert hold_kind(log, raw(v1(kind="refused"))) is None  # not a line of the log


def test_a_template_2_agreed_silence_backs_a_silent_listing():
    silence = v2("silence")
    assert silence["kind"] == "silent"
    assert hold_kind(_log(silence), raw(silence)) == "silent"
    assert hold_kind(_log(silence, stale(silence, epoch="def4")), raw(silence)) == "silent"


@pytest.mark.parametrize("line", [
    v2("silence", complete=False),
    v2("silence", harness=False),
    v2("silence", families=("family-a", "family-a")),
    v2("silence", families=("family-a", "family-c")),
    v2("silence", kind="split"),
    {**v2("silence"), "outcome": None},
])
def test_a_template_2_silence_that_does_not_count_backs_no_listing(line):
    assert hold_kind(_log(line), raw(line)) is None


def test_a_template_2_silence_a_stale_line_names_backs_no_listing():
    silence = v2("silence")
    assert hold_kind(_log(silence, stale(silence)), raw(silence)) is None


@pytest.mark.parametrize("outcome", ["found_by_one", "not_found", "filed"])
@pytest.mark.parametrize("kind", [None, "split", "silent"])
def test_a_template_2_read_that_is_no_conflict_or_silence_backs_no_listing(outcome, kind):
    line = v2(outcome) if kind is None else v2(outcome, kind=kind)  # whatever it is tagged
    assert hold_kind(_log(line), raw(line)) is None


def test_a_template_2_conflict_backs_a_split_listing():
    split = v2("conflict")
    assert hold_kind(_log(split), raw(split)) == "split"
    assert hold_kind(_log(split, stale(split)), raw(split)) is None
    elsewhere = stale(split, epoch="def4")
    assert hold_kind(_log(split, elsewhere), raw(split)) == "split"
    for change in ({"kind": "silent"}, {"complete": False}, {"kind": None}, {"harness": False},
                   {"readers": v2("conflict", families=("family-a", "family-a"))["readers"]}):
        line = {**split, **change}
        assert hold_kind(_log(line), raw(line)) is None
