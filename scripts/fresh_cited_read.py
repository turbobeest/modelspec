"""File one card fact as a rule-14 citation of a fresh read of a cite-only page (MODEL-586).

``python -m scripts.fresh_cited_read --data-dir <data checkout> --subject <model id>
--facet <facet> --source <source id> --spans <file, or - for stdin> [--region ID] [--write]``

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
  characters, so a script shell proves nothing;
- the spans file is JSON, ``{"quote": [...], "absent": [...]}``, with at least one quote (an
  absence alone proves no reading). Each quote (a span the operator read on the page) must
  occur in the page's shown text (not in a script or a hidden element) and each absent phrase
  must be nowhere on it, hidden text included (case, whitespace and typographic quotes
  folded). Spans never go on the command line (nor typed at a terminal), and neither they nor
  the page text are ever written or printed;
- the fact keeps its value and state. Its ``sources`` become the one reference this read
  makes, with the fields ``SourceRef`` has: ``source_id``, ``snapshot_ref`` (the sha256 of
  the page bytes), ``cited_regions`` (the source's registered whole-page region ids),
  ``retrieved_at`` (the fetch time, UTC) and ``resolved_urls`` (the redirect hops). Every
  source it cited or checked before stays in ``checked_sources``, so the rule-15 gate still
  counts it as registered;
- the engine's ``decision.verify.verify`` must answer ``cited`` for the claim (no bytes read);
- with ``--write`` the card's one fact block is replaced (every other byte kept) and the claim
  is appended to ``verification/queue/events.jsonl`` under the fact's own id (its stored
  ``id``, else ``<model_id>#<facet>``): ``collected``, then ``checked`` with outcome ``cited``.
  Under a lock on the queue file the claim is appended first (a failed append is cut back),
  then the card is replaced; a card that then fails to write is ``half_done``, and
  ``--finish`` writes it from the filed claim, with no new read. A card with carriage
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
counts, the snapshot ref and the read time.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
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

from decision.cited_change import (
    MIN_SILENT_TEXT,
    CitedChange,
    LookupFailed,
    _fetch,
    _http_once,
    lookup,
    subject_kind,
)
from decision.cited_reader import normalised_text, sha256
from decision.model import DETERMINISTIC, SourceRef, TargetRef, VerificationActor
from decision.retention import cite_only_status, using_data_dir
from decision.verify import Claim, Queue, Result, verify
from scripts.file_owner_ruling import Refused as _OwnerRefused
from scripts.file_owner_ruling import Snapshot, _front, _same, load_yaml, replace_fact
from scripts.refile_mixed_citations import QUEUE, event_target, event_time, write_atomic

AGENT = "fresh-cited-read"
METHOD = "rule-14-fresh-cited-read@1"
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
    "changed_since_planning",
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


_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                              "–": "-", "—": "-", " ": " "})


def fold(text: str) -> str:
    """Case, whitespace and typographic quotes and dashes folded, for a span match."""
    return re.sub(r"\s+", " ", text.translate(_TYPOGRAPHIC)).strip().casefold()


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


class _Visible(HTMLParser):
    """The text a reader sees: no script, style, template or noscript, and nothing inside an
    element marked ``hidden``, ``aria-hidden="true"`` or ``display:none``."""

    SKIP = frozenset({"script", "style", "template", "noscript", "head", "title"})
    VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                      "meta", "source", "track", "wbr"})

    def __init__(self, *, hidden_too: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_too = hidden_too
        #: (tag, hidden from a reader, inside a script or style)
        self.stack: list[tuple[str, bool, bool]] = []
        self.parts: list[str] = []

    def _hidden(self, tag: str, attrs) -> bool:
        found = {k.lower(): (v or "") for k, v in attrs}
        style = re.sub(r"\s+", "", found.get("style", "").lower())
        return tag in self.SKIP or "hidden" in found \
            or found.get("aria-hidden", "").lower() == "true" \
            or "display:none" in style or "visibility:hidden" in style

    #: Tags that start a new line of text; text inside any other tag runs on (``user<em>name``).
    BLOCK = frozenset({"address", "article", "aside", "blockquote", "br", "dd", "details", "div",
                       "dl", "dt", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
                       "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
                       "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead",
                       "tr", "ul", "body", "html"})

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
    script's or a style's), inline words kept whole, in memory only."""
    parser = _Visible(hidden_too=hidden_too)
    parser.feed(page.decode("utf-8", "replace"))
    parser.close()
    return "".join(parser.parts)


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
        return queue.path.read_bytes()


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


def plan(*, data_dir: str | Path, subject: str, facet: str, source_id: str,
         quotes: Sequence[str] = (), absent: Sequence[str] = (), region: str | None = None,
         request: Callable[[str], tuple[int, str | None, bytes]] = _http_once,
         now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Plan:
    """Read the page in memory and plan the filing, or raise ``Refused``. Writes nothing.
    Host classes come from ``data_dir``'s own terms register."""
    with using_data_dir(Path(data_dir)):
        return _plan(Path(data_dir), subject, facet, source_id, quotes, absent, region,
                     request, now)


def _plan(data_dir, subject, facet, source_id, quotes, absent, region, request, now) -> Plan:
    from decision.registry import default

    if subject_kind(subject) != "model":
        raise Refused("not_a_card_fact", "the subject is not a model id")
    checks = [fold(q) for q in quotes], [fold(a) for a in absent]
    if not checks[0] or not all(all(c) for c in checks):
        raise Refused("nothing_to_check",
                      "give at least one quote (an absent phrase alone proves no reading)")
    try:
        found = lookup(subject, facet, data_dir)
    except LookupFailed as error:
        raise Refused("registry_lookup_failed", str(error)) from None
    old = dict(found.fact)
    if "derivation" in old:
        raise Refused("fact_has_derivation", "a derived fact keeps its own re-read path")
    card = Snapshot.read(found.path)
    if b"\r" in (card.data or b""):
        raise Refused("card_not_plain", "the card has carriage returns; it is not edited here")
    try:
        front = load_yaml(_front(card.data.decode("utf-8"))[0])
    except (ValueError, TypeError, AttributeError):
        raise Refused("registry_lookup_failed", "the card does not parse") from None
    # The id the build and the card-claim check key the fact by.
    fact_id = old.get("id") or f"{front.get('model_id') or subject}#{facet}"
    if not isinstance(fact_id, str) or _allowlisted(data_dir, fact_id):
        raise Refused("fact_allowlisted", "the card-claim allow-list holds this fact apart")
    try:
        facet_def = default().facet(facet)
    except KeyError:
        raise Refused("unknown_facet", "the facet is not registered") from None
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
    if len(shown) < MIN_SILENT_TEXT:
        raise Refused("page_too_short", "the page has too little visible text to be read")
    missing = sum(1 for q in checks[0] if q not in shown)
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
    del page, shown, everything

    ref = SourceRef(source_id=source_id, snapshot_ref=f"sha256:{page_sha}",
                    cited_regions=regions, retrieved_at=read_at, resolved_urls=list(resolved))
    target = TargetRef(kind="fact", id=fact_id)
    claim = Claim(target=target, subject=subject, names=found.names, field=facet,
                  value=old.get("value"),
                  collector=VerificationActor(agent=AGENT, model_family=DETERMINISTIC,
                                              method=METHOD),
                  sources=(ref,), unit=facet_def.unit, label=facet_def.label,
                  state=old.get("state"))
    result = verify(claim, _Urls(found.sources), [], today=read_at.date())
    if result.outcome != "cited":
        raise Refused("not_cited", f"verify answered {result.outcome}")

    queue = Snapshot.read(data_dir / QUEUE)
    _check_queue(queue, fact_id, read_at)
    fact = new_fact(old, ref)
    try:
        new_text = replace_fact(card.data.decode("utf-8"), card=True, row_id=None, facet=facet,
                                fact=fact, expect=old)
    except _OwnerRefused as error:
        raise Refused("changed_since_planning", error.detail) from None
    _check_only_the_block(card.data.decode("utf-8"), new_text)
    lines = _queue_lines(claim, Result(target, "cited", reason=result.reason), read_at)
    return Plan(subject, facet, fact_id, ref, fact, claim, card, queue,
                new_text.encode("utf-8"), lines, len(checks[0]), len(checks[1]))


def apply(result: Plan) -> Path:
    """Under an exclusive lock on the queue file: check the queue and the card still hold what
    planning read, append the claim (a failed append is cut back to the planned bytes), then
    replace the card. The queue goes first, as in ``refile_mixed_citations``: if the card write
    then fails, ``half_done`` is raised and a rerun finishes it, because the rerun's claim is
    the fact's latest. The lock binds writers that take it; the byte checks catch the rest."""
    path = result.queue.path
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        for snapshot in (result.queue, result.card):
            if not _same(snapshot.path, snapshot.data):
                raise Refused("changed_since_planning",
                              f"{snapshot.path.name} changed since planning")
        _append(result.queue, result.queue_lines)
        try:
            if not _same(result.card.path, result.card.data):
                raise OSError("the card changed")
            write_atomic(result.card.path, result.new_text)
        except OSError:
            raise Refused("half_done", "the claim is filed but the card is not; run --finish") \
                from None
    return result.card.path


def _write(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    os.fsync(fd)


def _read_all(fd: int) -> bytes:
    size = os.fstat(fd).st_size
    return os.pread(fd, size, 0) if size else b""


def _append(snapshot: Snapshot, ours: bytes) -> None:
    """Append ``ours`` only to the exact bytes planning read, unbuffered. If the write itself
    fails, cut the file back to those bytes, and only when what follows them is a strict prefix
    of ``ours``: a failure before the write, or another writer's line, cuts nothing."""
    planned = snapshot.data or b""
    if planned and not planned.endswith(b"\n"):
        raise Refused("changed_since_planning", "the queue lacks a final newline")
    fd = os.open(snapshot.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        if _read_all(fd) != planned:
            raise Refused("changed_since_planning", "the queue changed since planning")
        try:
            _write(fd, ours)
        except BaseException:
            current = _read_all(fd)
            extra = current[len(planned):]
            if current[:len(planned)] == planned and extra and len(extra) < len(ours) \
                    and ours.startswith(extra):
                os.ftruncate(fd, len(planned))
                os.fsync(fd)
            raise
    finally:
        os.close(fd)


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
        card = Snapshot.read(found.path)
        if b"\r" in (card.data or b""):
            raise Refused("card_not_plain", "the card has carriage returns; it is not edited here")
        front = load_yaml(_front(card.data.decode("utf-8"))[0])
        fact_id = old.get("id") or f"{front.get('model_id') or subject}#{facet}"
        queue = Snapshot.read(data_dir / QUEUE)
        latest = None
        try:
            events = [json.loads(x) for x in (queue.data or b"").decode("utf-8").splitlines()
                      if x.strip()]
            for event in sorted(events, key=event_time):
                if event.get("event") == "collected" and event_target(event) == ("fact", fact_id):
                    latest = Claim.from_dict(event["claim"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Refused("registry_lookup_failed", "the queue does not parse") from None
        if latest is None or latest.collector.agent != AGENT or latest.collector.method != METHOD \
                or len(latest.sources) != 1 or "derivation" in old \
                or json.dumps(latest.value) != json.dumps(old.get("value")) \
                or latest.state != old.get("state"):
            raise Refused("changed_since_planning", "the latest claim is not a filing to finish")
        (ref,) = latest.sources
        fact = new_fact(old, ref)
        if json.dumps(fact, sort_keys=True, default=str) == \
                json.dumps(old, sort_keys=True, default=str):
            return found.path  # already finished
        try:
            new_text = replace_fact(card.data.decode("utf-8"), card=True, row_id=None,
                                    facet=facet, fact=fact, expect=old)
        except _OwnerRefused as error:
            raise Refused("changed_since_planning", error.detail) from None
        _check_only_the_block(card.data.decode("utf-8"), new_text)
        with open(queue.path, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if not _same(queue.path, queue.data) or not _same(card.path, card.data):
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


def main(argv: list[str] | None = None, *, request=_http_once) -> int:
    ap = _Parser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--subject", required=True, help="the model id")
    ap.add_argument("--facet", required=True)
    ap.add_argument("--source", help="the registered cite-only source id to read")
    ap.add_argument("--spans",
                    help='a JSON file (or - for stdin): {"quote": [...], "absent": [...]}')
    ap.add_argument("--region", help="one of the source's whole-page region ids (default: all)")
    ap.add_argument("--write", action="store_true", help="write the card and the queue")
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
                       region=args.region, request=request)
        written = str(apply(planned).relative_to(args.data_dir)) if args.write else None
    except Refused as refusal:
        out.update(outcome="refused", reason=refusal.reason, detail=refusal.detail)
        print(json.dumps(out))
        return 1
    out.update(outcome="cited", fact_id=planned.fact_id, quotes_found=planned.quotes,
               absent_checked=planned.absent, snapshot_ref=planned.ref.snapshot_ref,
               retrieved_at=planned.ref.retrieved_at.isoformat(),
               resolved_urls=[str(u) for u in planned.ref.resolved_urls], written=written)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
