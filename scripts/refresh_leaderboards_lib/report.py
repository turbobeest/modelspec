"""Refresh report rendering, Arena census, and audit/JSON writers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .helpers import _arena_reading_row, _front
from .matching import STALE_AFTER_DAYS, _iso_day, _source_measurement_date
from .models import (
    BoardReading,
    FIRST_ROWS_PER_RUN,
    FIRST_ROW_LABEL,
    FIRST_ROW_MERGE_CLASS,
    RefreshReport,
    SCORE_ONLY_MERGE_CLASS,
    ScoreChange,
)
from .pr_body import _dates_a_person_must_rewrite
from .retelling import _DATE_THE_WRITER_CANNOT_RETELL

def _unwritten_arena_reason(report: RefreshReport) -> str | None:
    """The failure that means this run wrote no Arena rows."""
    for row in report.failures:
        if (
            row.reason.startswith("resolver fallback:")
            or row.reason.startswith("config fallback:")
            or "registry cites a different revision" in row.reason
            or "benchmark_version still names a revision" in row.reason
        ):
            return row.reason
    return None


def _publish_date_this_run(board: BoardReading) -> str | None:
    """The one publish date on this reading, when the board publishes one."""
    days = {
        day for row in board.rows if (day := _source_measurement_date(row))
    }
    if len(days) != 1:
        return None
    return next(iter(days))


def _arena_dates_this_run(boards: Sequence[BoardReading]) -> dict[str, str]:
    """Benchmark id to the publish date of the Arena reading this run matched."""
    found: dict[str, str] = {}
    for board in boards:
        if not str(board.key).startswith("arena:"):
            continue
        day = _publish_date_this_run(board)
        if day is None:
            continue
        for benchmark in board.benchmark_ids:
            found[str(benchmark)] = day
    return found


def _not_read_census(benchmark: str) -> dict[str, Any]:
    return {
        "benchmark": benchmark,
        "rows_at_new_publish_date": "not read",
        "rows_at_older_publish_date": "not read",
        "mixed_top_10": "not read",
    }


def _arena_publish_census(
    root: Path, read_dates: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Rows at the publish date this run read, and whether each top 10 mixes dates.

    ``read_dates`` maps a benchmark id to the publish date of the reading this
    run matched for that board. A benchmark that is absent was not read: its
    row says ``not read`` and the mixed-top-10 count leaves it out. ``at the
    new publish date`` counts card rows on that date. Every other row on the
    board is left at an older date, including when no card row moved.
    """
    models = root / "models"
    if not models.is_dir():
        return []
    grouped: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for path in sorted(models.glob("*/*.md")):
        front = _front(path)
        model_id = str(front.get("model_id") or "")
        rows = (front.get("benchmarks") or {}).get("evidence") or []
        for row in rows:
            if not isinstance(row, Mapping) or not _arena_reading_row(row):
                continue
            bench = str(row.get("benchmark_id") or "")
            grouped.setdefault(bench, []).append((model_id, row))
    census: list[dict[str, Any]] = []
    for bench in sorted(grouped):
        new_day = read_dates.get(bench)
        if not new_day:
            census.append(_not_read_census(bench))
            continue
        entries = grouped[bench]
        days = [_iso_day(row.get("evidence_date")) for _model, row in entries]
        at_new = sum(1 for day in days if day == new_day)
        scored = [
            (model_id, row) for model_id, row in entries
            if not isinstance(row.get("score"), bool)
            and isinstance(row.get("score"), (int, float))
        ]
        scored.sort(key=lambda item: (
            -float(item[1]["score"]),
            item[0],
            str(item[1].get("model_id_as_evaluated") or ""),
        ))
        top_days = {
            _iso_day(row.get("evidence_date")) for _model, row in scored[:10]
        }
        top_days.discard("")
        census.append({
            "benchmark": bench,
            "rows_at_new_publish_date": at_new,
            "rows_at_older_publish_date": len(entries) - at_new,
            "mixed_top_10": len(top_days) > 1,
        })
    return census


def _attach_arena_publish_census(
    report: RefreshReport, root: Path, boards: Sequence[BoardReading] = (),
) -> RefreshReport:
    report.arena_publish_dates = _arena_publish_census(root, _arena_dates_this_run(boards))
    return report


def _read_census_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [row for row in rows if row.get("mixed_top_10") != "not read"]


def _arena_census_lines(report: RefreshReport) -> list[str]:
    rows = report.arena_publish_dates
    if rows is None:
        return []
    read = _read_census_rows(rows)
    mixed = sum(1 for row in read if row["mixed_top_10"] is True)
    lines = [f"Arena boards with a mixed top 10: {mixed} of {len(read)}"]
    if not rows:
        return lines
    lines.extend([
        "",
        "| Arena board | At the new publish date | Left at an older publish date | Mixed top 10 |",
        "|---|---:|---:|---|",
    ])
    for row in rows:
        if row["mixed_top_10"] == "not read":
            lines.append(f"| {row['benchmark']} | not read | not read | not read |")
            continue
        flag = "yes" if row["mixed_top_10"] else "no"
        lines.append(
            f"| {row['benchmark']} | {row['rows_at_new_publish_date']} | "
            f"{row['rows_at_older_publish_date']} | {flag} |"
        )
    return lines


def _publication_lines(report: RefreshReport) -> list[str]:
    rows = report.not_published
    if not rows:
        return []
    labels = {
        "newly_marked": "newly marked",
        "still_marked": "still marked",
        "unmarked": "unmarked this run",
    }
    counts = {kind: sum(row.kind == kind for row in rows) for kind in labels}
    lines = [
        "## No longer published",
        "",
        (
            f"{counts['newly_marked']} newly marked, {counts['still_marked']} still marked, "
            f"{counts['unmarked']} unmarked this run."
        ),
        "",
        "| Card | Benchmark | Last seen | |",
        "|---|---|---|---|",
    ]
    lines.extend(
        f"| {row.card} | `{row.benchmark}` | {row.last_seen} | {labels[row.kind]} |"
        for row in rows
    )
    return lines


def _publication_payload(report: RefreshReport) -> dict[str, list[dict[str, str]]]:
    grouped: dict[str, list[dict[str, str]]] = {
        "newly_marked": [],
        "still_marked": [],
        "unmarked": [],
    }
    for mark in report.not_published:
        grouped[mark.kind].append({
            "card": mark.card,
            "benchmark": mark.benchmark,
            "last_seen": mark.last_seen,
        })
    return grouped


def _first_row_lines(report: RefreshReport) -> list[str]:
    """The first-row section: filed rows, capped rows, refusals, unmatched counts."""
    if not report.first_rows_considered:
        return []
    lines = [
        "## First rows (human review)", "",
        f"Merge class: {FIRST_ROW_MERGE_CLASS if report.first_rows else SCORE_ONLY_MERGE_CLASS}. "
        + (f"Label: `{FIRST_ROW_LABEL}`. A first row is a new fact, not a score-only change: "
           "a person reviews and merges this pull request."
           if report.first_rows else "No first row was filed."),
        "",
        f"Filed {len(report.first_rows)}, stopped by the cap of {FIRST_ROWS_PER_RUN}: "
        f"{len(report.first_rows_capped)}, refused {len(report.first_rows_refused)}.",
    ]
    for title, entries in (("Filed", report.first_rows),
                           ("Not written: the cap stopped them", report.first_rows_capped)):
        if not entries:
            continue
        lines.extend(["", f"### {title}", "",
                      "| Card | Benchmark | Board name | Match key | Source | Cap stopped |",
                      "|---|---|---|---|---|---|"])
        lines.extend(
            f"| `{entry.model_id}` | `{entry.benchmark}` | {entry.board_name} | "
            f"`{entry.match_key}` | {entry.source} | {'yes' if entry.capped else 'no'} |"
            for entry in entries
        )
    if report.first_rows_refused:
        counts: dict[str, int] = {}
        for entry in report.first_rows_refused:
            counts[entry.reason] = counts.get(entry.reason, 0) + 1
        lines.extend(["", "### Refused", "", "| Why | Rows |", "|---|---:|"])
        lines.extend(f"| {reason} | {count} |" for reason, count in sorted(counts.items()))
        lines.extend(["", "| Card | Benchmark | Board name | Why |", "|---|---|---|---|"])
        lines.extend(
            f"| {('`' + entry.model_id + '`') if entry.model_id else '-'} | `{entry.benchmark}` | "
            f"{entry.board_name} | {entry.reason} |"
            for entry in sorted(report.first_rows_refused,
                                key=lambda item: (item.benchmark, item.model_id, item.board_name))
        )
    if report.first_rows_unmatched:
        lines.extend(["", "Board rows no card names: " + ", ".join(
            f"{board} {count}" for board, count in sorted(report.first_rows_unmatched.items())
        ) + "."])
    return lines


def render_report(report: RefreshReport) -> str:
    lines: list[str] = []
    census = _arena_census_lines(report)
    if census:
        lines.extend(census)
        lines.append("")
    if report.arena_revision:
        withheld = _unwritten_arena_reason(report)
        if withheld:
            lines.extend([
                f"Arena revision: {report.arena_revision} read, no rows written: {withheld}",
                "",
            ])
        else:
            if report.arena_revision_fallback:
                status = f"fallback to the pinned default: {report.arena_revision_fallback}"
            elif report.arena_revision_latest:
                status = "Hugging Face dataset sha"
            else:
                status = "pinned default"
            lines.extend([f"Arena revision: {report.arena_revision} ({status})", ""])
    if report.arena_rows_left:
        lines.extend([
            f"Arena rows left for the next run: {report.arena_rows_left}",
            "",
        ])
    if report.arena_rows_without_board:
        lines.extend([
            f"Arena rows with no board: {report.arena_rows_without_board}",
            "",
        ])
    if report.arena_rows_off_root:
        lines.extend([
            f"Arena rows whose source is not the dataset root: {report.arena_rows_off_root}",
            "",
        ])
    lines.extend([
        "| Board | Models read | Models re-confirmed | Values changed | Failures |",
        "|---|---:|---:|---:|---:|",
    ])
    for board, result in sorted(report.boards.items()):
        lines.append(
            f"| {board} | {result['models_read']} | {result['models_reconfirmed']} | "
            f"{result['values_changed']} | {len(result['failures'])} |"
        )
    detailed = [
        (board, result)
        for board, result in sorted(report.boards.items())
        if "rows_rewritten" in result
    ]
    if detailed:
        lines.extend([
            "",
            "| Board | Rewritten | Reconfirmed | Left | Skipped |",
            "|---|---:|---:|---:|---|",
        ])
        for board, result in detailed:
            skipped = result.get("rows_skipped") or {}
            skipped_cell = (
                ", ".join(f"{name} {count}" for name, count in sorted(skipped.items()))
                if skipped else "0"
            )
            lines.append(
                f"| {board} | {result['rows_rewritten']} | {result['rows_reconfirmed']} | "
                f"{result['rows_left']} | {skipped_cell} |"
            )
    refused = [
        (board, result["rows_skipped"])
        for board, result in sorted(report.boards.items())
        if "rows_rewritten" not in result and result.get("rows_skipped")
    ]
    if refused:
        lines.extend(["", "| Board | Skipped |", "|---|---|"])
        lines.extend(
            f"| {board} | " + ", ".join(f"{name} {count}" for name, count in sorted(skipped.items())) + " |"
            for board, skipped in refused
        )
    lines.extend(_dates_a_person_must_rewrite(report.failures))
    if report.ruled_kept:
        lines.extend(["", f"Owner-ruled rows left as ruled: {len(report.ruled_kept)}"])
    first = _first_row_lines(report)
    if first:
        lines.extend(["", *first])
    lines.extend(["", "## Score changes", "", audit_markdown(report.changes)])
    publication = _publication_lines(report)
    if publication:
        lines.extend(["", *publication])
    other_failures = [
        row for row in report.failures if row.reason != _DATE_THE_WRITER_CANNOT_RETELL
    ]
    if other_failures:
        lines.extend(["", "## Failures", "",
                      "| Model | Benchmark | Source | Why |", "|---|---|---|---|"])
        lines.extend(f"| `{row.model_id}` | `{row.benchmark}` | {row.source} | {row.reason} |"
                     for row in other_failures)
    if report.quarantined:
        lines.extend(["", "## Quarantined", "",
                      "| Model | Facet | Source | Why |", "|---|---|---|---|"])
        lines.extend(f"| `{row.model_id}` | `{row.benchmark}` | {row.source} | {row.reason} |"
                     for row in report.quarantined)
    if report.held_for_review:
        lines.extend(["", "## New rows on a cite-only board, held for review", "",
                      "| Model | Benchmark | Source |", "|---|---|---|"])
        lines.extend(f"| `{row.model_id}` | `{row.benchmark}` | {row.source} |"
                     for row in report.held_for_review)
    if report.left_stale:
        lines.extend(["", f"## Live rows left stale (over {STALE_AFTER_DAYS} days)", "",
                      "| Model | Benchmark | Source | Why |", "|---|---|---|---|"])
        lines.extend(f"| `{row.model_id}` | `{row.benchmark}` | {row.source} | {row.reason} |"
                     for row in report.left_stale)
    return "\n".join(lines)


def audit_markdown(changes: Sequence[ScoreChange]) -> str:
    lines = [
        "| Model | Benchmark | Old value | New value | Source | Observed date |",
        "|---|---|---:|---:|---|---|",
    ]
    lines.extend(
        f"| `{c.model_id}` | `{c.benchmark}` | {c.old_value:g} | {c.new_value:g} | "
        f"[{c.source}]({c.source}) | {c.observed_date} |"
        for c in changes
    )
    return "\n".join(lines)


def write_audit(path: Path, changes: Sequence[ScoreChange]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([change.to_dict() for change in changes], indent=2) + "\n",
                    encoding="utf-8")


def write_report_json(path: Path, report: RefreshReport) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "arena_revision": report.arena_revision,
        "arena_revision_fallback": report.arena_revision_fallback,
        "arena_revision_latest": report.arena_revision_latest,
        "arena_rows_left": report.arena_rows_left,
        "arena_rows_without_board": report.arena_rows_without_board,
        "arena_rows_off_root": report.arena_rows_off_root,
        "arena_boards": len(_read_census_rows(report.arena_publish_dates or [])),
        "arena_boards_with_mixed_top_10": sum(
            1 for row in _read_census_rows(report.arena_publish_dates or [])
            if row["mixed_top_10"] is True
        ),
        "arena_publish_dates": report.arena_publish_dates or [],
        "boards": report.boards,
        "changes": [change.to_dict() for change in report.changes],
        "reconfirmed": [row.__dict__ for row in report.reconfirmed],
        "failures": [row.__dict__ for row in report.failures],
        "quarantined": [row.__dict__ for row in report.quarantined],
        "held_for_review": [row.__dict__ for row in report.held_for_review],
        "left_stale": [row.__dict__ for row in report.left_stale],
        "not_published_since": _publication_payload(report),
        "added": report.added,
        # MODEL-478: a first row sends the pull request to a person, never the score-only merge.
        "merge_class": FIRST_ROW_MERGE_CLASS if report.first_rows else SCORE_ONLY_MERGE_CLASS,
        "labels": [FIRST_ROW_LABEL] if report.first_rows else [],
        "first_rows": [row.__dict__ for row in report.first_rows],
        "first_rows_capped": [row.__dict__ for row in report.first_rows_capped],
        "first_rows_refused": [row.__dict__ for row in report.first_rows_refused],
        "first_rows_unmatched": report.first_rows_unmatched,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
