"""File one card or offering fact as a rule-14 citation of a fresh read of a cite-only page
(MODEL-586).

``python -m scripts.fresh_cited_read --data-dir <data checkout> --subject <model or offering id>
--facet <facet> --source <source id> --spans <file, or - for stdin> [--region ID] [--write]``

An offering fact (MODEL-668: ``--subject`` an offering id, ``<provider>/<lab>/<model>/<region>/
<tier>`` or ``<provider>/subscription/<plan>``, and an ``offering.*`` facet) takes the card
fact's path below unchanged, and is written into the one offering file the loader allows it in
(``decision.cited_change.lookup``): the block of that fact in the row whose own identity is the
subject is replaced, every other byte kept, and its claim is filed under the fact's stored
``id``. It is refused, before any request, when no offering file has a row for the subject
(``unknown_offering``) or the facet is not an offering facet (``not_an_offering_facet``);
when the stored id is absent (``fact_id_missing``), is not the location id
``<offering id>#<facet>`` with the offering as stored subject (``fact_id_not_location``), or
is carried by another offering fact in any offering file (``fact_id_reused``); and when its
filed value is not one of the facet's (``value_not_of_facet``: a ``known`` fact needs a value
of the facet's type, any other state none). The value still never changes; a scope comment
stays the writer's to add.

Handoff rule 14 files a fact whose only stating page is on a cite-only host as a cited fact,
with the page and the time it was read, and no machine verification. A fact cited from a
cite-only page beside a retainable one needs a counting verification of its value
(MODEL-422), and a fact whose cite-only reference has no fetch hash or no read time stays
undated (MODEL-411). This tool makes the read that dates it:

- the page is one the fact already cites (which page states a fact is curation's choice), of
  a kind the facet permits, on a cite-only host. It is fetched in memory with the rule-15
  gate's own fetch (``decision.cited_change._fetch``: redirects off, every hop on a cite-only
  host, plain-ASCII hosts only); no byte is written anywhere. A redirect hop is kept only when
  it is the URL of a page the fact cites. The page must show at least ``MIN_SILENT_TEXT``
  characters, so a script shell proves nothing. A page whose plain fetch shows fewer (one
  rendered by JavaScript) is rendered once through the engine's capped Firecrawl path
  (``decision.firecrawl.FirecrawlFetcher``: its host allow-list, its team-balance floor, and
  a one-credit allowance for the run, MODEL-664). The rendered page is held in memory only,
  takes the same checks (every hop on a plain-ASCII cite-only host, kept only when the fact
  cites it), and must itself show ``MIN_SILENT_TEXT`` characters; it is then the page read;
- the spans file is JSON, ``{"quote": [...], "absent": [...]}``, with at least one quote (an
  absence alone proves no reading). Each quote (a span the operator read on the page) must
  occur in the page's shown text (not in a script or a hidden element), within one line as
  the proof check reads it (``quote_lines``: a row's cells apart by " | ", the text cut where
  a reader's is cut), and each absent phrase
  must be nowhere on it, hidden text included (case, whitespace and typographic quotes
  folded). Spans never go on the command line (nor typed at a terminal), and neither they nor
  the page text are ever written or printed;
- the fact keeps its value and state. Its ``sources`` become the one reference this read
  makes, with the fields ``SourceRef`` has: ``source_id``, ``snapshot_ref`` (the sha256 of
  the page bytes read, the rendered page's when rendered), ``cited_regions`` (the source's
  registered whole-page region ids),
  ``retrieved_at`` (the fetch time, UTC) and ``resolved_urls`` (the redirect hops). Every
  source it cited or checked before stays in ``checked_sources``, so the rule-15 gate still
  counts it as registered;
- the engine's ``decision.verify.verify`` must answer ``cited`` for the claim (no bytes read);
- with ``--write`` the card's (or offering's) one fact block is replaced (every other byte
  kept) and the claim is appended to the queue (the month's segment of
  ``verification/queue/events.jsonl``, MODEL-599) under the fact's own id (its stored
  ``id``, else ``<model_id>#<facet>``): ``collected``, then ``checked`` with outcome ``cited``.
  The claim's collector ``method`` names the fetch: ``METHOD`` for a plain read,
  ``RENDERED_METHOD`` for a rendered one.
  Under a lock on the queue file the claim is appended first (a failed append is cut back),
  then the card is replaced; a card that then fails to write is ``half_done``, and
  ``--finish`` writes it from the filed claim, with no new read, only when that claim's
  subject and field are the fact's own (``claim_not_for_fact`` otherwise). A card with carriage
  returns, or a comment by the fact's block, is refused.
  Nothing is written to the verification log; there is no verification record.

The checks are mechanical: they show the spans are on the page that was read, not that the
spans support the value. The operator reads the material the facet's rules require (rule 13,
for example, needs the commercial terms read in full) and confirms the unchanged value; the
quotes stand for that reading. A page whose text cannot be scoped to a region is read whole,
so only a source's whole-page (``locator.kind: page``) regions are cited.

Limits, by design: other writers of the data checkout take no lock, so the byte checks are
their guard (one operator, one worktree per ticket); a process killed mid-append can leave a
partial queue line for a person to repair; styles from stylesheets are not rendered, so the
shown-text check is a guard, not a renderer.

It never changes a value (that is the rule-15 gate's work, ``scripts/cited_offering.py``),
and it refuses a fact that carries a ``derivation`` (a cited change, a reconfirmation or an
owner ruling keeps its own re-read path) or that the card-claim allow-list names. Without
``--write`` it writes nothing. The output is one JSON line: the outcome, the refusal reason,
counts, the fetch used (``plain`` or ``rendered``), the snapshot ref and the read time.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from decision.cited_change import (
    _OFFERING,
    _SUBSCRIPTION,
    MAX_HOPS,
    MIN_SILENT_TEXT,
    CitedChange,
    Lookup,
    LookupFailed,
    _fetch,
    _http_once,
    _row_id,
    lookup,
    subject_kind,
)
from decision.cited_reader import normalised_text, sha256
import httpx

from decision.firecrawl import (
    FIRECRAWL_ENDPOINT,
    MAX_FIRECRAWL_RESPONSE_BYTES,
    FirecrawlFetcher,
    firecrawl_allowed,
)
from decision.log_segments import LogChangedError, append_planned, log_lock, read_log_bytes
from decision.model import DETERMINISTIC, SourceRef, TargetRef, VerificationActor
from decision.normalise import canonical_url
from decision.page_lines import BLOCK_TAGS, SKIP_TAGS, VOID_TAGS, fold, is_hidden, page_lines
from decision.retention import cite_only_status, using_data_dir
from decision.sources import FetchResult
from decision.verify import Claim, Queue, Result, verify
from scripts.file_owner_ruling import Refused as _OwnerRefused
from scripts.file_owner_ruling import Snapshot, _front, load_yaml, replace_fact
from scripts.refile_mixed_citations import QUEUE, event_target, event_time, write_atomic

AGENT = "fresh-cited-read"
METHOD = "rule-14-fresh-cited-read@1"
#: The method of a read whose plain fetch was too short, so the page was rendered (MODEL-664).
RENDERED_METHOD = "rule-14-fresh-cited-read-rendered@1"
#: Firecrawl credits one run may spend: one rendered read (``FirecrawlFetcher``'s own cap).
RENDER_CREDITS = 1
#: The plain fetch's own size limit, kept for a rendered page.
MAX_PAGE_BYTES = 8 * 1024 * 1024
#: The data repository's card-claim allow-list: a fact it names is held apart on purpose.
ALLOWLIST = Path(".github/scripts/card_claim_sources_allowlist.json")

#: Every named refusal.
REFUSALS = (
    "not_a_card_fact", "registry_lookup_failed", "fact_has_derivation", "fact_allowlisted",
    "unknown_facet", "source_not_registered", "source_kind_not_permitted",
    "source_not_on_fact", "card_not_plain", "half_done",
    "region_not_registered", "host_unreadable", "host_not_cite_only",
    "redirect_to_retaining_host", "redirect_not_citable", "page_unreadable", "page_too_short",
    "nothing_to_check", "quote_not_found", "absent_phrase_found", "not_cited", "queue_ahead",
    "changed_since_planning", "unknown_offering", "not_an_offering_facet", "value_not_of_facet",
    "fact_id_missing", "fact_id_not_location", "fact_id_reused", "claim_not_for_fact",
)


class Refused(Exception):  # noqa: N818  (a named refusal, as the gate's)
    def __init__(self, reason: str, detail: str = "") -> None:
        assert reason in REFUSALS, reason
        super().__init__(reason)
        self.reason, self.detail = reason, detail


@dataclass
class Plan:
    """What a write would do, and the bytes it was planned against."""

    subject: str
    facet: str
    fact_id: str
    ref: SourceRef
    fact: dict[str, Any]
    claim: Claim
    card: Snapshot
    queue: Snapshot
    new_text: bytes
    queue_lines: bytes
    quotes: int
    absent: int
    fetch: str = "plain"


class _Urls:
    """The registry's source URLs, the one thing ``verify`` asks before it answers ``cited``."""

    def __init__(self, sources: Mapping[str, Any]) -> None:
        self._urls = {k: v.get("url") for k, v in sources.items() if isinstance(v, dict)}

    def source_url(self, source_id: str) -> str:
        return str(self._urls.get(source_id) or "")


_PLAIN_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


def _ascii_host(url: str) -> bool:
    """An http(s) URL whose host is plain LDH ASCII (no percent-escape, no IDN, no user part),
    so the host classed is the host requested."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018  (a bad port raises)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and "@" not in parts.netloc \
        and _PLAIN_HOST.fullmatch(host) is not None \
        and parts.netloc.lower().split(":")[0] == host


def _plain_host_only(request: Callable[[str], tuple[int, str | None, bytes]]):
    def guarded(url: str) -> tuple[int, str | None, bytes]:
        if not _ascii_host(url):
            raise ValueError("a host that is not plain ASCII is not requested")
        return request(url)
    return guarded


def _raw_hops(content: bytes) -> int | None:
    """The redirects a Firecrawl scrape response names, counted before any de-duplication:
    every entry of its ``resolved_urls`` (a self-redirect, A to A, counts each time), plus
    one when the page landed (``final_url``, else ``url``) somewhere other than the last
    origin before it (the last redirect, else ``sourceURL``). None when the response does not
    parse."""
    try:
        metadata = json.loads(content)["data"]["metadata"]
        resolved = metadata.get("resolved_urls", [])
        if not isinstance(resolved, list) or not all(isinstance(u, str) for u in resolved):
            return None
        landed = metadata.get("final_url") or metadata.get("url")
        before = resolved[-1] if resolved else metadata.get("sourceURL")
        landing = isinstance(landed, str) and isinstance(before, str) and landed != before
        return len(resolved) + int(landing)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


class _CountHops(httpx.BaseTransport):
    """Passes Firecrawl's requests through and, for the scrape, reads the response (decoded,
    bounded as ``FirecrawlFetcher`` bounds it) to count its raw redirect chain, which
    ``FirecrawlFetcher`` reports de-duplicated. The bytes stay in memory."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner
        self.raw_hops: int | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        if request.method != "POST" or str(request.url) != FIRECRAWL_ENDPOINT:
            return response
        self.raw_hops = None
        content = bytearray()
        try:
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > MAX_FIRECRAWL_RESPONSE_BYTES:
                    break  # FirecrawlFetcher refuses an oversize response
        finally:
            response.close()
        if len(content) <= MAX_FIRECRAWL_RESPONSE_BYTES:
            self.raw_hops = _raw_hops(bytes(content))
        headers = [(k, v) for k, v in response.headers.raw
                   if k.lower() not in {b"content-encoding", b"content-length",
                                        b"transfer-encoding"}]
        return httpx.Response(response.status_code, headers=headers, content=bytes(content),
                              request=request)

    def close(self) -> None:
        self.inner.close()


class FirecrawlRender:
    """Rendered reads through the engine's capped path: one ``FirecrawlFetcher`` (its host
    allow-list, its team-balance floor, an ``allowance`` of ``RENDER_CREDITS``), whose scrape
    response's raw redirect chain is held to ``MAX_HOPS``. The page comes back in memory;
    nothing is written. ``transport`` is for tests."""

    def __init__(self, *, allowance: int = RENDER_CREDITS,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.hops = _CountHops(transport or httpx.HTTPTransport(trust_env=False))
        self.fetcher = FirecrawlFetcher(allowance=allowance, transport=self.hops)

    def __call__(self, url: str) -> FetchResult:
        self.hops.raw_hops = None
        result = self.fetcher.fetch(url)
        if result.outcome == "ok":
            if self.hops.raw_hops is None:
                return FetchResult("unreachable", error="redirect chain unreadable")
            if self.hops.raw_hops > MAX_HOPS:
                raise Refused("page_unreadable", "the rendered page took too many redirects")
        return result


def firecrawl_render(url: str) -> FetchResult:
    """One rendered read, with a fresh ``FirecrawlRender`` (one credit)."""
    return FirecrawlRender()(url)


def _rendered(url: str, render: Callable[[str], FetchResult]) -> tuple[bytes, tuple[str, ...]]:
    """The rendered page and its redirect hops (the requested URL left out, as the plain fetch
    leaves it out), or ``Refused``. Every hop is checked as the plain fetch checks one, the
    chain is held to the plain fetch's ``MAX_HOPS``, and every hop must be on the Firecrawl
    host allow-list, as the requested URL must."""
    try:
        result = render(url)
    except Refused:
        raise
    except Exception as error:  # noqa: BLE001  a failed render reads no page
        raise Refused("page_too_short", "the plain page is too short and the rendered read "
                      f"failed ({type(error).__name__})") from None
    if result.outcome != "ok" or not result.body:
        raise Refused("page_too_short", "the plain page is too short and the rendered read was "
                      f"refused ({result.error or 'no page'})")
    if len(result.body) > MAX_PAGE_BYTES:
        raise Refused("page_unreadable", "the rendered page is over the size limit")
    asked = {url, canonical_url(url)}
    chain = [str(u) for u in result.resolved_urls if str(u) not in asked]
    if len(chain) > MAX_HOPS:
        raise Refused("page_unreadable", "the rendered page took too many redirects")
    hops = tuple(dict.fromkeys(chain))
    for hop in hops:
        if not _ascii_host(hop):
            raise Refused("page_unreadable", "a rendered redirect host is not plain ASCII")
        status = cite_only_status(hop)
        if status is None:
            raise Refused("host_unreadable", "a rendered redirect target does not parse")
        if not status:
            raise Refused("redirect_to_retaining_host",
                          "the rendered page redirects to a host that retains copies")
        if not firecrawl_allowed(hop):
            raise Refused("page_unreadable",
                          "the rendered page redirects off the Firecrawl host allow-list")
    return result.body, hops


class _Visible(HTMLParser):
    """The text a reader sees: no script, style, template or noscript, and nothing inside an
    element marked ``hidden``, ``aria-hidden="true"`` or ``display:none``."""

    SKIP = SKIP_TAGS
    VOID = VOID_TAGS

    def __init__(self, *, hidden_too: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_too = hidden_too
        #: (tag, hidden from a reader, inside a script or style)
        self.stack: list[tuple[str, bool, bool]] = []
        self.parts: list[str] = []

    #: Tags that start a new line of text; text inside any other tag runs on (``user<em>name``).
    BLOCK = BLOCK_TAGS

    @staticmethod
    def _hidden(tag: str, attrs) -> bool:
        return is_hidden(tag, attrs)

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.parts.append(" ")
        if tag in self.VOID:
            return
        hidden, raw = self.stack[-1][1:] if self.stack else (False, False)
        self.stack.append((tag, hidden or self._hidden(tag, attrs),
                           raw or tag in {"script", "style"}))

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.parts.append(" ")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        hidden, raw = self.stack[-1][1:] if self.stack else (False, False)
        # With ``hidden_too`` every text node counts but a script's or a style's.
        if (self.hidden_too and not raw) or not hidden:
            self.parts.append(data)


def visible_text(page: bytes, *, hidden_too: bool = False) -> str:
    """The page's shown text (with ``hidden_too``, hidden elements' text as well; never a
    script's or a style's), inline words kept whole, in memory only. The shown text is
    ``decision.page_lines``'s lines in order, whole, a row's cells apart by a space; a quote
    is looked for in ``quote_lines`` (MODEL-655)."""
    if not hidden_too:
        return "\n".join(" ".join(line.cells) if line.cells else line.text
                         for line in page_lines(page).lines)
    parser = _Visible(hidden_too=hidden_too)
    parser.feed(page.decode("utf-8", "replace"))
    parser.close()
    return "".join(parser.parts)


def quote_lines(page: bytes) -> list[str]:
    """The lines a quote is looked for in, as the proof check reads them
    (``decision.proof.shown_lines``): folded, a row's cells apart by " | ", and cut where the
    reader's text is cut. A quote is taken only when it stands within one of them."""
    from decision.proof import shown_lines

    return shown_lines(page_lines(page))


def _regions(row: Mapping[str, Any], region: str | None) -> list[str]:
    """The source's whole-page region ids (or the one asked for): the read is not scoped."""
    pages = [r.get("id") for r in row.get("cited_regions") or []
             if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("id")
             and (r.get("locator") or {}).get("kind") == "page"]
    if not pages:
        raise Refused("region_not_registered", "the source registers no whole-page region")
    if region is None:
        return pages
    if region not in pages:
        raise Refused("region_not_registered", "not a whole-page region of the source")
    return [region]


def new_fact(old: Mapping[str, Any], ref: SourceRef) -> dict[str, Any]:
    """The fact with ``ref`` as its one source; every other key kept in its order and type.
    The cited source and every source it cited or checked before are in ``checked_sources``."""
    earlier = [r.get("source_id") for r in old.get("sources") or [] if isinstance(r, dict)]
    checked = list(dict.fromkeys(
        s for s in [ref.source_id, *(old.get("checked_sources") or []), *earlier]
        if isinstance(s, str) and s))
    fact = copy.deepcopy(dict(old))
    fact["sources"] = [ref.model_dump(mode="json")]
    fact["checked_sources"] = checked
    return fact


def _queue_lines(claim: Claim, result: Result, at: datetime) -> bytes:
    """The two lines ``Queue`` itself writes for the claim and its ``cited`` result."""
    with tempfile.TemporaryDirectory() as scratch:
        queue = Queue(scratch)
        queue.file(claim, at=at)
        queue.checked(result, at=at)
        return read_log_bytes(queue.path)  # the segment Queue wrote (MODEL-599)


def _check_queue(snapshot: Snapshot, fact_id: str, at: datetime) -> None:
    """No event of any kind for the fact is dated after the read, so the new claim is latest."""
    try:
        for line in (snapshot.data or b"").decode("utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event_target(event) == ("fact", fact_id) and event_time(event) > at:
                raise Refused("queue_ahead", "a queue event for this fact is dated after the read")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Refused("registry_lookup_failed", "the queue does not parse") from None


def _allowlisted(data_dir: Path, fact_id: str) -> bool:
    path = data_dir / ALLOWLIST
    if not path.is_file():
        return False
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("facts") or []
    except (OSError, ValueError, AttributeError):
        raise Refused("registry_lookup_failed", "the allow-list does not parse") from None
    return any(isinstance(e, dict) and e.get("id") == fact_id for e in entries)


def _offering_path(data_dir: Path, subject: str) -> Path:
    """The one file the loader allows the offering's facts in (``cited_change.lookup``'s)."""
    if match := _SUBSCRIPTION.fullmatch(subject):
        return data_dir / "offerings" / "subscriptions" / f"{match.group(1)}.yaml"
    match = _OFFERING.fullmatch(subject)
    return data_dir / "offerings" / match.group(1) / match.group(2) / f"{match.group(3)}.yaml"


def _check_offering(data_dir: Path, subject: str) -> None:
    """The offering exists: its file has a row whose own identity is ``subject``."""
    path = _offering_path(data_dir, subject)
    if not path.is_file():
        raise Refused("unknown_offering", "no offering file holds the subject")
    try:
        rows = load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        raise Refused("registry_lookup_failed", "the offering file does not parse") from None
    if not isinstance(rows, list) or not any(
            isinstance(row, dict) and _row_id(row) == subject for row in rows):
        raise Refused("unknown_offering", "the offering file has no row for the subject")


def _facet_def(facet: str, kind: str):
    """The registered facet; an offering's must be an offering facet."""
    from decision.registry import default

    try:
        facet_def = default().facet(facet)
    except KeyError:
        raise Refused("unknown_facet", "the facet is not registered") from None
    if kind == "offering" and getattr(facet_def, "subject", None) != "offering":
        raise Refused("not_an_offering_facet", "the facet is not an offering facet")
    return facet_def


def _value_problem(fact: Mapping[str, Any], facet_def: Any) -> str | None:
    """Why the fact's filed value is not one of the facet's (as ``decision.model.Fact`` reads
    it: a ``known`` fact has a value of the facet's type, any other state has none), or None."""
    from decision import registry
    from decision.fact_state import has_value
    from decision.model import _check_value

    value = fact.get("value")
    if not has_value(fact.get("state")):
        return None if value is None else "only a known fact may have a value"
    if value is None:
        return "a known fact needs a value"
    try:
        _check_value(value, facet_def, registry)
    except (ValueError, TypeError) as error:
        return str(error)
    return None


#: Why an offering fact the tool cannot identify for sure is refused, and where it goes.
UNIDENTIFIED = ("; it cannot be identified for a safe write; file it by the hand route in "
                "rule 14")


def _check_unique(data_dir: Path, fact_id: str) -> None:
    """No other offering fact, in any offering file, carries ``fact_id``: every file is parsed
    and its facts' parsed ids compared, so no quoting or escaping hides a duplicate."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    count = 0
    for path in sorted((data_dir / "offerings").rglob("*.yaml")):
        try:
            rows = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)  # noqa: S506
            count += sum(1 for row in rows or [] if isinstance(row, dict)
                         for fact in row.get("facts") or []
                         if isinstance(fact, dict) and fact.get("id") == fact_id)
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            raise Refused("registry_lookup_failed", "an offering file does not parse") from None
    if count != 1:
        raise Refused("fact_id_reused",
                      "another offering fact carries the fact's stored id" + UNIDENTIFIED)


def _fact_id(found: Lookup, data: bytes, subject: str, facet: str, data_dir: Path) -> str:
    """The id the build and the card-claim check key the fact by. A card fact's is its stored
    ``id``, else ``<model_id>#<facet>``. An offering fact's is its stored ``id``, which must be
    its location id, ``<offering id>#<facet>``, with its stored subject the offering, and no
    other offering fact's: a claim filed under it can then be for no other fact."""
    stored = found.fact.get("id")
    if found.kind == "offering":
        if not isinstance(stored, str) or not stored:
            raise Refused("fact_id_missing", "the offering fact has no stored id" + UNIDENTIFIED)
        if stored != f"{subject}#{facet}" \
                or found.fact.get("subject") != {"kind": "offering", "id": subject}:
            raise Refused("fact_id_not_location",
                          "the stored id or subject is not the fact's own location"
                          + UNIDENTIFIED)
        _check_unique(data_dir, stored)
        fact_id = stored
    else:
        try:
            front = load_yaml(_front(data.decode("utf-8"))[0])
            fact_id = stored or f"{front.get('model_id') or subject}#{facet}"
        except (ValueError, TypeError, AttributeError, yaml.YAMLError, _OwnerRefused):
            raise Refused("registry_lookup_failed", "the card does not parse") from None
    if not isinstance(fact_id, str) or not fact_id:
        raise Refused("registry_lookup_failed", "the fact has no usable id")
    return fact_id


def _replace(found: Lookup, data: bytes, subject: str, facet: str, fact: dict[str, Any],
             old: dict[str, Any]) -> str:
    """The fact file with the one fact's block replaced: the card's front matter, or the
    offering row whose own identity is ``subject``."""
    text = data.decode("utf-8")
    offering = found.kind == "offering"
    try:
        new_text = replace_fact(text, card=not offering, row_id=subject if offering else None,
                                facet=facet, fact=fact, expect=old)
    except _OwnerRefused as error:
        # A file the edit cannot make (aliases, a flow-style fact) keeps its own reason.
        reason = error.reason if error.reason in REFUSALS else "changed_since_planning"
        raise Refused(reason, error.detail) from None
    _check_only_the_block(text, new_text)
    return new_text


def plan(*, data_dir: str | Path, subject: str, facet: str, source_id: str,
         quotes: Sequence[str] = (), absent: Sequence[str] = (), region: str | None = None,
         request: Callable[[str], tuple[int, str | None, bytes]] = _http_once,
         render: Callable[[str], FetchResult] = firecrawl_render,
         now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Plan:
    """Read the page in memory and plan the filing, or raise ``Refused``. Writes nothing.
    Host classes come from ``data_dir``'s own terms register. ``render`` is asked only when
    the plain page shows too little text."""
    with using_data_dir(Path(data_dir)):
        return _plan(Path(data_dir), subject, facet, source_id, quotes, absent, region,
                     request, render, now)


def _plan(data_dir, subject, facet, source_id, quotes, absent, region, request, render,
          now) -> Plan:
    kind = subject_kind(subject)
    if kind is None:
        raise Refused("not_a_card_fact", "the subject is not a model or offering id")
    checks = [fold(q) for q in quotes], [fold(a) for a in absent]
    if not checks[0] or not all(all(c) for c in checks):
        raise Refused("nothing_to_check",
                      "give at least one quote (an absent phrase alone proves no reading)")
    if kind == "offering":
        # An offering fact (MODEL-668): an offering facet, on an offering that exists.
        _facet_def(facet, kind)
        _check_offering(data_dir, subject)
    try:
        found = lookup(subject, facet, data_dir)
    except LookupFailed as error:
        raise Refused("registry_lookup_failed", str(error)) from None
    old = dict(found.fact)
    if "derivation" in old:
        raise Refused("fact_has_derivation", "a derived fact keeps its own re-read path")
    card = Snapshot.read(found.path)  # the card, or the offering file
    if b"\r" in (card.data or b""):
        raise Refused("card_not_plain",
                      "the fact's file has carriage returns; it is not edited here")
    fact_id = _fact_id(found, card.data, subject, facet, data_dir)
    if _allowlisted(data_dir, fact_id):
        raise Refused("fact_allowlisted", "the card-claim allow-list holds this fact apart")
    facet_def = _facet_def(facet, kind)
    if kind == "offering" and (problem := _value_problem(old, facet_def)) is not None:
        raise Refused("value_not_of_facet", problem)
    row = found.sources.get(source_id)
    if not isinstance(row, dict) or not row.get("url"):
        raise Refused("source_not_registered", "the source id is not in the registry")
    if row.get("kind") not in facet_def.permitted_source_kinds:
        raise Refused("source_kind_not_permitted",
                      f"{row.get('kind')} is not a permitted source kind for {facet}")
    cited = {r.get("source_id") for r in old.get("sources") or [] if isinstance(r, dict)}
    if source_id not in cited:
        # Which page states the fact is curation's choice; a fresh read re-reads one it cites.
        raise Refused("source_not_on_fact", "the fact does not cite this source")
    regions = _regions(row, region)
    status = cite_only_status(row["url"]) if _ascii_host(row["url"]) else None
    if status is None:
        raise Refused("host_unreadable", "the source URL does not parse or its host is not ASCII")
    if not status:
        raise Refused("host_not_cite_only", "the host retains copies, so the verified path applies")

    fetched = _fetch(row["url"], _plain_host_only(request))
    read_at = now().astimezone(UTC).replace(microsecond=0)
    if isinstance(fetched, CitedChange):
        reason = fetched.reason if fetched.reason in REFUSALS else "page_unreadable"
        raise Refused(reason, "the page was not read")
    page, resolved = fetched
    del fetched
    own = {str(found.sources[i].get("url")) for i in cited
           if isinstance(found.sources.get(i), dict)}
    if not all(url in own for url in resolved):
        # A hop is kept as citation metadata only when it is a page the fact already cites.
        raise Refused("redirect_not_citable", "a redirect hop is not a page the fact cites")
    shown = fold(visible_text(page))
    how = "plain"
    if len(shown) < MIN_SILENT_TEXT:
        # A page rendered by JavaScript: one rendered read, through the capped path (MODEL-664).
        page, resolved = _rendered(row["url"], render)
        read_at = now().astimezone(UTC).replace(microsecond=0)
        if not all(url in own for url in resolved):
            raise Refused("redirect_not_citable", "a redirect hop is not a page the fact cites")
        shown = fold(visible_text(page))
        if len(shown) < MIN_SILENT_TEXT:
            raise Refused("page_too_short",
                          "the rendered page has too little visible text to be read")
        how = "rendered"
    lines = quote_lines(page)
    missing = sum(1 for q in checks[0] if not any(q in line for line in lines))
    if missing:
        raise Refused("quote_not_found",
                      f"{missing} of {len(checks[0])} quotes are not on the page")
    # An absent phrase must be nowhere in the page, hidden text included.
    everything = fold(normalised_text(page)) + " \n " + fold(visible_text(page, hidden_too=True))
    present = sum(1 for a in checks[1] if a in everything or a in shown)
    if present:
        raise Refused("absent_phrase_found",
                      f"{present} of {len(checks[1])} absent phrases are on the page")
    page_sha = sha256(page)
    del page, shown, lines, everything

    ref = SourceRef(source_id=source_id, snapshot_ref=f"sha256:{page_sha}",
                    cited_regions=regions, retrieved_at=read_at, resolved_urls=list(resolved))
    target = TargetRef(kind="fact", id=fact_id)
    claim = Claim(target=target, subject=subject, names=found.names, field=facet,
                  value=old.get("value"),
                  collector=VerificationActor(
                      agent=AGENT, model_family=DETERMINISTIC,
                      method=RENDERED_METHOD if how == "rendered" else METHOD),
                  sources=(ref,), unit=facet_def.unit, label=facet_def.label,
                  state=old.get("state"))
    result = verify(claim, _Urls(found.sources), [], today=read_at.date())
    if result.outcome != "cited":
        raise Refused("not_cited", f"verify answered {result.outcome}")

    queue = Snapshot.read_log(data_dir / QUEUE)
    _check_queue(queue, fact_id, read_at)
    fact = new_fact(old, ref)
    new_text = _replace(found, card.data, subject, facet, fact, old)
    lines = _queue_lines(claim, Result(target, "cited", reason=result.reason), read_at)
    return Plan(subject, facet, fact_id, ref, fact, claim, card, queue,
                new_text.encode("utf-8"), lines, len(checks[0]), len(checks[1]), how)


def apply(result: Plan) -> Path:
    """Under an exclusive lock on the queue file: check the queue and the card still hold what
    planning read, append the claim (a failed append is cut back to the planned bytes), then
    replace the card. The queue goes first, as in ``refile_mixed_citations``: if the card write
    then fails, ``half_done`` is raised and a rerun finishes it, because the rerun's claim is
    the fact's latest. The lock binds writers that take it; the byte checks catch the rest."""
    with log_lock(result.queue.path):  # the queue's directory: legacy file and segments
        for snapshot in (result.queue, result.card):
            if not snapshot.same():
                raise Refused("changed_since_planning",
                              f"{snapshot.path.name} changed since planning")
        _append(result.queue, result.queue_lines)
        try:
            if not result.card.same():
                raise OSError("the card changed")
            write_atomic(result.card.path, result.new_text)
        except OSError:
            raise Refused("half_done",
                          "the claim is filed but the fact's file is not; run --finish") \
                from None
    return result.card.path


def _append(snapshot: Snapshot, ours: bytes) -> None:
    """Append ``ours`` to the queue's segment of the month, only while the whole queue still
    reads as planning read it, unbuffered (``decision.log_segments.append_planned``, MODEL-599).
    If the write itself fails, the segment is cut back to its bytes before it, and only when
    what follows them is a strict prefix of ``ours``: a failure before the write, or another
    writer's line, cuts nothing."""
    try:
        append_planned(snapshot.path, snapshot.data, ours)
    except LogChangedError as error:
        raise Refused("changed_since_planning", f"the queue changed since planning: {error}") \
            from None


def _check_only_the_block(before: str, after: str) -> None:
    """The edit removed only the fact's own YAML: no comment line goes with it."""
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    removed = before[start:len(before) - end]
    if any(line.lstrip().startswith("#") for line in removed.splitlines()):
        raise Refused("card_not_plain", "a comment sits in or next to the fact's block")


def finish(*, data_dir: str | Path, subject: str, facet: str) -> Path:
    """Finish a ``half_done`` filing without a new read: write the card from the fact's latest
    filed claim, when that claim is this tool's, cites one source, and states the value and
    state the card still holds."""
    data_dir = Path(data_dir)
    with using_data_dir(data_dir):
        try:
            found = lookup(subject, facet, data_dir)
        except LookupFailed as error:
            raise Refused("registry_lookup_failed", str(error)) from None
        old = dict(found.fact)
        card = Snapshot.read(found.path)  # the card, or the offering file
        if b"\r" in (card.data or b""):
            raise Refused("card_not_plain",
                          "the fact's file has carriage returns; it is not edited here")
        fact_id = _fact_id(found, card.data, subject, facet, data_dir)
        queue = Snapshot.read_log(data_dir / QUEUE)
        latest = None
        try:
            events = [json.loads(x) for x in (queue.data or b"").decode("utf-8").splitlines()
                      if x.strip()]
            for event in sorted(events, key=event_time):
                if event.get("event") == "collected" and event_target(event) == ("fact", fact_id):
                    latest = Claim.from_dict(event["claim"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Refused("registry_lookup_failed", "the queue does not parse") from None
        if latest is not None and (latest.subject != subject or latest.field != facet):
            # A claim under the same id for another subject or facet is not this fact's.
            raise Refused("claim_not_for_fact",
                          "the latest claim under the fact's id is for another subject or facet")
        if latest is None or latest.collector.agent != AGENT \
                or latest.collector.method not in {METHOD, RENDERED_METHOD} \
                or len(latest.sources) != 1 or "derivation" in old \
                or json.dumps(latest.value) != json.dumps(old.get("value")) \
                or latest.state != old.get("state"):
            raise Refused("changed_since_planning", "the latest claim is not a filing to finish")
        (ref,) = latest.sources
        fact = new_fact(old, ref)
        if json.dumps(fact, sort_keys=True, default=str) == \
                json.dumps(old, sort_keys=True, default=str):
            return found.path  # already finished
        new_text = _replace(found, card.data, subject, facet, fact, old)
        with log_lock(queue.path):
            if not queue.same() or not card.same():
                raise Refused("changed_since_planning", "the queue or the card changed")
            write_atomic(card.path, new_text.encode("utf-8"))
        return card.path


def read_spans(source: str) -> tuple[list[str], list[str]]:
    """``{"quote": [...], "absent": [...]}`` from a file or stdin (``-``)."""
    try:
        if source == "-" and sys.stdin.isatty():
            raise ValueError  # typed spans would show on the terminal
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        spans = json.loads(text)
        quote, absent = spans.get("quote") or [], spans.get("absent") or []
        if set(spans) - {"quote", "absent"} or not all(
                isinstance(x, list) and all(isinstance(s, str) for s in x)
                for x in (quote, absent)):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        raise Refused("nothing_to_check", "the spans file is not the expected JSON") from None
    return quote, absent


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never echo an argument
        self.exit(2, "fresh_cited_read: bad arguments (see --help)\n")


def main(argv: list[str] | None = None, *, request=_http_once, render=firecrawl_render) -> int:
    ap = _Parser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--subject", required=True,
                    help="the model id, or the offering id for an offering.* fact")
    ap.add_argument("--facet", required=True)
    ap.add_argument("--source", help="the registered cite-only source id to read")
    ap.add_argument("--spans",
                    help='a JSON file (or - for stdin): {"quote": [...], "absent": [...]}')
    ap.add_argument("--region", help="one of the source's whole-page region ids (default: all)")
    ap.add_argument("--write", action="store_true",
                    help="write the card (or offering file) and the queue")
    ap.add_argument("--finish", action="store_true",
                    help="finish a half_done filing from its filed claim (no read)")
    args = ap.parse_args(argv)
    out: dict[str, Any] = {"subject": args.subject, "facet": args.facet}
    if args.finish:
        try:
            path = finish(data_dir=args.data_dir, subject=args.subject, facet=args.facet)
        except Refused as refusal:
            out.update(outcome="refused", reason=refusal.reason, detail=refusal.detail)
            print(json.dumps(out))
            return 1
        out.update(outcome="finished", written=str(path.relative_to(args.data_dir)))
        print(json.dumps(out))
        return 0
    if not args.source or not args.spans:
        ap.error("")
    try:
        quotes, absent = read_spans(args.spans)
        planned = plan(data_dir=args.data_dir, subject=args.subject, facet=args.facet,
                       source_id=args.source, quotes=quotes, absent=absent,
                       region=args.region, request=request, render=render)
        written = str(apply(planned).relative_to(args.data_dir)) if args.write else None
    except Refused as refusal:
        out.update(outcome="refused", reason=refusal.reason, detail=refusal.detail)
        print(json.dumps(out))
        return 1
    out.update(outcome="cited", fact_id=planned.fact_id, quotes_found=planned.quotes,
               absent_checked=planned.absent, fetch=planned.fetch,
               snapshot_ref=planned.ref.snapshot_ref,
               retrieved_at=planned.ref.retrieved_at.isoformat(),
               resolved_urls=[str(u) for u in planned.ref.resolved_urls], written=written)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
