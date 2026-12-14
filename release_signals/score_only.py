"""Score-only refresh guard shared by ``release_signals`` and ``scripts/refresh_leaderboards.py`` (MODEL-684)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from decision.excluded import excluded_sources
from decision.log_segments import rotated_log_of
from decision.model import VerificationActor
from decision.verify import normalise_name, split_model_cell, structured_name_effort

CURSOR_URL = "https://cursor.com/cursorbench"
MATHARENA_URL = "https://matharena.ai/competition_tables/aime--aime_2026"
METR_URL = "https://metr.org/assets/benchmark_results_1_1.yaml"
DEEPSWE_URL = "https://deepswe.datacurve.ai/artifacts/v1.1/leaderboard-live.json"
VENDING_URL = "https://andonlabs.com/evals/vending-bench-2"
FRONTIERCODE_URL = "https://cognition.com/frontiercode"
OSWORLD_URL = "https://osworld-v2.xlang.ai/"
MTEB_URL = "https://mteb-leaderboard-backend.hf.space/v1/benchmarks/MTEB(eng,%20v2)/scores"
ARENA = {
    "arena_elo_style_control": ("text_style_control", "overall"),
    "arena_sc_business": ("text_style_control",
                          "industry_business_and_management_and_financial_operations"),
    "arena_sc_coding": ("text_style_control", "coding"),
    "arena_sc_creative_writing": ("text_style_control", "creative_writing"),
    "arena_sc_expert": ("text_style_control", "expert"),
    "arena_sc_hard_prompts": ("text_style_control", "hard_prompts"),
    "arena_sc_instruction_following": ("text_style_control", "instruction_following"),
    "arena_sc_legal": ("text_style_control", "industry_legal_and_government"),
    "arena_sc_longer_query": ("text_style_control", "longer_query"),
    "arena_sc_math": ("text_style_control", "math"),
    "arena_sc_medicine": ("text_style_control", "industry_medicine_and_healthcare"),
    "arena_sc_multi_turn": ("text_style_control", "multi_turn"),
    "arena_sc_non_english": ("text_style_control", "non_english"),
    "arena_sc_science": ("text_style_control",
                         "industry_life_and_physical_and_social_science"),
    "arena_sc_writing": ("text_style_control", "industry_writing_and_literature_and_language"),
    "arena_sc_vision": ("vision_style_control", "overall"),
    "arena_sc_english": ("text_style_control", "english"),
    "arena_sc_chinese": ("text_style_control", "chinese"),
    "arena_sc_japanese": ("text_style_control", "japanese"),
    "arena_sc_korean": ("text_style_control", "korean"),
    "arena_sc_russian": ("text_style_control", "russian"),
    "arena_sc_spanish": ("text_style_control", "spanish"),
    "arena_sc_german": ("text_style_control", "german"),
    "arena_sc_french": ("text_style_control", "french"),
    "arena_sc_polish": ("text_style_control", "polish"),
    "arena_sc_vision_ocr": ("vision_style_control", "ocr"),
    "arena_sc_vision_diagram": ("vision_style_control", "diagram"),
    "arena_sc_vision_homework": ("vision_style_control", "homework"),
    "arena_sc_document": ("document", "overall"),
    "arena_sc_industry_software_it_services": (
        "text_style_control", "industry_software_and_it_services"
    ),
    "arena_sc_industry_entertainment_sports_media": (
        "text_style_control", "industry_entertainment_and_sports_and_media"
    ),
    "arena_sc_industry_mathematical": ("text_style_control", "industry_mathematical"),
    "arena_sc_factuality": ("text_factuality", "overall"),
    "arena_elo_overall": ("text", "overall"),
    "arena_elo_coding": ("text", "coding"),
    "arena_elo_vision": ("vision", "overall"),
}


def _load_register(root: Path) -> dict[str, str]:
    path = root / "registry" / "source-terms.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def evidence_id(model_id: str, row: dict) -> str:
    identity = "|".join(map(str, (
        row["benchmark_id"], row.get("model_id_as_evaluated"), row["score"],
        row.get("evidence_date"), row.get("unit"),
    )))
    suffix = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return f"{model_id}#{row['benchmark_id']}#{suffix}"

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


OBSERVATION_DATE_TYPE = "evaluated"


ROOT = Path(__file__).resolve().parents[1]


ARENA_DATASET_ROOT = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"


ARENA_BOARDS = {
    **ARENA,
    "arena_webdev": ("webdev", "overall"),
}


MTEB_API = "https://mteb-leaderboard-backend.hf.space/v1/benchmarks/{}/scores"


MTEB_BOARDS = (
    ("eng", MTEB_URL, "model-160-mteb-eng-v2",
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


COLLECTOR = VerificationActor(
    agent="codex-model-124",
    model_family="openai",
    method="weekly-live-board-refresh@1",
)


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


def _iso_day(value: object) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    return str(value or "").split("T", 1)[0]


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


_PUBLISH_QUOTE = re.compile(
    r"(?i)\b(?:publication date|leaderboard_publish_date)\s+(\d{4}-\d{2}-\d{2})\b"
)


_NUMBER_TOKEN = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?!\w|\.\d)")


def _format_like(literal: str, value: float) -> str:
    if "." in literal:
        return f"{value:.{len(literal.split('.', 1)[1])}f}"
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return str(int(rounded))
    return f"{value:.2f}"


_SNAPSHOT_SENTENCE = re.compile(
    r"(?:(?<=\.) |\A)"
    r"The live arena\.ai board read \d{4}-\d{2}-\d{2} still shows this snapshot "
    r"\(same vote counts\)\."
)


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


FIRST_ROWS_PER_RUN = 50


FIRST_ROW_LABEL = "first-row"


FIRST_ROW_MERGE_CLASS = "human-review"


SCORE_ONLY_MERGE_CLASS = "score-only"


FIRST_ROW_BOARD_PREFIXES: tuple[str, ...] = ("arena:",)


FIRST_ROW_HOST_CLASSES = frozenset({"permits", "restricts"})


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


def _verifier_named_effort(model_id_as_evaluated: object) -> str | None:
    """The canonical effort ``split_model_cell`` reads on this model id."""
    text = str(model_id_as_evaluated or "")
    found = structured_name_effort(text)
    if found is not None:
        return split_model_cell(f"({found})")[1]
    return split_model_cell(text)[1]


_SPELLED_EFFORT = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


def _effort_spelled_by_stored_name(model_id_as_evaluated: object) -> str | None:
    """The effort this stored name already spells.

    A parenthesis is the verifier's reading. A hyphen is not a separator, so
    only a last token that ``structured_name_effort`` would read counts.
    ``model-high-32k`` spells nothing.
    """
    named = _verifier_named_effort(model_id_as_evaluated)
    if named is not None:
        return named
    tokens = normalise_name(str(model_id_as_evaluated or "")).split()
    if tokens and tokens[-1] in _SPELLED_EFFORT:
        return tokens[-1]
    return None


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


MATHARENA_BOARDS = {
    "brokenarxiv": ("model-233-matharena-brokenarxiv",
                    "https://matharena.ai/competition_tables/overall--brokenarxiv"),
    "arxivmath": ("model-233-matharena-arxivmath",
                  "https://matharena.ai/competition_tables/overall--arxivmath"),
}


MATHARENA_AIME_2025_URL = "https://matharena.ai/competition_tables/aime--aime_2025"


HLE_URL = "https://labs.scale.com/leaderboard/humanitys_last_exam"


DEEPSWE_CARD_URL = "https://deepswe.datacurve.ai/"


_OBSERVATION_SOURCE_URLS = frozenset({
    METR_URL,
    *(board[1] for board in MTEB_BOARDS),
    MATHARENA_URL,
    MATHARENA_AIME_2025_URL,
    *(url for _, url in MATHARENA_BOARDS.values()),
    CURSOR_URL,
    DEEPSWE_URL,
    DEEPSWE_CARD_URL,
    VENDING_URL,
    FRONTIERCODE_URL,
    OSWORLD_URL,
    HLE_URL,
})

