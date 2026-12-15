"""Observation planning and YAML card text rewriting."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from scripts import model_160_evidence as readers
from scripts.model_143_evidence import evidence_key
from .evidence_rows import _stored_score
from .guard_effort import (
    _canonical_structured_effort,
    _card_effort_level,
    _effort_mismatch_reason,
    _effort_spelled_by_stored_name,
    _names_a_different_effort,
    _normalised_name_hits,
    _parenthetical_effort_for_stored_name,
    _parenthetical_effort_rows,
    _same_name_effort_rows,
)
from .helpers import _arena_reading_row, _cited_shas, _effort_word_is_card_name, _front
from .matching import (
    TrackedRow,
    _empty_cell_mark,
    _empty_cell_refusal,
    _exact_identifier_hits,
    _iso_day,
    _last_seen,
    _match,
    _matched_interval,
    _matched_rank,
    _matched_votes,
    _name_candidates,
    _publication_marked,
    _renamed_arena_row,
    _row_is_tracked,
    _source_measurement_date,
    _two_rows_reason,
    align_observation_dating,
    source_publishes_row_date,
)
from .models import (
    BoardReading,
    PublicationMark,
    RowFailure,
    RowObservation,
    ScoreChange,
    _READ_DATE,
    _READ_DATE_FOLDED,
    _read_day_of,
    _subject,
    _value,
)
from .retelling import _score_is_precision_repair
from .ruling import (
    HIGHER_EFFORT_ON_BOARD,
    RULED_ROW_DIFFERS,
    RULED_ROW_EMPTY,
    RULED_ROW_TWIN,
    _BOARD_RENAMED_TO_EFFORT,
    _board_renamed_to_an_effort,
    _board_shows_ruled_value,
    _higher_effort_row,
    _ruled_value,
)

def _plan_observations(
    model_id: str,
    card: str,
    evidence_rows: Sequence[Mapping[str, Any]],
    board: BoardReading,
    *,
    revision: str = "",
    tracked: Sequence[TrackedRow] | None = None,
    front: Mapping[str, Any] | None = None,
    ruled_kept: list[Mapping[str, Any]] | None = None,
) -> tuple[list[RowObservation], list[RowFailure], list[PublicationMark]]:
    """Plan observations of existing rows; never add one.

    A row that carries ``derivation.owner_ruling`` is never observed (MODEL-478). While
    the board shows the ruled value it is appended to ``ruled_kept`` and left as it is;
    a board that shows another value, or an empty cell, is a ``RowFailure``
    (``RULED_ROW_DIFFERS``, ``RULED_ROW_EMPTY``) and the row is not rewritten or marked.

    ``front`` is the card's front matter. With it, an effort word that is part of
    the card's own name ("Mistral Medium") is not read as an effort (MODEL-568).

    An empty cell is a publication mark only when this same read passes
    ``_empty_cell_refusal``. ``tracked`` is every card row planned for this board
    in the run (all cards); left out, it is this card's rows alone. Arena boards,
    a missing row, several name matches and a missing value key stay the existing
    ``no unique row`` failure; the other refusals have their own reason.
    """
    if tracked is None:
        tracked = [(model_id, row) for row in evidence_rows if _row_is_tracked(board, row)]
    observations: list[RowObservation] = []
    failures: list[RowFailure] = []
    marks: list[PublicationMark] = []
    # The callers find a planned row again among rows without a ruling
    # (``_unruled_row``), and the card writer finds it by ``evidence_key``. A row
    # without a ruling whose evidence key is a ruled row's could lead the writer to
    # the ruled row, so it is refused too.
    ruled_keys = {evidence_key(dict(row)) for row in evidence_rows
                  if isinstance(row, Mapping) and _ruled_value(row) is not None}
    for evidence in evidence_rows:
        if not _row_is_tracked(board, evidence):
            continue
        if _ruled_value(evidence) is None and evidence_key(dict(evidence)) in ruled_keys:
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                RULED_ROW_TWIN,
            ))
            continue
        arena_board = board.key.startswith("arena:")
        stored_name = str(evidence.get("model_id_as_evaluated") or "")
        hits: list[Mapping[str, Any]] = []
        spelled_effort: str | None = None
        adopted: str | None = None
        pinned: Mapping[str, Any] | None = None
        exact_pick: Mapping[str, Any] | None = None
        renamed_to: str | None = None
        name_word = _effort_word_is_card_name(stored_name, model_id, front)
        if arena_board:
            hits = _normalised_name_hits(board, stored_name)
            spelled_effort = None if name_word else _effort_spelled_by_stored_name(stored_name)
            if not hits:
                alias_row = _renamed_arena_row(board, stored_name)
                if alias_row is not None:
                    pinned, renamed_to = alias_row, _subject(alias_row)
            if pinned is None and len(hits) > 1:
                # Several rows normalise to the stored name. The one whose identifier
                # is exactly the stored one is the row (MODEL-524); with none, or with
                # more than one, nothing is filed and the refusal names every row.
                exact = _exact_identifier_hits(hits, stored_name)
                if len(exact) == 1:
                    # The checks of a single normalised hit (effort) apply to it.
                    hits, exact_pick = exact, exact[0]
                else:
                    failures.append(RowFailure(
                        model_id, str(evidence.get("benchmark_id")), board.source_url,
                        _two_rows_reason(hits),
                    ))
                    continue
            # No effort token in the stored name. One parenthetical row whose
            # stem is that name, and a card effort already equal to it, is the
            # same row. Any other row in a spelling the effort helpers already
            # read — one parenthesis, a trailing hyphen or slug token, or
            # several parentheses — is a second effort row. The card's level
            # does not choose among them.
            if pinned is None and spelled_effort is None and not hits:
                parenthetical = _parenthetical_effort_rows(board, stored_name)
                benchmark = str(evidence.get("benchmark_id"))
                if len(parenthetical) > 1 or (
                    parenthetical
                    and len(_same_name_effort_rows(board, stored_name)) > 1
                ):
                    failures.append(RowFailure(
                        model_id, benchmark, board.source_url,
                        "dataset has several effort rows for this name",
                    ))
                    continue
                if len(parenthetical) == 1:
                    only_row, level = parenthetical[0]
                    if evidence.get("effort") in (None, ""):
                        failures.append(RowFailure(
                            model_id, benchmark, board.source_url,
                            "dataset names an effort the stored name does not",
                        ))
                        continue
                    if _card_effort_level(evidence.get("effort")) != level:
                        failures.append(RowFailure(
                            model_id, benchmark, board.source_url,
                            "card effort differs from the dataset's only row",
                        ))
                        continue
                    pinned = only_row
        if not arena_board:
            named = _name_candidates(board, evidence)
            absent = [row for row in named if row.get(board.value_field) is None]
            # An empty cell must not be rescued by a sibling whose score agrees.
            if len(named) > 1 and absent:
                failures.append(RowFailure(
                    model_id, str(evidence.get("benchmark_id")), board.source_url,
                    f"no unique row for {evidence.get('model_id_as_evaluated')!r}",
                ))
                continue
            if len(named) == 1 and absent:
                if _ruled_value(evidence) is not None:
                    failures.append(RowFailure(
                        model_id, str(evidence.get("benchmark_id")), board.source_url,
                        RULED_ROW_EMPTY,
                    ))
                    continue
                refusal = _empty_cell_refusal(board, named[0], evidence, tracked)
                if refusal is None:
                    marks.append(_empty_cell_mark(model_id, card, evidence, board))
                else:
                    failures.append(RowFailure(
                        model_id, str(evidence.get("benchmark_id")), board.source_url,
                        refusal or f"no unique row for {evidence.get('model_id_as_evaluated')!r}",
                    ))
                continue
        if pinned is not None:
            match = pinned
        elif exact_pick is not None:
            match = exact_pick
        else:
            match = _match(board, evidence)
        if pinned is None and arena_board and len(hits) == 1 and match is hits[0]:
            subject = _subject(hits[0])
            dataset_effort = None if name_word else _canonical_structured_effort(subject)
            card_effort = evidence.get("effort")
            spelled_match = None if name_word \
                else _parenthetical_effort_for_stored_name(stored_name, subject)
            if dataset_effort and spelled_match is None:
                failures.append(RowFailure(
                    model_id, str(evidence.get("benchmark_id")), board.source_url,
                    _effort_mismatch_reason(spelled_effort),
                ))
                continue
            if (
                dataset_effort
                and card_effort not in (None, "")
                and str(card_effort) != dataset_effort
            ):
                failures.append(RowFailure(
                    model_id, str(evidence.get("benchmark_id")), board.source_url,
                    "card effort is already a different level",
                ))
                continue
            if card_effort in (None, "") and spelled_match:
                adopted = spelled_match
        elif pinned is None and arena_board and not hits and match is not None:
            found = None if _effort_word_is_card_name(_subject(match), model_id, front) \
                else _canonical_structured_effort(_subject(match))
            if found and spelled_effort != found:
                failures.append(RowFailure(
                    model_id, str(evidence.get("benchmark_id")), board.source_url,
                    _effort_mismatch_reason(spelled_effort),
                ))
                continue
        elif (
            pinned is None
            and arena_board and not hits and match is None
            and _names_a_different_effort(board, stored_name, spelled_effort)
        ):
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                "stored name spells a different effort than the dataset row",
            ))
            continue
        if match is None and not arena_board and _board_renamed_to_an_effort(board, stored_name):
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                _BOARD_RENAMED_TO_EFFORT,
            ))
            continue
        if match is None or match.get(board.value_field) is None:
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                f"no unique row for {evidence.get('model_id_as_evaluated')!r}",
            ))
            continue
        raw = _value(board, match, evidence.get("unit"))
        if _ruled_value(evidence) is not None:
            if _board_shows_ruled_value(evidence, _stored_score(raw, evidence)):
                if ruled_kept is not None:
                    ruled_kept.append(evidence)
            else:
                failures.append(RowFailure(
                    model_id, str(evidence.get("benchmark_id")), board.source_url,
                    RULED_ROW_DIFFERS,
                ))
            continue
        if _higher_effort_row(board, match, model_id, front) is not None:
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                HIGHER_EFFORT_ON_BOARD,
            ))
            continue
        old = float(evidence["score"])
        new = _stored_score(raw, evidence)
        score_repair = False
        if _arena_reading_row(evidence):
            score_repair = _score_is_precision_repair(old, new)
        elif readers.numbers_agree(old, evidence.get("unit"),
                                   readers.parse_quantity(str(new), evidence.get("unit"))):
            new = old
        interval, interval_reason = _matched_interval(match, new)
        if interval_reason:
            failures.append(RowFailure(
                model_id, str(evidence.get("benchmark_id")), board.source_url,
                interval_reason,
            ))
            continue
        source_date = _source_measurement_date(match)
        cited = _cited_shas(board.source_url)
        # The Arena revision belongs to Arena boards. Another board keeps a
        # commit its own URL cites, and otherwise none.
        board_revision = (cited[-1] if cited else revision) if arena_board else (cited[-1] if cited else "")
        observations.append(RowObservation(
            card=card,
            model_id=model_id,
            model=str(evidence.get("model_id_as_evaluated")),
            benchmark=str(evidence["benchmark_id"]),
            old_value=old,
            new_value=new,
            source=board.source_url,
            observed_date=board.observed_at,
            evidence_date=source_date or board.observed_at,
            source_dated=source_publishes_row_date(str(evidence.get("source_url") or "")),
            reading_interval=interval if arena_board else None,
            reading_n=_matched_votes(match) if arena_board else None,
            reading_effort=adopted,
            reading_publish_date=source_date if arena_board else None,
            reading_revision=board_revision,
            reading_checked=arena_board,
            reading_rank=_matched_rank(match) if arena_board else None,
            reading_name=renamed_to,
            score_repair=score_repair,
            name_word=name_word,
        ))
        if not arena_board and _publication_marked(evidence):
            marks.append(PublicationMark(
                kind="unmarked",
                card=card,
                model_id=model_id,
                benchmark=str(evidence["benchmark_id"]),
                model=str(evidence.get("model_id_as_evaluated")),
                source=board.source_url,
                score=old,
                last_seen=_last_seen(evidence),
                day="",
            ))
    return observations, failures, marks


def plan_rows(
    model_id: str,
    card: str,
    evidence_rows: Sequence[Mapping[str, Any]],
    board: BoardReading,
) -> tuple[list[ScoreChange], list[RowFailure]]:
    """Plan value changes for existing rows; never add one."""
    observations, failures, _marks = _plan_observations(model_id, card, evidence_rows, board)
    return [observation.score_change() for observation in observations
            if observation.changed], failures


def _replace_folded_read_date(text: str, day: str) -> str:
    """Replace the date in ``read <date>``, including when YAML folded it onto the next line."""
    return _READ_DATE_FOLDED.sub(lambda match: match.group(0).replace(match.group(1), day, 1), text)


def _patch_configuration_read_date(lines: list[str], day: str) -> list[str]:
    """Replace ``read YYYY-MM-DD`` inside the configuration field, and nowhere else."""
    start = next((i for i, line in enumerate(lines) if line.startswith("    configuration:")), None)
    if start is None:
        return lines
    end = start + 1
    while end < len(lines) and not re.match(r"^    [a-z][a-z0-9_]*:", lines[end]):
        end += 1
    chunk = _replace_folded_read_date("\n".join(lines[start:end]), day)
    return [*lines[:start], *chunk.split("\n"), *lines[end:]]


def _without_publication(row: Mapping[str, Any]) -> dict[str, Any]:
    copied = dict(row)
    copied.pop("not_published_since", None)
    return copied


def _publication_only(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """The key alone was added or removed. One date replaced by another is neither."""
    was, now = before.get("not_published_since"), after.get("not_published_since")
    return _without_publication(before) == _without_publication(after) and (
        (was in (None, "")) != (now in (None, ""))
    )


def _drop_yaml_field(lines: list[str], key: str) -> list[str]:
    start = next((index for index, line in enumerate(lines) if line.startswith(f"    {key}:")), None)
    if start is None:
        return lines
    end = start + 1
    while end < len(lines) and not re.match(r"^    [a-z][a-z0-9_]*:", lines[end]):
        end += 1
    return [*lines[:start], *lines[end:]]


def _write_publication_day(lines: list[str], day: object) -> list[str]:
    """Quote the day so the next YAML load keeps a string, not a date."""
    quoted = f"    not_published_since: '{_iso_day(day)}'"
    return [*_drop_yaml_field(lines, "not_published_since"), quoted]


def _rewrite_card(
    path: Path,
    updates: list[tuple[tuple[object, ...], dict[str, Any]]],
    *,
    fields: Sequence[str] | None = None,
) -> None:
    path.write_text(rewritten_card_text(path, path.read_text(encoding="utf-8"), updates,
                                        fields=fields), encoding="utf-8")


def rewritten_card_text(
    path: Path,
    text: str,
    updates: list[tuple[tuple[object, ...], dict[str, Any]]],
    *,
    fields: Sequence[str] | None = None,
) -> str:
    """The card text ``_rewrite_card`` writes, from ``text`` (the card at ``path``), unwritten."""
    from schema.benchmark_values import validate_card_rows

    validate_card_rows(path, [row for _, row in updates])
    wanted = dict(updates)
    always = ("score", "evidence_date", "observed_at", "verified_at", "id", "sources")

    def update(match: re.Match[str]) -> str:
        block = match.group(0).rstrip("\n")
        row = yaml.safe_load("evidence:\n" + block)["evidence"][0]
        replacement = wanted.pop(evidence_key(row), None)
        if replacement is None:
            return match.group(0)
        lines = block.splitlines()
        if fields is None and _publication_only(row, replacement):
            if replacement.get("not_published_since") in (None, ""):
                lines = _drop_yaml_field(lines, "not_published_since")
            else:
                lines = _write_publication_day(lines, replacement.get("not_published_since"))
            return "\n".join(lines) + "\n"
        if fields is None:
            names = [
                name for name in (
                    *always, "model_id_as_evaluated", "date_type", "configuration",
                    "interval", "n", "effort", "derivation",
                )
                if name in always or replacement.get(name) != row.get(name)
            ]
        else:
            names = [name for name in fields if replacement.get(name) != row.get(name)]
        day = _iso_day(replacement.get("evidence_date"))
        old_configuration, new_configuration = row.get("configuration"), replacement.get("configuration")
        day = _read_day_of(new_configuration) or day
        patch_read_date = (
            "configuration" in names
            and isinstance(old_configuration, str)
            and isinstance(new_configuration, str)
            and _READ_DATE.sub(f"read {day}", old_configuration) == new_configuration
        )
        if patch_read_date:
            names = [name for name in names if name != "configuration"]
        for name in names:
            lines = readers._set_field(lines, name, replacement.get(name))
        if patch_read_date:
            lines = _patch_configuration_read_date(lines, day)
        if (
            row.get("not_published_since") not in (None, "")
            and replacement.get("not_published_since") in (None, "")
        ):
            lines = _drop_yaml_field(lines, "not_published_since")
        return "\n".join(lines) + "\n"

    changed = re.sub(
        r"(?ms)^  - benchmark_id:.*?"
        r"(?=^  - benchmark_id:|^  [a-z][a-z0-9_]*:|^[a-z][a-z0-9_]*:|^---$|\Z)",
        update,
        text,
    )
    if wanted:
        raise ValueError(f"{path}: could not locate {len(wanted)} changed evidence rows")
    return changed


def align_observation_cards(root: Path) -> list[str]:
    """Rewrite stored rows whose source URL is an observation projector.

    Returns the card paths that changed, relative to ``root``. Classification
    is ``source_publishes_row_date``. A dated projector is left alone, including
    when its evidence day is already the observation day and when its date
    value is missing.
    """
    changed: list[str] = []
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        rows = ((front.get("benchmarks") or {}).get("evidence") or [])
        updates = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            aligned = align_observation_dating(row)
            if (
                aligned.get("configuration") != row.get("configuration")
                or aligned.get("date_type") != row.get("date_type")
            ):
                updates.append((evidence_key(row), aligned))
        if not updates:
            continue
        before = path.read_text(encoding="utf-8")
        _rewrite_card(path, updates, fields=("date_type", "configuration"))
        if path.read_text(encoding="utf-8") == before:
            raise ValueError(f"{path}: observation alignment matched no text")
        written = {
            evidence_key(row): row
            for row in ((_front(path).get("benchmarks") or {}).get("evidence") or [])
            if isinstance(row, Mapping)
        }
        for key, aligned in updates:
            row = written.get(key)
            if row is None or (
                row.get("configuration") != aligned.get("configuration")
                or row.get("date_type") != aligned.get("date_type")
            ):
                raise ValueError(f"{path}: observation alignment did not stick")
        changed.append(path.relative_to(root).as_posix())
    return changed
