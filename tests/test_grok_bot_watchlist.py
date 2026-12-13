"""The official lab X watchlist and the dispatch lane of a release signal (MODEL-697).

Two promises are held here. The watchlist names only labs' own accounts: no reporters,
aggregators, platforms, people or excluded publishers (S1), each backed by a page the lab
publishes. And an X post stays a trigger (A6): its URL reaches no card, offering, source,
evidence row or stored result, and the lane metadata never carries it.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from decision.excluded import PUBLISHER_NAMES, REMOVED_HOSTS
from release_signals.contract import ReleaseSignal
from release_signals.pipeline import FetchResult, clear_catalogue_cache, draft_signal
from release_signals.watchlist import (
    NOT_LAB_ACCOUNTS,
    RELEASE_WATCH,
    WATCHLIST,
    Watchlist,
    WatchlistError,
    dispatch,
    links_account,
    load_watchlist,
    parse_watchlist,
    verify,
    watched_providers,
    x_account,
)
from scripts import process_release_signals as processor
from scripts import release_watch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "release_signals"
POST = "https://x.com/OpenAI/status/1900000000000000001"


@pytest.fixture(autouse=True)
def _fresh_catalogue() -> None:
    clear_catalogue_cache()


def _raw() -> dict:
    return yaml.safe_load(WATCHLIST.read_text(encoding="utf-8"))


def _parse(raw: dict) -> Watchlist:
    return parse_watchlist(raw, providers=watched_providers())


def _signal(url: str = POST, provider: str = "OpenAI", signal_id: str = "grok-20261213-1"):
    return ReleaseSignal.from_queue({
        "model_name": "Orbit 2", "provider": provider, "first_seen_url": url,
        "timestamp": "2026-12-13T10:00:00Z", "confidence": 0.95, "signal_id": signal_id,
    })


# ── the registry ────────────────────────────────────────────────────────────

def test_the_registry_loads_and_names_only_watched_labs() -> None:
    watchlist = load_watchlist()
    providers = watched_providers()

    assert watchlist.revision == str(_raw()["revision"])
    assert len(watchlist.accounts) >= 20
    assert {lab.lab for lab in watchlist.labs} <= providers
    assert {lab.tier for lab in watchlist.labs} == {"frontier", "open-weight"}


def test_every_account_is_a_lab_account_with_a_lab_page() -> None:
    for account in load_watchlist().accounts:
        assert account.handle.casefold() not in NOT_LAB_ACCOUNTS
        assert account.official_page.startswith("https://")
        host = account.official_page.split("/")[2]
        assert host not in {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}
        assert not any(host.endswith(removed) for removed in REMOVED_HOSTS)
        assert date.fromisoformat(account.verified) <= date.today()


def test_the_registry_is_not_private_data_and_is_not_a_source_register() -> None:
    from pipeline.data_source import is_data_path

    assert not is_data_path("registry/grok-bot-accounts.yaml")
    sources = (ROOT / "registry" / "sources.yaml")
    if sources.exists():
        assert "grok-bot-accounts" not in sources.read_text(encoding="utf-8")


def test_the_watcher_providers_come_from_its_own_registry() -> None:
    providers = watched_providers(RELEASE_WATCH)

    assert {"openai", "anthropic", "google", "xai", "meta"} <= providers


def _mutated(change) -> dict:
    raw = copy.deepcopy(_raw())
    change(raw)
    return raw


def _first_account(raw: dict) -> dict:
    return raw["labs"][0]["accounts"][0]


MUTATIONS = {
    "schema version": lambda raw: raw.update(schema_version=2),
    "unknown top key": lambda raw: raw.update(notes="x"),
    "unknown lab key": lambda raw: raw["labs"][0].update(rumours=True),
    "unknown account key": lambda raw: _first_account(raw).update(followers=1),
    "unwatched lab": lambda raw: raw["labs"][0].update(lab="not-a-watched-lab"),
    "bad tier": lambda raw: raw["labs"][0].update(tier="rumour"),
    "bad handle": lambda raw: _first_account(raw).update(handle="not a handle"),
    "long handle": lambda raw: _first_account(raw).update(handle="a" * 16),
    "reporter": lambda raw: _first_account(raw).update(handle="testingcatalog"),
    "aggregator": lambda raw: _first_account(raw).update(handle="OpenRouterAI"),
    "leaderboard": lambda raw: _first_account(raw).update(handle="lmarena_ai"),
    "a person": lambda raw: _first_account(raw).update(handle="sama"),
    "product bot": lambda raw: _first_account(raw).update(handle="grok"),
    "excluded publisher handle": lambda raw: _first_account(raw).update(
        handle=PUBLISHER_NAMES[1]),
    "excluded publisher name": lambda raw: raw["labs"][0]["names"].append(
        PUBLISHER_NAMES[0].title()),
    "page on X": lambda raw: _first_account(raw).update(
        official_page="https://x.com/OpenAI"),
    "page on twitter": lambda raw: _first_account(raw).update(
        official_page="https://mobile.twitter.com/OpenAI"),
    "page on an excluded host": lambda raw: _first_account(raw).update(
        official_page=f"https://{REMOVED_HOSTS[0]}/"),
    "plain http page": lambda raw: _first_account(raw).update(
        official_page="http://openai.com/"),
    "bad verified date": lambda raw: _first_account(raw).update(verified="last week"),
    "duplicate handle": lambda raw: raw["labs"][1]["accounts"].append(
        {**_first_account(raw), "handle": _first_account(raw)["handle"].upper()}),
    "duplicate lab": lambda raw: raw["labs"].append(copy.deepcopy(raw["labs"][0])),
    "shared name": lambda raw: raw["labs"][1]["names"].append(raw["labs"][0]["names"][0]),
    "no accounts": lambda raw: raw["labs"][0].update(accounts=[]),
    "no names": lambda raw: raw["labs"][0].update(names=[]),
    "no labs": lambda raw: raw.update(labs=[]),
}


@pytest.mark.parametrize("mutation", sorted(MUTATIONS))
def test_a_watchlist_that_breaks_a_rule_is_refused(mutation: str) -> None:
    with pytest.raises(WatchlistError):
        _parse(_mutated(MUTATIONS[mutation]))


def test_the_unmutated_registry_passes_the_same_parser() -> None:
    assert _parse(_raw()).accounts == load_watchlist().accounts


# ── reading an X URL for its account, and nothing else ──────────────────────

@pytest.mark.parametrize(("url", "handle"), [
    (POST, "OpenAI"),
    ("https://twitter.com/AnthropicAI/status/123", "AnthropicAI"),
    ("https://www.x.com/GoogleDeepMind/status/9/", "GoogleDeepMind"),
    ("https://x.com/i/status/123", None),
    ("https://x.com/OpenAI", None),
    ("https://x.com/OpenAI/status/123/photo/1", None),
    ("http://x.com/OpenAI/status/123", None),
    ("https://xx.com/OpenAI/status/123", None),
    ("https://openai.com/OpenAI/status/123", None),
    ("https://x.com/OpenAI/status/12a", None),
])
def test_x_account_reads_only_a_status_url(url: str, handle: str | None) -> None:
    assert x_account(url) == handle


# ── the dispatch lane ───────────────────────────────────────────────────────

def test_an_official_account_announcing_its_own_model_is_the_fast_lane() -> None:
    lane = dispatch(_signal(), load_watchlist())

    assert (lane.channel, lane.lane, lane.lab, lane.account) == (
        "grok-bot", "fast", "openai", "OpenAI")
    assert lane.trigger_only is True


def test_a_listed_account_naming_another_lab_is_the_standard_lane() -> None:
    lane = dispatch(_signal(provider="Anthropic"), load_watchlist())

    assert (lane.lane, lane.lab, lane.account) == ("standard", "openai", "OpenAI")


@pytest.mark.parametrize("url", [
    "https://x.com/testingcatalog/status/1900000000000000001",
    "https://x.com/someone/status/1900000000000000001",
])
def test_an_unlisted_account_is_the_standard_lane(url: str) -> None:
    lane = dispatch(_signal(url=url), load_watchlist())

    assert (lane.channel, lane.lane, lane.lab, lane.account) == (
        "grok-bot", "standard", None, None)


def test_a_watcher_discovery_is_the_standard_lane_without_reading_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("release_signals.watchlist.load_watchlist",
                        lambda: pytest.fail("a watcher discovery reads no registry"))
    discovered = _signal(url="https://openai.com/index/orbit-2/",
                         signal_id="watch:openai-news:orbit-2")

    lane = dispatch(discovered)

    assert (lane.channel, lane.lane) == ("release-watch", "standard")


def test_an_unreadable_registry_routes_to_the_standard_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from release_signals import watchlist

    monkeypatch.setattr(watchlist, "load_watchlist",
                        lambda: watchlist.parse_watchlist({}, providers=()))

    lane = dispatch(_signal())

    assert (lane.lane, lane.account) == ("standard", None)


@pytest.mark.parametrize("signal", [
    _signal(),
    _signal(provider="Anthropic"),
    _signal(url="https://x.com/someone/status/1900000000000000001"),
])
def test_the_lane_never_carries_the_post(signal) -> None:
    """A6: the dispatch record names the registry's handle and lab, never the post."""
    text = json.dumps(dispatch(signal, load_watchlist()).to_dict())

    assert "x.com" not in text and "twitter" not in text
    assert "status" not in text and "1900000000000000001" not in text
    assert set(json.loads(text)) == {
        "channel", "lane", "lab", "account", "reason", "trigger_only"}


# ── checking the registry against the labs' own pages ───────────────────────

def test_links_account_matches_the_whole_handle_only() -> None:
    body = b'<a href="https://x.com/OpenAIDevs">devs</a> <a href="https://twitter.com/#!/cohere">'

    assert not links_account(body, "OpenAI")
    assert links_account(body, "OpenAIDevs")
    assert links_account(body, "Cohere")


def test_verify_reports_an_unreadable_page_and_a_page_without_the_link() -> None:
    watchlist = load_watchlist()
    first, second, *rest = watchlist.accounts

    def fetch(url: str) -> bytes:
        if url == first.official_page:
            raise OSError("offline")
        if url == second.official_page:
            return b"<html>no links here</html>"
        return " ".join(f"https://x.com/{a.handle}" for a in watchlist.accounts).encode()

    problems = verify(watchlist, fetch)

    assert problems == [
        f"@{first.handle}: {first.official_page} unreadable (OSError)",
        f"@{second.handle}: {second.official_page} does not link it",
    ]


# ── where the lane is reported ──────────────────────────────────────────────

def test_the_watcher_report_names_each_discovery_lane() -> None:
    discovered = _signal(url="https://openai.com/index/orbit-2/",
                         signal_id="watch:openai-news:orbit-2")

    result = release_watch.report([], [discovered], None, datetime(2026, 12, 13, tzinfo=UTC))

    assert result["dispatch"] == [{
        "signal_id": "watch:openai-news:orbit-2", "channel": "release-watch",
        "lane": "standard", "lab": None, "account": None,
        "reason": "a release watcher discovery: the six-hourly fallback net",
        "trigger_only": True,
    }]


def test_the_processor_result_names_the_lane_and_not_the_post(tmp_path: Path) -> None:
    pending = tmp_path / "pending.json"
    result_path = tmp_path / "result.json"
    row = _signal().to_dict()
    pending.write_text(json.dumps({"rechecks": [{
        "day": 1, "due": "2026-12-14", "pr_url": "https://github.com/example/repo/pull/1",
        "signal": row,
    }]}))

    result = processor.process(
        pending, result_path, root=tmp_path, signal_id=row["signal_id"], recheck_day=1,
        closed_unmerged_pr="https://github.com/example/repo/pull/1",
    )

    assert result["dispatch"]["lane"] == "fast"
    assert result["dispatch"]["account"] == "OpenAI"
    assert POST not in json.dumps(result)
    assert POST not in result_path.read_text(encoding="utf-8")


# ── the Worker never stores an X URL as a result ────────────────────────────

@pytest.fixture
def signals_service():
    spec = importlib.util.spec_from_file_location(
        "modelspec_watchlist_signals_service",
        ROOT / "api" / "worker" / "src" / "signals_service.py",
    )
    service = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = service
    spec.loader.exec_module(service)
    return service


class _KV:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.calls: list[str] = []

    async def get(self, key: str) -> str | None:
        self.calls.append("get")
        return self.rows.get(key)

    async def put(self, key: str, value: str, **_options: object) -> None:
        self.calls.append("put")
        self.rows[key] = value

    async def delete(self, key: str) -> None:
        self.calls.append("delete")
        self.rows.pop(key, None)

    async def list(self, options: dict[str, str]) -> dict[str, object]:
        self.calls.append("list")
        return {"keys": [{"name": key} for key in self.rows if key.startswith(options["prefix"])]}


@pytest.mark.parametrize("pr_url", [
    POST,
    "https://twitter.com/OpenAI/status/1",
    "https://mobile.twitter.com/OpenAI/status/1",
    "https://t.co/abcdef",
    "https://www.x.com/OpenAI/status/1",
])
def test_an_acknowledgement_cannot_store_an_x_url(signals_service, pr_url: str) -> None:
    kv = _KV()

    result = asyncio.run(signals_service.acknowledge(
        authorization="Bearer read-secret", read_key="read-secret", kv=kv,
        payload={"signal_id": "grok-20261213-1", "result": "new", "pr_url": pr_url},
        today=date(2026, 12, 13),
    ))

    assert result.status == 400
    assert result.body["error"]["code"] == "invalid_request"
    assert kv.calls == []


def test_a_pull_request_url_still_passes_the_acknowledgement_check(signals_service) -> None:
    kv = _KV()

    result = asyncio.run(signals_service.acknowledge(
        authorization="Bearer read-secret", read_key="read-secret", kv=kv,
        payload={"signal_id": "grok-20261213-1", "result": "new",
                 "pr_url": "https://github.com/example/repo/pull/1"},
        today=date(2026, 12, 13),
    ))

    # Past the request check and on to the store, which holds no such signal.
    assert (result.status, result.body["error"]["code"]) == (404, "signal_not_found")
    assert kv.calls


def test_the_recheck_schedule_stays_one_seven_and_thirty_days(signals_service) -> None:
    assert signals_service.RECHECK_DAYS == (1, 7, 30)


# ── end to end: a fast-lane post leaves no trace in what is written ─────────

def test_a_fast_lane_draft_writes_no_x_url_anywhere(tmp_path: Path) -> None:
    card = tmp_path / "models" / "acme" / "orbit-1.md"
    card.parent.mkdir(parents=True)
    card.write_text("---\nmodel_id: acme/orbit-1\ndisplay_name: Orbit 1\nprovider: acme\n"
                    "provider_display: Acme\nversion: orbit-1\n---\n", encoding="utf-8")
    primary = "https://acme.example/models"
    models_dev = "https://models.dev/api.json"
    replies = {
        models_dev: FetchResult(models_dev, (FIXTURES / "models-dev-production.json")
                                .read_bytes(), "application/json"),
        primary: FetchResult(primary, (FIXTURES / "acme-orbit.html").read_bytes(), "text/html"),
    }
    fetched: list[str] = []

    def fetch(url: str) -> FetchResult:
        fetched.append(url)
        return replies[url]

    post = "https://x.com/acme/status/1900000000000000001"
    result = draft_signal(
        _signal(url=post, provider="Acme"), root=tmp_path, fetch=fetch,
        read_date=date(2026, 9, 26), models_dev_url=models_dev,
        source_cache=tmp_path / "source-copies",
    )

    assert result.card_path is not None
    assert all("x.com" not in url for url in fetched)
    assert all("x.com" not in url for url in result.evidence_urls)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            text = path.read_bytes()
            assert b"x.com" not in text and b"1900000000000000001" not in text, path
