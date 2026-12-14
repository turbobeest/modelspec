"""Core dataclasses, constants, and read-date helpers for leaderboard refresh."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from decision.excluded import excluded_sources
from decision.model import VerificationActor
from decision.units import unit_id
from scripts import model_160_evidence as readers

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

ROOT = Path(__file__).resolve().parents[2]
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
