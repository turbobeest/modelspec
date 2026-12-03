#!/usr/bin/env python3
"""Refresh evidence from registered live boards (MODEL-124 and MODEL-113).

The weekly premier-set refresh updates existing evidence rows. In latest
mode, every catalogue card with a row on a collected Arena board is refreshed
with that board. A board is written whole or left whole. ``ARENA_ROWS_PER_RUN``
counts rewritten rows and stops before the next board would pass it. A release-signal
run may also add evidence to an explicitly selected existing card when one
registered board row matches exactly and the board has an unambiguous metadata
template. The refresh never adds a card or changes identity or licence facts.
The Arena revision is one setting. An explicit ``arena_latest`` argument
wins. Otherwise ``MODELSPEC_ARENA_REVISION`` is ``pinned`` when unset or
empty, or ``latest``. Any other value is an error that names the variable.
``--arena-latest`` requests ``latest``.
Board readers produce one retained projection per board observation. New,
changed and confirmed evidence passes through the normal two-key verification
queue.
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import math
import os
import re
import tempfile
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from decision.credit import credit_for
from decision.excluded import excluded_sources
from decision.log_segments import rotated_log_of
from decision.model import (
    SourceRef,
    TargetRef,
    VerificationActor,
    evidence_verification_value,
)
from decision import verify
from decision.sources import CopyStore, fingerprint_bytes, load_sources, require_source_url
from decision.units import UNITS, unit_id
from decision.verify import (
    Claim,
    Diff,
    Queue,
    StoredRegions,
    VerificationLog,
    deterministic_extractors,
    numbers_agree,
    parse_quantity,
    split_model_cell,
    structured_name_effort,
    verify as verify_one,
)
from decision.verify import (
    run as verify_claims,
)
from scripts import model_160_evidence as readers
from scripts.observation_dates import observation_metadata_date
from scripts.evidence_reread import load_terms as _load_register
from scripts.model_143_evidence import evidence_id, evidence_key, measured_by

#: A configuration cites the day the board was read as the standalone word ``read``
#: and a date. A hyphenated word such as ``re-read`` is not that citation.
_READ_DATE = re.compile(r"(?<![\w-])read \d{4}-\d{2}-\d{2}\b")


def _read_day_of(text: object) -> str | None:
    """The day in the one ``read <date>`` of ``text``; None when it has none or several."""
    if not isinstance(text, str):
        return None
    found = _READ_DATE.findall(text)
    return found[0][5:] if len(found) == 1 else None


def _retell_read_day(text: object, day: str) -> object:
    """Set the one ``read <date>`` of ``text`` to ``day``. Text with two or none stays."""
    if _read_day_of(text) is None or not day:
        return text
    return _READ_DATE.sub(f"read {day}", str(text))
#: The same citation in a folded YAML scalar, where the date can sit on the next line.
_READ_DATE_FOLDED = re.compile(
    r"(?<![\w-])read(?:[ \t]+|[ \t]*\n[ \t]+)(\d{4}-\d{2}-\d{2})\b"
)
#: Projector columns that are the row's own measurement or publish date.
_SOURCE_DATE_KEYS = ("date", "leaderboard_publish_date", "started_at", "Started at", "release_date")
#: Card vocabulary for a row dated by the observation. The decision contract
#: publishes this value as ``observed``.
OBSERVATION_DATE_TYPE = "evaluated"

ROOT = Path(__file__).resolve().parents[1]
USER_AGENT = "ModelSpec-Leaderboard-Refresh/1.0 (+https://modelspec.dev)"
ARENA_DATASET = "lmarena-ai/leaderboard-dataset"
ARENA_DATASET_ROOT = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"
ARENA_REVISION = readers.ARENA_REVISION
#: Rewritten Arena rows in one run. A board that would pass this waits, whole.
ARENA_ROWS_PER_RUN = 5000
ARENA_BOARDS = {
    **readers.ARENA,
    "arena_webdev": ("webdev", "overall"),
}
MTEB_API = "https://mteb-leaderboard-backend.hf.space/v1/benchmarks/{}/scores"
#: (key, board URL, registered source, {benchmark id: projected column}, stored unit). A task-type
#: column is the board's own mean over that type's tasks; the board publishes it only
#: for a model scored on every one of them (MODEL-242).
MTEB_BOARDS = (
    ("eng", readers.MTEB_URL, "model-160-mteb-eng-v2",
     {"mteb_eng_v2": "mean_task", "mteb_v2_reranking": "reranking",
      "mteb_v2_retrieval": "retrieval"}, "percent"),
    ("multilingual", MTEB_API.format("MTEB(Multilingual,%20v2)"),
     "model-143-evidence-mteb-multilingual-v2-json",
     {"mteb_multilingual_v2": "mean_task", "mteb_multilingual_v2_reranking": "reranking"},
     "percent"),
    ("cmn", MTEB_API.format("MTEB(cmn,%20v1)"), "model-242-mteb-cmn-v1-json",
     {"mteb_cmn_v1_reranking": "reranking"}, "percent"),
    ("followir", MTEB_API.format("FollowIR"), "model-242-mteb-followir-json",
     {"followir": "mean_task"}, "p-MRR (x100)"),
)
MTEB_ROW = {"unit": "percent", "source_kind": "benchmark_author"}
COLLECTOR = VerificationActor(
    agent="codex-model-124",
    model_family="openai",
    method="weekly-live-board-refresh@1",
)


def require_allowed_source(url: str, benchmark_ids: Iterable[str] = ()) -> None:
    """Refuse excluded publishers before any network request is made."""
    excluded = excluded_sources()
    if excluded.url(url) or any(excluded.benchmark(benchmark) for benchmark in benchmark_ids):
        raise ValueError(f"excluded source refused: {url}")
    if "lmarena" in url.casefold() and ARENA_DATASET not in url:
        raise ValueError("Arena must come from the pinned Hugging Face dataset")


@dataclass(frozen=True)
class BoardReading:
    key: str
    source_id: str
    benchmark_ids: frozenset[str]
    source_url: str
    observed_at: str
    rows: tuple[Mapping[str, Any], ...]
    value_field: str
    fraction: bool = False
    snapshot_ref: str | None = None
    card_urls: frozenset[str] = frozenset()
    #: ``unit`` and ``source_kind`` for a row the board adds. A board that declares
    #: them can seed a benchmark no card carries yet; otherwise a card row is the template.
    row_template: Mapping[str, str] | None = None
    #: A board whose rows carry a reasoning effort and an agent (Terminal-Bench): the
    #: card benchmark id whose stored board rows state the effort a card is read at.
    #: The new-row match narrows same-name rows to that effort, and the row it adds
    #: carries the effort and the agent. None for every other board.
    effort_basis: str | None = None
    #: The board's projector puts the value key on every listed row, with an
    #: explicit None where the source lists the model and prints no measured value.
    #: Default off: only a board declared in ``UNPUBLISHED_CELL_BOARDS`` may mark.
    explicit_empty_cells: bool = False
    #: The page was read in memory from a cite-only host (MODEL-482). ``snapshot_ref`` is
    #: the page's sha256; no bytes were kept anywhere. Its rows are written as ``cited``.
    cite_only: bool = False

    def __post_init__(self) -> None:
        date.fromisoformat(self.observed_at)
        require_allowed_source(self.source_url, self.benchmark_ids)
        row_dates = {str(row["observed_at"]) for row in self.rows if row.get("observed_at")}
        if row_dates and row_dates != {self.observed_at}:
            raise ValueError(
                f"{self.key}: one observation date required; got {sorted(row_dates)}"
            )


@dataclass(frozen=True)
class ScoreChange:
    card: str
    model_id: str
    model: str
    benchmark: str
    old_value: float
    new_value: float
    source: str
    observed_date: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "card": self.card,
            "model": self.model_id,
            "benchmark": self.benchmark,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "source": self.source,
            "observed_date": self.observed_date,
            # The workflow sets this once a pull request exists.
            "pr": None,
        }


@dataclass(frozen=True)
class RowObservation:
    card: str
    model_id: str
    model: str
    benchmark: str
    old_value: float
    new_value: float
    source: str
    observed_date: str
    evidence_date: str
    #: ``source_publishes_row_date`` on the card row's source URL.
    source_dated: bool = False
    #: The matched dataset row's reading. Empty until ``_plan_observations`` fills it.
    reading_interval: tuple[float, float] | None = None
    reading_n: int | None = None
    reading_effort: str | None = None
    reading_publish_date: str | None = None
    reading_revision: str = ""
    reading_checked: bool = False
    reading_rank: int | None = None
    #: The board's own name for the row, when the stored name matched it through
    #: ``ARENA_RENAMED``. The refiled row names this reading. None otherwise.
    reading_name: str | None = None
    #: The card stored an Arena float with more than two decimals that rounds to this reading.
    score_repair: bool = False
    #: The effort word that ends the stored name is part of the card's name (MODEL-568).
    name_word: bool = False

    @property
    def changed(self) -> bool:
        if self.score_repair:
            return False
        return self.old_value != self.new_value

    def score_change(self) -> ScoreChange:
        return ScoreChange(
            card=self.card,
            model_id=self.model_id,
            model=self.model,
            benchmark=self.benchmark,
            old_value=self.old_value,
            new_value=self.new_value,
            source=self.source,
            observed_date=self.observed_date,
        )


@dataclass(frozen=True)
class RowFailure:
    model_id: str
    benchmark: str
    source: str
    reason: str


@dataclass(frozen=True)
class PublicationMark:
    """A row the live board listed with no value, or listed with a value again.

    ``day`` is the stored ``not_published_since`` for a row that stays marked,
    and the run's observation day for a row this run marks. ``last_seen`` is
    the row's ``observed_at``, or its ``evidence_date`` when that is absent.
    """

    kind: str
    card: str
    model_id: str
    benchmark: str
    model: str
    source: str
    score: float
    last_seen: str
    day: str


@dataclass(frozen=True)
class FirstRow:
    """One first row the weekly job planned on a card with no row on that board (MODEL-478).

    The audit entry the design asks for: the card, the benchmark, the board's name for
    the row, the match key, the source URL, and whether the cap stopped it.
    """

    card: str
    model_id: str
    benchmark: str
    board_name: str
    match_key: str
    source: str
    score: float
    evidence_date: str
    capped: bool = False
    #: The effort the board name's parenthesis states, filed on the base card; else None.
    effort: str | None = None
    #: The ordering inputs (``FIRST_ROW_ORDER``): a premier-lineup card, its release date.
    premier: bool = False
    release_date: str = ""


@dataclass(frozen=True)
class FirstRowRefusal:
    """A board row the first-row filer did not file, and why.

    ``model_id`` is the card the row resolved to, or, for a name refused before the
    match (parentheses), the one card its normalised name would name; empty when no
    card has the name.
    """

    benchmark: str
    board_name: str
    match_key: str
    reason: str
    model_id: str = ""


@dataclass(frozen=True)
class ScoreOnlyResult:
    ok: bool
    errors: tuple[str, ...] = ()
    classes: Mapping[str, int] = field(default_factory=dict)

    @property
    def merge_class(self) -> str:
        """``human-review`` when the diff adds a first row; ``score-only`` otherwise."""
        return FIRST_ROW_MERGE_CLASS if self.classes.get("first_row") else SCORE_ONLY_MERGE_CLASS

    @property
    def labels(self) -> tuple[str, ...]:
        """The pull-request labels this diff needs: ``first-row`` when it adds one."""
        return (FIRST_ROW_LABEL,) if self.classes.get("first_row") else ()


@dataclass
class RefreshReport:
    boards: dict[str, dict[str, Any]] = field(default_factory=dict)
    changes: list[ScoreChange] = field(default_factory=list)
    reconfirmed: list[RowObservation] = field(default_factory=list)
    failures: list[RowFailure] = field(default_factory=list)
    quarantined: list[RowFailure] = field(default_factory=list)
    #: First rows a cite-only board would add: nothing is written and no claim is filed.
    held_for_review: list[RowFailure] = field(default_factory=list)
    #: Live card rows this run did not re-date and that are older than ``STALE_AFTER_DAYS``.
    #: A board that failed to read, or a row it no longer lists, shows up here, so a run
    #: that wrote other rows cannot hide a board going stale (MODEL-482).
    left_stale: list[RowFailure] = field(default_factory=list)
    #: Rows whose source listed them with no value, or listed a value again.
    not_published: list[PublicationMark] = field(default_factory=list)
    #: Owner-ruled rows the board still shows at the ruled value: read, left as they are.
    ruled_kept: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
    added: int = 0
    #: Arena rows on boards this run left whole. Skips and a revision gate are not counted.
    arena_rows_left: int = 0
    #: Arena rows whose benchmark id is not one of ``ARENA_BOARDS``.
    arena_rows_without_board: int = 0
    #: Arena rows whose ``source_url`` is not the dataset root.
    arena_rows_off_root: int = 0
    arena_revision: str = ""
    arena_revision_fallback: str | None = None
    arena_revision_latest: bool = False
    #: Arena boards this run wrote whole (``_refresh_arena_boards``). First rows read only these.
    arena_boards_written: list[str] = field(default_factory=list)
    #: True when the run planned first rows (``first_rows=True``).
    first_rows_considered: bool = False
    #: First rows written this run, at most ``FIRST_ROWS_PER_RUN`` (MODEL-478).
    first_rows: list[FirstRow] = field(default_factory=list)
    #: First rows that passed every check and that the cap stopped: listed, not written.
    first_rows_capped: list[FirstRow] = field(default_factory=list)
    #: Board rows naming a model with no row on that board that were not filed, and why.
    first_rows_refused: list[FirstRowRefusal] = field(default_factory=list)
    #: Board rows whose normalised name no card has, per board: counted, not listed.
    first_rows_unmatched: dict[str, int] = field(default_factory=dict)
    #: Per Arena board, rows at the publish date this run read, and rows left older.
    #: A board the run did not read is ``not read`` and is left out of the count.
    #: None until the run attaches the census. An empty list is a real zero.
    arena_publish_dates: list[dict[str, Any]] | None = None

    def board(self, key: str) -> dict[str, Any]:
        return self.boards.setdefault(
            key,
            {"models_read": 0, "models_reconfirmed": 0, "values_changed": 0,
             "failures": []},
        )


def json_board(
    *,
    key: str,
    source_id: str,
    benchmark_ids: set[str],
    source_url: str,
    body: bytes,
    observed_at: str,
    value_field: str,
    fraction: bool = False,
    snapshot_ref: str | None = None,
    explicit_empty_cells: bool = False,
) -> BoardReading:
    payload = json.loads(body)
    rows = payload["rows"] if isinstance(payload, Mapping) else payload
    return BoardReading(
        key=key,
        source_id=source_id,
        benchmark_ids=frozenset(benchmark_ids),
        source_url=source_url,
        observed_at=observed_at,
        rows=tuple(rows),
        value_field=value_field,
        fraction=fraction,
        snapshot_ref=snapshot_ref,
        explicit_empty_cells=explicit_empty_cells,
    )


def _subject(row: Mapping[str, Any]) -> str:
    return str(next((row[key] for key in (
        "model", "model_name", "Model version", "model_display", "name"
    ) if row.get(key)), ""))


def _value(board: BoardReading, row: Mapping[str, Any], unit: str | None) -> float:
    value = row[board.value_field]
    quantity = readers.parse_quantity(str(value)) if isinstance(value, str) else None
    number = quantity.number if quantity else value
    if board.fraction and unit_id(unit) in {"percent", "p-mrr (x100)"}:
        number *= 100
    return float(number)


#: A live card row this run left older than this many days is reported. The freshness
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


def _claim(model_id: str, front: Mapping[str, Any], row: Mapping[str, Any],
           board: BoardReading, collector: VerificationActor | None = None,
           *, card_identity: bool = False) -> Claim:
    """The claim a written row files. ``collector`` is the run's actor; None is the
    weekly refresh's ``COLLECTOR`` (read when called, so a caller's override holds).

    ``card_identity`` (a first row, MODEL-478) names the card only, by its display
    name, version and model id: the verifier must find the board row from the card's
    own identity, not from the board name the row copied.
    """
    display = front.get("display_name")
    names = tuple(dict.fromkeys(filter(None, (
        None if card_identity else row.get("model_id_as_evaluated"),
        display, front.get("version"), model_id.rsplit("/", 1)[-1],
        # The card's lab before its name: a board's own "lab/Name" spelling.
        f"{model_id.split('/', 1)[0]}/{display}" if card_identity and display else None,
    ))))
    if card_identity:
        # The verifier's name matcher drops a letter outside ASCII ("Foo β" reads as
        # "foo"): such a name could find another model's row, so it is not offered.
        names = tuple(name for name in names if not _folds_outside_ascii(str(name)))
    source = SourceRef(source_id=board.source_id, snapshot_ref=board.snapshot_ref,
                       cited_regions=["rows"])
    return Claim(
        target=TargetRef(kind="evidence", id=str(row["id"])),
        subject=model_id,
        names=names,
        # The effort-word test reads the card's own names, never the board label.
        registered_names=_card_names(front, model_id),
        field=str(row["benchmark_id"]),
        label=board.value_field,
        # The value the snapshot checks: with interval, n or quality flags, all of them.
        value=evidence_verification_value(row),
        unit=row.get("unit"),
        conditions={"effort": row.get("effort"), "harness": row.get("harness"),
                    "date": row.get("evidence_date")},
        collector=collector or COLLECTOR,
        sources=(source,),
    )


def _verifier_skip_reason(
    model_id: str,
    front: Mapping[str, Any],
    row: Mapping[str, Any],
    board: BoardReading,
    regions: StoredRegions,
    observed_at: str,
    extractors: Sequence[Any],
    collector: VerificationActor | None = None,
    *,
    card_identity: bool = False,
) -> tuple[str | None, tuple[Diff, ...], str]:
    """The verifier's refusal, its diffs, and an outcome tag.

    ``unowned`` means the page was read and no row belonged to the claim.
    Skip classes read the diffs. The reason text is not a class.
    """
    result = verify_one(
        _claim(model_id, front, row, board, collector, card_identity=card_identity),
        regions,
        extractors,
        today=date.fromisoformat(observed_at),
    )
    diffs = tuple(result.diffs)
    if result.outcome == "verified":
        return None, (), ""
    if diffs:
        return "; ".join(
            f"verifier: {diff.field} expected {diff.expected!r} found {diff.found!r}"
            for diff in diffs
        ), diffs, ""
    reason = (result.reason or "").strip()
    if result.outcome == "skipped" and not reason:
        return "verifier: skipped", (), "unowned"
    if result.outcome == "skipped" and all(
        part.startswith(verify.UNOWNED_REASONS) for part in reason.split("; ")
    ):
        # The page was read and no row was this claim's: say which of the four ways.
        return f"verifier: {reason}", (), "unowned"
    return f"verifier: {result.reason or result.outcome}", (), ""


def _matching_new_row(board: BoardReading, front: Mapping[str, Any]) -> Mapping[str, Any] | None:
    aliases = {
        readers.normalise_name(str(value))
        for value in (
            front.get("display_name"), front.get("version"), front.get("model_id"),
            str(front.get("model_id") or "").rsplit("/", 1)[-1],
        )
        if value
    }
    if board.effort_basis is not None:
        # This board's names drop the "Claude" of Anthropic's ("Fable 5.1").
        aliases |= {re.sub(r"^claude ", "", alias) for alias in aliases}
    matches = []
    for row in board.rows:
        identity, _ = readers.split_model_cell(_subject(row))
        if identity in aliases:
            matches.append(row)
    if board.effort_basis is not None:
        # Same-name rows differ only by effort: the card's stored effort picks one.
        stored = _stored_efforts(front, board)
        if len(stored) > 1:
            return None
        if stored:
            matches = [row for row in matches if readers._effort(row) in stored]
    return matches[0] if len(matches) == 1 else None


def _stored_efforts(front: Mapping[str, Any], board: BoardReading) -> set[str]:
    """The efforts the card's own rows from this board's host (the previous version) state."""
    host = urllib.parse.urlparse(board.source_url).netloc
    efforts: set[str] = set()
    for row in (front.get("benchmarks") or {}).get("evidence") or []:
        if row.get("benchmark_id") != board.effort_basis \
                or urllib.parse.urlparse(str(row.get("source_url") or "")).netloc != host:
            continue
        name = str(row.get("model_id_as_evaluated") or "")
        effort = row.get("effort") or readers.structured_name_effort(
            name, _card_names(front))
        if effort:
            efforts.add(str(effort).casefold())
    return efforts


def _agent_configuration(board: BoardReading, row: Mapping[str, Any], effort: str | None) -> str:
    agent = row.get("agent")
    if not agent:
        return ""
    return (f"{urllib.parse.urlparse(board.source_url).netloc.removeprefix('www.')} leaderboard row read "
            f"{board.observed_at}: agent {agent}"
            + (f", reasoning effort {effort}" if effort else "") + ".")


def _evidence_template(
    root: Path, board: BoardReading, benchmark_id: str,
    fronts: Iterable[Mapping[str, Any]] | None = None,
) -> Mapping[str, Any] | None:
    """The unit and source kind a new row on ``benchmark_id`` copies from the cards.

    ``fronts`` is the catalogue's front matter, in path order, for a caller that
    already parsed it; None reads every card under ``root``.
    """
    if board.row_template is not None:
        return {**board.row_template, "source_url": board.source_url}
    allowed_urls = board.card_urls or frozenset({board.source_url})
    templates = []
    if fronts is None:
        fronts = (_front(path) for path in sorted((root / "models").glob("*/*.md")))
    for front in fronts:
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if row.get("benchmark_id") == benchmark_id \
                    and str(row.get("source_url") or "") in allowed_urls:
                templates.append(row)
    signatures = {
        (row.get("unit"), row.get("source_kind"))
        for row in templates
    }
    if len(signatures) != 1:
        return None
    return templates[0]


def _stored_score(raw: float, row: Mapping[str, Any]) -> float:
    """The score a card stores for this reading.

    An Arena dataset-root row uses ``round(value, 2)``, the same rule as a
    refresh. Every other row keeps the precision ``_value`` returned.
    """
    if _arena_reading_row(row):
        return round(float(raw), 2)
    return float(raw)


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


#: An added Arena dataset row's date is the board's ``leaderboard_publish_date``: the
#: vocabulary every other Arena dataset-root row on the cards uses (MODEL-511).
PUBLISHED_DATE_TYPE = "published"


def _added_date_type(board: BoardReading, row: Mapping[str, Any], source_url: str) -> str:
    """``published`` for an Arena dataset-root row the board dates; ``evaluated`` otherwise."""
    if _arena_dataset_root_url(source_url) and row.get("leaderboard_publish_date"):
        return PUBLISHED_DATE_TYPE
    return OBSERVATION_DATE_TYPE


def _arena_reading_fields(
    benchmark_id: str, matched: Mapping[str, Any], score: float,
) -> dict[str, Any]:
    """``configuration``, ``interval`` and ``n`` for an added Arena dataset-root row.

    The sentence quotes the reading in the form the weekly refresh retells on peer rows:
    the subset, the category, ``leaderboard_publish_date``, then ``Rating <score>
    [<lower>, <upper>], <n> votes, rank <rank>.`` A figure the dataset row does not
    state is left out of the sentence and the field, so the next refresh never meets a
    quote it cannot rewrite. An interval that does not contain the score is left out.
    """
    config, category = ARENA_BOARDS.get(benchmark_id, (None, None))
    if config is None:
        return {}
    interval, _reason = _matched_interval(matched, score)
    votes = _matched_votes(matched)
    rank = _matched_rank(matched)
    publish = _iso_day(matched.get("leaderboard_publish_date")) or None
    head = f"LMArena leaderboard dataset, subset {config}, category {category}"
    if publish:
        head += f", leaderboard_publish_date {publish}"
    reading = f"Rating {score:.2f}"
    if interval is not None:
        reading += f" [{interval[0]:.2f}, {interval[1]:.2f}]"
    if votes is not None:
        reading += f", {votes} votes"
    if rank is not None:
        reading += f", rank {rank}"
    fields: dict[str, Any] = {"configuration": f"{head}. {reading}."}
    if interval is not None:
        fields["interval"] = [interval[0], interval[1]]
    if votes is not None:
        fields["n"] = votes
    return fields


def _new_evidence(
    *, root: Path, model_id: str, front: Mapping[str, Any], board: BoardReading,
) -> tuple[list[dict[str, Any]], list[RowFailure]]:
    matched = _matching_new_row(board, front)
    if matched is None or matched.get(board.value_field) is None:
        return [], []
    return _rows_for_match(root=root, model_id=model_id, board=board, matched=matched)


def _rows_for_match(
    *, root: Path, model_id: str, board: BoardReading, matched: Mapping[str, Any],
    templates: dict[str, Mapping[str, Any] | None] | None = None,
    fronts: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[RowFailure]]:
    """The rows one matched board row adds to ``model_id``'s card, one per benchmark.

    ``templates`` caches ``_evidence_template`` per benchmark for a caller that
    builds many rows in one run; ``fronts`` is the parsed catalogue it reads.
    """
    rows: list[dict[str, Any]] = []
    failures: list[RowFailure] = []
    for benchmark_id in sorted(board.benchmark_ids):
        if templates is not None and benchmark_id in templates:
            template = templates[benchmark_id]
        else:
            template = _evidence_template(root, board, benchmark_id, fronts)
            if templates is not None:
                templates[benchmark_id] = template
        if template is None:
            failures.append(RowFailure(
                model_id, benchmark_id, board.source_url,
                "no unambiguous evidence metadata template for this registered board",
            ))
            continue
        source_url = template["source_url"]
        raw = _value(board, matched, str(template["unit"]))
        score = _stored_score(raw, {"benchmark_id": benchmark_id, "source_url": source_url})
        row = {
            "benchmark_id": benchmark_id,
            "model_id_as_evaluated": _subject(matched),
            "score": score,
            "unit": template["unit"],
            "source_url": source_url,
            "source_kind": template["source_kind"],
            "evidence_date": _evidence_date(board, matched),
            "date_type": _added_date_type(board, matched, str(source_url)),
            "observed_at": board.observed_at,
            "verified_at": board.observed_at,
            "benchmark_version": template.get("benchmark_version", "") if board.row_template else "",
            "configuration": "",
            # CC BY 4.0 asks for credit where the data is shown (MODEL-508).
            "limitations": credit_for(source_url) or "",
            "measured_by": measured_by(template),
            "effort": _name_effort(_subject(matched)) if board.effort_basis is None else None,
            "harness": template.get("harness") if board.row_template else None,
            "sources": [SourceRef(
                source_id=board.source_id,
                snapshot_ref=board.snapshot_ref,
                cited_regions=["rows"],
            ).model_dump(mode="json")],
        }
        if _arena_reading_row(row):
            # The reading the weekly refresh writes on peer rows (MODEL-511), with the
            # interval and vote count beside the score, where peer rows keep them.
            reading = _arena_reading_fields(benchmark_id, matched, float(score))
            row["configuration"] = reading.pop("configuration", "")
            row = {**{key: row[key] for key in ("benchmark_id", "model_id_as_evaluated",
                                                "score", "unit")},
                   **reading, **row}
        if board.effort_basis is not None:
            effort = readers._effort(matched)
            if effort not in verify.EFFORT_LEVELS:
                failures.append(RowFailure(
                    model_id, benchmark_id, board.source_url,
                    f"board row states no known reasoning effort ({effort!r})",
                ))
                continue
            row["effort"] = effort
            row["configuration"] = _agent_configuration(board, matched, row["effort"])
        row["id"] = evidence_id(model_id, row)
        rows.append(row)
    return rows, failures


def _append_evidence(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    from schema.benchmark_values import validate_card_rows

    validate_card_rows(path, rows)
    text = path.read_text(encoding="utf-8")
    parts = text.split("---", 2)
    # Append to the block list as text, so the rest of the card is untouched.
    front, blocks = parts[1], "".join(readers.new_row_block(dict(row)) for row in rows)
    head, empty = "\n  evidence:\n  - ", "\n  evidence: []\n"
    if head in front or empty in front:
        if head in front:
            start = front.index(head) + len(head)
            after = re.compile(r"^(?:  [a-z]|[a-z])", re.M).search(front, start)
            end = after.start() if after else len(front)
            front = front[:end] + blocks + front[end:]
        else:
            front = front.replace(empty, "\n  evidence:\n" + blocks, 1)
        path.write_text("---".join((parts[0], front, parts[2])), encoding="utf-8")
        return
    front = yaml.safe_load(parts[1]) or {}
    benchmarks = dict(front.get("benchmarks") or {})
    evidence = list(benchmarks.get("evidence") or [])
    evidence.extend(dict(row) for row in rows)
    benchmarks["evidence"] = evidence
    front["benchmarks"] = benchmarks
    path.write_text(
        "---\n" + yaml.dump(front, sort_keys=False, allow_unicode=True) + "---" + parts[2],
        encoding="utf-8",
    )


def _premier_cards(root: Path) -> dict[str, Path]:
    selected = {row["model_id"] for row in
                yaml.safe_load((root / "premier" / "slice-1.yaml").read_text())[
                    "models"
                ]}
    cards: dict[str, Path] = {}
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        if front.get("model_id") in selected:
            cards[str(front["model_id"])] = path
    missing = selected - cards.keys()
    if missing:
        raise ValueError(f"premier cards missing: {', '.join(sorted(missing))}")
    return cards


def _selected_cards(root: Path, model_ids: Iterable[str] | None) -> dict[str, Path]:
    """Load the premier set by default, or an explicit release-signal scope."""
    if model_ids is None:
        return _premier_cards(root)
    selected = set(model_ids)
    cards: dict[str, Path] = {}
    for path in sorted((root / "models").glob("*/*.md")):
        model_id = str(_front(path).get("model_id") or "")
        if model_id in selected:
            cards[model_id] = path
    missing = selected - cards.keys()
    if missing:
        raise ValueError(f"selected cards missing: {', '.join(sorted(missing))}")
    return cards


ARENA_REVISION_ENV = "MODELSPEC_ARENA_REVISION"
_SHA_IN_URL = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
_SHA_PATH = re.compile(r"/(?:resolve|tree|blob)/([0-9a-f]{7,40})(?![0-9a-f])")


def arena_revision_setting(explicit: bool | None = None) -> bool:
    """True when this run reads the dataset head.

    An explicit argument wins. Otherwise ``MODELSPEC_ARENA_REVISION`` is
    ``pinned`` (also the default when unset or empty) or ``latest``.
    """
    if explicit is not None:
        return explicit
    raw = os.environ.get(ARENA_REVISION_ENV)
    if raw is None or raw == "":
        return False
    if raw == "pinned":
        return False
    if raw == "latest":
        return True
    raise ValueError(
        f"{ARENA_REVISION_ENV} must be 'pinned' or 'latest', got {raw!r}"
    )


def _cited_shas(url: str) -> list[str]:
    """Commit SHAs a registry URL names.

    A 40-character hex string counts anywhere in the URL. A hex path segment
    of 7 to 40 characters counts after ``/resolve/``, ``/tree/``, or
    ``/blob/``. ``resolve/main`` and a URL with no revision name none.
    """
    lowered = str(url).lower()
    found: list[str] = []
    for sha in (*_SHA_IN_URL.findall(lowered), *_SHA_PATH.findall(lowered)):
        if sha not in found:
            found.append(sha)
    return found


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


def choose_arena_revision(latest: bool) -> readers.ArenaRevision:
    """The pinned Arena revision, unless ``latest`` asks the dataset API.

    A failed lookup keeps the pin. The returned fallback text is the report line.
    """
    if not latest:
        return readers.ArenaRevision(sha=readers.ARENA_REVISION)
    chosen = readers.resolve_arena_revision(_fetch)
    if not readers.valid_arena_revision(chosen.sha):
        return readers.ArenaRevision(
            sha=readers.ARENA_REVISION,
            fallback=chosen.fallback or "resolved sha failed validation",
        )
    return chosen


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


# --- first-row filing (MODEL-478, docs/design/first-row-filing.md) -----------------------------

#: First rows one weekly run writes. Later candidates are reported, not written.
#: 50 since the orchestrator's MODEL-478 decision (the design said 25).
FIRST_ROWS_PER_RUN = 50
#: The order the cap reads candidates in, most significant first: ``premier`` (cards on
#: ``premier/slice-1.yaml`` first), ``release_date`` (the card's, newest first; a card
#: with none comes last), ``board`` (benchmark id). The model id breaks any tie.
FIRST_ROW_ORDER: tuple[str, ...] = ("premier", "release_date", "board")
#: The label a pull request that adds a first row carries. A first row is a new fact,
#: not a score-only change: a person reviews and merges it.
FIRST_ROW_LABEL = "first-row"
FIRST_ROW_MERGE_CLASS = "human-review"
SCORE_ONLY_MERGE_CLASS = "score-only"
#: The boards whose first rows this filer writes. Arena (CC BY 4.0) first; another
#: board joins only after its reuse terms are checked.
FIRST_ROW_BOARD_PREFIXES: tuple[str, ...] = ("arena:",)
#: Classes of ``registry/source-terms.json`` whose host may receive a first row.
FIRST_ROW_HOST_CLASSES = frozenset({"permits", "restricts"})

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


def _folds_outside_ascii(name: str) -> bool:
    """True when the name, after NFKC normalisation, has a combining mark or a letter
    or digit outside ASCII, which the verifier's name matcher (``normalise_name``)
    would drop. A decomposed "Foó" (``o`` and U+0301) composes to "ó" and is caught,
    and so is a combining mark with no composed form."""
    text = unicodedata.normalize("NFKC", name or "")
    return any(
        unicodedata.combining(char) or (not char.isascii() and char.isalnum())
        for char in text
    )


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


def run(*, observed_at: str, dry_run: bool, root: Path = ROOT,
        source_cache: Path | None = None,
        model_ids: Iterable[str] | None = None,
        add_missing: bool = False,
        release_held_boards: bool = False,
        arena_latest: bool | None = None,
        first_rows: bool = False,
        collector: VerificationActor | None = None) -> RefreshReport:
    """Refresh the boards; with ``first_rows``, also file first rows (MODEL-478).

    ``collector`` is the actor the run's claims and verification log lines name. The
    weekly refresh leaves it None and logs ``COLLECTOR``. A run that adds rows
    (``add_missing`` or ``first_rows``) must name its own actor: with none it stops
    before any request. ``first_rows`` files only on the weekly path (no ``model_ids``).
    """
    if (add_missing or first_rows) and collector is None:
        raise ValueError(
            "a run that adds evidence rows (add_missing or first_rows) must name its "
            "collector; none was given"
        )
    if first_rows and model_ids is not None:
        raise ValueError("first rows are filed by the weekly path only, not for model_ids")
    terms = load_terms(root)
    if not terms:
        # Never fall back to treating every host as retaining (S7): stop before any request.
        raise ValueError(
            f"the source-terms register {root / 'registry' / 'source-terms.json'} is "
            "absent or empty; the refresh will not read a board without it"
        )
    date.fromisoformat(observed_at)
    latest = arena_revision_setting(arena_latest)
    chosen = choose_arena_revision(latest)
    premier = _selected_cards(root, model_ids)
    extras: dict[str, Path] = {}
    # Latest mode, and only the weekly path (no explicit model_ids), refreshes
    # every catalogue card on a real Arena board. Pinned mode and an explicit
    # selection stay on the selected cards. A resolver fallback does not expand.
    if model_ids is None and latest and chosen.fallback is None:
        extras = _cards_on_benchmarks(root, set(ARENA_BOARDS), set(premier))
    cards = {**premier, **extras}
    card_groups = [premier, extras] if extras else [premier]
    fronts = {model: _front(path) for model, path in cards.items()}
    tau_urls = {
        str(row["source_url"])
        for front in fronts.values()
        for row in (front.get("benchmarks") or {}).get("evidence") or []
        if row.get("benchmark_id") == "tau3_banking" and row.get("source_url")
    }
    store = TermsStore(source_cache, terms)
    # Latest mode writes Arena rows only when the head resolved and every
    # config was read there. A resolver failure, or any failed head fetch,
    # writes none. The pin stays per config.
    complete = (
        latest and chosen.fallback is None and chosen.sha != readers.ARENA_REVISION
    )
    boards, board_failures = collect_readings(
        observed_at, store, tau_urls, chosen.sha, arena_complete=complete,
        skip_arena=latest and chosen.fallback is not None,
        terms=terms,
    )
    failures = list(board_failures)
    if chosen.fallback:
        failures.insert(0, RowFailure(
            "*", "arena", readers.ARENA_DATASET_API,
            f"resolver fallback: {chosen.fallback}",
        ))
    config_fallback = next(
        (row.reason for row in failures if row.reason.startswith("config fallback:")),
        None,
    )
    effective = chosen.sha
    report_fallback = chosen.fallback or config_fallback
    report = RefreshReport(
        failures=failures,
        arena_revision=effective,
        arena_revision_fallback=report_fallback,
        arena_revision_latest=latest and report_fallback is None,
    )
    registered = load_sources(root / "registry" / "sources.yaml")
    conflict = registry_revision_conflict(registered, boards, effective)
    if conflict:
        report.failures.append(RowFailure(
            "*",
            "arena",
            readers.ARENA_DATASET_API,
            "the registry cites a different revision: " + ", ".join(conflict),
        ))
        boards = [board for board in boards if not board.key.startswith("arena:")]
    queue = Queue(root / "verification")
    regions = StoredRegions(store, registered, cache_documents=True)
    extractors = deterministic_extractors()
    filed_at = datetime.combine(date.fromisoformat(observed_at), datetime.min.time(), UTC)
    pending_updates: dict[Path, list[tuple[tuple[object, ...], dict[str, Any]]]] = {}
    pending_additions: dict[Path, list[dict[str, Any]]] = {}
    claims: list[Claim] = []

    unregistered: set[str] = set()
    for group in card_groups:
        # Catalogue expansion exists so Arena boards move. The Arena scheduler
        # owns those boards. A non-premier card keeps every other row as stored.
        expanded = bool(extras) and group is extras
        for board in boards:
            if board.key.startswith("arena:") or expanded:
                continue
            summary = report.board(board.key)
            if board.source_id not in registered:
                if board.key not in unregistered:
                    unregistered.add(board.key)
                    failure = RowFailure(
                        "*", ",".join(sorted(board.benchmark_ids)), board.source_url,
                        f"source is not registered: {board.source_id}",
                    )
                    report.failures.append(failure)
                    summary["failures"].append(failure.reason)
                continue
            models_read: set[str] = set()
            reconfirmed_models: set[str] = set()
            # Every card row this run plans for the board, decided before any row is
            # marked: the completeness of the read does not depend on processing order.
            tracked = [
                (model_id, row)
                for model_id in group
                for row in (fronts[model_id].get("benchmarks") or {}).get("evidence") or []
                if _row_is_tracked(board, row)
            ]
            for model_id, path in group.items():
                rows = (fronts[model_id].get("benchmarks") or {}).get("evidence") or []
                relevant = [row for row in rows if _row_is_tracked(board, row)]
                if not relevant:
                    if add_missing and (release_held_boards
                                        or board.key not in FIRST_ROW_BOARDS_HELD):
                        additions, failures = _new_evidence(
                            root=root, model_id=model_id, front=fronts[model_id], board=board,
                        )
                        report.failures.extend(failures)
                        summary["failures"].extend(failure.reason for failure in failures)
                        _count_refused(summary, failures)
                        if additions and board.cite_only:
                            report.held_for_review.extend(
                                RowFailure(model_id, str(row["benchmark_id"]), board.source_url,
                                           "new row on a cite-only board, held for review")
                                for row in additions)
                        elif additions:
                            models_read.add(model_id)
                            pending_additions.setdefault(path, []).extend(additions)
                            claims.extend(
                                _claim(model_id, fronts[model_id], row, board, collector)
                                for row in additions
                            )
                            report.added += len(additions)
                    continue
                for row in relevant:
                    if _match(board, row) is not None:
                        models_read.add(model_id)
                kept: list[Mapping[str, Any]] = []
                observations, failures, marks = _plan_observations(
                    model_id, path.relative_to(root).as_posix(), relevant, board,
                    revision=effective, tracked=tracked, front=fronts[model_id],
                    ruled_kept=kept,
                )
                report.ruled_kept.extend((model_id, evidence_key(dict(row))) for row in kept)
                report.failures.extend(failures)
                summary["failures"].extend(failure.reason for failure in failures)
                _count_refused(summary, failures)
                report.not_published.extend(marks)
                for mark in marks:
                    if mark.kind != "newly_marked":
                        continue
                    old = _unruled_row(relevant, mark.benchmark, mark.model, mark.score)
                    updated = dict(old)
                    updated["not_published_since"] = mark.day
                    pending_updates.setdefault(path, []).append((evidence_key(old), updated))
                for observation in observations:
                    old = _unruled_row(relevant, observation.benchmark, observation.model,
                                       observation.old_value)
                    if board.cite_only and observation.changed:
                        # A cited row is never overwritten: a different value is an alert.
                        failure = RowFailure(
                            model_id, observation.benchmark, board.source_url,
                            "mismatch: the cite-only board shows a different value; "
                            "the row is not overwritten",
                        )
                        report.failures.append(failure)
                        report.quarantined.append(failure)
                        summary["failures"].append(failure.reason)
                        continue
                    new, reason = _copy_matched_reading(old, observation, observed_at=observed_at)
                    if new is None:
                        failure = RowFailure(
                            model_id, observation.benchmark, board.source_url,
                            reason or "reading was not rewritten",
                        )
                        report.failures.append(failure)
                        summary["failures"].append(failure.reason)
                        _count_refused(summary, [failure])
                        continue
                    new["evidence_date"] = observation.evidence_date
                    new["observed_at"] = observed_at
                    new["verified_at"] = observed_at
                    new = align_observation_dating(new)
                    new["sources"] = [SourceRef(
                        source_id=board.source_id,
                        snapshot_ref=board.snapshot_ref,
                        cited_regions=["rows"],
                        retrieved_at=(filed_at if board.cite_only else None),
                    ).model_dump(mode="json")]
                    new["id"] = evidence_id(model_id, new)
                    pending_updates.setdefault(path, []).append((evidence_key(old), new))
                    if not board.cite_only:  # a cited row has no page copy to verify against
                        claims.append(_claim(model_id, fronts[model_id], new, board, collector))
                    if observation.changed:
                        report.changes.append(observation.score_change())
                    else:
                        report.reconfirmed.append(observation)
                        reconfirmed_models.add(model_id)
            summary["models_reconfirmed"] += len(reconfirmed_models)
            summary["models_read"] += len(models_read)
            summary["values_changed"] = sum(
                1 for change in report.changes
                if change.source == board.source_url
                and change.benchmark in board.benchmark_ids
            )

    _refresh_arena_boards(
        root=root,
        report=report,
        boards=boards,
        premier=premier,
        extras=extras,
        fronts=fronts,
        registered=registered,
        regions=regions,
        extractors=extractors,
        observed_at=observed_at,
        revision=effective,
        gate=chosen.fallback is None and not conflict,
        add_missing=add_missing,
        pending_updates=pending_updates,
        pending_additions=pending_additions,
        claims=claims,
        collector=collector,
    )
    if first_rows and _unwritten_arena_reason(report) is None:
        assert collector is not None  # checked on entry
        for path, model_id, row, board in plan_first_rows(
            root=root, report=report, boards=boards, terms=terms, regions=regions,
            extractors=extractors, observed_at=observed_at, collector=collector,
            pending_additions=pending_additions,
        ):
            pending_additions.setdefault(path, []).append(row)
            claims.append(_claim(model_id, _front(path), row, board, collector,
                                 card_identity=True))
            report.added += 1
    elif first_rows:
        report.first_rows_considered = True

    model_of = {path: model for model, path in cards.items()}
    refreshed = {
        (model_of[card], key)
        for card, updates in pending_updates.items() for key, _new in updates
    }
    # A ruled row the board still shows at its value was read this run; it is not stale.
    refreshed.update(report.ruled_kept)
    # Only the premier (lineup) cards: the extras group is the Arena catalogue expansion and
    # the freshness layer's lineup check does not cover it.
    report.left_stale = left_stale_rows(
        {model: fronts[model] for model in premier}, refreshed, registered,
        observed_at=observed_at)

    if dry_run or (not pending_updates and not pending_additions):
        return _attach_arena_publish_census(report, root, boards)

    for path, additions in pending_additions.items():
        _append_evidence(path, additions)
    for path, updates in pending_updates.items():
        _rewrite_card(path, updates)
    # Verify only this refresh's claims. The repository queue can contain unrelated
    # collection work; processing it here would make a score refresh mutate another
    # ticket's files. The real queue receives the same collected/checked events after
    # the isolated run, while the canonical verification log is written directly.
    with tempfile.TemporaryDirectory(prefix="modelspec-refresh-verify-") as temporary:
        isolated = Queue(Path(temporary) / "verification")
        for claim in claims:
            isolated.file(claim, at=filed_at)
        verification = verify_claims(
            isolated,
            VerificationLog(root / "verification"),
            StoredRegions(store, registered),
            deterministic_extractors(),
            today=date.fromisoformat(observed_at),
        )
    for claim in claims:
        queue.file(claim, at=filed_at)
    for result in verification.results:
        queue.checked(result, at=filed_at)
    changed_ids = {claim.target.id for claim in claims}
    claims_by_id = {claim.target.id: claim for claim in claims}
    for result in verification.results:
        if result.target.id not in changed_ids or result.outcome == "verified":
            continue
        claim = claims_by_id[result.target.id]
        failure = RowFailure(
            claim.subject,
            claim.field,
            str(registered[claim.sources[0].source_id].url),
            result.reason or result.outcome,
        )
        report.quarantined.append(failure)
    return _attach_arena_publish_census(report, root, boards)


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


_ALLOWED_EVIDENCE_FIELDS = frozenset({
    "score", "observed_at", "verified_at", "evidence_date", "id", "sources", "verification",
})


def _files(root: Path) -> dict[str, Path]:
    return {path.relative_to(root).as_posix(): path for path in root.rglob("*") if path.is_file()}


def _front(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---", 2)[1])


def _body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---", 2)[2]


_REFRESH_SIGNATURE = frozenset({
    "score", "observed_at", "verified_at", "evidence_date", "id", "sources",
})


def _reading_refreshed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """True when this run rewrote the score-bearing reading."""
    return any(before.get(key) != after.get(key) for key in _REFRESH_SIGNATURE)


def _arena_dataset_root_url(url: object) -> bool:
    return str(url or "").rstrip("/") == ARENA_DATASET_ROOT


def _arena_reading_row(row: Mapping[str, Any]) -> bool:
    return (
        str(row.get("benchmark_id") or "").startswith("arena_")
        and _arena_dataset_root_url(row.get("source_url"))
    )


# A date glued to a letter, digit, hyphen, slash or underscore is part of a
# longer token. So is a dot that continues one (file.2024-08-06, 2024-08-06.txt).
# A sentence period does not: "noted 2026-08-01." is still a date.
_MASK_DATE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(\d{4}-\d{2}-\d{2})"
    r"(?![A-Za-z0-9_/-])"
    r"(?!\.[A-Za-z0-9_./-])"
)
_BACKTICK_SPAN = re.compile(r"`[^`\n]*`")
_URL_SPAN = re.compile(r"https?://[^\s<>)\]]+")
_MASK_HEX = re.compile(r"(?i)\b[0-9a-f]{7,40}\b")
_MASK_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _skipped_date_spans(text: str) -> list[tuple[int, int]]:
    spans = [match.span() for match in _BACKTICK_SPAN.finditer(text)]
    spans.extend(match.span() for match in _URL_SPAN.finditer(text))
    return spans


def _standalone_date_matches(text: str) -> list[re.Match[str]]:
    """ISO dates that are not part of an id, a path, backticks, or a URL."""
    skipped = _skipped_date_spans(text)
    return [
        match for match in _MASK_DATE.finditer(text)
        if not any(left <= match.start() and match.end() <= right for left, right in skipped)
    ]


def _standalone_date_strings(text: str) -> list[str]:
    return [match.group(1) for match in _standalone_date_matches(text)]


def _mask_standalone_dates(text: str, replacement: str) -> str:
    for match in reversed(_standalone_date_matches(text)):
        text = text[:match.start()] + replacement + text[match.end():]
    return text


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


def _card_names(front: Mapping[str, Any], model_id: str | None = None) -> tuple[str, ...]:
    """The card's own names: display name, version and model ID stem."""
    model_id = model_id or str(front.get("model_id") or "")
    return tuple(dict.fromkeys(filter(None, (
        front.get("display_name"), front.get("version"),
        model_id.rsplit("/", 1)[-1] if model_id else None,
    ))))


def _effort_word_is_card_name(name: str, model_id: str, front: Mapping[str, Any] | None) -> bool:
    """True when the effort word ending ``name`` is part of the card's name (MODEL-568).

    The test is the verifier's (``verify.effort_word_is_name``) over the card's
    own names, never the label being read, so the writer and the verifier agree.
    With no front matter nothing is decided here and the old reading stands.
    """
    if front is None:
        return False
    return verify.effort_word_is_name(name, _card_names(front, model_id))


def _verifier_named_effort(model_id_as_evaluated: object) -> str | None:
    """The canonical effort ``split_model_cell`` reads on this model id."""
    text = str(model_id_as_evaluated or "")
    found = structured_name_effort(text)
    if found is not None:
        return split_model_cell(f"({found})")[1]
    return split_model_cell(text)[1]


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


class RedirectedRead(ValueError):
    """A board read ended on another address than the one it asked for (MODEL-493)."""

    def __init__(self, requested: str, final: str) -> None:
        super().__init__(f"redirected: declared {requested}, final {final}")
        self.requested = requested
        self.final = final


class BoardVersionMismatch(ValueError):
    """The board's own name is not the version the declaration expects (MODEL-493-F)."""

    def __init__(self, expected: str, found: str) -> None:
        super().__init__(f"board_version: expected {expected}, found {found}")
        self.expected = expected
        self.found = found


def _is_hf_cdn_host(final: str) -> bool:
    parts = urllib.parse.urlsplit(final)
    host = parts.hostname or ""
    return parts.scheme == "https" and (host == "hf.co" or host.endswith(".hf.co"))


_ARENA_PINNED = re.compile(
    r"^https://huggingface\.co/datasets/lmarena-ai/leaderboard-dataset/resolve/[0-9a-f]{40}/"
)


def accept_arena_cdn(requested: str, final: str) -> bool:
    """Declared exception 1. A commit-pinned Arena file on huggingface.co is
    served from a Hugging Face CDN host (``*.hf.co``, https only). That redirect
    resolves the file at the pinned commit; it does not change the board. An
    unpinned address names a moving branch, so it gets no exception."""
    return _ARENA_PINNED.match(requested) is not None and _is_hf_cdn_host(final)


#: Where the declared Scale SWE-bench Pro address ends (MODEL-493-B: the same
#: board, compared 2026-11-14).
SCALE_PRO_FINAL = "https://labs.scale.com/leaderboard/swe_bench_pro"


def accept_scale_pro_final(requested: str, final: str) -> bool:
    """Declared exception 2. Exactly one expected final address for one request."""
    return requested == readers.SCALE_URL and final == SCALE_PRO_FINAL


def _reason(exc: BaseException) -> str:
    """The failure text for a board read: a redirect is its own class."""
    if isinstance(exc, (RedirectedRead, BoardVersionMismatch)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _fetch_arena(url: str) -> bytes:
    """The one read that declares the Arena exception."""
    return _fetch(url, accept_final=accept_arena_cdn)


def _fetch_scale_pro(url: str) -> bytes:
    """The one read that declares the Scale SWE-bench Pro exception."""
    return _fetch(url, accept_final=accept_scale_pro_final)


def load_terms(root: Path) -> dict[str, str]:
    """The source-terms register: under ``$MODELSPEC_DATA_DIR`` first, else under ``root``.

    The private writer workflows keep the data checkout there; the register is private
    data, tracked in the data repository. ``{}`` when neither holds one.
    """
    data = os.environ.get("MODELSPEC_DATA_DIR", "").strip()
    for base in ([Path(data)] if data else []) + [root]:
        terms = _load_register(base)
        if terms:
            return terms
    return {}


class TermsStore(CopyStore):
    """A copy store that keeps nothing from a host the terms register holds back (S7).

    A page from a ``cite-only`` or ``forbids`` host is fingerprinted and dropped: ``put``
    returns the sha256 ref and writes no file, whatever the engine's public cite-only
    list says. Other hosts go to the store as before.
    """

    def __init__(self, root: Path | str | None, terms: Mapping[str, str]) -> None:
        super().__init__(root)
        self.terms = dict(terms)

    def is_cite_only(self, url: str) -> bool:
        from scripts.evidence_reread import host_class

        return host_class(url, self.terms) in ("cite-only", "forbids")

    def put(self, body: bytes, *, source_url: str, retrieved_at: datetime | None = None,
            resolved_urls: Iterable[str] = (), **kwargs: Any) -> str:
        if self.is_cite_only(source_url):
            # The citation record and the hash, never the bytes: the same call
            # ``CopyStore.put`` makes for a cite-only origin.
            source_url = require_source_url(source_url)
            ref = fingerprint_bytes(body)
            self.record_citation(ref, source_url=source_url, retrieved_at=retrieved_at,
                                 resolved_urls=tuple(resolved_urls))
            return ref
        return super().put(body, source_url=source_url, retrieved_at=retrieved_at,
                           resolved_urls=resolved_urls, **kwargs)


def read_in_memory(url: str, terms: Mapping[str, str], *, request: Callable | None = None) -> bytes:
    """Read a cite-only board in memory: one request, redirects off, nothing written.

    A redirect is not followed and its target is never requested; the board waits for
    the next run. Nothing from the page is kept: the caller holds the bytes in memory
    and records only their sha256.
    """
    from scripts import evidence_reread

    if not terms:
        raise ValueError("the source-terms register is absent or empty; a cite-only read needs it")
    if evidence_reread.host_class(url, dict(terms)) == "unclassed":
        raise ValueError(f"cite-only read deferred: {evidence_reread.host_of(url) or '?'} "
                         "is not in the terms register")
    try:
        status, location, body = (request or evidence_reread.request_once)(url)
    except Exception as exc:  # a network failure is not evidence that the page is gone
        raise ValueError(f"cite-only read deferred ({type(exc).__name__})") from exc
    if 300 <= status < 400:
        raise ValueError(f"cite-only read deferred (redirect to {location or '?'}; not followed)")
    if status != 200:
        raise ValueError(f"cite-only read deferred (HTTP {status})")
    if len(body) > evidence_reread.MAX_BODY_BYTES:
        raise ValueError("cite-only read deferred (body over the size limit)")
    return body


def _held_back(url: str, terms: Mapping[str, str]) -> bool:
    """True for a host the terms register marks ``cite-only`` or ``forbids``."""
    from scripts.evidence_reread import host_class

    return host_class(url, dict(terms)) in ("cite-only", "forbids")


def _fetch_board(url: str, terms: Mapping[str, str], *, scale_pro: bool = False) -> bytes:
    """Read a board: in memory for a held-back host (S7), through ``_fetch`` otherwise.

    ``_fetch`` goes through ``open_retained_source``, which refuses every such host, so a
    held-back board never reaches it. Scale Pro's one declared redirect is read at its
    declared final address directly, still with redirects off.
    """
    if not _held_back(url, terms):
        return _fetch_scale_pro(url) if scale_pro else _fetch(url)
    return read_in_memory(SCALE_PRO_FINAL if scale_pro and url == readers.SCALE_URL else url, terms)


def _fetch(url: str, *, accept_final: Callable[[str, str], bool] | None = None) -> bytes:
    """Read a live board. The read must end on the address it asked for.

    ``accept_final(requested, final)`` is the only way to declare another final
    address; there are two, ``accept_arena_cdn`` and ``accept_scale_pro_final``.
    A cite-only address or hop is refused first, by ``open_retained_source``.
    """
    from decision.retention import open_retained_source

    require_allowed_source(url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with open_retained_source(request, timeout=180) as response:
        final = response.geturl()
        if final != url and not (accept_final is not None and accept_final(url, final)):
            raise RedirectedRead(url, final)
        return response.read()


#: Boards whose projector puts the value key on every listed row and an explicit
#: None where the source lists the model with no measured value. Only these may
#: mark a row ``not_published_since``. MathArena's projector emits None for an
#: empty cell and for a cell the site estimated (``data-predicted``), so the
#: key means "listed without a measured value", not only "blank".
UNPUBLISHED_CELL_BOARDS = frozenset({
    "matharena", "matharena:brokenarxiv", "matharena:arxivmath",
})


def _reading_from_projection(
    *, key: str, source_id: str, benchmarks: Iterable[str], source_url: str,
    projected: bytes, observed_at: str, value_field: str, store: CopyStore,
    fraction: bool = False, card_urls: Iterable[str] = (),
    row_template: Mapping[str, str] | None = None,
    effort_basis: str | None = None,
    page_ref: str | None = None, cite_only: bool = False, raw_ref: str | None = None,
) -> BoardReading:
    payload = json.loads(projected)
    if not cite_only and getattr(store, "is_cite_only", lambda _url: False)(source_url):
        # The board's host is held back by the terms: cite it, keep no copy (S7). The
        # snapshot ref is the sha256 of the page bytes, as for a generic cite-only read.
        if raw_ref is None:
            raise ValueError(f"{key}: a held-back board needs the page's own hash")
        cite_only, page_ref = True, raw_ref
    declared = key in UNPUBLISHED_CELL_BOARDS
    # ``document`` drops a None, so a declared projector's empty cell arrives with
    # no value key. The board declares that a named row without one is listed with
    # no measured value, and the key is put back here, where the declaration is.
    rows = tuple(
        {**(
            {value_field: None} if declared and value_field not in row and _subject(row) else {}
        ), **row, "observed_at": observed_at}
        for row in payload["rows"]
    )
    return BoardReading(
        key, source_id, frozenset(benchmarks), source_url, observed_at, rows,
        value_field, fraction,
        page_ref if cite_only else store.put(projected, source_url=source_url),
        frozenset(card_urls), row_template, effort_basis, key in UNPUBLISHED_CELL_BOARDS,
        cite_only,
    )


#: The Terminal-Bench board the declaration reads: the page's own name and title
#: (MODEL-493-F). A page that changes version at this address fails the board.
#: Boards whose first row for a card is held: an ``add_missing`` run (a release signal for
#: a new model) files nothing on them unless the caller passes ``release_held_boards=True``.
#: Held boards: none since 2026-11-17, MODEL-493; add a board here to hold its first rows
#: until the owner is told.
FIRST_ROW_BOARDS_HELD: frozenset[str] = frozenset()
TBENCH_URL = "https://www.tbench.ai/"
TBENCH_NAME = "4-1-0"
TBENCH_TITLE = "Terminal-Bench 4.1"
#: What a refreshed Terminal-Bench 4.0 board row stored: percent, the benchmark's own
#: board, the version, and the unregistered agent harness. Effort and agent come from the row.
TBENCH_ROW = {"unit": "percent", "source_kind": "benchmark_author",
              "benchmark_version": TBENCH_TITLE, "harness": "unregistered"}


def _check_tbench_board(payload: str, expected_name: str, expected_title: str
                        ) -> tuple[int, int, Mapping[str, Any]]:
    """The binding rule: the page holds exactly one ``"leaderboard"`` object, it
    carries the expected name (and title when it has one), and the projected rows
    are the single ``"rows"`` list that is a direct key of the same enclosing
    object as that leaderboard (on the real page, ``state.data`` holds both).

    Returns the enclosing object's span and value; raises ``BoardVersionMismatch``
    for no leaderboard, several, a wrong name or title, or no enclosing object.
    """
    expected = f"name {expected_name} (title {expected_title})"
    decoder = json.JSONDecoder()
    found: list[tuple[Mapping[str, Any], int, int, int]] = []
    position = 0
    while True:
        try:
            key = payload.index('"leaderboard":', position)
        except ValueError:
            break
        start = key + len('"leaderboard":')
        value, end = decoder.raw_decode(payload, start)
        if isinstance(value, Mapping):
            found.append((value, key, start, end))
        position = start
    if len(found) != 1:
        raise BoardVersionMismatch(
            expected, f"{len(found)} leaderboard objects" if found else "no leaderboard object")
    board, key, _, end = found[0]
    if board.get("name") != expected_name or board.get("title", expected_title) != expected_title:
        raise BoardVersionMismatch(
            expected, f"name {board.get('name')!r} (title {board.get('title')!r})")
    open_at = payload.rfind("{", 0, key + 1)
    while open_at >= 0:
        try:
            parent, parent_end = decoder.raw_decode(payload, open_at)
        except ValueError:
            parent = None
        if isinstance(parent, Mapping) and parent_end >= end and parent.get("leaderboard") == board:
            return open_at, parent_end, parent
        open_at = payload.rfind("{", 0, open_at)
    raise BoardVersionMismatch(expected, "no object enclosing the leaderboard")


def _project_tbench(html: str, *, url: str, page_ref: str, observed_at: str,
                    expected_name: str = TBENCH_NAME,
                    expected_title: str = TBENCH_TITLE) -> bytes:
    payload = readers._rsc_payload(html)
    parent_start, parent_end, parent = _check_tbench_board(payload, expected_name, expected_title)
    lists: list[list[dict[str, Any]]] = []
    position = 0
    while True:
        try:
            start = payload.index('"rows":', position) + len('"rows":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if (isinstance(value, list) and value and isinstance(value[0], Mapping)
                and {"metadata", "metrics"} <= set(value[0])):
            if not (parent_start <= start < parent_end and parent.get("rows") == value):
                raise BoardVersionMismatch(
                    f"rows in the object that holds the board named {expected_name}",
                    "rows elsewhere")
            lists.append(value)
        position = start + 1
    if len(lists) != 1:
        raise BoardVersionMismatch(
            f"one row list beside the board named {expected_name}", f"{len(lists)} row lists")
    # Rows belong to the identity by id too: when the identity has an ``id``, every
    # row must carry a ``leaderboard_id`` equal to it. A row with none is a mismatch
    # (all rows on the live page carry it).
    board_id = parent["leaderboard"].get("id")
    if board_id is not None:
        for entry in lists[0]:
            if entry.get("leaderboard_id") != board_id:
                raise BoardVersionMismatch(
                    f"every row with leaderboard_id {board_id!r}",
                    f"a row with leaderboard_id {entry.get('leaderboard_id')!r}")
    rows = []
    for entry in lists[0]:
        metadata, metrics = entry["metadata"], entry["metrics"]
        rows.append({
            "model": (metadata["model_display"]["label"]
                      if isinstance(metadata.get("model_display"), Mapping)
                      else metadata["model_display"]),
            "reasoning_effort": metadata.get("reasoning_effort"),
            "agent": ((metadata.get("agent_display") or {}).get("label")
                      if isinstance(metadata.get("agent_display"), Mapping)
                      else metadata.get("agent_display")),
            "accuracy": metrics["accuracy"],
            "date": metadata.get("date"),
        })
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="dehydrated leaderboard query: metadata and metrics")


def _project_frontiercode(body: bytes, *, url: str, page_ref: str,
                          observed_at: str) -> bytes:
    board = json.loads(body)["v1_1"]
    rows = []
    for model, efforts in board["data"].items():
        for effort, datasets in efforts.items():
            result = datasets.get("main")
            if not result:
                continue
            rows.append({
                "model": model,
                "reasoning_effort": None if effort == "none" else effort,
                "score": f"{result['new_score'] * 100}%",
                "pass_rate": f"{result['correct'] * 100}%",
                "agent": board.get("harness", {}).get(model),
            })
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="v1_1.data.<model>.<effort>.main from the board JSON")


def _project_osworld(body: bytes, *, url: str, page_ref: str,
                     observed_at: str) -> bytes:
    payload = json.loads(body)
    rows = [{
        "model": row["model"],
        "reasoning_effort": row.get("reasoning"),
        "version": row.get("releaseVersion"),
        "binary_reward": f"{row['binaryAccuracy']}%",
        "partial_reward": f"{row['partialScore']}%",
    } for row in payload["results"] if row.get("official")]
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="official results from official-results.json")


def _project_scale_hle(html: str, *, url: str, page_ref: str,
                       observed_at: str) -> bytes:
    payload = readers._rsc_payload(html)
    rows: list[dict[str, Any]] | None = None
    position = 0
    while True:
        try:
            start = payload.index('"entries":', position) + len('"entries":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if isinstance(value, list) and value and {"model", "score"} <= set(value[0]):
            rows = value
            break
        position = start + 1
    if rows is None:
        raise ValueError("Scale HLE: entries not found in React payload")
    projected = [{"model": row["model"].strip(), "accuracy": row["score"]} for row in rows]
    return readers.document(projected, url=url, page_ref=page_ref, read_date=observed_at,
                            note="entries from the page's React payload; score as accuracy")


#: MathArena's research-maths boards, the Overall table of each (MODEL-233). The
#: site marks its final-answer and proof competitions deprecated; these still run.
MATHARENA_BOARDS = {
    "brokenarxiv": ("model-233-matharena-brokenarxiv",
                    "https://matharena.ai/competition_tables/overall--brokenarxiv"),
    "arxivmath": ("model-233-matharena-arxivmath",
                  "https://matharena.ai/competition_tables/overall--arxivmath"),
}
#: AIME 2025 uses ``project_matharena``. That projector's row has no date column.
MATHARENA_AIME_2025_URL = "https://matharena.ai/competition_tables/aime--aime_2025"
HLE_URL = "https://labs.scale.com/leaderboard/humanitys_last_exam"
DEEPSWE_CARD_URL = "https://deepswe.datacurve.ai/"
#: Card source URLs whose refresher projector puts none of ``_SOURCE_DATE_KEYS``
#: on a row. ``source_publishes_row_date`` is membership in this set. A blank
#: date that ``document`` drops does not move the URL into this set: an empty
#: Epoch ``Started at`` stays a dated projector. Read from each
#: projector's row dict: ``project_metr``, ``project_mteb``,
#: ``project_matharena``, ``project_cursorbench``, ``project_deepswe``,
#: ``project_vending``, ``project_frontiercode`` and ``_project_frontiercode``,
#: ``project_osworld`` and ``_project_osworld``, ``_project_scale_hle``.
#: Arena, Epoch, Terminal-Bench, Scale SWE-bench Pro, Finance Benchmark,
#: SWE-bench and tau-bench each emit ``date`` or ``leaderboard_publish_date``.
_OBSERVATION_SOURCE_URLS = frozenset({
    readers.METR_URL,
    *(board[1] for board in MTEB_BOARDS),
    readers.MATHARENA_URL,
    MATHARENA_AIME_2025_URL,
    *(url for _, url in MATHARENA_BOARDS.values()),
    readers.CURSOR_URL,
    readers.DEEPSWE_URL,
    DEEPSWE_CARD_URL,
    readers.VENDING_URL,
    readers.FRONTIERCODE_URL,
    readers.OSWORLD_URL,
    HLE_URL,
})


FINBENCH_URL = "https://finbenchmark.ai/"


def _project_finbenchmark(html: str, *, url: str, page_ref: str,
                          observed_at: str) -> bytes:
    """Finance Benchmark v2 rows from the page's React payload (MODEL-232).

    The page carries one ``rows`` list of run records. Only ``task_set_version``
    v2 rows are kept: v2.1 and v3 results are different task sets, not newer v2
    readings. ``pass_at_1`` is a fraction on the page and percent on the cards.
    """
    payload = readers._rsc_payload(html)
    lists: list[list[Mapping[str, Any]]] = []
    position = 0
    while True:
        try:
            start = payload.index('"rows":', position) + len('"rows":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if (isinstance(value, list) and value and isinstance(value[0], Mapping)
                and {"model_name", "provider", "task_set_version", "pass_at_1"} <= set(value[0])):
            lists.append(value)
        position = start + 1
    if len(lists) != 1:
        raise ValueError(f"Finance Benchmark: expected one run-record list, got {len(lists)}")
    rows = [{
        "model": f"{row['provider']}/{row['model_name']}",
        "pass_at_1": round(float(row["pass_at_1"]) * 100, 4),
        "date": str(row["completed_at"]).split("T", 1)[0],
        "harness": f"finance-benchmark {row['harness_version']}",
        "task_set_version": row["task_set_version"],
    } for row in lists[0] if row["task_set_version"] == "v2" and row["pass_at_1"] is not None]
    if not rows:
        raise ValueError("Finance Benchmark: no v2 rows in the run-record list")
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="task_set_version v2 rows from the page's React payload; "
                                 "provider/model_name as model; pass_at_1 as percent; "
                                 "harness_version as the finance-benchmark harness")


def collect_readings(observed_at: str, store: CopyStore, tau_urls: Iterable[str],
                     arena_revision: str | None = None, *,
                     arena_complete: bool = False,
                     skip_arena: bool = False,
                     terms: Mapping[str, str] | None = None,
                     ) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch every terms-compatible live board used by the premier snapshot.

    ``arena_revision`` selects the Arena dataset commit. An absent or invalid
    value keeps the pinned revision. The value is checked again before any URL
    is built. ``arena_complete`` requires every Arena config at that revision.
    When one of those fetches fails or the config is missing, this run writes
    no Arena rows and one failure names the gap. It does not read the pin
    instead. ``skip_arena`` writes no Arena rows; the caller reports why.
    Pinned mode still writes each config it could read.
    """
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    if terms and not isinstance(store, TermsStore):
        store = TermsStore(store.root, terms)
    terms = terms or {}

    def fetch(url: str, scale_pro: bool = False) -> bytes:
        return _fetch_board(url, terms, scale_pro=scale_pro)

    revision = arena_revision or readers.ARENA_REVISION
    if not readers.valid_arena_revision(revision):
        revision = readers.ARENA_REVISION

    def collect(key: str, source_id: str, benchmarks: Iterable[str], source_url: str,
                fetch_url: str, projector: Callable[..., bytes], value_field: str,
                *, fraction: bool = False, card_urls: Iterable[str] = (),
                read: Callable[[str], bytes] | None = None,
                row_template: Mapping[str, str] | None = None,
                effort_basis: str | None = None) -> None:
        try:
            require_allowed_source(fetch_url, benchmarks)
            from scripts.evidence_reread import host_class

            if read is None and host_class(fetch_url, terms or {}) in ("cite-only", "forbids"):
                # Cite-only: read in memory, keep the page's hash and nothing else.
                raw = read_in_memory(fetch_url, terms or {})
                raw_ref = fingerprint_bytes(raw)
                projected = projector(raw, url=source_url, page_ref=f"{raw_ref} {fetch_url}",
                                      observed_at=observed_at)
                readings.append(_reading_from_projection(
                    key=key, source_id=source_id, benchmarks=benchmarks, source_url=source_url,
                    projected=projected, observed_at=observed_at, value_field=value_field,
                    store=store, fraction=fraction, card_urls=card_urls or (source_url,),
                    row_template=row_template, effort_basis=effort_basis,
                    page_ref=raw_ref, cite_only=True,
                ))
                return
            raw = (read or fetch)(fetch_url)
            raw_ref = store.put(raw, source_url=fetch_url)
            projected = projector(raw, url=source_url, page_ref=f"{raw_ref} {fetch_url}",
                                  observed_at=observed_at)
            readings.append(_reading_from_projection(
                key=key, source_id=source_id, benchmarks=benchmarks, source_url=source_url,
                projected=projected, observed_at=observed_at, value_field=value_field,
                store=store, fraction=fraction, card_urls=card_urls or (source_url,),
                row_template=row_template, effort_basis=effort_basis, raw_ref=raw_ref,
            ))
        except Exception as exc:  # one failed board must not hide all other board results
            failures.append(RowFailure("*", ",".join(sorted(benchmarks)), source_url,
                                       _reason(exc)))

    # Arena: the CC BY 4.0 Hugging Face dataset, at one revision for every config.
    def arena_source_id(config: str) -> str:
        if config == "webdev":
            return "model-143-evidence-arena-webdev-json"
        return readers.arena_source(config)

    def fetch_arena(at: str) -> tuple[dict[str, tuple[bytes, str, str]], list[RowFailure]]:
        kept: dict[str, tuple[bytes, str, str]] = {}
        missed: list[RowFailure] = []
        for config in sorted({config for config, _ in ARENA_BOARDS.values()}):
            fetch_url = readers.arena_parquet_url(config, at)
            try:
                raw = _fetch_arena(fetch_url)
                raw_ref = store.put(raw, source_url=fetch_url)
            except Exception as exc:
                missed.append(RowFailure(
                    "*", f"arena:{config}", fetch_url, _reason(exc),
                ))
                continue
            kept[config] = (raw, raw_ref, fetch_url)
        return kept, missed

    def project_arena(kept: dict[str, tuple[bytes, str, str]]) \
            -> tuple[list[BoardReading], list[RowFailure]]:
        produced: list[BoardReading] = []
        missed: list[RowFailure] = []
        for config, (raw, raw_ref, fetch_url) in kept.items():
            produced_here: list[BoardReading] = []
            error: RowFailure | None = None
            for benchmark, (cfg, category) in ARENA_BOARDS.items():
                if cfg != config:
                    continue
                try:
                    projected = readers.project_arena(
                        raw, config, category, url=fetch_url, page_ref=raw_ref,
                        read_date=observed_at,
                    )
                    produced_here.append(_reading_from_projection(
                        key=f"arena:{benchmark}",
                        source_id=arena_source_id(config),
                        benchmarks=(benchmark,), source_url=fetch_url, projected=projected,
                        observed_at=observed_at, value_field="rating", store=store,
                        card_urls=("https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset",),
                    ))
                except Exception as exc:
                    error = RowFailure(
                        "*", f"arena:{config}", fetch_url, _reason(exc),
                    )
                    break
            if error is None:
                produced.extend(produced_here)
            else:
                missed.append(error)
        return produced, missed

    if not skip_arena:
        kept, missed = fetch_arena(revision)
        if arena_complete and missed:
            missing = ", ".join(sorted(
                row.benchmark.removeprefix("arena:") for row in missed
            ))
            detail = "; ".join(row.reason for row in missed)
            failures.append(RowFailure(
                "*", "arena", readers.ARENA_DATASET_API,
                f"config fallback: revision {revision} is missing {missing}; "
                f"no Arena rows written ({detail})",
            ))
        else:
            produced, project_errors = project_arena(kept)
            readings.extend(produced)
            failures.extend(missed)
            failures.extend(project_errors)

    # Epoch publishes one CC BY 4.0 archive; all files in this block share one fetch.
    try:
        archive_url = readers.EPOCH_ZIP
        raw = fetch(archive_url)
        raw_ref = store.put(raw, source_url=archive_url)
        epoch = {
            "frontiermath_tiers_1_3_v2": (
                "frontiermath_tiers_1_3_v2.csv",
                "model-143-evidence-epoch-frontiermath-tiers-1-3-v2-csv",
                "https://epoch.ai/frontiermath",
            ),
            "gpqa_diamond": (
                "gpqa_diamond.csv",
                "model-143-evidence-epoch-gpqa-diamond-csv",
                "https://epoch.ai/benchmarks/gpqa-diamond",
            ),
            "swe_bench_verified": (
                "swe_bench_verified.csv",
                "model-160-epoch-swe-bench-verified-csv",
                "https://epoch.ai/benchmarks/swe-bench-verified",
            ),
            "simpleqa_verified": (
                "simpleqa_verified.csv",
                "model-160-epoch-simpleqa-verified-csv",
                "https://epoch.ai/benchmarks/simpleqa-verified",
            ),
        }
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for benchmark, (name, source_id, page_url) in epoch.items():
                projected = readers.project_epoch(
                    archive.read(name).decode(), url=page_url,
                    page_ref=f"{raw_ref} {archive_url}#{name}", read_date=observed_at,
                )
                readings.append(_reading_from_projection(
                    key=f"epoch:{benchmark}", source_id=source_id, benchmarks=(benchmark,),
                    source_url=page_url, projected=projected, observed_at=observed_at,
                    value_field="mean_score", fraction=True, store=store, raw_ref=raw_ref,
                    card_urls=(page_url,),
                ))
    except Exception as exc:
        failures.append(RowFailure("*", "epoch", readers.EPOCH_ZIP,
                                   _reason(exc)))

    # MathArena: MIT-licensed code, CC BY-SA 4.0 datasets; the site asks only to be
    # cited (checked 2026-09-29). Its index marks retired competitions, and a row's
    # `deprecated` flag must come from the same reading as its score.
    matharena = {
        "matharena": ("model-160-matharena-aime-2026", "aime_2026", readers.MATHARENA_URL),
        **{f"matharena:{benchmark}": (source_id, benchmark, url)
           for benchmark, (source_id, url) in MATHARENA_BOARDS.items()},
    }
    try:
        index = fetch(readers.MATHARENA_INDEX)
        index_ref = store.put(index, source_url=readers.MATHARENA_INDEX)
    except Exception as exc:
        failures.append(RowFailure("*", "matharena", readers.MATHARENA_INDEX,
                                   _reason(exc)))
    else:
        for key, (source_id, benchmark, url) in matharena.items():
            def project(body: bytes, *, url: str, page_ref: str, observed_at: str,
                        competition: str = url.rsplit("/", 1)[1]) -> bytes:
                return readers.project_matharena(
                    body, url=url, read_date=observed_at,
                    page_ref=f"{page_ref}; index {index_ref} {readers.MATHARENA_INDEX}",
                    deprecated=readers.matharena_deprecated(index.decode(), competition))
            collect(key, source_id, (benchmark,), url, url, project, "accuracy")
    try:
        raw = fetch(readers.METR_URL)
        raw_ref = store.put(raw, source_url=readers.METR_URL)
        projected = readers.project_metr(raw, url=readers.METR_URL, page_ref=raw_ref,
                                         read_date=observed_at)
        for benchmark, label in (("metr_time_horizon_50", "p50_horizon_length"),
                                 ("metr_time_horizon_80", "p80_horizon_length")):
            readings.append(_reading_from_projection(
                key=f"metr:{benchmark}", source_id="model-160-metr-time-horizon-1-1",
                benchmarks=(benchmark,), source_url=readers.METR_URL,
                projected=projected, observed_at=observed_at, value_field=label,
                store=store, raw_ref=raw_ref, card_urls=(readers.METR_URL,),
            ))
    except Exception as exc:
        failures.append(RowFailure("*", "metr", readers.METR_URL,
                                   _reason(exc)))

    for key, url, source_id, columns, unit in MTEB_BOARDS:
        try:
            raw = fetch(url)
            raw_ref = store.put(raw, source_url=url)
            projected = readers.project_mteb(raw, url=url, page_ref=raw_ref,
                                             read_date=observed_at)
            for benchmark, label in columns.items():
                readings.append(_reading_from_projection(
                    key=f"mteb:{benchmark}", source_id=source_id,
                    benchmarks=(benchmark,), source_url=url, projected=projected,
                    observed_at=observed_at, value_field=label, fraction=True, store=store, raw_ref=raw_ref,
                    card_urls=(url,), row_template={**MTEB_ROW, "unit": unit},
                ))
        except Exception as exc:
            failures.append(RowFailure("*", f"mteb:{key}", url, _reason(exc)))

    # Terminal-Bench 4.1 is its own benchmark, read at the address that serves it. The
    # 4.0 declaration is retired: its address redirects here and its rows are marked
    # not_published_since. The board-name check is what fails if this page changes
    # version (MODEL-493-F); never re-point this id at another version.
    collect("terminal-bench-4-1", "model-493-evidence-terminal-bench-4-1-json",
            ("terminal_bench_v4_1",), TBENCH_URL, TBENCH_URL,
            lambda body, **kw: _project_tbench(
                body.decode(), expected_name=TBENCH_NAME, expected_title=TBENCH_TITLE, **kw),
            "accuracy", card_urls=(TBENCH_URL,),
            row_template=TBENCH_ROW, effort_basis="terminal_bench_v4_0")

    frontier_data = "https://cognition.com/data/frontiercode-leaderboard/data.json"
    collect("frontiercode", "model-160-frontiercode", ("frontiercode_v1_1",),
            readers.FRONTIERCODE_URL, frontier_data, _project_frontiercode, "score",
            card_urls=(readers.FRONTIERCODE_URL,))
    osworld_data = "https://osworld-v2.xlang.ai/static/data/leaderboard/official-results.json?v=leaderboard-v21-v1"
    collect("osworld", "model-160-osworld", ("osworld_2",), readers.OSWORLD_URL,
            osworld_data, _project_osworld, "binary_reward",
            card_urls=(readers.OSWORLD_URL,))

    collect("deepswe", "model-160-deepswe-v1-1", ("deepswe_v1_1",),
            readers.DEEPSWE_URL, readers.DEEPSWE_URL,
            lambda body, **kw: readers.project_deepswe(body, read_date=observed_at,
                                                        **{k: v for k, v in kw.items()
                                                           if k != "observed_at"}),
            "pass_at_1", fraction=True, card_urls=(DEEPSWE_CARD_URL,))

    # The remaining MODEL-160 boards already have plain-HTTP projectors.
    collect("scale-pro", "model-160-scale-swe-bench-pro-public", ("swe_bench_pro",),
            readers.SCALE_URL, readers.SCALE_URL,
            lambda body, **kw: readers.project_scale(body.decode(), read_date=observed_at,
                                                      **{k: v for k, v in kw.items()
                                                         if k != "observed_at"}),
            "resolve_rate", card_urls=(readers.SCALE_URL, "https://labs.scale.com/leaderboard/swe_bench_pro"),
            read=lambda url: fetch(url, scale_pro=True))
    collect("scale-hle", "model-143-evidence-scale-hle-json", ("hle",), HLE_URL,
            HLE_URL, lambda body, **kw: _project_scale_hle(body.decode(), **kw), "accuracy")
    collect("cursorbench", "model-160-cursorbench", ("cursorbench_4",), readers.CURSOR_URL,
            readers.CURSOR_URL,
            lambda body, **kw: readers.project_cursorbench(body.decode(), read_date=observed_at,
                                                            **{k: v for k, v in kw.items()
                                                               if k != "observed_at"}),
            "accuracy")
    # MIT-licensed repository; the site asks only to be cited (checked 2026-09-29).
    collect("finbenchmark", "model-192-finance-benchmark-v2", ("finance_benchmark_v2",),
            FINBENCH_URL, FINBENCH_URL,
            lambda body, **kw: _project_finbenchmark(body.decode(), **kw), "pass_at_1")

    # SWE-bench carries two named boards in one embedded JSON document.
    try:
        raw = fetch(readers.SWEBENCH_URL)
        raw_ref = store.put(raw, source_url=readers.SWEBENCH_URL)
        for board_name, benchmark in (("Verified", "swe_bench_verified"),
                                      ("Multilingual", "swe_bench_multilingual")):
            projected = readers.project_swebench(raw.decode(), board_name,
                                                 url=readers.SWEBENCH_URL,
                                                 page_ref=raw_ref, read_date=observed_at)
            readings.append(_reading_from_projection(
                key=f"swebench:{benchmark}", source_id="model-160-swebench-leaderboard",
                benchmarks=(benchmark,), source_url=readers.SWEBENCH_URL,
                projected=projected, observed_at=observed_at, value_field="resolve_rate",
                store=store, raw_ref=raw_ref, card_urls=(readers.SWEBENCH_URL,),
            ))
    except Exception as exc:
        failures.append(RowFailure("*", "swebench", readers.SWEBENCH_URL,
                                   _reason(exc)))

    # Vending-Bench data lives in a JS chunk named by its HTML shell.
    try:
        page = fetch(readers.VENDING_URL).decode()
        for chunk_path in sorted(set(re.findall(r"/_app/immutable/[\w./-]+\.js", page))):
            chunk_url = "https://andonlabs.com" + chunk_path
            raw = fetch(chunk_url)
            if readers.vending_marker(raw) is None:
                continue
            raw_ref = store.put(raw, source_url=chunk_url)
            projected = readers.project_vending(raw.decode(), url=readers.VENDING_URL,
                                                page_ref=f"{raw_ref} {chunk_url}",
                                                read_date=observed_at)
            readings.append(_reading_from_projection(
                key="vending", source_id="model-160-vending-bench-2",
                benchmarks=("vending_bench_2",), source_url=readers.VENDING_URL,
                projected=projected, observed_at=observed_at, value_field="money_balance",
                store=store, raw_ref=raw_ref, card_urls=(readers.VENDING_URL,),
            ))
            break
        else:
            raise ValueError("Vending-Bench data chunk not found")
    except Exception as exc:
        failures.append(RowFailure("*", "vending_bench_2", readers.VENDING_URL,
                                   _reason(exc)))

    for tau_url in sorted(tau_urls):
        slug = re.search(r"/submissions/([^/]+)/", tau_url).group(1)
        collect(f"tau:{slug}", f"model-160-tau-bench-{slug.replace('_', '-')}",
                ("tau3_banking",), tau_url, tau_url,
                lambda body, **kw: readers.project_tau(body, read_date=observed_at,
                                                        **{k: v for k, v in kw.items()
                                                           if k != "observed_at"}),
                "pass_1")
    return readings, failures


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--observed-at", default=datetime.now(UTC).date().isoformat())
    parser.add_argument("--audit-json", type=Path)
    parser.add_argument("--report-json", type=Path)
    parser.add_argument(
        "--arena-latest",
        action="store_true",
        help="Read Arena at the current Hugging Face dataset revision. "
             "A failure keeps the pinned revision and says so in the report.",
    )
    parser.add_argument(
        "--first-rows",
        action="store_true",
        help="Also file first rows on the Arena boards for active cards with no row there "
             f"(MODEL-478), at most {FIRST_ROWS_PER_RUN}. The report's merge class is then "
             f"{FIRST_ROW_MERGE_CLASS} and its label {FIRST_ROW_LABEL}; "
             "the guard needs first_rows=True.",
    )
    args = parser.parse_args(argv)
    # The network collector is wired below; keeping the CLI here makes the pure
    # planning and diff guard independently testable.
    report = run(observed_at=args.observed_at, dry_run=args.dry_run,
                 arena_latest=True if args.arena_latest else None,
                 first_rows=args.first_rows,
                 # The weekly job files its first rows as itself (the guard checks it).
                 collector=COLLECTOR if args.first_rows else None)
    print(render_report(report))
    if args.audit_json:
        write_audit(args.audit_json, report.changes)
    if args.report_json:
        write_report_json(args.report_json, report)


if __name__ == "__main__":
    main()
