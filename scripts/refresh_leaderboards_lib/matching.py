"""Row matching, staleness checks, and empty-cell publication marks."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from decision.verify import numbers_agree, parse_quantity
from scripts import model_160_evidence as readers
from scripts.model_143_evidence import evidence_key
from scripts.observation_dates import observation_metadata_date
from .constants import _OBSERVATION_SOURCE_URLS
from .helpers import _arena_reading_row
from .models import (
    BoardReading,
    OBSERVATION_DATE_TYPE,
    PublicationMark,
    RowFailure,
    _READ_DATE,
    _SOURCE_DATE_KEYS,
    _subject,
    _value,
)

#: layer fails at 30 (``accuracy.yaml``); this warns with nine days to spare.
STALE_AFTER_DAYS = 21


def left_stale_rows(
    cards: Mapping[str, Mapping[str, Any]],
    refreshed: set[tuple[str, tuple[object, ...]]],
    registered: Mapping[str, Any],
    *,
    observed_at: str,
) -> list[RowFailure]:
    """Live card rows this run did not re-date and that are past ``STALE_AFTER_DAYS``.

    ``cards`` maps a model id to its front matter; ``refreshed`` holds ``(model_id,
    evidence_key)`` of every row the run rewrites. A live row is one whose source the
    registry marks ``volatility: live``, the freshness layer's own test. It does not
    depend on a board having been read, so a board that failed to read is still caught.
    A row marked ``not_published_since`` is skipped, as the freshness layer skips it;
    Arena rows belong to the Arena scheduler.
    """
    today = date.fromisoformat(observed_at)
    stale: list[RowFailure] = []
    for model_id, front in sorted(cards.items()):
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if not isinstance(row, Mapping) or _publication_marked(row) or _arena_reading_row(row):
                continue
            if (model_id, evidence_key(dict(row))) in refreshed:
                continue
            refs = row.get("sources") or []
            ids = [ref.get("source_id") for ref in refs if isinstance(ref, Mapping)]
            if not any(getattr(registered.get(source_id), "volatility", "static") == "live"
                       for source_id in ids):
                continue
            seen = observation_metadata_date(row)  # the freshness layer's own lookup
            if seen is None:
                continue
            if (today - seen).days > STALE_AFTER_DAYS:
                stale.append(RowFailure(
                    model_id, str(row.get("benchmark_id")), str(row.get("source_url") or ""),
                    f"left stale: observed {seen.isoformat()}, not re-dated by this run",
                ))
    return stale


def _iso_day(value: object) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    return str(value or "").split("T", 1)[0]


def _source_measurement_date(row: Mapping[str, Any]) -> str | None:
    """The projector row's own measurement or publish day, when it has one."""
    for key in _SOURCE_DATE_KEYS:
        if value := row.get(key):
            return str(value).split("T", 1)[0]
    return None


def _evidence_date(board: BoardReading, row: Mapping[str, Any]) -> str:
    """Use the row's measurement date, or the live board's observation date."""
    return _source_measurement_date(row) or board.observed_at


def observation_dated(
    evidence_date: object, observed_at: object, *, source_dated: bool = False,
) -> bool:
    """True when the evidence day is the observation and the projector publishes no row date.

    ``source_dated`` is ``source_publishes_row_date`` for the row's source URL.
    A dated projector stays a measurement, including when this row's date is
    missing and when the measurement day is the observation day.
    """
    if source_dated:
        return False
    evidence, observed = _iso_day(evidence_date), _iso_day(observed_at)
    return bool(evidence) and evidence == observed


def source_publishes_row_date(source_url: str) -> bool:
    """True when this source URL's projector publishes a per-row date.

    The live writer, ``align_observation_cards`` and ``check_score_only`` all
    call this. The URL is the whole rule. A missing date on the projected row
    does not change it: Epoch sets ``date`` to ``None`` for an empty
    ``Started at``, and ``document`` drops that key. An unknown URL is dated.
    Only ``_OBSERVATION_SOURCE_URLS`` publish no per-row date.
    """
    return source_url not in _OBSERVATION_SOURCE_URLS


def align_observation_dating(row: Mapping[str, Any]) -> dict[str, Any]:
    """Make configuration text and date_type match an observation-dated row.

    ``source_publishes_row_date`` on the row's source URL decides. A dated
    projector stays as written, including when its date value is missing.
    An observation source whose evidence day is the observation day gets
    ``read <that date>`` and date_type ``evaluated``. The citation is the
    standalone word ``read``. ``re-read`` stays as written.
    """
    updated = dict(row)
    if not observation_dated(
        updated.get("evidence_date"),
        updated.get("observed_at"),
        source_dated=source_publishes_row_date(str(updated.get("source_url") or "")),
    ):
        return updated
    day = _iso_day(updated.get("evidence_date"))
    configuration = updated.get("configuration")
    if isinstance(configuration, str) and configuration:
        updated["configuration"] = _READ_DATE.sub(f"read {day}", configuration)
    if updated.get("date_type") == "published":
        updated["date_type"] = OBSERVATION_DATE_TYPE
    return updated


#: MODEL-524. Arena models the board renamed after the card's reading was filed:
#: the stored name -> the board's current name, matched literally and on Arena
#: boards only. Where the stored name has no unique row, the refresh refiles the
#: row under the board's name together with its reading, so the row names the
#: reading it carries. Nothing here is a fuzzy match: the board's name must be
#: one row's whole subject, so a "Non-Thinking" or other-dated row never matches.
ARENA_RENAMED: dict[str, str] = {
    "olmo-2-0325-32b-instruct": "OLMo 2 32B Instruct (0325)",
    "kimi-k2-0711-preview": "Kimi K2 Preview (0711)",
    "kimi-k2-0905-preview": "Kimi K2 Preview (0905)",
    "gemini-2.5-flash-lite-preview-06-17-thinking":
        "Gemini 2.5 Flash-Lite Preview (Thinking, 06-17)",
    # The 2026-11 renames. Anchor, executed by tests/test_arena_compound_qualifier.py
    # against the dataset's own rename record (tests/fixtures/leaderboard_refresh/
    # arena_rename_record_2026-10.json): at one commit the old name vanishes, the new
    # name appears, and only the new name continues its rating and votes.
    "c4ai-aya-expanse-32b": "Aya Expanse 32B",
    "c4ai-aya-expanse-8b": "Aya Expanse 8B",
    "c4ai-aya-vision-32b": "Aya Vision 32B",
    "command-r-plus-08-2024": "Command R+ (08-2024)",
    "gemini-2.5-flash-lite-preview-09-2025-no-thinking":
        "Gemini 2.5 Flash-Lite Preview (Non-Thinking, 09-2025)",
    "mistral-medium-2505": "Mistral Medium 3 (2505)",
    "mistral-medium-2508": "Mistral Medium 3.1 (2508)",
    "mistral-small-2506": "Mistral Small 3.2 (2506)",
    "gpt-5.3-chat-latest": "GPT-5.3 Chat",
    "solar-pro4": "Solar Pro 4",
}


def _plus_tokens(name: str) -> tuple[str, ...]:
    """The name's tokens in order, with ``+`` read as the word ``plus``.

    The verifier reads a name the same way (``verify._ordered_tokens``), so
    ``Command R+`` and ``Command R`` are two identifiers here as they are there.
    """
    return tuple(readers.normalise_name(name.replace("+", " plus ")).split())


def _exact_identifier_hits(
    hits: Sequence[Mapping[str, Any]], stored_name: str,
) -> list[Mapping[str, Any]]:
    """MODEL-524 item 3. Of several normalised hits, the rows whose identifier is
    exactly the stored one: the same tokens, in the same order, ``+`` included."""
    wanted = _plus_tokens(stored_name)
    return [row for row in hits if wanted and _plus_tokens(_subject(row)) == wanted]


_TWO_ROWS = "two dataset rows normalise to the stored name"


def _two_rows_reason(hits: Sequence[Mapping[str, Any]]) -> str:
    """The refusal when no hit is the stored identifier exactly: undetermined, both named."""
    names = ", ".join(repr(_subject(row)) for row in sorted(hits, key=_subject))
    return f"{_TWO_ROWS}; undetermined, no exact identifier match among {names}"


def _renamed_arena_row(board: BoardReading, stored_name: str) -> Mapping[str, Any] | None:
    """The one row whose subject is the board's current name for ``stored_name``."""
    current = ARENA_RENAMED.get(stored_name)
    if current is None or not board.key.startswith("arena:"):
        return None
    rows = [row for row in board.rows if _subject(row) == current]
    return rows[0] if len(rows) == 1 else None


def _name_candidates(board: BoardReading, evidence: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Rows whose name matches, before a versioned board narrows them by score."""
    wanted = str(evidence.get("model_id_as_evaluated") or "")
    effort = evidence.get("effort")
    without_claude = re.sub(r"^Claude[ -]", "", wanted)
    aliases = tuple(dict.fromkeys((wanted, without_claude, f"Claude {wanted}"
                                   if without_claude == wanted else wanted)))
    candidates = [row for row in board.rows if any(
        readers.normalise_name(_subject(row)) == readers.normalise_name(alias)
        for alias in aliases
    )]
    if len(candidates) != 1:
        _identity, named_effort = readers.split_model_cell(wanted)
        wanted_effort = effort or named_effort
        candidates = [
            row for row in board.rows
            if any(readers.split_model_cell(_subject(row))[0] ==
                   readers.split_model_cell(alias)[0] for alias in aliases)
            and (wanted_effort is None or readers._effort(row) in (None, wanted_effort))
        ]
    if not candidates:
        wanted_tokens = sorted(readers.normalise_name(wanted).split())
        candidates = [row for row in board.rows
                      if sorted(readers.normalise_name(_subject(row)).split()) == wanted_tokens
                      and (effort is None or readers._effort(row) in (None, effort))]
    return candidates


def _match(board: BoardReading, evidence: Mapping[str, Any]) -> Mapping[str, Any] | None:
    candidates = _name_candidates(board, evidence)
    if len(candidates) > 1:
        # Versioned boards can publish several immutable releases under one benchmark
        # name. Re-confirm the version already named by the card only when exactly one
        # source row still states its value; otherwise a null/failure beats a guess.
        agreeing = []
        for row in candidates:
            try:
                value = _value(board, row, evidence.get("unit"))
                quantity = readers.parse_quantity(str(value), evidence.get("unit"))
                if readers.numbers_agree(evidence.get("score"), evidence.get("unit"), quantity):
                    agreeing.append(row)
            except (KeyError, TypeError, ValueError):
                pass
        candidates = agreeing
    return candidates[0] if len(candidates) == 1 else None


def _cell_numeric(value: object) -> bool:
    """True for a real measurement, not an empty cell or a boolean."""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str) and value.strip():
        quantity = readers.parse_quantity(value)
        number = quantity.number if quantity is not None else None
        return (
            not isinstance(number, bool)
            and isinstance(number, (int, float))
            and math.isfinite(number)
        )
    return False


#: The least scored rows beside a row with an empty cell before that cell counts.
MARK_MIN_SCORED_NEIGHBOURS = 3
#: The fewest tracked card rows a board needs before "every tracked row is present"
#: proves anything. One tracked row is trivially present.
MARK_MIN_TRACKED_ROWS = 2

#: One card evidence row the refresh plans for a board in this run: its model id and the row.
TrackedRow = tuple[str, Mapping[str, Any]]


def _row_is_tracked(board: BoardReading, evidence: Mapping[str, Any]) -> bool:
    """A card evidence row the refresh plans for this board (the one filter both callers use)."""
    return (
        evidence.get("benchmark_id") in board.benchmark_ids
        and str(evidence.get("source_url") or "") in (board.card_urls or frozenset({board.source_url}))
    )


def _empty_cell_refusal(
    board: BoardReading,
    match: Mapping[str, Any],
    evidence: Mapping[str, Any],
    tracked: Sequence[TrackedRow],
) -> str | None:
    """Why an empty cell on a matched row is not evidence, or None when it is.

    Only a declared board may mark. The matched row carries the value key with a
    None value (a missing key is a re-shaped read). In the same read at least
    ``MARK_MIN_SCORED_NEIGHBOURS`` other rows are numeric, the board has at least
    ``MARK_MIN_TRACKED_ROWS`` tracked card rows, and every tracked row matches
    exactly one row of the read, so a page that served only its first rows, or
    lost a row, marks nothing. The test reads the board and the tracked set, never
    the order the rows are processed in. The empty string is "no unique row".
    """
    name = repr(evidence.get("model_id_as_evaluated"))
    if not board.explicit_empty_cells:
        return (
            f"empty cell for {name} on a board that does not declare empty cells; not marked"
        )
    if board.value_field not in match or match[board.value_field] is not None:
        return ""
    others = [row for row in board.rows if row is not match]
    if sum(1 for row in others if _cell_numeric(row.get(board.value_field))) < MARK_MIN_SCORED_NEIGHBOURS:
        return f"empty cell for {name} with fewer than {MARK_MIN_SCORED_NEIGHBOURS} other rows scored; not marked"
    if len(tracked) < MARK_MIN_TRACKED_ROWS:
        return f"empty cell for {name} on a board with a single tracked row; not marked"
    for model_id, row in tracked:
        if len(_name_candidates(board, row)) != 1:
            return (
                f"empty cell for {name} while the tracked row of {model_id} "
                f"({row.get('benchmark_id')}) is missing from the read; not marked"
            )
    return None


def _publication_marked(row: Mapping[str, Any]) -> bool:
    return row.get("not_published_since") not in (None, "")


def _last_seen(row: Mapping[str, Any]) -> str:
    observed = row.get("observed_at")
    if observed not in (None, ""):
        return _iso_day(observed)
    return _iso_day(row.get("evidence_date"))


def _empty_cell_mark(
    model_id: str,
    card: str,
    evidence: Mapping[str, Any],
    board: BoardReading,
) -> PublicationMark:
    if _publication_marked(evidence):
        kind, day = "still_marked", _iso_day(evidence.get("not_published_since"))
    else:
        kind, day = "newly_marked", board.observed_at
    return PublicationMark(
        kind=kind,
        card=card,
        model_id=model_id,
        benchmark=str(evidence.get("benchmark_id")),
        model=str(evidence.get("model_id_as_evaluated")),
        source=board.source_url,
        score=float(evidence["score"]),
        last_seen=_last_seen(evidence),
        day=day,
    )


def _numbers_close(claimed: float, found: object) -> bool:
    quantity = parse_quantity(str(found))
    return quantity is not None and numbers_agree(float(claimed), None, quantity)


def _matched_interval(
    row: Mapping[str, Any], score: float,
) -> tuple[tuple[float, float] | None, str | None]:
    """Rounded rating bounds that contain ``score``, or a reason not to write."""
    lower, upper = row.get("rating_lower"), row.get("rating_upper")
    if lower is None and upper is None:
        return None, None
    if lower is None or upper is None:
        return None, "matched row states only one side of the interval"
    lo, hi = round(float(lower), 2), round(float(upper), 2)
    if score < lo:
        lo = round(float(score), 2)
    if score > hi:
        hi = round(float(score), 2)
    if lo > hi or not (lo <= score <= hi):
        return None, "matched interval does not contain the score"
    if not _numbers_close(lo, lower) or not _numbers_close(hi, upper):
        return None, "matched interval does not contain the score"
    return (lo, hi), None


def _matched_rank(row: Mapping[str, Any]) -> int | None:
    value = row.get("rank")
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not number.is_integer():
        return None
    return int(number)


def _matched_votes(row: Mapping[str, Any]) -> int | None:
    value = row.get("vote_count")
    if value is None:
        value = row.get("n")
    if value is None:
        return None
    return int(value)
