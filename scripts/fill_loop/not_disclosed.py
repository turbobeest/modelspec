"""Fill-loop step 3: evaluate the five ``not_disclosed`` conditions (docs/design/fill-loop.md §8.6).

Pure, offline evaluation over the fill-loop search record, the attempt log and the gate's
refusal log: nothing here fetches a page, invokes a reader or writes to disk.

A fact is eligible for multi-page ``not_disclosed`` only when all five conditions of §8.6 hold:
1. Every rung of its ladder has a standing search for the model no older than 90 days.
2. At least one open classed page from the first rung (the lab's own page for the model) was
   read, and at least two distinct official ladder pages in all were read in the fact's epoch.
3. Each of those reads ended in a complete non-stale template @2 agreed silence and was not
   refused as ``page_truncated`` or ``page_too_short``.
4. No page on the ladder is blocked for a reason that could hide the value (``host_unclassed``,
   ``new_host``, unclassed open candidate, or an unrecovered value-hiding gate refusal such as
   ``page_truncated``, ``page_too_short``, ``page_unreadable``, ``host_unclassed``,
   ``redirect_to_unclassed_host`` or ``login``).
5. Nothing is waiting in the epoch: no conflict, no ``found_by_one``, no proved value and no @1
   attempt line.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from decision.cited_reader import CONFIRM_TEMPLATE, TEMPLATE_V2
from decision.hold_evidence import REFUSAL_FIELDS, REFUSAL_RULE
from decision.owner_ruling import loads
from decision.proof import _counted, conflict, stale_lines
from decision.quarantine_clearing import AttemptLog, _at, line_hash
from decision.retention import is_classified
from scripts.fill_loop import record
from scripts.fill_loop.config import Config
from scripts.fill_loop.hosts import Location, classed
from scripts.fill_loop.states import DISCOVERY, stands

_OPEN = ("known", "candidate")
#: Search skip reasons on a ladder rung that could hide the fact's value (condition 4).
VALUE_HIDING_SKIPS = frozenset({"host_unclassed", "new_host"})
#: Gate refusal reasons on a ladder page that could hide the fact's value (condition 4).
VALUE_HIDING_REFUSALS = frozenset({
    "host_unclassed",
    "redirect_to_unclassed_host",
    "page_unreadable",
    "page_truncated",
    "page_too_short",
    "login",
})
#: Silence page-length refusal reasons that disqualify a silent read (condition 3).
SILENCE_PAGE_REFUSALS = frozenset({"page_truncated", "page_too_short"})


@dataclass(frozen=True)
class NotDisclosedCheck:
    """Result of checking §8.6's five conditions for one ``(model, facet, epoch)``."""

    eligible: bool
    missing_conditions: tuple[str, ...]
    silent_urls: tuple[str, ...]
    silent_source_ids: tuple[str, ...]
    first_rung_urls: tuple[str, ...]
    blocked_reasons: tuple[str, ...]


def _parse_refusals(refusals: Sequence[str], *, model: str, facet: str,
                    epoch: str) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for raw in refusals:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            obj = loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, Mapping) or set(obj) != set(REFUSAL_FIELDS) \
                or obj.get("rule") != REFUSAL_RULE or obj.get("kind") != "refusal":
            continue
        if (obj.get("subject"), obj.get("facet"), obj.get("epoch")) != (model, facet, epoch):
            continue
        at = _at(obj.get("at"))
        if at is None:
            continue
        out.append({
            "source_id": str(obj.get("source_id") or ""),
            "reason": str(obj.get("reason") or ""),
            "at": at,
        })
    return out


def _next_url_read_at(entries: Sequence[Mapping[str, object]], index: int, *,
                      url: str) -> datetime | None:
    for entry in entries[index + 1:]:
        if entry.get("url") == url and entry.get("template") == TEMPLATE_V2:
            at = _at(entry.get("at"))
            if at is not None:
                return at
    return None


def _silence_refused(parsed_refusals: Sequence[Mapping[str, object]], *, source_id: str | None,
                     read_at: datetime, next_read_at: datetime | None) -> str | None:
    if not source_id:
        return None
    for ref in parsed_refusals:
        if ref["source_id"] != source_id or ref["reason"] not in SILENCE_PAGE_REFUSALS:
            continue
        ref_at = ref["at"]
        assert isinstance(ref_at, datetime)
        if ref_at < read_at:
            continue
        if next_read_at is not None and ref_at >= next_read_at:
            continue
        return str(ref["reason"])
    return None


def check_not_disclosed(
    *,
    model: str,
    facet: str,
    epoch: str,
    config: Config,
    locs: Sequence[Location],
    classified: frozenset[str],
    search_lines: Sequence[dict],
    attempt_log: AttemptLog,
    refusals: Sequence[str] = (),
    source_urls: Mapping[str, str] = (),
    today: date,
) -> NotDisclosedCheck:
    """Evaluate all five conditions of ``docs/design/fill-loop.md`` §8.6.

    ``source_urls`` maps registered ``source_id`` -> URL so attempt-log URLs map back to
    ``source_id``s when matching refusal lines and returning ``silent_source_ids``."""
    missing: list[str] = []
    blocked: list[str] = []

    scope = config.facts.get(facet)
    if scope is None or not scope.searched or not scope.ladder:
        return NotDisclosedCheck(False, ("no_ladder",), (), (), (), ())
    if not locs:
        return NotDisclosedCheck(False, ("no_first_party_host",), (), (), (), ())
    if not classed(locs, classified):
        return NotDisclosedCheck(False, ("host_unclassed",), (), (), (), ("locs:host_unclassed",))

    # Condition 1: every rung of the ladder has a standing search <= 90 days old.
    missing_rungs = tuple(
        rung for rung in scope.ladder
        if not stands(search_lines, model, rung, classified=classified, today=today)
    )
    if missing_rungs:
        missing.append("ladder_search_incomplete")

    # Gather ladder entries from registered + ladder rungs + discovery.
    ladder_entries = record.addresses(search_lines, model, (*scope.ladder, DISCOVERY), today=today)
    url_to_sid: dict[str, str] = {}
    for sid, url in source_urls.items():
        if isinstance(sid, str) and isinstance(url, str) and sid and url:
            url_to_sid.setdefault(url, sid)
    official_urls: list[str] = []
    seen_official: set[str] = set()
    for entry in ladder_entries:
        url = entry["address"]
        sid = entry.get("source_id")
        if isinstance(sid, str) and sid:
            url_to_sid.setdefault(url, sid)
        if entry["decision"] in _OPEN:
            if is_classified(entry["host"], classified):
                if url not in seen_official:
                    seen_official.add(url)
                    official_urls.append(url)
            else:
                blocked.append("search:host_unclassed")
        elif entry["decision"] == "skipped" and entry["reason"] in VALUE_HIDING_SKIPS:
            blocked.append(f"search:{entry['reason']}")

    # First-rung open classed pages (from the first rung's newest fresh search_done line).
    first_rung = scope.ladder[0]
    first_line = record._newest(search_lines, model, "search_done", first_rung, today)
    first_rung_urls: list[str] = []
    if first_line is not None:
        for entry in first_line["addresses"]:
            if entry["decision"] in _OPEN and is_classified(entry["host"], classified):
                url = entry["address"]
                if url not in first_rung_urls:
                    first_rung_urls.append(url)

    # Filter attempt log to this (model, facet, epoch).
    epoch_pairs = [
        (raw, entry)
        for raw, entry in zip(attempt_log.lines, attempt_log.entries, strict=True)
        if (entry.get("subject"), entry.get("facet"), entry.get("epoch"))
        == (model, facet, epoch)
    ]
    epoch_raws = [raw for raw, _ in epoch_pairs]
    epoch_entries = [entry for _, entry in epoch_pairs]

    # Condition 5: nothing is waiting (no @1 line, no conflict, no found_by_one, no proved value).
    if any(e.get("template") not in (TEMPLATE_V2, CONFIRM_TEMPLATE) for e in epoch_entries):
        missing.append("epoch_not_v2")
    named_stale = stale_lines(epoch_entries)
    waiting = False
    try:
        if conflict(epoch_entries, facet, raws=epoch_raws):
            waiting = True
    except ValueError:
        waiting = True
    for raw, entry in epoch_pairs:
        if line_hash(raw) in named_stale or not _counted(entry):
            continue
        if entry.get("outcome") == "found_by_one":
            waiting = True
        elif any(isinstance(r, Mapping) and r.get("proof") == "proved"
                 for r in (entry.get("readers") or ())):
            waiting = True
    if waiting:
        missing.append("waiting_outcome")

    # Condition 3: valid agreed silences (complete, non-stale @2 silence, not cut short/too short).
    parsed_refusals = _parse_refusals(refusals, model=model, facet=facet, epoch=epoch)
    valid_silent_at: dict[str, datetime] = {}
    for idx, (raw, entry) in enumerate(epoch_pairs):
        if line_hash(raw) in named_stale or not _counted(entry):
            continue
        if entry.get("outcome") != "silence" or entry.get("agreed") is not True \
                or entry.get("kind") != "silent":
            continue
        readers = entry.get("readers")
        if not isinstance(readers, list) or len(readers) != 2 \
                or not all(isinstance(r, Mapping) and r.get("proof") == "silent" for r in readers):
            continue
        url = entry.get("url")
        read_at = _at(entry.get("at"))
        if not isinstance(url, str) or read_at is None:
            continue
        sid = url_to_sid.get(url)
        next_at = _next_url_read_at(epoch_entries, idx, url=url)
        if _silence_refused(parsed_refusals, source_id=sid, read_at=read_at,
                            next_read_at=next_at) is not None:
            continue
        prev = valid_silent_at.get(url)
        if prev is None or read_at > prev:
            valid_silent_at[url] = read_at

    # Condition 4 (refusal side): any unrecovered value-hiding refusal on a ladder page blocks.
    sid_to_url = {sid: url for url, sid in url_to_sid.items()}
    ladder_sids = {url_to_sid[u] for u in official_urls if u in url_to_sid}
    for ref in parsed_refusals:
        reason = str(ref["reason"])
        if reason not in VALUE_HIDING_REFUSALS:
            continue
        sid = str(ref["source_id"])
        ref_at = ref["at"]
        assert isinstance(ref_at, datetime)
        if ladder_sids and sid and sid not in ladder_sids and sid not in source_urls:
            continue
        url = sid_to_url.get(sid) or source_urls.get(sid)
        clean_at = valid_silent_at.get(url) if url else None
        if clean_at is not None and clean_at > ref_at:
            continue
        blocked.append(f"refusal:{reason}")

    # Condition 2: first rung read + >= 2 distinct official ladder pages cleanly silent.
    valid_official_urls = [u for u in official_urls if u in valid_silent_at]
    first_rung_set = set(first_rung_urls)
    if not first_rung_set or not (first_rung_set & set(valid_official_urls)):
        missing.append("first_rung_unread")
    if len(valid_official_urls) < 2:
        missing.append("fewer_than_two_silences")
    if blocked:
        missing.append("page_blocked")

    # Order silent URLs with first-rung page(s) first, then other official silent pages.
    ordered_urls = [u for u in first_rung_urls if u in valid_silent_at] + [
        u for u in valid_official_urls if u not in first_rung_set
    ]
    ordered_sids = tuple(url_to_sid[u] for u in ordered_urls if u in url_to_sid)
    dedup_blocked = tuple(dict.fromkeys(blocked))
    return NotDisclosedCheck(
        eligible=not missing,
        missing_conditions=tuple(missing),
        silent_urls=tuple(ordered_urls),
        silent_source_ids=ordered_sids,
        first_rung_urls=tuple(first_rung_urls),
        blocked_reasons=dedup_blocked,
    )
