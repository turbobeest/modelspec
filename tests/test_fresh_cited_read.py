"""MODEL-586: file a card fact as a rule-14 citation of a fresh read of a cite-only page."""

import json
import socket
from datetime import UTC, datetime

import pytest
import yaml
from decision.cited_reader import sha256
from scripts import fresh_cited_read as tool

SUBJECT = "example/model-1"
FACET = "licence.commercial_use"
URL = "https://terms.cite.example/product-terms"
LOOP = "https://other.cite.example/moved"
KEEP = "https://keep.example/model-1"
NOW = datetime(2026, 12, 1, 15, 30, 45, 123456, tzinfo=UTC)
MARKER = "SECRET-PAGE-MARKER"
QUOTE = "You may use the Input and Output, provided your use complies with the Agreement."
PAGE = (f"<html><body><p>Section 1.</p><p>You may use the  Input and Output, provided your use "
        f"complies with the\nAgreement.</p><script>var x = 'Seats per user';</script>"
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
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(root))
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
             "sources": [ref("model-page")]},
            {"facet": FACET, "value": "permitted_with_conditions", "state": "known",
             "sources": [ref("model-page", "7"), ref("terms", "4")]},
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
        return [json.loads(x) for x in self.queue.read_text().splitlines()]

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
        assert MARKER not in text and "Input and Output" not in text
    return caught.value


def test_a_fresh_read_files_the_fact_cited_from_the_page_alone(data):
    before = data.card.read_text()
    old_queue = data.queue.read_bytes()
    planned = run(data)
    assert data.card.read_text() == before and data.queue.read_bytes() == old_queue
    tool.apply(planned)

    fact = data.fact()
    assert fact["value"] == "permitted_with_conditions" and fact["state"] == "known"
    (source,) = fact["sources"]
    assert source == {"source_id": "terms", "snapshot_ref": f"sha256:{sha256(PAGE)}",
                      "cited_regions": ["audit"], "retrieved_at": "2026-12-01T15:30:45Z"}
    assert fact["checked_sources"] == ["terms", "model-page"]
    assert set(fact) == {"facet", "value", "state", "sources", "checked_sources"}
    # Every other fact and the card body are kept byte for byte.
    others = [f for f in data.front()["facts"] if f["facet"] != FACET]
    assert others == [f for f in data.facts if f["facet"] != FACET]
    assert data.card.read_text().endswith("---\n" + BODY)

    raw = data.queue.read_bytes()
    assert raw.startswith(old_queue)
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
        assert b"Input and Output" not in blob, name
    assert not (data.root / "verification/log.jsonl").exists()


def test_an_absence_reading_files_with_no_quote(data):
    tool.apply(run(data, facet="licence.user_cap", quotes=[],
                   absent=["monthly active users", "per seat"]))
    fact = data.fact("licence.user_cap")
    assert fact["value"] == "unbounded" and [s["source_id"] for s in fact["sources"]] == ["terms"]
    assert fact["checked_sources"] == ["terms", "old-page"]


def test_script_text_is_not_page_text(data):
    """The visible text is what is read: a phrase only in a script does not count."""
    tool.apply(run(data, facet="licence.user_cap", quotes=[], absent=["seats per user"]))


def test_a_quote_not_on_the_page_files_nothing(data):
    error = refused(data, "quote_not_found", quotes=[QUOTE, "Fine-tuning is prohibited."])
    assert error.detail == "1 of 2 quotes are not on the page"


def test_an_absent_phrase_on_the_page_files_nothing(data):
    refused(data, "absent_phrase_found", facet="licence.user_cap", quotes=[],
            absent=["provided your use"])


def test_quotes_fold_case_whitespace_and_typographic_marks(data):
    run(data, quotes=["you may use the input and output, provided your use complies with "
                      "the agreement."])
    page = "<p>The “Service” — Model Studio’s terms.</p>".encode()
    run(data, quotes=['the "service" - model studio\'s terms.'], request=serve({URL: page}))


def test_nothing_to_check_is_refused_before_any_request(data):
    request = serve()
    refused(data, "nothing_to_check", quotes=[], request=request)
    refused(data, "nothing_to_check", quotes=["  "], request=request)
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
    tool.apply(run(data, request=serve({URL: (301, LOOP, b""), LOOP: PAGE})))
    (source,) = data.fact()["sources"]
    assert source["resolved_urls"] == [LOOP]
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


def test_only_card_facts(data):
    refused(data, "not_a_card_fact", subject="openai/openai/gpt-x/global/standard")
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


def test_the_command_writes_only_with_write_and_prints_no_page_text(data, capsys):
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET,
            "--source", "terms", "--quote", QUOTE]
    before = data.files()
    assert tool.main(argv, request=serve()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "cited" and out["written"] is None and out["quotes_found"] == 1
    assert out["snapshot_ref"] == f"sha256:{sha256(PAGE)}"
    assert data.files() == before

    assert tool.main([*argv, "--write"], request=serve()) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed)["written"] == "models/example/model-1.md"
    assert MARKER not in printed and "Input and Output" not in printed

    assert tool.main([*argv, "--quote", "not there"], request=serve()) == 1
    printed = capsys.readouterr().out
    assert json.loads(printed)["reason"] == "quote_not_found" and "not there" not in printed
