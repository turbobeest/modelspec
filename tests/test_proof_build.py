"""MODEL-646, phase 4: the build binds every proof block to its logged line.

``decision.proof_record.proof_problem`` is the one test the snapshot build, the site loader and
the held list ask of a fact that claims a proof (``claims_proof``). It finds the line the block
names in the attempt log and refuses a block whose page, words, values, spans or readers are not
that line's, a value the line did not prove, a found-by-one value without its confirmation, and a
conflict or a template @1 line in the fact's epochs. Every date it reads is a logged line's
``at``. A block filed under template @1 is served exactly as before.

The records are made by ``decision.proof_gate.prove`` on invented pages, with the fact's proof
block opened for each test's own length only. Readers are ``Reader`` objects with a fake ``ask``;
the transport is injected; the socket guard is on. Every id, host, name and page is invented.
"""

from __future__ import annotations

import copy
import json
import socket
from datetime import UTC, datetime, timedelta

import pytest

from decision import cited_change as gate
from decision.cited_change import cited_change, fact_epoch
from decision.cited_reader import TEMPLATE_V2, read_page_v2, sha256
from decision.page_lines import fold
from decision.proof import Context
from decision.proof_record import (
    PROOF_RETAINED_RULE,
    PROOF_RULE,
    claims_proof,
    is_proof,
    proof_problem,
)
from decision.quarantine_clearing import AttemptLog, line_hash
from tests.test_proof_gate import (
    BIG,
    EPOCH,
    FACET,
    KEPT_URL,
    NAME,
    OTHER_PAGE,
    OTHER_URL,
    PAGE,
    SUBJECT,
    URL,
    Acme,
    missing,
    pair,
    serve,
    v1_pair,
)
from tests.test_reader_template_v2 import PROVED, answering, close_facet, open_facet


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def known(monkeypatch):
    """Two invented reader lineages the gate's identity test knows."""
    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Acme(tmp_path / "data", monkeypatch)


@pytest.fixture
def opened(monkeypatch):
    assert open_facet(monkeypatch, FACET) == 3
    return EPOCH


def prove(**kw):
    from decision.proof_gate import prove as entry

    args = dict(subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(), request=serve())
    args.update(kw)
    out = entry(**args)
    assert out.changed, (out.reason, out.detail)
    return out.record


def file(data, record):
    """Write a record into the card, as a writer files it (``retained_correction.filed_fact``)."""
    from decision.retained_correction import filed_fact

    data.fact = filed_fact(data.fact, record)
    data.write()


@pytest.fixture
def filed(data, opened):
    """A value both readers proved on a cite-only page, filed on the card."""
    file(data, prove())
    return data.fact


@pytest.fixture
def confirmed(data, opened):
    """A value one reader proved twice and the other confirmed, filed on the card."""
    file(data, prove(readers=[answering("reader-a", PROVED), missing()]))
    return data.fact


@pytest.fixture
def kept(data, opened, monkeypatch):
    """A value both readers proved on a page whose host lets us keep copies, filed on the card."""
    data.fact["sources"] = [dict(source_id="kb", snapshot_ref="sha256:" + "0" * 64,
                                 cited_regions=["page"])]
    data.write()
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    file(data, prove(source_id="kb", request=serve({KEPT_URL: PAGE})))
    return data.fact


def today():
    return datetime.now(UTC).date()


def verdicts():
    from decision.snapshot import _Compiler

    return _Compiler._verification_log([])


def problem(data, fact, *, raws=None, cutoff=None, refusals=()):
    """The one test, with the attempt log and the source registry the build reads."""
    log = AttemptLog(data.raws() if raws is None else raws)
    return proof_problem(fact, SUBJECT, log=log, verdicts=verdicts(),
                         sources={s["id"]: s["url"] for s in data.sources},
                         cutoff=cutoff or today(), refusals=refusals)


def block(fact):
    return fact["derivation"]["cited_change"]


def entries(data):
    return [json.loads(raw) for raw in data.raws()]


def append(data, entry):
    raw = json.dumps(entry, sort_keys=True, ensure_ascii=False)
    with (data.root / "verification/cited-attempts.jsonl").open("a") as fh:
        fh.write(raw + "\n")
    return raw


def build(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot
    from pipeline.load import load_models

    (data.root / "benchmarks").mkdir(exist_ok=True)
    data.write()
    index = load_built_snapshot(build_snapshot(collect_repo(data.root)))
    (card,) = [m for m in load_models(data.root) if m.model_id == SUBJECT]
    return index, card


def served(index):
    return index.fact(SUBJECT, FACET)


# --- served as cited -----------------------------------------------------------------------------


def test_a_filed_proof_is_served_as_cited_without_its_block(data, filed):
    assert claims_proof(filed) and is_proof(filed) and block(filed)["rule"] == PROOF_RULE
    assert problem(data, filed) is None
    index, card = build(data)
    shown = served(index)
    assert (shown.state, shown.value) == ("known", 128000)
    record = index.record(shown.record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert [s["source_id"] for s in record["citation"]["sources"]] == ["s1"]
    assert "derivation" not in record
    (cited,) = [f for f in card.cited_facts if f["facet"] == FACET]
    assert cited["value"] == 128000 and cited["citation"]["status"] == "cited"
    assert "derivation" not in cited and FACET not in card.withheld_facets


def test_a_proof_on_a_page_whose_host_lets_us_keep_copies_is_served_as_cited(data, kept):
    assert block(kept)["rule"] == PROOF_RETAINED_RULE
    assert problem(data, kept) is None
    index, card = build(data)
    record = index.record(served(index).record_id)
    assert served(index).value == 128000 and record["citation"]["status"] == "cited"
    assert "derivation" not in record
    (cited,) = [f for f in card.cited_facts if f["facet"] == FACET]
    assert cited["citation"]["sources"][0]["source_id"] == "kb"


def test_an_agreed_silence_is_served_as_not_disclosed(data, opened):
    from tests.test_proof_gate import QUIET_PAGE, SILENT

    data.fact.update(value=None, state="not_disclosed")
    data.write()
    file(data, prove(readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
                    accept_not_disclosed=True))
    assert problem(data, data.fact) is None
    for edit in ({"value": 128000, "state": "known"}, {"state": "known"}):
        assert problem(data, {**data.fact, **edit}) is not None


# --- refused -------------------------------------------------------------------------------------


def test_a_proof_block_naming_no_logged_agreement_fails(data, filed):
    edited = copy.deepcopy(filed)
    block(edited)["agreement"] = "sha256:" + "0" * 64
    assert problem(data, edited) is not None
    assert problem(data, filed, raws=[]) is not None
    data.fact = edited
    index, card = build(data)
    assert served(index).state != "known"
    assert FACET in card.withheld_facets and not [f for f in card.cited_facts
                                                  if f["facet"] == FACET]


def _reader(n, **change):
    return lambda f: block(f)["readers"][n].update(change)


def _span(n, **change):
    return lambda f: block(f)["readers"][n]["spans"][0].update(change)


@pytest.mark.parametrize("edit", [
    lambda f: f.update(value=200000),
    lambda f: f.update(value=None, state="not_disclosed"),
    _reader(0, value=200000),
    _reader(1, reader_value=200000),
    _reader(0, reader_value_kept=False),
    _reader(0, proof="failed"),
    _reader(1, rule="tokens@9"),
    _reader(0, family="family-c"),
    _reader(1, version="2.0"),
    _reader(0, prompt_sha256="b" * 64),
    lambda f: block(f)["readers"][0]["manifest"]["input_sha256"].update(url="c" * 64),
    lambda f: block(f)["readers"].reverse(),
    lambda f: block(f)["readers"].pop(),
    _span(0, line=1),
    _span(1, length=99),
    lambda f: block(f)["readers"][0]["spans"].pop(),
    lambda f: block(f).update(url=OTHER_URL),
    lambda f: block(f).update(sha256="d" * 64),
    lambda f: block(f).update(text_sha256="e" * 64),
    lambda f: block(f).update(epoch="def2"),
    lambda f: block(f).update(rule=PROOF_RETAINED_RULE),
    lambda f: block(f).update(rule="proof-cited-change@2"),
    lambda f: block(f).update(template="cited-reader-prompt@1"),
    lambda f: block(f).update(read_date="2020-01-01"),
    lambda f: block(f).update(decided_by="Someone 2020-01-01"),
    lambda f: block(f).pop("decided_by"),
    lambda f: block(f).update(confirm=block(f)["agreement"], found_by_one_confirmed=True),
    lambda f: f["sources"][0].update(snapshot_ref="sha256:" + "f" * 64),
    lambda f: f["sources"][0].update(source_id="s2"),
    lambda f: f["sources"][0].update(retrieved_at="2020-01-01T00:00:00+00:00"),
    lambda f: f["sources"].append(dict(f["sources"][0], source_id="s2")),
    lambda f: f["derivation"].update(owner_ruling={"ruled_by": "x"}),
])
def test_a_hand_edited_value_word_or_span_fails(data, filed, edit):
    edited = copy.deepcopy(filed)
    edit(edited)
    assert problem(data, edited) is not None


@pytest.mark.parametrize("kind", ["filed", "confirmed"])
@pytest.mark.parametrize("value", [128000.0000004, 128000.0, "128000", True])
def test_a_value_that_is_not_exactly_the_logged_value_fails(data, request, kind, value):
    fact = request.getfixturevalue(kind)
    assert problem(data, fact) is None
    assert problem(data, {**fact, "value": value}) is not None


def _counted_line(value, **change):
    """A complete harness read by two known families, both proving ``value`` on another page."""
    entry = {"template": TEMPLATE_V2, "subject": SUBJECT, "facet": FACET, "url": OTHER_URL,
             "epoch": EPOCH, "page_sha256": "a" * 64, "text_sha256": "b" * 64,
             "prompt_sha256": "c" * 64, "at": datetime.now(UTC).replace(microsecond=0).isoformat(),
             "complete": True, "harness": True, "agreed": True, "outcome": "filed",
             "agreed_value": value,
             "readers": [{"reader_id": rid, "family": f"family-{rid[-1]}", "version": "1.0",
                          "proof": "proved", "value": value}
                         for rid in ("reader-a", "reader-b")]}
    entry.update(change)
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize("other", [128000.0, 128000.0000004])
def test_a_later_read_of_the_values_float_takes_the_proof_out(data, filed, other):
    assert problem(data, filed, raws=[*data.raws(), _counted_line(128000)]) is None
    for epoch in (EPOCH, fact_epoch(filed)):
        raws = [*data.raws(), _counted_line(other, epoch=epoch)]
        assert problem(data, filed, raws=raws) is not None
    append(data, json.loads(_counted_line(other)))
    index, card = build(data)
    assert served(index).state != "known" and FACET in card.withheld_facets


def _kind_page(body):
    return b"<html><body><h1>Widget 7B</h1>" + body.encode() + b"</body></html>"


_FEATURES = ("<table><tr><th>Model</th><th>Streaming</th><th>Batch API</th></tr>"
             "<tr><td>Widget 7B</td><td>Yes</td><td>No</td></tr></table>")
_MODES = ("<table><tr><th>Model</th><th>Input</th><th>Output</th></tr>"
          "<tr><td>Widget 7B</td><td>Text, image</td><td>Text</td></tr></table>")


@pytest.mark.parametrize("facet, body, answers, value", [
    ("feature.streaming", _FEATURES,
     [{"quote": "Widget 7B | Yes | No", "support": ["Model | Streaming | Batch API"],
       "value": True}] * 2, True),
    ("feature.batch", _FEATURES,
     [{"quote": "Widget 7B | Yes | No", "support": ["Model | Streaming | Batch API"],
       "value": False}] * 2, False),
    ("model.release_date", "<p>Released March 5, 2026</p>",
     [{"quote": "Released March 5, 2026", "support": [], "value": "2026-03-05"}] * 2,
     "2026-03-05"),
    ("model.input_modalities", _MODES,
     [{"quote": "Text, image", "support": ["Model | Input | Output"], "value": v}
      for v in (["text", "image"], ["image", "text"])], ["image", "text"]),
    ("model.input_modalities", _MODES,
     [{"quote": "Text, image", "support": ["Model | Input | Output"], "value": v}
      for v in (["image", "text"], ["text", "image"])], ["image", "text"]),
])
def test_a_proof_of_each_kind_of_value_files_and_is_served(data, monkeypatch, facet, body,
                                                           answers, value):
    from tests.test_reader_template_v2 import answering

    open_facet(monkeypatch, facet)
    data.fact = dict(facet=facet, value=None, state="not_disclosed",
                     sources=[dict(source_id="s1", snapshot_ref="sha256:" + "0" * 64,
                                   cited_regions=["page"])], checked_sources=[])
    data.write()
    record = prove(facet=facet, readers=[answering("reader-a", answers[0]),
                                         answering("reader-b", answers[1])],
                   request=serve({URL: _kind_page(body)}))
    assert record["value"] == value
    file(data, record)
    assert problem(data, data.fact) is None
    index, card = build(data)
    shown = index.fact(SUBJECT, facet)
    assert shown.state == "known" and shown.value == value
    assert facet not in card.withheld_facets


def test_a_value_near_the_logged_value_is_not_served(data, filed):
    data.fact = {**filed, "value": 128000.0000004}
    index, card = build(data)
    assert served(index).value != 128000.0000004
    assert FACET in card.withheld_facets and not [f for f in card.cited_facts
                                                  if f["facet"] == FACET]


@pytest.mark.parametrize("value, logged, same", [
    (["text", "image"], ["image", "text"], True),
    (["text", "image"], ["text", "image"], True),
    (["text"], ["image", "text"], False),
    (["text", "image", "audio"], ["image", "text"], False),
    (["text", "image"], "text", False),
    ("text", ["text"], False),
])
def test_a_set_value_is_compared_as_a_set_of_exact_members(value, logged, same):
    from decision.proof_record import _outcome_problem

    facet = "model.input_modalities"
    reader = {"proof": "proved", "value": logged}
    line = {"outcome": "filed", "agreed": True, "agreed_value": logged,
            "readers": [reader, dict(reader)]}
    got = _outcome_problem({"value": value, "state": "known"}, {}, line, 0, None, facet, None)
    assert (got is None) is same, got


def _words(f, text):
    reader = block(f)["readers"][0]
    reader["words"][0]["text"] = text
    reader["spans"][0]["sha256"] = sha256(fold(text))


@pytest.mark.parametrize("edit", [
    lambda f: block(f)["readers"][0]["words"][0].update(text="200K tokens"),
    lambda f: _words(f, "200K tokens"),
    lambda f: block(f)["readers"][1].pop("words"),
    lambda f: block(f)["readers"][0]["spans"][0].pop("sha256"),
    lambda f: block(f).update(rule=PROOF_RULE),
])
def test_a_hand_edited_word_on_a_page_whose_host_lets_us_keep_copies_fails(data, kept, edit):
    edited = copy.deepcopy(kept)
    edit(edited)
    assert problem(data, edited) is not None


def _agreement_edited(data, fact, change):
    """The fact and log with its agreement line edited, the block naming the edited line."""
    agreement = block(fact)["agreement"]
    raws, edited = [], copy.deepcopy(fact)
    for raw in data.raws():
        if line_hash(raw) == agreement:
            entry = json.loads(raw)
            change(entry)
            raw = json.dumps(entry, sort_keys=True, ensure_ascii=False)
            block(edited)["agreement"] = line_hash(raw)
            block(edited)["epoch"] = entry["epoch"]
        raws.append(raw)
    return edited, raws


@pytest.mark.parametrize("change, why", [
    (lambda e: e.update(harness=False), "not a complete template @2 harness read"),
    (lambda e: e.update(complete=False), "not a complete template @2 harness read"),
    (lambda e: e["readers"][1].update(family=e["readers"][0]["family"]),
     "not a complete template @2 harness read"),
    (lambda e: e.update(subject="acme/gizmo-3"), "not this fact's"),
    (lambda e: e.update(epoch="reread:" + "4" * 63), "not the fact's epoch on the line's day"),
    (lambda e: e.update(epoch="def"), "not the fact's epoch on the line's day"),
])
def test_an_agreement_that_is_not_a_counted_read_of_this_fact_fails(data, filed, change, why):
    edited, raws = _agreement_edited(data, filed, lambda e: None)
    assert problem(data, edited, raws=raws) is None
    edited, raws = _agreement_edited(data, filed, change)
    got = problem(data, edited, raws=raws)
    assert got is not None and why in got, got


def test_a_block_under_the_new_template_with_an_at1_rule_fails(data, filed):
    from decision.cited_change import RULE

    edited = copy.deepcopy(filed)
    block(edited)["rule"] = RULE
    assert claims_proof(edited) and not is_proof(edited)
    assert problem(data, edited) is not None
    data.fact = edited
    index, card = build(data)
    assert served(index).state != "known" and FACET in card.withheld_facets


def test_a_later_conflict_in_the_epoch_takes_the_fact_out(data, filed):
    context = Context(facet=FACET, names=(NAME, "widget-7b"), others=(), lab_source=True,
                      related={}, today=today(), keeps_copies=False)
    read_page_v2(subject=SUBJECT, url=OTHER_URL, facet_id=FACET, subject_name=NAME,
                 page_bytes=OTHER_PAGE, readers=pair(BIG, BIG), epoch=EPOCH, ctx=context)
    assert entries(data)[-1]["outcome"] == "filed" and entries(data)[-1]["epoch"] == EPOCH
    assert problem(data, filed) is not None
    assert problem(data, filed, raws=data.raws()[:-1]) is None


def test_a_conflict_in_the_facts_own_epoch_takes_the_fact_out(data, filed):
    from decision.proof_gate import prove as entry

    before = data.raws()
    out = entry(subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(BIG, BIG),
                request=serve({OTHER_URL: OTHER_PAGE}))
    assert out.reason == "conflict"  # the gate counts the block's epoch too
    assert entries(data)[-1]["epoch"] == fact_epoch(filed) != EPOCH
    assert problem(data, filed) is not None
    assert problem(data, filed, raws=before) is None


def _stale(*named, epoch=EPOCH, url=URL):
    """A stale line as the gate writes it (``proof_gate._mark_stale``), naming ``named``."""
    from decision.proof import STALE_KIND

    return json.dumps({"template": TEMPLATE_V2, "kind": STALE_KIND, "harness": True,
                       "subject": SUBJECT, "facet": FACET, "epoch": epoch,
                       "at": datetime.now(UTC).replace(microsecond=0).isoformat(), "url": url,
                       "text_sha256": "9" * 64, "own_fetch": True, "stale": list(named)},
                      sort_keys=True, ensure_ascii=False)


def _later_read(data):
    """A later read in the agreement's epoch, proving another value on another page."""
    context = Context(facet=FACET, names=(NAME, "widget-7b"), others=(), lab_source=True,
                      related={}, today=today(), keeps_copies=False)
    _, line = read_page_v2(subject=SUBJECT, url=OTHER_URL, facet_id=FACET, subject_name=NAME,
                           page_bytes=OTHER_PAGE, readers=pair(BIG, BIG), epoch=EPOCH,
                           ctx=context)
    return line


def test_a_stale_agreement_takes_its_proof_out(data, filed):
    raws = [*data.raws(), _stale(block(filed)["agreement"])]
    assert problem(data, filed, raws=raws) is not None


def test_a_stale_agreement_and_a_later_read_of_another_value_take_the_proof_out(data, filed):
    _later_read(data)
    assert problem(data, filed) is not None  # a conflict while both stand
    raws = [*data.raws(), _stale(block(filed)["agreement"])]
    assert problem(data, filed, raws=raws) is not None


def test_a_stale_confirmation_takes_its_proof_out(data, confirmed):
    assert problem(data, confirmed) is None
    raws = [*data.raws(), _stale(block(confirmed)["confirm"])]
    assert problem(data, confirmed, raws=raws) is not None


def test_a_stale_line_in_the_facts_own_epoch_naming_the_agreement_takes_the_proof_out(
        data, filed):
    own = fact_epoch(filed)
    assert own != EPOCH
    raws = [*data.raws(), _stale(block(filed)["agreement"], epoch=own)]
    assert problem(data, filed, raws=raws) is not None


def _unfetched(*named, **kw):
    """A stale line that does not say it is the gate's own fetch."""
    entry = json.loads(_stale(*named, **kw))
    del entry["own_fetch"]
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def test_a_stale_line_not_from_the_gates_own_fetch_unblocks_nothing(data, filed):
    later = _later_read(data)
    assert problem(data, filed) is not None
    raws = [*data.raws(), _unfetched(line_hash(later), url=OTHER_URL)]
    assert problem(data, filed, raws=raws) is not None
    assert problem(data, filed, raws=[*data.raws(), _stale(line_hash(later), url=OTHER_URL)]) \
        is None


def test_a_stale_line_not_from_the_gates_own_fetch_takes_no_proof_out(data, filed):
    raws = [*data.raws(), _unfetched(block(filed)["agreement"])]
    assert problem(data, filed, raws=raws) is None


def test_a_stale_line_naming_another_read_leaves_the_proof_standing(data, filed):
    later = _later_read(data)
    raws = [*data.raws(), _stale(line_hash(later), url=OTHER_URL)]
    assert problem(data, filed, raws=raws) is None


def test_a_template_at1_line_in_either_epoch_takes_the_fact_out(data, filed):
    for epoch in (EPOCH, fact_epoch(filed)):
        raws = [*data.raws(), json.dumps({"subject": SUBJECT, "facet": FACET, "epoch": epoch,
                                          "complete": False, "readers": []})]
        assert problem(data, filed, raws=raws) is not None


def test_an_attempt_in_another_epoch_after_the_agreement_takes_the_fact_out(data, filed):
    raws = [*data.raws(), json.dumps({"template": TEMPLATE_V2, "subject": SUBJECT,
                                      "facet": FACET, "epoch": "def9", "complete": False,
                                      "readers": []})]
    assert problem(data, filed, raws=raws) is not None


def test_the_build_reads_the_lines_logged_on_or_before_its_cutoff(data, filed):
    later = {"template": TEMPLATE_V2, "subject": SUBJECT, "facet": FACET, "url": OTHER_URL,
             "epoch": EPOCH, "page_sha256": "a" * 64, "text_sha256": "b" * 64,
             "prompt_sha256": "c" * 64, "at": "2099-01-01T00:00:00+00:00", "complete": True,
             "harness": True, "agreed": True, "outcome": "filed", "agreed_value": 200000,
             "readers": [{"reader_id": rid, "family": f"family-{rid[-1]}", "version": "1.0",
                          "proof": "proved", "value": 200000}
                         for rid in ("reader-a", "reader-b")]}
    raws = [*data.raws(), json.dumps(later)]
    assert problem(data, filed, raws=raws) is None
    assert problem(data, filed, raws=raws, cutoff=datetime(2099, 1, 2).date()) is not None
    assert problem(data, filed, cutoff=today() - timedelta(days=400)) is not None


def test_the_build_does_not_change_with_the_day_it_runs(data, filed, monkeypatch):
    import decision.cited_reader as reader_module

    for day in (datetime(2026, 11, 1, tzinfo=UTC), datetime(2031, 6, 1, tzinfo=UTC)):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return day

        monkeypatch.setattr(reader_module, "datetime", Clock)
        assert problem(data, filed) is None


def test_a_held_fact_is_not_served(data, filed):
    from tests.snapshot_records import verification

    path = data.root / "verification/log.jsonl"
    path.write_text(json.dumps(verification("fact", f"{SUBJECT}#{FACET}", "mismatch",
                                            value=128000)) + "\n")
    from decision.owner_ruling import read_json_lines
    from decision.snapshot import _Compiler

    ranked = _Compiler._verification_log(read_json_lines(path))
    assert proof_problem(filed, SUBJECT, log=AttemptLog(data.raws()), verdicts=ranked,
                         sources={s["id"]: s["url"] for s in data.sources},
                         cutoff=today(), refusals=()) is not None
    index, card = build(data)
    assert served(index).state != "known"
    assert FACET in card.withheld_facets and not [f for f in card.cited_facts
                                                  if f["facet"] == FACET]


# --- found by one --------------------------------------------------------------------------------


def _confirmation(data):
    raw = data.raws()[-1]
    assert json.loads(raw)["kind"] == "confirm"
    return raw


@pytest.mark.parametrize("change", [
    {"epoch": "def2"},
    {"url": OTHER_URL},
    {"page_sha256": "a" * 64},
    {"text_sha256": "b" * 64},
    {"states": False},
    {"read": "sha256:" + "0" * 64},
    {"confirmer": {"reader_id": "reader-a", "family": "family-a", "version": "1.0"}},
    {"template": TEMPLATE_V2},
    "late",
])
def test_found_by_one_without_its_confirmation_fails(data, confirmed, change):
    assert problem(data, confirmed) is None
    assert block(confirmed)["found_by_one_confirmed"] is True
    for edit in (lambda b: b.pop("confirm"), lambda b: b.update(confirm="sha256:" + "0" * 64),
                 lambda b: b.pop("found_by_one_confirmed")):
        edited = copy.deepcopy(confirmed)
        edit(block(edited))
        assert problem(data, edited) is not None
    assert problem(data, confirmed, raws=data.raws()[:-1]) is not None
    entry = json.loads(_confirmation(data))
    if change == "late":
        at = datetime.fromisoformat(entry["at"]) + timedelta(hours=2)
        entry["at"] = at.isoformat()
    else:
        entry.update(change)
    raw = json.dumps(entry, sort_keys=True, ensure_ascii=False)
    edited = copy.deepcopy(confirmed)
    block(edited)["confirm"] = line_hash(raw)
    assert problem(data, edited, raws=[*data.raws()[:-1], raw]) is not None


# --- the held list -------------------------------------------------------------------------------


def _refiled(data, fact, raws=None):
    from decision.held_list import refiled_at

    return refiled_at(fact, SUBJECT, log=AttemptLog(data.raws() if raws is None else raws),
                      verdicts=verdicts(), sources={s["id"]: s["url"] for s in data.sources},
                      cutoff=today())


def test_a_held_listing_ends_on_a_proof_refile(data, filed):
    agreement = next(e for e in entries(data) if line_hash(json.dumps(
        e, sort_keys=True, ensure_ascii=False)) == block(filed)["agreement"])
    assert _refiled(data, filed) == datetime.fromisoformat(agreement["at"])
    edited = copy.deepcopy(filed)
    edited["value"] = 200000
    assert _refiled(data, edited) is None


def test_a_held_listing_ends_on_a_confirmed_proof_at_its_confirmation(data, confirmed):
    at = json.loads(_confirmation(data))["at"]
    assert _refiled(data, confirmed) == datetime.fromisoformat(at)
    assert _refiled(data, confirmed, raws=data.raws()[:-1]) is None


# --- the site loader -----------------------------------------------------------------------------


def test_the_site_loader_withholds_what_the_build_refuses(data, filed, monkeypatch):
    data.fact = copy.deepcopy(filed)
    data.fact["value"] = 200000
    index, card = build(data)
    assert served(index).state != "known"
    assert FACET in card.withheld_facets and not [f for f in card.cited_facts
                                                  if f["facet"] == FACET]
    # It is the one test that keeps it out: without it the edited value would be served.
    import decision.proof_record as rule

    monkeypatch.setattr(rule, "proof_problem", lambda *a, **k: None)
    index, card = build(data)
    assert served(index).value == 200000 and FACET not in card.withheld_facets


def test_the_build_reads_the_attempt_log_when_a_card_claims_a_proof(data, filed):
    from decision.snapshot import collect_repo

    (data.root / "benchmarks").mkdir(exist_ok=True)
    assert list(collect_repo(data.root).cited_attempt_lines) == data.raws()


# --- template @1 ---------------------------------------------------------------------------------


def test_an_at1_block_is_served_as_before(data, monkeypatch):
    close_facet(monkeypatch, FACET)
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1", readers=v1_pair(128000),
                       request=serve())
    assert out.changed
    file(data, out.record)
    assert not claims_proof(data.fact)
    import decision.proof_record as rule

    def never(*a, **k):
        raise AssertionError("an @1 block is not asked the proof test")
    monkeypatch.setattr(rule, "proof_problem", never)
    index, card = build(data)
    shown = served(index)
    assert (shown.state, shown.value) == ("known", 128000)
    assert index.record(shown.record_id)["citation"]["status"] == "cited"
    (cited,) = [f for f in card.cited_facts if f["facet"] == FACET]
    assert cited["value"] == 128000 and FACET not in card.withheld_facets


# --- @2 lines are not @1 agreements --------------------------------------------------------------


def test_a_clearing_refuses_an_at2_line_as_its_agreement(data, opened):
    from decision.quarantine_clearing import agreement_problem

    prove()
    (entry,) = entries(data)
    assert entry["template"] == TEMPLATE_V2 and entry["agreed"] is True
    assert agreement_problem(entry, 128000, FACET) is not None


def test_a_clearing_takes_an_at1_line_as_before(data, monkeypatch):
    from decision.quarantine_clearing import agreement_problem

    close_facet(monkeypatch, FACET)
    assert cited_change(subject=SUBJECT, facet=FACET, source_id="s1", readers=v1_pair(128000),
                        request=serve()).changed
    (entry,) = entries(data)
    assert "template" not in entry and agreement_problem(entry, 128000, FACET) is None


def test_a_release_refuses_an_at2_line_as_its_agreement(data, opened):
    from decision.quarantine_clearing import agreement_problem, verdict_sha256
    from decision.stale_hold_release import BLOCK, DECIDED_BY, RULE, _target, release_problem

    record = prove()
    (raw,) = data.raws()
    key = ("fact", f"{SUBJECT}#{FACET}", "sha256:" + "1" * 64)
    verdict = {"outcome": "mismatch", "date": "2026-12-01"}
    fact = copy.deepcopy(record)
    fact["derivation"]["cited_change"][BLOCK] = {
        "rule": RULE, "decided_by": DECIDED_BY, "subject": SUBJECT, "target": _target(key),
        "verdict_sha256": verdict_sha256(verdict), "verdict_date": verdict["date"],
        "agreement": line_hash(raw)}
    got = release_problem(fact, SUBJECT, key, verdict, log=AttemptLog([raw]),
                          sources={"s1": data.sources[0]}, releases=(), cutoff=today())
    assert got is not None and got == agreement_problem(json.loads(raw), 128000, FACET)
