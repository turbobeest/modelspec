"""Shared card front-matter, date masking, and Arena SHA helpers."""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from decision import verify
from decision.verify import split_model_cell, structured_name_effort
from .models import ARENA_DATASET_ROOT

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
