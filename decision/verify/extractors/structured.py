"""Structured data, dense active-equals-total, and Mistral modality extractors."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from pydantic import JsonValue

from decision.model import DETERMINISTIC, VerificationActor
from ..catalogue import _hf_architecture_repo, _hf_bound_subject, _hf_json
from .hf_architecture import (
    DENSE_ARCHITECTURES,
    _expert_settings_block_dense,
    _hf_config,
    _nontext_tower,
    _populated_ple,
    hf_config_architecture,
)
from .hf_readme import HFParametersExtractor
from .key_value import _subject_sections
from .model_card_params import ModelCardParamsExtractor
from ..identity import normalise_name, structured_name_effort
from ..models import Claim, Reading, VERIFY_AGENT, _text, numbers_agree, parse_quantity

class MistralOutputModalitiesExtractor:
    """Mistral's exact Reasoning output label describes a feature (MODEL-396)."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="mistral-output-labels@1")
    _BOUNDARIES = frozenset({
        "features", "input", "context", "context length", "price", "pricing", "licenses",
        "license", "open weights", "speed rating", "performance rating", "status", "type",
        "version", "release date", "api names",
    })

    @staticmethod
    def bound_to(claim: Claim, kind: str | None, source_url: str | None) -> bool:
        if claim.field != "model.output_modalities" or not claim.subject.startswith("mistral/") \
                or kind != "lab_documentation" or source_url is None:
            return False
        try:
            url = urlsplit(source_url)
            return url.scheme == "https" and url.netloc == "docs.mistral.ai" \
                and url.path.startswith("/models/") and len(url.path) > len("/models/")
        except ValueError:
            return False

    @staticmethod
    def _output_value(line: str) -> str | None:
        line = re.sub(r"^[-*]\s+", "", line.strip())
        if match := re.fullmatch(r"(?i)Output\s*:\s*(.*)", line):
            return match.group(1)
        cells = [cell.strip() for cell in line.strip("| ").split("|")]
        if len(cells) == 2 and cells[0].casefold() == "output":
            return cells[1]
        return "" if line.casefold() == "output" else None

    def accepts(self, text: str) -> bool:
        return any(self._output_value(line) is not None for line in text.splitlines())

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        if claim.field != "model.output_modalities":
            return []
        sections = [(subject, lines) for subject, lines in _subject_sections(claim, text)
                    if subject is not None]
        if not sections:
            return []
        subject = sections[0][0]
        lines = [line for _, section in sections for line in section]
        blocks: list[set[str]] = []
        published: list[str] = []
        for i, line in enumerate(lines):
            value = self._output_value(line)
            if value is None:
                continue
            published.append(line)
            if not value:
                following = []
                for other in lines[i + 1:]:
                    label = normalise_name(re.split(r"[:|]", other, maxsplit=1)[0])
                    if self._output_value(other) is not None or label in self._BOUNDARIES:
                        break
                    following.append(other)
                value = ", ".join(following)
                published.extend(following)
            blocks.append({item.strip().casefold()
                           for item in re.split(r",|;|\band\b", value, flags=re.IGNORECASE)
                           if item.strip()})
        if not blocks:
            return []
        if any(block != blocks[0] for block in blocks[1:]):
            # Retain the contradictory owned statements instead of claiming absence
            # or selecting one set that a later comparison could accept.
            return [Reading(subject, "\n".join(published))]
        outputs = blocks[0] - {"reasoning"}
        return [Reading(subject, ", ".join(sorted(outputs)))]


class DenseActiveEqualsTotalExtractor:
    """Recompute an unpacked dense total only without active wording or PLE."""

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="dense-active-equals-total@1"
    )
    fields = frozenset({"model.parameters_active"})

    def accepts(self, text: str) -> bool:
        config = _hf_config(text)
        return (
            config is not None
            and hf_config_architecture(config) in DENSE_ARCHITECTURES
            and not _populated_ple(config)
            and not _nontext_tower(config)
        )

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        page_url: str | None = None,
        bindings: Sequence[tuple[str, str | None]] = (),
    ) -> list[Reading]:
        subject = _hf_bound_subject(claim, text, page_url)
        if (
            claim.field not in self.fields
            or subject is None
            or not self.accepts(text)
            or not page_url.endswith("/config.json")
        ):
            return []
        repo = _hf_architecture_repo(page_url)
        counts, cards = [], []
        for page, url in ((text, page_url), *bindings):
            if _hf_architecture_repo(url) != repo or _hf_bound_subject(claim, page, url) is None:
                continue
            if url.endswith("/README.md") and _hf_json(page) is None:
                cards.append(page)
                if ModelCardParamsExtractor().wording(claim, page):
                    return []
            config = _hf_config(page)
            if config is not None:
                if (
                    _expert_settings_block_dense(config)
                    or _populated_ple(config)
                    or _nontext_tower(config)
                ):
                    return []
                architecture = hf_config_architecture(config)
                if architecture is not None and architecture not in DENSE_ARCHITECTURES:
                    return []
            total = HFParametersExtractor().extract(
                replace(claim, field="model.parameters_total"),
                page,
                page_url=url,
            )
            if total:
                dtypes = _hf_json(page)["safetensors"].get("parameters")
                if (
                    not isinstance(dtypes, Mapping)
                    or not dtypes
                    or set(dtypes) - {"BF16", "F16", "F32"}
                ):
                    return []
                counts.extend(reading.value for reading in total)
        if not cards or not counts or len(set(counts)) != 1:
            return []
        for card in cards:
            totals = ModelCardParamsExtractor()._scan(claim, card, (), total_only=True)[0]
            for reading in totals:
                quantity = parse_quantity(reading.value, "parameters")
                if quantity is None or not numbers_agree(counts[0], "parameters", quantity):
                    return []
        return [Reading(subject, counts[0], "parameters")]


class StructuredDataExtractor:
    """Read retained JSON or CSV board snapshots with one row per model."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="structured-row-match@1")
    _SUBJECTS = ("model", "model name", "model version", "model display", "name")
    _UNITS = {
        "rating": "Arena score (Elo scale)",
        "mean score": "fraction",
        "mean task": "fraction",
        "retrieval": "fraction",
        "reranking": "fraction",
        "accuracy": "percent",
        "pass at 1": "percent",
        "resolve rate": "percent",
    }

    @staticmethod
    def _rows(text: str) -> list[Mapping[str, Any]] | None:
        try:
            data = json.loads(text)
        except ValueError:
            first = text.splitlines()[0] if text.splitlines() else ""
            headers = {normalise_name(cell) for cell in first.split(",")}
            if not headers.intersection(StructuredDataExtractor._SUBJECTS):
                return None
            try:
                rows = list(csv.DictReader(io.StringIO(text)))
            except (csv.Error, UnicodeError):
                return None
            return rows or None
        if isinstance(data, Mapping) and isinstance(data.get("rows"), list):
            read_date = data.get("read_date")
            return [
                {**row, "_snapshot_read_date": read_date}
                for row in data["rows"]
                if isinstance(row, Mapping)
            ]
        if isinstance(data, list):
            return [row for row in data if isinstance(row, Mapping)]
        return None

    def accepts(self, text: str) -> bool:
        return self._rows(text) is not None

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        rows = self._rows(text) or []
        label = claim.label or claim.field
        out = []
        for row in rows:
            normal = {normalise_name(str(key)): value for key, value in row.items()}
            subject = next((normal.get(key) for key in self._SUBJECTS if normal.get(key)), None)
            value = normal.get(normalise_name(label))
            composite = isinstance(claim.value, dict) and "score" in claim.value
            flags = []
            if normal.get("deprecated") is True:
                flags.append("deprecated")
            if normal.get("release warning") is True:
                flags.append("contamination_warning")
            if subject is None or (value is None and not (composite and flags)):
                continue
            effort = normal.get("reasoning effort") or normal.get("effort")
            if effort is None:
                # Only the card's own names decide; a claim without them (a legacy
                # queue line) reads the subject exactly as before MODEL-568.
                effort = structured_name_effort(str(subject), claim.registered_names or ())
            date_ = next((normal.get(key) for key in (
                "date", "leaderboard publish date", "started at", "snapshot read date",
                "release date",
            ) if normal.get(key)), None)
            if date_ is not None:
                date_ = str(date_).split("T", 1)[0]
            harness = "unregistered" if normal.get("agent") or normal.get("harness") else None
            reading_value: JsonValue = str(value) if value is not None else None
            if composite:
                lower = normal.get("rating lower")
                upper = normal.get("rating upper")
                interval = [lower, upper] if lower is not None and upper is not None else None
                count = normal.get("vote count", normal.get("n"))
                reading_value = {
                    **({"score": str(value)} if value is not None else {}),
                    **({"interval": interval} if interval is not None else {}),
                    **({"n": count} if count is not None else {}),
                    **({"quality_flags": flags} if flags else {}),
                }
            out.append(Reading(
                subject=str(subject),
                value=reading_value,
                unit=self._UNITS.get(normalise_name(label)),
                conditions={"effort": _text(effort),
                            "harness": harness, "date": _text(date_)},
            ))
        return out
