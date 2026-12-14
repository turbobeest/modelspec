"""Arena revision validation, diff classification, and board refresh."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from decision.model import SourceRef, VerificationActor
from decision.units import UNITS, unit_id
from decision.verify import Claim, Diff, StoredRegions, numbers_agree, parse_quantity
from scripts import model_160_evidence as readers
from scripts.model_143_evidence import evidence_id, evidence_key
from .evidence_rows import _claim, _new_evidence, _verifier_skip_reason
from .helpers import _arena_dataset_root_url, _cited_shas, _front
from .matching import _iso_day, _match, align_observation_dating
from .models import (
    ARENA_BOARDS,
    ARENA_ROWS_PER_RUN,
    BoardReading,
    RefreshReport,
    RowFailure,
    RowObservation,
)
from .planning import _plan_observations
from .retelling import (
    _OBSERVED_QUOTE,
    _READ_BESIDE_PUBLISH,
    _REVISION_QUOTE,
    _copy_matched_reading,
    _score_is_precision_repair,
)
from .ruling import (
    HIGHER_EFFORT_ON_BOARD,
    RULED_ROW_DIFFERS,
    RULED_ROW_EMPTY,
    RULED_ROW_TWIN,
    _BOARD_RENAMED_TO_EFFORT,
    _unruled_row,
)

def _sha_agrees(cited: str, revision: str) -> bool:
    """True when one SHA is the other, or the shorter one is its prefix."""
    short, longer = (cited, revision) if len(cited) <= len(revision) else (revision, cited)
    return longer.startswith(short)


def _arena_rows_without_board(root: Path) -> int:
    """Rows whose benchmark id starts with ``arena_`` and is not a known board."""
    count = 0
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if not isinstance(row, Mapping):
                continue
            benchmark = str(row.get("benchmark_id") or "")
            if benchmark.startswith("arena_") and benchmark not in ARENA_BOARDS:
                count += 1
    return count


def _arena_rows_off_root(root: Path) -> int:
    """Arena rows whose ``source_url`` is not the dataset root."""
    count = 0
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if not isinstance(row, Mapping):
                continue
            benchmark = str(row.get("benchmark_id") or "")
            if (
                benchmark.startswith("arena_")
                and not _arena_dataset_root_url(row.get("source_url"))
            ):
                count += 1
    return count


def _version_names_other_revision(version: object, revision: str) -> bool:
    return any(
        not _sha_agrees(quoted.lower(), revision.lower())
        for quoted in _REVISION_QUOTE.findall(str(version or ""))
    )


def _configuration_without_observed(value: object) -> object:
    """The configuration with the date inside each ``Observed <date>`` removed.

    The day in ``read <date>`` beside the quoted publish date is removed too:
    it is the day of this reading, not part of what was read.
    """
    if not isinstance(value, str):
        return value
    value = _READ_BESIDE_PUBLISH.sub(lambda match: match.group(1), value)
    return _OBSERVED_QUOTE.sub(
        lambda match: match.group(0).replace(match.group(1), ""), value,
    )


def _reading_changed(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """True when the reading changed.

    A new date inside an existing ``Observed <date>`` phrase is not a new
    reading. Adding or removing that phrase still is. An Arena score that
    only loses decimals past the second is not a new reading either.
    """
    for key in ("score", "interval", "n", "effort"):
        if old.get(key) == new.get(key):
            continue
        if key == "score" and _score_is_precision_repair(old.get(key), new.get(key)):
            continue
        return True
    return (
        _configuration_without_observed(old.get("configuration"))
        != _configuration_without_observed(new.get("configuration"))
    )


def _shown_quantity(shown: object):
    if shown is None or isinstance(shown, (bool, list, dict)):
        return None
    return parse_quantity(str(shown))


def _magnitudes_disagree(expected: object, found: object) -> bool | None:
    """Whether two shown readings name different numbers, ignoring unit dimension."""
    left = _shown_quantity(expected)
    right = _shown_quantity(found)
    if left is None or right is None:
        return None
    return not numbers_agree(left.number, None, right)


def _unit_dimension(unit: str | None) -> str | None:
    if not unit:
        return None
    canonical = unit_id(unit) or unit
    return UNITS.get(canonical, (canonical, 1.0))[0]


def _class_from_verifier_diffs(diffs: Sequence[Diff]) -> str:
    """What a verifier refusal was. The reason text is not consulted.

    ``unit`` is only a real dimension difference on an equal number. A different
    number on a row the verifier owns is ``other-row``, including when the diff
    field says ``unit`` because the card's unit string is not the canonical id.
    """
    concrete = [
        diff for diff in diffs
        if diff.field in {"unit", "value", "score"} and diff.found is not None
    ]
    if any(_magnitudes_disagree(diff.expected, diff.found) is True for diff in concrete):
        return "other-row"
    # An effort diff means the verifier owned the row. A score found of None beside
    # it is the unconfirmed score, not a row the verifier does not own.
    if any(diff.field == "effort" for diff in diffs):
        return "effort"
    score_absent = any(diff.field == "score" and diff.found is None for diff in diffs)
    if score_absent and not concrete:
        return "not-owned"
    for diff in concrete:
        if _magnitudes_disagree(diff.expected, diff.found) is not False:
            continue
        left = _shown_quantity(diff.expected)
        right = _shown_quantity(diff.found)
        if left is None or right is None:
            continue
        if _unit_dimension(left.unit) != _unit_dimension(right.unit):
            return "unit"
    return "verifier"


def _count_refused(summary: dict[str, Any], failures: Iterable[RowFailure]) -> None:
    """Add each refused row to the board's ``rows_skipped``, by ``_skip_class``.

    Counts only. The key is absent for a board with no refused row, so a clean
    board's summary is unchanged. The reason text stays in the private report."""
    for failure in failures:
        classes = summary.setdefault("rows_skipped", {})
        kind = _skip_class(failure.reason)
        classes[kind] = classes.get(kind, 0) + 1


def _skip_class(reason: str, diffs: Sequence[Diff] = (), outcome: str = "") -> str:
    if outcome == "unowned" and not diffs:
        return "not-owned"
    if diffs:
        return _class_from_verifier_diffs(diffs)
    text = reason.lower()
    if "dataset names an effort the stored name does not" in text:
        return "effort"
    if "card effort differs from the dataset's only row" in text:
        return "effort"
    if text == _BOARD_RENAMED_TO_EFFORT:
        return "effort"
    if "different effort" in text or "already a different level" in text:
        return "effort"
    if "dataset has several effort rows" in text or "two dataset rows normalise" in text:
        return "no-unique-row"
    if "no unique row" in text:
        return "no-unique-row"
    if text.startswith("empty cell for ") and text.endswith("; not marked"):
        return "empty-cell-not-marked"
    if text == HIGHER_EFFORT_ON_BOARD.lower():
        return "effort"
    if text in (RULED_ROW_DIFFERS, RULED_ROW_EMPTY, RULED_ROW_TWIN):
        return "owner-ruling"
    if text.startswith("verifier"):
        return "verifier"
    if "interval" in text:
        return "interval"
    if "rank" in text:
        return "rank"
    if "configuration" in text:
        return "configuration"
    return "other"


def _cards_on_benchmarks(root: Path, benchmarks: set[str], skip: set[str]) -> dict[str, Path]:
    """Catalogue cards, other than ``skip``, that have a row on ``benchmarks``."""
    found: dict[str, Path] = {}
    if not benchmarks:
        return found
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        model_id = str(front.get("model_id") or "")
        if not model_id or model_id in skip:
            continue
        rows = (front.get("benchmarks") or {}).get("evidence") or []
        if any(
            str(row.get("benchmark_id") or "") in benchmarks
            for row in rows if isinstance(row, Mapping)
        ):
            found[model_id] = path
    return found


def registry_revision_conflict(registered: Mapping[str, Any], boards: Sequence[BoardReading],
                              revision: str) -> list[str]:
    """Arena source ids whose registry URL names a commit other than ``revision``.

    An abbreviated SHA matches by prefix. A URL with no commit SHA, including
    ``resolve/main`` and the dataset root, is not a conflict. The caller
    writes no Arena rows when this list is not empty. Both revision modes
    call it.
    """
    conflict: list[str] = []
    wanted = revision.lower()
    source_ids = sorted({board.source_id for board in boards if board.key.startswith("arena:")})
    for source_id in source_ids:
        source = registered.get(source_id)
        if source is None:
            continue
        shas = _cited_shas(str(source.url))
        if any(not _sha_agrees(sha, wanted) for sha in shas):
            conflict.append(source_id)
    return conflict


def _relevant_rows(front: Mapping[str, Any], board: BoardReading) -> list[Mapping[str, Any]]:
    accepted = board.card_urls or frozenset({board.source_url})
    rows = (front.get("benchmarks") or {}).get("evidence") or []
    return [
        row for row in rows
        if row.get("benchmark_id") in board.benchmark_ids
        and str(row.get("source_url") or "") in accepted
    ]


def _write_age(writes: Sequence[tuple]) -> str:
    """Oldest stored day among rows this run will write. A missing day sorts first."""
    days = [
        _iso_day(old.get("observed_at"))
        for _path, _model, old, _prepared, _observation, _kind in writes
    ]
    return min(days) if days else ""


def _prepare_refreshed_row(
    model_id: str,
    old: Mapping[str, Any],
    observation: RowObservation,
    board: BoardReading,
    front: Mapping[str, Any],
    regions: StoredRegions,
    extractors: Sequence[Any],
    observed_at: str,
    collector: VerificationActor | None = None,
) -> tuple[dict[str, Any] | None, str | None, tuple[Diff, ...], str]:
    new, reason = _copy_matched_reading(old, observation, observed_at=observed_at)
    if new is None:
        return None, reason or "reading was not rewritten", (), ""
    new["evidence_date"] = observation.evidence_date
    new["observed_at"] = observed_at
    new["verified_at"] = observed_at
    new = align_observation_dating(new)
    new["sources"] = [SourceRef(
        source_id=board.source_id,
        snapshot_ref=board.snapshot_ref,
        cited_regions=["rows"],
    ).model_dump(mode="json")]
    new["id"] = evidence_id(model_id, new)
    if observation.reading_checked:
        reason, diffs, outcome = _verifier_skip_reason(
            model_id, front, new, board, regions, observed_at, extractors, collector,
        )
        if reason:
            return None, reason, diffs, outcome
    return new, None, (), ""


def _refresh_arena_boards(
    *,
    root: Path,
    report: RefreshReport,
    boards: Sequence[BoardReading],
    premier: Mapping[str, Path],
    extras: Mapping[str, Path],
    fronts: Mapping[str, Any],
    registered: Mapping[str, Any],
    regions: StoredRegions,
    extractors: Sequence[Any],
    observed_at: str,
    revision: str,
    gate: bool,
    add_missing: bool,
    pending_updates: dict[Path, list[tuple[tuple[object, ...], dict[str, Any]]]],
    pending_additions: dict[Path, list[dict[str, Any]]],
    claims: list[Claim],
    collector: VerificationActor | None = None,
) -> None:
    """Write each Arena board whole, oldest planned write first, or leave it whole."""
    report.arena_rows_without_board = _arena_rows_without_board(root)
    report.arena_rows_off_root = _arena_rows_off_root(root)
    catalogue = {**premier, **extras}
    arena_boards = [board for board in boards if board.key.startswith("arena:")]
    plans: list[tuple[
        BoardReading,
        list[tuple[Any, ...]],
        list[tuple[str, str, str, tuple[Diff, ...], str]],
        list[tuple[Path, str, dict[str, Any]]],
    ]] = []
    for board in arena_boards:
        summary = report.board(board.key)
        if board.source_id not in registered:
            failure = RowFailure(
                "*", ",".join(sorted(board.benchmark_ids)), board.source_url,
                f"source is not registered: {board.source_id}",
            )
            report.failures.append(failure)
            summary["failures"].append(failure.reason)
            summary.update(rows_rewritten=0, rows_reconfirmed=0, rows_left=0, rows_skipped={})
            continue
        writes: list[tuple[Any, ...]] = []
        skips: list[tuple[str, str, str, tuple[Diff, ...], str]] = []
        additions: list[tuple[Path, str, dict[str, Any]]] = []
        models_read: set[str] = set()
        for model_id, path in catalogue.items():
            relevant = _relevant_rows(fronts[model_id], board)
            if not relevant:
                if add_missing and model_id in premier:
                    added, failures = _new_evidence(
                        root=root, model_id=model_id, front=fronts[model_id], board=board,
                    )
                    for failure in failures:
                        skips.append((failure.model_id, failure.benchmark, failure.reason, (), ""))
                    if added:
                        models_read.add(model_id)
                        additions.extend((path, model_id, row) for row in added)
                continue
            for row in relevant:
                if _match(board, row) is not None:
                    models_read.add(model_id)
            kept: list[Mapping[str, Any]] = []
            observations, failures, _marks = _plan_observations(
                model_id, path.relative_to(root).as_posix(), relevant, board, revision=revision,
                front=fronts[model_id], ruled_kept=kept,
            )
            report.ruled_kept.extend((model_id, evidence_key(dict(row))) for row in kept)
            for failure in failures:
                skips.append((failure.model_id, failure.benchmark, failure.reason, (), ""))
            for observation in observations:
                old = _unruled_row(relevant, observation.benchmark, observation.model,
                                   observation.old_value)
                prepared, reason, diffs, outcome = _prepare_refreshed_row(
                    model_id, old, observation, board, fronts[model_id],
                    regions, extractors, observed_at, collector,
                )
                if prepared is None:
                    skips.append((
                        model_id, observation.benchmark,
                        reason or "reading was not rewritten", diffs, outcome,
                    ))
                    continue
                kind = "rewrite" if _reading_changed(old, prepared) else "reconfirm"
                writes.append((path, model_id, old, prepared, observation, kind))
        summary["models_read"] = len(models_read)
        plans.append((board, writes, skips, additions))
    plans.sort(key=lambda item: (_write_age(item[1]), item[0].key))

    blocked = 0
    if gate:
        blocked = sum(
            1
            for _board, writes, _skips, _additions in plans
            for _path, _model, old, _prepared, _observation, _kind in writes
            if _version_names_other_revision(old.get("benchmark_version"), revision)
        )
        if blocked:
            report.failures.append(RowFailure(
                "*", "arena", readers.ARENA_DATASET_API,
                f"the cards' benchmark_version still names a revision ({blocked})",
            ))
    rewrites = 0
    stopped = False
    for board, writes, skips, additions in plans:
        summary = report.board(board.key)
        classes: dict[str, int] = {}
        for model_id, benchmark, reason, diffs, outcome in skips:
            kind = _skip_class(reason, diffs, outcome)
            classes[kind] = classes.get(kind, 0) + 1
            # A ruled row that needs a new ruling is reported even when the revision gate
            # holds the board: the gate writes nothing, and it must not hide the row.
            if not blocked or kind == "owner-ruling":
                report.failures.append(RowFailure(model_id, benchmark, board.source_url, reason))
                summary["failures"].append(reason)
        summary["rows_skipped"] = classes
        board_rewrites = sum(1 for write in writes if write[-1] == "rewrite") + len(additions)
        summary["rows_planned_rewrites"] = board_rewrites
        if blocked:
            summary.update(rows_rewritten=0, rows_reconfirmed=0, rows_left=0)
            continue
        if board_rewrites > ARENA_ROWS_PER_RUN:
            reason = (
                f"board is too large for the cap "
                f"({board_rewrites} rewrites, cap {ARENA_ROWS_PER_RUN})"
            )
            failure = RowFailure(
                "*", ",".join(sorted(board.benchmark_ids)), board.source_url, reason,
            )
            report.failures.append(failure)
            summary["failures"].append(reason)
            summary.update(rows_rewritten=0, rows_reconfirmed=0, rows_left=0)
            continue
        if stopped or rewrites + board_rewrites > ARENA_ROWS_PER_RUN:
            stopped = True
            summary.update(rows_rewritten=0, rows_reconfirmed=0, rows_left=len(writes) + len(additions))
            report.arena_rows_left += len(writes) + len(additions)
            continue
        rewrites += board_rewrites
        report.arena_boards_written.append(board.key)
        summary["rows_rewritten"] = sum(1 for write in writes if write[-1] == "rewrite")
        summary["rows_reconfirmed"] = sum(1 for write in writes if write[-1] == "reconfirm")
        summary["rows_left"] = 0
        reconfirmed_models: set[str] = set()
        for path, model_id, old, prepared, observation, kind in writes:
            pending_updates.setdefault(path, []).append((evidence_key(old), prepared))
            claims.append(_claim(model_id, fronts[model_id], prepared, board, collector))
            if observation.changed:
                report.changes.append(observation.score_change())
            else:
                report.reconfirmed.append(observation)
                reconfirmed_models.add(model_id)
        for path, model_id, row in additions:
            pending_additions.setdefault(path, []).append(row)
            claims.append(_claim(model_id, fronts[model_id], row, board, collector))
            report.added += 1
        summary["models_reconfirmed"] += len(reconfirmed_models)
        summary["values_changed"] = sum(
            1 for change in report.changes
            if change.source == board.source_url and change.benchmark in board.benchmark_ids
        )
