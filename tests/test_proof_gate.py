"""MODEL-646, phase 4: the gate entry for a proof (``decision.proof_gate.prove``).

``prove`` reads one page for one fact under template @2 and returns the card record, or refuses
with a named reason. Every refusal it can know before a reader is asked is decided before one is
asked, and logged as the @1 gate logs one. Only a conflict blocks; found by one reads the page
again and then asks the reader that missed; a page is read at most ``MAX_PAGE_READS`` times and a
fact on at most ``MAX_PAGES`` pages in an epoch. No log line and no cite-only record holds a
quote, a support line or page text. The @1 gate refuses (``proof_required``) a fact whose epoch
reads under @2.

The fact's proof block is opened for each test's own length only (``open_facet``). Readers are
``Reader`` objects with a fake ``ask``; the transport is injected; the socket guard is on. Every
id, host, name and page here is invented.
"""

from __future__ import annotations

import dataclasses
import json
import socket
from types import SimpleNamespace

import pytest
import yaml

from decision import cited_change as gate
from decision import proof_gate
from decision.cited_change import REFUSALS, RULE, cited_change, fact_epoch
from decision.cited_reader import (
    ATTEMPTS_FILE,
    CONFIRM_TEMPLATE,
    TEMPLATE_V2,
    Reader,
    read_page_v2,
    sha256,
    text_sha256,
)
from decision.hold_evidence import REFUSALS_FILE
from decision.page_lines import fold
from decision.proof import STALE_KIND, Checked, stale_lines
from decision.proof_gate import MAX_PAGE_READS, MAX_PAGES, counted_reads, prove
from decision.proof_record import PROOF_RULE, is_proof, proof_record
from decision.quarantine_clearing import line_hash
from decision.reconfirmation import fact_sha256
from decision.ruling_reread import region_sha256
from tests import test_cited_change as fixture
from tests.test_reader_template_v2 import (
    GUESS,
    HEADER,
    PROVED,
    QUOTE,
    SILENT,
    answering,
    assert_no_words,
    close_facet,
    ctx,
    failing,
    fake_check,
    open_facet,
    wrapped,
)

SUBJECT = "acme/widget-7b"
FACET = "model.context_window"
NAME = "Widget 7B"
URL = "https://docs.acme.example/models/widget-7b"
OTHER_URL = "https://docs.acme.example/models/widget-7b/limits"
KEPT_URL = "https://kb.acme.example/widget-7b"
EPOCH = "def3"
MARKER = "PLUM-LANTERN-41"
FILED = 131072


def page(size: str = "128K tokens", note: str = MARKER) -> bytes:
    return (b"<html><body><h1>Widget 7B</h1><table><tr><th>Model</th><th>Context window</th>"
            b"</tr><tr><td>Widget 7B</td><td>" + size.encode() + b"</td></tr></table>"
            b"<p>Shipping notes: " + note.encode() + b".</p></body></html>")


PAGE = page()
OTHER_PAGE = page("200K tokens")
BIG = {"quote": "200K tokens", "support": [HEADER], "value": 200000}
#: A page that states nothing of the fact, with enough visible text to show it.
QUIET_PAGE = (b"<html><body><h1>Widget 7B</h1><p>"
              + b" ".join([b"Widget 7B answers questions about gardens, kettles and trains."] * 9)
              + b" Shipping notes: " + MARKER.encode() + b".</p></body></html>")
WORDS = (QUOTE, HEADER, MARKER, "Shipping notes", "Context window")


def _source(sid, url):
    return dict(id=sid, url=url, kind="lab_documentation", publisher="acme",
                fetch="conditional_http", normaliser="text-default",
                cited_regions=[dict(id="page", locator=dict(kind="page", value=""))])


class Acme(fixture.Data):
    """``tests.test_cited_change.Data`` for an invented lab: its card, a sibling card, the source
    registry and the terms register (one cite-only host, one that lets us keep copies)."""

    def __init__(self, root, monkeypatch):
        self.root = root
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(root))
        self.sources = [_source("s1", URL), _source("s2", OTHER_URL), _source("kb", KEPT_URL),
                        *(_source(f"p{n}", f"https://docs.acme.example/p{n}") for n in range(6))]
        self.fact = dict(facet=FACET, value=FILED, state="known",
                         sources=[dict(source_id="s1", snapshot_ref="sha256:" + "0" * 64,
                                       cited_regions=["page"])], checked_sources=[])
        self.redirects = None
        self.front: dict = {}
        self.extra_facts: list = [dict(facet="model.max_output_tokens", value=8192,
                                       state="known", sources=[])]
        self.siblings = {"widget-7b-pro": "Widget 7B Pro", "gizmo-3": "Gizmo 3"}
        self.write()

    def write(self):
        (self.root / "models/acme").mkdir(parents=True, exist_ok=True)
        (self.root / "registry").mkdir(exist_ok=True)
        front = {"model_id": SUBJECT, "display_name": NAME, **self.front,
                 "facts": [self.fact, *self.extra_facts]}
        (self.root / "models/acme/widget-7b.md").write_text(
            f"---\n{yaml.safe_dump(front, sort_keys=False)}---\nbody\n")
        for stem, name in self.siblings.items():
            sibling = {"model_id": f"acme/{stem}", "display_name": name, "facts": []}
            (self.root / f"models/acme/{stem}.md").write_text(
                f"---\n{yaml.safe_dump(sibling, sort_keys=False)}---\nbody\n")
        (self.root / "registry/sources.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "sources": self.sources}))
        (self.root / "registry/source-terms.json").write_text(json.dumps(
            {"docs.acme.example": "cite-only", "kb.acme.example": "restricts"}))

    def raws(self) -> list[str]:
        path = self.root / ATTEMPTS_FILE
        return [x for x in path.read_text().splitlines() if x.strip()] if path.is_file() else []

    def refusals(self) -> list[dict]:
        path = self.root / REFUSALS_FILE
        return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []

    def logged_bytes(self) -> bytes:
        return b"".join((self.root / name).read_bytes() for name in (ATTEMPTS_FILE, REFUSALS_FILE)
                        if (self.root / name).is_file())

    def file(self, record):
        """Write a record into the card, as a writer files it."""
        self.fact = {"facet": FACET, "value": record["value"], "state": record["state"],
                     "resolution": record["resolution"], "sources": [record["source"]],
                     "derivation": record["derivation"]}
        self.write()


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


def serve(pages=None):
    return fixture.serve({URL: PAGE} if pages is None else pages)


def pair(a=PROVED, b=PROVED, calls=None):
    return [answering("reader-a", a, calls), answering("reader-b", b, calls)]


def v1_pair(value=262144):
    """Two @1 readers, each answering ``value``."""
    return [fixture.reader("reader-a", "family-a", value, "1.0"),
            fixture.reader("reader-b", "family-b", value, "1.0")]


def missing(rid="reader-b", says=True, calls=None):
    """A reader that finds nothing, and answers the confirmation question with ``says``."""
    def ask(prompt):
        if calls is not None:
            calls.append(rid)
        if "Do these words state this fact for this model?" in prompt:
            return wrapped({"states": says})
        return wrapped(SILENT)
    return Reader(rid, f"family-{rid[-1]}", "1.0", ask)


def run(**kw):
    args = dict(subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(), request=serve())
    args.update(kw)
    return prove(**args)


def refused(reason, **kw):
    out = run(**kw)
    assert out.outcome == "refused" and out.reason == reason, (out.reason, out.detail)
    assert out.record is None and reason in REFUSALS
    return out


def no_read(data, before, reason):
    """Nothing was read and one refusal line names the reason."""
    assert data.raws() == before
    assert data.refusals()[-1]["reason"] == reason


def lines(data):
    return [json.loads(x) for x in data.raws()]


# --- filing --------------------------------------------------------------------------------------


def test_two_proofs_of_one_value_file_it_cite_only_with_no_words_anywhere(data, opened):
    out = run()
    assert out.changed and out.reason is None
    record = out.record
    block = record["derivation"]["cited_change"]
    (raw,) = data.raws()
    entry = json.loads(raw)
    assert (record["value"], record["state"], record["resolution"]) == (128000, "known", "cited")
    assert is_proof(record) and block["rule"] == PROOF_RULE and block["template"] == TEMPLATE_V2
    assert (block["epoch"], block["url"], block["agreement"]) == (EPOCH, URL, line_hash(raw))
    assert (block["previous_value"], block["previous_sources"]) == (FILED, ["s1"])
    assert block["text_sha256"] == text_sha256(PAGE) and block["read_date"] == entry["at"][:10]
    assert record["source"]["retrieved_at"] == entry["at"]
    assert record["read_against"] == fact_sha256(data.fact)
    assert (entry["template"], entry["outcome"], entry["epoch"]) == (TEMPLATE_V2, "filed", EPOCH)
    assert entry["region_sha256"] == region_sha256(data.sources[0], PAGE)
    assert all("words" not in r and all("sha256" not in s for s in r["spans"])
               for r in block["readers"])
    for raw_bytes in (data.logged_bytes(), json.dumps(record).encode("utf-8")):
        assert_no_words(raw_bytes, *WORDS)
        for words in (QUOTE, HEADER):
            assert sha256(fold(words)).encode() not in raw_bytes


def test_a_page_whose_host_lets_us_keep_copies_files_the_words(data, opened, monkeypatch):
    data.fact["sources"] = [dict(source_id="kb", snapshot_ref="sha256:" + "0" * 64,
                                 cited_regions=["page"])]
    data.write()
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    out = run(source_id="kb", request=serve({KEPT_URL: PAGE}))
    assert out.changed
    block = out.record["derivation"]["cited_change"]
    assert block["url"] == KEPT_URL and block["rule"] != PROOF_RULE
    assert block["readers"][0]["words"][0] == {"role": "quote", "text": QUOTE}
    assert_no_words(data.logged_bytes(), *WORDS)
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: "an engine reader on kb")
    before = data.raws()
    refused("engine_reader_reads", source_id="kb", request=serve({KEPT_URL: PAGE}))
    no_read(data, before, "engine_reader_reads")


def test_the_context_names_the_model_its_siblings_and_related_values(data, opened, monkeypatch):
    from decision import proof

    seen = []
    real = proof.check_answer

    def spy(answer, page_, context, registry=None):
        seen.append(context)
        return real(answer, page_, context, registry)
    monkeypatch.setattr(proof, "check_answer", spy)
    assert run().changed
    context = seen[-1]
    assert context.facet == FACET and context.names == (NAME, "widget-7b")
    assert set(context.others) == {"Widget 7B Pro", "widget-7b-pro", "Gizmo 3", "gizmo-3"}
    assert context.related == {"model.max_output_tokens": 8192}
    assert context.lab_source is True and context.keeps_copies is False


def test_a_value_with_no_quote_files_nothing_and_blocks_nothing(data, opened):
    refused("not_found", readers=pair(GUESS, GUESS))
    (entry,) = lines(data)
    assert entry["outcome"] == "not_found" and entry.get("kind") is None
    out = run(source_id="s2", request=serve({OTHER_URL: PAGE}))
    assert out.changed and out.record["value"] == 128000


# --- conflicts -----------------------------------------------------------------------------------


def test_a_value_written_two_ways_on_one_page_is_refused_by_both_checks_and_files_nothing(
        data, opened):
    twice = (b"<html><body><h1>Widget 7B</h1><table><tr><th>Model</th><th>Context window</th>"
             b"</tr><tr><td>Widget 7B</td><td>128K tokens</td></tr></table>"
             b"<p>Widget 7B has a context window of 131,072 tokens.</p></body></html>")
    other = {"quote": "131,072 tokens", "support": [], "value": 131072}
    refused("not_found", readers=pair(PROVED, other), request=serve({URL: twice}))
    (entry,) = lines(data)
    assert [r["proof"] for r in entry["readers"]] == ["failed", "failed"]
    assert run(source_id="s2", request=serve({OTHER_URL: PAGE})).changed


def test_two_readers_proving_two_values_on_one_page_are_a_conflict_that_blocks(
        data, opened, monkeypatch):
    fake_check(monkeypatch, {QUOTE: Checked("proved", None, None, "tokens@1", 128000, ()),
                             "other": Checked("proved", None, None, "tokens@1", 200000, ())})
    refused("conflict", readers=pair(PROVED, {**PROVED, "quote": "other"}))
    monkeypatch.setattr(gate, "_http_once", serve())
    (entry,) = lines(data)
    assert entry["outcome"] == "conflict" and entry["kind"] == "split"
    before = data.raws()
    refused("conflict", source_id="s2", request=serve({URL: PAGE, OTHER_URL: PAGE}))
    assert len(data.raws()) == len(before)  # refused before a reader was asked
    assert data.refusals()[-1]["reason"] == "conflict"


@pytest.mark.parametrize("other", [128000.0, 128000.0000004])
def test_two_readers_proving_an_int_and_its_float_are_a_conflict(data, opened, monkeypatch,
                                                                 other):
    fake_check(monkeypatch, {QUOTE: Checked("proved", None, None, "tokens@1", 128000, ()),
                             "other": Checked("proved", None, None, "tokens@1", other, ())})
    refused("conflict", readers=pair(PROVED, {**PROVED, "quote": "other"}))
    (entry,) = lines(data)
    assert entry["outcome"] == "conflict" and entry["agreed_value"] is None


def test_a_conflict_across_two_pages_blocks_both(data, opened, monkeypatch):
    assert run().changed
    refused("conflict", source_id="s2", readers=pair(BIG, BIG),
            request=serve({URL: PAGE, OTHER_URL: OTHER_PAGE}))
    assert [e["outcome"] for e in lines(data)] == ["filed", "filed"]
    monkeypatch.setattr(gate, "_http_once", serve({URL: PAGE, OTHER_URL: OTHER_PAGE}))
    for source_id in ("s1", "s2"):
        before = data.raws()
        refused("conflict", source_id=source_id,
                request=serve({URL: PAGE, OTHER_URL: OTHER_PAGE}))
        assert data.raws() == before  # both pages unchanged: nothing stale, no read


def _conflict_across_two_pages(data):
    assert run().changed
    refused("conflict", source_id="s2", readers=pair(BIG, BIG),
            request=serve({URL: PAGE, OTHER_URL: OTHER_PAGE}))
    return data.raws()


MOVED = b"<html><body><p>This page has moved.</p></body></html>"


def test_a_stale_conflict_is_logged_and_the_fact_is_read_again(data, opened, monkeypatch):
    first, second = _conflict_across_two_pages(data)
    fresh = serve({URL: PAGE, OTHER_URL: MOVED})
    monkeypatch.setattr(gate, "_http_once", fresh)
    request = serve()
    out = run(request=request)
    assert out.changed and out.record["value"] == 128000
    assert fresh.calls == [URL, OTHER_URL]  # each conflicting page, by the gate's own fetch
    assert request.calls == [URL]  # then the read
    stale_raw, read_raw = data.raws()[2:]
    stale = json.loads(stale_raw)
    assert stale == {"template": TEMPLATE_V2, "kind": STALE_KIND, "harness": True,
                     "subject": SUBJECT, "facet": FACET, "epoch": EPOCH, "at": stale["at"],
                     "url": OTHER_URL, "text_sha256": text_sha256(MOVED), "own_fetch": True,
                     "stale": [line_hash(second)]}
    assert stale_lines([stale]) == {line_hash(second)}
    assert json.loads(read_raw)["outcome"] == "filed"
    assert_no_words(data.logged_bytes(), *WORDS)


def test_a_stale_line_and_a_read_by_the_gates_own_fetch_say_own_fetch(data, opened,
                                                                      monkeypatch):
    _conflict_across_two_pages(data)
    monkeypatch.setattr(gate, "_http_once", serve({URL: PAGE, OTHER_URL: MOVED}))
    assert run(request=None).changed
    stale, read = lines(data)[2:]
    assert stale["kind"] == STALE_KIND and stale["own_fetch"] is True
    assert read["own_fetch"] is True


def test_the_pages_of_a_conflict_are_fetched_by_the_gate_never_by_the_callers_transport(
        data, opened, monkeypatch):
    before = _conflict_across_two_pages(data)
    fresh = serve({URL: PAGE, OTHER_URL: OTHER_PAGE})
    monkeypatch.setattr(gate, "_http_once", fresh)
    request = serve({URL: PAGE, OTHER_URL: MOVED})
    refused("conflict", request=request)
    assert fresh.calls == [URL, OTHER_URL] and request.calls == []
    assert data.raws() == before  # nothing stale, no read


def test_a_stale_line_not_from_the_gates_own_fetch_unblocks_nothing(data, opened, monkeypatch):
    first, second = _conflict_across_two_pages(data)
    with (data.root / ATTEMPTS_FILE).open("a") as fh:
        fh.write(json.dumps({"template": TEMPLATE_V2, "kind": STALE_KIND, "harness": True,
                             "subject": SUBJECT, "facet": FACET, "epoch": EPOCH,
                             "at": json.loads(second)["at"], "url": OTHER_URL,
                             "text_sha256": text_sha256(MOVED), "stale": [line_hash(second)]},
                            sort_keys=True) + "\n")
    monkeypatch.setattr(gate, "_http_once", serve({URL: PAGE, OTHER_URL: OTHER_PAGE}))
    calls: list[str] = []
    refused("conflict", readers=pair(calls=calls))
    assert calls == []


KEPT_OTHER_URL = "https://kb.acme.example/widget-7b/limits"


def _kept_conflict(data, monkeypatch):
    """128000 and 200000 proved on two pages whose host lets us keep copies."""
    data.sources.append(_source("kb2", KEPT_OTHER_URL))
    data.fact["sources"] = [dict(source_id="kb", snapshot_ref="sha256:" + "0" * 64,
                                 cited_regions=["page"])]
    data.write()
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    assert run(source_id="kb", request=serve({KEPT_URL: PAGE})).changed
    refused("conflict", source_id="kb2", readers=pair(BIG, BIG),
            request=serve({KEPT_URL: PAGE, KEPT_OTHER_URL: OTHER_PAGE}))
    kept, other = data.raws()
    for raw in (kept, other):
        assert all("sha256" in span for r in json.loads(raw)["readers"] for span in r["spans"])
    return kept, other


def test_a_stale_line_on_a_page_whose_host_lets_us_keep_copies_names_its_read(
        data, opened, monkeypatch):
    kept, other = _kept_conflict(data, monkeypatch)
    monkeypatch.setattr(gate, "_http_once",
                        serve({KEPT_URL: MOVED, KEPT_OTHER_URL: OTHER_PAGE}))
    out = run(source_id="kb2", readers=pair(BIG, BIG),
              request=serve({KEPT_URL: PAGE, KEPT_OTHER_URL: OTHER_PAGE}))
    assert out.changed and out.record["value"] == 200000
    stale = lines(data)[2]
    assert stale["kind"] == STALE_KIND and stale["url"] == KEPT_URL
    assert stale["stale"] == [line_hash(kept)]
    assert_no_words(data.logged_bytes(), *WORDS)


def test_a_changed_page_that_still_holds_the_quote_is_not_stale(data, opened, monkeypatch):
    kept, other = _kept_conflict(data, monkeypatch)
    changed = page(note="PEAR-LADDER-17")
    assert text_sha256(changed) != text_sha256(PAGE)
    monkeypatch.setattr(gate, "_http_once",
                        serve({KEPT_URL: changed, KEPT_OTHER_URL: OTHER_PAGE}))
    refused("conflict", source_id="kb2", readers=pair(BIG, BIG),
            request=serve({KEPT_URL: PAGE, KEPT_OTHER_URL: OTHER_PAGE}))
    assert data.raws() == [kept, other]


# --- found by one --------------------------------------------------------------------------------


def test_found_by_one_reads_again_then_asks_the_reader_that_missed(data, opened):
    calls: list[str] = []
    out = run(readers=[answering("reader-a", PROVED, calls), missing(calls=calls)])
    assert out.changed and out.record["value"] == 128000
    first, second, confirmed = data.raws()
    assert [json.loads(x)["outcome"] for x in (first, second)] == ["found_by_one"] * 2
    assert json.loads(confirmed)["template"] == CONFIRM_TEMPLATE
    assert json.loads(confirmed)["read"] == line_hash(second)
    assert calls == ["reader-a", "reader-b", "reader-a", "reader-b", "reader-b"]
    block = out.record["derivation"]["cited_change"]
    assert block["agreement"] == line_hash(second) and block["confirm"] == line_hash(confirmed)
    assert block["found_by_one_confirmed"] is True
    assert counted_reads(lines(data)) == {URL: 2}
    assert_no_words(data.logged_bytes(), *WORDS)


def test_found_by_one_and_a_no_files_nothing_and_blocks_nothing(data, opened):
    refused("found_by_one", readers=[answering("reader-a", PROVED), missing(says=False)])
    assert [e.get("outcome", e.get("states")) for e in lines(data)] \
        == ["found_by_one", "found_by_one", False]
    out = run(source_id="s2", request=serve({OTHER_URL: PAGE}))
    assert out.changed and out.record["value"] == 128000


def test_found_by_one_on_a_page_read_once_already_is_not_read_a_third_time(data, opened):
    refused("not_found", readers=pair(GUESS, GUESS))
    calls: list[str] = []
    refused("found_by_one", readers=[answering("reader-a", PROVED, calls), missing(calls=calls)])
    assert calls == ["reader-a", "reader-b"] and counted_reads(lines(data)) == {URL: 2}


def test_a_confirmation_that_fails_twice_is_no_line_and_no_no(data, opened):
    def ask(prompt):
        if "Do these words state this fact for this model?" in prompt:
            raise TimeoutError("slow")
        return wrapped(SILENT)
    refused("found_by_one", readers=[answering("reader-a", PROVED),
                                     Reader("reader-b", "family-b", "1.0", ask)])
    assert [e.get("template") for e in lines(data)] == [TEMPLATE_V2, TEMPLATE_V2]


# --- silence -------------------------------------------------------------------------------------


def test_silence_confirms_not_disclosed_and_files_nothing_new(data, opened):
    data.fact.update(value=None, state="not_disclosed")
    data.write()
    quiet = serve({URL: QUIET_PAGE})
    refused("silent", readers=pair(SILENT, SILENT), request=quiet)  # not asked to confirm
    out = run(readers=pair(SILENT, SILENT), request=quiet, accept_not_disclosed=True)
    assert out.changed
    assert (out.record["value"], out.record["state"]) == (None, "not_disclosed")
    block = out.record["derivation"]["cited_change"]
    assert block["previous_value"] is None and [r["spans"] for r in block["readers"]] == [[], []]
    assert [e["outcome"] for e in lines(data)] == ["silence"] * 2


def test_silence_on_a_fact_filed_with_a_value_files_nothing(data, opened):
    refused("silent", readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
            accept_not_disclosed=True)
    assert run(source_id="s2", request=serve({OTHER_URL: PAGE})).changed


# --- limits --------------------------------------------------------------------------------------


def test_a_third_read_of_one_page_and_a_sixth_page_are_refused(data, opened):
    assert (MAX_PAGE_READS, MAX_PAGES) == (2, 5)
    for _ in range(MAX_PAGE_READS):
        refused("not_found", readers=pair(GUESS, GUESS))
    before = data.raws()
    refused("page_reads_exhausted", readers=pair(GUESS, GUESS))
    no_read(data, before, "page_reads_exhausted")
    pages = {f"https://docs.acme.example/p{n}": PAGE for n in range(6)}
    for n in range(MAX_PAGES - 1):
        refused("not_found", source_id=f"p{n}", readers=pair(GUESS, GUESS),
                request=serve(pages))
    assert len(counted_reads(lines(data))) == MAX_PAGES
    before = data.raws()
    refused("pages_exhausted", source_id="p5", readers=pair(GUESS, GUESS), request=serve(pages))
    no_read(data, before, "pages_exhausted")


def test_a_reader_that_never_answered_is_not_a_read(data, opened):
    refused("reader_failed", readers=[failing("reader-a"), answering("reader-b", PROVED)])
    two = lines(data)
    assert [(e["complete"], e["readers"]) for e in two] == [(False, [])] * 2
    assert counted_reads(two) == {}
    refused("reader_failed", readers=[answering("reader-a", GUESS), failing("reader-b")])
    assert counted_reads(lines(data)) == {URL: 2}  # each line holds an answer
    before = data.raws()
    refused("page_reads_exhausted")
    no_read(data, before, "page_reads_exhausted")


def test_counted_reads_counts_only_template_v2_reads():
    read = {"template": TEMPLATE_V2, "url": URL, "complete": True, "readers": [{}, {}]}
    assert counted_reads([
        read, {**read, "url": OTHER_URL}, {**read, "complete": False, "readers": [{}]},
        {**read, "complete": False, "readers": []}, {**read, "kind": STALE_KIND},
        {"template": CONFIRM_TEMPLATE, "url": URL}, {"url": URL, "readers": [{}, {}]},
    ]) == {URL: 2, OTHER_URL: 1}


# --- epochs --------------------------------------------------------------------------------------


def _seed(data, **entry):
    path = data.root / ATTEMPTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps({"subject": SUBJECT, "facet": FACET, "url": URL, "complete": True,
                             "harness": True, "agreed": False, "agreed_value": None,
                             "readers": [{"reader_id": "reader-a", "family": "family-a",
                                          "version": "1.0", "value": 1},
                                         {"reader_id": "reader-b", "family": "family-b",
                                          "version": "1.0", "value": 2}],
                             "at": "2026-11-20T09:00:00+00:00", **entry}) + "\n")


def test_a_plain_fact_with_an_at1_split_in_def2_is_read_in_def3(data, opened):
    _seed(data, epoch="def2")
    assert fact_epoch(data.fact) == EPOCH
    out = run()
    assert out.changed and out.record["derivation"]["cited_change"]["epoch"] == EPOCH
    assert lines(data)[-1]["epoch"] == EPOCH


def _with_v1_block(data):
    block_text = "4" * 64
    data.fact["derivation"] = {"cited_change": {
        "rule": RULE, "read_date": "2026-11-01", "sha256": "5" * 64, "text_sha256": block_text,
        "url": URL, "previous_value": None, "previous_sources": ["s1"], "resolved_urls": [],
        "readers": []}}
    data.write()
    return f"reread:{block_text}"


def test_a_reread_epoch_holding_an_at1_line_stays_at1_and_blocked(data, opened):
    epoch = _with_v1_block(data)
    _seed(data, epoch=epoch)
    before = data.raws()
    refused("template_not_open")
    no_read(data, before, "template_not_open")
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1",
                       readers=v1_pair(),
                       request=serve())
    assert out.reason == "prior_attempt_disagreed"


def test_a_fact_with_an_at1_block_and_no_line_in_its_reread_epoch_is_proved(data, opened):
    epoch = _with_v1_block(data)
    out = run()
    assert out.changed and out.record["derivation"]["cited_change"]["epoch"] == epoch
    assert out.record["derivation"]["cited_change"]["previous_value"] == FILED


def test_the_at1_gate_refuses_proof_required_in_an_at2_epoch(data, opened):
    request = serve()
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1",
                       readers=v1_pair(),
                       request=request)
    assert out.reason == "proof_required" and out.record is None
    assert request.calls == [] and data.raws() == []
    assert data.refusals()[-1]["reason"] == "proof_required"


def test_the_at1_gate_refuses_proof_required_where_the_epoch_holds_an_at2_line(data):
    _seed(data, epoch=fact_epoch(data.fact), template=TEMPLATE_V2)
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1",
                       readers=v1_pair(),
                       request=serve())
    assert out.reason == "proof_required"


def test_the_at1_gate_reads_as_before_while_no_fact_is_open(data, monkeypatch):
    close_facet(monkeypatch, FACET)
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1",
                       readers=v1_pair(128000),
                       request=serve())
    assert out.changed and out.record["value"] == 128000
    before = data.raws()
    refused("template_not_open")
    no_read(data, before, "template_not_open")


def test_a_clearing_epoch_stays_on_at1(data, opened):
    from decision.quarantine_clearing import clearing_epoch, verdict_sha256
    from tests.snapshot_records import verification
    from tests.test_quarantine_clearing import plant

    verdict = plant(data.root, verification("fact", f"{SUBJECT}#{FACET}", "mismatch",
                                            day="2026-12-02", value=FILED))
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1",
                       readers=v1_pair(128000),
                       request=serve(), clear_quarantine=True)
    assert out.reason != "proof_required", (out.reason, out.detail)
    assert out.changed
    assert lines(data)[-1]["epoch"] == clearing_epoch(EPOCH, verdict_sha256(verdict))
    assert "template" not in lines(data)[-1]
    before = data.raws()
    refused("quarantined")
    no_read(data, before, "quarantined")


# --- refusals ------------------------------------------------------------------------------------


def test_reading_the_same_page_for_a_filed_proof_is_refused_before_a_read(data, opened):
    out = run()
    data.file(out.record)
    before = data.raws()
    refused("value_unchanged")
    no_read(data, before, "value_unchanged")


@pytest.mark.parametrize("derivation, reason", [
    ({"owner_ruling": {"ruled_at": "2026-11-01"}}, "proof_not_admitted"),
    ({"cited_change": {"rule": RULE, "text_sha256": "4" * 64, "clearing_epoch": "def2"}},
     "proof_not_admitted"),
    ({"cited_change": {"rule": RULE, "text_sha256": "4" * 64, "hold_release": {}}},
     "proof_not_admitted"),
    ({"measurement": {"method": "count"}}, "proof_not_admitted"),
    ({"cited_change": {"rule": "two-readers-cited-change@2", "text_sha256": "4" * 64}},
     "proof_not_admitted"),
    ({"cited_change": {"rule": "widget-rule@1", "text_sha256": "4" * 64}}, "proof_not_admitted"),
])
def test_a_fact_the_proof_gate_does_not_admit_is_refused_before_a_read(data, opened,
                                                                      derivation, reason):
    data.fact["derivation"] = derivation
    data.write()
    calls: list[str] = []
    refused(reason, readers=pair(calls=calls))
    assert calls == [] and data.raws() == []
    assert data.refusals()[-1]["reason"] == reason


def _cited(rule, **more):
    return {"cited_change": {"rule": rule, "text_sha256": "4" * 64, **more}}


@pytest.mark.parametrize("derivation, admitted", [
    (None, True),
    (_cited(RULE), True),
    (_cited(RULE, reconfirmed=True), True),
    (_cited(gate.RETAINED_RULE), True),
    (_cited("two-readers-retained-correction@1"), True),
    (_cited(PROOF_RULE), True),
    (_cited("proof-retained@1"), True),
    (_cited("proof-cited-change@2"), False),
    (_cited("two-readers-cited-change@2"), False),
    (_cited("widget-rule@1"), False),
    (_cited(""), False),
    (_cited([RULE]), False),
    (_cited({"rule": RULE}), False),
    (_cited(7), False),
    ({"cited_change": {"text_sha256": "4" * 64}}, False),
    (_cited(RULE, clearing_epoch="def2"), False),
    (_cited(RULE, hold_release={}), False),
    ({**_cited(RULE), "owner_ruling": {"ruled_at": "2026-11-01"}}, False),
    ({"owner_ruling": {"ruled_at": "2026-11-01"}}, False),
    ({"measurement": {"method": "count"}}, False),
])
def test_the_proof_gate_admits_exactly_the_blocks_it_is_the_only_entry_for(derivation,
                                                                           admitted):
    fact = {"facet": FACET, "value": FILED, "state": "known"}
    if derivation is not None:
        fact["derivation"] = derivation
    got = proof_gate._admitted(SimpleNamespace(fact=fact))
    assert (got is None) is admitted, got
    if not admitted:
        assert got.reason == "proof_not_admitted"


def test_the_at1_gate_refuses_proof_required_where_the_epoch_holds_only_a_confirmation(data):
    _seed(data, epoch=fact_epoch(data.fact), template=CONFIRM_TEMPLATE, kind="confirm")
    request = serve()
    out = cited_change(subject=SUBJECT, facet=FACET, source_id="s1", readers=v1_pair(),
                       request=request)
    assert out.reason == "proof_required" and out.record is None
    assert len(data.raws()) == 1


def test_the_labs_other_names_are_read_from_its_cards(data, opened, monkeypatch):
    from decision import proof

    (data.root / "models/acme/README.md").write_text("# Acme cards\n\nNotes on these cards.\n")
    (data.root / "models/acme/notes.md").write_text(
        "---\n" + yaml.safe_dump({"display_name": "Widget Spark"}) + "---\nbody\n")
    seen = []
    real = proof.check_answer

    def spy(answer, page_, context, registry=None):
        seen.append(context)
        return real(answer, page_, context, registry)
    monkeypatch.setattr(proof, "check_answer", spy)
    assert run().changed
    assert set(seen[-1].others) == {"Widget 7B Pro", "widget-7b-pro", "Gizmo 3", "gizmo-3"}


def test_a_quarantined_fact_is_refused_before_a_read(data, opened):
    from tests.snapshot_records import verification
    from tests.test_quarantine_clearing import plant

    plant(data.root, verification("fact", f"{SUBJECT}#{FACET}", "mismatch", day="2026-12-02",
                                  value=FILED))
    refused("quarantined")
    assert data.raws() == []


def _context_changed(monkeypatch, **changes):
    real = proof_gate._context

    def changed(*args, **kwargs):
        got = real(*args, **kwargs)
        return dataclasses.replace(got, **changes)
    monkeypatch.setattr(proof_gate, "_context", changed)


@pytest.mark.parametrize("cause, reason", [
    (dict(readers="one"), "reader_count"),
    (dict(readers="three"), "reader_count"),
    (dict(readers="not readers"), "reader_count"),
    (dict(readers="one family"), "reader_families_not_distinct"),
    (dict(context=dict(facet="model.max_output_tokens")), "registry_lookup_failed"),
    (dict(context=dict(names=("",))), "registry_lookup_failed"),
    (dict(context=dict(related=[])), "registry_lookup_failed"),
    (dict(context=dict(keeps_copies=True)), "registry_lookup_failed"),
    (dict(epoch="closed"), "template_not_open"),
    (dict(epoch="an at1 line"), "template_not_open"),
])
def test_each_cause_read_page_v2_refuses_is_refused_by_prove_with_no_read(
        data, monkeypatch, cause, reason):
    calls: list[str] = []
    readers = pair(calls=calls)
    if cause.get("epoch") == "closed":
        close_facet(monkeypatch, FACET)
    else:
        open_facet(monkeypatch, FACET)
    if cause.get("epoch") == "an at1 line":
        _seed(data, epoch=EPOCH)
    shapes = {"one": readers[:1], "three": [*readers, answering("reader-c", PROVED, calls)],
              "not readers": [SimpleNamespace(reader_id=r.reader_id, family=r.family,
                                              version=r.version, ask=r.ask) for r in readers],
              "one family": [readers[0], answering("reader-b", PROVED, calls, "family-a")]}
    if "readers" in cause:
        readers = shapes[cause["readers"]]
    if "context" in cause:
        _context_changed(monkeypatch, **cause["context"])
    before = data.raws()
    refused(reason, readers=readers)
    assert calls == []
    no_read(data, before, reason)


def test_the_record_refuses_a_region_hash_the_page_does_not_have(data, opened):
    row = data.sources[0]
    good = region_sha256(row, PAGE)
    for region, ok in ((good, True), ("b" * 64, False)):
        answers, line = read_page_v2(subject=SUBJECT, url=URL, facet_id=FACET, subject_name=NAME,
                                     page_bytes=PAGE, readers=pair(), epoch=EPOCH,
                                     ctx=ctx(names=(NAME, "widget-7b")), region_sha256=region)
        args = dict(subject=SUBJECT, subject_name=NAME, facet_id=FACET, value=128000,
                    state="known", row=row, source_id="s1",
                    read_at=gate.datetime.fromisoformat(json.loads(line)["at"]),
                    page_bytes=PAGE, answers=answers, epoch=EPOCH, agreement_line=line,
                    confirm_line=None, previous=FILED, previous_sources=["s1"], resolved=[],
                    retaining=False)
        if ok:
            assert proof_record(**args)["value"] == 128000
        else:
            with pytest.raises(ValueError, match="region"):
                proof_record(**args)


def test_a_record_the_record_refuses_is_proof_record_refused(data, opened, monkeypatch):
    import decision.proof_record as records

    def refuses(**kwargs):
        raise ValueError("a record of another shape")
    monkeypatch.setattr(records, "proof_record", refuses)
    refused("proof_record_refused")
    assert [e["outcome"] for e in lines(data)] == ["filed"]  # read, then refused
    assert data.refusals() == []  # a read logs its line and no refusal line


def test_a_read_line_whose_time_does_not_parse_is_raised_not_a_refused_record(
        data, opened, monkeypatch):
    real = proof_gate.read_page_v2

    def untimed(**kwargs):
        answers, line = real(**kwargs)
        return answers, json.dumps({**json.loads(line), "at": "not-a-time"})
    monkeypatch.setattr(proof_gate, "read_page_v2", untimed)
    with pytest.raises(ValueError, match="not-a-time"):
        run()


def test_an_error_other_than_a_refused_record_is_raised(data, opened, monkeypatch):
    import decision.proof_record as records

    def broken(**kwargs):
        raise KeyError("a defect")
    monkeypatch.setattr(records, "proof_record", broken)
    with pytest.raises(KeyError, match="a defect"):
        run()


def test_a_source_whose_regions_cannot_be_read_is_refused_before_a_read(data, opened):
    data.source("s1", cited_regions=[])
    calls: list[str] = []
    refused("proof_record_refused", readers=pair(calls=calls))
    assert calls == []
    no_read(data, [], "proof_record_refused")


def test_a_context_read_page_v2_refuses_keeps_registry_lookup_failed(data, opened, monkeypatch):
    _context_changed(monkeypatch, facet="model.max_output_tokens")
    refused("registry_lookup_failed")
    no_read(data, [], "registry_lookup_failed")


def test_every_refusal_is_a_named_reason(data, opened, monkeypatch):
    new = ("proof_required", "template_not_open", "conflict", "found_by_one", "not_found",
           "silent", "page_reads_exhausted", "pages_exhausted", "proof_not_admitted",
           "proof_record_refused")
    assert set(new) <= set(REFUSALS) and len(set(REFUSALS)) == len(REFUSALS)
    refused("registry_lookup_failed", source_id="nope")
    refused("unknown_facet", facet="no.such.facet")
    close_facet(monkeypatch, "model.max_output_tokens")
    refused("template_not_open", facet="model.max_output_tokens")
    data.source("s1", url="https://")
    refused("host_unreadable")
    # A facet the registry does not hold names no fact, so no refusal line is logged for it.
    assert {line["reason"] for line in data.refusals()} \
        == {"registry_lookup_failed", "template_not_open", "host_unreadable"}
    assert all(line["reason"] in REFUSALS for line in data.refusals())


def test_prove_takes_no_answers_pages_or_hashes():
    import inspect

    names = set(inspect.signature(prove).parameters)
    assert not names & {"answers", "page_bytes", "manifest", "prompt_sha256", "read_at", "ctx"}
    assert "reads are not run in parallel" in (prove.__doc__ or "").casefold()


@pytest.mark.parametrize("extra", ["Widget 7B", "Widget 7B | 128K tokens"])
@pytest.mark.parametrize("source_id, url", [("s1", URL), ("kb", KEPT_URL)])
def test_found_by_one_confirmation_with_redundant_ancestor_or_echo_support(
        data, opened, monkeypatch, source_id, url, extra):
    """A proved answer with a safely-ignored redundant support line confirms cleanly."""
    if source_id == "kb":
        monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    nested = (b"<html><body><h1>Widget 7B</h1><h2>Limits</h2>"
              b"<table><tr><th>Model</th><th>Context window</th></tr>"
              b"<tr><td>Widget 7B</td><td>128K tokens</td></tr></table></body></html>")
    with_redundant = {**PROVED, "support": [HEADER, extra]}
    res = run(
        source_id=source_id,
        readers=[answering("reader-a", with_redundant), missing("reader-b", says=True)],
        request=serve({url: nested}),
    )
    assert res.outcome == "cited_change", (source_id, extra, res.reason, res.detail)
    assert res.record["value"] == 128000
    block = res.record["derivation"]["cited_change"]
    assert block["found_by_one_confirmed"] is True
    assert [s["role"] for s in block["readers"][0]["spans"]] == ["quote", "header"]
    if source_id == "kb":
        assert block["readers"][0]["words"] == [
            {"role": "quote", "text": QUOTE},
            {"role": "header", "text": HEADER},
        ]
