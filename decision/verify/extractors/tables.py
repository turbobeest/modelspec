"""Markdown and HTML table extractors."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from decision.model import DETERMINISTIC, VerificationActor
from decision.units import UNITS, _MAGNITUDE
from .metric_price import _SEPARATOR
from ..identity import (
    EFFORT_LEVELS,
    _EFFORT_ALIASES,
    _EFFORT_IN_PHRASE,
    _published_subject,
    normalise_name,
)
from ..models import Claim, ExtractorError, Reading, VERIFY_AGENT, _label, parse_quantity

_SUBJECT_HEADER = re.compile(r"^(model|model name|name|system|submission)$")
_EFFORT_HEADER = re.compile(r"\b(effort|reasoning|setting|mode)\b")
_HARNESS_HEADER = re.compile(r"\b(harness|scaffold|agent)\b")
_DATE_HEADER = re.compile(r"^(date|as of|evaluated|submitted|updated|last updated)")
_VALUE_HEADER = re.compile(r"score|accuracy|result|value|pass 1|resolved")
_HEADER_UNIT = re.compile(r"^(.*?)\s*\(([^)]*)\)\s*$")


class TableExtractor:
    """Tables as ``decision.normalise`` renders them: one row per line, cells joined by
    ``" | "``. The header must name a model column; the value column is the one whose
    header is the claim's label, else the only generic score column."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="table-header-match@1")

    @staticmethod
    def _rows(text: str) -> tuple[list[str], list[list[str]]] | None:
        lines = [[c.strip() for c in re.split(r" ?\| ?", line)] for line in text.splitlines()]
        for i, cells in enumerate(lines):
            headers = [normalise_name(_HEADER_UNIT.sub(r"\1", c)) for c in cells]
            if len(cells) >= 2 and any(_SUBJECT_HEADER.match(h) for h in headers):
                rows = [row for row in lines[i + 1:] if len(row) == len(cells)]
                return cells, rows
        return None

    def accepts(self, text: str) -> bool:
        return self._rows(text) is not None

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        parsed = self._rows(text)
        if parsed is None:
            raise ExtractorError("no table with a model column")
        header, rows = parsed
        bases, units = [], []
        for cell in header:
            m = _HEADER_UNIT.match(cell)
            bases.append(normalise_name(m.group(1) if m else cell))
            units.append(m.group(2) if m else None)

        def column(pattern: re.Pattern[str]) -> int | None:
            return next((i for i, h in enumerate(bases) if pattern.search(h)), None)

        subject = column(_SUBJECT_HEADER)
        conditions = {"effort": column(_EFFORT_HEADER), "harness": column(_HARNESS_HEADER),
                      "date": column(_DATE_HEADER)}
        label = _label(claim)
        value = next((i for i, h in enumerate(bases) if h == label), None)
        if value is None:
            generic = [i for i, h in enumerate(bases) if _VALUE_HEADER.search(h)]
            if len(generic) != 1:
                raise ExtractorError(f"no single value column for {label!r} in {header}")
            value = generic[0]
        return [
            Reading(
                subject=row[subject] or None,
                value=row[value] or None,
                unit=units[value],
                conditions={k: (row[i] or None) if i is not None else None
                            for k, i in conditions.items()},
            )
            for row in rows
        ]


class TransposedTableExtractor:
    """Read labelled rows under exact model-name column headers."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="transposed-table-label-match@1")

    def accepts(self, text: str) -> bool:
        return " | " in text

    @staticmethod
    def _ambiguous_row(cells: Sequence[str]) -> bool:
        """Unknown text may be a new HTML table's header after normalisation."""
        if any((quantity := parse_quantity(cell)) is not None
               and (quantity.unit is None or quantity.unit in UNITS
                    or quantity.unit in _MAGNITUDE or quantity.unit == "usd"
                    or re.fullmatch(r"[kmgt]i?b|bytes?|gigabytes?", quantity.unit))
               for cell in cells):
            return False
        known = {"", "yes", "no", "true", "false", "supported", "not supported",
                 "available", "unavailable", "unknown", "not disclosed", "n a", "na",
                 "dense", "moe", "mixture of experts", "mixture of experts moe", "hybrid"}
        modalities = {"text", "image", "images", "audio", "video", "and"}
        return not all((name := normalise_name(cell)) in known
                       or set(name.split()) <= modalities for cell in cells)

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        # Caption conditions need the evidence reader that binds them to scores.
        if claim.target.kind == "evidence" and any(
                level in EFFORT_LEVELS or level in _EFFORT_ALIASES
                for level in _EFFORT_IN_PHRASE.findall(text.casefold())):
            return []
        lines = text.splitlines()
        rows = [[cell.strip() for cell in line.strip().split("|")]
                for line in lines]
        label_headers = {"", "property", "properties", "metric", "metrics", "benchmark",
                         "benchmarks", "feature", "features", "capability", "capabilities",
                         "model", "models", "specification", "specifications", "comparison"}
        readings = []
        for i, header in enumerate(rows):
            markdown = i + 1 < len(lines) and _SEPARATOR.fullmatch(lines[i + 1].strip())
            if markdown:
                header = header[1:] if lines[i].lstrip().startswith("|") else header
                header = header[:-1] if lines[i].rstrip().endswith("|") else header
            if len(header) < 2 or normalise_name(header[0]) not in label_headers:
                continue
            columns = [(j, name) for j, cell in enumerate(header)
                       if j and (name := _published_subject(cell, claim.names))]
            if not columns:
                continue
            for k in range(i + 2 if markdown else i + 1, len(rows)):
                row = rows[k]
                if markdown:
                    row = row[1:] if lines[k].lstrip().startswith("|") else row
                    row = row[:-1] if lines[k].rstrip().endswith("|") else row
                if len(row) != len(header):
                    break
                if normalise_name(row[0]) == _label(claim):
                    readings.extend(Reading(subject=name, value=row[j] or None)
                                    for j, name in columns)
                    continue
                if normalise_name(row[0]) in label_headers:
                    break
                # HTML normalisation joins adjacent tables without a blank line.
                # An unfamiliar text row cannot preserve the preceding columns.
                if self._ambiguous_row(row[1:]):
                    break
        return readings


def _literal_doc_tables(text: str) -> list[str]:
    """Read literal DocTable props without executing JSX or JavaScript.

    Text normalisation can drop punctuation-only closing lines. Column objects
    and row arrays still have to be complete, independent literal records.
    """
    tables = []
    quoted = r'"(?:\\.|[^"\\])*"'
    column = re.compile(rf'\{{\s*title:\s*({quoted})(?:,\s*width:\s*{quoted})?\s*\}},?')
    for component in re.split(r"<DocTable\b", text)[1:]:
        headers: list[str] = []
        rows: list[list[str]] = []
        phase = None
        for raw in component.splitlines():
            line = raw.strip()
            if not line or re.fullmatch(r"[\]}/>,\s]+", line):
                continue
            if line == "columns={[":
                phase = "columns"
                continue
            if phase == "columns" and line == "rows={[":
                phase = "rows"
                continue
            if phase == "columns":
                match = column.fullmatch(line)
                if match is None:
                    headers = []
                    break
                try:
                    headers.append(json.loads(match.group(1)))
                except json.JSONDecodeError:
                    headers = []
                    break
            elif phase == "rows":
                if not line.startswith("["):
                    break
                try:
                    row = json.loads(line.removesuffix(","))
                except json.JSONDecodeError:
                    rows = []
                    break
                if not isinstance(row, list) or len(row) != len(headers) \
                        or not all(isinstance(cell, str) for cell in row):
                    rows = []
                    break
                rows.append(row)
            else:
                break
        if headers and normalise_name(headers[0]) == "model" and rows \
                and not any("|" in cell or "\n" in cell for row in [headers, *rows] for cell in row):
            tables.append("\n".join(" | ".join(row) for row in [headers, *rows]))
    return tables
