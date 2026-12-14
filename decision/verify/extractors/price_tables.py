"""Band, peak, and grouped-header price table parsers."""

from __future__ import annotations

import re

from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading

#: A price cell: a dollar amount, however the unit after it is written.
_PRICE_CELL = re.compile(r"\\?\$\s*[0-9]+(?:\.[0-9]+)?")
#: A token-range cell on a band-tiered price table, such as "0<Token≤1M".
_TOKEN_BAND = re.compile(r"(?i)<\s*tokens?\s*[≤<]")


def _band_price_column(headers: list[str], wanted: str) -> int | None:
    """The price column of a band-tiered table, or None when this table has none.

    The amount header names the kind and the word "price" ("Input price (per 1
    million tokens)"). The range header ("Input tokens per request") does not.
    """
    if wanted.endswith("output"):
        kind = "output"
    elif wanted.endswith("input"):
        kind = "input"
    else:
        return None
    batch = wanted.startswith("batch_")
    cached = "cached" in wanted
    for index, header in enumerate(headers):
        if "price" not in header or kind not in header:
            continue
        if ("batch" in header) != batch:
            continue
        if cached != ("cache" in header):
            continue
        if kind == "input" and "output" in header:
            continue
        return index
    return None


def _peak_price_tables(claim: Claim, rows: list[list[str]], wanted: str) -> list[Reading]:
    """DeepSeek's transposed table: exact model columns and PEAK list prices.

    HTML rowspans leave the price kind on the first band row only. The model
    cells and each band's prices occupy the same rightmost columns. Filed
    standard prices have no time-band condition; OFF-PEAK is a discount.
    """
    kinds = {"1m input tokens cache hit": "cached_input",
             "1m input tokens cache miss": "input", "1m output tokens": "output"}
    if wanted not in kinds.values():
        return []
    columns: list[tuple[int, str]] = []
    width = 0
    kind = None
    readings: list[Reading] = []
    for row in rows:
        if normalise_name(row[0]) in {"model", "model version"}:
            width = len(row) - 1
            columns = [(i, name) for i, cell in enumerate(row[1:])
                       if (name := _published_subject(cell, claim.names))]
            kind = None
            continue
        if not columns or len(row) <= width:
            kind = None
            continue
        labels = [normalise_name(cell) for cell in row[:-width]]
        stated_kind = next((kinds[label] for label in labels if label in kinds), None)
        if stated_kind:
            kind = stated_kind
        elif len(labels) != 1:
            kind = None
        band = labels[-1]
        if band not in {"peak", "off peak"}:
            kind = None
            continue
        if band == "peak" and kind == wanted:
            prices = row[-width:]
            for i, name in columns:
                if match := _PRICE_CELL.search(prices[i]):
                    readings.append(Reading(name, match.group(0), claim.unit))
    return readings


def _grouped_header_tables(claim: Claim, text: str, wanted: str) -> list[Reading]:
    """Prices from tables with a grouped two-row header (MODEL-235).

    Anthropic's pricing tables put column groups ("Model | Base tokens | Prompt
    caching", "Model | Batch tokens") above the column names ("Name | Input |
    Output | … | Hits and refreshes"), and each row's first cell is the model's
    name. Each table is read on its own: a group row naming batch makes it the
    batch table. The first cell must exactly match a normalized claim name;
    descriptions and serving qualifiers need an explicit alias in the claim.
    """
    def cells(line: str) -> list[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]

    lines = text.splitlines()
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for i, line in enumerate(lines):
        if "|" in line:
            current.append(cells(line))
            continue
        # A one-cell row ("Additional models") labels a section of the same table:
        # its model rows match the column header, even after a narrower continuation.
        # Only a row that carries prices continues it: a column-header row after the
        # label ("Name | Input | Output", in any wording) starts a new table.
        after = lines[i + 1] if i + 1 < len(lines) else ""
        if len(current) > 2 and line.strip() and "|" in after \
                and len(cells(after)) == len(current[1]) \
                and any(_PRICE_CELL.search(cell) for cell in cells(after)[1:]):
            continue
        if current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)

    column = {"input": "input", "output": "output", "cached_input": "hits",
              "batch_input": "input", "batch_output": "output"}[wanted]
    readings: list[Reading] = []
    for rows in tables:
        if len(rows) < 3 or len(rows[1]) <= len(rows[0]) \
                or normalise_name(rows[1][0]) not in {"name", "model"}:
            continue
        batch = any("batch" in normalise_name(cell) for cell in rows[0])
        if batch != wanted.startswith("batch_"):
            continue
        headers = [normalise_name(cell) for cell in rows[1]]
        if column == "hits":
            index = next((i for i, h in enumerate(headers)
                          if any(word in {"hit", "hits"} for word in h.split())), None)
        else:
            index = next((i for i, h in enumerate(headers) if h == column), None)
        if index is None:
            continue
        for row in rows[2:]:
            if len(row) != len(headers):
                continue
            if _published_subject(row[0], claim.names) and (match := _PRICE_CELL.search(row[index])):
                readings.append(Reading(row[0], match.group(0), claim.unit))
    return readings
