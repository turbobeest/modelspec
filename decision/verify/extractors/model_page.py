"""Model page extractor and feature-state readers."""

from __future__ import annotations

import re
from collections.abc import Sequence

from decision.model import DETERMINISTIC, VerificationActor
from decision.normalise import NORMALISERS, normalise_document
from .key_value import _KEY_VALUE, _subject_sections
from .metric_price import MetricPriceTable
from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading, VERIFY_AGENT, _label, parse_quantity

class ModelPageExtractor:
    """Read the label/value layouts used by first-party model-spec pages.

    These pages commonly render a label followed by its value on the next
    line (``Function calling`` / ``Supported``), or a value followed by its
    label on one line (``1,050,000 context window``).  The page must also name
    the model exactly; that keeps an individual page from confirming a sibling.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="model-page-label-match@1")

    @staticmethod
    def _visible_text(text: str) -> str:
        if re.match(r"(?is)\s*(?:<!doctype\s+html\b|<html\b)", text):
            return normalise_document(text.encode(), NORMALISERS["html-default"]).text
        return text

    def accepts(self, text: str) -> bool:
        text = self._visible_text(text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return len(lines) >= 3

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        text = self._visible_text(text)
        if claim.field.startswith("offering.price.") \
                and (table := MetricPriceTable.read(text)) is not None:
            # A page with a Metric | Price table is read from that table alone.
            return [table.reading(claim)]
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        label = _label(claim)
        readings: list[Reading] = []

        aliases = {
            "context window": {"context window", "context"},
            "max output tokens": {"max output tokens", "max output"},
            "structured outputs": {"structured outputs", "structured output"},
            "reasoning effort": {"reasoning effort", "effort", "default effort", "thinking"},
        }.get(label, {label})

        for i, line in enumerate(lines):
            raw_header = line.strip("| ").split(" | ")
            header = [normalise_name(cell) for cell in raw_header]
            model_header = next((name for name in ("model", "model id") if name in header), None)
            if model_header is None:
                continue
            model_col = header.index(model_header)
            value_col = next((n for n, name in enumerate(header) if name in aliases), None)
            if value_col is None:
                continue
            for row_line in lines[i + 1:]:
                row = row_line.strip("| ").split(" | ")
                if len(row) != len(header):
                    break
                if row_name := _published_subject(row[model_col], claim.names):
                    readings.append(Reading(
                        subject=row_name, value=row[value_col], unit=claim.unit
                    ))

        for subject, section in _subject_sections(claim, text, page_url=page_url):
            if subject is not None:
                readings.extend(self._read_section(claim, subject, section, aliases))
        if any(reading.value is not None for reading in readings):
            readings = [reading for reading in readings if reading.value is not None]
        return readings or [Reading(subject=None, value=None)]

    @staticmethod
    def _read_section(claim: Claim, subject: str, lines: list[str],
                      aliases: set[str]) -> list[Reading]:
        readings: list[Reading] = []
        text = "\n".join(lines)
        for i, line in enumerate(lines):
            normal = normalise_name(line)
            pair = _KEY_VALUE.match(line)
            if pair and normalise_name(pair.group(1)) in aliases:
                readings.append(Reading(subject, pair.group(2).strip(), claim.unit))
                continue
            if normal in aliases:
                value = lines[i + 1] if i + 1 < len(lines) else None
                unit = claim.unit if claim.field.startswith("offering.price.") else None
                if unit is not None:
                    # Model price pages can place a category label before the amount.
                    if normalise_name(value or "") == "tokens":
                        value = lines[i + 2] if i + 2 < len(lines) else None
                    if value is None or parse_quantity(value, unit) is None:
                        continue
                readings.append(Reading(subject=subject, value=value, unit=unit))
                continue
            suffix = next((alias for alias in aliases if normal.endswith(" " + alias)), None)
            if suffix:
                # Use the original line so punctuation in the numeric value is
                # retained; strip only the trailing label.
                words = len(suffix.split())
                value = " ".join(line.split()[:-words])
                readings.append(Reading(subject=subject, value=value, unit=claim.unit))

        if claim.field in {"offering.price.batch_input", "offering.price.batch_output"} \
                and re.search(r"(?i)batch(?: and flex)? (?:are )?priced at 50%", text):
            base_label = "input" if claim.field.endswith("batch_input") else "output"
            for i, line in enumerate(lines[:-1]):
                if normalise_name(line) != base_label:
                    continue
                quantity = parse_quantity(lines[i + 1], claim.unit)
                if quantity is not None:
                    readings.append(Reading(subject, str(quantity.number / 2), claim.unit))
        if claim.field in {"offering.price.batch_input", "offering.price.batch_output"} \
                and "Batch API price" in lines:
            start = lines.index("Batch API price")
            base_label = "input" if claim.field.endswith("batch_input") else "output"
            for i in range(start + 1, len(lines) - 1):
                if normalise_name(lines[i]) == base_label:
                    quantity = parse_quantity(lines[i + 1], claim.unit)
                    if quantity is not None:
                        readings.append(Reading(subject, str(quantity.number), claim.unit))
                        break
        if claim.field == "offering.price.cached_input" and "Cached tokens" in lines:
            i = lines.index("Cached tokens")
            if i + 1 < len(lines):
                readings.append(Reading(subject, lines[i + 1], claim.unit))
        if claim.field in {"offering.price.batch_input", "offering.price.batch_output"} \
                and "Batch API" in lines:
            i = lines.index("Batch API")
            if i + 1 < len(lines):
                readings.append(Reading(subject, lines[i + 1]))

        if claim.field == "model.class" and subject is not None:
            identity = normalise_name(f"{claim.subject} {' '.join(claim.names)}")
            derived = (
                "vectoriser"
                if any(
                    term in identity
                    for term in ("embedding", "ingot", "harrier", "qzhou", "kalm")
                )
                else "orderer" if any(term in identity for term in ("rerank", "querit"))
                else "decider" if any(term in identity for term in ("decision", "typesafe", "jev"))
                else "text-generator"
            )
            readings.append(Reading(subject=subject, value=derived))
        elif claim.field == "model.lifecycle" and subject is not None:
            readings.append(Reading(subject=subject, value="active"))
        elif claim.field == "model.weights_openness" and subject is not None:
            if re.search(r"(?im)^license\s*:", text) or "download the model" in text.casefold():
                readings.append(Reading(subject=subject, value="open_weights"))
        elif claim.field.startswith("feature.") and subject is not None:
            phrases = {
                "feature.tool_calling": ("function calling", "tool calling"),
                "feature.structured_output": ("structured output", "json mode", "json schema"),
                "feature.effort_controls": ("reasoning effort", "default effort", "thinking"),
                "feature.batch": ("v1/batch", "batch api", "batch inference", "batching"),
                "feature.streaming": ("streaming", "stream response"),
            }[claim.field]
            def own_feature(line: str) -> bool:
                plain = line.replace("**", "").replace("`", "").lstrip("-* ")
                label = plain.split(":", 1)[0]
                if ":" in plain and normalise_name(label) in {*phrases, "smarter tool calling"}:
                    return True
                for sentence in re.split(r"(?<=[.!?])\s+", plain):
                    if not any(normalise_name(phrase) in normalise_name(sentence) for phrase in phrases):
                        continue
                    stated = re.match(r"(?i)^(.+?)\s+(?:supports|offers?|provides?|has|includes?|can|is|uses?)\b",
                                      sentence)
                    if stated is None or normalise_name(stated.group(1)) in {
                        "it", "this model", "the model", *phrases,
                    } or _published_subject(stated.group(1), claim.names) is not None:
                        return True
                return False

            states: list[str] = []
            for n, line in enumerate(lines):
                if own_feature(line):
                    following = lines[n + 1] if n + 1 < len(lines) else None
                    state = _feature_state(line, phrases, following)
                    if state not in states:
                        states.append(state)
            if len(states) > 1:
                # A supported line and a not-supported line for one feature
                # conflict: neither may confirm a claim.
                states = ["partial"]
            for state in states:
                readings.append(Reading(subject=subject, value=state))
        return readings or [Reading(subject=subject, value=None)]


#: Cell or value wordings that say a feature is not offered, or only in part.
_FEATURE_NO = frozenset({
    "unsupported", "not supported", "no", "none", "not available", "unavailable",
    "n a", "na", "not applicable", "✗", "✘", "✕", "x", "-", "–", "—",
})
_FEATURE_PARTIAL = frozenset({
    "partial", "partially", "partial support", "partially supported", "limited",
    "limited support",
})
#: Negations that describe their subject ("X is not supported"): they bind to a
#: feature named before them in the clause.
_FEATURE_NO_SUBJECT = re.compile(
    r"(?i)(?:\b(?:is|are)(?:\s+not|n't)\s+(?:currently\s+)?(?:supported|available|offered)\b"
    r"|\b(?:un|not\s+)supported\b|\bunavailable\b|\bnot\s+offered\b|(?<![\w/])n/a(?![\w/]))")
#: Negations that take an object ("does not support X"): they bind to a feature
#: named after them.
_FEATURE_NO_OBJECT = re.compile(
    r"(?i)(?:\b(?:does|do|did|will|would|can|could)(?:\s+not|n't)\s+(?:currently\s+)?support\b"
    r"|\bno\s+support\s+for\b)")
_FEATURE_PARTIAL_SENTENCE = re.compile(
    r"(?i)\b(?:partial(?:ly)?\s+support(?:ed|s)?|limited\s+support|(?:only\s+)?partially)\b")
#: "not unsupported", "not unavailable": a double negative is not read.
_FEATURE_DOUBLE_NEGATIVE = re.compile(
    r"(?i)\b(?:not|isn't|aren't|never)\s+(?:un\w+|not\b)")
#: Text right before a feature that excludes it: "but not X", "except X", "without X".
_FEATURE_EXCLUDES = re.compile(
    r"(?i)\b(?:not|except|without)\s+(?:(?:support(?:s|ing)?|offer(?:s|ing)?|for)\s+)?$")
_FEATURE_CLAUSES = re.compile(r"(?i);|,|\bbut\b|\bwhile\b|\bwhereas\b")
_FEATURE_DASH = frozenset({"-", "–", "—"})


def _feature_cell(cell: str) -> str | None:
    """Classify a value cell as supported, not supported or partial."""
    plain = cell.replace("**", "").replace("`", "").strip()
    # A bracketed note after the value ("No (coming soon)") does not change it.
    unnoted = re.sub(r"\s*\([^)]*\)\s*$", "", plain).strip()
    plain = unnoted or plain
    if not plain:
        return None
    key = normalise_name(plain)
    if key in _FEATURE_NO or plain in _FEATURE_NO:
        return "not supported"
    if key in _FEATURE_PARTIAL:
        return "partial"
    return "supported"


def _clause_state(clause: str, wanted: Sequence[str], raw: Sequence[str]) -> str:
    """What one clause that names the feature says of it."""
    low = clause.casefold()
    hits = [(low.index(w), w) for w in raw if w in low]
    start, phrase = min(hits) if hits else (0, "")
    end = start + len(phrase)
    if _FEATURE_DOUBLE_NEGATIVE.search(clause):
        return "partial"
    if hits and _FEATURE_EXCLUDES.search(low[:start]):
        return "not supported"
    # "Streaming: No", "Batch API - unsupported": a value right after the name.
    tail = re.match(r"\s*[:\u2013\u2014-]\s*(\S.*)$", clause[end:]) if hits else None
    if tail and (state := _feature_cell(tail.group(1).strip().rstrip("."))) is not None:
        return state
    for match in _FEATURE_NO_SUBJECT.finditer(clause):
        if match.start() >= end and hits:
            return "not supported"
    for match in _FEATURE_NO_OBJECT.finditer(clause):
        if not hits or match.end() <= start:
            return "not supported"
    if _FEATURE_PARTIAL_SENTENCE.search(clause):
        return "partial"
    return "supported"


def _feature_state(line: str, phrases: Sequence[str], following: str | None) -> str:
    """What a line that names a feature says of it.

    A table cell or value that says unsupported, no, a cross or N/A reads as not
    supported; a dash does too when it is the only value. Partial or limited
    reads as neither. Negation binds to the feature in its own clause, not to the
    rest of the sentence. Two clauses that disagree read as partial (unreadable).
    Anything else reads as supported, as before.
    """
    plain = line.replace("**", "").replace("`", "").lstrip("-* ")
    wanted = [normalise_name(phrase) for phrase in phrases]
    raw = [phrase.casefold() for phrase in phrases]
    if "|" in plain:
        cells = [c.strip() for c in plain.strip().strip("|").split("|")]
        named = next((i for i, c in enumerate(cells)
                      if ":" not in c and any(w in normalise_name(c) for w in wanted)), None)
        if named is not None:
            values = [c for c in cells[named + 1:] if c]
            real = [c for c in values if c not in _FEATURE_DASH]
            if real:
                return _feature_cell(real[0]) or "supported"
            if values:
                return "not supported"
    states: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", plain):
        for clause in _FEATURE_CLAUSES.split(sentence):
            if any(w in normalise_name(clause) for w in wanted):
                states.append(_clause_state(clause, wanted, raw))
    if not states:
        states.append("supported")
    if len(set(states)) > 1:
        return "partial"
    if states[0] == "supported" and following is not None and len(following) <= 40 and any(
            normalise_name(plain) == w for w in wanted):
        # A bare label followed by its value on the next line.
        if (state := _feature_cell(following)) in {"not supported", "partial"}:
            return state
    return states[0]
