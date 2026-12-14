"""Model card parameter count extractor."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from decimal import Decimal

from decision.model import DETERMINISTIC, VerificationActor
from decision.normalise import NORMALISERS, normalise_document
from ..catalogue import _hf_bound_subject, _hf_json
from .hf_readme import HFParametersExtractor
from .licence_binding import _name_segments
from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading, VERIFY_AGENT, numbers_agree, parse_quantity

_ACTIVE_LABEL = r"(?:active|activated|effective)\s+(?:parameters|params)"
_TOTAL_LABEL = r"(?:number\s+of\s+)?(?:total\s+)?(?:parameters|params)"
_PARAMETER_AMOUNT = r"\d+(?:\.\d+)?\s*(?:B|billion|M|million)"
_ACTIVE_PROSE = re.compile(
    rf"(?<![\w.])(?P<amount>{_PARAMETER_AMOUNT})\s+"
    rf"(?:{_ACTIVE_LABEL}|(?:effective|activated)(?=\s*(?:\.(?=\s|$)|[;!?]|$)))",
    re.I,
)
_TOTAL_PROSE = re.compile(
    rf"(?<![\w.])(?P<amount>{_PARAMETER_AMOUNT})"
    r"(?:\s+(?:total(?:\s+parameters)?|parameters(?:\s+in\s+total)?)\b"
    r"|(?:\s*-\s*|\s+)parameter\s+(?:language\s+)?model\b)",
    re.I,
)
_ACTIVE_VALUE = re.compile(rf"^(?P<amount>{_PARAMETER_AMOUNT})(?:\s+parameters)?$", re.I)
_EFFECTIVE_VALUE = re.compile(
    rf"^(?P<amount>{_PARAMETER_AMOUNT})\s+effective(?:\s+parameters)?"
    rf"(?:\s*\({_PARAMETER_AMOUNT}\s+with\s+embeddings\))?$",
    re.I,
)
_ACTIVATED_VALUE = re.compile(rf"^(?P<amount>{_PARAMETER_AMOUNT})\s+activated$", re.I)
_ACTIVE_KEY = re.compile(rf"^{_ACTIVE_LABEL}$", re.I)
_TOTAL_KEY = re.compile(rf"^{_TOTAL_LABEL}$", re.I)
_PARAMETER_KEY_VALUE = re.compile(
    rf"^(?:-\s*)?(?P<label>{_ACTIVE_LABEL}|{_TOTAL_LABEL}):\s*(?P<value>.+)$", re.I
)
_PARAMETER_SHORTHAND = re.compile(
    rf"^(?P<total>{_PARAMETER_AMOUNT})(?:\s*-\s*|\s+)A(?P<active>{_PARAMETER_AMOUNT})$",
    re.I,
)
_CARD_WORDS = frozenset(
    {
        "active",
        "activated",
        "effective",
        "total",
        "number",
        "of",
        "parameters",
        "params",
        "property",
        "attribute",
        "spec",
        "specification",
        "value",
        "model",
        "models",
        "name",
        "overview",
        "architecture",
        "moe",
        "dense",
        "transformer",
        "embedding",
        "embeddings",
        "summary",
        "description",
        "introduction",
        "details",
        "technical",
        "specifications",
        "mixture",
        "layer",
        "layers",
        "attention",
        "hidden",
        "dimension",
        "expert",
        "experts",
        "selected",
        "shared",
        "routed",
        "token",
        "per",
        "latent",
        "mechanism",
        "activation",
        "function",
        "vision",
        "encoder",
        "composition",
        "quantization",
        "modality",
        "context",
        "length",
        "vocabulary",
        "size",
        "heads",
        "b",
        "m",
        "billion",
        "million",
        "unlike",
        "compared",
        "with",
        "the",
        "this",
        "we",
        "our",
        "it",
        "hf",
        "download",
        "benchmark",
        "metric",
        "score",
    }
)
_CARD_SPEC_FIELD = re.compile(
    r"\b(?:architecture|parameters|params|layers?|experts?|attention|dimension|vocabulary|context|"
    r"activation|encoder|quantization|modality)\b",
    re.I,
)


def _parameter_amount(text: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(B|billion|M|million)", text, re.I)
    assert match is not None
    scale = 10**9 if match[2].casefold() in {"b", "billion"} else 10**6
    return int(Decimal(match[1]) * scale)


def name_matches(text: str, name: str) -> Iterator[re.Match[str]]:
    """Where ``name`` stands whole in ``text``: its segments joined by ``-``, ``_``, ``.`` or
    spaces, case folded, and not part of a longer word, path or version. Also used by
    ``decision.proof`` (MODEL-646)."""
    pattern = r"[-_.\s]+".join(re.escape(part) for part in _name_segments(name))
    if not pattern:
        return iter(())
    return re.finditer(rf"(?<![\w./-]){pattern}(?![\w-]|\.[\w])", text, re.I)


def _card_model_mentions(text: str, names: Sequence[str]) -> list[tuple[int, int, bool]]:
    mentions = []
    boundaries = {
        "the", "this", "we", "our", "it", "and", "or", "with", "compared", "unlike",
        "for", "of", "than", "versus", "vs", "uses", "use", "has", "have", "is", "are",
        "activates", "activate", "contains", "contain", "can", "was", "were",
    }
    for name in sorted(names, key=len, reverse=True):
        for match in name_matches(text, name):
            if any(left <= match.start() < right for left, right, _ in mentions):
                continue
            left, right = match.span()
            before = re.search(r"[\w.+/-]+(?:[ \t]+[\w.+/-]+)*[ \t]+$", text[:left])
            if before:
                tokens = list(re.finditer(r"[\w.+/-]+", before[0]))
                for token in reversed(tokens):
                    if token[0].casefold() in boundaries:
                        break
                    left = before.start() + token.start()
            after = re.match(r"[ \t]+[\w.+/-]+(?:[ \t]+[\w.+/-]+)*", text[right:])
            if after:
                for token in re.finditer(r"[\w.+/-]+", after[0]):
                    if token[0].casefold() in boundaries:
                        break
                    right = match.end() + token.end()
            qualifier = re.match(r"(?:\+[\w.+/-]*|[ \t]*[\(\[][^\)\]\n]*[\)\]])+", text[right:])
            if qualifier:
                right += qualifier.end()
            prefix_qualifier = re.search(r"[\(\[][^\)\]\n]*[\)\]][ \t]*$", text[:left])
            if prefix_qualifier:
                left = prefix_qualifier.start()
            candidate = text[left:right]
            mentions.append((left, right, _published_subject(candidate, names) is not None))
    for match in re.finditer(
        r"(?<![\w./-])(?:[A-Z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*"
        r"|[a-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+"
        r"|[a-z][A-Za-z0-9_.-]*(?=\s+(?:uses|has|is|activates|contains)\b|\s*\())(?![\w-]|\.[\w])",
        text,
    ):
        if all(word in _CARD_WORDS for word in normalise_name(match[0]).split()) or any(
            left <= match.start() < right for left, right, _ in mentions
        ):
            continue
        mentions.append((match.start(), match.end(), False))
    return sorted(mentions)


def active_parameter_wording(text: str) -> tuple[str, ...]:
    """Quotes that prevent an unreadable disclosure from being filed as absence."""
    quotes = []
    for line in text.splitlines():
        plain = re.sub(r"[*`]", "", line)
        if (
            re.search(r"\b(?:active|activat(?:e|ed|es|ing|ion)|effective)\b", plain, re.I)
            and re.search(rf"\b(?:parameters|params)\b|{_PARAMETER_AMOUNT}", plain, re.I)
        ) or (
            (match := _PARAMETER_KEY_VALUE.fullmatch(plain.strip()))
            and _PARAMETER_SHORTHAND.fullmatch(match["value"])
        ):
            quotes.append(line.strip())
    return tuple(quotes)


def _scalar_parameter_match(line: str, match: re.Match[str]) -> bool:
    prefix = line[: match.start()]
    if re.search(
        r"(?:\d+(?:\.\d+)?\s*(?:B|M|billion|million)?\s*(?:[-–—/]|\b(?:to|and|or)\b)"
        r"|up to|at most|about|approximately|between)\s*$",
        prefix,
        re.I,
    ):
        return False
    suffix = line[match.end() :]
    if re.match(rf"\s*(?:[-–—/]|\bto\b)\s*{_PARAMETER_AMOUNT}", suffix, re.I):
        return False
    return re.match(
        r"\s+(?:per\s+expert|(?:during|for|in)\s+(?:prefill|decode))\b", suffix, re.I
    ) is None


class ModelCardParamsExtractor:
    """Read a subject's explicit scalar count, never a model-name suffix."""

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="model-card-params@1"
    )
    fields = frozenset({"model.parameters_active"})

    def accepts(self, text: str) -> bool:
        return bool(active_parameter_wording(text)) and _hf_json(text) is None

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
            or not page_url.endswith("/README.md")
        ):
            return []
        return self._scan(claim, text, bindings, bound_subject=subject)[0]

    def wording(self, claim: Claim, text: str) -> tuple[str, ...]:
        """Active wording scoped with the same model bindings as scalar readings."""
        return self._scan(claim, text, ())[1]

    def _scan(
        self, claim: Claim, text: str, bindings: Sequence[tuple[str, str | None]],
        *, total_only: bool = False, bound_subject: str | None = None,
    ) -> tuple[list[Reading], tuple[str, ...]]:
        subject = bound_subject or claim.names[0]
        quotes = []
        text = re.sub(
            r"<table\b.*?</table>",
            lambda m: "\n"
            + normalise_document(m[0].encode(), NORMALISERS["html-default"]).text
            + "\n",
            text,
            flags=re.I | re.S,
        )
        lines = [
            re.sub(r"[*`]", "", re.sub(r"<br\s*/?>", " ", line, flags=re.I)).strip()
            for line in text.splitlines()
        ]
        names = claim.names
        totals = {
            r.value
            for page, url in bindings
            for r in HFParametersExtractor().extract(
                replace(claim, field="model.parameters_total"),
                page,
                page_url=url,
            )
        }

        def own(cell: str) -> bool:
            return _published_subject(cell, names) is not None

        def foreign(cell: str) -> bool:
            if own(cell):
                return False
            return any(not is_own for _, _, is_own in _card_model_mentions(cell, names)) or (
                bool(re.fullmatch(r"[a-z][\w.-]*", cell))
                and not all(word in _CARD_WORDS for word in normalise_name(cell).split())
                and not own(cell)
            )

        def read_cell(label: str, value: str, published: str) -> list[Reading]:
            if total_only:
                match = _ACTIVE_VALUE.fullmatch(value) if _TOTAL_KEY.fullmatch(label) else None
                return [Reading(published, match["amount"], "parameters")] if match else []
            quotes.extend(active_parameter_wording(f"{label}: {value}"))
            match = _ACTIVE_VALUE.fullmatch(value) if _ACTIVE_KEY.fullmatch(label) else None
            if not match and (_ACTIVE_KEY.fullmatch(label) or _TOTAL_KEY.fullmatch(label)):
                match = _EFFECTIVE_VALUE.fullmatch(value) or _ACTIVATED_VALUE.fullmatch(value)
            if match:
                return [Reading(published, _parameter_amount(match["amount"]), "parameters")]
            shorthand = (
                _PARAMETER_SHORTHAND.fullmatch(value) if _TOTAL_KEY.fullmatch(label) else None
            )
            if shorthand and len(totals) == 1:
                quantity = parse_quantity(shorthand["total"], "parameters")
                if quantity and numbers_agree(next(iter(totals)), "parameters", quantity):
                    return [Reading(published, _parameter_amount(shorthand["active"]), "parameters")]
            return []

        out, heading = [], ""
        index = 0
        while index < len(lines):
            line = lines[index]
            if re.match(r"^#{1,6}\s", line):
                heading = line.lstrip("# ")
            if "|" in line:
                table = []
                while index < len(lines) and "|" in lines[index]:
                    body = (
                        lines[index].removeprefix("|").removesuffix("|")
                        if lines[index].endswith("|")
                        else lines[index]
                    )
                    cells = [cell.strip().lstrip("# ") for cell in re.split(r"(?<!\\)\|", body)]
                    if not all(re.fullmatch(r"[:\s-]*", cell) for cell in cells):
                        table.append(cells)
                    index += 1
                header = table[0] if table else []
                generic = (
                    len(header) == 2
                    and header[0].casefold() in {"property", "attribute", "spec"}
                    and header[1].casefold() == "value"
                )
                implicit = not foreign(heading) and not any(
                    foreign(row[0])
                    or (
                        not _CARD_SPEC_FIELD.search(row[0])
                        and any(foreign(cell) for cell in row[1:])
                    )
                    for row in table
                )
                model_col = next(
                    (
                        i
                        for i, cell in enumerate(header)
                        if cell.casefold() in {"model", "model name"}
                    ),
                    None,
                )
                active_col = next(
                    (i for i, cell in enumerate(header)
                     if (_TOTAL_KEY if total_only else _ACTIVE_KEY).fullmatch(cell)), None
                )
                if active_col is None and not total_only:
                    active_col = next(
                        (i for i, cell in enumerate(header) if _TOTAL_KEY.fullmatch(cell)), None
                    )
                for cells in table:
                    if (
                        model_col is not None
                        and len(cells) == len(header)
                        and own(cells[model_col])
                    ):
                        for label, value in zip(header, cells):
                            quotes.extend(active_parameter_wording(f"{label}: {value}"))
                    if (
                        model_col is not None
                        and active_col is not None
                        and len(cells) == len(header)
                    ):
                        if own(cells[model_col]):
                            out.extend(read_cell(header[active_col], cells[active_col], cells[model_col]))
                        continue
                    if not cells or not (
                        _ACTIVE_KEY.fullmatch(cells[0]) or _TOTAL_KEY.fullmatch(cells[0])
                    ):
                        continue
                    columns = [i for i, cell in enumerate(header) if i and own(cell)]
                    no_header = header[0].casefold() not in {
                        "property",
                        "attribute",
                        "spec",
                        "model",
                        "model name",
                        "",
                    }
                    if len(cells) == 2 and implicit and (generic or no_header):
                        columns = [1]
                    for column in columns:
                        if column < len(cells):
                            published = header[column] if own(header[column]) else (
                                _published_subject(heading, names) or subject
                            )
                            out.extend(read_cell(cells[0], cells[column], published))
                continue
            key_value = _PARAMETER_KEY_VALUE.fullmatch(line)
            if key_value and not foreign(heading):
                out.extend(read_cell(key_value["label"], key_value["value"],
                                     _published_subject(heading, names) or subject))
            if active_parameter_wording(line):
                for wording in re.finditer(
                    r"\b(?:active|activat(?:e|ed|es|ing|ion)|effective)\b", line, re.I
                ):
                    prefix = re.split(
                        r"[;!?]|\.(?=\s)|\b(?:while|whereas)\b",
                        line[:wording.start()],
                        flags=re.I,
                    )[-1]
                    mentions = _card_model_mentions(prefix, names)
                    if (mentions and mentions[-1][2]) or (not mentions and not foreign(heading)):
                        quotes.append(line)
                        break
            prose = _TOTAL_PROSE if total_only else _ACTIVE_PROSE
            for match in prose.finditer(line):
                if not _scalar_parameter_match(line, match):
                    continue
                prefix = re.split(
                    r"[;!?]|\.(?=\s)|\b(?:while|whereas)\b", line[: match.start()], flags=re.I
                )[-1]
                mentions = _card_model_mentions(prefix, names)
                suffix = re.split(
                    r"[,;!?)]|\.(?=\s)|\b(?:while|whereas)\b",
                    line[match.end():], flags=re.I,
                )[0]
                own_description = re.fullmatch(
                    r"\s+is\s+(?:a|an)\s+(?:(?:MoE|language)\s+)?model\s+with\s+"
                    rf"(?:{_PARAMETER_AMOUNT}\s+total\s+parameters\s+with\s+)?",
                    prefix[mentions[-1][1]:] if mentions and mentions[-1][2] else "",
                    re.I,
                )
                model_total = total_only and re.search(r"\bparameter\s+", match[0], re.I)
                if own_description or model_total:
                    before, after = index, index + 1
                    while before and lines[before - 1] and not re.match(
                        r"^(?:#{1,6}\s|[-|])", lines[before - 1]
                    ):
                        before -= 1
                    while after < len(lines) and lines[after] and not re.match(
                        r"^(?:#{1,6}\s|[-|])", lines[after]
                    ):
                        after += 1
                    clause_prefix = re.split(
                        r"[!?]|\.(?=\s)",
                        " ".join([*lines[before:index], line[:match.start()]]), flags=re.I,
                    )[-1]
                    clause_suffix = re.split(
                        r"[!?]|\.(?=\s|$)",
                        " ".join([line[match.end():], *lines[index + 1:after]]), flags=re.I,
                    )[0]
                    clause = clause_prefix + match[0] + clause_suffix
                    if any(not is_own for _, _, is_own in _card_model_mentions(clause, names)):
                        continue
                    if re.search(
                        r"\b(?:compar(?:e|ed|ing|ison)|unlike|like|versus|vs|than|"
                        r"whereas|while|similar|as\s+(?:in|with))\b", clause, re.I,
                    ):
                        continue
                    if model_total and not re.fullmatch(
                        r"\s+is\s+(?:a|an)\s+",
                        prefix[mentions[-1][1]:] if mentions and mentions[-1][2] else "",
                        re.I,
                    ):
                        continue
                if not total_only and not re.search(r"\b(?:parameters|params)\b", match[0], re.I):
                    if not own_description or not re.search(
                        rf"{_PARAMETER_AMOUNT}\s+total\s+parameters\s+with\s+$", prefix, re.I
                    ):
                        continue
                if re.search(r"\b(?:models?\s+with|compared\s+with|unlike)\b", prefix, re.I):
                    if not own_description:
                        continue
                if re.search(r"\b(?:of|compared\s+with|unlike|models?)\b", suffix, re.I):
                    continue
                if _card_model_mentions(suffix, names):
                    continue
                if mentions and mentions[-1][2]:
                    amount = match["amount"] if total_only else _parameter_amount(match["amount"])
                    left, right, _ = mentions[-1]
                    out.append(Reading(prefix[left:right], amount, "parameters"))
            index += 1
        return out, tuple(dict.fromkeys(quotes))
