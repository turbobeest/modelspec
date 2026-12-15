"""First-row filing candidate matching and planning."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from decision import verify
from decision.excluded import excluded_sources
from decision.model import VerificationActor
from decision.verify import StoredRegions
from .evidence_rows import _rows_for_match, _verifier_skip_reason
from .helpers import _arena_reading_row, _card_names, _folds_outside_ascii, _front
from .matching import ARENA_RENAMED, _iso_day
from .models import (
    BoardReading,
    FIRST_ROWS_PER_RUN,
    FIRST_ROW_BOARD_PREFIXES,
    FIRST_ROW_HOST_CLASSES,
    FIRST_ROW_ORDER,
    FirstRow,
    FirstRowRefusal,
    RefreshReport,
    RowFailure,
    _subject,
)
from .ruling import _NAME_EFFORT, _name_effort

_FIRST_ROW_PARENTHESES = "board name contains parentheses"
_FIRST_ROW_NO_CARD = "no card has this name"
_FIRST_ROW_PUBLISHER = "publisher prefix is not the card's lab"
_FIRST_ROW_INACTIVE = "card is not active"
_FIRST_ROW_TWO_ROWS = "two board rows name this card"
_FIRST_ROW_OTHER_EFFORT = "the card is read at another effort on Arena"
_FIRST_ROW_NO_EFFORT_CONTROLS = "the card states it has no effort controls"
_TRAILING_PARENTHESIS = re.compile(r"\s*\([^()]*\)\s*$")

#: (key, newest first) per ``FIRST_ROW_ORDER`` name.
_FIRST_ROW_SORTS: dict[str, tuple[Callable[[FirstRow], Any], bool]] = {
    "premier": (lambda entry: not entry.premier, False),
    "release_date": (lambda entry: entry.release_date, True),
    "board": (lambda entry: entry.benchmark, False),
}


def order_first_rows(entries: Sequence[FirstRow],
                     order: Sequence[str] = FIRST_ROW_ORDER) -> list[FirstRow]:
    """``entries`` in the order the cap reads them (``FIRST_ROW_ORDER``)."""
    ordered = sorted(entries, key=lambda entry: (entry.benchmark, entry.model_id))
    for name in reversed(tuple(order)):
        key, newest_first = _FIRST_ROW_SORTS[name]
        ordered.sort(key=key, reverse=newest_first)  # stable, also when reversed
    return ordered


def first_row_host_class(url: str, terms: Mapping[str, str]) -> str:
    """The terms class of ``url``'s canonical host, for the first-row gate.

    ``cite-only`` for a host the public list or the register holds back, ``excluded``
    for an excluded publisher, ``missing`` for a host the register does not name or a
    URL that does not parse, else the register's class. Only ``permits`` and
    ``restricts`` file a first row.
    """
    from decision.retention import canonical_host, cite_only_status

    if excluded_sources().url(url):
        return "excluded"
    try:
        host = canonical_host(url)
    except ValueError:
        return "missing"
    if host is None:
        return "missing"
    held = cite_only_status(url)
    if held is None:
        return "missing"
    if terms.get(host) == "forbids":
        return "forbids"
    if held or terms.get(host) == "cite-only":
        return "cite-only"
    return str(terms.get(host) or "missing")


_FIRST_ROW_VARIANT_CARD = "the card is itself an effort variant, not a base card"
_FIRST_ROW_DATED = "a dated snapshot card; the board name states none of its dates"
_FIRST_ROW_OTHER_ALIAS = "the board name is another card's alias or former name"
_FIRST_ROW_REUSED = "the board name is reused by more than one card"
_FIRST_ROW_BOTH_READINGS = (
    "the name reads as a card's full name and as its base card at an effort"
)
_FIRST_ROW_NON_ASCII = "the board name has letters outside ASCII the matcher would drop"
#: Card fields that list other names the card is known by, where a card has them.
_KNOWN_NAME_FIELDS = ("aliases", "former_names", "previous_names")


def first_row_fold(name: str) -> str:
    """A name folded with its qualifiers and letters kept.

    ``slug(strip=False)`` for an ASCII name (the ``org/`` prefix dropped, ``+`` read as
    ``plus``, a dot as a break), with parentheses read as breaks, so "(Thinking)",
    "Instruct" and dates stay in the key. Unlike ``slug`` it keeps a letter outside
    ASCII: "Foo β" folds to ``foo-β``, never to ``foo``.
    """
    text = unicodedata.normalize("NFKC", name or "").lower().strip()
    if "/" in text and "://" not in text:
        text = text.rsplit("/", 1)[-1]
    text = text.replace("+", " plus ").replace(".", " ")
    return "-".join(part for part in re.split(r"[\W_]+", text) if part)


def _date_tokens(key: str) -> set[str]:
    """Tokens of a folded key that are dates or snapshot stamps: all digits, 4 to 8 long."""
    return {token for token in key.split("-") if token.isdigit() and 4 <= len(token) <= 8}


def _effort_variant_card(model_id: str, front: Mapping[str, Any]) -> bool:
    """True when the card's own display name or model id ends in an effort label.

    The labels are ``_NAME_EFFORT``'s ("xhigh", "max", ...). "Thinking" and "Instruct"
    are identity, not effort: a card named for them is its own base. A plain last word
    that ``verify.effort_word_is_name`` finds part of the card's own registered names
    (``_card_names``) is identity too: "Qwen3 Max" and "Mistral Medium" are models
    (MODEL-568). A parenthesised label, "(xHigh)", is always an effort, and so is a
    word whose stem is itself one of the card's names ("Bar xHigh" on ``lab/bar``).
    The model id's last word counts only where it is not the display name's own.
    """
    display = str(front.get("display_name") or "")
    if _name_effort(display) is not None:
        return True
    names = _card_names(front, model_id)

    def ends_in_label(name: str) -> bool:
        return (first_row_fold(name).rsplit("-", 1)[-1] or "") in _NAME_EFFORT

    if ends_in_label(display) and not verify.effort_word_is_name(display, names):
        return True
    stem = model_id.rsplit("/", 1)[-1]
    if first_row_fold(stem) == first_row_fold(display):
        return False  # the id spells the display name: the display decided it
    return ends_in_label(stem)


def first_row_index(fronts: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    """``first_row_fold`` of each card's display name and model id -> those model ids.

    Every card is indexed, whatever its status, so a name an inactive card shares is
    still shared. Qualifiers are never stripped on the card side. Aliases are not keys:
    only the name and the id are (``first_row_known_names`` holds the others).
    """
    index: dict[str, set[str]] = {}
    for model_id, front in fronts.items():
        for name in (front.get("display_name"), model_id):
            key = first_row_fold(str(name or ""))
            if key:
                index.setdefault(key, set()).add(model_id)
    return index


def first_row_known_names(fronts: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    """Every other name a card is known by, folded -> those model ids.

    The card's ``version``, its alias and former-name fields, the board names its
    Arena rows were filed under, and the names ``ARENA_RENAMED`` gives those rows now.
    A board name here that belongs to another card than the name match, or to more
    than one card, is ambiguous.
    """
    known: dict[str, set[str]] = {}

    def add(name: object, model_id: str) -> None:
        key = first_row_fold(str(name or ""))
        if key:
            known.setdefault(key, set()).add(model_id)

    for model_id, front in fronts.items():
        add(front.get("version"), model_id)
        for field_name in _KNOWN_NAME_FIELDS:
            values = front.get(field_name) or []
            for value in [values] if isinstance(values, str) else values:
                add(value, model_id)
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if isinstance(row, Mapping) and _arena_reading_row(row):
                stored = str(row.get("model_id_as_evaluated") or "")
                add(stored, model_id)
                add(ARENA_RENAMED.get(stored), model_id)
    return known


def first_row_match(
    name: str, index: Mapping[str, set[str]], fronts: Mapping[str, Mapping[str, Any]],
    known: Mapping[str, set[str]] | None = None,
) -> tuple[str | None, str, str | None, str, str | None]:
    """``(model_id, key, refusal, nearest, effort)`` for one board name.

    The design's matcher, not ``match_index`` and not the refresh's token sort, with
    the MODEL-478 review's rules. The key is ``first_row_fold(name)``: qualifiers are
    kept on both sides, so "Qwen3-Next 80B-A3B" never names the "(Thinking)" card. It
    must equal the key of exactly one card's display name or model id.

    A name with parentheses is refused, with one exception: one trailing parenthesis
    that ``_name_effort`` reads as a known effort label ("Claude Fable 5.2 (xHigh)").
    The full name is looked up first: a card with that full name ("Foo (Max)") is
    never read as its base card at that effort; with a base card too the name is
    ambiguous, and either way it is refused. Otherwise the name is matched on its base
    name, and ``effort`` is the label; the row lands on that base card at that effort
    or nowhere. A card whose own name ends in an effort label is a variant and is
    refused on every path, unless ``verify.effort_word_is_name`` finds the word part of
    the card's own registered names ("Qwen3 Max" is its own card, MODEL-568).
    A name with a letter outside ASCII is refused: the verifier would drop it.

    A card whose display name, ``version`` or model id carries a date or snapshot
    stamp takes only a board name that states one of those dates. A name that ``known`` (from
    ``first_row_known_names``) gives another card, or more than one card, is refused.
    A publisher prefix (``lab/`` before the first ``/`` of a name that is not a URL)
    must be the card's lab. The card must be active. ``nearest`` is the one card the
    key names, even when the name is refused; it is empty when no single card does.
    """
    known = known or {}
    if _folds_outside_ascii(name):
        return None, first_row_fold(name), _FIRST_ROW_NON_ASCII, "", None
    effort = None
    base = name
    if "(" in name or ")" in name:
        effort = _name_effort(name)
        base = _TRAILING_PARENTHESIS.sub("", name) if effort else name
    key = first_row_fold(base)
    hits = index.get(key, set()) if key else set()
    nearest = next(iter(hits)) if len(hits) == 1 else ""
    if "(" in base or ")" in base:
        return None, key, _FIRST_ROW_PARENTHESES, nearest, None
    if effort is not None:
        # The full name first: a "Foo (Max)" card is never read as Foo at max effort.
        whole = index.get(first_row_fold(name), set())
        if whole and hits:
            return None, key, _FIRST_ROW_BOTH_READINGS, "", effort
        if whole:
            only = next(iter(whole)) if len(whole) == 1 else ""
            return None, key, _FIRST_ROW_VARIANT_CARD, only, effort
    if not hits:
        return None, key, _FIRST_ROW_NO_CARD, "", effort
    if len(hits) > 1:
        return None, key, f"{len(hits)} cards share this name", "", effort
    model_id = nearest
    front = fronts[model_id]
    # A card whose own name ends in an effort label is a variant, unless MODEL-568's
    # ``verify.effort_word_is_name`` finds the word part of its own names ("Qwen3 Max").
    if _effort_variant_card(model_id, front):
        return None, key, _FIRST_ROW_VARIANT_CARD, model_id, effort
    stamps = set().union(*(
        _date_tokens(first_row_fold(str(value or "")))
        for value in (front.get("display_name"), front.get("version"), model_id)
    ))
    if stamps and not stamps & _date_tokens(key):
        return None, key, _FIRST_ROW_DATED, model_id, effort
    for folded in dict.fromkeys((key, first_row_fold(name))):
        owners = set(known.get(folded, set()))
        if len(owners) > 1:
            return None, key, _FIRST_ROW_REUSED, model_id, effort
        if owners and owners != {model_id}:
            return None, key, _FIRST_ROW_OTHER_ALIAS, model_id, effort
    if "/" in base and "://" not in base:
        publisher = base.split("/", 1)[0].strip().casefold()
        if publisher != model_id.split("/", 1)[0].casefold():
            return None, key, _FIRST_ROW_PUBLISHER, model_id, effort
    if str(front.get("status") or "") != "active":
        return None, key, _FIRST_ROW_INACTIVE, model_id, effort
    return model_id, key, None, model_id, effort


def _arena_efforts(front: Mapping[str, Any]) -> set[str]:
    """The efforts the card's Arena dataset rows are read at: each row's ``effort``, or
    the level its stored name's parenthesis states, as the weekly refresh reads them."""
    efforts: set[str] = set()
    for row in (front.get("benchmarks") or {}).get("evidence") or []:
        if not isinstance(row, Mapping) or not _arena_reading_row(row):
            continue
        effort = row.get("effort") or _name_effort(str(row.get("model_id_as_evaluated") or ""))
        if effort:
            efforts.add(str(effort).casefold())
    return efforts


def _states_no_effort_controls(front: Mapping[str, Any]) -> bool:
    return any(
        isinstance(fact, Mapping) and fact.get("facet") == "feature.effort_controls"
        and fact.get("value") is False
        for fact in front.get("facts") or []
    )


def _effort_refusal(front: Mapping[str, Any], effort: str | None) -> str | None:
    """Why the card may not take a row at ``effort``, or None.

    A name with no effort is the card's own name. An effort row needs a card whose
    Arena rows are read at that effort already, or a card read at no effort on Arena
    (it may take the board's) that does not state it has no effort controls.
    """
    if effort is None:
        return None
    stored = _arena_efforts(front)
    if stored:
        return None if effort in stored else _FIRST_ROW_OTHER_EFFORT
    return _FIRST_ROW_NO_EFFORT_CONTROLS if _states_no_effort_controls(front) else None


def _premier_ids(root: Path) -> set[str]:
    path = root / "premier" / "slice-1.yaml"
    if not path.is_file():
        return set()
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(row.get("model_id")) for row in loaded.get("models") or []
            if isinstance(row, Mapping)}


def _catalogue(root: Path) -> tuple[dict[str, Path], dict[str, dict[str, Any]]]:
    """Every card in the catalogue: model id -> path, and model id -> front matter."""
    paths: dict[str, Path] = {}
    fronts: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        model_id = str(front.get("model_id") or "")
        if model_id:
            paths[model_id] = path
            fronts[model_id] = front
    return paths, fronts


def _has_row_on(front: Mapping[str, Any], benchmark_ids: Iterable[str]) -> bool:
    wanted = set(benchmark_ids)
    return any(
        isinstance(row, Mapping) and row.get("benchmark_id") in wanted
        for row in (front.get("benchmarks") or {}).get("evidence") or []
    )


def plan_first_rows(
    *,
    root: Path,
    report: RefreshReport,
    boards: Sequence[BoardReading],
    terms: Mapping[str, str],
    regions: StoredRegions,
    extractors: Sequence[Any],
    observed_at: str,
    collector: VerificationActor,
    pending_additions: Mapping[Path, Sequence[Mapping[str, Any]]] | None = None,
) -> list[tuple[Path, str, dict[str, Any], BoardReading]]:
    """First rows for active catalogue cards with no row on a board the run read.

    A board qualifies when its key is in ``FIRST_ROW_BOARD_PREFIXES``, the run wrote
    it whole, it was not read as cite-only, and the canonical host of its fetch URL and
    of the row's source URL is ``permits`` or ``restricts``. One board row files one
    row on one card, and only when the matcher names that card and no other board row
    names it too. The verifier must accept the row before it is planned. Rows past
    ``FIRST_ROWS_PER_RUN`` are reported and not returned. Fills the report's
    ``first_rows*`` fields; returns ``(path, model_id, row, board)`` to write.
    """
    report.first_rows_considered = True
    paths, fronts = _catalogue(root)
    catalogue_fronts = list(fronts.values())  # path order, as _evidence_template reads it
    index = first_row_index(fronts)
    known = first_row_known_names(fronts)
    written = set(report.arena_boards_written)
    planned_keys = {
        (path, str(row.get("benchmark_id"))) for path, rows in (pending_additions or {}).items()
        for row in rows
    }
    premier = _premier_ids(root)
    accepted: list[tuple[Path, str, dict[str, Any], BoardReading, FirstRow]] = []
    for board in sorted(boards, key=lambda item: item.key):
        if not board.key.startswith(FIRST_ROW_BOARD_PREFIXES) or board.key not in written:
            continue
        benchmark_label = ",".join(sorted(board.benchmark_ids))
        if board.cite_only:
            report.failures.append(RowFailure(
                "*", benchmark_label, board.source_url,
                "first rows: the board was read as cite-only; no first row filed",
            ))
            continue
        host = first_row_host_class(board.source_url, terms)
        if host not in FIRST_ROW_HOST_CLASSES:
            report.failures.append(RowFailure(
                "*", benchmark_label, board.source_url,
                f"first rows: the board's host is {host}; no first row filed",
            ))
            continue
        named: dict[str, list[tuple[Mapping[str, Any], str, str | None]]] = {}
        unmatched = 0
        for dataset_row in board.rows:
            name = _subject(dataset_row)
            if not name or dataset_row.get(board.value_field) is None:
                continue
            model_id, key, refusal, nearest, effort = first_row_match(
                name, index, fronts, known)
            near = model_id or nearest
            if near and _has_row_on(fronts[near], board.benchmark_ids):
                continue  # the card already has a row here: the refresh owns it
            if refusal == _FIRST_ROW_NO_CARD:
                unmatched += 1
                continue
            if refusal is not None:
                report.first_rows_refused.append(FirstRowRefusal(
                    benchmark_label, name, key, refusal, near,
                ))
                continue
            named.setdefault(str(model_id), []).append((dataset_row, key, effort))
        if unmatched:
            report.first_rows_unmatched[board.key] = unmatched
        templates: dict[str, Mapping[str, Any] | None] = {}
        for model_id, named_rows in sorted(named.items()):
            hits = []
            for row, key, effort in named_rows:
                refusal = _effort_refusal(fronts[model_id], effort)
                if refusal is None:
                    hits.append((row, key, effort))
                else:
                    report.first_rows_refused.append(FirstRowRefusal(
                        benchmark_label, _subject(row), key, refusal, model_id,
                    ))
            if len(hits) > 1:
                report.first_rows_refused.extend(
                    FirstRowRefusal(benchmark_label, _subject(row), key, _FIRST_ROW_TWO_ROWS,
                                    model_id)
                    for row, key, _effort in hits
                )
                continue
            if not hits:
                continue
            dataset_row, key, effort = hits[0]
            name = _subject(dataset_row)
            rows, failures = _rows_for_match(
                root=root, model_id=model_id, board=board, matched=dataset_row,
                templates=templates, fronts=catalogue_fronts,
            )
            for failure in failures:
                report.first_rows_refused.append(FirstRowRefusal(
                    failure.benchmark, name, key, failure.reason, model_id,
                ))
            for row in rows:
                benchmark = str(row["benchmark_id"])
                source_host = first_row_host_class(str(row["source_url"]), terms)
                if source_host not in FIRST_ROW_HOST_CLASSES:
                    report.first_rows_refused.append(FirstRowRefusal(
                        benchmark, name, key, f"the row's source host is {source_host}",
                        model_id,
                    ))
                    continue
                if (paths[model_id], benchmark) in planned_keys:
                    continue
                reason, _diffs, _outcome = _verifier_skip_reason(
                    model_id, fronts[model_id], row, board, regions, observed_at,
                    extractors, collector, card_identity=True,
                )
                if reason:
                    report.first_rows_refused.append(FirstRowRefusal(
                        benchmark, name, key, reason, model_id,
                    ))
                    continue
                accepted.append((paths[model_id], model_id, row, board, FirstRow(
                    card=paths[model_id].relative_to(root).as_posix(),
                    model_id=model_id, benchmark=benchmark, board_name=name, match_key=key,
                    source=str(row["source_url"]), score=float(row["score"]),
                    evidence_date=str(row["evidence_date"]), effort=row.get("effort"),
                    premier=model_id in premier,
                    release_date=_iso_day(fronts[model_id].get("release_date")),
                )))
    ordered = order_first_rows([item[4] for item in accepted])
    position_of = {id(entry): position for position, entry in enumerate(ordered)}
    accepted.sort(key=lambda item: position_of[id(item[4])])
    planned: list[tuple[Path, str, dict[str, Any], BoardReading]] = []
    for position, (path, model_id, row, board, entry) in enumerate(accepted):
        if position >= FIRST_ROWS_PER_RUN:
            report.first_rows_capped.append(replace(entry, capped=True))
            continue
        report.first_rows.append(entry)
        planned.append((path, model_id, row, board))
    return planned
