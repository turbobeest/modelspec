"""MODEL-646, phase 5: one command reads a page, proves a fact's value and writes it to the card
(``scripts.prove_fact``).

``main`` calls the gate entry (``decision.proof_gate.prove``) and, for a record, writes the card
fact, its claim and the held listing's end through ``scripts.cited_offering.apply``, once the
filed fact passes the build's own test (``proof_record.proof_problem``). It prints one JSON line
that holds no value and no page words. A fact filed from this page and text is
``value_unchanged`` and asks no reader; a claim missing after the card write is filed by the next
run, with no read. A second page proving another value after a filing is a conflict. A
``--no-write`` run with one read left of the page reads nothing.

The fact's proof block is opened for each test's own length only. Readers are ``Reader`` objects
with a fake ``ask``; the transport is injected; the socket guard is on. Every id, host, name and
page here is invented.
"""

from __future__ import annotations

import json
import socket

import pytest
import yaml

from decision import cited_change as gate
from decision.cited_reader import ATTEMPTS_FILE, sha256
from decision.hold_evidence import REFUSALS_FILE
from decision.log_segments import read_log
from decision.page_lines import fold
from decision.proof_gate import prove
from decision.proof_record import PROOF_RULE, is_proof
from scripts import prove_fact
from tests.test_proof_build import problem
from tests.test_proof_gate import (
    BIG,
    EPOCH,
    FACET,
    HEADER,
    MARKER,
    OTHER_PAGE,
    OTHER_URL,
    QUOTE,
    SUBJECT,
    Acme,
    missing,
    pair,
    serve,
)
from tests.test_reader_template_v2 import GUESS, PROVED, answering, close_facet, open_facet

CARD = "models/acme/widget-7b.md"
FACT_ID = f"{SUBJECT}#{FACET}"
QUEUE = "verification/queue/events.jsonl"
#: The page's words. The facet's label names the fact on the claim; it is the registry's.
PAGE_WORDS = (QUOTE, HEADER, MARKER, "Shipping notes")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def families(monkeypatch):
    """Two invented reader lineages the gate's identity test knows."""
    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Acme(tmp_path / "data", monkeypatch)


@pytest.fixture
def opened(monkeypatch):
    assert open_facet(monkeypatch, FACET) == 3
    return EPOCH


def run(data, capsys, *more, source="s1", readers=None, request=None):
    """``main`` on the planted data; its exit code and its one JSON line."""
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", source, *more]
    code = prove_fact.main(argv, readers=pair() if readers is None else readers,
                           request=serve() if request is None else request)
    out = capsys.readouterr().out
    (line,) = out.splitlines()
    return code, json.loads(line), out


def card_fact(data):
    text = (data.root / CARD).read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---", 2)[1])
    return next(f for f in front["facts"] if f["facet"] == FACET)


def events(data):
    path = data.root / QUEUE
    return [json.loads(x) for x in read_log(path).splitlines()]


def files(data, *skip):
    """Every file under the data directory but ``skip``, byte for byte."""
    return {p.relative_to(data.root).as_posix(): p.read_bytes() for p in data.root.rglob("*")
            if p.is_file() and p.relative_to(data.root).as_posix() not in skip}


def counting(calls):
    return [answering("reader-a", PROVED, calls), answering("reader-b", PROVED, calls)]


def build(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot
    from pipeline.load import load_models

    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root)))
    (card,) = [m for m in load_models(data.root) if m.model_id == SUBJECT]
    return index, card


def test_a_proof_is_written_to_the_card_with_its_claim_and_passes_the_build(data, opened,
                                                                           capsys):
    code, line, out = run(data, capsys)
    assert code == 0, line
    assert (line["outcome"], line["reason"]) == ("cited_change", None)
    assert line["written"] == {"card": CARD, "claim": True}
    assert [(r["proof"], r["reason"]) for r in line["readers"]] == [("proved", None)] * 2
    assert all(set(r) == {"reader_id", "proof", "reason", "check"} for r in line["readers"])
    assert "128000" not in out
    fact = card_fact(data)
    assert fact["value"] == 128000 and type(fact["value"]) is int and fact["state"] == "known"
    assert is_proof(fact) and fact["derivation"]["cited_change"]["rule"] == PROOF_RULE
    assert "value: 128000\n" in (data.root / CARD).read_text(encoding="utf-8")
    collected, checked = events(data)
    assert (collected["event"], checked["event"], checked["outcome"]) \
        == ("collected", "checked", "cited")
    claim = collected["claim"]
    assert claim["target"] == {"kind": "fact", "id": FACT_ID}
    assert claim["collector"]["method"] == PROOF_RULE
    assert claim["value"] == 128000 and claim["state"] == "known"
    assert claim["sources"] == fact["sources"]
    assert problem(data, fact) is None
    index, card = build(data)
    shown = index.fact(SUBJECT, FACET)
    assert (shown.state, shown.value) == ("known", 128000)
    assert index.record(shown.record_id)["citation"]["status"] == "cited"
    assert FACET not in card.withheld_facets


def test_a_cite_only_fill_leaves_no_words_in_any_file(data, opened, capsys):
    assert MARKER not in json.dumps(PROVED) and fold(MARKER) != "128000"
    code, line, out = run(data, capsys)
    assert code == 0 and line["written"]["card"] == CARD
    found = files(data)
    assert set(found) >= {CARD, ATTEMPTS_FILE}
    assert any(name.startswith("verification/queue/") for name in found)
    for raw in (*found.values(), out.encode("utf-8")):
        for words in PAGE_WORDS:
            for spelling in (words, words.casefold(), fold(words), sha256(fold(words))):
                assert spelling.encode("utf-8") not in raw, spelling


def test_running_it_again_asks_no_reader_and_appends_only_its_refusal_line(data, opened,
                                                                           capsys):
    assert run(data, capsys)[0] == 0
    before = files(data, REFUSALS_FILE)
    refusals = data.refusals()
    calls: list[str] = []
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == []
    assert (line["outcome"], line["reason"]) == ("refused", "value_unchanged")
    assert line["readers"] == [] and line["written"] == {"card": None, "claim": False}
    assert files(data, REFUSALS_FILE) == before
    assert data.refusals()[:-1] == refusals
    assert len(data.refusals()) == len(refusals) + 1
    assert data.refusals()[-1]["reason"] == "value_unchanged"
    assert not any(json.loads(raw).get("kind") == "stale" for raw in data.raws())


def test_a_card_changed_since_the_read_is_refused(data, opened, capsys, monkeypatch):
    def changed_after_the_read(**kw):
        out = prove(**kw)
        data.fact["value"] = 262144
        data.write()
        return out
    monkeypatch.setattr(prove_fact, "prove", changed_after_the_read)
    code, line, _ = run(data, capsys)
    assert code == 1
    assert line["outcome"] == "write_refused" and "changed since" in line["reason"]
    assert card_fact(data)["value"] == 262144 and "derivation" not in card_fact(data)
    assert not (data.root / "verification/queue").exists()


def test_a_refusal_writes_nothing_but_its_log_line(data, capsys, monkeypatch):
    close_facet(monkeypatch, FACET)
    before = files(data)
    code, line, _ = run(data, capsys)  # the facet's proof block is not open
    assert code == 0 and (line["outcome"], line["reason"]) == ("refused", "template_not_open")
    assert files(data, REFUSALS_FILE) == before and len(data.refusals()) == 1
    open_facet(monkeypatch, FACET)
    before = files(data, ATTEMPTS_FILE)
    code, line, _ = run(data, capsys, readers=pair(GUESS, GUESS))
    assert code == 0 and (line["outcome"], line["reason"]) == ("refused", "not_found")
    assert [(r["proof"], r["reason"]) for r in line["readers"]] == [("failed", "no_proof")] * 2
    assert line["written"] == {"card": None, "claim": False} and line["listing"] is None
    assert files(data, ATTEMPTS_FILE) == before and len(data.raws()) == 1


def test_a_bad_argument_is_not_echoed(data, capsys):
    secret = "SECRET-ARG-29"
    for argv in (["--subject", secret], ["--data-dir", str(data.root), "--subject", SUBJECT,
                                         "--facet", FACET, "--source", "s1", f"--{secret}"],
                 [f"--wrong={secret}"]):
        with pytest.raises(SystemExit) as raised:
            prove_fact.main(argv, readers=pair(), request=serve())
        assert raised.value.code == 2
        out, err = capsys.readouterr()
        assert secret not in out + err and secret.casefold() not in (out + err).casefold()
    assert data.raws() == [] and data.refusals() == []


def test_a_second_page_proving_another_value_after_a_filing_is_a_conflict(data, opened, capsys):
    assert run(data, capsys)[0] == 0
    filed = card_fact(data)
    before = files(data, ATTEMPTS_FILE)
    code, line, _ = run(data, capsys, source="s2", readers=pair(BIG, BIG),
                        request=serve({OTHER_URL: OTHER_PAGE}))
    assert code == 0 and (line["outcome"], line["reason"]) == ("refused", "conflict")
    assert [r["proof"] for r in line["readers"]] == ["proved", "proved"]
    assert files(data, ATTEMPTS_FILE) == before and card_fact(data) == filed
    assert json.loads(data.raws()[-1])["epoch"] != EPOCH  # read in the filed fact's epoch
    assert problem(data, filed) is not None


def test_a_claim_missing_after_the_card_write_is_filed_by_the_next_run_without_a_read(
        data, opened, capsys, monkeypatch):
    from decision.verify import Queue

    def lost(self, claim, *, at):
        raise OSError("the queue is not written")
    with monkeypatch.context() as patched:
        patched.setattr(Queue, "file", lost)
        code, line, _ = run(data, capsys)
    assert code == 4 and (line["outcome"], line["reason"]) == ("write_failed", "OSError")
    assert line["written"] == {"card": CARD, "claim": False}
    assert is_proof(card_fact(data)) and not (data.root / "verification/queue").exists()
    attempts = data.raws()
    calls: list[str] = []
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and data.raws() == attempts
    assert (line["outcome"], line["reason"]) == ("refused", "value_unchanged")
    assert line["written"] == {"card": None, "claim": True}
    collected, checked = events(data)
    assert collected["claim"]["target"]["id"] == FACT_ID
    assert collected["claim"]["collector"]["method"] == PROOF_RULE
    assert collected["claim"]["sources"] == card_fact(data)["sources"]
    assert checked["outcome"] == "cited"
    before = files(data, REFUSALS_FILE)
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and line["written"] == {"card": None, "claim": False}
    assert files(data, REFUSALS_FILE) == before


def test_a_claim_retired_after_the_read_is_filed_once_and_then_stands(data, opened, capsys):
    from datetime import datetime, timedelta

    from decision.verify import Queue

    assert run(data, capsys)[0] == 0
    queue = Queue(data.root / "verification")
    (filed,) = [e for e in events(data) if e["event"] == "collected"]
    later = (datetime.fromisoformat(filed["at"]) + timedelta(hours=1)).isoformat()
    queue._append([{"event": "retired", "at": later,
                    "target": {"kind": "fact", "id": FACT_ID}, "reason": "no_data_row"}])
    assert ("fact", FACT_ID) not in queue.filed()
    calls: list[str] = []
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and line["written"] == {"card": None, "claim": True}
    assert queue.filed()[("fact", FACT_ID)].to_dict() == filed["claim"]
    before = files(data, REFUSALS_FILE)
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and line["written"] == {"card": None, "claim": False}
    assert files(data, REFUSALS_FILE) == before


def test_a_found_by_one_value_confirmed_is_written_and_passes_the_build(data, opened, capsys):
    code, line, _ = run(data, capsys, readers=[answering("reader-a", PROVED), missing()])
    assert code == 0 and line["written"]["card"] == CARD
    assert [r["proof"] for r in line["readers"]] == ["proved", "silent"]
    fact = card_fact(data)
    assert fact["derivation"]["cited_change"]["found_by_one_confirmed"] is True
    assert problem(data, fact) is None


def test_no_write_with_one_read_left_refuses_before_any_read(data, opened, capsys):
    with pytest.raises(SystemExit):
        prove_fact.main(["--help"])
    assert "spends a read" in " ".join(capsys.readouterr().out.split())
    before = files(data, ATTEMPTS_FILE)
    code, line, _ = run(data, capsys, "--no-write")
    assert code == 0 and (line["outcome"], line["reason"]) == ("cited_change", None)
    assert line["written"] == {"card": None, "claim": False}
    assert files(data, ATTEMPTS_FILE) == before and len(data.raws()) == 1  # it spent a read
    attempts, refusals = data.raws(), data.refusals()
    calls: list[str] = []
    code, line, _ = run(data, capsys, "--no-write", readers=counting(calls))
    assert code == 0 and calls == []
    assert (line["outcome"], line["reason"]) == ("refused", "last_read_kept")
    assert files(data) == {**before, ATTEMPTS_FILE: (data.root / ATTEMPTS_FILE).read_bytes()}
    assert (data.raws(), data.refusals()) == (attempts, refusals)
    code, line, _ = run(data, capsys)
    assert code == 0 and line["written"]["card"] == CARD


def test_a_claim_collected_without_its_check_is_completed_by_the_next_run(
        data, opened, capsys, monkeypatch):
    from decision.verify import Queue

    def lost(self, result, *, at):
        raise OSError("the check is not written")
    with monkeypatch.context() as patched:
        patched.setattr(Queue, "checked", lost)
        code, line, _ = run(data, capsys)
    assert code == 4 and line["outcome"] == "write_failed"
    assert line["written"] == {"card": CARD, "claim": False}
    (collected,) = events(data)
    assert collected["event"] == "collected"
    calls: list[str] = []
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and line["written"] == {"card": None, "claim": True}
    first, checked = events(data)
    assert first == collected and (checked["event"], checked["outcome"]) == ("checked", "cited")
    assert checked["at"] == collected["at"]
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and line["written"] == {"card": None, "claim": False}
    assert len(events(data)) == 2


def test_a_queue_that_cannot_be_read_is_a_refused_write_on_its_json_line(data, opened, capsys):
    assert run(data, capsys)[0] == 0
    with (data.root / QUEUE).open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    before = files(data, REFUSALS_FILE)
    code, line, out = run(data, capsys)
    assert code == 1 and line["outcome"] == "write_refused"
    assert line["reason"].startswith("the queue cannot be read")
    assert "Traceback" not in out and files(data, REFUSALS_FILE) == before


def test_a_listing_that_stays_exits_3_and_is_tried_again_on_the_next_run(
        data, opened, capsys, monkeypatch):
    import decision.held_list as held_list

    real = held_list.end_listing_after_write
    with monkeypatch.context() as patched:
        patched.setattr(held_list, "end_listing_after_write", lambda *a: {
            "outcome": "refused", "written": False, "problem": "the listing stays"})
        code, line, _ = run(data, capsys)
    assert code == 3 and line["written"]["card"] == CARD
    assert line["listing"]["problem"] == "the listing stays"
    tried: list[tuple] = []

    def again(*args):
        tried.append(args)
        return real(*args)
    monkeypatch.setattr(held_list, "end_listing_after_write", again)
    calls: list[str] = []
    code, line, _ = run(data, capsys, readers=counting(calls))
    assert code == 0 and calls == [] and len(tried) == 1
    assert (line["reason"], line["listing"]["problem"]) == ("value_unchanged", None)


def test_a_proof_the_build_would_not_serve_writes_nothing(data, opened, capsys, monkeypatch):
    import decision.proof_record as proof_record

    monkeypatch.setattr(proof_record, "proof_problem", lambda *a, **k: "a planted problem")
    before = files(data, ATTEMPTS_FILE, REFUSALS_FILE)
    code, line, _ = run(data, capsys)
    assert code == 1 and line["outcome"] == "write_refused"
    assert "a planted problem" in line["reason"]
    assert line["written"] == {"card": None, "claim": False}
    assert files(data, ATTEMPTS_FILE, REFUSALS_FILE) == before


def test_the_cli_completion_reader_has_six_calls_for_one_run(monkeypatch):
    import decision.verify as verify
    from scripts import cited_offering

    made: list[dict] = []

    class Completion:
        def __init__(self, **kw):
            made.append(kw)

        def __call__(self, prompt):
            return ""
    monkeypatch.setattr(verify, "ClaudeCLICompletion", Completion)
    monkeypatch.setattr(cited_offering, "_codex_version", lambda: "codex-cli 0.0")
    readers = prove_fact.default_readers()
    assert len(readers) == 2 and made == [{"max_calls": 6}] and prove_fact.CLAUDE_CALLS == 6
