"""Where a lab publishes, the words of a search limited to it, and the verdict on each address
a search returns (MODEL-645). Pure functions: nothing here touches the network.

A lab's locations come from the registered sources it publishes: a whole host that no other
publisher uses, or on a shared host the path prefix the lab owns there. ``judge`` reads each
address with the engine's own URL parser (``decision.retention.canonical_host``) and keeps as
a candidate only an address inside one of the lab's locations.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from pydantic import HttpUrl, ValidationError

from decision.excluded import ExcludedSources
from decision.model import Source
from decision.retention import canonical_host, is_classified
from scripts.fill_loop.config import Config
from scripts.fill_loop.limits import MAX_PAGES_PER_RUNG

LAB_KINDS = ("lab_documentation", "lab_announcement")
DECISIONS = ("candidate", "known", "skipped")
SKIP_REASONS = ("excluded_source", "new_host", "host_unclassed", "not_lab_authored",
                "over_rung_limit")

_DEFAULT_PORT = {"http": 80, "https": 443}
# Every character a search engine may read as a double quote, ASCII or typographic.
_QUOTES = re.compile('["“”„‟″‶＂]')
_LAB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A lab id that is one of these words, in any letter case, would join or negate the words
# beside it in a query.
_OPERATORS = frozenset({"AND", "OR", "NOT"})
# An encoded slash or backslash: a server may read it as a separator, so the path's segments
# are not what they seem.
_ENCODED_SEPARATOR = re.compile("%(2f|5c)", re.IGNORECASE)
_ESCAPE = re.compile("%([0-9A-Fa-f]{2})")
_STRAY_PERCENT = re.compile("%(?![0-9A-Fa-f]{2})")
# RFC 3986, 2.3: the characters whose escape names the same page as the character itself.
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


@dataclass(frozen=True)
class Location:
    host: str
    prefix: str  # "/" is the whole host; else "/<segment>/" ending in "/"


@dataclass(frozen=True)
class Verdict:
    address: str
    host: str
    classed: bool
    decision: str  # one of DECISIONS
    reason: str | None  # one of SKIP_REASONS, on "skipped" only
    source_id: str | None  # on "known" only


@dataclass(frozen=True)
class _Address:
    host: str
    path: str
    default_port: bool
    # The page, whatever the spelling of its scheme, host, fragment or last slash, with or
    # without an empty query, and with an unreserved character written as itself or escaped.
    key: str


def _unescaped(text: str) -> str:
    """``text`` with each percent-escape of an unreserved character decoded; every other
    escape stays as written. A text holding a ``%`` that begins no escape is returned as
    written: decoding beside it could spell an escape the address never held."""
    if _STRAY_PERCENT.search(text):
        return text

    def decoded(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else match.group(0)

    return _ESCAPE.sub(decoded, text)


def _read(address: object) -> _Address | None:
    """``address`` as the engine reads it; None for one that is not a plain HTTP(S) URL
    with a host and no user information, or whose host an RFC 3986 reader (``urlsplit``,
    the excluded-source guard's) would read otherwise. In ``key`` alone an empty query is no
    query, and an escape of an unreserved character in the path or the query is decoded."""
    try:
        host = canonical_host(address)
        split = urlsplit(str(address))
    except ValueError:
        return None
    if host is None or "@" in split.netloc:
        return None
    if (split.hostname or "").lower().rstrip(".") != host:
        return None
    try:
        url = HttpUrl(str(address))
    except ValidationError:
        return None
    path = url.path or "/"
    default = url.port == _DEFAULT_PORT[url.scheme]
    page = _unescaped(path[:-1] if path.endswith("/") else path)
    key = (f"{url.scheme}://{host}{'' if default else f':{url.port}'}{page}"
           f"{'?' + _unescaped(url.query) if url.query else ''}")
    return _Address(host, path, default, key)


def _loose_host(address: str) -> str:
    """The host to show for an address ``_read`` refuses."""
    try:
        return (urlsplit(address).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _publishers(sources: Mapping[str, Source]) -> dict[str, set[str]]:
    """Host -> the named publishers of its registered rows; a row with none names nobody."""
    out: dict[str, set[str]] = {}
    for row in sources.values():
        read = _read(str(row.url))
        if read is not None and row.publisher:
            out.setdefault(read.host, set()).add(row.publisher)
    return out


def _shared(host: str, config: Config) -> str | None:
    """The shared host that ``host`` is, or is a subdomain of (the longest such); None when it
    is none. A subdomain takes its shared host's rules, so it is never a whole-host location."""
    found = [shared for shared in config.shared_hosts
             if host == shared or host.endswith("." + shared)]
    return max(found, key=len) if found else None


def _shared_prefix(read: _Address, config: Config) -> str | None:
    """The prefix a lab would own on a shared host for this address; None when the host
    gives no lab a segment, the path has too few, or the first is never a lab's or holds a
    percent-escape (which could spell one that is)."""
    shared = _shared(read.host, config)
    n = config.shared_hosts[shared]
    segments = read.path.split("/")[1:1 + n]
    if not n or len(segments) != n or not all(segments):
        return None
    if "%" in segments[0] or segments[0].lower() in config.not_lab_segments.get(
            shared, frozenset()):
        return None
    return "/" + "/".join(segments) + "/"


def _prefix_publishers(sources: Mapping[str, Source],
                       config: Config) -> dict[tuple[str, str], dict[str, set[str]]]:
    """(shared host, lower-cased prefix) -> each spelling of the prefix -> its rows' named
    publishers. The host is the shared host itself, whichever subdomain of it a row names, so
    one prefix is one key under every spelling of the host. Case is folded here because some
    shared hosts ignore it."""
    out: dict[tuple[str, str], dict[str, set[str]]] = {}
    for row in sources.values():
        read = _read(str(row.url))
        if read is None or not row.publisher:
            continue
        shared = _shared(read.host, config)
        if shared is None:
            continue
        prefix = _shared_prefix(read, config)
        if prefix is not None:
            out.setdefault((shared, prefix.lower()), {}).setdefault(
                prefix, set()).add(row.publisher)
    return out


def _unruled(spellings: Mapping[str, set[str]]) -> bool:
    return len(set().union(*spellings.values())) > 1


def locations(sources: Mapping[str, Source], lab: str, config: Config) -> tuple[Location, ...]:
    """The places ``lab`` publishes, from its registered rows of a kind in ``LAB_KINDS``,
    sorted. A host with no terms class is kept; ``classed`` leaves it out. An empty ``lab``
    has none: a row whose publisher is empty names nobody."""
    if not lab:
        return ()
    publishers = _publishers(sources)
    prefixes = _prefix_publishers(sources, config)
    found: set[Location] = set()
    for row in sources.values():
        if row.publisher != lab or row.kind not in LAB_KINDS:
            continue
        read = _read(str(row.url))
        if read is None:
            continue
        shared = _shared(read.host, config)
        if shared is not None:
            prefix = _shared_prefix(read, config)
            if prefix is not None and not _unruled(prefixes[(shared, prefix.lower())]):
                found.add(Location(read.host, prefix))
        elif len(publishers[read.host]) == 1:
            found.add(Location(read.host, "/"))
    return tuple(sorted(found, key=lambda loc: (loc.host, loc.prefix)))


def unruled_hosts(sources: Mapping[str, Source], config: Config) -> tuple[str, ...]:
    """Hosts that rows of more than one publisher use and no shared-host rule names, sorted."""
    return tuple(sorted(host for host, publishers in _publishers(sources).items()
                        if len(publishers) > 1 and _shared(host, config) is None))


def unruled_prefixes(sources: Mapping[str, Source], config: Config) -> tuple[Location, ...]:
    """Prefixes on a shared host that rows of more than one named publisher give, compared
    without regard to case or to the subdomain of the shared host a row names; each spelling
    of the prefix is listed under the shared host, sorted. They are nobody's location."""
    return tuple(sorted(
        (Location(host, prefix)
         for (host, _folded), spellings in _prefix_publishers(sources, config).items()
         if _unruled(spellings) for prefix in spellings),
        key=lambda loc: (loc.host, loc.prefix)))


def classed(locs: Sequence[Location], classified: frozenset[str]) -> tuple[Location, ...]:
    """The locations whose host carries a terms class: the ones a search may be limited to."""
    return tuple(loc for loc in locs if is_classified(loc.host, classified))


def site_terms(locs: Sequence[Location]) -> str:
    """``site:a`` for one location, ``(site:a OR site:b/org)`` for several."""
    if not locs:
        raise ValueError("a site-limited search needs a location")
    terms = [f"site:{loc.host}{loc.prefix.rstrip('/')}" for loc in locs]
    return terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")"


def query(template: str, *, name: str, lab: str, locs: Sequence[Location] | None) -> str:
    """The search words: ``template`` with the name as a quoted phrase, then the site terms
    when ``locs`` is given (``None`` is the discovery search).

    The name is data: its quotes are removed, so it cannot close its phrase, and its
    whitespace and control characters are folded to single spaces. The template must quote
    every ``{name}``, and a lab id is a plain slug that is not ``AND``, ``OR`` or ``NOT`` in
    any letter case, so neither can add search syntax."""
    if "{name}" not in template or template.count("{name}") != template.count('"{name}"'):
        raise ValueError("the template quotes every {name}")
    if not _LAB.fullmatch(lab):
        raise ValueError("a lab id is letters, digits, '.', '_' and '-'")
    if lab.upper() in _OPERATORS:
        raise ValueError("a lab id is not AND, OR or NOT")
    phrase = " ".join("".join(ch if ch.isprintable() else " "
                              for ch in _QUOTES.sub(" ", name)).split())
    if not phrase:
        raise ValueError("the name has no words")
    text = template.format(name=phrase, lab=lab)
    return text if locs is None else f"{text} {site_terms(locs)}"


def _inside(read: _Address, loc: Location) -> bool:
    if read.host != loc.host or not read.default_port:
        return False
    return loc.prefix == "/" or read.path.startswith(loc.prefix) or read.path == loc.prefix[:-1]


def _never(path: str, never_paths: Sequence[str]) -> bool:
    """Whether a path is one no lab authors, also when percent-encoded or re-cased (a false
    skip is the safe side), or holds an encoded slash or backslash. A never-path ending in
    ``/`` matches its segment as the path's last one too."""
    if _ENCODED_SEPARATOR.search(path):
        return True
    path += "/"
    decoded = unquote(path).casefold()
    return any(never in path or never.casefold() in decoded for never in never_paths)


def judge(addresses: Sequence[str], *, locs: Sequence[Location], sources: Mapping[str, Source],
          classified: frozenset[str], config: Config,
          guard: ExcludedSources) -> tuple[Verdict, ...]:
    """The verdict on each address, in order: excluded, outside every location, on an
    unclassed location, on a path never lab-authored, a registered page, else a candidate;
    past ``MAX_PAGES_PER_RUNG`` registered pages and candidates, the rest of those are over
    the rung limit."""
    registered: dict[str, str] = {}
    for sid in sorted(sources, reverse=True):
        read = _read(str(sources[sid].url))
        if read is not None:
            registered[read.key] = sid
    out: list[Verdict] = []
    allowed = 0
    for address in addresses:
        read = _read(address)
        host = read.host if read is not None else _loose_host(address)
        try:
            excluded = guard.url(address) or (
                read is not None and guard.url(f"https://{read.host}/"))
        except ValueError:
            excluded = True  # an address the guard cannot read is not cleared
        decision, reason, source_id = "skipped", None, None
        inside = None if read is None else next((loc for loc in locs if _inside(read, loc)), None)
        if excluded:
            reason = "excluded_source"
        elif read is None or inside is None:
            reason = "new_host"
        elif not is_classified(inside.host, classified):
            reason = "host_unclassed"
        elif _never(read.path, config.never_paths):
            reason = "not_lab_authored"
        elif allowed >= MAX_PAGES_PER_RUNG:
            reason = "over_rung_limit"
        else:
            allowed += 1
            source_id = registered.get(read.key)
            decision = "known" if source_id is not None else "candidate"
        out.append(Verdict(address, host, is_classified(host, classified), decision, reason,
                           source_id))
    return tuple(out)
