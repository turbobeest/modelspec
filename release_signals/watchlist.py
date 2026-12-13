"""The official lab X accounts Grok Bot 1 watches, and the dispatch lane of a signal (MODEL-697).

`registry/grok-bot-accounts.yaml` lists, per catalogue lab, the lab's own X accounts and the
lab-published page that links each one. `load_watchlist` refuses any file that breaks its
rules, so a third-party, rumour or excluded account cannot be configured by accident.

`dispatch` classifies a queued signal into a lane. A Grok Bot post from a listed account whose
stated provider is that account's lab is `fast`: it is a lab announcing its own model. Anything
else is `standard`: an unlisted account, a provider the account does not belong to, or a release
watcher discovery (the six-hourly fallback net). The lane is routing metadata. It decides no
fact, and the signal's X URL stays a trigger only (A6): `Dispatch` carries the registry's own
handle and lab, never the post URL or any text from the post.

    python -m release_signals.watchlist check    # validate the registry (what CI runs)
    python -m release_signals.watchlist verify   # re-read every official page (network)
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml

from decision.excluded import excluded_publisher, excluded_sources
from release_signals.contract import (
    SIGNAL_ONLY_HOSTS,
    WATCH_PREFIX,
    X_HOSTS,
    ReleaseSignal,
    SignalError,
)

ROOT = Path(__file__).resolve().parents[1]
WATCHLIST = ROOT / "registry" / "grok-bot-accounts.yaml"
RELEASE_WATCH = ROOT / "registry" / "release-watch.yaml"
SCHEMA_VERSION = 1
#: X's own handle rule: 1 to 15 letters, digits or underscores.
HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
#: Where a lab's `official_page` may be (MODEL-697): the lab's own domains, and its own
#: organisations on GitHub and Hugging Face. A page anywhere else is refused, so a registry
#: edit alone cannot vouch for an account with an unrelated site. Every watchlisted lab needs an
#: entry here, added in this code where review sees it. Each site is one of: a domain whose
#: home page links the lab's account, or that `scripts.admission_drafter.LAB_HOSTS` names; a
#: GitHub organisation whose profile names the lab's account; or a Hugging Face organisation
#: that `registry/release-watch.yaml` registers for the lab (checked by a test). 2026-12-13.
LAB_SITES: dict[str, tuple[str, ...]] = {
    "openai": ("openai.com", "huggingface.co/openai"),
    "anthropic": ("anthropic.com", "claude.com"),
    "google": ("deepmind.google", "ai.google.dev", "cloud.google.com", "huggingface.co/google"),
    "xai": ("x.ai", "spacexsi.com", "github.com/xai-org"),
    "thinkingmachines": ("thinkingmachines.ai",),
    "reka": ("reka.ai",),
    "inception": ("inceptionlabs.ai",),
    "meta": ("llama.com", "ai.meta.com", "ai.developer.meta.com", "huggingface.co/meta-llama"),
    "mistral": ("mistral.ai", "huggingface.co/mistralai"),
    "deepseek": ("deepseek.com", "huggingface.co/deepseek-ai"),
    "Alibaba / Qwen Team": ("github.com/QwenLM", "huggingface.co/Qwen"),
    "moonshot": ("moonshot.ai", "huggingface.co/moonshotai"),
    "zhipu": ("github.com/zai-org", "huggingface.co/zai-org"),
    "minimax": ("minimax.io", "github.com/MiniMax-AI", "huggingface.co/MiniMaxAI"),
    "stepfun": ("stepfun.ai", "huggingface.co/stepfun-ai"),
    "xiaomi": ("github.com/XiaomiMiMo", "huggingface.co/XiaomiMiMo"),
    "cohere": ("cohere.com", "github.com/cohere-ai", "huggingface.co/CohereLabs"),
    "nvidia": ("nvidia.com", "huggingface.co/nvidia"),
    "allen-ai": ("allenai.org", "huggingface.co/allenai"),
    "liquid": ("liquid.ai", "github.com/Liquid4All", "huggingface.co/LiquidAI"),
    "black-forest-labs": ("bfl.ai", "huggingface.co/black-forest-labs"),
    "stability": ("stability.ai", "github.com/Stability-AI", "huggingface.co/stabilityai"),
    "ai21": ("ai21.com", "huggingface.co/ai21labs"),
    "nous-research": ("nousresearch.com", "github.com/NousResearch"),
    "upstage": ("upstage.ai", "github.com/UpstageAI"),
}
#: Hosts shared by many owners: a page there counts only under the lab's own organisation.
ORG_HOSTS = frozenset({"github.com", "huggingface.co"})
#: Accounts that post about model releases but are not a lab announcing its own model:
#: reporters, leakers, aggregators, leaderboards, platforms, product bots and people.
#: Casefolded. A handle here is refused wherever it is listed (S1 publishers are refused by
#: `decision.excluded` as well).
NOT_LAB_ACCOUNTS = frozenset(handle.casefold() for handle in (
    "grok", "ArtificialAnlys", "lmarena_ai", "arena", "OpenRouterAI",
    "huggingface", "_akhaliq", "testingcatalog", "btibor91", "legit_rumors", "kimmonismus",
    "rowancheung", "AiBreakfast", "chatgpt21", "apples_jimmy", "iruletheworldmo", "scaling01",
    "AndrewCurran_", "TheRundownAI", "OfficialLoganK", "sama", "elonmusk", "demishassabis",
    "ylecun", "karpathy", "swyx", "simonw", "OpenAIDevs", "claudeai", "ChatGPTapp",
))

Lane = Literal["fast", "standard"]
Channel = Literal["grok-bot", "release-watch"]


class WatchlistError(ValueError):
    """The watchlist registry breaks one of its rules."""


@dataclass(frozen=True)
class Account:
    handle: str
    lab: str
    official_page: str
    verified: str


@dataclass(frozen=True)
class Lab:
    lab: str
    names: tuple[str, ...]
    accounts: tuple[Account, ...]


@dataclass(frozen=True)
class Watchlist:
    revision: str
    labs: tuple[Lab, ...]

    @property
    def accounts(self) -> tuple[Account, ...]:
        return tuple(account for lab in self.labs for account in lab.accounts)

    def account(self, handle: str) -> Account | None:
        wanted = handle.casefold()
        return next((a for a in self.accounts if a.handle.casefold() == wanted), None)

    def lab(self, name: str) -> Lab:
        return next(lab for lab in self.labs if lab.lab == name)


@dataclass(frozen=True)
class Dispatch:
    """How a queued signal is routed. Trigger metadata only: never a fact, never evidence."""

    channel: Channel
    lane: Lane
    lab: str | None
    account: str | None
    reason: str
    #: A6. Fixed: what a trigger may be used for. Present so a reader cannot mistake it.
    trigger_only: bool = True

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def normalise(value: str) -> str:
    """`scripts.attribution.normalise`, without importing its HTTP client."""
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def watched_providers(path: Path = RELEASE_WATCH) -> frozenset[str]:
    """Every provider the release watcher names: page and Hub providers, OpenRouter's map."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    providers: set[str] = set()
    for source in raw.get("sources") or []:
        if source.get("provider"):
            providers.add(str(source["provider"]))
        providers.update(str(value) for value in (source.get("providers") or {}).values())
    return frozenset(providers)


def _day(value: object, where: str) -> str:
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise WatchlistError(f"{where} must be a YYYY-MM-DD date") from None


def on_lab_site(url: str, lab: str) -> bool:
    """True when `url` is on one of `lab`'s own domains, or under its own GitHub or Hugging
    Face organisation (`LAB_SITES`). Organisations compare case-insensitively."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    org = parsed.path.strip("/").split("/", 1)[0].casefold()
    for site in LAB_SITES.get(lab, ()):
        domain, _, owner = site.casefold().partition("/")
        if domain in ORG_HOSTS:
            if host == domain and owner and org == owner:
                return True
        elif host == domain or host.endswith("." + domain):
            return True
    return False


def _official_page(url: object, where: str) -> str:
    if not isinstance(url, str):
        raise WatchlistError(f"{where}: official_page must be an https URL")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise WatchlistError(f"{where}: official_page must be an https URL")
    if any(host == blocked or host.endswith("." + blocked) for blocked in SIGNAL_ONLY_HOSTS):
        raise WatchlistError(f"{where}: official_page cannot be on X; it is the lab's own page")
    if excluded_sources().url(url):
        raise WatchlistError(f"{where}: official_page is an excluded source (S1)")
    return url


def _keys(row: object, allowed: set[str], where: str) -> Mapping:
    if not isinstance(row, Mapping):
        raise WatchlistError(f"{where} must be a mapping")
    unknown, missing = set(row) - allowed, allowed - set(row)
    if unknown or missing:
        raise WatchlistError(f"{where}: unknown {sorted(unknown)}, missing {sorted(missing)}")
    return row


def parse_watchlist(raw: object, *, providers: Iterable[str]) -> Watchlist:
    """Validate a loaded registry against every rule in its header."""
    raw = _keys(raw, {"schema_version", "revision", "labs"}, "the watchlist")
    if raw["schema_version"] != SCHEMA_VERSION:
        raise WatchlistError(f"schema_version must be {SCHEMA_VERSION}")
    revision = _day(raw["revision"], "revision")
    known = frozenset(providers)
    labs: list[Lab] = []
    handles: set[str] = set()
    names: dict[str, str] = {}
    for index, row in enumerate(raw["labs"] or []):
        row = _keys(row, {"lab", "names", "accounts"}, f"labs[{index}]")
        lab = row["lab"]
        if not isinstance(lab, str) or lab not in known:
            raise WatchlistError(
                f"labs[{index}]: {lab!r} is not a provider registry/release-watch.yaml names")
        if any(existing.lab == lab for existing in labs):
            raise WatchlistError(f"{lab}: listed twice")
        if lab not in LAB_SITES:
            raise WatchlistError(f"{lab}: no lab sites are registered for it in LAB_SITES")
        spelled = row["names"]
        if not isinstance(spelled, list) or not spelled or not all(
                isinstance(name, str) and name.strip() == name and name for name in spelled):
            raise WatchlistError(f"{lab}: names must be a non-empty list of names")
        for name in (lab, *spelled):
            if excluded_publisher(name):
                raise WatchlistError(f"{lab}: {name!r} names an excluded publisher (S1)")
            owner = names.setdefault(normalise(name), lab)
            if owner != lab:
                raise WatchlistError(f"{lab}: name {name!r} already belongs to {owner}")
        accounts: list[Account] = []
        for position, entry in enumerate(row["accounts"] or []):
            where = f"{lab}.accounts[{position}]"
            entry = _keys(entry, {"handle", "official_page", "verified"}, where)
            handle = entry["handle"]
            if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
                raise WatchlistError(f"{where}: {handle!r} is not an X handle")
            if handle.casefold() in NOT_LAB_ACCOUNTS or excluded_publisher(handle):
                raise WatchlistError(f"{where}: @{handle} is not a lab's own account")
            if handle.casefold() in handles:
                raise WatchlistError(f"{where}: @{handle} is listed twice")
            handles.add(handle.casefold())
            page = _official_page(entry["official_page"], where)
            if not on_lab_site(page, lab):
                raise WatchlistError(
                    f"{where}: official_page is not on one of {lab}'s own sites (LAB_SITES)")
            accounts.append(Account(
                handle, lab, page,
                _day(entry["verified"], f"{where}.verified"),
            ))
        if not accounts:
            raise WatchlistError(f"{lab}: a lab needs at least one account")
        labs.append(Lab(lab, tuple(spelled), tuple(accounts)))
    if not labs:
        raise WatchlistError("the watchlist lists no lab")
    return Watchlist(revision, tuple(labs))


def load_watchlist(path: Path = WATCHLIST, *, release_watch: Path = RELEASE_WATCH) -> Watchlist:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return parse_watchlist(raw, providers=watched_providers(release_watch))


def x_account(url: str) -> str | None:
    """The handle of an X status URL, `https://x.com/<handle>/status/<digits>`; else None."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc not in X_HOSTS:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/status/[0-9]{1,25}/?", parsed.path)
    if match is None or match.group(1).casefold() in {"i", "home", "intent", "search"}:
        return None
    return match.group(1)


def dispatch(signal, watchlist: Watchlist | None = None) -> Dispatch:
    """The lane of one queued signal. Reads the URL only to find the account; keeps nothing of it.

    `watchlist` defaults to the registry, read only for a Grok Bot signal. A registry that cannot
    be read routes the signal to the standard lane: the lane never stops a signal being processed.
    CI validates the registry on every pull request, so this is a fallback, not a path.
    """
    if signal.signal_id.startswith(WATCH_PREFIX):
        return Dispatch("release-watch", "standard", None, None,
                        "a release watcher discovery: the six-hourly fallback net")
    if watchlist is None:
        try:
            watchlist = load_watchlist()
        except (OSError, WatchlistError, yaml.YAMLError):
            return Dispatch("grok-bot", "standard", None, None,
                            "the official lab watchlist could not be read")
    handle = x_account(signal.first_seen_url)
    account = watchlist.account(handle) if handle else None
    if account is None:
        return Dispatch("grok-bot", "standard", None, None,
                        "the post is not from an account on the official lab watchlist")
    lab = watchlist.lab(account.lab)
    if normalise(signal.provider) not in {normalise(name) for name in (lab.lab, *lab.names)}:
        return Dispatch("grok-bot", "standard", account.lab, account.handle,
                        "the stated provider is not the account's own lab")
    return Dispatch("grok-bot", "fast", account.lab, account.handle,
                    "an official lab account announcing its own model")


def lanes(pending: object, watchlist: Watchlist | None = None) -> dict[str, Lane]:
    """The lane of every queued signal in a `/v1/signals/pending` body, by signal ID.

    The release-signal matrix runs `fast` signals before `standard` ones, so this is `dispatch`
    itself, the rule the processor records, and not a guess from the signal ID. A row that does
    not parse is `standard`: the processor reports it, and the lane never stops a signal. An ID
    that appears twice is `fast` only if every row of it is. Re-checks keep their own slots and
    are not here. A body that is not the queue's shape is refused.
    """
    if not isinstance(pending, Mapping):
        raise WatchlistError("the pending work is not a JSON object")
    rows = pending.get("signals") or []
    if not isinstance(rows, list):
        raise WatchlistError("the pending signals are not a list")
    if watchlist is None:
        try:
            watchlist = load_watchlist()
        except (OSError, WatchlistError, yaml.YAMLError):
            watchlist = None  # dispatch's own fallback: every signal is standard
    found: dict[str, Lane] = {}
    for row in rows:
        signal_id = row.get("signal_id") if isinstance(row, Mapping) else None
        if not isinstance(signal_id, str):
            continue
        try:
            signal = ReleaseSignal.from_queue(row)
        except SignalError:
            lane: Lane = "standard"
        else:
            lane = "standard" if watchlist is None else dispatch(signal, watchlist).lane
        found[signal_id] = "fast" if lane == "fast" and found.get(signal_id, "fast") == "fast" \
            else "standard"
    return found


Fetch = Callable[[str], bytes]


def links_account(body: bytes, handle: str) -> bool:
    """True when a page links `https://x.com/<handle>` (or twitter.com), case-insensitively."""
    text = body.decode("utf-8", errors="replace")
    pattern = rf"(?:x|twitter)\.com/(?:#!/)?{re.escape(handle)}(?![A-Za-z0-9_])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


def verify(watchlist: Watchlist, fetch: Fetch) -> list[str]:
    """Problems found reading each official page: unreachable, or no link to the account."""
    problems = []
    for account in watchlist.accounts:
        try:
            body = fetch(account.official_page)
        except Exception as exc:  # noqa: BLE001 - every failure is a line in the report
            problems.append(f"@{account.handle}: {account.official_page} unreadable "
                            f"({type(exc).__name__})")
            continue
        if not links_account(body, account.handle):
            problems.append(f"@{account.handle}: {account.official_page} does not link it")
    return problems


def _http_fetch(url: str) -> bytes:
    import httpx

    with httpx.Client(follow_redirects=True, timeout=30, headers={
        "User-Agent": "ModelSpec-Watchlist-Check/1.0 (+https://modelspec.dev)",
    }) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "verify"))
    args = parser.parse_args(argv)
    watchlist = load_watchlist()
    if args.command == "check":
        print(f"revision {watchlist.revision}: {len(watchlist.accounts)} accounts, "
              f"{len(watchlist.labs)} labs")
        return 0
    problems = verify(watchlist, _http_fetch)
    for line in problems:
        print(line, file=sys.stderr)
    print(f"{len(watchlist.accounts) - len(problems)} of {len(watchlist.accounts)} accounts "
          "linked from their lab's own page")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
