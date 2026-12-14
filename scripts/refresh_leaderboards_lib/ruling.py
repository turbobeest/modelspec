"""Owner ruling and effort-rank comparison helpers."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from decision import verify
from decision.verify import split_model_cell
from scripts import model_160_evidence as readers
from .guard_effort import _card_effort_level, _stem_without_trailing_effort
from .helpers import _effort_word_is_card_name
from .matching import _cell_numeric
from .models import BoardReading, _subject

#: The effort a board name's trailing parenthesis may state: explicit map, nothing else.
#: "(thinking)", a date or an agent harness is not an effort, and stays in the name.
_NAME_EFFORT = {"minimal": "minimal", "low": "low", "medium": "medium", "high": "high",
                "xhigh": "xhigh", "max": "max", "maximum": "max"}


def _name_effort(subject: str | None) -> str | None:
    """The effort a board name states in its trailing parenthesis, or None (MODEL-498).

    "Claude-Fable-5.2 (max)" states ``max``; "(max effort)" too. Any other suffix,
    or none, states no effort. The match itself is unchanged.
    """
    found = re.search(r"\(([^()]*)\)\s*$", subject or "")
    if not found:
        return None
    qualifier = verify._EFFORT_QUALIFIER.match(found.group(1).strip().casefold())
    return _NAME_EFFORT.get(qualifier.group(1)) if qualifier else None


_BOARD_RENAMED_TO_EFFORT = (
    "board names this row with an effort the stored name does not state; "
    "not matched without a stated effort"
)

#: A row that carries ``derivation.owner_ruling`` cites the copy its ruling read
#: (``decision.board_ruling.row_problem``). The refresh never rewrites it: while the
#: board shows the ruled value the row is left byte for byte, and a board that shows
#: another value, or none, is reported for a new ruling (MODEL-478).
RULED_ROW_DIFFERS = (
    "owner-ruled row: the board shows a different value than the ruling; "
    "not rewritten, it needs a new owner ruling"
)
RULED_ROW_EMPTY = (
    "owner-ruled row: the board lists no value for it; "
    "not marked, it needs a new owner ruling"
)


RULED_ROW_TWIN = (
    "row shares its evidence key (benchmark, source, stored name, score) with an "
    "owner-ruled row; not rewritten"
)

#: MODEL-123 keeps the board's highest-effort row for a model (MODEL-588). A stored
#: row the board also lists at a higher effort, under the same identity and agent,
#: is not re-dated: the refresh reports it so a person files the higher row.
HIGHER_EFFORT_ON_BOARD = (
    "board lists this model at a higher effort than the stored row; "
    "not rewritten, MODEL-123 keeps the highest-effort row"
)

#: Row cells that make two same-name rows different runs, not effort levels of one:
#: the agent or harness, and the board's own release or version of the benchmark.
_RUN_CELLS = ("agent", "harness", "version")

#: Boards whose reader makes the ``reasoning_effort`` cell by cutting a trailing
#: effort word off the model cell (``readers.project_cursorbench``). That cell may be
#: part of another model's name ("Codex Max", "Mistral Medium"), so the higher-effort
#: check never ranks it. The refresh reads FrontierCode from its JSON, where the
#: effort is the board's own key; the glued-label reader is not used here.
NAME_SPLIT_EFFORT_BOARDS = frozenset({"cursorbench"})

#: Effort levels, lowest first. A row with no level, or ``default``, is below them all.
_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")


def _row_effort_rank(row: Mapping[str, Any], *, trust_cell: bool = True
                     ) -> tuple[str, int] | None:
    """The row's identity and effort rank; None for a level outside ``_EFFORT_ORDER``.

    The identity is ``split_model_cell``'s with ``+`` read as ``plus`` (as
    ``_plus_tokens`` does): only an effort qualifier is split off, so a compound
    parenthesis ("High, 32K, 20251101") keeps its tokens and is another identity
    than the bare name, and ``Foo+`` is not ``Foo``. A ``reasoning_effort`` cell wins;
    with ``trust_cell`` off (``NAME_SPLIT_EFFORT_BOARDS``) a row with one is not ranked.
    """
    identity, named = split_model_cell(_subject(row).replace("+", " plus "))
    cell = row.get("reasoning_effort")
    if cell not in (None, "") and not trust_cell:
        return None
    level = named if cell in (None, "") else _card_effort_level(cell)
    if cell not in (None, "") and level is None:
        return None
    if level in (None, "default"):
        return identity, -1
    if level not in _EFFORT_ORDER:
        return None
    return identity, _EFFORT_ORDER.index(level)


def _higher_effort_row(
    board: BoardReading, match: Mapping[str, Any], model_id: str,
    front: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """A board row for the matched row's model at a strictly higher effort, or None.

    Same identity, the same run cells (``_RUN_CELLS``: agent, harness, board
    version), and a value in the board's value field.
    An effort word that ends the card's own name is a name, not a level (MODEL-568):
    that row is the bare name, and a parenthesised level of the same name is above
    it. A ``reasoning_effort`` cell is a level, except on a board whose reader cut it
    off the name (``NAME_SPLIT_EFFORT_BOARDS``), where it is never ranked. Only the
    spellings ``split_model_cell`` reads are compared: a row in another spelling is
    not refused here (the check reports, it never picks a row).
    """
    trust = board.key not in NAME_SPLIT_EFFORT_BOARDS
    ranked: tuple[str, int] | None
    subject = _subject(match)
    if match.get("reasoning_effort") in (None, "") and split_model_cell(subject)[1] is None \
            and _stem_without_trailing_effort(subject) != readers.normalise_name(subject):
        # A bare trailing effort word ("Foo Max"): a name word of this card is the
        # bare name; any other such word is a level this check does not rank.
        if not _effort_word_is_card_name(subject, model_id, front):
            return None
        ranked = split_model_cell(subject.replace("+", " plus "))[0], -1
    else:
        ranked = _row_effort_rank(match, trust_cell=trust)
    if ranked is None or not ranked[0]:
        return None
    identity, rank = ranked
    for row in board.rows:
        if row is match or any(row.get(key) != match.get(key) for key in _RUN_CELLS):
            continue
        if not _cell_numeric(row.get(board.value_field)):
            continue
        other = _row_effort_rank(row, trust_cell=trust)
        if other is not None and other[0] == identity and other[1] > rank:
            return row
    return None


_MALFORMED_RULING = object()


def _unruled_row(rows: Iterable[Mapping[str, Any]], benchmark: str, model: str,
                 score: float) -> Mapping[str, Any]:
    """The planned row again, by benchmark, stored name and score. Only a row without an
    owner ruling is planned (``_plan_observations``), so a ruled row is never returned."""
    return next(row for row in rows
                if row.get("benchmark_id") == benchmark
                and row.get("model_id_as_evaluated") == model
                and float(row["score"]) == score
                and _ruled_value(row) is None)


def _ruled_value(row: Mapping[str, Any]) -> object:
    """The value the row's owner ruling fixed, or ``None`` when the row claims no ruling.

    A ruling block with no number (``not_disclosed``, or a malformed block) has no value a
    board can equal, so ``_MALFORMED_RULING`` stands for it and every board value differs."""
    from decision.owner_ruling import has_ruling, ruling_block

    if not has_ruling(row):
        return None
    block = ruling_block(row) or {}
    value = block.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _MALFORMED_RULING
    return value


def _board_shows_ruled_value(row: Mapping[str, Any], board_value: float) -> bool:
    """The board's value is the ruled value, and the row still stores that value.

    The board value is the score the card would store (``_stored_score``: an Arena
    dataset-root row keeps two decimals, as every refresh stores it). Equality is exact up
    to float noise from unit scaling (a fraction board times 100, an absolute 1e-9), never
    the half-unit tolerance a reread uses: a ruling fixed one number."""
    ruled = _ruled_value(row)
    if ruled is None or ruled is _MALFORMED_RULING:
        return False
    try:
        stored = float(row["score"])
    except (KeyError, TypeError, ValueError):
        return False

    def same(a: float, b: float) -> bool:
        return math.isclose(a, b, rel_tol=0.0, abs_tol=1e-9)

    return same(float(ruled), stored) and same(float(board_value), float(ruled))


def _name_stem(subject: str | None) -> str:
    return readers.normalise_name(re.sub(r"\([^()]*\)\s*$", "", subject or ""))


def _board_renamed_to_an_effort(board: BoardReading, stored_name: str) -> bool:
    """True when the stored name ends in a parenthesis that states no effort ("(Think)")
    and the board lists the same stem only under names that state an effort (MODEL-505).

    The stored row is not matched to such a row: the effort is the board's, not
    the stored name's, and the writer does not pick one.
    """
    if not re.search(r"\([^()]*\)\s*$", stored_name) or _name_effort(stored_name) is not None:
        return False
    stem = _name_stem(stored_name)
    return bool(stem) and any(
        _name_stem(_subject(row)) == stem and _name_effort(_subject(row)) is not None
        for row in board.rows
    )
