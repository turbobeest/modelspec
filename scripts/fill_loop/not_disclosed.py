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
   ``new_host``, unclassed open candidate, or any unrecovered gate refusal on a ladder page or on
   an unresolvable/renamed ``source_id``, failing closed). Note that the gate does not log a
   ``login`` refusal reason today, and every refusal it does log (including
   ``engine_reader_reads``, ``redirect_to_cite_only_host``, ``redirect_to_retaining_host``,
   ``host_unreadable``, ``page_reads_exhausted``, ``page_truncated``, ``page_too_short``,
   ``page_unreadable``, ``host_unclassed``, and ``redirect_to_unclassed_host``) blocks until a
   strictly later clean silence read of that page clears it.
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
from decision.proof_record import _hex, silence_refusal_reason
from decision.quarantine_clearing import AttemptLog, _at, line_hash
from decision.retention import is_classified
from scripts.fill_loop import record
from scripts.fill_loop.config import Config
from scripts.fill_loop.hosts import Location, classed
from scripts.fill_loop.states import DISCOVERY, stands

_OPEN = ("known", "candidate")
#: Search skip reasons on a ladder rung that could hide the fact's value (condition 4).
VALUE_HIDING_SKIPS = frozenset({"host_unclassed", "new_host"})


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
    source_urls: Mapping[str, str] | None = None,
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
    all_sources: dict[str, str] = {}
    for sid, url in (source_urls or {}).items():
        if isinstance(sid, str) and isinstance(url, str) and sid and url:
            url_to_sid.setdefault(url, sid)
            all_sources[sid] = url
    official_urls: list[str] = []
    seen_official: set[str] = set()
    for entry in ladder_entries:
        url = entry["address"]
        sid = entry.get("source_id")
        if isinstance(sid, str) and sid:
            url_to_sid.setdefault(url, sid)
            all_sources.setdefault(sid, url)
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

    # Condition 3: valid agreed silences (complete, non-stale @2 silence, not cut short/too short,
    # and not superseded by a later non-silent counted @2 read of the same URL).
    parsed_refusals = _parse_refusals(refusals, model=model, facet=facet, epoch=epoch)
    valid_silent: dict[str, tuple[datetime, str, str]] = {}
    for idx, (raw, entry) in enumerate(epoch_pairs):
        if line_hash(raw) in named_stale or not _counted(entry):
            continue
        url = entry.get("url")
        if not isinstance(url, str):
            continue
        read_at = _at(entry.get("at"))
        readers = entry.get("readers")
        is_silence = (
            entry.get("outcome") == "silence"
            and entry.get("agreed") is True
            and entry.get("kind") == "silent"
            and isinstance(readers, list)
            and len(readers) == 2
            and all(isinstance(r, Mapping) and r.get("proof") == "silent"
                    and r.get("spans") == [] for r in readers)
        )
        if not is_silence:
            prev = valid_silent.get(url)
            if prev is not None and (read_at is None or read_at >= prev[0]):
                valid_silent.pop(url, None)
            continue
        page_sha = entry.get("page_sha256")
        text_sha = entry.get("text_sha256")
        if read_at is None or not (_hex(page_sha) and _hex(text_sha)):
            valid_silent.pop(url, None)
            continue
        sid = url_to_sid.get(url, "")
        next_at = _next_url_read_at(epoch_entries, idx, url=url)
        if silence_refusal_reason(
            refusals,
            subject=model,
            facet=facet,
            epoch=epoch,
            source_id=sid,
            read_at=read_at,
            next_read_at=next_at,
            sources=all_sources,
            url=url,
        ) is not None:
            valid_silent.pop(url, None)
            continue
        prev = valid_silent.get(url)
        if prev is None or read_at >= prev[0]:
            valid_silent[url] = (read_at, str(page_sha), str(text_sha))

    # Condition 4 (refusal side): fail closed on ANY unrecovered gate refusal for a ladder page
    # (or for an unresolvable/renamed source_id), unless a strictly later clean silence read of
    # that URL cleared it.
    for ref in parsed_refusals:
        reason = str(ref["reason"]) or "unknown"
        sid = str(ref["source_id"])
        ref_at = ref["at"]
        if not isinstance(ref_at, datetime):
            continue
        url = all_sources.get(sid)
        if url is not None and url not in seen_official:
            continue
        clean = valid_silent.get(url) if url is not None else None
        if clean is not None and clean[0] > ref_at:
            continue
        blocked.append(f"refusal:{reason}")

    # Condition 2: first rung read + >= 2 distinct official ladder pages cleanly silent with
    # distinct page and text hashes and >= 2 distinct resolved source IDs (matching
    # decision.proof_gate.prove_not_disclosed).
    first_rung_set = set(first_rung_urls)
    candidate_urls = [u for u in first_rung_urls if u in valid_silent and u in seen_official] + [
        u for u in official_urls if u in valid_silent and u not in first_rung_set
    ]
    ordered_urls: list[str] = []
    seen_page_shas: set[str] = set()
    seen_text_shas: set[str] = set()
    for u in candidate_urls:
        _, page_sha, text_sha = valid_silent[u]
        if page_sha in seen_page_shas or text_sha in seen_text_shas:
            continue
        seen_page_shas.add(page_sha)
        seen_text_shas.add(text_sha)
        ordered_urls.append(u)
    ordered_sids = tuple(dict.fromkeys(url_to_sid[u] for u in ordered_urls if u in url_to_sid))
    if not first_rung_set or not (first_rung_set & set(ordered_urls)):
        missing.append("first_rung_unread")
    if len(ordered_urls) < 2:
        missing.append("fewer_than_two_silences")
    elif len(ordered_sids) < 2:
        missing.append("fewer_than_two_source_ids")
    if blocked:
        missing.append("page_blocked")
    dedup_blocked = tuple(dict.fromkeys(blocked))
    return NotDisclosedCheck(
        eligible=not missing,
        missing_conditions=tuple(missing),
        silent_urls=tuple(ordered_urls),
        silent_source_ids=ordered_sids,
        first_rung_urls=tuple(first_rung_urls),
        blocked_reasons=dedup_blocked,
    )
