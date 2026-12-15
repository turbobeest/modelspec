"""Score-only figure masking and effort-level refresh checks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from decision.verify import split_model_cell, structured_name_effort
from scripts import model_160_evidence as readers
from .helpers import (
    _MASK_HEX,
    _MASK_NUMBER,
    _mask_standalone_dates,
    _standalone_date_matches,
    _verifier_named_effort,
)
from .matching import ARENA_RENAMED, _iso_day
from .models import BoardReading, _READ_DATE, _subject
from .retelling import (
    _NUMBER_TOKEN,
    _format_like,
    _snapshot_removal_is_the_reading,
    _without_exact_snapshot_sentence,
)

def _mask_quoted_figures(text: str) -> str:
    """Standalone dates, then hex strings, then numbers, so only the wording remains."""
    masked = _mask_standalone_dates(text, "0")
    masked = _MASK_HEX.sub("0", masked)
    return _MASK_NUMBER.sub("0", masked)


def _text_outside_checked_figures(text: str) -> str:
    """Characters that are not a standalone ISO date and not a checked number token.

    The exact snapshot sentence is ignored, so removing it is not a wording
    change. A changed word inside that sentence no longer matches and stays.
    """
    text = _without_exact_snapshot_sentence(text)
    spans = [match.span() for match in _standalone_date_matches(text)]
    spans.extend((start, start + len(token)) for start, token in _uncovered_numbers(text))
    spans.sort()
    kept: list[str] = []
    cursor = 0
    for start, end in spans:
        if end <= cursor:
            continue
        if start < cursor:
            start = cursor
        kept.append(text[cursor:start])
        cursor = end
    kept.append(text[cursor:])
    return "".join(kept)


def _uncovered_numbers(text: str) -> list[tuple[int, str]]:
    """Numbers outside a date or a hex revision, with the index of each token."""
    covered = [match.span() for match in _standalone_date_matches(text)]
    covered.extend(match.span() for match in _MASK_HEX.finditer(text))
    found: list[tuple[int, str]] = []
    for match in _NUMBER_TOKEN.finditer(text):
        start, end = match.span()
        if any(left <= start and end <= right for left, right in covered):
            continue
        found.append((start, match.group(0)))
    return found


def _printed_forms(literal: str, after: Mapping[str, Any]) -> set[str]:
    """How the writer would print ``after``'s score, interval bounds and n."""
    forms: set[str] = set()
    values: list[float] = []
    score = after.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        values.append(float(score))
    interval = after.get("interval")
    if isinstance(interval, (list, tuple)) and len(interval) == 2:
        for bound in interval:
            if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                values.append(float(bound))
    count = after.get("n")
    if isinstance(count, (int, float)) and not isinstance(count, bool):
        values.append(float(count))
    for value in values:
        forms.add(_format_like(literal, value))
    return forms


def _changed_figures_are_the_reading(
    before: str, after_text: str, after: Mapping[str, Any],
) -> bool:
    """A changed number is the after row's own figure, a rank, or a date on that row.

    A date after the standalone word ``read`` may change only to the row's
    observed date. ``re-read`` is not that word. Any other changed date may
    become the row's evidence date, observed date, or verified date.
    Removing the snapshot sentence counts only when the quoted publish date
    changed. The same removal with the publish date left in place does not.
    """
    if _snapshot_removal_is_the_reading(before, after_text):
        before = _without_exact_snapshot_sentence(before)
    old_numbers = _uncovered_numbers(before)
    new_numbers = _uncovered_numbers(after_text)
    if len(old_numbers) != len(new_numbers):
        return False
    for (_old_at, old), (new_at, new) in zip(old_numbers, new_numbers, strict=True):
        if old == new:
            continue
        if re.search(r"(?i)\brank\s+$", after_text[:new_at]):
            continue
        if new not in _printed_forms(old, after):
            return False
    old_dates = _standalone_date_matches(before)
    new_dates = _standalone_date_matches(after_text)
    if len(old_dates) != len(new_dates):
        return False
    read_spans = [match.span() for match in _READ_DATE.finditer(before)]
    observed = _iso_day(after.get("observed_at"))
    allowed = {
        day for day in (
            _iso_day(after.get("evidence_date")),
            observed,
            _iso_day(after.get("verified_at")),
        ) if day
    }
    for old_match, new_match in zip(old_dates, new_dates, strict=True):
        old, new = old_match.group(1), new_match.group(1)
        if old == new:
            continue
        follows_read = any(
            left <= old_match.start() and old_match.end() <= right
            for left, right in read_spans
        )
        if follows_read:
            if new != observed:
                return False
            continue
        if new not in allowed:
            return False
    return True


#: Tokens ``structured_name_effort`` reads. ``maximum`` and ``default`` are not in that set.
_SPELLED_EFFORT = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
#: One parenthesis whose whole text is an effort level. A hyphen is not this.
_PARENTHETICAL_EFFORT = re.compile(
    r"\((minimal|low|medium|high|xhigh|max)\)",
    re.IGNORECASE,
)


def _canonical_structured_effort(name: object) -> str | None:
    """The effort a parenthesis names, in the verifier's canonical spelling."""
    found = structured_name_effort(str(name or ""))
    if found is None:
        return None
    return split_model_cell(f"({found})")[1]


def _effort_spelled_by_stored_name(model_id_as_evaluated: object) -> str | None:
    """The effort this stored name already spells.

    A parenthesis is the verifier's reading. A hyphen is not a separator, so
    only a last token that ``structured_name_effort`` would read counts.
    ``model-high-32k`` spells nothing.
    """
    named = _verifier_named_effort(model_id_as_evaluated)
    if named is not None:
        return named
    tokens = readers.normalise_name(str(model_id_as_evaluated or "")).split()
    if tokens and tokens[-1] in _SPELLED_EFFORT:
        return tokens[-1]
    return None


def _parenthetical_effort_for_stored_name(stored: str, dataset_name: str) -> str | None:
    """The shared effort when the two full names normalise to one row.

    Stem equality is not a match. A stored name that does not spell the
    dataset's effort, or spells a different one, matches nothing.
    """
    if readers.normalise_name(stored) != readers.normalise_name(dataset_name):
        return None
    spelled = _effort_spelled_by_stored_name(stored)
    found = _canonical_structured_effort(dataset_name)
    if spelled and found and spelled == found:
        return spelled
    return None


def _name_without_parenthetical_effort(name: str) -> tuple[str, str] | None:
    """Normalised stem and canonical level, when ``name`` has one effort parenthesis.

    A hyphenated token stays. A parenthesis that is not an effort level stays.
    Two effort parentheses are not a stem this rule can use.
    """
    matches = list(_PARENTHETICAL_EFFORT.finditer(name))
    if len(matches) != 1:
        return None
    level = split_model_cell(f"({matches[0].group(1)})")[1]
    canonical = _canonical_structured_effort(name)
    if level is None or canonical is None or level != canonical:
        return None
    stripped = f"{name[:matches[0].start()]} {name[matches[0].end():]}"
    stem = readers.normalise_name(stripped)
    if not stem:
        return None
    return stem, level


def _effort_stem_for_count(name: str) -> str | None:
    """Normalised stem when ``name`` is that model plus an effort already recognised.

    One effort parenthesis uses ``_name_without_parenthetical_effort``. A trailing
    hyphen or slug token uses ``_stem_without_trailing_effort``. Several effort
    parentheses are removed with ``_PARENTHETICAL_EFFORT``. ``(Preview)`` is not an
    effort token, so it stays in the name. ``(maximum)`` and ``(max effort)`` are
    outside the token set, so neither is a stem.
    """
    parsed = _name_without_parenthetical_effort(name)
    if parsed is not None:
        return parsed[0]
    if len(list(_PARENTHETICAL_EFFORT.finditer(name))) >= 2:
        return readers.normalise_name(_PARENTHETICAL_EFFORT.sub(" ", name)) or None
    stem = _stem_without_trailing_effort(name)
    if stem and stem != readers.normalise_name(name):
        return stem
    return None


def _same_name_effort_rows(
    board: BoardReading, stored_name: str,
) -> list[Mapping[str, Any]]:
    """Rows that spell ``stored_name`` plus an effort, in any recognised spelling.

    The list is every such row. It does not pick the card's level out of them.
    """
    wanted = readers.normalise_name(stored_name)
    if not wanted:
        return []
    return [
        row for row in board.rows
        if _effort_stem_for_count(_subject(row)) == wanted
    ]


def _parenthetical_effort_rows(
    board: BoardReading, stored_name: str,
) -> list[tuple[Mapping[str, Any], str]]:
    """Rows on this board whose effort parenthesis, removed, is ``stored_name``.

    The list is every such row. A caller that sees more than one refuses.
    This function does not pick the card's level out of them.
    """
    wanted = readers.normalise_name(stored_name)
    if not wanted:
        return []
    found: list[tuple[Mapping[str, Any], str]] = []
    for row in board.rows:
        parsed = _name_without_parenthetical_effort(_subject(row))
        if parsed is None:
            continue
        stem, level = parsed
        if stem == wanted:
            found.append((row, level))
    return found


def _card_effort_level(value: object) -> str | None:
    """The canonical effort already stored on the card, or None."""
    if value in (None, ""):
        return None
    return split_model_cell(f"({value})")[1]


def _effort_mismatch_reason(spelled: str | None) -> str:
    if spelled is None:
        return "dataset names an effort the stored name does not"
    return "stored name spells a different effort than the dataset row"


def _normalised_name_hits(
    board: BoardReading, stored_name: str,
) -> list[Mapping[str, Any]]:
    """Dataset rows whose full name normalises to ``stored_name`` itself.

    Claude aliases are not hits. Two hits is not a row.
    """
    wanted = readers.normalise_name(stored_name)
    if not wanted:
        return []
    return [
        row for row in board.rows
        if readers.normalise_name(_subject(row)) == wanted
    ]


def _stem_without_trailing_effort(name: str) -> str:
    """Normalised name with one trailing effort token removed.

    Used only to refuse a different-effort sibling, including when the hand-set
    count asks whether a slug spells one. Never to choose a row.
    """
    tokens = readers.normalise_name(name).split()
    if not tokens:
        return ""
    canonical = _canonical_structured_effort(name)
    last = tokens[-1]
    if last in _SPELLED_EFFORT and (canonical is None or canonical == last):
        return " ".join(tokens[:-1])
    return " ".join(tokens)


def _names_a_different_effort(
    board: BoardReading, stored_name: str, spelled: str | None,
) -> bool:
    """True when a dataset row spells another level of this same stem."""
    if not spelled:
        return False
    stem = _stem_without_trailing_effort(stored_name)
    if not stem:
        return False
    for row in board.rows:
        subject = _subject(row)
        found = _canonical_structured_effort(subject)
        if not found or found == spelled:
            continue
        if _stem_without_trailing_effort(subject) == stem:
            return True
    return False


def _renamed_by_alias(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """True when ``after`` is ``before`` refiled under its ``ARENA_RENAMED`` board name."""
    name = before.get("model_id_as_evaluated")
    return (
        isinstance(name, str)
        and ARENA_RENAMED.get(name) is not None
        and after.get("model_id_as_evaluated") == ARENA_RENAMED[name]
    )


def _same_name_or_renamed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return before.get("model_id_as_evaluated") == after.get("model_id_as_evaluated") \
        or _renamed_by_alias(before, after)


def _arena_effort_refresh_allowed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Null or empty effort may become the spelled level, and nothing else.

    The name must be the stored one, or its ``ARENA_RENAMED`` board name (the
    level is then read from the stored name, as before the rename)."""
    if not _same_name_or_renamed(before, after):
        return False
    old, new = before.get("effort"), after.get("effort")
    if old == new:
        return True
    if old not in (None, ""):
        return False
    spelled = _effort_spelled_by_stored_name(before.get("model_id_as_evaluated"))
    return spelled is not None and new == spelled
