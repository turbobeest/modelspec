"""Score-only diff guard (check_score_only) and row refresh validation."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from decision.log_segments import rotated_log_of
from scripts.model_143_evidence import evidence_id
from .first_rows import first_row_host_class
from .guard_effort import (
    _arena_effort_refresh_allowed,
    _changed_figures_are_the_reading,
    _mask_quoted_figures,
    _renamed_by_alias,
    _text_outside_checked_figures,
)
from .helpers import (
    _ALLOWED_EVIDENCE_FIELDS,
    _arena_reading_row,
    _body,
    _files,
    _front,
    _reading_refreshed,
)
from .matching import _iso_day, observation_dated, source_publishes_row_date
from .models import (
    ARENA_BOARDS,
    ARENA_DATASET_ROOT,
    COLLECTOR,
    FIRST_ROWS_PER_RUN,
    FIRST_ROW_BOARD_PREFIXES,
    FIRST_ROW_HOST_CLASSES,
    OBSERVATION_DATE_TYPE,
    ROOT,
    ScoreOnlyResult,
    _READ_DATE,
    _retell_read_day,
)
from .planning import _publication_only
from .retelling import _snapshot_removal_is_the_reading, _without_exact_snapshot_sentence
from .transport import load_terms

def _row_allows_refresh(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """A refresh may change score, dates, id and the source snapshot.

    On a refreshed Arena dataset-root row, ``interval`` and ``n`` may change.
    ``configuration`` may change only when the two strings match after dates,
    hex strings and numbers are masked, every character outside a checked
    number token and a standalone ISO date is byte-identical, and every
    changed number is the after row's score, an interval bound, ``n``, or the
    number after ``rank``. A date after the standalone word ``read`` may
    become only the row's observed date. Any other changed date may become
    the row's evidence date, observed date, or verified date. The sentence ``The
    live arena.ai board read <date> still shows this snapshot (same vote
    counts).`` may be removed when the quoted publish date changed. A changed
    word elsewhere still fails. A digit glued to a letter, a hex string,
    and a run of 7 digits stay in that byte comparison. ``effort`` may change
    only from null or empty to the level the unchanged ``model_id_as_evaluated``
    already spells, in parentheses or as its trailing hyphen token.
    ``benchmark_version`` never changes. On every other row, when
    ``source_publishes_row_date`` is false and the new evidence day is the
    observation, a row may replace the standalone word ``read`` plus a date
    in the configuration, and change date_type from ``published`` to
    ``evaluated``. ``re-read`` is not that citation. A dated projector keeps
    both fields, including when this row's date value is missing. An unknown
    source URL does too.
    """
    was, now = before.get("not_published_since"), after.get("not_published_since")
    if was not in (None, "") and now not in (None, "") and was != now:
        return False
    refreshed = _reading_refreshed(before, after)
    old, new = dict(before), dict(after)
    for key in _ALLOWED_EVIDENCE_FIELDS:
        old.pop(key, None)
        new.pop(key, None)
    if refreshed and _arena_reading_row(before) and _arena_reading_row(after):
        # A refiled alias row names the reading it carries; no other field may use this.
        if _renamed_by_alias(before, after):
            old.pop("model_id_as_evaluated", None)
            new.pop("model_id_as_evaluated", None)
        for key in ("interval", "n"):
            old.pop(key, None)
            new.pop(key, None)
        before_configuration = str(before.get("configuration") or "")
        after_configuration = str(after.get("configuration") or "")
        if _snapshot_removal_is_the_reading(before_configuration, after_configuration):
            before_configuration = _without_exact_snapshot_sentence(before_configuration)
        if (
            _mask_quoted_figures(before_configuration) == _mask_quoted_figures(after_configuration)
            and _text_outside_checked_figures(before_configuration)
            == _text_outside_checked_figures(after_configuration)
            and _changed_figures_are_the_reading(before_configuration, after_configuration, after)
        ):
            old.pop("configuration", None)
            new.pop("configuration", None)
        if _arena_effort_refresh_allowed(before, after):
            old.pop("effort", None)
            new.pop("effort", None)
    dated_by_source = source_publishes_row_date(str(before.get("source_url") or ""))
    if old.get("configuration") != new.get("configuration"):
        retold_at_observed = new.get("configuration") == _retell_read_day(
            old.get("configuration"), _iso_day(after.get("observed_at")),
        )
        if not retold_at_observed:
            if not observation_dated(
                after.get("evidence_date"), after.get("observed_at"),
                source_dated=dated_by_source,
            ):
                return False
            expected = _READ_DATE.sub(
                f"read {_iso_day(after.get('evidence_date'))}",
                str(old.get("configuration") or ""),
            )
            if expected != str(new.get("configuration") or ""):
                return False
        old.pop("configuration", None)
        new.pop("configuration", None)
    if old.get("date_type") != new.get("date_type"):
        if not (
            observation_dated(
                after.get("evidence_date"), after.get("observed_at"), source_dated=dated_by_source,
            )
            and old.get("date_type") == "published"
            and new.get("date_type") == OBSERVATION_DATE_TYPE
        ):
            return False
        old.pop("date_type", None)
        new.pop("date_type", None)
    old.pop("not_published_since", None)
    new.pop("not_published_since", None)
    return old == new


def _fronts_match_after_refresh(
    before_front: Mapping[str, Any], after_front: Mapping[str, Any],
) -> bool:
    before, after = copy.deepcopy(dict(before_front)), copy.deepcopy(dict(after_front))
    before_rows = list(((before.get("benchmarks") or {}).get("evidence") or []))
    after_rows = list(((after.get("benchmarks") or {}).get("evidence") or []))
    if len(before_rows) != len(after_rows):
        return False
    if any(not _row_allows_refresh(old, new) for old, new in zip(before_rows, after_rows)):
        return False
    for front in (before, after):
        benchmarks = front.get("benchmarks")
        if isinstance(benchmarks, dict):
            benchmarks["evidence"] = []
    return before == after


def _appended_log_lines(before: Path, after: Path) -> list[Mapping[str, Any]]:
    """The verification log lines ``after`` appended to ``before``; [] when it was rewritten.
    The log is the legacy file, then its monthly segments in name order (MODEL-599)."""
    from decision.log_segments import read_log_bytes

    rel = "verification/log.jsonl"
    old, new = read_log_bytes(before / rel), read_log_bytes(after / rel)
    if not new.startswith(old):
        return []
    lines = []
    for line in new[len(old):].decode("utf-8").splitlines():
        if line.strip():
            try:
                lines.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return lines


def _first_row_refusal(
    model_id: str, before_rows: Sequence[Mapping[str, Any]], row: Mapping[str, Any],
    logged: Sequence[Mapping[str, Any]], terms: Mapping[str, str],
) -> str | None:
    """Why the guard refuses one appended evidence row as a first row, or None.

    The row is the weekly job's: an Arena board it reads, the dataset-root source URL
    the refresh matches on, a ``permits`` or ``restricts`` host, its own evidence id,
    dated by this run's observation, and one appended verification log line that
    verified it with the weekly refresh collector. The card had no row on that board.
    """
    benchmark = str(row.get("benchmark_id") or "")
    if "arena:" not in FIRST_ROW_BOARD_PREFIXES or benchmark not in ARENA_BOARDS:
        return "added row is not on a board the first-row filer reads"
    if str(row.get("source_url") or "") != ARENA_DATASET_ROOT:
        return "added row's source_url is not the Arena dataset root"
    host = first_row_host_class(ARENA_DATASET_ROOT, terms)
    if host not in FIRST_ROW_HOST_CLASSES:
        return f"added row's host is {host}"
    if any(old.get("benchmark_id") == benchmark for old in before_rows):
        return "added row is not the card's first row on that board"
    if row.get("id") != evidence_id(model_id, dict(row)):
        return "added row's id is not its evidence id"
    observed = _iso_day(row.get("observed_at"))
    if not observed or _iso_day(row.get("verified_at")) != observed:
        return "added row is not dated by this run's observation"
    expected = COLLECTOR.model_dump(mode="json")
    for line in logged:
        target = line.get("target") or {}
        if (target.get("kind") == "evidence" and target.get("id") == row.get("id")
                and line.get("collector") == expected and line.get("outcome") == "verified"
                and _iso_day(line.get("date")) == observed):
            return None
    return "added row has no verified log line from the weekly refresh collector"


def check_score_only(before: Path, after: Path, *, first_rows: bool = False,
                     terms: Mapping[str, str] | None = None) -> ScoreOnlyResult:
    """Mechanically prove a generated refresh did not add cards or alter identities.

    Existing evidence rows may change their score, observation/verification
    date, ID and source-snapshot binding. A refreshed Arena dataset-root row
    may also change its interval and vote count, a configuration whose wording
    is unchanged once dates, hex strings and numbers are masked, whose
    characters outside a checked number token and a standalone ISO date are
    byte-identical, and whose changed numbers are that row's own figures.
    That configuration may also replace the read date beside its publish date
    with the row's observed date, and drop the sentence that says the live
    board still shows this snapshot when the quoted publish date changed.
    Its effort may change from null to the level its model id already spells,
    in parentheses or as its trailing hyphen token.
    ``benchmark_version`` stays. A row whose source URL is an observation
    projector, dated by the observation, may also make its configuration's
    standalone ``read <date>`` and date_type match that date.
    A ``re-read`` phrase is not that edit. A dated projector keeps both fields,
    including when its date value is missing and when the stored evidence day
    already equals ``observed_at``. A row may also gain or lose
    ``not_published_since`` and nothing else; that change is its own class.
    One date replaced by another is refused. The key beside any other changed
    field is judged as that other field.
    Verification JSONL files may only grow.

    ``first_rows`` (MODEL-478) also accepts evidence rows appended to an existing
    card's list when each is a first row ``_first_row_refusal`` accepts, at most
    ``FIRST_ROWS_PER_RUN`` in all; ``terms`` is the source-terms register (default
    ``load_terms(ROOT)``), and an empty one refuses every first row. Such rows are
    counted under the class ``first_row``, which makes ``merge_class``
    ``human-review``: the pull request is labelled ``first-row`` and a person merges it.
    Without ``first_rows`` any change in the row count is refused, as before.
    """
    old, new = _files(before), _files(after)
    errors: list[str] = []
    classes: dict[str, int] = {}
    logged = _appended_log_lines(before, after) if first_rows else []
    register = (load_terms(ROOT) if terms is None else dict(terms)) if first_rows else {}
    for rel in sorted(new.keys() - old.keys()):
        if rel.startswith("models/") and rel.endswith(".md"):
            errors.append(f"card created: {rel}")
        elif rotated_log_of(rel) is None:  # a log or a new monthly segment (MODEL-599)
            errors.append(f"file created outside refresh outputs: {rel}")
    for rel in sorted(old.keys() - new.keys()):
        errors.append(f"file deleted: {rel}")
    for rel in sorted(old.keys() & new.keys()):
        if old[rel].read_bytes() == new[rel].read_bytes():
            continue
        if rel.startswith("models/") and rel.endswith(".md"):
            before_front, after_front = _front(old[rel]), _front(new[rel])
            before_rows = ((before_front.get("benchmarks") or {}).get("evidence") or [])
            after_rows = ((after_front.get("benchmarks") or {}).get("evidence") or [])
            if first_rows and len(after_rows) > len(before_rows):
                added = after_rows[len(before_rows):]
                model_id = str(after_front.get("model_id") or "")
                refusals = [
                    _first_row_refusal(model_id, before_rows, row, logged, register)
                    for row in added
                ]
                if len({str(row.get("benchmark_id")) for row in added}) != len(added):
                    refusals.append("two rows added on one board")
                if model_id != str(before_front.get("model_id") or ""):
                    refusals.append("model id changed")
                if any(refusals):
                    errors.extend(f"first row refused: {rel}: {reason}"
                                  for reason in refusals if reason)
                else:
                    classes["first_row"] = classes.get("first_row", 0) + len(added)
                    trimmed = copy.deepcopy(after_front)
                    trimmed["benchmarks"]["evidence"] = list(after_rows[:len(before_rows)])
                    after_front, after_rows = trimmed, trimmed["benchmarks"]["evidence"]
            if len(before_rows) != len(after_rows):
                errors.append(f"evidence row count changed: {rel}")
            elif not _fronts_match_after_refresh(before_front, after_front):
                errors.append(f"non-score card data changed: {rel}")
            only = sum(
                1 for left, right in zip(before_rows, after_rows)
                if _publication_only(left, right)
            )
            if only:
                classes["not_published_since"] = classes.get("not_published_since", 0) + only
            if _body(old[rel]) != _body(new[rel]):
                errors.append(f"card prose changed: {rel}")
        elif rotated_log_of(rel) is not None:
            if not new[rel].read_bytes().startswith(old[rel].read_bytes()):
                errors.append(f"append-only file rewritten: {rel}")
        else:
            errors.append(f"file changed outside refresh outputs: {rel}")
    if classes.get("first_row", 0) > FIRST_ROWS_PER_RUN:
        errors.append(
            f"first rows over the cap: {classes['first_row']} (cap {FIRST_ROWS_PER_RUN})"
        )
    return ScoreOnlyResult(not errors, tuple(errors), classes)
