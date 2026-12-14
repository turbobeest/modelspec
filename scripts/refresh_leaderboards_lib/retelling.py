"""Reading retelling and configuration date settlement."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from .helpers import _mask_standalone_dates, _standalone_date_strings, _verifier_named_effort
from .matching import _iso_day, _numbers_close
from .models import RowObservation, _retell_read_day

_REVISION_QUOTE = re.compile(r"(?i)\brevision\s+([0-9a-f]{7,40})\b")
_PUBLISH_QUOTE = re.compile(
    r"(?i)\b(?:publication date|leaderboard_publish_date)\s+(\d{4}-\d{2}-\d{2})\b"
)
_OBSERVED_QUOTE = re.compile(r"(?i)\bObserved\s+(\d{4}-\d{2}-\d{2})\b")
_RATING_QUOTE = re.compile(r"(?i)\brating\s+(-?\d+(?:\.\d+)?)")
_BRACKET_QUOTE = re.compile(r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]")
_CI_QUOTE = re.compile(
    r"(?i)\b(?:ci|interval)\s+(-?\d+(?:\.\d+)?)\s*[-–]\s*(-?\d+(?:\.\d+)?)"
)
_VOTES_QUOTE = re.compile(r"(?i)(?<!\w)(-?\d+(?:\.\d+)?)\s+votes\b")
_RANK_QUOTE = re.compile(r"(?i)\brank\s+(\d+)\b")
_EFFORT_QUOTE = re.compile(
    r"(?i)(\(effort:\s*)(minimal|low|medium|high|xhigh|max)\b"
)
# A number directly before a full stop is a token. A decimal point is part of the number.
_NUMBER_TOKEN = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?!\w|\.\d)")
_TICKET_ID = re.compile(r"[A-Z]+-\d+")


def _format_like(literal: str, value: float) -> str:
    if "." in literal:
        return f"{value:.{len(literal.split('.', 1)[1])}f}"
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return str(int(rounded))
    return f"{value:.2f}"


class ConfigurationDateError(Exception):
    """The configuration states a date the writer cannot retell."""


_DATE_THE_WRITER_CANNOT_RETELL = "configuration states a date the writer cannot retell"
#: ``read <date>`` immediately after the quoted publish date. ``re-read`` does not match.
_READ_BESIDE_PUBLISH = re.compile(
    r"(?i)((?:publication date|leaderboard_publish_date)\s+\d{4}-\d{2}-\d{2}\s*,\s*read )"
    r"\d{4}-\d{2}-\d{2}\b"
)
_SNAPSHOT_SENTENCE = re.compile(
    r"(?:(?<=\.) |\A)"
    r"The live arena\.ai board read \d{4}-\d{2}-\d{2} still shows this snapshot "
    r"\(same vote counts\)\."
)


def _fraction_decimals(value: float) -> int:
    fraction = format(Decimal(str(value)), "f").partition(".")[2]
    return len(fraction.rstrip("0"))


def _score_is_precision_repair(old: object, new: object) -> bool:
    """True when ``old`` has more than two decimals and rounds to ``new``."""
    if isinstance(old, bool) or isinstance(new, bool):
        return False
    if not isinstance(old, (int, float)) or not isinstance(new, (int, float)):
        return False
    if float(old) == float(new):
        return False
    return _fraction_decimals(float(old)) > 2 and round(float(old), 2) == float(new)


def _without_exact_snapshot_sentence(text: str) -> str:
    """Remove the one sentence that says the live board still shows this snapshot."""
    while True:
        match = _SNAPSHOT_SENTENCE.search(text)
        if match is None:
            return text
        rest = text[:match.start()] + text[match.end():]
        text = rest.lstrip() if match.start() == 0 else rest


def _quoted_publish_changed(before: str, after: str) -> bool:
    old = set(_PUBLISH_QUOTE.findall(before))
    new = set(_PUBLISH_QUOTE.findall(after))
    return bool(old and new and old != new)


def _snapshot_removal_is_the_reading(before: str, after: str) -> bool:
    return (
        _quoted_publish_changed(before, after)
        and _SNAPSHOT_SENTENCE.search(before) is not None
        and _SNAPSHOT_SENTENCE.search(after) is None
    )


def _settle_configuration_dates(
    original: str, text: str, *, new_publish: str | None, new_observed: str,
) -> str:
    """Retell a read date beside the quoted publish date, or drop the snapshot sentence.

    When the quoted publish date is unchanged, only ``read <date>`` beside it
    becomes this run's observed date; the rest of ``text`` is returned as
    received. When it changed, ``read <date>`` immediately after that date becomes this
    run's observed date, and the sentence that says the live board still shows
    this snapshot is removed. A standalone ISO date that is neither the new
    publish date nor the observed date is refused. A date inside an id, a
    path, a backticked span, or a URL is left as written.
    """
    quoted = set(_PUBLISH_QUOTE.findall(original))
    if not (new_publish and quoted and any(day != new_publish for day in quoted)):
        if quoted:
            # The publish date is unchanged. A read day beside it is still this
            # run's reading, so retell it; nothing else in the text moves.
            return _READ_BESIDE_PUBLISH.sub(
                lambda match: f"{match.group(1)}{new_observed}", text,
            )
        return text
    text = _READ_BESIDE_PUBLISH.sub(lambda match: f"{match.group(1)}{new_observed}", text)
    text = _without_exact_snapshot_sentence(text)
    allowed = {day for day in (new_publish, new_observed) if day}
    if any(day not in allowed for day in _standalone_date_strings(text)):
        raise ConfigurationDateError(_DATE_THE_WRITER_CANNOT_RETELL)
    return text


def _retell_reading(
    text: object,
    *,
    old_score: float,
    new_score: float,
    old_interval: object,
    new_interval: tuple[float, float] | None,
    old_n: object,
    new_n: int | None,
    old_dates: tuple[str, ...],
    new_publish: str | None,
    new_observed: str,
    new_revision: str,
    new_effort: str | None,
    new_rank: int | None = None,
) -> str | None:
    """Rewrite quoted publish date, rating, interval, votes, rank and revision.

    Returns None when a labeled quote cannot be replaced without leaving the
    previous reading in the sentence. The stale check reads the sentence with
    standalone ISO dates and ticket ids removed, and it does not watch the old rank.
    A sentence that quotes none of those is returned unchanged. A quoted rank
    with no replacement rank is refused. When the quoted publish date changes,
    a ``read <date>`` beside it becomes this run's observed date and the
    snapshot sentence is removed. A standalone date that is neither of those
    is refused. A date inside an id, a path, a backticked span, or a URL stays.
    """
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    original = text
    unsafe = False
    quoted_score = False
    quoted_interval = False
    quoted_votes = False
    quoted_rank = False
    quoted_publish = False
    quoted_revision = False
    old_hex = ""
    loose_numbers: list[float] = []

    def rating(match: re.Match[str]) -> str:
        nonlocal unsafe, quoted_score
        literal = match.group(1)
        if not _numbers_close(old_score, literal):
            unsafe = True
            return match.group(0)
        quoted_score = True
        return match.group(0).replace(literal, _format_like(literal, new_score), 1)

    def bounds(match: re.Match[str]) -> str:
        nonlocal unsafe, quoted_interval
        left, right = match.group(1), match.group(2)
        if new_interval is None:
            unsafe = True
            return match.group(0)
        if old_interval is None:
            # The interval is quoted in the sentence and absent from the field.
            # Rewrite it only when the quote contains the score it belongs to.
            low, high = float(left), float(right)
            if low > high or not (low <= float(old_score) <= high):
                unsafe = True
                return match.group(0)
            loose_numbers.extend((low, high))
        else:
            low, high = old_interval
            if not _numbers_close(float(low), left) or not _numbers_close(float(high), right):
                unsafe = True
                return match.group(0)
        quoted_interval = True
        rewritten = match.group(0).replace(left, _format_like(left, new_interval[0]), 1)
        return rewritten.replace(right, _format_like(right, new_interval[1]), 1)

    def votes(match: re.Match[str]) -> str:
        nonlocal unsafe, quoted_votes
        literal = match.group(1)
        if new_n is None:
            unsafe = True
            return match.group(0)
        if old_n is not None and not _numbers_close(float(old_n), literal):
            unsafe = True
            return match.group(0)
        if old_n is None:
            loose_numbers.append(float(literal))
        quoted_votes = True
        return match.group(0).replace(literal, _format_like(literal, float(new_n)), 1)

    def rank(match: re.Match[str]) -> str:
        nonlocal unsafe, quoted_rank
        literal = match.group(1)
        if new_rank is None:
            unsafe = True
            return match.group(0)
        quoted_rank = True
        return match.group(0).replace(literal, str(int(new_rank)), 1)

    def published(match: re.Match[str]) -> str:
        nonlocal unsafe, quoted_publish
        if not new_publish:
            unsafe = True
            return match.group(0)
        quoted_publish = True
        return match.group(0).replace(match.group(1), new_publish, 1)

    def observed(match: re.Match[str]) -> str:
        return match.group(0).replace(match.group(1), new_observed, 1)

    hexes = {item.lower() for item in _REVISION_QUOTE.findall(text)}
    if len(hexes) > 1:
        return None
    vote_quotes = {float(value) for value in _VOTES_QUOTE.findall(text)}
    if len(vote_quotes) > 1:
        return None
    bracket_quotes = {(float(low), float(high)) for low, high in _BRACKET_QUOTE.findall(text)}
    if len(bracket_quotes) > 1:
        return None
    rank_quotes = {int(value) for value in _RANK_QUOTE.findall(text)}
    if len(rank_quotes) > 1:
        return None
    if hexes:
        old_hex = next(iter(hexes))
        if not new_revision:
            return None
        quoted_revision = True
        if not new_revision.lower().startswith(old_hex):
            shortened = new_revision.lower()[:len(old_hex)]

            def revision(match: re.Match[str]) -> str:
                return match.group(0).replace(match.group(1), shortened, 1)

            text = _REVISION_QUOTE.sub(revision, text)

    text = _RATING_QUOTE.sub(rating, text)
    text = _BRACKET_QUOTE.sub(bounds, text)
    text = _CI_QUOTE.sub(bounds, text)
    text = _VOTES_QUOTE.sub(votes, text)
    text = _RANK_QUOTE.sub(rank, text)
    text = _PUBLISH_QUOTE.sub(published, text)
    text = _OBSERVED_QUOTE.sub(observed, text)
    if new_effort and _EFFORT_QUOTE.search(text):
        found_levels = {match.group(2).casefold() for match in _EFFORT_QUOTE.finditer(text)}
        if len(found_levels) > 1:
            return None
        text = _EFFORT_QUOTE.sub(lambda match: f"{match.group(1)}{new_effort}", text)
    if unsafe:
        return None
    if quoted_score or quoted_interval or quoted_votes or quoted_rank:
        watched: list[float] = []
        if quoted_score:
            watched.append(float(old_score))
        if quoted_interval and old_interval is not None:
            watched.extend(float(item) for item in old_interval)
        if quoted_votes and old_n is not None:
            watched.append(float(old_n))
        watched.extend(loose_numbers)
        fresh = [float(new_score)]
        if new_interval is not None:
            fresh.extend(new_interval)
        if new_n is not None:
            fresh.append(float(new_n))
        if quoted_rank and new_rank is not None:
            fresh.append(float(new_rank))
        checked = _TICKET_ID.sub(" ", _mask_standalone_dates(text, " "))
        for token in _NUMBER_TOKEN.findall(checked):
            value = float(token)
            stale = any(_numbers_close(old, value) for old in watched)
            current = any(_numbers_close(item, value) for item in fresh)
            if stale and not current:
                return None
    text = _settle_configuration_dates(
        original, text, new_publish=new_publish, new_observed=new_observed,
    )
    if quoted_publish:
        allowed = {day for day in (new_publish, new_observed) if day}
        for day in old_dates:
            if day and day not in allowed and day in text:
                return None
    if quoted_revision and old_hex and old_hex in text:
        if not new_revision.lower().startswith(old_hex):
            return None
    return text


def _copy_matched_reading(
    old: Mapping[str, Any], observation: RowObservation, *, observed_at: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Copy the matched reading onto ``old``. None when that would contradict it."""
    new = dict(old)
    new.pop("not_published_since", None)
    if not observation.reading_checked:
        new["score"] = observation.new_value
        # A re-confirmed row was read on this run's day; its one ``read <date>`` says so.
        if isinstance(old.get("configuration"), str):
            new["configuration"] = _retell_read_day(old["configuration"], _iso_day(observed_at))
        return new, None
    stored_effort = old.get("effort")
    named_effort = None if observation.name_word \
        else _verifier_named_effort(old.get("model_id_as_evaluated"))
    # Null effort may become the level the stored name already spells.
    # A stored effort stays. The dry run refuses a level the dataset does not show.
    if stored_effort in (None, "") and observation.reading_effort:
        written_effort = observation.reading_effort
    elif stored_effort in (None, "") and named_effort is not None:
        written_effort = named_effort
    else:
        written_effort = None if stored_effort in (None, "") else stored_effort
    if old.get("interval") is not None and observation.reading_interval is None:
        return None, "matched row does not state the interval this row quotes"
    if old.get("n") is not None and observation.reading_n is None:
        return None, "matched row does not state the vote count this row quotes"
    if _RANK_QUOTE.search(str(old.get("configuration") or "")) and observation.reading_rank is None:
        return None, "configuration quotes a rank the matched row does not state"
    new["score"] = observation.new_value
    if observation.reading_name:
        new["model_id_as_evaluated"] = observation.reading_name
    if observation.reading_interval is not None:
        new["interval"] = [observation.reading_interval[0], observation.reading_interval[1]]
    if observation.reading_n is not None:
        new["n"] = observation.reading_n
    if written_effort is not None and stored_effort != written_effort:
        new["effort"] = written_effort
    old_dates = tuple(dict.fromkeys(filter(None, (
        _iso_day(old.get("evidence_date")), _iso_day(old.get("observed_at")),
    ))))
    try:
        told = _retell_reading(
            old.get("configuration") or "",
            old_score=float(old.get("score")),
            new_score=float(observation.new_value),
            old_interval=old.get("interval"),
            new_interval=observation.reading_interval,
            old_n=old.get("n"),
            new_n=observation.reading_n,
            old_dates=old_dates,
            new_publish=observation.reading_publish_date,
            new_observed=_iso_day(observed_at),
            new_revision=observation.reading_revision,
            new_effort=written_effort,
            new_rank=observation.reading_rank,
        )
    except ConfigurationDateError:
        return None, _DATE_THE_WRITER_CANNOT_RETELL
    if told is None:
        return None, "configuration still quotes the previous reading"
    if told != (old.get("configuration") or ""):
        new["configuration"] = told
    new.pop("benchmark_version", None)
    new["benchmark_version"] = old.get("benchmark_version")
    return new, None
