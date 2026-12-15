"""Pull request body size budgeting and truncation."""

from __future__ import annotations

from collections.abc import Sequence

from .models import RowFailure
from .retelling import _DATE_THE_WRITER_CANNOT_RETELL

#: GitHub rejects a pull request body at 65,536 characters. Stay under that.
_PR_BODY_LIMIT = 60_000
_PR_URL_TOKEN = "${PR_URL}"
#: Longest modelspec-data pull request URL this fitter reserves space for.
_PR_URL_BUDGET = len("https://github.com/turbobeest/modelspec-data/pull/9999999999")
_REPORT_ARTIFACT = "leaderboard-refresh-report"


def _measured_length(text: str, pr_url_budget: int) -> int:
    """Length after each ``${PR_URL}`` grows to ``pr_url_budget`` characters."""
    growth = max(0, pr_url_budget - len(_PR_URL_TOKEN))
    return len(text) + text.count(_PR_URL_TOKEN) * growth


def _omitted_rows(count: int, kind: str) -> str:
    if count == 1:
        subject = f"1 {kind} row was left out"
    else:
        subject = f"{count} {kind} rows were left out"
    return (
        f"{subject}. The full report is in the run's {_REPORT_ARTIFACT} artifact."
    )


def _omitted_change_rows(count: int) -> str:
    return _omitted_rows(count, "change")


def _omitted_failure_rows(count: int) -> str:
    return _omitted_rows(count, "failure")


def _opening_line(lines: list[str]) -> str:
    for line in lines:
        if not line.strip():
            continue
        if line.startswith((
            "Arena revision:", "Arena boards with a mixed top 10:", "|", "#",
        )):
            return ""
        return line
    return ""


def _table_at(lines: list[str], header: str) -> list[str]:
    """The markdown table whose header starts with ``header``, if there is one."""
    for index, line in enumerate(lines):
        if not line.startswith(header):
            continue
        table = [line]
        cursor = index + 1
        while cursor < len(lines) and lines[cursor].startswith("|"):
            table.append(lines[cursor])
            cursor += 1
        return table
    return []


def _board_tables(lines: list[str]) -> list[list[str]]:
    """Every markdown table whose header starts with ``| Board |``."""
    tables: list[list[str]] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("| Board |"):
            index += 1
            continue
        table = [lines[index]]
        cursor = index + 1
        while cursor < len(lines) and lines[cursor].startswith("|"):
            table.append(lines[cursor])
            cursor += 1
        tables.append(table)
        index = cursor
    return tables


def _dates_a_person_must_rewrite(failures: Sequence[RowFailure]) -> list[str]:
    """Rows whose sentence states a date this writer will not retell."""
    rows = [row for row in failures if row.reason == _DATE_THE_WRITER_CANNOT_RETELL]
    if not rows:
        return []
    noun = "row" if len(rows) == 1 else "rows"
    lines = [
        "",
        "## Dates the writer cannot retell",
        "",
        f"{len(rows)} {noun}.",
        "These rows need a person to rewrite the sentence; they will not refresh until then.",
        "",
        "| Card | Benchmark |",
        "|---|---|",
    ]
    lines.extend(f"| `{row.model_id}` | `{row.benchmark}` |" for row in rows)
    return lines


def _section_block(lines: list[str], heading: str) -> list[str]:
    """The heading and the lines under it, up to the next heading."""
    try:
        start = lines.index(heading)
    except ValueError:
        return []
    block = [heading]
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        block.append(line)
    while len(block) > 1 and block[-1] == "":
        block.pop()
    return block


def _table_in_section(lines: list[str], heading: str) -> list[str]:
    try:
        start = lines.index(heading)
    except ValueError:
        return []
    table: list[str] = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if line.startswith("|"):
            table.append(line)
    return table


def _change_table(lines: list[str]) -> tuple[list[str], list[str]]:
    table = _table_in_section(lines, "## Score changes")
    if len(table) < 2:
        return table, []
    return table[:2], table[2:]


def _truncate_pull_request_body(body: str, limit: int, pr_url_budget: int) -> str:
    lines = body.splitlines()
    opening = _opening_line(lines)
    arena = next((line for line in lines if line.startswith("Arena revision:")), "")
    arena_left = next((line for line in lines if line.startswith("Arena rows left")), "")
    no_board = next((line for line in lines if line.startswith("Arena rows with no board:")), "")
    off_root = next((
        line for line in lines
        if line.startswith("Arena rows whose source is not the dataset root:")
    ), "")
    mixed_line = next((
        line for line in lines if line.startswith("Arena boards with a mixed top 10:")
    ), "")
    mixed_table = _table_at(lines, "| Arena board |")
    boards = _board_tables(lines)
    retell = _section_block(lines, "## Dates the writer cannot retell")
    keep_mixed_table = bool(mixed_table)
    failure_table = _table_in_section(lines, "## Failures")
    failure_header, failure_rows = (
        (failure_table[:2], failure_table[2:]) if len(failure_table) >= 2 else (failure_table, [])
    )
    change_header, change_rows = _change_table(lines)

    def assemble(
        changes: list[str], omitted_changes: int,
        failures: list[str], omitted_failures: int,
    ) -> str:
        parts: list[str] = []
        if opening:
            parts.append(opening)
        for line in (arena, arena_left, no_board, off_root, mixed_line):
            if line:
                parts.extend(["", line] if parts else [line])
        if keep_mixed_table and mixed_table:
            parts.extend(["", *mixed_table] if parts else list(mixed_table))
        for table in boards:
            parts.extend(["", *table] if parts else list(table))
        if retell:
            parts.extend(["", *retell] if parts else list(retell))
        if failures or omitted_failures:
            block = ["## Failures", "", *failure_header, *failures]
            parts.extend(["", *block] if parts else block)
        if omitted_failures:
            note = _omitted_failure_rows(omitted_failures)
            parts.extend(["", note] if parts else [note])
        if changes:
            block = ["## Score changes", "", *change_header, *changes]
            parts.extend(["", *block] if parts else block)
        if omitted_changes:
            note = _omitted_change_rows(omitted_changes)
            parts.extend(["", note] if parts else [note])
        return "\n".join(parts) + "\n"

    def fits(changes: list[str], failures: list[str]) -> bool:
        candidate = assemble(
            changes, len(change_rows) - len(changes),
            failures, len(failure_rows) - len(failures),
        )
        return _measured_length(candidate, pr_url_budget) <= limit

    if keep_mixed_table and not fits([], []):
        keep_mixed_table = False
    kept_changes: list[str] = []
    kept_failures = list(failure_rows)
    if fits(kept_changes, kept_failures):
        for row in change_rows:
            trial = kept_changes + [row]
            if fits(trial, kept_failures):
                kept_changes = trial
            else:
                break
    else:
        kept_failures = []
        for row in failure_rows:
            trial = kept_failures + [row]
            if fits([], trial):
                kept_failures = trial
            else:
                break
    return assemble(
        kept_changes, len(change_rows) - len(kept_changes),
        kept_failures, len(failure_rows) - len(kept_failures),
    )


def fit_pull_request_body(
    body: str, *, limit: int = _PR_BODY_LIMIT, pr_url_budget: int = _PR_URL_BUDGET,
) -> str:
    """Return ``body`` when it fits in ``limit`` characters.

    Each ``${PR_URL}`` is measured as ``pr_url_budget`` characters, so filling
    in the pull request URL cannot push a fitted body over the limit. A body
    that does not fit keeps the opening line, the Arena revision line, the
    rows-left line, the no-board line, the off-root line, the mixed-top-10
    count, both per-board tables, and the dates-the-writer-cannot-retell
    section in full. The mixed-top-10 table stays when that shortened body
    still fits, and is dropped before score-change rows when it does not.
    Score-change rows are cut first, then failure rows, each on a row
    boundary. A count line names the rows left out and the run's
    ``leaderboard-refresh-report`` artifact.
    """
    if _measured_length(body, pr_url_budget) <= limit:
        return body
    return _truncate_pull_request_body(body, limit, pr_url_budget)
