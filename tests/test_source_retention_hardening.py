"""MODEL-694 Item 10: fail-closed CopyStore writers (A12/D2) and Firecrawl proxy/cache hardening (A13/A28).

All tests are offline and use synthetic RFC 2606 hosts or hosts already in the public
allow-lists; no private data or network calls.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from decision.firecrawl import FirecrawlFetcher, firecrawl_proxy_mode
from decision.retention import (
    TermsRegisterUnreadable,
    allows_proxy_escalation,
    cite_only_hosts,
    host_terms_class,
)
from decision.sources import CopyStore, ShellCheck, fingerprint_bytes
from scripts.benchmarks.fetch import scrape_payload
from scripts.refresh_leaderboards_lib.transport import TermsStore

PAGE = b"<html><body><p>Synthetic page content for source-retention hardening tests.</p></body></html>"
AT = datetime(2026, 12, 16, 12, tzinfo=UTC)
KEY = "fc-hardening-test-key-never-networked"


def _write_terms_dir(tmp_path: Path, content: str | dict[str, str] | None, *, name: str = "data") -> Path:
    data_dir = tmp_path / name
    (data_dir / "registry").mkdir(parents=True, exist_ok=True)
    if content is not None:
        raw = content if isinstance(content, str) else json.dumps(content)
        (data_dir / "registry" / "source-terms.json").write_text(raw, encoding="utf-8")
    cite_only_hosts.cache_clear()
    return data_dir


def _mock_firecrawl(
    *,
    allowed=lambda _url: True,
    terms=None,
) -> tuple[FirecrawlFetcher, list[dict]]:
    posted: list[dict] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/team/credit-usage":
            return httpx.Response(200, json={"success": True, "data": {"remainingCredits": 1000}})
        posted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"rawHtml": PAGE.decode(), "metadata": {"statusCode": 200}},
            },
        )

    fetcher = FirecrawlFetcher(
        allowance=5,
        transport=httpx.MockTransport(serve),
        allowed=allowed,
        terms=terms,
    )
    return fetcher, posted


# --- Item 10a (A12 / D2): fail-closed CopyStore write paths -------------------------------------


def test_copy_store_put_fails_closed_when_data_dir_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()
    store_root = tmp_path / "copies"
    store = CopyStore(store_root)

    with pytest.raises(TermsRegisterUnreadable):
        store.put(PAGE, source_url="https://private-forbids.example/pricing", retrieved_at=AT)

    assert not store_root.exists()


def test_copy_store_put_with_shell_check_writes_nothing_when_data_dir_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()
    store_root = tmp_path / "copies"
    store = CopyStore(store_root)

    with pytest.raises(TermsRegisterUnreadable):
        store.put(
            PAGE,
            source_url="https://private-forbids.example/pricing",
            retrieved_at=AT,
            shell_check=ShellCheck("html-default"),
        )

    assert not store_root.exists()


@pytest.mark.parametrize(
    "register_content",
    [
        None,        # registry/source-terms.json missing
        "{",         # corrupt JSON
        "[]",        # not a JSON object
        '"forbids"', # not a JSON object
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "https://private-forbids.example/pricing",
        "https://x.ai/pricing",  # even a public cite-only host fails closed on a broken data dir
    ],
)
def test_copy_store_put_fails_closed_when_configured_terms_register_unreadable(
    tmp_path, monkeypatch, register_content, url
):
    data_dir = _write_terms_dir(tmp_path, register_content)
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    store_root = tmp_path / "copies"
    store = CopyStore(store_root)

    with pytest.raises(TermsRegisterUnreadable):
        store.put(PAGE, source_url=url, retrieved_at=AT)

    assert not store_root.exists()


def test_copy_store_put_uses_readable_env_terms_register(tmp_path, monkeypatch):
    data_dir = _write_terms_dir(
        tmp_path,
        {
            "allowed.example": "permits",
            "restricted.example": "restricts",
            "denied.example": "forbids",
            "held.example": "cite-only",
        },
    )
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    store = CopyStore(tmp_path / "copies")

    # Permitted and restricts hosts write retained bytes.
    allowed_ref = store.put(b"allowed page", source_url="https://allowed.example/p", retrieved_at=AT)
    assert store.has(allowed_ref)
    assert store.get(allowed_ref, source_url="https://allowed.example/p") == b"allowed page"

    # Forbids and cite-only hosts (and subdomains and redirects) keep citation only, never bytes.
    for idx, (url, hops) in enumerate(
        [
            ("https://denied.example/p", ()),
            ("https://docs.denied.example/p", ()),
            ("https://held.example/p", ()),
            ("https://allowed.example/redirect", ("https://denied.example/final",)),
        ]
    ):
        body = f"restricted body {idx}".encode()
        ref = store.put(body, source_url=url, resolved_urls=hops, retrieved_at=AT)
        assert ref == fingerprint_bytes(body)
        assert not store.has(ref)
        assert not store.path(ref).exists()
        assert store.citation(ref)["url"] == url
        assert all(body not in p.read_bytes() for p in (tmp_path / "copies").rglob("*") if p.is_file())


def test_copy_store_with_explicit_terms_permits_and_refuses_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()

    store = CopyStore(
        tmp_path / "copies",
        terms={
            "allowed.example": "permits",
            "denied.example": "forbids",
            "held.example": "cite-only",
        },
    )

    ok_ref = store.put(b"explicit ok", source_url="https://allowed.example/docs", retrieved_at=AT)
    assert store.has(ok_ref)
    assert store.get(ok_ref, source_url="https://allowed.example/docs") == b"explicit ok"

    for idx, (url, hops) in enumerate(
        [
            ("https://denied.example/docs", ()),
            ("https://sub.denied.example/docs", ()),
            ("https://held.example/docs", ()),
            ("https://allowed.example/go", ("https://held.example/target",)),
        ]
    ):
        body = f"explicit denied {idx}".encode()
        ref = store.put(body, source_url=url, resolved_urls=hops, retrieved_at=AT)
        assert not store.has(ref)
        assert store.citation(ref)["url"] == url
        with pytest.raises(ValueError, match="cite-only"):
            store.get(ref, source_url=url)
        assert all(body not in p.read_bytes() for p in (tmp_path / "copies").rglob("*") if p.is_file())


@pytest.mark.parametrize(
    "bad_terms",
    [
        {},
        {"UPPER.EXAMPLE": "permits"},
        {"bad/host.example": "permits"},
        {"empty-class.example": ""},
        ["not", "a", "mapping"],
    ],
)
def test_copy_store_rejects_empty_or_malformed_explicit_terms(tmp_path, bad_terms):
    with pytest.raises(ValueError):
        CopyStore(tmp_path / "copies", terms=bad_terms)  # type: ignore[arg-type]


def test_terms_store_empty_register_fails_closed_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()

    store = TermsStore(tmp_path / "copies", terms={})
    with pytest.raises(TermsRegisterUnreadable):
        store.put(PAGE, source_url="https://allowed.example/board", retrieved_at=AT)
    assert not (tmp_path / "copies").exists()


def test_copy_store_read_only_methods_work_without_data_dir(tmp_path, monkeypatch):
    writer = CopyStore(tmp_path / "copies", terms={"allowed.example": "permits"})
    ref = writer.put(PAGE, source_url="https://allowed.example/page", retrieved_at=AT)

    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()
    reader = CopyStore(tmp_path / "copies")
    assert reader.has(ref)
    assert reader.get(ref, source_url="https://allowed.example/page") == PAGE
    assert reader.citation(ref) is None
    assert reader.citations(ref) == []


# --- Item 10b (A13, A28): proxy escalation and vendor cache hardening ---------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://permits.example/docs", True),
        ("https://sub.permits.example/docs", True),
        ("https://forbids.example/docs", False),
        ("https://sub.forbids.example/docs", False),
        ("https://restricts.example/docs", False),
        ("https://sub.restricts.example/docs", False),
        ("https://citeonly.example/docs", False),
        ("https://sub.citeonly.example/docs", False),
        ("https://unclear.example/docs", False),
        ("https://unclassed.example/docs", False),
        # Public cite-only host never escalates even if a synthetic register says permits.
        ("https://x.ai/pricing", False),
        # Subdomain of a forbids parent never escalates even if marked permits.
        ("https://sub.parent-forbids.example/docs", False),
        # Malformed or non-HTTP URLs fail closed.
        ("not-a-url", False),
        ("file:///etc/passwd", False),
        ("https://user:pass@permits.example/docs", False),
    ],
)
def test_proxy_escalation_decision_by_host_class(tmp_path, monkeypatch, url, expected):
    data_dir = _write_terms_dir(
        tmp_path,
        {
            "permits.example": "permits",
            "forbids.example": "forbids",
            "restricts.example": "restricts",
            "citeonly.example": "cite-only",
            "unclear.example": "unclear",
            "x.ai": "permits",
            "parent-forbids.example": "forbids",
            "sub.parent-forbids.example": "permits",
        },
    )
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    assert allows_proxy_escalation(url) is expected
    assert firecrawl_proxy_mode(url) == ("auto" if expected else "basic")


def test_proxy_escalation_fails_closed_when_register_missing_or_unreadable(tmp_path, monkeypatch):
    # Unset MODELSPEC_DATA_DIR -> fail closed to "basic".
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()
    assert allows_proxy_escalation("https://permits.example/docs") is False
    assert firecrawl_proxy_mode("https://permits.example/docs") == "basic"
    assert host_terms_class("https://permits.example/docs") is None

    # Corrupt source-terms.json -> fail closed to "basic".
    bad_dir = _write_terms_dir(tmp_path, "{", name="bad")
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(bad_dir))
    cite_only_hosts.cache_clear()
    assert allows_proxy_escalation("https://permits.example/docs") is False
    assert firecrawl_proxy_mode("https://permits.example/docs") == "basic"
    with pytest.raises(TermsRegisterUnreadable):
        host_terms_class("https://permits.example/docs")


@pytest.mark.parametrize(
    "host_class,expected_proxy",
    [
        ("permits", "auto"),
        ("restricts", "basic"),
        ("forbids", "basic"),
        ("cite-only", "basic"),
        ("unclear", "basic"),
        (None, "basic"),  # unclassed host fails closed
    ],
)
def test_firecrawl_fetcher_sets_proxy_and_disables_vendor_cache(
    tmp_path, monkeypatch, host_class, expected_proxy
):
    monkeypatch.setenv("FIRECRAWL_API_KEY", KEY)
    terms = {"target.example": host_class} if host_class is not None else {"other.example": "permits"}
    data_dir = _write_terms_dir(tmp_path, terms)
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    fetcher, posted = _mock_firecrawl()
    result = fetcher.fetch("https://target.example/pricing")
    assert result.outcome == "ok"
    assert len(posted) == 1
    assert posted[0]["proxy"] == expected_proxy
    assert posted[0]["storeInCache"] is False
    assert posted[0]["maxAge"] == 0


def test_firecrawl_fetcher_fails_closed_on_proxy_without_data_dir(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", KEY)
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()

    fetcher, posted = _mock_firecrawl()
    result = fetcher.fetch("https://target.example/pricing")
    assert result.outcome == "ok"
    assert posted[0]["proxy"] == "basic"
    assert posted[0]["storeInCache"] is False


def test_firecrawl_fetcher_accepts_explicit_terms_register(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", KEY)
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    cite_only_hosts.cache_clear()

    fetcher, posted = _mock_firecrawl(
        terms={"allowed.example": "permits", "restricted.example": "restricts", "denied.example": "forbids"}
    )
    assert fetcher.fetch("https://allowed.example/p").outcome == "ok"
    assert fetcher.fetch("https://restricted.example/p").outcome == "ok"
    assert fetcher.fetch("https://denied.example/p").outcome == "ok"
    assert [p["proxy"] for p in posted] == ["auto", "basic", "basic"]
    assert all(p["storeInCache"] is False for p in posted)


def test_benchmark_scrape_payload_disables_escalation_and_vendor_cache(tmp_path, monkeypatch):
    data_dir = _write_terms_dir(
        tmp_path,
        {"allowed.example": "permits", "restricted.example": "restricts", "denied.example": "forbids"},
    )
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    ok_payload = scrape_payload("https://allowed.example/board", ["markdown"], 4000, None)
    assert ok_payload["proxy"] == "auto"
    assert ok_payload["maxAge"] == 0
    assert ok_payload["storeInCache"] is False

    for url in ("https://restricted.example/board", "https://denied.example/board", "https://unknown.example/board"):
        payload = scrape_payload(url, ["markdown"], 4000, None)
        assert payload["proxy"] == "basic"
        assert payload["maxAge"] == 0
        assert payload["storeInCache"] is False


def test_empty_terms_register_under_data_dir_fails_closed_on_copy_store_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty {} source-terms.json under MODELSPEC_DATA_DIR must fail closed (A12/D2)."""
    data_dir = tmp_path / "data"
    (data_dir / "registry").mkdir(parents=True)
    (data_dir / "registry" / "source-terms.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    store_root = tmp_path / "store"
    store = CopyStore(store_root)
    with pytest.raises(TermsRegisterUnreadable):
        store.put(b"hello", source_url="https://unlisted.example/page")
    assert not store_root.exists()


def test_restricts_parent_blocks_proxy_escalation_on_child_subdomain() -> None:
    """NO_PROXY_ESCALATION_CLASSES: a restricts parent blocks proxy='auto' even on a permits child."""
    terms = {"parent.example": "restricts", "docs.parent.example": "permits"}
    assert allows_proxy_escalation("https://docs.parent.example/page", terms=terms) is False
    assert firecrawl_proxy_mode("https://docs.parent.example/page", terms=terms) == "basic"


def test_fetch_pricing_cli_sets_proxy_and_max_age_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scripts/fetch_pricing.py passes --proxy <mode> and --max-age 0 to firecrawl scrape."""
    import subprocess
    from scripts import fetch_pricing

    data_dir = _write_terms_dir(
        tmp_path,
        {
            "allowed.example": "permits",
            "restricted.example": "restricts",
        },
    )
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    cite_only_hosts.cache_clear()

    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"markdown": "ok", "metadata": {"sourceURL": cmd[2]}})
        )

    monkeypatch.setattr(fetch_pricing.subprocess, "run", fake_run)
    fetch_pricing.scrape_url("https://restricted.example/pricing", tmp_path / "r.md")
    fetch_pricing.scrape_url("https://allowed.example/pricing", tmp_path / "a.md")
    assert seen[0] == [
        "firecrawl", "scrape", "https://restricted.example/pricing",
        "--wait-for", "4000", "--only-main-content",
        "--proxy", "basic", "--max-age", "0", "--json",
    ]
    assert seen[1] == [
        "firecrawl", "scrape", "https://allowed.example/pricing",
        "--wait-for", "4000", "--only-main-content",
        "--proxy", "auto", "--max-age", "0", "--json",
    ]


def test_model_160_evidence_fetch_rendered_sends_proxy_max_age_and_no_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scripts/model_160_evidence.py sends proxy, maxAge=0, and storeInCache=False."""
    import io
    from scripts import model_160_evidence

    data_dir = _write_terms_dir(tmp_path, {"restricted.example": "restricts"})
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FIRECRAWL_API_KEY", "synthetic-test-key")
    cite_only_hosts.cache_clear()

    captured: list[dict] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, *, timeout):
        captured.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp(json.dumps({
            "data": {"markdown": "hello board", "metadata": {"sourceURL": "https://restricted.example/board"}}
        }).encode("utf-8"))

    monkeypatch.setattr("decision.retention.open_retained_source", fake_open)
    reg = model_160_evidence.Registry(CopyStore(tmp_path / "store"), rendered_cache=None)
    md, ref = reg.fetch_rendered("https://restricted.example/board")
    assert md == "hello board"
    assert ref.startswith("sha256:")
    assert len(captured) == 1
    assert captured[0]["proxy"] == "basic"
    assert captured[0]["maxAge"] == 0
    assert captured[0]["storeInCache"] is False
