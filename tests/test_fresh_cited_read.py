"""MODEL-586: file a card fact as a rule-14 citation of a fresh read of a cite-only page."""

import json
import socket
from datetime import UTC, date, datetime

import pytest
import yaml
from decision import log_segments
from decision.cited_reader import sha256
from decision.log_segments import read_log, read_log_bytes, segment_for_write
from scripts import fresh_cited_read as tool

SUBJECT = "example/model-1"
FACET = "licence.commercial_use"
URL = "https://terms.cite.example/product-terms"
LOOP = "https://other.cite.example/moved"
KEEP = "https://keep.example/model-1"
NOW = datetime(2026, 12, 1, 15, 30, 45, 123456, tzinfo=UTC)
MARKER = "SECRET-PAGE-MARKER"
ANCHOR = "Section 1 describes how the service handles requests."
QUOTE = "Customers may ship the widget in paid products if they follow the example rules."
FILLER = " ".join(f"Section {i} describes how the service handles requests." for i in range(12))
PAGE = (f"<html><body><p>{FILLER}</p><p>Customers may ship the  widget in paid products if "
        f"they follow the\nexample rules.</p><script>var x = 'Seats per user';</script>"
        f"<p>{MARKER}</p></body></html>").encode()
BODY = "\n# Example Model 1\n\nA body the writer keeps.\n"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


def ref(source_id, digest="0"):
    return {"source_id": source_id, "snapshot_ref": "sha256:" + digest * 64,
            "cited_regions": ["audit"]}


def serve(pages=None):
    pages = {URL: PAGE} if pages is None else pages
    calls = []

    def request(url):
        calls.append(url)
        page = pages[url]
        return page if isinstance(page, tuple) else (200, None, page)
    request.calls = calls
    return request


class Data:
    def __init__(self, root, monkeypatch):
        self.root = root
        monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
        region = [{"id": "audit", "locator": {"kind": "page", "value": ""}}]
        self.sources = [
            {"id": "terms", "url": URL, "kind": "provider_terms", "publisher": "other",
             "fetch": "http", "normaliser": "html-default", "cited_regions": region},
            {"id": "guide", "url": URL, "kind": "provider_documentation", "publisher": "example",
             "fetch": "http", "normaliser": "html-default", "cited_regions": region},
            {"id": "model-page", "url": KEEP, "kind": "provider_terms", "publisher": "example",
             "fetch": "http", "normaliser": "html-default", "cited_regions": region},
            {"id": "moved", "url": LOOP, "kind": "provider_terms", "publisher": "other",
             "fetch": "http", "normaliser": "html-default", "cited_regions": region},
        ]
        self.facts = [
            {"facet": "model.context_window", "value": 1000, "state": "known",
             "sources": [ref("model-page")], "effective_from": date(2026, 9, 2)},
            {"facet": FACET, "value": "permitted_with_conditions", "state": "known",
             "sources": [ref("model-page", "7"), ref("terms", "4")],
             "effective_from": date(2026, 9, 2)},
            {"facet": "licence.user_cap", "value": "unbounded", "state": "known",
             "sources": [ref("terms", "4")], "checked_sources": ["old-page"]},
            {"facet": "licence.fine_tuning", "value": "prohibited", "state": "known",
             "sources": [ref("terms", "4")],
             "derivation": {"owner_ruling": {"ruled_by": "someone"}}},
        ]
        (root / "registry").mkdir(parents=True)
        (root / "registry/source-terms.json").write_text(json.dumps(
            {"cite.example": "forbids", "keep.example": "permits"}))
        (root / "registry/sources.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "sources": self.sources}))
        (root / "verification/queue").mkdir(parents=True)
        self.queue.write_text(json.dumps({"event": "checked", "at": "2026-11-01T00:00:00+00:00",
                                          "target": {"kind": "fact", "id": "other#x"},
                                          "outcome": "verified", "diff": []}) + "\n")
        self.write()

    @property
    def card(self):
        return self.root / "models/example/model-1.md"

    @property
    def queue(self):
        return self.root / "verification/queue/events.jsonl"

    def write(self):
        self.card.parent.mkdir(parents=True, exist_ok=True)
        front = {"model_id": SUBJECT, "display_name": "Example Model 1", "facts": self.facts}
        self.card.write_text("---\n" + yaml.safe_dump(front, sort_keys=False) + "---\n" + BODY)

    def front(self):
        return yaml.safe_load(self.card.read_text().split("---", 2)[1])

    def fact(self, facet=FACET):
        return next(f for f in self.front()["facts"] if f["facet"] == facet)

    def events(self):
        # The whole queue: the frozen legacy file, then its monthly segments (MODEL-599).
        return [json.loads(x) for x in read_log(self.queue).splitlines()]

    def files(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Data(tmp_path / "data", monkeypatch)


def run(data, **kw):
    args = dict(data_dir=data.root, subject=SUBJECT, facet=FACET, source_id="terms",
                quotes=[QUOTE], request=serve(), now=lambda: NOW)
    args.update(kw)
    return tool.plan(**args)


def refused(data, reason, **kw):
    before = data.files()
    with pytest.raises(tool.Refused) as caught:
        tool.apply(run(data, **kw))
    assert caught.value.reason == reason, (caught.value.reason, caught.value.detail)
    assert data.files() == before
    for text in (caught.value.detail, str(caught.value)):
        assert MARKER not in text and "widget in paid" not in text
    return caught.value


def test_a_fresh_read_files_the_fact_cited_from_the_page_alone(data):
    before = data.card.read_text()
    old_legacy = data.queue.read_bytes()
    old_queue = read_log_bytes(data.queue)
    planned = run(data)
    assert data.card.read_text() == before and read_log_bytes(data.queue) == old_queue
    tool.apply(planned)

    fact = data.fact()
    assert fact["value"] == "permitted_with_conditions" and fact["state"] == "known"
    (source,) = fact["sources"]
    assert source == {"source_id": "terms", "snapshot_ref": f"sha256:{sha256(PAGE)}",
                      "cited_regions": ["audit"], "retrieved_at": "2026-12-01T15:30:45Z"}
    assert fact["checked_sources"] == ["terms", "model-page"]
    assert fact["effective_from"] == date(2026, 9, 2)
    assert set(fact) == {"facet", "value", "state", "sources", "checked_sources",
                         "effective_from"}
    # Outside the fact's own block, every byte is kept.
    after = data.card.read_text()
    head = before[:before.index(f"- facet: {FACET}")]
    tail = before[before.index("- facet: licence.user_cap"):]
    assert after.startswith(head) and after.endswith(tail)
    # Every other fact and the card body are kept byte for byte.
    others = [f for f in data.front()["facts"] if f["facet"] != FACET]
    assert others == [f for f in data.facts if f["facet"] != FACET]
    assert data.card.read_text().endswith("---\n" + BODY)

    raw = read_log_bytes(data.queue)
    assert raw.startswith(old_queue)
    assert data.queue.read_bytes() == old_legacy  # the legacy file is frozen (MODEL-599)
    collected, checked = data.events()[-2:]
    assert len(data.events()) == 3
    assert collected["event"] == "collected" and checked["event"] == "checked"
    assert collected["at"] == checked["at"] == "2026-12-01T15:30:45+00:00"
    claim = collected["claim"]
    assert claim["target"] == checked["target"] == {"kind": "fact", "id": f"{SUBJECT}#{FACET}"}
    assert claim["collector"] == {"agent": tool.AGENT, "model_family": "deterministic",
                                  "method": tool.METHOD}
    assert claim["value"] == "permitted_with_conditions" and claim["state"] == "known"
    assert claim["names"] == ["Example Model 1"]
    # The claim and the card name one copy.
    (claimed,) = claim["sources"]
    assert {k: claimed[k] for k in ("source_id", "snapshot_ref", "cited_regions")} == \
        {k: source[k] for k in ("source_id", "snapshot_ref", "cited_regions")}
    assert datetime.fromisoformat(claimed["retrieved_at"]) == \
        datetime.fromisoformat(source["retrieved_at"])
    assert checked["outcome"] == "cited" and checked["diff"] == []


def test_no_page_text_or_quote_is_written_anywhere(data):
    tool.apply(run(data))
    for name, blob in data.files().items():
        assert MARKER.encode() not in blob, name
        assert b"widget in paid" not in blob, name
    assert not (data.root / "verification/log.jsonl").exists()


def test_an_absence_reading_files_with_an_anchor_quote(data):
    tool.apply(run(data, facet="licence.user_cap", quotes=[ANCHOR],
                   absent=["monthly active users", "per seat"]))
    fact = data.fact("licence.user_cap")
    assert fact["value"] == "unbounded" and [s["source_id"] for s in fact["sources"]] == ["terms"]
    assert fact["checked_sources"] == ["terms", "old-page"]


def test_script_text_is_not_page_text(data):
    """The visible text is what is read: a phrase only in a script does not count."""
    tool.apply(run(data, facet="licence.user_cap", quotes=[ANCHOR], absent=["seats per user"]))


def test_a_quote_not_on_the_page_files_nothing(data):
    error = refused(data, "quote_not_found", quotes=[QUOTE, "Fine-tuning is prohibited."])
    assert error.detail == "1 of 2 quotes are not on the page"


def test_an_absent_phrase_on_the_page_files_nothing(data):
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[ANCHOR],
            absent=["if they follow"])


def test_quotes_fold_case_whitespace_and_typographic_marks(data):
    run(data, quotes=["customers may ship the widget in paid products if they follow the "
                      "example rules."])
    page = f"<p>{FILLER} The “Service” — Example Studio’s terms.</p>".encode()
    run(data, quotes=['the "service" - example studio\'s terms.'], request=serve({URL: page}))


def test_nothing_to_check_is_refused_before_any_request(data):
    request = serve()
    refused(data, "nothing_to_check", quotes=[], request=request)
    refused(data, "nothing_to_check", quotes=["  "], request=request)
    refused(data, "nothing_to_check", quotes=[], absent=["per seat"], request=request)
    assert request.calls == []


def test_a_retaining_host_is_never_requested(data):
    request = serve()
    refused(data, "host_not_cite_only", source_id="model-page", request=request)
    assert request.calls == []


def test_a_redirect_to_a_retaining_host_is_refused(data):
    request = serve({URL: (302, KEEP, b"")})
    refused(data, "redirect_to_retaining_host", request=request)
    assert request.calls == [URL]


def test_a_redirect_between_cite_only_hosts_is_recorded(data):
    data.facts[1]["sources"].append(ref("moved", "5"))
    data.write()
    tool.apply(run(data, request=serve({URL: (301, LOOP, b""), LOOP: PAGE})))
    (source,) = data.fact()["sources"]
    assert source["resolved_urls"] == [LOOP]
    assert data.fact()["checked_sources"] == ["terms", "model-page", "moved"]
    (claimed,) = data.events()[-2]["claim"]["sources"]
    assert claimed["resolved_urls"] == [LOOP]


def test_an_unreadable_page_files_nothing(data):
    refused(data, "page_unreadable", request=serve({URL: (404, None, b"")}))


def test_the_source_must_be_registered_and_of_a_permitted_kind(data):
    refused(data, "source_not_registered", source_id="missing")
    refused(data, "source_kind_not_permitted", source_id="guide")


def test_the_region_must_be_registered(data):
    refused(data, "region_not_registered", region="model-spec")
    run(data, region="audit")


def test_a_derived_fact_keeps_its_own_path(data):
    refused(data, "fact_has_derivation", facet="licence.fine_tuning")


def test_only_card_and_offering_facts(data):
    refused(data, "not_a_card_fact", subject="not a subject")
    refused(data, "unknown_offering", subject="openai/openai/gpt-x/global/standard",
            facet="offering.data.zero_retention")
    refused(data, "registry_lookup_failed", subject="example/missing")
    refused(data, "registry_lookup_failed", facet="licence.patent_grant")


def test_a_card_or_queue_changed_after_planning_is_not_written(data):
    planned = run(data)
    data.card.write_text(data.card.read_text() + "\n")
    before = data.files()
    with pytest.raises(tool.Refused) as caught:
        tool.apply(planned)
    assert caught.value.reason == "changed_since_planning" and data.files() == before

    planned = run(data)
    with data.queue.open("a") as fh:
        fh.write("{}\n")
    before = data.files()
    with pytest.raises(tool.Refused):
        tool.apply(planned)
    assert data.files() == before


def test_a_queue_event_after_the_read_is_refused(data):
    with data.queue.open("a") as fh:
        fh.write(json.dumps({"event": "checked", "at": "2026-12-02T00:00:00+00:00",
                             "target": {"kind": "fact", "id": f"{SUBJECT}#{FACET}"},
                             "outcome": "cited", "diff": []}) + "\n")
    refused(data, "queue_ahead")


def spans(tmp_path, quote=(QUOTE,), absent=()):
    path = tmp_path / "spans.json"
    path.write_text(json.dumps({"quote": list(quote), "absent": list(absent)}))
    return str(path)


def test_the_command_writes_only_with_write_and_prints_no_page_text(data, tmp_path, capsys):
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", "terms", "--spans", spans(tmp_path)]
    before = data.files()
    assert tool.main(argv, request=serve()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "cited" and out["written"] is None and out["quotes_found"] == 1
    assert out["snapshot_ref"] == f"sha256:{sha256(PAGE)}"
    assert out["fact_id"] == f"{SUBJECT}#{FACET}"
    assert data.files() == before

    assert tool.main([*argv, "--write"], request=serve()) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed)["written"] == "models/example/model-1.md"
    assert MARKER not in printed and "widget in paid" not in printed

    argv[-1] = spans(tmp_path, quote=(QUOTE, "not there"))
    assert tool.main(argv, request=serve()) == 1
    printed = capsys.readouterr().out
    assert json.loads(printed)["reason"] == "quote_not_found" and "not there" not in printed


def test_a_bad_argument_is_not_echoed(data, capsys):
    with pytest.raises(SystemExit):
        tool.main(["--data-dir", str(data.root), "--quote", MARKER])
    captured = capsys.readouterr()
    assert MARKER not in captured.out + captured.err


def test_a_malformed_spans_file_is_refused(data, tmp_path, capsys):
    path = tmp_path / "spans.json"
    path.write_text(json.dumps({"quote": QUOTE}))
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", "terms", "--spans", str(path)]
    assert tool.main(argv, request=serve()) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "nothing_to_check"


def test_the_claim_carries_the_facts_stored_id(data):
    data.facts[1]["id"] = "example/model-1#stored-id"
    data.write()
    tool.apply(run(data))
    assert data.events()[-2]["claim"]["target"]["id"] == "example/model-1#stored-id"


def test_the_claim_uses_the_cards_model_id(data):
    front = data.front()
    front["model_id"] = "example/Model-1"
    data.card.write_text("---\n" + yaml.safe_dump(front, sort_keys=False) + "---\n" + BODY)
    tool.apply(run(data))
    assert data.events()[-1]["target"]["id"] == f"example/Model-1#{FACET}"


def test_an_allowlisted_fact_is_refused(data):
    path = data.root / tool.ALLOWLIST
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "facts": [{"id": f"{SUBJECT}#{FACET}"}]}))
    refused(data, "fact_allowlisted")


def test_a_short_page_proves_nothing(data):
    page = f"<html><body><script>{FILLER * 3}</script><p>{QUOTE}</p></body></html>".encode()
    refused(data, "page_too_short", request=serve({URL: page}))


def test_a_non_ascii_redirect_host_is_never_requested(data):
    request = serve({URL: (302, "https://fa\u00df.cite.example/x", b"")})
    refused(data, "page_unreadable", request=request)
    assert request.calls == [URL]


def test_a_redirect_with_a_query_is_not_kept(data):
    refused(data, "redirect_not_citable",
            request=serve({URL: (302, LOOP + "?t=" + MARKER, b""), LOOP + "?t=" + MARKER: PAGE}))


def test_the_plan_reads_its_own_data_dirs_terms(data, tmp_path, monkeypatch):
    other = tmp_path / "other"
    (other / "registry").mkdir(parents=True)
    (other / "registry/source-terms.json").write_text(json.dumps({"cite.example": "permits"}))
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(other))
    run(data)


def test_a_failed_queue_append_changes_nothing(data, monkeypatch):
    planned = run(data)
    before = data.files()

    def fail(fd, lines):
        raise OSError("disk full")
    monkeypatch.setattr(log_segments, "_write", fail)
    with pytest.raises(OSError):
        tool.apply(planned)
    assert data.files() == before


def test_a_card_edit_after_planning_is_never_overwritten(data):
    planned = run(data)
    data.card.write_text(data.card.read_text().replace("Example Model 1", "Example Model One"))
    before = data.files()
    with pytest.raises(tool.Refused):
        tool.apply(planned)
    assert data.files() == before


def test_a_partial_queue_append_is_cut_back(data, monkeypatch):
    planned = run(data)
    before = data.files()

    def partial(fd, lines):
        import os
        os.write(fd, lines[:17])
        raise OSError("disk full")
    monkeypatch.setattr(log_segments, "_write", partial)
    with pytest.raises(OSError):
        tool.apply(planned)
    assert data.files() == before


def test_a_failed_card_write_is_half_done_and_finish_needs_no_read(data, monkeypatch, capsys):
    planned = run(data)
    real = tool.write_atomic

    def fail(path, data_bytes):
        raise OSError("read-only")
    monkeypatch.setattr(tool, "write_atomic", fail)
    with pytest.raises(tool.Refused) as caught:
        tool.apply(planned)
    assert caught.value.reason == "half_done"
    assert len(data.events()) == 3
    monkeypatch.setattr(tool, "write_atomic", real)

    def no_read(url):
        pytest.fail("finish read a page")
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET, "--finish"]
    assert tool.main(argv, request=no_read) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "finished"
    claim = data.events()[-2]["claim"]
    (source,) = data.fact()["sources"]
    assert [s["source_id"] for s in claim["sources"]] == [source["source_id"]] == ["terms"]
    assert source["snapshot_ref"] == claim["sources"][0]["snapshot_ref"]
    assert data.fact()["checked_sources"] == ["terms", "model-page"]
    before = data.files()
    assert tool.main(argv, request=no_read) == 0  # already finished: nothing changes
    assert data.files() == before


def test_finish_refuses_a_claim_this_tool_did_not_file(data, capsys):
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET, "--finish"]
    before = data.files()
    assert tool.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "changed_since_planning"
    assert data.files() == before


def test_a_failed_append_never_cuts_another_writers_line(data, monkeypatch):
    planned = run(data)
    foreign = b'{"event": "checked", "at": "2026-11-02T00:00:00+00:00"}\n'

    def raced(fd, lines):
        with segment_for_write(data.queue).open("ab") as fh:  # the segment being appended to
            fh.write(foreign)
        raise OSError("raced")
    monkeypatch.setattr(log_segments, "_write", raced)
    with pytest.raises(OSError):
        tool.apply(planned)
    assert read_log_bytes(data.queue).endswith(foreign)


def test_a_redirect_to_a_page_the_fact_does_not_cite_is_refused(data):
    refused(data, "redirect_not_citable", request=serve({URL: (301, LOOP, b""), LOOP: PAGE}))


def test_inline_markup_does_not_split_a_word(data):
    page = f"<html><body><p>{FILLER}</p><p>The user<em>name</em> field.</p></body></html>"
    page = page.encode()
    run(data, quotes=["the username field"], request=serve({URL: page}))
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[ANCHOR],
            absent=["username"], request=serve({URL: page}))


def test_hidden_text_is_not_a_quote_but_is_not_absent_either(data):
    page = (f"<html><body><p>{FILLER}</p><div hidden><p>{QUOTE}</p></div>"
            f"<span style='display: none'>per seat</span></body></html>").encode()
    refused(data, "quote_not_found", request=serve({URL: page}))
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[ANCHOR],
            absent=["per seat"], request=serve({URL: page}))


def test_only_a_page_the_fact_cites_or_lists_is_read(data):
    request = serve()
    refused(data, "source_not_on_fact", source_id="moved", request=request)
    assert request.calls == []
    tool.apply(run(data, facet="licence.user_cap", quotes=[ANCHOR], absent=["per seat"]))
    data.facts[1]["checked_sources"] = ["moved"]
    data.write()
    refused(data, "source_not_on_fact", source_id="moved")


def test_a_percent_encoded_host_is_never_requested(data):
    data.sources[0]["url"] = "https://fa%C3%9F.cite.example/terms"
    (data.root / "registry/sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": data.sources}))
    request = serve()
    refused(data, "host_unreadable", request=request)
    assert request.calls == []


def test_a_percent_encoded_redirect_host_is_never_requested(data):
    request = serve({URL: (302, "https://fa%C3%9F.cite.example/x", b"")})
    refused(data, "page_unreadable", request=request)
    assert request.calls == [URL]


def test_an_unregistered_redirect_path_is_not_kept(data):
    hop = "https://terms.cite.example/" + MARKER
    refused(data, "redirect_not_citable", request=serve({URL: (302, hop, b""), hop: PAGE}))


def test_typed_spans_are_refused(data, monkeypatch, capsys):
    class Tty:
        def isatty(self):
            return True

        def read(self):
            pytest.fail("read a terminal")
    monkeypatch.setattr("sys.stdin", Tty())
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", "terms", "--spans", "-"]
    assert tool.main(argv, request=serve()) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "nothing_to_check"


def test_a_comment_next_to_the_block_or_crlf_is_refused(data):
    text = data.card.read_text()
    data.card.write_text(text.replace("- facet: licence.user_cap",
                                      "# a note on the user cap\n- facet: licence.user_cap"))
    refused(data, "card_not_plain")
    data.card.write_text(text.replace("\n", "\r\n"))
    refused(data, "card_not_plain")


def test_a_comment_elsewhere_is_kept(data):
    text = data.card.read_text()
    data.card.write_text(text.replace("- facet: model.context_window",
                                      "# a note\n- facet: model.context_window"))
    tool.apply(run(data))
    assert "# a note\n- facet: model.context_window" in data.card.read_text()


def test_the_filed_fact_is_cited_and_dated_by_the_read(data):
    from decision.citation import fact_citation
    from decision.retention import using_data_dir
    from scripts.data_trust.catalogue import retrieved_on

    tool.apply(run(data))
    fact = data.fact()
    with using_data_dir(data.root):
        citation = fact_citation(fact, {s["id"]: s["url"] for s in data.sources})
    assert citation["status"] == "cited"
    assert retrieved_on(citation, {"terms"}) == "2026-12-01"


def test_a_refused_append_never_cuts_a_foreign_prefix(data, monkeypatch):
    planned = run(data)
    foreign = planned.queue_lines[:10]
    # Another writer's bytes land after the outer check: the append reads them and refuses.
    monkeypatch.setattr(tool.Snapshot, "same", lambda self: True)
    with segment_for_write(data.queue).open("ab") as fh:  # the segment the append goes to
        fh.write(foreign)
    with pytest.raises(tool.Refused) as caught:
        tool.apply(planned)
    assert caught.value.reason == "changed_since_planning"
    assert segment_for_write(data.queue).read_bytes().endswith(foreign)


def test_finish_writes_the_latest_read_time_of_an_unchanged_page(data, monkeypatch):
    tool.apply(run(data))
    later = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    planned = run(data, now=lambda: later)
    real = tool.write_atomic
    monkeypatch.setattr(tool, "write_atomic", lambda *a: (_ for _ in ()).throw(OSError("ro")))
    with pytest.raises(tool.Refused):
        tool.apply(planned)
    monkeypatch.setattr(tool, "write_atomic", real)
    assert data.fact()["sources"][0]["retrieved_at"] == "2026-12-01T15:30:45Z"
    tool.finish(data_dir=data.root, subject=SUBJECT, facet=FACET)
    assert data.fact()["sources"][0]["retrieved_at"] == "2026-12-02T09:00:00Z"


def test_a_hidden_inline_word_is_not_absent(data):
    page = (f"<html><body><p>{FILLER}</p><span hidden>user<em>name</em></span>"
            f"<script>var seatcap = 1;</script></body></html>").encode()
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[ANCHOR],
            absent=["username"], request=serve({URL: page}))
    run(data, facet="licence.user_cap", quotes=[ANCHOR], absent=["seatcap"],
        request=serve({URL: page}))


def test_a_noscript_inline_word_is_not_absent(data):
    page = (f"<html><body><p>{FILLER}</p><noscript>user<em>name</em></noscript>"
            f"</body></html>").encode()
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[ANCHOR],
            absent=["username"], request=serve({URL: page}))


def _proof_on_page(page: bytes, quote: str) -> bool:
    """Whether the proof check finds ``quote`` on ``page`` (its step 1)."""
    from decision.page_lines import page_lines
    from decision.proof import Answer, Context, check_answer

    model = Context(facet="model.context_window", names=("Example Model 1", "model-1"),
                    others=(), lab_source=True, related={}, today=date(2026, 12, 1),
                    keeps_copies=False)
    got = check_answer(Answer(quote, (), None), page_lines(page), model)
    return (got.reason, got.check) != ("no_proof", "on_page")


def test_a_quote_is_taken_where_the_proof_check_takes_it(data):
    # MODEL-655: within one line of the page, before the cut of the reader's text
    page = f"<html><body><p>{FILLER}</p><p>{QUOTE}</p></body></html>".encode()
    run(data, request=serve({URL: page}))
    assert _proof_on_page(page, QUOTE)


def test_a_quote_past_the_cut_is_refused_by_the_read_and_the_proof_check(data):
    long = "".join(f"<p>{FILLER} {n}</p>" for n in range(200))
    page = f"<html><body>{long}<p>{QUOTE}</p></body></html>".encode()
    assert len(tool.visible_text(page)) > 90000
    refused(data, "quote_not_found", request=serve({URL: page}))
    assert not _proof_on_page(page, QUOTE)


def test_a_quote_across_two_lines_is_refused_by_the_read_and_the_proof_check(data):
    first, second = QUOTE.split(" in paid ")
    for parted in (f"<p>{first} in paid</p><p>{second}</p>",
                   f"<table><tr><td>{first} in paid</td><td>{second}</td></tr></table>"):
        page = f"<html><body><p>{FILLER}</p>{parted}</body></html>".encode()
        refused(data, "quote_not_found", request=serve({URL: page}))
        assert not _proof_on_page(page, QUOTE), parted
# MODEL-664: a page rendered by JavaScript is read through the capped Firecrawl path.
SHELL = f"<html><body><div id='app'></div><script>{FILLER * 3}</script></body></html>".encode()


@pytest.fixture
def firecrawl(monkeypatch):
    """``FirecrawlFetcher`` itself over a stub transport: no network, no key from the host."""
    import httpx
    from decision import firecrawl as fc

    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key-not-real")
    monkeypatch.setattr(fc, "FIRECRAWL_HOSTS", frozenset({"terms.cite.example"}))
    calls, pages = [], {"html": PAGE, "origins": {"sourceURL": URL}}

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 500}})
        metadata = {"statusCode": 200, **pages["origins"]}
        return httpx.Response(200, json={"success": True, "data": {
            "rawHtml": pages["html"].decode(), "metadata": metadata}})

    def make(allowance=1):
        return tool.FirecrawlRender(allowance=allowance, transport=httpx.MockTransport(handler))
    make.calls, make.pages = calls, pages
    return make


def test_a_short_plain_page_is_rendered_and_read(data, firecrawl):
    render = firecrawl()
    tool.apply(planned := run(data, request=serve({URL: SHELL}), render=render))
    assert planned.fetch == "rendered" and firecrawl.calls == ["GET", "POST"]
    assert render.fetcher.credits_spent == 1
    (source,) = data.fact()["sources"]
    # The hash is of the rendered page the quotes were read from.
    assert source["snapshot_ref"] == f"sha256:{sha256(PAGE)}" != f"sha256:{sha256(SHELL)}"
    assert "resolved_urls" not in source
    collected = data.events()[-2]
    assert collected["claim"]["collector"]["method"] == tool.RENDERED_METHOD


def test_a_plain_page_long_enough_is_never_rendered(data):
    def render(url):
        pytest.fail("rendered a page the plain fetch could read")
    assert run(data, render=render).fetch == "plain"


def test_a_rendered_page_still_too_short_is_refused(data, firecrawl):
    firecrawl.pages["html"] = SHELL
    refused(data, "page_too_short", request=serve({URL: SHELL}), render=firecrawl())
    assert firecrawl.calls == ["GET", "POST"]


def test_a_cite_only_rendered_page_is_written_nowhere(data, firecrawl, tmp_path, capsys):
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", "terms", "--spans", spans(tmp_path), "--write"]
    assert tool.main(argv, request=serve({URL: SHELL}), render=firecrawl()) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["fetch"] == "rendered"
    for text in (printed.out, printed.err):
        assert MARKER not in text and "widget in paid" not in text
    for path in tmp_path.rglob("*"):  # the data checkout and the operator's spans file
        if path.is_file():
            assert MARKER.encode() not in path.read_bytes(), path
    for name, blob in data.files().items():
        assert b"widget in paid" not in blob, name


def test_the_render_cap_is_honoured(data, firecrawl):
    spent = firecrawl(allowance=0)
    caught = refused(data, "page_too_short", request=serve({URL: SHELL}), render=spent)
    assert "allowance exhausted" in caught.detail and firecrawl.calls == []
    once = firecrawl()  # one credit: the second read in the run is refused, not sent
    run(data, request=serve({URL: SHELL}), render=once)
    caught = refused(data, "page_too_short", request=serve({URL: SHELL}), render=once)
    assert "allowance exhausted" in caught.detail and firecrawl.calls == ["GET", "POST"]


def test_the_default_render_is_firecrawl_with_its_host_list(data, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key-not-real")
    caught = refused(data, "page_too_short", request=serve({URL: SHELL}))
    assert "host is not allowed" in caught.detail


@pytest.mark.parametrize(
    "host",
    [
        "ai.google.dev",
        "aistudio.google.com",
        "qwen.ai",
        "www.alibabacloud.com",
        "docs.modelstudio.console.alibabacloud.com",
    ],
)
def test_model_664_approved_hosts_render_cite_only_with_zero_retained_bytes(
    data, tmp_path, monkeypatch, capsys, host
):
    import httpx
    from decision import firecrawl as fc

    approved_url = f"https://{host}/legal/terms"
    assert fc.firecrawl_allowed(approved_url)
    assert not fc.firecrawl_allowed(f"https://sub.{host}/legal/terms")

    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key-not-real")
    terms_path = data.root / "registry/source-terms.json"
    terms = json.loads(terms_path.read_text())
    terms[host] = "forbids"
    terms_path.write_text(json.dumps(terms))
    data.sources[0]["url"] = approved_url
    (data.root / "registry/sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": data.sources})
    )
    data.write()

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 500}})
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "rawHtml": PAGE.decode(),
                    "metadata": {"statusCode": 200, "sourceURL": approved_url},
                },
            },
        )

    render = tool.FirecrawlRender(allowance=1, transport=httpx.MockTransport(handler))
    argv = [
        "--data-dir", str(data.root),
        "--subject", SUBJECT,
        "--facet", FACET,
        "--source", "terms",
        "--spans", spans(tmp_path),
        "--write",
    ]
    assert tool.main(argv, request=serve({approved_url: SHELL}), render=render) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["fetch"] == "rendered"
    for text in (printed.out, printed.err):
        assert MARKER not in text and "widget in paid" not in text
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert MARKER.encode() not in path.read_bytes(), path
    for name, blob in data.files().items():
        assert b"widget in paid" not in blob, name


def test_a_rendered_redirect_is_checked_as_a_plain_one(data, firecrawl, monkeypatch):
    from decision import firecrawl as fc

    firecrawl.pages["origins"] = {"sourceURL": URL, "final_url": KEEP}
    refused(data, "redirect_to_retaining_host", request=serve({URL: SHELL}), render=firecrawl())
    # On the allow-list but not cited by the fact: not kept, as on the plain path.
    monkeypatch.setattr(fc, "FIRECRAWL_HOSTS",
                        frozenset({"terms.cite.example", "other.cite.example"}))
    firecrawl.pages["origins"] = {"sourceURL": URL, "final_url": LOOP}
    refused(data, "redirect_not_citable", request=serve({URL: SHELL}), render=firecrawl())


def test_a_rendered_redirect_off_the_allow_list_is_refused(data, firecrawl):
    # LOOP is cite-only and cited by the fact, but its host is not on the allow-list.
    data.facts[1]["sources"].append(ref("moved", "5"))
    data.write()
    firecrawl.pages["origins"] = {"sourceURL": URL, "final_url": LOOP}
    caught = refused(data, "page_unreadable", request=serve({URL: SHELL}), render=firecrawl())
    assert "allow-list" in caught.detail


def test_an_allowed_rendered_redirect_is_read_and_recorded(data, firecrawl, monkeypatch):
    from decision import firecrawl as fc

    monkeypatch.setattr(fc, "FIRECRAWL_HOSTS",
                        frozenset({"terms.cite.example", "other.cite.example"}))
    data.facts[1]["sources"].append(ref("moved", "5"))
    data.write()
    firecrawl.pages["origins"] = {"sourceURL": URL, "final_url": LOOP}
    tool.apply(planned := run(data, request=serve({URL: SHELL}), render=firecrawl()))
    assert planned.fetch == "rendered"
    assert data.fact()["sources"][0]["resolved_urls"] == [LOOP]


def test_a_rendered_chain_longer_than_the_plain_limit_is_refused(data, firecrawl, monkeypatch):
    from decision import firecrawl as fc
    from decision.cited_change import MAX_HOPS

    hops = [f"https://terms.cite.example/hop-{i}" for i in range(MAX_HOPS + 1)]
    monkeypatch.setattr(fc, "FIRECRAWL_HOSTS", frozenset({"terms.cite.example"}))
    firecrawl.pages["origins"] = {"sourceURL": URL, "resolved_urls": hops[:-1],
                                  "final_url": hops[-1]}
    caught = refused(data, "page_unreadable", request=serve({URL: SHELL}), render=firecrawl())
    assert "too many redirects" in caught.detail


def test_repeated_rendered_hops_count_before_deduplication(data, firecrawl, monkeypatch):
    # A -> B -> A -> B -> A: four redirects, which Firecrawl's de-duplicated origins hide.
    from decision import firecrawl as fc

    monkeypatch.setattr(fc, "FIRECRAWL_HOSTS",
                        frozenset({"terms.cite.example", "other.cite.example"}))
    data.facts[1]["sources"].append(ref("moved", "5"))
    data.write()
    firecrawl.pages["origins"] = {"sourceURL": URL, "resolved_urls": [LOOP, URL, LOOP],
                                  "final_url": URL}
    caught = refused(data, "page_unreadable", request=serve({URL: SHELL}), render=firecrawl())
    assert "too many redirects" in caught.detail
    # Three redirects (the plain fetch's limit) still read.
    firecrawl.pages["origins"] = {"sourceURL": URL, "resolved_urls": [LOOP, URL],
                                  "final_url": LOOP}
    assert run(data, request=serve({URL: SHELL}), render=firecrawl()).fetch == "rendered"


def test_repeated_rendered_self_redirects_are_each_counted(data, firecrawl):
    # A -> A -> A -> A -> A: four self-redirects, each one a hop.
    firecrawl.pages["origins"] = {"sourceURL": URL, "resolved_urls": [URL] * 4,
                                  "final_url": URL}
    caught = refused(data, "page_unreadable", request=serve({URL: SHELL}), render=firecrawl())
    assert "too many redirects" in caught.detail


# MODEL-668: an offering fact takes the card fact's path and is written into its offering file.
OFFERING = "example-cloud/example/model-1/global/standard"
ZDR = "offering.data.zero_retention"
RETENTION = "offering.data.retention"
HEAD = "# Scope: a note in the writer's own words, kept above the rows.\n"


def offering_fact(subject, facet, value, state="known"):
    return {"id": f"{subject}#{facet}", "subject": {"kind": "offering", "id": subject},
            "facet": facet, "value": value, "state": state, "sources": [ref("terms", "4")],
            "checked_sources": ["old-page"]}


class Offerings:
    def __init__(self, data):
        self.data = data
        (data.root / "registry/providers.yaml").write_text(yaml.safe_dump(
            {"providers": [{"id": "example-cloud", "name": "Example Cloud"}]}))
        other = OFFERING.replace("/global/", "/eu/")
        self.rows = [
            {"model": SUBJECT, "provider": "example-cloud", "region": "global",
             "tier": "standard", "facts": [offering_fact(OFFERING, ZDR, False),
                                           offering_fact(OFFERING, RETENTION, "thirty days")]},
            {"model": SUBJECT, "provider": "example-cloud", "region": "eu", "tier": "standard",
             "facts": [offering_fact(other, ZDR, False)]},
        ]
        self.write()

    @property
    def path(self):
        return self.data.root / "offerings/example-cloud/example/model-1.yaml"

    def write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(HEAD + yaml.safe_dump(self.rows, sort_keys=False))

    def fact(self, facet=ZDR, region="global"):
        (row,) = [r for r in yaml.safe_load(self.path.read_text()) if r["region"] == region]
        return next(f for f in row["facts"] if f["facet"] == facet)


@pytest.fixture
def offerings(data):
    return Offerings(data)


def run_offering(data, **kw):
    return run(data, **{"subject": OFFERING, "facet": ZDR, **kw})


def test_an_offering_fact_is_filed_with_the_same_events_as_a_card_fact(data, offerings):
    before, card = offerings.path.read_text(), data.card.read_bytes()
    planned = run_offering(data)
    assert offerings.path.read_text() == before  # planning writes nothing
    assert tool.apply(planned) == offerings.path
    assert data.card.read_bytes() == card

    fact = offerings.fact()
    assert fact["value"] is False and fact["state"] == "known"
    assert fact["id"] == f"{OFFERING}#{ZDR}"
    assert fact["subject"] == {"kind": "offering", "id": OFFERING}
    (source,) = fact["sources"]
    assert source == {"source_id": "terms", "snapshot_ref": f"sha256:{sha256(PAGE)}",
                      "cited_regions": ["audit"], "retrieved_at": "2026-12-01T15:30:45Z"}
    assert fact["checked_sources"] == ["terms", "old-page"]
    # The head comment, the fact's siblings and the other row are kept byte for byte.
    after = offerings.path.read_text()
    assert after.startswith(HEAD + before[len(HEAD):before.index(f"- id: {OFFERING}#{ZDR}")])
    assert after.endswith(before[before.index(f"  - id: {OFFERING}#{RETENTION}"):])
    assert offerings.fact(region="eu") == offerings.rows[1]["facts"][0]

    collected, checked = data.events()[-2:]
    assert len(data.events()) == 3
    claim = collected["claim"]
    assert claim["target"] == checked["target"] == {"kind": "fact", "id": f"{OFFERING}#{ZDR}"}
    assert claim["subject"] == OFFERING and claim["field"] == ZDR
    assert claim["names"] == ["Example Model 1"]
    assert claim["value"] is False and claim["state"] == "known"
    assert claim["label"] == "Zero retention available"
    assert claim["collector"] == {"agent": tool.AGENT, "model_family": "deterministic",
                                  "method": tool.METHOD}
    (claimed,) = claim["sources"]
    assert claimed["snapshot_ref"] == source["snapshot_ref"]
    assert checked["outcome"] == "cited" and checked["diff"] == []
    assert not (data.root / "verification/log.jsonl").exists()

    # A card fact's filing makes the same two events, in the same shape.
    tool.apply(run(data))
    card_collected, card_checked = data.events()[-2:]
    assert [e["event"] for e in data.events()[-4:]] == ["collected", "checked"] * 2
    assert set(card_collected) == set(collected) and set(card_checked) == set(checked)
    assert set(card_collected["claim"]) == set(claim)
    assert card_collected["claim"]["collector"] == claim["collector"]


def test_the_offering_command_writes_the_offering_file(data, offerings, tmp_path, capsys):
    argv = ["--data-dir", str(data.root), "--subject", OFFERING, "--facet", ZDR,
            "--source", "terms", "--spans", spans(tmp_path), "--write"]
    assert tool.main(argv, request=serve()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "cited" and out["fact_id"] == f"{OFFERING}#{ZDR}"
    assert out["written"] == "offerings/example-cloud/example/model-1.yaml"


def test_a_half_done_offering_filing_is_finished_without_a_read(data, offerings, monkeypatch):
    planned = run_offering(data)
    monkeypatch.setattr(tool, "write_atomic", lambda *a: (_ for _ in ()).throw(OSError("ro")))
    with pytest.raises(tool.Refused) as caught:
        tool.apply(planned)
    assert caught.value.reason == "half_done"
    monkeypatch.undo()
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    assert tool.finish(data_dir=data.root, subject=OFFERING, facet=ZDR) == offerings.path
    assert offerings.fact()["sources"][0]["snapshot_ref"] == f"sha256:{sha256(PAGE)}"


def test_an_unknown_offering_is_refused_before_any_request(data, offerings):
    request = serve()
    error = refused(data, "unknown_offering", subject=OFFERING.replace("/global/", "/us/"),
                    facet=ZDR, request=request)
    assert "row" in error.detail
    refused(data, "unknown_offering", subject="nowhere/example/model-1/global/standard",
            facet=ZDR, request=request)
    refused(data, "unknown_offering", subject="example-cloud/subscription/pro", facet=ZDR,
            request=request)
    assert request.calls == []


def test_a_card_facet_on_an_offering_is_refused(data, offerings):
    request = serve()
    refused(data, "not_an_offering_facet", subject=OFFERING, facet=FACET, request=request)
    refused(data, "unknown_facet", subject=OFFERING, facet="offering.no_such_facet",
            request=request)
    assert request.calls == []


def test_an_offering_facet_not_filed_on_the_offering_is_refused(data, offerings):
    refused(data, "registry_lookup_failed", subject=OFFERING, facet="offering.price.input",
            source_id="guide")


def test_a_value_not_of_the_facets_type_is_refused(data, offerings):
    request = serve()
    refused(data, "value_not_of_facet", subject=OFFERING, facet=RETENTION, request=request)
    offerings.rows[0]["facts"][0].update(value=None, state="known")
    offerings.write()
    refused(data, "value_not_of_facet", subject=OFFERING, facet=ZDR, request=request)
    offerings.rows[0]["facts"][0].update(value=True, state="not_disclosed")
    offerings.write()
    refused(data, "value_not_of_facet", subject=OFFERING, facet=ZDR, request=request)
    assert request.calls == []
    offerings.rows[0]["facts"][0].update(value=None, state="not_disclosed")
    offerings.write()
    tool.apply(run_offering(data))
    assert offerings.fact()["state"] == "not_disclosed" and offerings.fact()["value"] is None


def test_a_cite_only_offering_page_keeps_no_bytes(data, offerings, firecrawl, tmp_path,
                                                  capsys):
    argv = ["--data-dir", str(data.root), "--subject", OFFERING, "--facet", ZDR,
            "--source", "terms", "--spans", spans(tmp_path), "--write"]
    assert tool.main(argv, request=serve({URL: SHELL}), render=firecrawl()) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["fetch"] == "rendered"
    assert offerings.fact()["sources"][0]["snapshot_ref"] == f"sha256:{sha256(PAGE)}"
    for text in (printed.out, printed.err):
        assert MARKER not in text and "widget in paid" not in text
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert MARKER.encode() not in path.read_bytes(), path
    for name, blob in data.files().items():
        assert b"widget in paid" not in blob, name


def test_an_offering_fact_with_a_derivation_or_comment_is_refused(data, offerings):
    text = offerings.path.read_text()
    offerings.path.write_text(text.replace(f"  - id: {OFFERING}#{RETENTION}",
                                           f"  # a note\n  - id: {OFFERING}#{RETENTION}"))
    refused(data, "card_not_plain", subject=OFFERING, facet=ZDR)
    offerings.rows[0]["facts"][0]["derivation"] = {"owner_ruling": {"ruled_by": "someone"}}
    offerings.write()
    refused(data, "fact_has_derivation", subject=OFFERING, facet=ZDR)


def test_an_offering_file_with_yaml_aliases_is_not_edited(data, offerings):
    text = offerings.path.read_text()
    assert "region: eu\n" in text
    offerings.path.write_text(text.replace("region: eu\n", "region: &r eu\n  zone: *r\n"))
    error = refused(data, "registry_lookup_failed", subject=OFFERING, facet=ZDR)
    assert "aliases" in error.detail


# Review (MODEL-668): --finish takes only a claim for the fact's own subject and facet, and an
# offering fact is filed only under its own, unique location id.
def half_done(data, monkeypatch, **kw):
    planned = run(data, **kw)
    monkeypatch.setattr(tool, "write_atomic", lambda *a: (_ for _ in ()).throw(OSError("ro")))
    with pytest.raises(tool.Refused) as caught:
        tool.apply(planned)
    assert caught.value.reason == "half_done"
    monkeypatch.undo()
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)


def edit_claim(data, **changes):
    segment = segment_for_write(data.queue)
    lines = segment.read_text().splitlines(keepends=True)
    event = json.loads(lines[-2])
    assert event["event"] == "collected"
    event["claim"].update(changes)
    lines[-2] = json.dumps(event, sort_keys=True) + "\n"
    segment.write_text("".join(lines))


def finish_refused(data, reason, **kw):
    before = data.files()
    with pytest.raises(tool.Refused) as caught:
        tool.finish(data_dir=data.root, **kw)
    assert caught.value.reason == reason, (caught.value.reason, caught.value.detail)
    assert data.files() == before


def test_finish_refuses_a_claim_for_another_subject(data, monkeypatch):
    half_done(data, monkeypatch)
    edit_claim(data, subject="example/model-2")
    finish_refused(data, "claim_not_for_fact", subject=SUBJECT, facet=FACET)


def test_finish_refuses_a_claim_for_another_facet(data, monkeypatch):
    half_done(data, monkeypatch)
    edit_claim(data, field="licence.user_cap")
    finish_refused(data, "claim_not_for_fact", subject=SUBJECT, facet=FACET)


def test_finish_refuses_an_offering_claim_for_another_offering(data, offerings, monkeypatch):
    half_done(data, monkeypatch, subject=OFFERING, facet=ZDR)
    edit_claim(data, subject=OFFERING.replace("/global/", "/eu/"))
    finish_refused(data, "claim_not_for_fact", subject=OFFERING, facet=ZDR)


def test_an_offering_fact_without_a_stored_id_is_refused(data, offerings):
    del offerings.rows[0]["facts"][0]["id"]
    offerings.write()
    refused(data, "fact_id_missing", subject=OFFERING, facet=ZDR)


def test_an_offering_fact_id_not_its_location_is_refused(data, offerings):
    offerings.rows[0]["facts"][0]["id"] = f"{OFFERING}#offering.data.renamed"
    offerings.write()
    refused(data, "fact_id_not_location", subject=OFFERING, facet=ZDR)


def test_an_offering_fact_id_reused_by_another_offering_is_refused(data, offerings):
    offerings.rows[1]["facts"][0]["id"] = f"{OFFERING}#{ZDR}"
    offerings.write()
    refused(data, "fact_id_reused", subject=OFFERING, facet=ZDR)
    # Another provider's file counts too.
    offerings.rows[1]["facts"][0]["id"] = OFFERING.replace("/global/", "/eu/") + f"#{ZDR}"
    offerings.write()
    elsewhere = data.root / "offerings/other-cloud/example/model-1.yaml"
    elsewhere.parent.mkdir(parents=True)
    other = "other-cloud/example/model-1/global/standard"
    elsewhere.write_text(yaml.safe_dump([{
        "model": SUBJECT, "provider": "other-cloud", "region": "global", "tier": "standard",
        "facts": [{**offering_fact(other, ZDR, False), "id": f"{OFFERING}#{ZDR}"}]}],
        sort_keys=False))
    refused(data, "fact_id_reused", subject=OFFERING, facet=ZDR)


def test_an_offering_file_in_flow_style_is_refused(data, offerings):
    offerings.path.write_text(yaml.safe_dump(offerings.rows, default_flow_style=True,
                                             width=10**6))
    error = refused(data, "registry_lookup_failed", subject=OFFERING, facet=ZDR)
    assert "block style" in error.detail


def test_card_alias_and_flow_style_refusals_name_the_lookup(data):
    text = data.card.read_text()
    data.card.write_text(text.replace("display_name: Example Model 1",
                                      "display_name: &n Example Model 1\nalso: *n"))
    error = refused(data, "registry_lookup_failed")
    assert "aliases" in error.detail
    data.card.write_text(text)
    data.card.write_text("---\n" + _flow_fact(data.front()) + "---\n" + BODY)
    error = refused(data, "registry_lookup_failed")
    assert "block style" in error.detail


def _flow_fact(front):
    """The front matter with the commercial-use fact written in flow style."""
    facts = front["facts"]
    lines = [f"model_id: {front['model_id']}", f"display_name: {front['display_name']}",
             "facts:"]
    for fact in facts:
        dumped = yaml.safe_dump(fact, sort_keys=False, default_flow_style=fact["facet"] == FACET,
                                width=10**6).rstrip("\n").splitlines()
        lines.append("- " + dumped[0])
        lines.extend("  " + line for line in dumped[1:])
    return "\n".join(lines) + "\n"


def test_an_escaped_duplicate_id_in_another_offering_file_is_refused(data, offerings):
    # The duplicate's bytes differ from the id's (an escaped "/" in a double-quoted scalar);
    # its parsed value is the same id, so it is a reuse.
    other = "other-cloud/example/model-1/global/standard"
    elsewhere = data.root / "offerings/other-cloud/example/model-1.yaml"
    elsewhere.parent.mkdir(parents=True)
    text = yaml.safe_dump([{
        "model": SUBJECT, "provider": "other-cloud", "region": "global", "tier": "standard",
        "facts": [{**offering_fact(other, ZDR, False), "id": "PLACEHOLDER"}]}], sort_keys=False)
    escaped = '"' + f"{OFFERING}#{ZDR}".replace("/", "\\x2F", 1) + '"'
    elsewhere.write_text(text.replace("PLACEHOLDER", escaped))
    assert f"{OFFERING}#{ZDR}".encode() not in elsewhere.read_bytes()
    assert yaml.safe_load(elsewhere.read_text())[0]["facts"][0]["id"] == f"{OFFERING}#{ZDR}"
    error = refused(data, "fact_id_reused", subject=OFFERING, facet=ZDR)
    assert "hand route in rule 14" in error.detail


def test_an_unidentifiable_offering_fact_points_to_the_hand_route(data, offerings):
    del offerings.rows[0]["facts"][0]["id"]
    offerings.write()
    error = refused(data, "fact_id_missing", subject=OFFERING, facet=ZDR)
    assert "cannot be identified for a safe write" in error.detail
    assert "hand route in rule 14" in error.detail
