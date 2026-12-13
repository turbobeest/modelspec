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
    LAB_SITES,
    NOT_LAB_ACCOUNTS,
    RELEASE_WATCH,
    WATCHLIST,
    Watchlist,
    WatchlistError,
    dispatch,
    lanes,
    links_account,
    load_watchlist,
    on_lab_site,
    parse_watchlist,
    verify,
    watched_providers,
    x_account,
)
from scripts import process_release_signals as processor
from scripts import release_signal_lanes, release_watch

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
    assert all(on_lab_site(account.official_page, account.lab)
               for account in watchlist.accounts)


def test_the_registry_carries_no_tier() -> None:
    """No unapproved taxonomy: a lab row is its id, its names and its accounts."""
    assert all(set(row) == {"lab", "names", "accounts"} for row in _raw()["labs"])
    assert "tier" not in WATCHLIST.read_text(encoding="utf-8")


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
    "a tier": lambda raw: raw["labs"][0].update(tier="frontier"),
    "unrelated site": lambda raw: _first_account(raw).update(
        official_page="https://example.com/openai-fans"),
    "lookalike domain": lambda raw: _first_account(raw).update(
        official_page="https://openai.com.example.net/"),
    "suffix lookalike": lambda raw: _first_account(raw).update(
        official_page="https://notopenai.com/"),
    "another lab's site": lambda raw: _first_account(raw).update(
        official_page="https://www.anthropic.com/"),
    "someone else's github org": lambda raw: _first_account(raw).update(
        official_page="https://github.com/openai-fan-club"),
    "bare github": lambda raw: _first_account(raw).update(official_page="https://github.com/"),
    "another lab's hugging face org": lambda raw: _first_account(raw).update(
        official_page="https://huggingface.co/mistralai"),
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


def test_an_unrelated_official_page_is_refused_by_name() -> None:
    raw = _mutated(lambda raw: _first_account(raw).update(official_page="https://example.com/"))

    with pytest.raises(WatchlistError, match="not on one of openai's own sites"):
        _parse(raw)


def test_a_lab_with_no_registered_sites_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(LAB_SITES, "openai")

    with pytest.raises(WatchlistError, match="no lab sites are registered"):
        _parse(_raw())


@pytest.mark.parametrize(("url", "lab", "expected"), [
    ("https://openai.com/", "openai", True),
    ("https://www.openai.com/index", "openai", True),
    ("https://docs.ai21.com/", "ai21", True),
    ("https://github.com/xai-org", "xai", True),
    ("https://github.com/XAI-ORG/grok-1", "xai", True),
    ("https://huggingface.co/Qwen", "Alibaba / Qwen Team", True),
    ("https://openai.com.example.net/", "openai", False),
    ("https://notopenai.com/", "openai", False),
    ("https://github.com/xai-org-fans", "xai", False),
    ("https://github.com/", "xai", False),
    ("https://gist.github.com/xai-org", "xai", False),
    ("https://huggingface.co/Qwen", "openai", False),
    ("https://openai.com/", "no-such-lab", False),
])
def test_on_lab_site(url: str, lab: str, expected: bool) -> None:
    assert on_lab_site(url, lab) is expected


def test_the_lab_sites_agree_with_the_registries_that_already_name_them() -> None:
    """Hugging Face orgs are the release watcher's; every first-party host code names is in."""
    from release_signals.pipeline import registered_huggingface_orgs
    from scripts.admission_drafter import LAB_HOSTS

    assert {lab.lab for lab in load_watchlist().labs} <= set(LAB_SITES)
    assert set(LAB_SITES) <= watched_providers()
    for lab, sites in LAB_SITES.items():
        orgs = {site.split("/", 1)[1].casefold() for site in sites
                if site.startswith("huggingface.co/")}
        assert orgs == set(registered_huggingface_orgs(ROOT, lab)), lab
        assert set(LAB_HOSTS.get(lab, ())) <= set(sites), lab
        for site in sites:
            host, _, org = site.partition("/")
            assert host not in {"x.com", "twitter.com", "t.co"}
            assert not any(host == removed or host.endswith("." + removed)
                           for removed in REMOVED_HOSTS)
            assert bool(org) == (host in {"github.com", "huggingface.co"}), site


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


def _row(signal_id: str, url: str = POST, provider: str = "OpenAI") -> dict:
    return _signal(url=url, provider=provider, signal_id=signal_id).to_dict()


def test_lanes_are_dispatch_for_every_queued_signal() -> None:
    pending = {"signals": [
        _row("grok-1"),
        _row("grok-2", provider="Anthropic"),
        _row("grok-3", url="https://x.com/someone/status/1900000000000000001"),
        _row("watch:openai-news:orbit-2", url="https://openai.com/index/orbit-2/"),
    ], "rechecks": [{"day": 1, "signal": _row("grok-r")}]}

    assert lanes(pending) == {"grok-1": "fast", "grok-2": "standard", "grok-3": "standard",
                              "watch:openai-news:orbit-2": "standard"}


def test_an_id_queued_twice_is_fast_only_if_every_row_is() -> None:
    pending = {"signals": [_row("grok-1"), _row("grok-1", provider="Anthropic"), _row("grok-2"),
                           _row("grok-2")]}

    assert lanes(pending) == {"grok-1": "standard", "grok-2": "fast"}


def test_a_row_that_does_not_parse_is_standard_and_one_without_an_id_is_skipped() -> None:
    broken = {**_row("grok-1"), "confidence": "high"}
    pending = {"signals": [broken, {"provider": "OpenAI"}, "grok-2", _row("grok-3")]}

    assert lanes(pending) == {"grok-1": "standard", "grok-3": "fast"}


def test_an_unreadable_registry_makes_every_lane_standard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from release_signals import watchlist

    def unreadable():
        raise OSError("gone")

    monkeypatch.setattr(watchlist, "load_watchlist", unreadable)

    assert lanes({"signals": [_row("grok-1")]}) == {"grok-1": "standard"}


@pytest.mark.parametrize("body", [[], "signals", None, {"signals": {"grok-1": {}}}])
def test_a_body_that_is_not_the_queue_shape_is_refused(body) -> None:
    with pytest.raises(WatchlistError):
        lanes(body)


@pytest.mark.parametrize("body", ["{", '{"signals": {"x": 1}}', '["private-fixture-content"]'])
def test_the_lane_script_refuses_a_malformed_body_without_echoing_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str,
) -> None:
    (tmp_path / "pending.json").write_text(body, encoding="utf-8")

    status = release_signal_lanes.main([str(tmp_path / "pending.json"),
                                        str(tmp_path / "lanes.json")])

    captured = capsys.readouterr()
    assert status == 1
    assert not (tmp_path / "lanes.json").exists()
    assert "private-fixture-content" not in captured.out + captured.err
    assert captured.err.startswith("the pending work is malformed")


def test_the_lane_script_writes_the_lanes_and_prints_only_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    pending = {"signals": [_row("grok-1"), _row("grok-2", provider="Anthropic")]}
    (tmp_path / "pending.json").write_text(json.dumps(pending), encoding="utf-8")

    status = release_signal_lanes.main([str(tmp_path / "pending.json"),
                                        str(tmp_path / "lanes.json")])

    assert status == 0
    assert json.loads((tmp_path / "lanes.json").read_text()) == {"grok-1": "fast",
                                                                 "grok-2": "standard"}
    assert capsys.readouterr().out == "1 fast, 1 standard\n"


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


def test_the_attach_path_names_the_lane_and_not_the_post(tmp_path: Path) -> None:
    """A signal attached to an open card PR reports its lane, like a processed one."""
    from tests import test_release_signal_attach as attach
    from tests.test_release_signals import _write_card

    _write_card(tmp_path / "engine", "openai", "orbit-1", display="Orbit 1", version="orbit-1")
    attach._pending(tmp_path, {"signals": [_signal().to_dict()], "rechecks": []})
    card = "models/openai/orbit-2.md"

    done, outputs = attach._attach(
        tmp_path, signal_id=_signal().signal_id,
        pages=[[attach._open_pr(title="data: add or identify openai/orbit-2 (MODEL-113)")]],
        files={9002: [[card]]},
    )

    assert done.returncode == 0, done.stderr
    assert outputs == {"pr_url": attach.PR_URL}
    written = (tmp_path / "result.json").read_text(encoding="utf-8")
    result = json.loads(written)
    assert result["status"] == "attached"
    assert result["dispatch"] == {
        "channel": "grok-bot", "lane": "fast", "lab": "openai", "account": "OpenAI",
        "reason": "an official lab account announcing its own model", "trigger_only": True,
    }
    assert POST not in written and "x.com" not in written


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
