"""MODEL-646: the card record a template @2 read files, and its block.

``proof_record`` makes the fact and its ``derivation.cited_change`` block from a logged read.
For a page whose host does not let us keep copies the block holds line numbers and lengths
only: no words, no span hash, and no reader's value that is not a value of the fact. For a
page whose host lets us keep copies it also holds the quoted words, each with its span's hash
(``words_problem``). A proof block is internal (``owner_ruling.has_internal``) and is served
without it; a block the @1 gate files keeps its shape, and a proof block is none of the @1
kinds. Nothing here calls a reader or the network.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import socket
from datetime import UTC, datetime

import pytest

from decision import held_list
from decision.cited_reader import TEMPLATE, TEMPLATE_V2, sha256, text_sha256
from decision.owner_ruling import has_internal, served_fact
from decision.page_lines import fold
from decision.proof import Checked
from decision.proof_record import (
    DECIDED_BY,
    PROOF_RETAINED_RULE,
    PROOF_RULE,
    is_proof,
    proof_record,
    words_problem,
)
from decision.quarantine_clearing import line_hash
from decision.reconfirmation import is_reconfirmation
from decision.retained_correction import is_confirmation, is_correction
from decision.retention import cite_only_hosts
from tests import test_cited_change as gate
from tests.test_cited_change import FACET, SUBJECT
from tests.test_cited_change import HF as RETAINING_URL
from tests.test_cited_change import URL as CITE_ONLY_URL
from tests.test_reader_template_v2 import (
    EPOCH,
    GUESS,
    HEADER,
    MARKER,
    NAME,
    PROVED,
    QUOTE,
    READ_PAGE,
    SILENT,
    TOOLS,
    answering,
    assert_no_words,
    close_facet,
    confirm,
    ctx,
    fake_check,
    open_facet,
    terms,
)
from tests.test_reader_template_v2 import (
    read as read_v2,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture
def data(tmp_path, monkeypatch):
    out = gate.Data(tmp_path / "data", monkeypatch)
    terms(out, kept=(RETAINING_URL, "restricts"))
    return out


@pytest.fixture
def opened(monkeypatch):
    assert open_facet(monkeypatch, FACET) == 3
    return EPOCH


BLOCK_KEYS = {"rule", "decided_by", "template", "read_date", "sha256", "text_sha256", "url",
              "epoch", "agreement", "previous_value", "previous_sources", "resolved_urls",
              "readers"}
READER_KEYS = {"reader_id", "family", "version", "value", "reader_value", "proof", "rule",
               "prompt_sha256", "manifest", "spans"}
VALUE = 128000
FILED = 131072
NOW = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)


def a_read(data, host="cite_only", readers=None):
    """The answers and the line of one template @2 read of the page on a host of that kind."""
    url, keeps = (CITE_ONLY_URL, False) if host == "cite_only" else (RETAINING_URL, True)
    readers = readers or [answering("reader-a", PROVED), answering("reader-b", PROVED)]
    answers, line = read(readers, url=url, context=ctx(keeps))
    return answers, line


def record(data, got, line, host="cite_only", **changes):
    row = data.sources[0] if host == "cite_only" else data.sources[1]
    args = dict(subject=SUBJECT, subject_name=NAME, facet_id=FACET, value=VALUE, state="known",
                row=row,
                source_id=row["id"], read_at=NOW, page_bytes=READ_PAGE, answers=got,
                epoch=EPOCH, agreement_line=line, confirm_line=None, previous=FILED,
                previous_sources=["s1"], resolved=[], retaining=host != "cite_only")
    args.update(changes)
    return proof_record(**args)


def block_of(fact):
    return fact["derivation"]["cited_change"]


#: The cited regions of both fixture rows: the whole page.
PAGE_REGIONS = {"normaliser": "text-default",
                "cited_regions": [{"id": "page", "locator": {"kind": "page", "value": ""}}]}


def region(page=READ_PAGE):
    """The hash of the source row's cited regions on the page read: both rows cite the page."""
    from decision.ruling_reread import region_sha256

    return region_sha256(PAGE_REGIONS, page)


def read(readers, *, page=READ_PAGE, **more):
    """A template @2 read that logs the page's region hash, as the gate entry always does."""
    more.setdefault("region_sha256", region(page))
    return read_v2(readers, page=page, **more)


def test_a_cite_only_block_holds_no_words(data, opened):
    answers, line = a_read(data)
    fact = record(data, answers, line)
    block = block_of(fact)
    assert set(fact) == {"subject", "facet", "value", "state", "resolution", "source",
                         "derivation"}
    assert (fact["subject"], fact["facet"], fact["value"], fact["state"], fact["resolution"]) \
        == (SUBJECT, FACET, VALUE, "known", "cited")
    assert fact["source"] == {"source_id": "s1", "snapshot_ref": f"sha256:{sha256(READ_PAGE)}",
                              "retrieved_at": "2026-12-10T09:30:00+00:00",
                              "cited_regions": ["page"]}
    assert set(block) == BLOCK_KEYS
    assert (block["rule"], block["decided_by"], block["template"], block["read_date"],
            block["url"], block["epoch"]) \
        == (PROOF_RULE, DECIDED_BY, TEMPLATE_V2, "2026-12-10", CITE_ONLY_URL, EPOCH)
    assert (block["sha256"], block["text_sha256"]) == (sha256(READ_PAGE), text_sha256(READ_PAGE))
    assert block["agreement"] == line_hash(line)
    assert (block["previous_value"], block["previous_sources"], block["resolved_urls"]) \
        == (FILED, ["s1"], [])
    for logged, answer in zip(block["readers"], answers, strict=True):
        assert set(logged) == READER_KEYS
        assert "words" not in logged
        assert (logged["reader_id"], logged["family"], logged["version"], logged["value"],
                logged["reader_value"], logged["proof"], logged["rule"]) \
            == (answer.reader_id, answer.family, answer.version, VALUE, VALUE, "proved",
                "tokens@1")
        assert (logged["prompt_sha256"], logged["manifest"]) \
            == (answer.prompt_sha256, answer.manifest)
        assert logged["spans"] == [{"role": "quote", "line": 3, "length": len(fold(QUOTE))},
                                   {"role": "header", "line": 2, "length": len(fold(HEADER))}]
    dumped = json.dumps(block, ensure_ascii=False)
    assert_no_words(dumped.encode("utf-8"))
    for words in (QUOTE, HEADER):
        assert sha256(fold(words)) not in dumped
    assert words_problem(block, False) is None


def test_a_cite_only_record_refuses_a_span_hash(data, opened):
    answers, line = a_read(data)
    hashed = [dataclasses.replace(a, checked=dataclasses.replace(
        a.checked, spans=tuple(dataclasses.replace(s, sha256=sha256(fold(QUOTE)))
                               for s in a.checked.spans))) for a in answers]
    with pytest.raises(ValueError, match="span hash"):
        record(data, hashed, line)


def test_a_page_whose_host_lets_us_keep_copies_is_filed_as_one(data, opened):
    answers, line = a_read(data, "retaining")
    assert all(s.sha256 for a in answers for s in a.checked.spans)
    record(data, answers, line, "retaining")
    with pytest.raises(ValueError, match="lets us keep copies"):
        record(data, answers, line, "retaining", retaining=False)


def test_a_retained_record_refuses_answers_read_without_span_hashes(data, opened):
    terms(data)  # a register that classes no host: the page is read as one we may not keep
    answers, line = read([answering("reader-a", PROVED), answering("reader-b", PROVED)],
                         url=RETAINING_URL, context=ctx(False))
    assert all(s.sha256 is None for a in answers for s in a.checked.spans)
    terms(data, kept=(RETAINING_URL, "restricts"))
    cite_only_hosts.cache_clear()  # the register is cached per data directory
    with pytest.raises(ValueError, match="span with no hash"):
        record(data, answers, line, "retaining")


def test_a_retained_block_holds_words_that_hash_to_their_spans(data, opened):
    readers = [answering("reader-a", {**PROVED, "quote": "128k  TOKENS",
                                      "support": ["model | context WINDOW"]}),
               answering("reader-b", PROVED)]
    answers, line = a_read(data, "retaining", readers)
    block = block_of(record(data, answers, line, "retaining"))
    assert set(block) == BLOCK_KEYS
    assert (block["rule"], block["decided_by"], block["url"]) \
        == (PROOF_RETAINED_RULE, DECIDED_BY, RETAINING_URL)
    given = [("128k  TOKENS", "model | context WINDOW"), (QUOTE, HEADER)]
    for logged, (quote, header) in zip(block["readers"], given, strict=True):
        assert set(logged) == READER_KEYS | {"words"}
        assert logged["words"] == [{"role": "quote", "text": quote},
                                   {"role": "header", "text": header}]
        assert logged["spans"] == [
            {"role": "quote", "line": 3, "length": len(fold(QUOTE)),
             "sha256": sha256(fold(QUOTE))},
            {"role": "header", "line": 2, "length": len(fold(HEADER)),
             "sha256": sha256(fold(HEADER))}]
    assert words_problem(block, True) is None
    assert words_problem(block, False) is not None
    assert MARKER not in json.dumps(block)


def _word(block, **changes):
    block["readers"][0]["words"][0].update(changes)


@pytest.mark.parametrize("edit", [
    lambda b: _word(b, text="256K tokens"),
    lambda b: _word(b, role="heading"),
    lambda b: b["readers"][0]["words"].append({"role": "quote", "text": QUOTE}),
    lambda b: b["readers"][0]["words"].append("128K tokens"),
    lambda b: _word(b, text=None),
    lambda b: b["readers"][0]["spans"][1].pop("sha256"),
    lambda b: b["readers"][1]["spans"].append(dict(b["readers"][1]["spans"][0])),
    lambda b: b["readers"][1].update(words="128K tokens"),
    lambda b: b["readers"][1].update(spans="quote"),
    lambda b: b.update(readers={}),
    lambda b: b["readers"][0].pop("words"),
    lambda b: b["readers"][1]["words"].pop(),
])
def test_words_problem_refuses_words_that_are_not_their_spans(data, opened, edit):
    answers, line = a_read(data, "retaining")
    block = block_of(record(data, answers, line, "retaining"))
    assert words_problem(block, True) is None
    edited = copy.deepcopy(block)
    edit(edited)
    assert words_problem(edited, True) is not None


def test_a_silent_reader_needs_no_words(data, opened):
    answers, line = a_read(data, "retaining", [answering("reader-a", SILENT),
                                               answering("reader-b", SILENT)])
    block = block_of(record(data, answers, line, "retaining", value=None,
                            state="not_disclosed"))
    assert [r["words"] for r in block["readers"]] == [[], []]
    block["readers"][0].pop("words")
    assert words_problem(block, True) is None


def test_words_problem_refuses_words_and_hashes_on_a_cite_only_block(data, opened):
    answers, line = a_read(data)
    block = block_of(record(data, answers, line))
    worded = copy.deepcopy(block)
    worded["readers"][0]["words"] = []
    hashed = copy.deepcopy(block)
    hashed["readers"][1]["spans"][0]["sha256"] = sha256(fold(QUOTE))
    for edited in (worded, hashed):
        assert words_problem(edited, False) is not None
        assert words_problem(edited, None) is not None  # only True is a page we may keep
    assert words_problem("not a block", False) is not None


def at1_record(monkeypatch):
    """A record the @1 gate files, read before the fact's proof block opens: an epoch never
    holds lines of both reader templates."""
    close_facet(monkeypatch, FACET)
    filed = gate.run().record
    assert filed is not None
    open_facet(monkeypatch, FACET)
    return filed


def test_a_proof_block_is_internal_and_served_without_it(data, monkeypatch):
    at1 = at1_record(monkeypatch)
    for host in ("cite_only", "retaining"):
        answers, line = a_read(data, host)
        fact = record(data, answers, line, host)
        assert is_proof(fact) and has_internal(fact)
        served = served_fact(fact)
        assert "derivation" not in served
        assert served == {k: v for k, v in fact.items() if k != "derivation"}
        assert QUOTE not in json.dumps(served)
    assert not is_proof(at1) and not has_internal(at1)
    assert served_fact(at1) == at1


def test_an_at1_block_still_validates_and_a_proof_block_is_no_at1_kind(data, monkeypatch):
    at1_block = at1_record(monkeypatch)["derivation"]["cited_change"]
    assert held_list._gate_shaped(at1_block, FACET)
    answers, line = a_read(data)
    f2 = record(data, answers, line)
    proof_block = f2["derivation"]["cited_change"]
    assert not (held_list._gate_shaped(proof_block, FACET) or is_reconfirmation(f2)
                or is_correction(f2) or is_confirmation(f2))
    for kind in (PROOF_RULE, PROOF_RETAINED_RULE):
        assert is_proof({"derivation": {"cited_change": {**at1_block, "rule": kind}}})


@pytest.mark.parametrize("fact", [
    {}, {"derivation": None}, {"derivation": {"cited_change": "proof-cited-change@1"}},
    {"derivation": {"cited_change": {"rule": "two-readers-cited-change@3"}}},
    {"derivation": {"owner_ruling": {"rule": PROOF_RULE}}}, "proof-cited-change@1", None,
])
def test_is_proof_is_false_for_any_other_fact(fact):
    assert not is_proof(fact)


def test_a_confirmed_found_by_one(data, opened):
    answers, found = a_read(data, readers=[answering("reader-a", PROVED),
                                           answering("reader-b", SILENT)])
    assert json.loads(found)["outcome"] == "found_by_one"
    with pytest.raises(ValueError):  # found by one, and no confirmation
        record(data, answers, found)
    states, confirm_line = confirm(answering("reader-b", {"states": True}), found)
    assert states is True
    block = block_of(record(data, answers, found, confirm_line=confirm_line))
    assert set(block) == BLOCK_KEYS | {"confirm", "found_by_one_confirmed"}
    assert (block["agreement"], block["confirm"], block["found_by_one_confirmed"]) \
        == (line_hash(found), line_hash(confirm_line), True)
    assert [r["proof"] for r in block["readers"]] == ["proved", "silent"]
    assert block["readers"][1]["spans"] == [] and block["readers"][1]["value"] is None
    assert_no_words(json.dumps(block).encode("utf-8"))

    filed, line = a_read(data)
    with pytest.raises(ValueError):  # both proved: there is nothing to confirm
        record(data, filed, line, confirm_line=confirm_line)


def test_a_confirmation_line_must_say_yes_to_the_agreement_line(data, opened):
    one = read([answering("reader-a", PROVED), answering("reader-b", SILENT)])
    other = read([answering("reader-a", PROVED), answering("reader-b", SILENT)],
                 own_fetch=True)  # a line of its own text, so a read of its own
    _, says_no = confirm(answering("reader-b", {"states": False}), one[1])
    _, says_yes = confirm(answering("reader-b", {"states": True}), other[1])
    block = block_of(record(data, *other, confirm_line=says_yes))
    assert block["confirm"] == line_hash(says_yes)
    for answers, line, confirm_line in ((*one, says_no), (*one, says_yes),
                                        (*other, "not a line"), (*other, json.dumps([]))):
        with pytest.raises(ValueError):
            record(data, answers, line, confirm_line=confirm_line)


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
def test_an_agreed_silence_record(data, opened, host):
    answers, line = a_read(data, host, [answering("reader-a", SILENT),
                                        answering("reader-b", SILENT)])
    assert json.loads(line)["outcome"] == "silence"
    fact = record(data, answers, line, host, value=None, state="not_disclosed")
    assert (fact["value"], fact["state"]) == (None, "not_disclosed")
    block = block_of(fact)
    assert set(block) == BLOCK_KEYS and block["agreement"] == line_hash(line)
    assert block["rule"] == (PROOF_RULE if host == "cite_only" else PROOF_RETAINED_RULE)
    for logged in block["readers"]:
        assert (logged["proof"], logged["value"], logged["reader_value"], logged["spans"]) \
            == ("silent", None, None, [])
        assert logged.get("words", []) == []
        assert set(logged) == READER_KEYS | ({"words"} if host != "cite_only" else set())
    assert words_problem(block, host != "cite_only") is None
    assert is_proof(fact) and has_internal(fact)
    for change in (dict(value=VALUE), dict(state="known"), dict(state="unknown"),
                   dict(value=VALUE, state="known"), dict(confirm_line=line)):
        with pytest.raises(ValueError):
            record(data, answers, line, host, **{"value": None, "state": "not_disclosed",
                                                 **change})


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
def test_a_failed_readers_words_off_the_page_are_not_on_the_block(data, opened, host):
    stray = "Lantern window of 512K tokens"
    answers, found = a_read(data, host, [
        answering("reader-a", PROVED),
        answering("reader-b", {"quote": stray, "support": [HEADER], "value": 512000})])
    assert [a.checked.status for a in answers] == ["proved", "failed"]
    assert answers[1].checked.spans == ()
    url = CITE_ONLY_URL if host == "cite_only" else RETAINING_URL
    _, confirm_line = confirm(answering("reader-b", {"states": True}), found, url=url)
    block = block_of(record(data, answers, found, host, confirm_line=confirm_line))
    failed = block["readers"][1]
    assert (failed["proof"], failed["value"], failed["spans"]) == ("failed", None, [])
    assert failed.get("words", []) == []
    dumped = json.dumps(block, ensure_ascii=False)
    for spelling in (stray, stray.casefold(), fold(stray), "Lantern"):
        assert spelling not in dumped
    if host == "cite_only":
        assert_no_words(dumped.encode("utf-8"), stray)
    else:
        assert block["readers"][0]["words"] == [{"role": "quote", "text": QUOTE},
                                                {"role": "header", "text": HEADER}]
        assert words_problem(block, True) is None


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
def test_a_reader_value_of_page_words_is_not_on_the_block(data, opened, host):
    words = f"Widget 7B | {QUOTE} Shipping notes: {MARKER}"
    answers, line = a_read(data, host, [answering("reader-a", {**PROVED, "value": words}),
                                        answering("reader-b", PROVED)])
    block = block_of(record(data, answers, line, host))
    first, second = block["readers"]
    assert (first["reader_value"], first["reader_value_kept"]) == (None, False)
    assert set(first) == READER_KEYS | {"reader_value_kept"} | ({"words"} if host != "cite_only"
                                                                else set())
    assert second["reader_value"] == VALUE and "reader_value_kept" not in second
    dumped = json.dumps(block, ensure_ascii=False)
    for spelling in (words, words.casefold(), fold(words), MARKER, "Shipping notes"):
        assert spelling not in dumped
    if host == "cite_only":
        assert_no_words(dumped.encode("utf-8"), words)


def _three(answers):
    return [*answers, answers[0]]


def _unchecked(answers):
    return [dataclasses.replace(answers[0], manifest={**answers[0].manifest, "template": "x"}),
            answers[1]]


@pytest.mark.parametrize("change", [
    lambda d, a: dict(retaining="no"),
    lambda d, a: dict(answers=_three(a)),
    lambda d, a: dict(answers=a[:1]),
    lambda d, a: dict(answers=[a[0], "reader-b"]),
    lambda d, a: dict(answers=_unchecked(a)),
    lambda d, a: dict(value=262144),
    lambda d, a: dict(state="not_disclosed"),
    lambda d, a: dict(read_at=datetime(2026, 12, 10, 9, 30)),
    lambda d, a: dict(agreement_line=None),
    lambda d, a: dict(page_bytes=READ_PAGE.decode()),
    # A page whose host we may not keep, filed as one we may keep.
    lambda d, a: dict(retaining=True),
])
def test_proof_record_refuses_a_callers_mistake(data, opened, change):
    answers, line = a_read(data)
    record(data, answers, line)
    with pytest.raises(ValueError):
        record(data, answers, line, **change(data, answers))


def test_the_record_writes_the_proved_value(data, opened):
    answers, line = a_read(data)
    assert json.dumps(answers[0].checked.value) == "128000"
    fact = record(data, answers, line, value=128000)
    assert json.dumps(fact["value"]) == "128000"
    for value in (128000.0, 128000.0000004, "128000"):
        with pytest.raises(ValueError, match="not the proved value"):
            record(data, answers, line, value=value)


@pytest.mark.parametrize("change", [
    dict(previous_sources="s1"), dict(resolved="https://docs.acme.example/models/widget-7b"),
    dict(previous_sources=b"s1"), dict(resolved=b"https://docs.acme.example/"),
    dict(previous_sources=[1]), dict(resolved=[None]), dict(previous_sources=None),
])
def test_previous_sources_and_resolved_urls_are_sequences_of_text(data, opened, change):
    answers, line = a_read(data)
    with pytest.raises(ValueError, match="sequence of text"):
        record(data, answers, line, **change)


def test_proof_record_refuses_a_conflict_and_a_read_not_found(data, opened, monkeypatch):
    answers, line = a_read(data, readers=[answering("reader-a", GUESS),
                                          answering("reader-b", SILENT)])
    assert json.loads(line)["outcome"] == "not_found"
    with pytest.raises(ValueError, match="not_found"):
        record(data, answers, line)
    fake_check(monkeypatch, {QUOTE: Checked("proved", None, None, "tokens@1", 128000, ()),
                             "other": Checked("proved", None, None, "tokens@1", 200000, ())})
    answers, line = a_read(data, readers=[answering("reader-a", PROVED),
                                          answering("reader-b", {**PROVED, "quote": "other"})])
    assert json.loads(line)["outcome"] == "conflict"
    with pytest.raises(ValueError, match="conflict"):
        record(data, answers, line)


def _dumps(entry):
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def _line_with(line, **changes):
    return _dumps({**json.loads(line), **changes})


def _reader_with(line, at, **changes):
    entry = json.loads(line)
    entry["readers"][at].update(changes)
    return _dumps(entry)


def _readers(line, edit):
    entry = json.loads(line)
    entry["readers"] = edit(entry["readers"])
    return _dumps(entry)


@pytest.mark.parametrize("forge", [
    lambda line: QUOTE,
    lambda line: _dumps([]),
    lambda line: _line_with(line, template=TEMPLATE),
    lambda line: _line_with(line, complete=False),
    lambda line: _line_with(line, subject="acme/widget-7b"),
    lambda line: _line_with(line, facet=TOOLS),
    lambda line: _line_with(line, url="https://docs.acme.example/models/gizmo-3"),
    lambda line: _line_with(line, epoch="def4"),
    lambda line: _line_with(line, page_sha256=sha256(b"Gizmo 3")),
    lambda line: _line_with(line, prompt_sha256=sha256(fold(QUOTE))),
    lambda line: _line_with(line, outcome="found_by_one"),
    lambda line: _line_with(line, agreed=None),
    lambda line: _line_with(line, agreed=1),
    lambda line: _line_with(line, kind="split"),
    lambda line: _readers(line, lambda r: r[:1]),
    lambda line: _readers(line, lambda r: [*r, r[0]]),
    lambda line: _readers(line, lambda r: r[::-1]),
    lambda line: _reader_with(line, 0, reader_id="reader-c"),
    lambda line: _reader_with(line, 1, family="family-c"),
    lambda line: _reader_with(line, 0, version="2.0"),
    lambda line: _reader_with(line, 1, proof="failed"),
], ids=["a quote", "not an object", "template @1", "incomplete", "another subject",
        "another fact", "another page address", "another epoch", "other page bytes",
        "a quote's hash as its prompt hash", "another outcome", "another agreement",
        "agreed as a number", "a kind of another outcome", "one reader", "three readers",
        "readers in another order", "another reader id", "another family",
        "another version", "another result"])
def test_the_agreement_line_is_the_logged_line_of_these_answers(data, opened, forge):
    answers, line = a_read(data)
    record(data, answers, line)
    with pytest.raises(ValueError, match="agreement line"):
        record(data, answers, line, agreement_line=forge(line))


def _without_key(entry, key):
    return {k: v for k, v in entry.items() if k != key}


@pytest.mark.parametrize("forge", [
    lambda e: {k: e[k] for k in ("template", "kind", "read", "states")},
    lambda e: {**e, "subject": "acme/widget-7b"},
    lambda e: {**e, "facet": TOOLS},
    lambda e: {**e, "url": "https://docs.acme.example/models/gizmo-3"},
    lambda e: {**e, "epoch": "def4"},
    lambda e: {**e, "page_sha256": sha256(b"Gizmo 3")},
    lambda e: _without_key(e, "confirmer"),
    lambda e: {**e, "confirmer": "reader-b"},
    lambda e: {**e, "confirmer": {"reader_id": "reader-a", "family": "family-a",
                                  "version": "1.0"}},
    lambda e: {**e, "confirmer": {**e["confirmer"], "family": "family-c"}},
    lambda e: {**e, "confirmer": {**e["confirmer"], "version": "2.0"}},
], ids=["four keys", "another subject", "another fact", "another page address",
        "another epoch", "other page bytes", "no confirmer", "a confirmer that is text",
        "the reader that proved", "another family", "another version"])
def test_the_confirmation_line_is_a_whole_confirmation_by_the_other_reader(data, opened, forge):
    answers, found = a_read(data, readers=[answering("reader-a", PROVED),
                                           answering("reader-b", SILENT)])
    _, confirm_line = confirm(answering("reader-b", {"states": True}), found)
    record(data, answers, found, confirm_line=confirm_line)
    forged = _dumps(forge(json.loads(confirm_line)))
    assert json.loads(forged)["read"] == line_hash(found)
    with pytest.raises(ValueError, match="confirmation line"):
        record(data, answers, found, confirm_line=forged)


def _manifests(answers, edit):
    out = []
    for answer in answers:
        manifest = copy.deepcopy(answer.manifest)
        edit(manifest)
        out.append(dataclasses.replace(answer, manifest=manifest))
    return out


@pytest.mark.parametrize("edit", [
    lambda m: m.update(note=QUOTE),
    lambda m: m["input_sha256"].update(conventions=sha256(fold(QUOTE))),
    lambda m: m["input_sha256"].update(page_lines=sha256(fold(QUOTE))),
    lambda m: m["input_sha256"].update(url=sha256("https://docs.acme.example/models/gizmo-3")),
    lambda m: m["input_sha256"].update(facet=sha256(TOOLS)),
    lambda m: m["input_sha256"].update(facet_definition=sha256(QUOTE)),
    lambda m: m["input_sha256"].update(subject_name=QUOTE),
    lambda m: m["input_sha256"].update(subject_name=sha256(NAME).upper()),
], ids=["an extra key", "a quote's hash for the conventions", "a quote's hash for the page",
        "another page address", "another fact", "another definition", "words for a hash",
        "a hash in capitals"])
def test_proof_record_refuses_a_manifest_that_is_not_the_templates(data, opened, edit):
    answers, line = a_read(data)
    record(data, answers, line)
    with pytest.raises(ValueError, match="manifest"):
        record(data, _manifests(answers, edit), line)


def test_proof_record_refuses_answers_shown_two_prompts(data, opened):
    answers, line = a_read(data)
    other_name = _manifests(answers[1:], lambda m: m["input_sha256"].update(
        subject_name=sha256("Gizmo 3")))
    for got in ([answers[0], *other_name],
                [answers[0], dataclasses.replace(answers[1], prompt_sha256=sha256(fold(QUOTE)))],
                [dataclasses.replace(a, prompt_sha256=sha256(fold(QUOTE))) for a in answers]):
        with pytest.raises(ValueError, match="manifest|prompt"):
            record(data, got, line)


def _same(answers, line, at, **changes):
    """The answers and their line with reader ``at`` changed alike in both."""
    got = list(answers)
    got[at] = dataclasses.replace(answers[at], **changes)
    return got, _reader_with(line, at, **changes)


@pytest.mark.parametrize("change", [
    lambda a, line: _same(a, line, 1, reader_id="reader-a"),
    lambda a, line: _same(a, line, 1, family=" FAMILY-A "),
    lambda a, line: _same(a, line, 0, reader_id=" "),
    lambda a, line: _same(a, line, 1, family=""),
    lambda a, line: _same(a, line, 0, version=""),
], ids=["one reader twice", "one family", "no id", "no family", "no version"])
def test_proof_record_refuses_one_reader_or_one_family_twice(data, opened, change):
    answers, line = a_read(data)
    record(data, answers, line)
    got, forged = change(answers, line)
    with pytest.raises(ValueError, match="twice|one family|empty"):
        record(data, got, forged, agreement_line=forged)


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
@pytest.mark.parametrize("edit", [
    lambda b: b.update(quote=QUOTE),
    lambda b: b["readers"][0].update(quote=QUOTE),
    lambda b: b["readers"][0]["spans"][0].update(quote=QUOTE),
    lambda b: b["readers"][0]["manifest"].update(note=QUOTE),
    lambda b: b["readers"][0]["manifest"]["input_sha256"].update(quote=sha256(fold(QUOTE))),
    lambda b: b["readers"][1].update(manifest=QUOTE),
], ids=["block", "reader", "span", "manifest", "manifest hashes", "manifest as text"])
def test_words_problem_refuses_a_key_it_does_not_know(data, opened, host, edit):
    answers, line = a_read(data, host)
    block = block_of(record(data, answers, line, host))
    assert words_problem(block, host != "cite_only") is None
    edited = copy.deepcopy(block)
    edit(edited)
    assert words_problem(edited, host != "cite_only") is not None


def test_a_block_of_template_v2_is_internal_whatever_its_rule():
    fact = {"subject": "acme/widget-7b", "facet": FACET, "value": VALUE, "state": "known",
            "derivation": {"cited_change": {"rule": "Proof-cited-change@1",
                                            "template": TEMPLATE_V2}}}
    assert not is_proof(fact)
    assert has_internal(fact)
    assert "derivation" not in served_fact(fact)


# ── the lines and the manifest are exactly those the module's own functions write ───────────

def _drop(line, *keys):
    return _dumps({k: v for k, v in json.loads(line).items() if k not in keys})


@pytest.mark.parametrize("forge", [
    lambda line: _line_with(line, quote=QUOTE),
    lambda line: _line_with(line, error="TimeoutError"),
    lambda line: _drop(line, "text_sha256"),
    lambda line: _drop(line, "harness"),
    lambda line: _drop(line, "at"),
    lambda line: _drop(line, "agreed_value"),
    lambda line: _line_with(line, text_sha256=sha256(fold(QUOTE))),
    lambda line: _line_with(line, agreed_value=131072),
    lambda line: _line_with(line, harness=1),
    lambda line: _line_with(line, at="2026-12-10T09:30:00.123456+00:00"),
    lambda line: _line_with(line, at="2026-12-10T10:30:00+01:00"),
    lambda line: _line_with(line, at=QUOTE),
    lambda line: _line_with(line, region_sha256="A" * 64),
    lambda line: _line_with(line, region_sha256=sha256(fold(QUOTE))[:63]),
    lambda line: _line_with(line, filed_value=QUOTE),
    lambda line: _line_with(line, own_fetch=False),
    lambda line: _line_with(line, own_fetch=QUOTE),
    lambda line: _reader_with(line, 0, quote=QUOTE),
    lambda line: _reader_with(line, 1, reason="no_proof"),
    lambda line: _reader_with(line, 0, reader_value=131072),
    lambda line: _reader_with(line, 0, spans=[]),
], ids=["a quote added", "an error added", "no text hash", "no harness", "no time",
        "no agreed value", "a quote's hash as the text hash", "another agreed value",
        "harness as a number", "a time with microseconds", "a time not in UTC", "words as the time",
        "a region hash in capitals", "a short region hash", "words as the filed value",
        "own_fetch false", "words as own_fetch", "a quote in a reader", "another reason",
        "another reader value", "no spans"])
def test_the_agreement_line_is_a_line_read_page_v2_writes(data, opened, forge):
    answers, line = a_read(data)
    record(data, answers, line)
    with pytest.raises(ValueError, match="agreement line"):
        record(data, answers, line, agreement_line=forge(line))


def test_a_proof_needs_its_region_hash(data, opened):
    readers = [answering("reader-a", PROVED), answering("reader-b", PROVED)]
    answers, line = read(readers)
    assert json.loads(line)["region_sha256"] == region()
    assert block_of(record(data, answers, line))["agreement"] == line_hash(line)
    answers, line = read(readers, region_sha256=None)
    assert "region_sha256" not in json.loads(line)
    with pytest.raises(ValueError, match="region hash"):  # a line with none
        record(data, answers, line)
    answers, line = read(readers, region_sha256="b" * 64)
    with pytest.raises(ValueError, match="region hash"):  # one the page does not have
        record(data, answers, line)
    answers, line = read(readers)
    unreadable = {**data.sources[0], "cited_regions": []}
    with pytest.raises(ValueError, match="region hash"):  # a row whose regions cannot be read
        record(data, answers, line, row=unreadable)


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
def test_a_line_with_every_key_read_page_v2_may_write_is_taken(data, opened, host):
    url, keeps = (CITE_ONLY_URL, False) if host == "cite_only" else (RETAINING_URL, True)
    answers, line = read([answering("reader-a", PROVED), answering("reader-b", PROVED)],
                         url=url, context=ctx(keeps), own_fetch=True,
                         filed={"state": "known", "value": FILED})
    assert {"region_sha256", "own_fetch", "filed_value"} <= set(json.loads(line))
    assert block_of(record(data, answers, line, host))["agreement"] == line_hash(line)


def _required_only(entry):
    """The keys the record once read of a confirmation line, and a quote."""
    keep = ("template", "kind", "subject", "facet", "url", "epoch", "page_sha256", "read",
            "states", "confirmer")
    return {**{k: entry[k] for k in keep}, "quote": QUOTE}


@pytest.mark.parametrize("forge", [
    _required_only,
    lambda e: {**e, "quote": QUOTE},
    lambda e: _without_key(e, "at"),
    lambda e: _without_key(e, "text_sha256"),
    lambda e: _without_key(e, "prompt_sha256"),
    lambda e: {**e, "prompt_sha256": sha256(fold(QUOTE))},
    lambda e: {**e, "text_sha256": sha256(fold(QUOTE))},
    lambda e: {**e, "at": "2026-12-10T09:30:00.5+00:00"},
    lambda e: {**e, "own_fetch": False},
    lambda e: {**e, "confirmer": {**e["confirmer"], "quote": QUOTE}},
    lambda e: {**e, "complete": True},
], ids=["the required keys and a quote", "a quote added", "no time", "no text hash",
        "no prompt hash", "a quote's hash as the prompt hash", "a quote's hash as the text hash",
        "a time with a fraction", "own_fetch false", "a quote in the confirmer",
        "a key of a read line"])
def test_the_confirmation_line_is_a_line_confirm_quote_writes(data, opened, forge):
    answers, found = a_read(data, readers=[answering("reader-a", PROVED),
                                           answering("reader-b", SILENT)])
    _, confirm_line = confirm(answering("reader-b", {"states": True}), found)
    record(data, answers, found, confirm_line=confirm_line)
    with pytest.raises(ValueError, match="confirmation line"):
        record(data, answers, found, confirm_line=_dumps(forge(json.loads(confirm_line))))


def test_a_confirmation_line_with_own_fetch_is_taken(data, opened):
    answers, found = a_read(data, readers=[answering("reader-a", PROVED),
                                           answering("reader-b", SILENT)])
    _, confirm_line = confirm(answering("reader-b", {"states": True}), found, own_fetch=True)
    assert json.loads(confirm_line)["own_fetch"] is True
    block = block_of(record(data, answers, found, confirm_line=confirm_line))
    assert block["confirm"] == line_hash(confirm_line)


def test_the_record_recomputes_the_whole_manifest_from_the_name(data, opened):
    answers, line = a_read(data)
    record(data, answers, line)
    quoted = _manifests(answers, lambda m: m["input_sha256"].update(
        subject_name=sha256(fold(QUOTE))))
    with pytest.raises(ValueError, match="manifest"):
        record(data, quoted, line)
    with pytest.raises(ValueError, match="manifest"):
        record(data, answers, line, subject_name="Gizmo 3")
    with pytest.raises(ValueError, match="subject_name"):
        record(data, answers, line, subject_name=None)


def test_a_record_from_a_host_the_register_does_not_class(data, opened):
    url = "https://other.acme.example/models/widget-7b"
    answers, line = read([answering("reader-a", PROVED), answering("reader-b", PROVED)], url=url)
    row = {**data.sources[0], "url": url}
    assert block_of(record(data, answers, line, row=row))["url"] == url
    (data.root / "registry/source-terms.json").unlink()
    cite_only_hosts.cache_clear()  # the register is cached per data directory
    answers, line = read([answering("reader-a", PROVED), answering("reader-b", PROVED)], url=url)
    assert block_of(record(data, answers, line, row=row))["agreement"] == line_hash(line)


@pytest.mark.parametrize("host", ["cite_only", "retaining"])
@pytest.mark.parametrize("edit", [
    lambda b: b.update(sha256=QUOTE),
    lambda b: b.update(text_sha256=QUOTE),
    lambda b: b.update(agreement=QUOTE),
    lambda b: b.update(confirm=QUOTE),
    lambda b: b.update(agreement=sha256(fold(QUOTE)).upper()),
    lambda b: b["readers"][0].update(prompt_sha256=QUOTE),
    lambda b: b["readers"][0]["manifest"]["input_sha256"].update(subject_name=QUOTE),
    lambda b: b["readers"][1]["manifest"].update(template=QUOTE),
    lambda b: b["readers"][1]["manifest"].update(fields=[QUOTE]),
], ids=["page hash", "text hash", "agreement", "confirm", "a hash in capitals", "prompt hash",
        "a manifest hash", "manifest template", "manifest fields"])
def test_words_problem_refuses_words_where_a_hash_or_the_template_stands(data, opened, host,
                                                                         edit):
    answers, line = a_read(data, host)
    block = block_of(record(data, answers, line, host))
    assert words_problem(block, host != "cite_only") is None
    edited = copy.deepcopy(block)
    edit(edited)
    assert words_problem(edited, host != "cite_only") is not None


def test_words_problem_refuses_words_as_a_retained_span_hash(data, opened):
    answers, line = a_read(data, "retaining")
    block = block_of(record(data, answers, line, "retaining"))
    block["readers"][0]["spans"][0]["sha256"] = QUOTE
    assert words_problem(block, True) is not None
