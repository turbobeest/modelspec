"""The release-signal Finder and gate (MODEL-698). Hermetic: a fake Firecrawl, no network.

The Finder reads plain HTTP first and falls back to Firecrawl only for a failed or JavaScript-shell
page on an allowed, terms-classed host, under a budget whose cap is 0 unless a run gives one. It
refuses excluded publishers (S1) and X (A6) before any fetch, and keeps no bytes from a cite-only
host (S7). The gate admits a lab's day-0 benchmark claim only as a provisional
`provider_self_report` row that `schema.card.ModelCard` accepts.
"""

from __future__ import annotations

import json
import socket
from datetime import date
from pathlib import Path

import httpx
import pytest
import yaml

from decision.cited_change import MIN_SILENT_TEXT
from decision.excluded import REMOVED_HOSTS
from decision.retention import cite_only_hosts
from decision.sources import CopyStore
from release_signals.contract import ReleaseSignal
from release_signals.pipeline import (
    DAY0_LIMITATION,
    FIRECRAWL_RUN_CEILING,
    JS_SHELL_MIN_TEXT,
    Day0Claim,
    FetchResult,
    Finder,
    FirecrawlBudget,
    admit_day0_scores,
    clear_catalogue_cache,
    day0_scores,
    draft_signal,
    looks_like_shell,
    page_lines,
)
from schema.card import ModelCard
from scripts import process_release_signals as processor

FIXTURES = Path(__file__).parent / "fixtures" / "release_signals"
PAGE = "https://acme.example/models"
NEWS = "https://acme.example/news/orbit-2"
KEY = "fc-test-key-never-real"
PROSE = " ".join(["Acme announces Orbit 2, its newest model, for long technical work."] * 8)
FULL = f"<html><body><h1>Orbit 2</h1><p>{PROSE}</p></body></html>".encode()
SHELL = b'<html><body><div id="root"></div><script>render()</script></body></html>'


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> None:
    """No socket opens in this file: every read is a fake."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test in this file tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setenv("FIRECRAWL_API_KEY", KEY)
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    clear_catalogue_cache()
    cite_only_hosts.cache_clear()
    yield
    cite_only_hosts.cache_clear()


def _register(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, classes: dict[str, str]) -> None:
    """A private terms register that classes these hosts (S8)."""
    data = tmp_path / "data" / "registry"
    data.mkdir(parents=True)
    (data / "source-terms.json").write_text(json.dumps(classes), encoding="utf-8")
    (data / "sources.yaml").write_text('{"schema_version": 1, "sources": []}', encoding="utf-8")
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(tmp_path / "data"))
    cite_only_hosts.cache_clear()


class FakeFirecrawl:
    """The two Firecrawl routes the fetcher calls: the team balance, then one scrape."""

    def __init__(self, pages: dict[str, bytes], *, balance: int = 1000,
                 final: dict[str, str] | None = None,
                 chain: dict[str, list[str]] | None = None) -> None:
        self.pages = pages
        self.balance = balance
        self.final = final or {}
        self.chain = chain or {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        if request.method == "GET":
            self.calls.append(("balance", ""))
            return httpx.Response(200, json={
                "success": True, "data": {"remainingCredits": self.balance}})
        url = json.loads(request.content)["url"]
        self.calls.append(("scrape", url))
        metadata = {"statusCode": 200, "sourceURL": url, "url": self.final.get(url, url)}
        if url in self.chain:
            *middle, last = self.chain[url]
            metadata.update(url=last, resolved_urls=middle, final_url=last)
        return httpx.Response(200, json={"success": True, "data": {
            "rawHtml": self.pages[url].decode(), "metadata": metadata,
        }})

    @property
    def scrapes(self) -> list[str]:
        return [url for kind, url in self.calls if kind == "scrape"]


def _budget(cap: int, fake: FakeFirecrawl) -> FirecrawlBudget:
    return FirecrawlBudget(cap, transport=httpx.MockTransport(fake))


class Plain:
    """A plain HTTP reader serving fixed replies, recording every URL it is asked for."""

    def __init__(self, replies: dict[str, FetchResult | Exception]) -> None:
        self.replies = replies
        self.asked: list[str] = []

    def __call__(self, url: str) -> FetchResult:
        self.asked.append(url)
        reply = self.replies[url]
        if isinstance(reply, Exception):
            raise reply
        return reply


def _html(url: str, body: bytes) -> FetchResult:
    return FetchResult(url, body, "text/html; charset=utf-8")


# ── plain HTTP first ────────────────────────────────────────────────────────

def test_a_readable_page_is_read_once_over_plain_http_and_never_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    plain = Plain({PAGE: _html(PAGE, FULL)})
    finder = Finder(plain, _budget(3, fake))

    page = finder(PAGE)

    assert page.body == FULL
    assert plain.asked == [PAGE]
    assert fake.calls == []
    assert finder.budget.spent == 0
    assert finder.rendered == []


def test_json_is_never_a_shell_and_an_api_is_never_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    api = "https://acme.example/api/models.json"
    fake = FakeFirecrawl({})
    finder = Finder(Plain({api: httpx.ConnectError("down")}), _budget(3, fake))

    assert not looks_like_shell(FetchResult(api, b"{}", "application/json"))
    with pytest.raises(httpx.ConnectError):
        finder(api)
    assert fake.calls == []


def test_the_shell_floor_is_the_one_a_cited_read_uses() -> None:
    assert JS_SHELL_MIN_TEXT == MIN_SILENT_TEXT
    assert looks_like_shell(_html(PAGE, SHELL))
    assert not looks_like_shell(_html(PAGE, FULL))


# ── the Firecrawl fallback under the budget ─────────────────────────────────

@pytest.mark.parametrize("plain_reply", [
    pytest.param(_html(PAGE, SHELL), id="javascript-shell"),
    pytest.param(httpx.ConnectError("refused"), id="connection-failed"),
    pytest.param(httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", PAGE), response=httpx.Response(403)), id="http-403"),
])
def test_a_failed_or_shell_page_is_rendered_under_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain_reply,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    plain = Plain({PAGE: plain_reply})
    finder = Finder(plain, _budget(2, fake))

    page = finder(PAGE)

    assert plain.asked == [PAGE], "plain HTTP is always tried first"
    assert page.body == FULL
    assert page.url == PAGE
    assert fake.calls == [("balance", ""), ("scrape", PAGE)]
    assert finder.budget.spent == 1
    assert finder.rendered == [PAGE]
    assert finder.budget.stop_reason is None


@pytest.mark.parametrize("failure", [
    pytest.param(httpx.HTTPStatusError(
        "404", request=httpx.Request("GET", PAGE), response=httpx.Response(404)), id="http-404"),
    pytest.param(httpx.HTTPStatusError(
        "503", request=httpx.Request("GET", PAGE), response=httpx.Response(503)), id="http-503"),
    pytest.param(KeyError(PAGE), id="not-an-http-failure"),
])
def test_a_page_that_answered_is_never_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    finder = Finder(Plain({PAGE: failure}), _budget(5, fake))

    with pytest.raises(type(failure)):
        finder(PAGE)
    assert fake.calls == []
    assert finder.budget.spent == 0


def test_a_rendered_page_is_paid_for_once_in_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    plain = Plain({PAGE: _html(PAGE, SHELL)})
    finder = Finder(plain, _budget(5, fake))

    assert finder(PAGE).body == finder(PAGE).body == FULL
    assert plain.asked == [PAGE]
    assert fake.scrapes == [PAGE]
    assert finder.budget.spent == 1


def test_the_default_cap_is_zero_and_never_calls_firecrawl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    shell = Finder(Plain({PAGE: _html(PAGE, SHELL)}),
                   FirecrawlBudget(transport=httpx.MockTransport(fake)))
    failing = Finder(Plain({PAGE: httpx.ConnectError("refused")}),
                     FirecrawlBudget(transport=httpx.MockTransport(fake)))

    assert shell(PAGE).body == SHELL, "with no budget the plain page stands"
    with pytest.raises(httpx.ConnectError):
        failing(PAGE)
    assert fake.calls == []
    assert FirecrawlBudget().cap == 0
    assert shell.budget.stop_reason == "Firecrawl cap is 0"
    assert Finder(Plain({})).budget.cap == 0


def test_an_exhausted_budget_stops_cleanly_and_the_plain_outcome_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL, NEWS: FULL})
    other = "https://acme.example/blog"
    plain = Plain({PAGE: _html(PAGE, SHELL), NEWS: _html(NEWS, SHELL),
                   other: httpx.ConnectError("refused")})
    finder = Finder(plain, _budget(1, fake))

    first = finder(PAGE)
    second = finder(NEWS)
    with pytest.raises(httpx.ConnectError):
        finder(other)

    assert first.body == FULL
    assert second.body == SHELL
    assert fake.scrapes == [PAGE]
    assert finder.budget.spent == 1
    assert finder.budget.stop_reason == "Firecrawl credit cap reached"
    with pytest.raises(RuntimeError, match="cap exceeded"):
        finder.budget.charge(1)


def test_a_low_team_balance_stops_before_any_scrape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL, NEWS: FULL}, balance=99)
    finder = Finder(Plain({PAGE: _html(PAGE, SHELL), NEWS: _html(NEWS, SHELL)}),
                    _budget(5, fake))

    assert finder(PAGE).body == SHELL
    assert finder(NEWS).body == SHELL
    assert fake.calls == [("balance", "")], "one balance read, then the budget stays stopped"
    assert finder.budget.spent == 0
    assert "below minimum" in finder.budget.stop_reason


def test_no_key_never_reaches_firecrawl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    fake = FakeFirecrawl({PAGE: FULL})
    finder = Finder(Plain({PAGE: _html(PAGE, SHELL)}), _budget(5, fake))

    assert finder(PAGE).body == SHELL
    assert fake.calls == []
    assert finder.budget.spent == 0
    assert finder.budget.stop_reason == "FIRECRAWL_API_KEY is not configured"


def test_the_run_cap_is_bounded() -> None:
    for cap in (-1, FIRECRAWL_RUN_CEILING + 1, True, 1.0):
        with pytest.raises(ValueError):
            FirecrawlBudget(cap)


@pytest.mark.parametrize("register", [
    pytest.param(None, id="no-data-dir"),
    pytest.param({"other.example": "permits"}, id="host-not-classed"),
    pytest.param("unreadable", id="register-unreadable"),
])
def test_a_host_the_terms_register_does_not_class_is_never_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register,
) -> None:
    if register == "unreadable":
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(tmp_path / "nowhere"))
    elif register is not None:
        _register(tmp_path, monkeypatch, register)
    fake = FakeFirecrawl({PAGE: FULL})
    finder = Finder(Plain({PAGE: _html(PAGE, SHELL)}), _budget(5, fake))

    assert finder(PAGE).body == SHELL
    assert fake.calls == []
    assert finder.budget.spent == 0


# ── S1 and A6: refused before any fetch ─────────────────────────────────────

FORBIDDEN = [
    *(f"https://{host}/models/orbit-2" for host in REMOVED_HOSTS),
    *(f"https://www.{host}/models/orbit-2" for host in REMOVED_HOSTS),
    "https://x.com/acme/status/1900000000000000001",
    "https://twitter.com/acme/status/1900000000000000001",
    "https://t.co/abcdef",
]


@pytest.mark.parametrize("url", FORBIDDEN)
def test_an_excluded_publisher_or_x_is_refused_before_any_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({})
    plain = Plain({})
    finder = Finder(plain, _budget(5, fake))

    with pytest.raises(ValueError):
        finder(url)
    assert plain.asked == []
    assert fake.calls == []
    assert finder.pages == {}


@pytest.mark.parametrize("final", FORBIDDEN)
def test_a_plain_redirect_off_the_allowed_sources_is_neither_kept_nor_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final: str,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL})
    finder = Finder(Plain({PAGE: _html(final, SHELL)}), _budget(5, fake))

    page = finder(PAGE)

    assert page.url == final, "the caller refuses the final URL, as it always has"
    assert finder.pages == {}
    assert fake.calls == []


@pytest.mark.parametrize("final", FORBIDDEN)
def test_a_rendered_page_that_lands_off_the_allowed_sources_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, final: str,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: FULL}, final={PAGE: final})
    finder = Finder(Plain({PAGE: _html(PAGE, SHELL)}), _budget(5, fake))

    with pytest.raises(ValueError):
        finder(PAGE)
    assert finder.pages == {}
    assert finder.rendered == []


# ── S7: a cite-only host keeps a citation, never bytes ──────────────────────

def _cache_bytes(root: Path) -> bytes:
    return b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())


@pytest.mark.parametrize("rendered", [False, True])
def test_a_cite_only_page_keeps_a_citation_and_no_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rendered: bool,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "cite-only"})
    marker = b"ORBIT-TWO-PAGE-TEXT-THAT-MUST-NOT-BE-KEPT"
    body = FULL.replace(b"<h1>Orbit 2</h1>", b"<h1>Orbit 2</h1><p>" + marker + b"</p>")
    fake = FakeFirecrawl({PAGE: body})
    store = CopyStore(tmp_path / "copies")
    plain = Plain({PAGE: _html(PAGE, SHELL if rendered else body)})
    finder = Finder(plain, _budget(2, fake), store=store, read_date=date(2026, 12, 13))

    page = finder(PAGE)

    assert page.body == body
    assert finder.rendered == ([PAGE] if rendered else [])
    ref = finder.retained[PAGE]
    assert not store.path(ref).exists()
    assert marker not in _cache_bytes(tmp_path / "copies")
    assert b"Acme announces Orbit 2" not in _cache_bytes(tmp_path / "copies")


def test_a_permitted_page_is_kept_as_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    store = CopyStore(tmp_path / "copies")
    finder = Finder(Plain({PAGE: _html(PAGE, FULL)}), store=store,
                    read_date=date(2026, 12, 13))

    finder(PAGE)

    assert store.path(finder.retained[PAGE]).read_bytes() == FULL


def test_a_publicly_listed_cite_only_host_keeps_no_bytes_without_a_register(
    tmp_path: Path,
) -> None:
    url = "https://www.anthropic.com/news/orbit"
    store = CopyStore(tmp_path / "copies")
    finder = Finder(Plain({url: _html(url, FULL)}), store=store, read_date=date(2026, 12, 13))

    finder(url)

    assert not store.path(finder.retained[url]).exists()
    assert b"Acme announces Orbit 2" not in _cache_bytes(tmp_path / "copies")


# ── S7 and S8 on every hop of a redirect chain ──────────────────────────────

MIDDLE = "https://mirror.example/orbit-2"
FINAL = "https://acme.example/news/orbit-2"


def _three_hops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, middle_class: str | None,
                ) -> tuple[Finder, FakeFirecrawl, CopyStore]:
    classes = {"acme.example": "permits"}
    if middle_class is not None:
        classes["mirror.example"] = middle_class
    _register(tmp_path, monkeypatch, classes)
    fake = FakeFirecrawl({PAGE: FULL}, chain={PAGE: [MIDDLE, FINAL]})
    store = CopyStore(tmp_path / "copies")
    finder = Finder(Plain({PAGE: _html(PAGE, SHELL)}), _budget(3, fake), store=store,
                    read_date=date(2026, 12, 13))
    return finder, fake, store


def test_a_cite_only_middle_hop_keeps_no_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    finder, fake, store = _three_hops(tmp_path, monkeypatch, "cite-only")

    page = finder(PAGE)

    assert page.body == FULL
    assert page.url == FINAL
    assert page.resolved_urls == (PAGE, MIDDLE, FINAL)
    assert finder.rendered == [PAGE]
    assert not store.path(finder.retained[PAGE]).exists()
    assert b"Acme announces Orbit 2" not in _cache_bytes(tmp_path / "copies")


def test_the_same_chain_through_a_permitted_middle_hop_keeps_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    finder, _fake, store = _three_hops(tmp_path, monkeypatch, "permits")

    finder(PAGE)

    assert store.path(finder.retained[PAGE]).read_bytes() == FULL


def test_an_unclassed_middle_hop_refuses_the_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    finder, fake, store = _three_hops(tmp_path, monkeypatch, None)

    page = finder(PAGE)

    assert page.body == SHELL, "the rendered page is not used; the plain read stands"
    assert fake.scrapes == [PAGE]
    assert finder.budget.spent == 1, "the credit was reserved before the chain was known"
    assert finder.rendered == []
    assert FULL not in _cache_bytes(tmp_path / "copies")


def test_a_plain_redirect_chain_reaches_the_store_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(tmp_path, monkeypatch, {"acme.example": "permits", "mirror.example": "cite-only"})
    store = CopyStore(tmp_path / "copies")
    moved = FetchResult(FINAL, FULL, "text/html", resolved_urls=(PAGE, MIDDLE, FINAL))
    finder = Finder(Plain({PAGE: moved}), store=store, read_date=date(2026, 12, 13))

    finder(PAGE)

    assert not store.path(finder.retained[PAGE]).exists()
    assert FULL not in _cache_bytes(tmp_path / "copies")


def test_the_processor_read_carries_every_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    hops = [httpx.Response(302, request=httpx.Request("GET", url)) for url in (PAGE, MIDDLE)]
    final = httpx.Response(200, content=FULL, headers={"content-type": "text/html"},
                           request=httpx.Request("GET", FINAL))
    final.history = hops
    monkeypatch.setattr(processor, "get_source_response", lambda *_a, **_k: final)

    page = processor._fetch(PAGE)

    assert (page.url, page.resolved_urls) == (FINAL, (PAGE, MIDDLE, FINAL))


# ── the day-0 gate ──────────────────────────────────────────────────────────

ANNOUNCEMENT = (
    "<html><body><h1>Introducing Orbit 2</h1>"
    f"<p>{PROSE}</p>"
    "<table><tr><th>Benchmark</th><th>Orbit 2</th></tr>"
    "<tr><td>GPQA Diamond</td><td>84.2%</td></tr>"
    "<tr><td>SWE-bench Verified</td><td>71.5</td></tr></table>"
    "</body></html>"
).encode()
LAB = frozenset({"acme.example"})
READ = date(2026, 12, 13)


def _claim(**changes) -> Day0Claim:
    row = {"benchmark_id": "gpqa_diamond", "score": 84.2, "unit": "percent",
           "source_url": NEWS, "published": "2026-12-12"}
    row.update(changes)
    return Day0Claim(**row)


def _pages(body: bytes = ANNOUNCEMENT) -> dict[str, FetchResult]:
    return {NEWS: _html(NEWS, body)}


def test_a_lab_day0_score_is_a_provisional_provider_self_report() -> None:
    admitted = admit_day0_scores(
        [_claim(), _claim(benchmark_id="swe_bench_verified", score=71.5)],
        model_id="acme/orbit-2", pages=_pages(), lab_hosts=LAB, read_date=READ,
    )

    assert admitted.refused == ()
    assert [row.benchmark_id for row in admitted.rows] == ["gpqa_diamond", "swe_bench_verified"]
    for row in admitted.rows:
        assert row.source_kind == "provider_self_report"
        assert row.date_type == "published"
        assert row.evidence_date == "2026-12-12"
        assert row.verified_at == "2026-12-13"
        assert row.limitations == DAY0_LIMITATION
        assert "provisional" in row.limitations
        assert row.source_url == NEWS


REFUSALS = {
    "x post": (_claim(source_url="https://x.com/acme/status/1900000000000000001"),
               "the source is X or an excluded publisher"),
    "excluded publisher": (_claim(source_url=f"https://{REMOVED_HOSTS[0]}/orbit-2"),
                           "the source is X or an excluded publisher"),
    "third-party page": (_claim(source_url="https://news.example/orbit-2-scores"),
                         "the source is not the lab's own page"),
    "not read this run": (_claim(source_url="https://acme.example/blog/other"),
                          "the source was not read this run"),
    "score not on page": (_claim(score=91.0), "the page does not state this score"),
    "benchmark not on page": (_claim(benchmark_id="mmlu_pro"),
                              "the page does not state this score"),
    "excluded benchmark": (_claim(benchmark_id="aa_index"), "an excluded benchmark"),
    "published after the read": (_claim(published="2026-12-14"), "ValueError"),
    "bad date": (_claim(published="yesterday"), "ValueError"),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_the_gate_refuses_a_claim_it_cannot_check(case: str) -> None:
    claim, reason = REFUSALS[case]

    admitted = admit_day0_scores([claim], model_id="acme/orbit-2", pages=_pages(),
                                 lab_hosts=LAB, read_date=READ)

    assert admitted.rows == ()
    assert admitted.refused == (f"{claim.benchmark_id}: {reason}",)


def test_a_claim_counted_twice_is_admitted_once() -> None:
    admitted = admit_day0_scores([_claim(), _claim()], model_id="acme/orbit-2",
                                 pages=_pages(), lab_hosts=LAB, read_date=READ)

    assert len(admitted.rows) == 1
    assert admitted.refused == ("gpqa_diamond: claimed twice",)


def test_a_page_that_moved_off_the_lab_host_is_refused() -> None:
    pages = {NEWS: _html("https://mirror.example/orbit-2", ANNOUNCEMENT)}

    admitted = admit_day0_scores([_claim()], model_id="acme/orbit-2", pages=pages,
                                 lab_hosts=LAB, read_date=READ)

    assert admitted.refused == ("gpqa_diamond: the source moved off the lab's own host",)


def _text(body: str) -> dict[str, FetchResult]:
    return {NEWS: FetchResult(NEWS, body.encode(), "text/plain")}


def _admit(claims, pages) -> tuple[list[str], tuple[str, ...]]:
    admitted = admit_day0_scores(claims, model_id="acme/orbit-2", pages=pages,
                                 lab_hosts=LAB, read_date=READ)
    return [f"{row.benchmark_id}={row.score}" for row in admitted.rows], admitted.refused


@pytest.mark.parametrize("pages", [
    pytest.param(_text("GPQA 10.0\nSWE-bench 71.5"), id="text-lines"),
    pytest.param({NEWS: _html(NEWS, b"<p>GPQA 10.0</p><p>SWE-bench 71.5</p>")}, id="paragraphs"),
    pytest.param({NEWS: _html(NEWS, b"<table><tr><td>GPQA</td><td>10.0</td></tr>"
                              b"<tr><td>SWE-bench</td><td>71.5</td></tr></table>")}, id="rows"),
    pytest.param({NEWS: _html(NEWS, b"<ul><li>GPQA <b>10.0</b></li>"
                              b"<li>SWE-bench <b>71.5</b></li></ul>")}, id="list"),
    pytest.param(_text("GPQA 10.0. SWE-bench 71.5."), id="sentences"),
])
def test_a_score_belongs_only_to_the_benchmark_beside_it(pages) -> None:
    admitted, refused = _admit(
        [_claim(benchmark_id="gpqa", score=71.5), _claim(benchmark_id="gpqa", score=10.0),
         _claim(benchmark_id="swe_bench", score=71.5)], pages)

    assert admitted == ["gpqa=10.0", "swe_bench=71.5"]
    assert refused == ("gpqa: the page does not state this score",)


def test_a_score_in_an_adjacent_cell_counts_and_a_competitor_column_does_not() -> None:
    table = (b"<table><tr><th>Benchmark</th><th>Orbit 2</th><th>Rival 5</th></tr>"
             b"<tr><td><div>GPQA Diamond</div></td><td><span>84.2</span></td>"
             b"<td>80.1</td></tr></table>")

    admitted, refused = _admit([_claim(), _claim(score=80.1)], {NEWS: _html(NEWS, table)})

    assert admitted == ["gpqa_diamond=84.2"]
    assert refused == ("gpqa_diamond: the page does not state this score",)


def test_a_number_beyond_the_window_does_not_count() -> None:
    line = "GPQA Diamond " + "x" * 81 + " 84.2"

    assert day0_scores(page_lines(_text(line)[NEWS]), "gpqa_diamond") == set()
    assert day0_scores(page_lines(_text(line.replace("x" * 81, "x" * 70))[NEWS]),
                       "gpqa_diamond") == {84.2}


def test_shot_counts_pass_at_k_and_the_model_name_are_not_scores() -> None:
    lines = page_lines(_text("Orbit 2 on GPQA Diamond (0-shot, pass@1): 84.2%")[NEWS])

    assert day0_scores(lines, "gpqa_diamond", "acme/orbit-2") == {84.2}


def test_a_benchmark_given_two_scores_is_refused() -> None:
    page = _text("GPQA Diamond 84.2\nOrbit 1 reached 80.0 on GPQA Diamond")

    admitted, refused = _admit([_claim()], page)

    assert admitted == []
    assert refused == ("gpqa_diamond: the page gives this benchmark more than one score",)


def test_the_benchmark_name_must_be_one_mention_not_scattered_words() -> None:
    page = _text("GPQA results below.\nDiamond tier pricing: 84.2")

    assert _admit([_claim()], page) == (
        [], ("gpqa_diamond: the page does not state this score",))


# ── end to end through draft_signal and ModelCard ───────────────────────────

def _world(tmp_path: Path, primary_body: bytes) -> tuple[Plain, str]:
    card = tmp_path / "models" / "acme" / "orbit-1.md"
    card.parent.mkdir(parents=True)
    card.write_text("---\nmodel_id: acme/orbit-1\ndisplay_name: Orbit 1\nprovider: acme\n"
                    "provider_display: Acme\nversion: orbit-1\n---\n", encoding="utf-8")
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry" / "release-watch.yaml").write_text(yaml.safe_dump({"sources": [
        {"id": "acme-news", "kind": "page", "provider": "acme", "url": "https://acme.example/"},
    ]}), encoding="utf-8")
    models_dev = "https://models.dev/api.json"
    plain = Plain({
        models_dev: FetchResult(models_dev, (FIXTURES / "models-dev-production.json")
                                .read_bytes(), "application/json"),
        PAGE: _html(PAGE, primary_body),
        NEWS: _html(NEWS, ANNOUNCEMENT),
    })
    return plain, models_dev


def _signal() -> ReleaseSignal:
    return ReleaseSignal.parse({
        "model_name": "Orbit 2", "provider": "Acme",
        "first_seen_url": "https://x.com/acme/status/1900000000000000001",
        "timestamp": "2026-09-26T13:14:15Z", "confidence": 0.97,
        "signal_id": "grok-20260926-1900000000000000001",
    })


def test_a_drafted_card_carries_admitted_day0_rows_and_passes_model_card(
    tmp_path: Path,
) -> None:
    plain, models_dev = _world(tmp_path, (FIXTURES / "acme-orbit.html").read_bytes())
    third_party = "https://news.example/orbit-2-scores"

    result = draft_signal(
        _signal(), root=tmp_path, fetch=plain, read_date=date(2026, 12, 13),
        models_dev_url=models_dev,
        day0_claims=[
            _claim(),
            _claim(benchmark_id="mmlu_pro", score=80.0),
            _claim(benchmark_id="swe_bench_verified", score=71.5, source_url=third_party),
        ],
    )

    assert result.card_path is not None
    assert NEWS in plain.asked, "the gate checks the lab's page, read through the Finder"
    assert third_party not in plain.asked, "a page off the lab's host is never fetched"
    card = ModelCard.from_yaml_file(result.card_path)
    rows = card.benchmarks.evidence
    assert [(row.benchmark_id, row.source_kind, row.date_type) for row in rows] == [
        ("gpqa_diamond", "provider_self_report", "published")]
    assert rows[0].limitations == DAY0_LIMITATION
    assert card.benchmarks.scores == {}
    assert result.day0_admitted == 1
    assert result.day0_refused == (
        "mmlu_pro: the page does not state this score",
        "swe_bench_verified: the source is not the lab's own page",
    )
    text = result.card_path.read_text(encoding="utf-8")
    assert "x.com" not in text
    assert "Acme announces Orbit 2" not in text, "no page text reaches the card"


def test_a_shell_primary_page_is_drafted_from_its_rendered_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = (FIXTURES / "acme-orbit.html").read_bytes().replace(
        b"<h1>Orbit 2</h1>", b"<h1>Orbit 2</h1><p>" + PROSE.encode() + b"</p>")
    plain, models_dev = _world(tmp_path, SHELL)
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})
    fake = FakeFirecrawl({PAGE: rendered})

    result = draft_signal(
        _signal(), root=tmp_path, fetch=plain, read_date=date(2026, 12, 13),
        models_dev_url=models_dev, firecrawl_budget=_budget(2, fake),
    )

    assert result.resolution.status == "new"
    assert result.card_path is not None
    assert plain.asked[:2] == [models_dev, PAGE], "plain HTTP first, for every page"
    assert fake.scrapes == [PAGE]
    assert result.rendered_urls == (PAGE,)
    assert result.firecrawl_credits == 1
    assert result.firecrawl_stop == ""
    ModelCard.from_yaml_file(result.card_path)


def test_with_the_default_budget_a_draft_spends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain, models_dev = _world(tmp_path, (FIXTURES / "acme-orbit.html").read_bytes())
    _register(tmp_path, monkeypatch, {"acme.example": "permits"})

    result = draft_signal(_signal(), root=tmp_path, fetch=plain, read_date=date(2026, 12, 13),
                          models_dev_url=models_dev)

    assert result.firecrawl_credits == 0
    assert result.rendered_urls == ()
    assert result.firecrawl_stop == "Firecrawl cap is 0"
    assert result.day0_admitted == 0


# ── the processor's cap ─────────────────────────────────────────────────────

def test_the_processor_cap_defaults_to_zero_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seen: dict[str, object] = {}

    def fake_process(*_args, **kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(processor, "process", fake_process)
    base = ["process_release_signals", "--pending", str(tmp_path / "p.json"),
            "--result", str(tmp_path / "r.json")]

    monkeypatch.setattr("sys.argv", base)
    assert processor.main() == 0
    assert seen["firecrawl_cap"] == 0

    monkeypatch.setattr("sys.argv", [*base, "--firecrawl-cap", "3"])
    assert processor.main() == 0
    assert seen["firecrawl_cap"] == 3

    monkeypatch.setattr("sys.argv", [*base, "--firecrawl-cap", str(FIRECRAWL_RUN_CEILING + 1)])
    with pytest.raises(SystemExit):
        processor.main()
