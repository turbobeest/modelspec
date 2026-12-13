"""Offline checks for the rolling evidence re-read (MODEL-534)."""

import gzip
import json
import socket
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from decision import verify as v
from decision.log_segments import read_log, read_log_bytes
from decision.model import SourceRef, TargetRef, VerificationActor

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "evidence_reread.py"
TODAY = date(2026, 11, 23)
COLLECTOR = VerificationActor(agent="fixture-collector", model_family="openai",
                              method="fixture-collect@1")
OLD = "https://boards.example.net/{}.json"
CITE_ONLY = "https://www.anthropic.com/board.json"
UNCLASSED = "https://unknown.example.org/board.json"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture
def reread():
    from scripts import evidence_reread

    return evidence_reread


def body(score):
    return json.dumps([{"model": "Acme One", "accuracy": str(score)}]).encode()


class Data:
    """A throwaway data checkout: registry, terms, queue and log."""

    def __init__(self, root: Path, monkeypatch):
        self.root = root
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(root))
        (root / "registry").mkdir(parents=True)
        self.sources = []
        self.terms = {"boards.example.net": "restricts", "unknown.example.org": "unclear",
                      "allowed.example.net": "permits"}
        self.queue = v.Queue(root / "verification")
        self.log = v.VerificationLog(root / "verification")
        self.n = 0

    def row(self, url, *, age=100, score=50.0, method="structured-row-match@1",
            outcome="verified", collector=COLLECTOR):
        self.n += 1
        source_id = f"src-{self.n}"
        self.sources.append(dict(
            id=source_id, url=url, fetch="conditional_http", normaliser="text-default",
            cited_regions=[dict(id="rows", locator=dict(kind="page", value=""))]))
        claim = v.Claim(
            target=TargetRef(kind="evidence", id=f"acme/one#bench#{self.n:012d}"),
            subject="acme/one", names=("Acme One",), field="bench", label="accuracy",
            value=score, unit="percent", collector=collector,
            sources=(SourceRef(source_id=source_id, snapshot_ref="sha256:" + "0" * 64,
                               cited_regions=["rows"]),))
        self.queue.file(claim, at=datetime(2026, 9, 1, tzinfo=UTC))
        actor = VerificationActor(agent="fixture-verifier", model_family="deterministic",
                                  method=method)
        done = TODAY - timedelta(days=age)
        self.log.append(v._verification(claim, actor, outcome, done))
        return claim

    def write(self):
        (self.root / "registry/sources.yaml").write_text(
            json.dumps(dict(schema_version=1, sources=self.sources)))
        (self.root / "registry/source-terms.json").write_text(json.dumps(self.terms))

    def lines(self):
        # The whole log: the frozen legacy file, then its monthly segments (MODEL-599).
        return [json.loads(x) for x in read_log(self.root / "verification/log.jsonl").splitlines()]


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Data(tmp_path / "data", monkeypatch)


def serve(pages):
    calls = []

    def request(url):
        calls.append(url)
        page = pages[url]
        return page if isinstance(page, tuple) else (200, None, page)
    request.calls = calls
    return request


def run(reread, data, tmp_path, pages, *, dry_run=False, **kwargs):
    data.write()
    kwargs.setdefault("pacer", reread.Pacer(0, sleep=lambda s: None))
    return reread.run(data.root, observed_at=TODAY, dry_run=dry_run,
                      store_root=tmp_path / "cache", request=serve(pages), **kwargs)


def test_window_is_oldest_first_within_the_cap_and_takes_page_groups_whole(reread, data):
    for i in range(3):
        data.row(OLD.format("old"), age=120)      # one page, three rows
    data.row(OLD.format("mid"), age=100)
    data.row(OLD.format("new"), age=80)
    data.write()
    from decision.sources import load_sources
    terms = reread.load_terms(data.root)
    sources = load_sources(data.root / "registry/sources.yaml")
    window = reread.select_window(data.root, sources, terms, TODAY, cap=4)
    assert [r.urls[0] for r in window.rows] == [OLD.format("old")] * 3 + [OLD.format("mid")]
    assert window.waiting == 1
    small = reread.select_window(data.root, sources, terms, TODAY, cap=2)
    assert [r.urls[0] for r in small.rows] == [OLD.format("mid"), OLD.format("new")]


def test_default_cap_is_set_in_code(reread):
    assert reread.WEEKLY_ROW_CAP == 400
    assert reread.HOST_DELAY_SECONDS >= 1


def test_rows_of_another_method_fresh_rows_and_unclassed_hosts_are_left_out(reread, data):
    data.row(OLD.format("a"), age=100)
    data.row(OLD.format("b"), age=100, method="table-header-match@1")
    data.row(OLD.format("c"), age=3)
    data.row(UNCLASSED, age=100)
    data.write()
    from decision.sources import load_sources
    window = reread.select_window(data.root, load_sources(data.root / "registry/sources.yaml"),
                                  reread.load_terms(data.root), TODAY)
    assert [r.urls[0] for r in window.rows] == [OLD.format("a")]
    assert window.other_method == 1 and window.too_fresh == 1
    assert dict(window.unclassed) == {"unknown.example.org": 1}


def test_a_matching_page_is_verified_logged_and_a_copy_is_kept(reread, data, tmp_path):
    data.row(OLD.format("a"), score=50.0)
    before = len(data.lines())
    report = run(reread, data, tmp_path, {OLD.format("a"): body(50.0)})
    assert report.counts["verified"] == 1 and not report.mismatches
    last = data.lines()[-1]
    assert len(data.lines()) == before + 1
    assert last["outcome"] == "verified" and last["date"] == "2026-11-23"
    assert last["method"] == "structured-row-match@1"
    copies = list((data.root / reread.COPIES_DIRECTORY).rglob("*.gz"))
    assert len(copies) == 1 and gzip.decompress(copies[0].read_bytes()) == body(50.0)
    assert report.bytes_retained > 0 and report.copies_retained == 1


def test_a_changed_page_is_a_mismatch_alert_and_no_card_changes(reread, data, tmp_path):
    data.row(OLD.format("a"), score=50.0)
    (data.root / "models").mkdir()
    card = data.root / "models/card.md"
    card.write_text("score: 50.0\n")
    report = run(reread, data, tmp_path, {OLD.format("a"): body(47.5)})
    assert report.counts["mismatch"] == 1 and len(report.mismatches) == 1
    assert data.lines()[-1]["outcome"] == "mismatch"
    assert card.read_text() == "score: 50.0\n"
    assert "no longer match" in reread.render(report)


def test_a_gone_page_is_unreachable_and_a_transient_failure_writes_nothing(reread, data, tmp_path):
    data.row(OLD.format("gone"), age=120)
    data.row(OLD.format("slow"), age=110)
    before = len(data.lines())
    report = run(reread, data, tmp_path, {OLD.format("gone"): (404, None, b""),
                                          OLD.format("slow"): (503, None, b"")})
    assert report.counts["unreachable"] == 1 and report.counts["deferred"] == 1
    assert len(data.lines()) == before + 1
    assert data.lines()[-1]["outcome"] == "unreachable"


def test_a_redirect_to_an_unclassed_host_is_never_requested(reread, data, tmp_path):
    data.row(OLD.format("a"))
    pages = {OLD.format("a"): (302, UNCLASSED, b"")}
    request_log = serve(pages)
    data.write()
    report = reread.run(data.root, observed_at=TODAY, dry_run=False, store_root=tmp_path / "c",
                        request=request_log, pacer=reread.Pacer(0, sleep=lambda s: None))
    assert request_log.calls == [OLD.format("a")]
    assert report.counts["deferred"] == 1 and report.blocked_hosts == {"unknown.example.org": 1}
    assert not list((data.root / reread.COPIES_DIRECTORY).rglob("*"))


def test_a_redirect_to_a_classed_host_is_followed_and_the_hop_is_kept(reread, data, tmp_path):
    data.row(OLD.format("a"), score=50.0)
    target = "https://allowed.example.net/moved.json"
    report = run(reread, data, tmp_path, {OLD.format("a"): (307, target, b""),
                                          target: body(50.0)})
    assert report.counts["verified"] == 1


def test_a_cite_only_host_is_cited_with_no_bytes_kept(reread, data, tmp_path):
    data.row(CITE_ONLY)
    data.write()
    report = run(reread, data, tmp_path, {CITE_ONLY: body(50.0)})
    assert report.counts["cited"] == 1 and report.counts["verified"] == 0
    assert not (data.root / reread.COPIES_DIRECTORY).exists()
    assert report.bytes_retained == 0
    cached = [p for p in (tmp_path / "cache").rglob("*") if p.is_file()
              and not p.name.endswith(".json")]
    assert not cached, "no page bytes of a cite-only host in the cache"
    events = [json.loads(x) for x in
              read_log(data.root / "verification/queue/events.jsonl").splitlines()]
    assert events[-1]["event"] == "checked" and events[-1]["outcome"] == "cited"
    assert events[-1]["at"].startswith("2026-11-23")


def test_a_dry_run_writes_nothing(reread, data, tmp_path):
    data.row(OLD.format("a"), score=50.0)
    data.write()
    log = read_log_bytes(data.root / "verification/log.jsonl")
    events = read_log_bytes(data.root / "verification/queue/events.jsonl")
    report = run(reread, data, tmp_path, {OLD.format("a"): body(50.0)}, dry_run=True)
    assert report.counts["verified"] == 1 and report.bytes_retained > 0
    assert read_log_bytes(data.root / "verification/log.jsonl") == log
    assert read_log_bytes(data.root / "verification/queue/events.jsonl") == events
    assert not (data.root / reread.COPIES_DIRECTORY).exists()


def test_the_run_stops_at_the_cap(reread, data, tmp_path):
    for i in range(5):
        data.row(OLD.format(f"p{i}"), age=100 + i)
    pages = {OLD.format(f"p{i}"): body(50.0) for i in range(5)}
    report = run(reread, data, tmp_path, pages, cap=3)
    assert report.selected == 3 and report.pages == 3 and report.waiting == 2


def test_requests_to_one_host_are_paced(reread):
    slept, now = [], [0.0]
    pacer = reread.Pacer(2.0, sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)),
                         clock=lambda: now[0])
    pacer.wait("a.example")
    pacer.wait("a.example")
    pacer.wait("b.example")
    assert slept == [2.0]


def test_the_re_read_uses_no_paid_client_and_no_model(reread):
    text = SCRIPT.read_text().lower().split('"""', 2)[2]
    for word in ("firecrawl", "anthropic", "openai", "ollama", "mistral", "claude_extractor",
                 "api_key", "llmextractor", "completion"):
        assert word not in text.replace("www.anthropic.com", ""), word
    assert reread.METHOD == "structured-row-match@1"
    extractors = [v.StructuredDataExtractor()]
    assert {e.actor.model_family for e in extractors} == {"deterministic"}


@pytest.mark.parametrize(("target", "kind"), [
    ("https://refused.example.net/x.json", "forbids"),
    ("https://www.anthropic.com/x.json", "cite-only"),
    ("https://held.example.net/x.json", "cite-only"),
])
def test_a_redirect_to_a_forbids_or_cite_only_host_is_never_requested(
        reread, data, tmp_path, target, kind):
    data.terms["refused.example.net"] = "forbids"
    data.terms["held.example.net"] = "cite-only"
    data.row(OLD.format("a"))
    pages = {OLD.format("a"): (302, target, b"")}
    request = serve(pages)
    data.write()
    assert reread.host_class(target, reread.load_terms(data.root)) == kind
    report = reread.run(data.root, observed_at=TODAY, dry_run=False, store_root=tmp_path / "c",
                        request=request, pacer=reread.Pacer(0, sleep=lambda s: None))
    assert request.calls == [OLD.format("a")]
    assert report.counts["deferred"] == 1 and not report.counts["unreachable"]
    assert report.blocked_hosts == {reread.host_of(target): 1}
    assert len(data.lines()) == 1
    assert not (data.root / reread.COPIES_DIRECTORY).exists()


def test_a_cite_only_origin_that_redirects_is_deferred_not_cited(reread, data, tmp_path):
    data.row(CITE_ONLY)
    data.terms["other.example.net"] = "forbids"
    data.write()
    events = read_log_bytes(data.root / "verification/queue/events.jsonl")
    request = serve({CITE_ONLY: (302, "https://other.example.net/x", b"")})
    report = reread.run(data.root, observed_at=TODAY, dry_run=False, store_root=tmp_path / "c",
                        request=request, pacer=reread.Pacer(0, sleep=lambda s: None))
    assert request.calls == [CITE_ONLY]
    assert report.counts["deferred"] == 1 and not report.counts["cited"]
    assert len(data.lines()) == 1
    assert read_log_bytes(data.root / "verification/queue/events.jsonl") == events


# --- watched facets: the lifecycle pages are read every week (MODEL-527) -----------------------

LIFECYCLE_PAGE = "https://www.anthropic.com/deprecations"


def lifecycle_card(data, url, *, card="acme/one", source_id="src-life"):
    """A card whose ``model.lifecycle`` fact cites ``url`` (registered as ``source_id``)."""
    data.sources.append(dict(id=source_id, url=url, fetch="http", normaliser="html-default",
                             cited_regions=[dict(id="page", locator=dict(kind="page", value=""))]))
    path = data.root / "models" / f"{card}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + json.dumps({"model_id": card, "facts": [{
        "facet": "model.lifecycle", "value": "active", "state": "known",
        "sources": [{"source_id": source_id, "snapshot_ref": "sha256:" + "0" * 64,
                     "cited_regions": ["page"]}]}]}) + "\n---\n")


def page(text, nonce="a"):
    return f"<html><script>var n='{nonce}'</script><p>{text}</p></html>".encode()


def test_the_lifecycle_facet_is_in_the_weekly_rotation(reread):
    assert "model.lifecycle" in reread.WATCHED_FACETS


def test_a_watched_page_is_baselined_then_current_then_changed(reread, data, tmp_path):
    lifecycle_card(data, LIFECYCLE_PAGE)
    first = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Active")})
    assert first.watched["baselined"] == 1 and first.watched_rereads == []
    state = json.loads((data.root / reread.WATCH_STATE).read_text())
    assert set(state[LIFECYCLE_PAGE]) == {"text_sha256", "checked", "source_ids"}
    assert "Acme" not in json.dumps(state), "only hashes are kept, never page text"
    churn = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Active", nonce="b")})
    assert churn.watched["current"] == 1 and churn.watched_rereads == [], "byte churn is no change"
    changed = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Retired")})
    assert changed.watched["changed"] == 1
    assert changed.watched_changed == ["src-life"]
    assert changed.watched_rereads == ["acme/one#model.lifecycle"]
    assert changed.to_dict()["watched_rereads_required"] == ["acme/one#model.lifecycle"]
    assert "acme/one#model.lifecycle" in reread.render(changed)
    again = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Retired")})
    assert again.watched["current"] == 1, "the new text is the next baseline"
    assert not (data.root / reread.COPIES_DIRECTORY).exists()
    cached = [p for p in (tmp_path / "cache").rglob("*") if p.is_file()]
    assert not cached, "a watched page keeps no bytes"


def test_a_watched_page_not_read_keeps_its_last_hash(reread, data, tmp_path):
    lifecycle_card(data, LIFECYCLE_PAGE)
    run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Active")})
    before = (data.root / reread.WATCH_STATE).read_text()
    down = run(reread, data, tmp_path, {LIFECYCLE_PAGE: (503, None, b"")})
    assert down.watched["deferred"] == 1
    assert (data.root / reread.WATCH_STATE).read_text() == before
    later = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("Acme One | Retired")})
    assert later.watched_rereads == ["acme/one#model.lifecycle"]


def test_a_dry_run_keeps_no_watch_state(reread, data, tmp_path):
    lifecycle_card(data, LIFECYCLE_PAGE)
    report = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("x")}, dry_run=True)
    assert report.watched["baselined"] == 1
    assert not (data.root / reread.WATCH_STATE).exists()


def test_a_watched_page_on_an_unclassed_host_or_redirecting_to_one_is_not_requested(
        reread, data, tmp_path):
    lifecycle_card(data, UNCLASSED.replace("board.json", "deprecations"), card="acme/two",
                   source_id="src-u")
    lifecycle_card(data, LIFECYCLE_PAGE)
    request = serve({LIFECYCLE_PAGE: (301, "https://nowhere.example.com/x", b"")})
    data.write()
    report = reread.run(data.root, observed_at=TODAY, dry_run=False, store_root=tmp_path / "c",
                        request=request, pacer=reread.Pacer(0, sleep=lambda s: None))
    assert request.calls == [LIFECYCLE_PAGE]
    assert report.watched["unclassed"] == 1 and report.watched["blocked"] == 1
    assert report.watched_rereads == []
    assert not (data.root / reread.WATCH_STATE).exists()


def test_facts_of_other_facets_are_not_watched(reread, data, tmp_path):
    lifecycle_card(data, LIFECYCLE_PAGE)
    path = data.root / "models/acme/one.md"
    path.write_text(path.read_text().replace("model.lifecycle", "model.class"))
    report = run(reread, data, tmp_path, {})
    assert sum(report.watched.values()) == 0


def multi_source_card(data, urls, *, card="acme/one"):
    """A card whose ``model.lifecycle`` fact cites every URL in ``urls``."""
    refs = []
    for i, url in enumerate(urls):
        source_id = f"src-life-{i}"
        region = dict(id="page", locator=dict(kind="page", value=""))
        data.sources.append(dict(id=source_id, url=url, fetch="http", normaliser="html-default",
                                 cited_regions=[region]))
        refs.append({"source_id": source_id, "snapshot_ref": "sha256:" + "0" * 64,
                     "cited_regions": ["page"]})
    path = data.root / "models" / f"{card}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + json.dumps({"model_id": card, "facts": [{
        "facet": "model.lifecycle", "value": "active", "state": "known", "sources": refs}]})
        + "\n---\n")


def test_a_run_with_no_watched_fact_reports_exactly_what_it_did_before_the_watch(
        reread, data, tmp_path, monkeypatch):
    data.row(OLD.format("a"), score=50.0)
    pages = {OLD.format("a"): body(50.0)}
    data.write()
    with_watch = run(reread, data, tmp_path / "one", pages, dry_run=True)
    monkeypatch.setattr(reread, "watched_page_rereads", lambda *a, **k: None)
    without = run(reread, data, tmp_path / "two", pages, dry_run=True)
    dump = lambda r: json.dumps(r.to_dict(), indent=2, sort_keys=True)  # noqa: E731
    assert dump(with_watch) == dump(without)
    assert reread.render(with_watch) == reread.render(without)
    assert "watched" not in dump(with_watch).lower()
    assert "watched" not in reread.render(with_watch).lower()


def test_a_watched_page_behind_a_followed_redirect_is_compared_by_its_cited_url(
        reread, data, tmp_path):
    moved = "https://boards.example.net/deprecations"
    lifecycle_card(data, LIFECYCLE_PAGE)
    first = run(reread, data, tmp_path, {LIFECYCLE_PAGE: (301, moved, b""),
                                         moved: page("Acme One | Active")})
    assert first.watched["baselined"] == 1 and first.watched["blocked"] == 0
    state = json.loads((data.root / reread.WATCH_STATE).read_text())
    assert list(state) == [LIFECYCLE_PAGE], "the state is keyed by the URL the fact cites"
    request = serve({LIFECYCLE_PAGE: (301, moved, b""), moved: page("Acme One | Retired")})
    data.write()
    changed = reread.run(data.root, observed_at=TODAY, dry_run=False, store_root=tmp_path / "c",
                         request=request, pacer=reread.Pacer(0, sleep=lambda s: None))
    assert request.calls == [LIFECYCLE_PAGE, moved]
    assert changed.watched["changed"] == 1
    assert changed.watched_rereads == ["acme/one#model.lifecycle"]
    assert not (data.root / reread.COPIES_DIRECTORY).exists()


def test_a_watched_fact_citing_several_pages_is_listed_once_with_only_the_changed_page(
        reread, data, tmp_path):
    other = "https://boards.example.net/models"
    multi_source_card(data, [LIFECYCLE_PAGE, other])
    first = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("A | Active"), other: page("B")})
    assert first.watched["baselined"] == 2 and first.watched_facts_checked == 1
    both = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("A | Retired"), other: page("B 2")})
    assert both.watched["changed"] == 2
    assert both.watched_changed == ["src-life-0", "src-life-1"]
    assert both.watched_rereads == ["acme/one#model.lifecycle"], "one fact, listed once"
    one = run(reread, data, tmp_path, {LIFECYCLE_PAGE: page("A | Retired"), other: page("B 3")})
    assert one.watched["current"] == 1 and one.watched["changed"] == 1
    assert one.watched_changed == ["src-life-1"]
    assert one.watched_rereads == ["acme/one#model.lifecycle"]


def test_each_source_read_records_where_its_fetch_ended(reread, data, tmp_path):
    """MODEL-525: a source whose fetch now ends on another host than recorded is listed in
    the report and its markdown; a dry run leaves the record, a real run moves it."""
    data.row(OLD.format("a"), score=50.0)
    moved = "https://allowed.example.net/moved.json"
    pages = {OLD.format("a"): (307, moved, b""), moved: body(50.0)}
    path = data.root / reread.FINAL_HOSTS
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"src-1": {
        "final_url": OLD.format("a"), "final_host": "boards.example.net",
        "first_seen": "2026-11-01", "last_seen": "2026-11-01"}}))
    before = path.read_text()
    change = [{"source": "src-1", "status": "final_host_changed",
               "old_host": "boards.example.net", "new_host": "allowed.example.net"}]
    dry = run(reread, data, tmp_path / "one", pages, dry_run=True)
    assert dry.to_dict()["final_host_changed"] == change
    assert "### Final host changed" in reread.render(dry)
    assert path.read_text() == before
    real = run(reread, data, tmp_path / "two", pages)
    assert real.final_host_changed == change
    assert json.loads(path.read_text())["src-1"]["final_url"] == moved


def test_a_proof_retained_fact_on_a_retaining_host_is_requested_for_a_reread(reread, data):
    """MODEL-646: a fact proved from a page whose host lets us keep copies
    (``proof-retained@1``) is re-read on the retaining path, like a retained agreement; a
    cite-only rule's block on that host is still not requested."""
    from decision.cited_change import RULE
    from decision.cited_reader import text_sha256
    from decision.proof_record import PROOF_RETAINED_RULE

    url = "https://allowed.example.net/widget-7b"
    old = b"<html><body><p>Widget 7B: 128K tokens of context.</p></body></html>"
    new = b"<html><body><p>Widget 7B: 128K tokens of context. Updated.</p></body></html>"

    def sweep(rule):
        fact = {"facet": "model.context_window", "value": 128000, "state": "known",
                "sources": [{"source_id": "src-w", "snapshot_ref": "sha256:" + "0" * 64,
                             "cited_regions": ["page"]}],
                "derivation": {"cited_change": {"rule": rule, "url": url, "read_date": "2026-11-01",
                                                "text_sha256": text_sha256(old)}}}
        front = {"model_id": "acme/widget-7b", "display_name": "Widget 7B", "facts": [fact]}
        card = data.root / "models/acme/widget-7b.md"
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(f"---\n{json.dumps(front)}\n---\nbody\n")
        report = reread.Report("x", True)
        request = serve({url: new})
        reread.cited_change_rereads(data.root, data.terms, report, request=request,
                                    pacer=reread.Pacer(0, sleep=lambda s: None),
                                    observed_at=TODAY)
        return report, request

    report, request = sweep(PROOF_RETAINED_RULE)
    assert report.cited_change_rereads == ["acme/widget-7b#model.context_window"]
    assert report.counts["cited_change_skipped"] == 0 and request.calls == [url]
    report, request = sweep(RULE)
    assert report.cited_change_rereads == [] and request.calls == []
    assert report.counts["cited_change_skipped"] == 1
