"""Source registry and deterministic change detection (MODEL-137).

Every test runs against local fixtures through ``httpx.MockTransport``: no
test touches the network, and none needs an agent.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from decision.normalise import (
    NORMALISERS,
    Locator,
    canonical_url,
    normalise_document,
    select_region,
)
from decision.sources import (
    DEFAULT_INTERVALS,
    Citation,
    CitedRegion,
    CopyStore,
    FactKind,
    Fetcher,
    FetchMode,
    RegionStatus,
    Source,
    SourceState,
    due,
    load_sources,
    recheck,
)

pytestmark = pytest.mark.usefixtures("copy_store_terms_register")

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "sources"
URL = "https://lab.example.com/pricing"
T0 = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)


def test_source_recheck_uses_the_shared_domain_types() -> None:
    from decision.model import Source as DomainSource
    from decision.model import SourceSnapshot as DomainSourceSnapshot
    from decision.sources import SourceSnapshot as RecheckSourceSnapshot

    assert Source is DomainSource
    assert RecheckSourceSnapshot is DomainSourceSnapshot


def test_source_registry_rejects_xpath_instead_of_dropping_the_region(tmp_path: Path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text(
        """schema_version: 1
sources:
  - id: source
    url: https://example.test/page
    fetch: conditional_http
    normaliser: html-default
    cited_regions:
      - id: result
        locator: {kind: xpath, value: "//table[1]"}
"""
    )
    with pytest.raises(ValueError, match="values redacted") as found:
        load_sources(path)
    assert str(path) in str(found.value)
    assert "line 3" in str(found.value)
    assert "//table[1]" not in str(found.value)


def test_source_registry_loads_live_volatility_and_defaults_to_static(tmp_path: Path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text(
        """schema_version: 1
sources:
  - id: live-board
    url: https://example.test/live
    volatility: live
  - id: static-paper
    url: https://example.test/paper
"""
    )

    sources = load_sources(path)

    assert sources["live-board"].volatility == "live"
    assert sources["static-paper"].volatility == "static"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_source_kind_is_optional_and_must_be_registered() -> None:
    from pydantic import ValidationError

    assert pricing_source().kind is None
    assert pricing_source(kind="licence_text").kind == "licence_text"
    with pytest.raises(ValidationError, match="unknown source kind"):
        pricing_source(kind="not-a-kind")
    with pytest.raises(ValidationError, match="unknown source kind"):
        pricing_source(kind="licence-text")


def pricing_source(**kw: object) -> Source:
    defaults: dict[str, object] = {
        "id": "example-lab-pricing",
        "url": URL,
        "fetch": FetchMode.CONDITIONAL_HTTP,
        "normaliser": "html-default",
        "cited_regions": (
            CitedRegion(id="price-table", locator={"kind": "table", "value": "0"}),
            CitedRegion(id="rate-limits", locator={"kind": "heading", "value": "rate-limits"}),
            CitedRegion(id="data-handling", locator={"kind": "heading", "value": "Data handling"}),
        ),
    }
    defaults.update(kw)
    return Source(**defaults)  # type: ignore[arg-type]


CITATIONS = (
    Citation(
        "fact:example-large/price-input", "example-lab-pricing", "price-table", FactKind.PRICE
    ),
    Citation(
        "fact:example-small/price-output", "example-lab-pricing", "price-table", FactKind.PRICE
    ),
    Citation(
        "fact:example-large/rate-limit", "example-lab-pricing", "rate-limits", FactKind.RATE_LIMIT
    ),
    Citation(
        "fact:example-large/data-retention",
        "example-lab-pricing",
        "data-handling",
        FactKind.GOVERNANCE,
    ),
)


class Server:
    """A scripted origin: each request pops the next response (or exception)."""

    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request to {request.url}")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if callable(nxt):
            return nxt(request)  # type: ignore[no-any-return]
        return nxt  # type: ignore[return-value]


def html(
    body: bytes, *, etag: str | None = None, last_modified: str | None = None
) -> httpx.Response:
    headers = {"content-type": "text/html; charset=utf-8"}
    if etag:
        headers["etag"] = etag
    if last_modified:
        headers["last-modified"] = last_modified
    return httpx.Response(200, headers=headers, content=body)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def fetcher_for(server: Server, clock: FakeClock | None = None, **kw: object) -> Fetcher:
    clock = clock or FakeClock()
    client = httpx.Client(transport=httpx.MockTransport(server))
    return Fetcher(client, sleep=clock.sleep, clock=clock.monotonic, **kw)  # type: ignore[arg-type]


def run(
    server: Server,
    store: CopyStore,
    states: dict[str, SourceState] | None = None,
    *,
    sources: tuple[Source, ...] | None = None,
    now: datetime = T0,
    **kw: object,
):
    sources = sources or (pricing_source(),)
    return recheck(
        sources,
        states or {},
        CITATIONS,
        fetcher=fetcher_for(server),
        store=store,
        now=now,
        **kw,  # type: ignore[arg-type]
    )


@pytest.fixture
def store(tmp_path: Path) -> CopyStore:
    return CopyStore(tmp_path / "copies")


def baseline(store: CopyStore, body: bytes = b"", **headers: str):
    report = run(Server(html(body or fixture("pricing_v1.html"), **headers)), store)
    return report.states


def statuses(report) -> dict[str, RegionStatus]:
    return {r.region_id: r.status for r in report.regions}


# --- acceptance: cosmetic, table edit, 304, unreachable ---------------------------------------


def test_cosmetic_change_is_unchanged(store: CopyStore) -> None:
    states = baseline(store)
    report = run(
        Server(html(fixture("pricing_v1_cosmetic.html"))), store, states, now=T0 + timedelta(days=7)
    )

    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}
    assert report.requeue == []
    assert report.alerts == []
    assert sorted(report.reconfirmed) == sorted(c.ref for c in CITATIONS)
    # Ads, footer, timestamps, attribute order, whitespace and tracking strings are
    # all normalised away, so even the page fingerprint holds.
    new = report.states["example-lab-pricing"].snapshot
    assert new.page_fingerprint == states["example-lab-pricing"].snapshot.page_fingerprint


def test_table_edit_requeues_exactly_the_facts_citing_it(store: CopyStore) -> None:
    states = baseline(store)
    report = run(Server(html(fixture("pricing_v2_table_edit.html"))), store, states)

    assert statuses(report) == {
        "price-table": RegionStatus.CHANGED,
        "rate-limits": RegionStatus.UNCHANGED,
        "data-handling": RegionStatus.UNCHANGED,
    }
    assert report.requeue == [
        "fact:example-large/price-input",
        "fact:example-small/price-output",
    ]
    assert "fact:example-large/rate-limit" in report.reconfirmed
    assert report.alerts == []  # no governance region changed
    # The unrelated changelog edit moves the page fingerprint but no decision uses it.
    result = report.states["example-lab-pricing"]
    assert (
        result.snapshot.page_fingerprint != states["example-lab-pricing"].snapshot.page_fingerprint
    )


def test_governance_region_change_emits_an_alert(store: CopyStore) -> None:
    states = baseline(store)
    report = run(Server(html(fixture("pricing_v3_retention_edit.html"))), store, states)

    assert report.requeue == ["fact:example-large/data-retention"]
    [alert] = report.alerts
    assert alert.source_id == "example-lab-pricing"
    assert alert.region_id == "data-handling"
    assert alert.refs == ("fact:example-large/data-retention",)
    assert (
        alert.previous_fingerprint
        == states["example-lab-pricing"].snapshot.region_fingerprints["data-handling"]
    )
    assert alert.current_fingerprint != alert.previous_fingerprint
    assert alert.previous_copy_ref != alert.current_copy_ref
    assert store.get(alert.previous_copy_ref) == fixture("pricing_v1.html")
    assert alert.to_dict()["event"] == "governance_source_changed"


def test_provider_retention_sentence_change_requeues_the_fact_and_emits_an_alert(
    store: CopyStore,
) -> None:
    """MODEL-144: governance prose changes retain both copies and raise an alert."""
    source = pricing_source(cited_regions=(
        CitedRegion(id="retention", locator={"kind": "heading", "value": "Data retention"}),
    ))
    citation = Citation(
        "fact:provider/model/data-retention",
        source.id,
        "retention",
        FactKind.GOVERNANCE,
    )
    first = recheck(
        (source,),
        {},
        (citation,),
        fetcher=fetcher_for(Server(html(fixture("provider_data_handling_v1.html")))),
        store=store,
        now=T0,
    )
    previous = first.states[source.id].snapshot
    assert previous is not None

    changed = recheck(
        (source,),
        first.states,
        (citation,),
        fetcher=fetcher_for(Server(html(fixture("provider_data_handling_v2.html")))),
        store=store,
        now=T0 + timedelta(days=1),
    )

    assert changed.requeue == [citation.ref]
    [alert] = changed.alerts
    assert alert.to_dict()["event"] == "governance_source_changed"
    assert alert.refs == (citation.ref,)
    assert alert.previous_copy_ref == previous.copy_ref
    assert store.get(alert.previous_copy_ref) == fixture("provider_data_handling_v1.html")
    assert store.get(alert.current_copy_ref) == fixture("provider_data_handling_v2.html")


def test_304_is_unchanged_without_refetching_the_body(store: CopyStore) -> None:
    states = baseline(store, etag='"v1"', last_modified="Sun, 20 Sep 2026 14:02:11 GMT")
    before = states["example-lab-pricing"].snapshot

    def not_modified(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"v1"'
        assert request.headers["if-modified-since"] == "Sun, 20 Sep 2026 14:02:11 GMT"
        return httpx.Response(304, headers={"etag": '"v1"'})

    server = Server(not_modified)
    report = run(server, store, states, now=T0 + timedelta(days=7))

    assert len(server.requests) == 1
    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}
    assert report.requeue == []
    after = report.states["example-lab-pricing"].snapshot
    assert after.region_fingerprints == before.region_fingerprints
    assert after.copy_ref == before.copy_ref
    assert after.retrieved_at == T0 + timedelta(days=7)


def test_plain_http_mode_never_sends_conditional_headers(store: CopyStore) -> None:
    src = pricing_source(fetch=FetchMode.HTTP)
    states = run(
        Server(html(fixture("pricing_v1.html"), etag='"v1"')), store, sources=(src,)
    ).states

    def check(request: httpx.Request) -> httpx.Response:
        assert "if-none-match" not in request.headers
        return html(fixture("pricing_v1.html"), etag='"v1"')

    report = run(Server(check), store, states, sources=(src,))
    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}


def test_404_is_unreachable_then_quarantined_after_grace(store: CopyStore) -> None:
    states = baseline(store)
    all_refs = sorted(c.ref for c in CITATIONS)

    for attempt in (1, 2):
        report = run(Server(httpx.Response(404)), store, states, grace=3)
        assert set(statuses(report).values()) == {RegionStatus.UNREACHABLE}
        states = report.states
        assert states["example-lab-pricing"].consecutive_failures == attempt
        assert not states["example-lab-pricing"].quarantined
        assert report.quarantine == []
        assert report.requeue == []

    report = run(Server(httpx.Response(404)), store, states, grace=3)
    assert report.states["example-lab-pricing"].quarantined
    assert report.quarantine == all_refs
    # The last good snapshot is kept for the re-crawl.
    assert report.states["example-lab-pricing"].snapshot == states["example-lab-pricing"].snapshot

    # Recovery: the page answers again and is unchanged.
    report = run(Server(html(fixture("pricing_v1.html"))), store, report.states)
    state = report.states["example-lab-pricing"]
    assert (state.consecutive_failures, state.quarantined) == (0, False)
    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}


def test_timeout_retries_with_backoff_then_is_unreachable(store: CopyStore) -> None:
    states = baseline(store)
    clock = FakeClock()
    server = Server(*(httpx.ReadTimeout("slow") for _ in range(3)))
    report = recheck(
        (pricing_source(),),
        states,
        CITATIONS,
        fetcher=fetcher_for(server, clock, retries=2, backoff=0.5, min_host_interval=0),
        store=store,
        now=T0,
    )
    assert len(server.requests) == 3
    assert clock.sleeps == [0.5, 1.0]
    assert set(statuses(report).values()) == {RegionStatus.UNREACHABLE}
    [result] = [r for r in report.regions if r.region_id == "price-table"]
    assert "timeout" in (result.detail or "").lower()


def test_transient_503_is_retried_and_recovers(store: CopyStore) -> None:
    states = baseline(store)
    server = Server(
        httpx.Response(503, headers={"retry-after": "2"}), html(fixture("pricing_v1.html"))
    )
    clock = FakeClock()
    report = recheck(
        (pricing_source(),),
        states,
        CITATIONS,
        fetcher=fetcher_for(server, clock),
        store=store,
        now=T0,
    )
    assert clock.sleeps == [2.0]
    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}


@pytest.mark.parametrize("status", [429, 503])
def test_retry_exhaustion_retains_the_last_http_status(status: int) -> None:
    server = Server(*(httpx.Response(status) for _ in range(3)))

    result = fetcher_for(server, min_host_interval=0).fetch(URL)

    assert len(server.requests) == 3
    assert (result.outcome, result.status, result.error) == (
        "unreachable", status, f"HTTP {status}"
    )


@pytest.mark.parametrize(
    ("error", "prefix"),
    [(httpx.ReadTimeout("slow"), "timeout:"), (httpx.ConnectError("offline"), "transport error:")],
)
def test_a_final_transport_failure_clears_an_earlier_http_status(
    error: httpx.TransportError, prefix: str
) -> None:
    server = Server(httpx.Response(503), error)

    result = fetcher_for(server, retries=1, min_host_interval=0).fetch(URL)

    assert len(server.requests) == 2
    assert (result.outcome, result.status) == ("unreachable", None)
    assert (result.error or "").startswith(prefix)


@pytest.mark.parametrize("status", [200, 403])
def test_recheck_retains_the_fetch_result_for_each_source(store: CopyStore, status: int) -> None:
    page = fixture("pricing_v1.html") if status == 200 else b""
    server = Server(httpx.Response(status, headers={"content-type": "text/html"}, content=page))

    report = run(server, store)

    result = report.fetches["example-lab-pricing"]
    assert (result.outcome, result.status, result.error, result.body) == (
        "ok" if status == 200 else "unreachable",
        status,
        None if status == 200 else "HTTP 403",
        page,
    )


def test_404_is_not_retried(store: CopyStore) -> None:
    server = Server(httpx.Response(404))
    run(server, store)
    assert len(server.requests) == 1


# --- fetch modes and content types -------------------------------------------------------------


def test_rendered_sources_are_recorded_not_fetched(store: CopyStore) -> None:
    src = pricing_source(fetch=FetchMode.RENDERED)
    server = Server()  # any request fails the test
    report = run(server, store, sources=(src,))
    assert server.requests == []
    assert report.regions == []
    [skip] = report.skipped
    assert (skip.source_id, skip.reason) == ("example-lab-pricing", "rendered_fetch_required")
    assert FetchMode.RENDERED.relative_cost > FetchMode.CONDITIONAL_HTTP.relative_cost


def test_pdf_is_recorded_as_unsupported(store: CopyStore) -> None:
    src = pricing_source(
        id="system-card", url="https://lab.example.com/system-card.pdf", cited_regions=()
    )
    server = Server(
        httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.7 ...")
    )
    report = run(server, store, sources=(src,))
    [skip] = report.skipped
    assert (skip.source_id, skip.reason) == ("system-card", "unsupported_content:pdf")
    assert report.regions == []


def test_plain_text_sources_fingerprint_the_whole_page(store: CopyStore) -> None:
    src = pricing_source(
        url="https://lab.example.com/LICENSE.txt",
        normaliser="text-default",
        cited_regions=(CitedRegion(id="licence", locator={"kind": "page"}),),
    )
    cites = (Citation("fact:m/licence", src.id, "licence", FactKind.GOVERNANCE),)
    text = b"Example Licence 1.0\n\nYou may use the weights commercially.\n"
    reformatted = b"Example   Licence 1.0\r\n\r\n\r\nYou may use the weights commercially.  \n"

    def go(server: Server, states=None):
        return recheck(
            (src,), states or {}, cites, fetcher=fetcher_for(server), store=store, now=T0
        )

    states = go(
        Server(httpx.Response(200, headers={"content-type": "text/plain"}, content=text))
    ).states
    report = go(
        Server(httpx.Response(200, headers={"content-type": "text/plain"}, content=reformatted)),
        states,
    )
    assert statuses(report) == {"licence": RegionStatus.UNCHANGED}


def test_text_rule_sets_accept_only_page_locators() -> None:
    with pytest.raises(ValueError, match="page"):
        pricing_source(
            normaliser="text-default",
            cited_regions=(CitedRegion(id="t", locator={"kind": "table", "value": "0"}),)
        )


def test_unknown_rule_set_is_rejected() -> None:
    with pytest.raises(ValueError, match="normaliser"):
        pricing_source(normaliser="no-such-rules")


def test_polite_rate_limit_per_host(store: CopyStore) -> None:
    a = pricing_source(id="a", url="https://lab.example.com/a", cited_regions=())
    b = pricing_source(id="b", url="https://lab.example.com/b", cited_regions=())
    c = pricing_source(id="c", url="https://other.example.org/c", cited_regions=())
    body = fixture("pricing_v1.html")
    server = Server(html(body), html(body), html(body))
    clock = FakeClock()
    recheck(
        (a, c, b),
        {},
        (),
        fetcher=fetcher_for(server, clock, min_host_interval=2.0),
        store=store,
        now=T0,
    )
    # Only the second request to lab.example.com waits; the other host does not.
    assert clock.sleeps == [2.0]


# --- normaliser and locators -------------------------------------------------------------------


def test_normaliser_strips_volatile_text() -> None:
    doc = normalise_document(
        b"""<html><body><script>var t=1</script><style>p{}</style>
        <nav>Home</nav><div class="cookie-consent">Cookies!</div>
        <p>Price   is  <b>$3</b>\n per   MTok</p>
        <p>Posted 3 days ago. Updated 2 hours ago.</p>
        <p>Last modified: 2026-09-20 14:02 UTC</p>
        <p>Released 2026-09-01.</p>
        <p>Docs: https://x.example.com/a?utm_source=y&amp;id=7&amp;fbclid=z</p>
        </body></html>""",
        NORMALISERS["html-default"],
    )
    text = doc.text
    assert "var t" not in text and "Home" not in text and "Cookies" not in text
    assert "Price is $3 per MTok" in text
    assert "ago" not in text and "2026-09-20" not in text
    assert "Released 2026-09-01." in text  # a date that is data is kept
    assert "https://x.example.com/a?id=7" in text


def test_canonical_url_drops_tracking_parameters() -> None:
    assert (
        canonical_url("https://a.example/p?utm_source=x&b=2&gclid=1&a=1#top")
        == "https://a.example/p?b=2&a=1"
    )
    assert canonical_url("https://a.example/p") == "https://a.example/p"


def test_canonical_url_returns_an_unparseable_url_unchanged() -> None:
    assert canonical_url("http://[foo/bar") == "http://[foo/bar"


def test_normalise_document_survives_malformed_urls_in_page_text() -> None:
    doc = normalise_document(
        b"<html><body><p>See http://[::1 and https://[bad for notes</p></body></html>",
        NORMALISERS["html-default"],
    )
    assert "http://[::1" in doc.text
    assert "https://[bad" in doc.text


def test_locators_select_regions() -> None:
    doc = normalise_document(fixture("pricing_v1.html"), NORMALISERS["html-default"])
    table = select_region(doc, Locator.table(0))
    assert table is not None
    assert "Example Small | 0.25 | 1.25" in table
    css = select_region(doc, Locator.css("table.prices tbody tr"))
    assert css is not None and css.splitlines()[0] == "Example Large | 3.00 | 15.00"
    heading = select_region(doc, Locator.heading("rate-limits"))
    assert heading is not None
    assert heading.startswith("Rate limits")
    assert "50 requests per minute" in heading
    assert "Data handling" not in heading  # stops at the next heading of the same level
    assert select_region(doc, Locator.heading("#rate-limits")) == heading
    assert select_region(doc, Locator.table(5)) is None
    assert select_region(doc, Locator.css("#nope")) is None


def test_bad_css_selector_is_rejected_at_registration() -> None:
    with pytest.raises(ValueError, match="selector"):
        Locator.css("div:has(> p)")


@pytest.mark.parametrize("selector", [
    'table[aria-label="Prices for models > 1B"] > tbody tr',
    "table[aria-label='Prices for models > 1B']>tbody>tr",
])
def test_css_quotes_preserve_spaces_and_child_characters(selector) -> None:
    page = (b'<table aria-label="Prices for models &gt; 1B"><tbody>'
            b'<tr><td>Example</td><td>$4.00</td></tr></tbody></table>'
            b'<table aria-label="Other prices"><tr><td>Wrong table</td></tr></table>')
    doc = normalise_document(page, NORMALISERS["html-default"])
    assert select_region(doc, Locator.css(selector)) == "Example | $4.00"


@pytest.mark.parametrize(("selector", "expected"), [
    ('p[data-label^="Global "]', "Intended"),
    ('p[data-label*="Anthropic models"]', "Intended"),
    ("p[data-label$='prices']", "Intended"),
    ('p[data-label^="global "]', None),
    ('p[data-label*="Missing"]', None),
    ('p[data-label$="Global"]', None),
    ('p[data-label^=""]', None),
    ('p[data-label*=""]', None),
    ('p[data-label$=""]', None),
    ('p[data-label=""]', "Empty"),
    ('p[data-label]', "Intended\nOther\nEmpty"),
    ('p[data-label=Regional]', "Other"),
])
def test_css_attribute_operators_match_only_their_values(selector, expected) -> None:
    page = (b'<p data-label="Global Anthropic models prices">Intended</p>'
            b'<p data-label="Regional">Other</p><p data-label="">Empty</p>'
            b'<p>No attribute</p>')
    doc = normalise_document(page, NORMALISERS["html-default"])
    assert select_region(doc, Locator.css(selector)) == expected


def test_aws_semantic_selector_ignores_component_ids_and_other_price_tables() -> None:
    selector = ('div.aws-table[data-pricing-markup^="<h2>Global Cross-region Inference</h2>"]'
                '[data-pricing-markup*="<th>Anthropic models</th>"] table')
    page = b'''<main>
      <div class="aws-table" data-pricing-markup="&lt;h2&gt;Regional Inference&lt;/h2&gt;&lt;th&gt;Anthropic models&lt;/th&gt;">
        <table><tr><td>Regional</td><td>$9</td></tr></table>
      </div>
      <div class="aws-table" data-pricing-markup="&lt;h2&gt;Global Cross-region Inference&lt;/h2&gt;&lt;th&gt;Other models&lt;/th&gt;">
        <table><tr><td>Other provider</td><td>$8</td></tr></table>
      </div>
      <div class="aws-table" id="aws-element-changing-id" data-pricing-markup="&lt;h2&gt;Global Cross-region Inference&lt;/h2&gt;&lt;th&gt;Anthropic models&lt;/th&gt;">
        <table><tr><th>Anthropic models</th><th>Input price</th></tr>
          <tr><td>Claude Opus 5.5</td><td>$4.00</td></tr></table>
      </div>
      <div class="aws-table" data-pricing-markup="&lt;h2&gt;Global Cross-region Inference (long context)&lt;/h2&gt;&lt;th&gt;Anthropic models&lt;/th&gt;">
        <table><tr><td>Long context</td><td>$7</td></tr></table>
      </div>
    </main>'''
    doc = normalise_document(page, NORMALISERS["html-default"])
    assert select_region(doc, Locator.css(selector)) == (
        "Anthropic models | Input price\nClaude Opus 5.5 | $4.00")


@pytest.mark.parametrize("selector", [
    'p[data-label~="price"]', 'p[data-label|="price"]', 'p[data-label!="price"]',
    'p[data-label="price" i]', 'p[data-label="price]', 'p[data-label=price value]',
    'p[data-label="price"]]', 'p[[data-label]]', 'p[data-label="price"',
    'p + table', 'p ~ table', 'p,table', '>p', 'p>', 'p>>table',
])
def test_css_rejects_unsupported_or_malformed_selectors(selector) -> None:
    with pytest.raises(ValueError, match="selector"):
        Locator.css(selector)


@pytest.mark.parametrize("selector", [r'p[data-label="a\"b"]', r"p[data-label='a\'b']",
                                      r'p[data-label="\41"]', r'p[data-label=a\ b]'])
def test_css_escapes_are_explicitly_rejected(selector) -> None:
    with pytest.raises(ValueError, match="selector escapes are unsupported"):
        Locator.css(selector)


def test_missing_region_is_changed(store: CopyStore) -> None:
    states = baseline(store)
    stripped = fixture("pricing_v1.html").replace(b'<h2 id="rate-limits">Rate limits</h2>', b"")
    report = run(Server(html(stripped)), store, states)
    [r] = [r for r in report.regions if r.region_id == "rate-limits"]
    assert r.status is RegionStatus.CHANGED
    assert r.current is None
    assert "fact:example-large/rate-limit" in report.requeue


def test_first_check_has_no_baseline_so_everything_is_changed(store: CopyStore) -> None:
    report = run(Server(html(fixture("pricing_v1.html"))), store)
    assert set(statuses(report).values()) == {RegionStatus.CHANGED}
    assert all(r.previous is None for r in report.regions)


# --- retained copies ---------------------------------------------------------------------------


def test_copy_store_is_content_addressed(tmp_path: Path) -> None:
    store = CopyStore(tmp_path)
    ref = store.put(b"hello", source_url="https://fixture.example/")
    assert ref == "sha256:2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert store.put(b"hello", source_url="https://fixture.example/") == ref
    assert store.get(ref) == b"hello"
    assert store.path(ref).is_relative_to(tmp_path)
    assert store.has(ref) and not store.has("sha256:" + "0" * 64)


def test_copy_store_defaults_outside_the_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MODELSPEC_SOURCE_CACHE", raising=False)
    root = CopyStore().root
    assert root == Path.home() / ".cache" / "modelspec" / "sources"
    assert not root.resolve().is_relative_to(REPO_ROOT)
    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", "/var/tmp/ms")
    assert CopyStore().root == Path("/var/tmp/ms")


def test_snapshot_state_round_trips(store: CopyStore) -> None:
    states = baseline(store, etag='"v1"')
    state = states["example-lab-pricing"]
    assert SourceState.from_dict(state.to_dict()) == state


# --- schedule ----------------------------------------------------------------------------------


def test_intervals_match_the_design_table() -> None:
    week = timedelta(days=7)
    assert DEFAULT_INTERVALS[FactKind.PRICE] == week
    assert DEFAULT_INTERVALS[FactKind.RATE_LIMIT] == week
    assert DEFAULT_INTERVALS[FactKind.GOVERNANCE] == week
    assert DEFAULT_INTERVALS[FactKind.LIVE_LEADERBOARD] == week
    assert DEFAULT_INTERVALS[FactKind.MODEL_SPEC] == timedelta(days=30)
    assert DEFAULT_INTERVALS[FactKind.STATIC_EVIDENCE] >= timedelta(days=90)


def test_due_uses_the_shortest_interval_of_the_citing_facts(store: CopyStore) -> None:
    src = pricing_source()
    state = baseline(store)[src.id]
    static_only = (Citation("ev:x", src.id, "price-table", FactKind.STATIC_EVIDENCE),)

    assert due(src, T0, state=None, citations=CITATIONS)  # never checked
    assert not due(src, T0 + timedelta(days=6), state=state, citations=CITATIONS)
    assert due(src, T0 + timedelta(days=7), state=state, citations=CITATIONS)
    assert not due(src, T0 + timedelta(days=30), state=state, citations=static_only)
    assert due(src, T0 + timedelta(days=92), state=state, citations=static_only)
    assert not due(src, T0 + timedelta(days=400), state=state, citations=())  # nothing cites it
    fast = {**DEFAULT_INTERVALS, FactKind.PRICE: timedelta(days=1)}
    assert due(src, T0 + timedelta(days=1), state=state, citations=CITATIONS, intervals=fast)


# --- no agent anywhere -------------------------------------------------------------------------


def test_recheck_over_unchanged_sources_makes_zero_agent_calls(store: CopyStore) -> None:
    states = baseline(store, etag='"v1"')
    server = Server(
        httpx.Response(304),
    )
    report = run(server, store, states, now=T0 + timedelta(days=7))
    assert report.requeue == [] and report.alerts == [] and report.quarantine == []
    assert set(statuses(report).values()) == {RegionStatus.UNCHANGED}
    # The only outbound calls were the plain fetches themselves.
    assert [str(r.url) for r in server.requests] == [URL]


def test_change_detection_has_no_llm_or_agent_hook() -> None:
    """Importing the module pulls in no LLM, agent, paid scraper or optional browser."""
    forbidden = ("anthropic", "openai", "researcher", "firecrawl", "litellm",
                 "google.generativeai", "playwright")
    probe = (
        "import sys, decision.sources, decision.normalise;"
        f"bad = [m for m in sys.modules if m.split('.')[0] in {forbidden!r} or m in {forbidden!r}];"
        "print(','.join(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
    )
    assert out.stdout.strip() == ""
    # Also reject paid clients in static imports; Playwright is an opt-in local browser.
    for name in ("sources.py", "normalise.py"):
        tree = ast.parse((REPO_ROOT / "decision" / name).read_text())
        imported = {
            (node.module if isinstance(node, ast.ImportFrom) else alias.name).split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            and (not isinstance(node, ast.ImportFrom) or node.module)
            for alias in node.names
        }
        third_party = imported - set(sys.stdlib_module_names) - {"__future__", "decision"}
        assert third_party <= {"httpx", "yaml", "schema", "playwright"}, \
            f"{name} imports {third_party}"


def test_icon_labels_render_an_icon_cell_as_its_label_and_leave_html_default_alone():
    """MODEL-205: GitHub Docs marks plan coverage with icons, not words, and its
    footnote marks would run into the model name."""
    page = (b'<main><table><tr><th>Available models</th><th>Copilot Pro</th><th>Copilot Max</th>'
            b'</tr><tr><th>GPT-6 Sol<sup><a href="#fn-1" data-footnote-ref="">2</a></sup></th>'
            b'<td><svg role="img" aria-label="Not included">'
            b'<path d="M1"/></svg></td><td><svg class="octicon" role="img" aria-label="Included">'
            b'</svg></td></tr></table><svg aria-label="logo"></svg></main>')

    labelled = normalise_document(page, NORMALISERS["html-icon-labels"]).text
    default = normalise_document(page, NORMALISERS["html-default"]).text

    assert labelled.splitlines() == ["Available models | Copilot Pro | Copilot Max",
                                     "GPT-6 Sol | Not included | Included"]
    assert default.splitlines() == ["Available models | Copilot Pro | Copilot Max",
                                    "GPT-6 Sol 2 | |"]


def test_header_buttons_keep_a_column_name_and_leave_html_default_alone():
    """MODEL-235: Anthropic names its cache columns with tooltip buttons."""
    page = (b'<main><table><thead><tr><th>Name</th><th>Input</th>'
            b'<th><button type="button">Hits and refreshes</button></th></tr></thead>'
            b'<tbody><tr><td>Claude Opus 5.5</td><td>$4 / MTok</td><td>$0.40 / MTok</td></tr>'
            b'</tbody></table><button>Copy page</button></main>')

    kept = normalise_document(page, NORMALISERS["html-header-buttons"]).text
    default = normalise_document(page, NORMALISERS["html-default"]).text

    assert kept.splitlines() == ["Name | Input | Hits and refreshes",
                                 "Claude Opus 5.5 | $4 / MTok | $0.40 / MTok"]
    assert default.splitlines() == ["Name | Input |",
                                    "Claude Opus 5.5 | $4 / MTok | $0.40 / MTok"]


def test_data_cell_buttons_keep_content_inside_wrappers_and_drop_adjacent_controls() -> None:
    page = (b'<table><tr><th>Name</th><th><button>Hits</button></th></tr>'
            b'<tr><td><a>Claude Sonnet 5.5</a><button>Details</button></td>'
            b'<td><div><button aria-haspopup="dialog"><span>$0.10</span></button> '
            b'<span>/ MTok</span><button>Copy price</button></div></td></tr></table>')

    text = normalise_document(page, NORMALISERS["html-header-buttons"]).text
    assert text == "Name | Hits\nClaude Sonnet 5.5 | $0.10 / MTok"
    assert select_region(normalise_document(page, NORMALISERS["html-default"]),
                         Locator.table(0)) == "Name |\nClaude Sonnet 5.5 | / MTok"


@pytest.mark.parametrize("normaliser", ["html-default", "html-icon-labels", "html-header-buttons"])
def test_ui_buttons_outside_table_cells_are_dropped(normaliser: str) -> None:
    page = (b'<main><button>Copy page</button><div><button>$999</button></div>'
            b'<table><button>Switch prices</button><tr><th>Name</th><th>Price</th></tr>'
            b'<tr><td>Claude Sonnet 5.5</td><td>$0.10</td></tr></table></main>')
    assert normalise_document(page, NORMALISERS[normaliser]).text == (
        "Name | Price\nClaude Sonnet 5.5 | $0.10"
    )


@pytest.mark.parametrize("attributes", ['hidden', 'aria-hidden="true"', 'class="cookie-banner"'])
def test_hidden_data_cell_buttons_are_dropped(attributes: str) -> None:
    page = (f'<table><tr><td>Claude Sonnet 5.5</td><td><button {attributes}>$999</button>'
            f'</td></tr></table>').encode()
    assert normalise_document(page, NORMALISERS["html-header-buttons"]).text == (
        "Claude Sonnet 5.5 |"
    )


def test_a_retained_copy_whose_bytes_do_not_match_its_name_is_not_trusted(tmp_path) -> None:
    store = CopyStore(tmp_path)
    ref = store.put(b"the real page", source_url="https://fixture.example/")
    store.path(ref).write_bytes(b"a planted page")
    assert store.has(ref) is False
    with pytest.raises(ValueError, match="does not match its hash"):
        store.get(ref)
    assert store.put(b"the real page", source_url="https://fixture.example/") == ref
    assert store.get(ref) == b"the real page"


@pytest.mark.parametrize("label", [b"Copy", b"Learn more", b"Details", b"Contact sales"])
def test_a_leading_data_cell_button_without_a_price_is_still_dropped(label: bytes) -> None:
    """MODEL-369: only a price-bearing button at the start of a cell is cell content."""
    page = (b'<table><tr><th>Name</th><th>Price</th></tr>'
            b'<tr><td>Claude Sonnet 5.5</td><td><button>' + label + b'</button></td></tr>'
            b'<tr><td>Claude Opus 5.5</td><td><button>$0.20</button> / MTok</td></tr></table>')
    assert normalise_document(page, NORMALISERS["html-header-buttons"]).text == (
        "Name | Price\nClaude Sonnet 5.5 |\nClaude Opus 5.5 | $0.20 / MTok"
    )


# --- MODEL-509: every fetch path checks hops against the private terms register ---------------

M509_START = "https://lab.example/page"
M509_TERMS = {"lab.example": "permits", "www.lab.example": "permits", "mirror.example": "unclear"}
M509_NOW = datetime(2026, 11, 19, 6, tzinfo=UTC)


@pytest.fixture
def m509_terms(tmp_path):
    import json

    from decision.retention import using_data_dir

    (tmp_path / "data" / "registry").mkdir(parents=True)
    (tmp_path / "data" / "registry" / "source-terms.json").write_text(json.dumps(M509_TERMS))
    (tmp_path / "data" / "registry" / "sources.yaml").write_text(
        "schema_version: 1\nsources:\n- id: registered\n  url: https://registered.example/page\n")
    with using_data_dir(tmp_path / "data"):
        yield tmp_path / "data"


def _m509_fetcher(routes, sent):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sent.append(url)
        if url in routes:
            return httpx.Response(302, headers={"location": routes[url]})
        return httpx.Response(200, text="<html><body><p>hello</p></body></html>",
                              headers={"content-type": "text/html"})

    return Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), retries=0,
                   min_host_interval=0, sleep=lambda _s: None)


def test_m509_hop_to_an_unclassified_host_is_refused_before_the_request(m509_terms) -> None:
    sent: list[str] = []
    result = _m509_fetcher({M509_START: "https://unknown.example/x"}, sent).fetch(M509_START)
    assert (result.outcome, result.error, result.body) == (
        "unreachable", "redirect_unclassified:unknown.example", b"")
    assert sent == [M509_START]


def test_m509_classed_hosts_subdomains_and_the_same_host_pass(m509_terms) -> None:
    sent: list[str] = []
    routes = {M509_START: "https://www.lab.example/page",
              "https://www.lab.example/page": "https://deep.mirror.example/z"}
    assert _m509_fetcher(routes, sent).fetch(M509_START).outcome == "ok"
    assert sent[-1] == "https://deep.mirror.example/z"


def test_m509_a_registered_source_on_an_unclassed_host_is_refused_at_the_first_request(
        m509_terms) -> None:
    sent: list[str] = []
    result = _m509_fetcher({}, sent).fetch("https://registered.example/page")
    assert result.error == "redirect_unclassified:registered.example" and sent == []


@pytest.mark.parametrize("url", [
    "https://registered.example/page/", "https://registered.example/page?x=1",
    "https://registered.example/page#frag", "https://REGISTERED.Example/PAGE",
    "https://registered.example/elsewhere", "https://www.registered.example/page",
], ids=["slash", "query", "fragment", "case", "path", "subdomain"])
def test_m509_the_first_request_is_decided_by_host_not_by_url(m509_terms, url) -> None:
    sent: list[str] = []
    result = _m509_fetcher({}, sent).fetch(url)
    assert result.error == "redirect_unclassified:" + (
        "www.registered.example" if "www." in url else "registered.example")
    assert sent == []


@pytest.mark.parametrize("content", [None, "{", "[]", "sources: 3"],
                         ids=["missing", "invalid", "not-object", "not-list"])
def test_m509_an_unreadable_source_registry_refuses_the_first_request(tmp_path, content) -> None:
    import json

    from decision.retention import using_data_dir

    (tmp_path / "registry").mkdir()
    (tmp_path / "registry" / "source-terms.json").write_text(json.dumps(M509_TERMS))
    if content is not None:
        (tmp_path / "registry" / "sources.yaml").write_text(content)
    sent: list[str] = []
    with using_data_dir(tmp_path):
        result = _m509_fetcher({}, sent).fetch("https://feed.example/api.json")
    assert result.error == "terms_register_unreadable" and sent == []


def test_m509_an_unregistered_first_fetch_passes_but_its_hops_are_checked(m509_terms) -> None:
    feed = "https://feed.example/api.json"  # the release-signal feed shape: no class, unregistered
    sent: list[str] = []
    assert _m509_fetcher({}, sent).fetch(feed).outcome == "ok" and sent == [feed]
    same = _m509_fetcher({feed: "https://feed.example/v2"}, []).fetch(feed)
    assert same.outcome == "ok"
    hop = _m509_fetcher({feed: "https://other.example/api.json"}, sent).fetch(feed)
    assert hop.error == "redirect_unclassified:other.example"
    assert "https://other.example/api.json" not in sent


def test_m509_get_source_response_serves_the_unregistered_feed(m509_terms) -> None:
    from decision.sources import get_source_response

    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="{}")))
    assert get_source_response(client, "https://feed.example/api.json").status_code == 200


def test_m509_without_a_data_dir_nothing_is_refused(monkeypatch) -> None:
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    sent: list[str] = []
    result = _m509_fetcher({M509_START: "https://unknown.example/x"}, sent).fetch(M509_START)
    assert result.outcome == "ok" and sent[-1] == "https://unknown.example/x"


@pytest.mark.parametrize("content", [None, "{", "[]"], ids=["missing", "invalid", "not-object"])
def test_m509_an_unreadable_register_refuses_every_cross_host_hop(tmp_path, content) -> None:
    from decision.retention import using_data_dir

    (tmp_path / "registry").mkdir()
    (tmp_path / "registry" / "sources.yaml").write_text(
        "schema_version: 1\nsources:\n- id: s\n  url: https://registered.example/page\n")
    if content is not None:
        (tmp_path / "registry" / "source-terms.json").write_text(content)
    sent: list[str] = []
    with using_data_dir(tmp_path):
        crossing = _m509_fetcher({M509_START: "https://mirror.example/x"}, sent).fetch(M509_START)
        within = _m509_fetcher({M509_START: "https://lab.example/other"}, []).fetch(M509_START)
    assert crossing.error == "terms_register_unreadable"
    assert within.outcome == "ok"  # a hop within the first request's host passes


def test_m509_recheck_makes_a_refusal_its_own_alert_and_keeps_nothing(m509_terms, tmp_path) -> None:
    source = Source(id="lab-page", url=M509_START, kind="official_registry",
                    normaliser="html-default", fetch="http",
                    cited_regions=[{"id": "page", "locator": {"kind": "page"}}])
    store = CopyStore(tmp_path / "copies")
    report = recheck([source], {}, [], store=store, now=M509_NOW,
                     fetcher=_m509_fetcher({M509_START: "https://unknown.example/x"}, []))
    assert [(s.source_id, s.reason) for s in report.skipped] == [
        ("lab-page", "redirect_unclassified:lab-page:unknown.example")]
    assert report.redirect_unclassified == 1
    assert report.alerts[0].to_dict()["event"] == "redirect_unclassified"
    assert report.states["lab-page"].consecutive_failures == 0
    assert report.states["lab-page"].snapshot is None
    assert not (tmp_path / "copies").exists() or not list((tmp_path / "copies").rglob("*"))


# --- MODEL-519: a shell page is never cited ------------------------------------------------------

_M519_PAGE = ("<html><body><h1>Guide</h1><p>" + "A real documentation page with prose. " * 8
              + "</p></body></html>")
_M519_SHELL = "<html><head><script src=app.js></script></head><body><div id=root></div></body></html>"


def _m519_fetcher(pages: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=pages[str(request.url)],
                              headers={"content-type": "text/html"})

    return Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), retries=0,
                   min_host_interval=0, sleep=lambda _s: None)


def _m519_source(sid: str, url: str, **extra) -> Source:
    return Source(id=sid, url=url, fetch="http", normaliser="html-default",
                  cited_regions=[{"id": "page", "locator": {"kind": "page"}}], **extra)


@pytest.mark.parametrize("body", [b"", b"  \n", _M519_SHELL.encode()], ids=["empty", "blank", "shell"])
def test_m519_empty_or_thin_text_is_refused_and_keeps_nothing(tmp_path, body) -> None:
    from decision.sources import ShellCheck, ShellPageError

    store = CopyStore(tmp_path)
    with pytest.raises(ShellPageError) as found:
        store.put(body, source_url="https://docs.example/a", shell_check=ShellCheck())
    assert found.value.reason.startswith("shell_page:")
    assert not list(tmp_path.rglob("*"))


def test_m519_a_real_page_is_kept_and_the_check_is_opt_in(tmp_path) -> None:
    from decision.sources import ShellCheck

    store = CopyStore(tmp_path)
    ref = store.put(_M519_PAGE.encode(), source_url="https://docs.example/a", shell_check=ShellCheck())
    assert store.has(ref)
    tiny = store.put(b"<p>hi</p>", source_url="https://docs.example/b")  # no check: unchanged
    assert store.has(tiny)


def test_m519_same_bytes_for_a_different_url_on_one_host_is_refused(tmp_path) -> None:
    from decision.sources import ShellCheck, ShellPageError

    store = CopyStore(tmp_path)
    body = _M519_PAGE.encode()
    store.put(body, source_url="https://docs.example/a", shell_check=ShellCheck())
    store.put(body, source_url="https://docs.example/a", shell_check=ShellCheck())  # same URL again
    store.put(body, source_url="https://other.example/a", shell_check=ShellCheck())  # other host
    with pytest.raises(ShellPageError, match="same_bytes_as:https://docs.example/a"):
        store.put(body, source_url="https://docs.example/b", shell_check=ShellCheck())
    # A registered alias, or a redirect between the two URLs, may share bytes.
    store.put(body, source_url="https://docs.example/b",
              shell_check=ShellCheck(alias_urls=("https://docs.example/a",)))
    store.put(body, source_url="https://docs.example/c", resolved_urls=("https://docs.example/a", "https://docs.example/b"),
              shell_check=ShellCheck())
    # Raw text files may repeat (a licence file); only HTML pages are held to the rule.
    store.put(b"MIT License " * 20, source_url="https://docs.example/x/LICENSE",
              shell_check=ShellCheck("text-default"))
    store.put(b"MIT License " * 20, source_url="https://docs.example/y/LICENSE",
              shell_check=ShellCheck("text-default"))


def test_m519_a_citation_with_a_hash_seen_on_another_url_is_refused(tmp_path) -> None:
    from decision.sources import ShellCheck, ShellPageError

    store = CopyStore(tmp_path)
    ref = store.put(_M519_PAGE.encode(), source_url="https://docs.example/a", shell_check=ShellCheck())
    with pytest.raises(ShellPageError):
        store.record_citation(ref, source_url="https://docs.example/b", shell_check=ShellCheck())
    assert store.citation(ref) is None


def test_m519_alias_of_names_the_other_source() -> None:
    from decision.sources import shell_alias_urls

    a = _m519_source("a", "https://docs.example/a")
    b = _m519_source("b", "https://docs.example/b", alias_of="a")
    c = _m519_source("c", "https://docs.example/c")
    assert shell_alias_urls(a, [a, b, c]) == ("https://docs.example/b",)
    assert shell_alias_urls(b, [a, b, c]) == ("https://docs.example/a",)
    assert shell_alias_urls(c, [a, b, c]) == ()
    assert "alias_of" not in c.model_dump(mode="json")


def test_m519_recheck_makes_a_shell_its_own_alert_and_binds_nothing(tmp_path) -> None:
    urls = {"empty": "https://docs.example/empty", "one": "https://docs.example/one",
            "two": "https://docs.example/two", "alias": "https://docs.example/alias"}
    pages = {urls["empty"]: _M519_SHELL, urls["one"]: _M519_PAGE, urls["two"]: _M519_PAGE,
             urls["alias"]: _M519_PAGE}
    sources = [_m519_source("empty", urls["empty"]), _m519_source("one", urls["one"]),
               _m519_source("two", urls["two"]), _m519_source("alias", urls["alias"], alias_of="one")]
    report = recheck(sources, {}, [], store=CopyStore(tmp_path), now=T0,
                     fetcher=_m519_fetcher(pages))
    refused = {s.source_id: s.reason for s in report.skipped}
    assert refused["empty"].startswith("shell_page:empty:")
    assert refused["two"] == "shell_page:two:same_bytes_as:https://docs.example/one"
    assert "one" not in refused and "alias" not in refused
    assert report.shell_page == 2 and report.redirect_unclassified == 0
    assert {a.to_dict()["event"] for a in report.alerts} == {"shell_page"}
    for sid in ("empty", "two"):
        assert report.states[sid].snapshot is None and report.states[sid].consecutive_failures == 0
        assert not [r for r in report.regions if r.source_id == sid]


@pytest.mark.parametrize("first", ["a", "b"])
def test_m519_a_collision_refuses_both_urls_whichever_came_first(tmp_path, first) -> None:
    from decision.sources import ShellCheck, ShellPageError

    store = CopyStore(tmp_path)
    body = _M519_PAGE.encode()
    urls = {"a": "https://docs.example/a", "b": "https://docs.example/b"}
    second = "b" if first == "a" else "a"
    store.put(body, source_url=urls[first], shell_check=ShellCheck())  # admitted, for now
    with pytest.raises(ShellPageError):
        store.put(body, source_url=urls[second], shell_check=ShellCheck())
    with pytest.raises(ShellPageError, match="same_bytes_as"):  # the earlier one, read again
        store.put(body, source_url=urls[first], shell_check=ShellCheck())
    with pytest.raises(ShellPageError):
        store.put(body, source_url=urls[second], shell_check=ShellCheck())
    # A registered alias clears it.
    store.put(body, source_url=urls[first],
              shell_check=ShellCheck(alias_urls=(urls[second],)))


def test_m519_a_collision_sees_the_per_url_citation_records(tmp_path) -> None:
    from decision.sources import ShellCheck, ShellPageError

    store = CopyStore(tmp_path)
    body = _M519_PAGE.encode()
    ref = store.put(body, source_url="https://www.anthropic.com/a")  # cite-only: no check
    store.record_citation(ref, source_url="https://www.anthropic.com/a")
    with pytest.raises(ShellPageError, match="same_bytes_as:https://www.anthropic.com/a"):
        store.put(body, source_url="https://www.anthropic.com/b", shell_check=ShellCheck())


def test_m519_a_304_on_a_flagged_source_reports_shell_page(tmp_path) -> None:
    pages = {"https://docs.example/a": _M519_PAGE, "https://docs.example/b": _M519_PAGE}
    sources = [_m519_source(sid, f"https://docs.example/{sid}").model_copy(
        update={"fetch": "conditional_http"}) for sid in ("a", "b")]
    store = CopyStore(tmp_path)
    first = recheck(sources, {}, [], store=store, now=T0, fetcher=_m519_fetcher(pages))
    assert first.shell_page == 1 and first.states["a"].snapshot is not None  # a admitted, b refused

    def not_modified(request: httpx.Request) -> httpx.Response:
        return httpx.Response(304)

    client = Fetcher(httpx.Client(transport=httpx.MockTransport(not_modified)), retries=0,
                     min_host_interval=0, sleep=lambda _s: None)
    second = recheck(sources[:1], first.states, [], store=store, now=T0 + timedelta(days=1),
                     fetcher=client)
    assert second.shell_page == 1 and second.skipped[0].reason.startswith("shell_page:a:")
    assert not [r for r in second.regions if r.source_id == "a"]
    assert second.states["a"].snapshot == first.states["a"].snapshot  # nothing reconfirmed
