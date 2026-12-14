"""Hugging Face README spec and parameter extractors."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence

from decision.model import DETERMINISTIC, VerificationActor
from ..catalogue import _hf_architecture_repo, _hf_bound_subject, _hf_json, _hf_readme_url
from .key_value import _HTML_TAG
from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading, VERIFY_AGENT

#: README labels that name the context window, in a two-column table, a bullet or a row header.
#: Only labels that mean the context length itself. "Max tokens", "max input tokens" and
#: "max sequence length" name an input or generation limit and are not read (MODEL-558 review).
_HF_CONTEXT_LABELS = frozenset({
    "context length", "context window", "context size", "max context length",
    "maximum context length",
})
#: A column header of a per-model table that names the window: the same labels.
_HF_CONTEXT_COLUMNS = _HF_CONTEXT_LABELS
#: An exact token count: digits, thousands separators, an optional ``tokens``. No K or M:
#: "256K" is 256,000 or 262,144, and a reader does not choose.
_HF_EXACT_TOKENS = re.compile(r"^(\d{1,3}(?:,\d{3})+|\d+)(?:\s*tokens?)?$", re.I)
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_ROW = re.compile(r"(?is)<tr\b[^>]*>(.*?)</tr>")
_HTML_CELL = re.compile(r"(?is)<t[dh]\b[^>]*>(.*?)</t[dh]>")


def _plain_cell(cell: str) -> str:
    text = _MD_LINK.sub(r"\1", html.unescape(_HTML_TAG.sub(" ", cell)))
    return re.sub(r"\s+", " ", text.replace("**", "").replace("`", "")).strip()


def _exact_tokens(cell: str) -> int | None:
    match = _HF_EXACT_TOKENS.match(_plain_cell(cell))
    return int(match.group(1).replace(",", "")) if match else None


def hf_readme_context_cells(text: str, names: Sequence[str]) -> list[str]:
    """Every value cell a README gives the context window under, for the subject.

    Two-column markdown rows (``| **Context Length** | 256K |``), ``- Label: value`` bullets and
    two-cell HTML rows are about the README's own model. A per-model table counts only in the row
    whose ``Model`` cell is the subject. The cells are returned as written.
    """
    cells: list[str] = []
    lines = text.splitlines()
    header: list[str] | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            header = None
            bullet = re.match(r"^[-*]\s+(.+?)\s*:\s+(.+)$", stripped)
            if bullet and normalise_name(_plain_cell(bullet.group(1))) in _HF_CONTEXT_LABELS:
                cells.append(bullet.group(2))
            continue
        row = [_plain_cell(cell) for cell in stripped.strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in row if cell):
            continue
        names_row = [normalise_name(cell) for cell in row]
        if header is None:
            header = names_row
            if len(row) == 2 and names_row[0] in _HF_CONTEXT_LABELS:
                cells.append(row[1])
            continue
        if len(row) == 2 and len(header) == 2 and names_row[0] in _HF_CONTEXT_LABELS:
            cells.append(row[1])
        elif "model" in header and len(row) == len(header):
            model_col = header.index("model")
            if _published_subject(row[model_col], names) is not None:
                cells.extend(row[i] for i, name in enumerate(header) if name in _HF_CONTEXT_COLUMNS)
    for block in _HTML_ROW.findall(text):
        row = [_plain_cell(cell) for cell in _HTML_CELL.findall(block)]
        if len(row) == 2 and normalise_name(row[0]) in _HF_CONTEXT_LABELS:
            cells.append(row[1])
    return cells


class HFReadmeSpecExtractor:
    """``model.context_window`` from a Hub README's spec tables (MODEL-558).

    Reads ``hf_readme_context_cells`` for the subject's own README. Every cell must be an exact
    token count and all of them one number; an abbreviated count ("256K", "1M"), a cell that is
    not a number, or two different numbers is no reading.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="hf-readme-spec@1")
    fields = frozenset({"model.context_window"})

    def bound_to(self, claim: Claim, source_url: str | None) -> bool:
        return claim.field in self.fields and _hf_readme_url(source_url)

    def accepts(self, text: str) -> bool:
        return bool(text.strip())

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        if not self.bound_to(claim, page_url):
            return []
        subject = _hf_bound_subject(claim, text, page_url)
        cells = hf_readme_context_cells(text, claim.names)
        values = {_exact_tokens(cell) for cell in cells}
        if subject is None or not cells or None in values or len(values) != 1:
            return []
        return [Reading(subject, str(values.pop()), claim.unit)]


def _hf_parameters(text: str) -> int | None:
    data = _hf_json(text)
    if data is None or not isinstance(data.get("id"), str):
        return None
    tensors = data.get("safetensors")
    if not isinstance(tensors, Mapping):
        return None
    counts = tensors.get("parameters")
    if isinstance(counts, Mapping) and counts:
        if any(type(n) is not int or n < 0 for n in counts.values()):
            return None
        total = sum(counts.values())
    else:
        total = tensors.get("total")
    return total if type(total) is int and total > 0 else None


class HFParametersExtractor:
    """Read the HF API tensor census, preferring per-dtype counts to index totals."""

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="hf-safetensors@1"
    )
    fields = frozenset({"model.parameters_total"})

    def accepts(self, text: str) -> bool:
        return _hf_parameters(text) is not None

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        page_url: str | None = None,
        bindings: Sequence[tuple[str, str | None]] = (),
    ) -> list[Reading]:
        subject = _hf_bound_subject(claim, text, page_url)
        value = _hf_parameters(text)
        if (
            claim.field not in self.fields
            or subject is None
            or value is None
            or "/api/models/" not in page_url
        ):
            return []
        data = _hf_json(text)
        if (
            data is None
            or data["id"].casefold() != "/".join(_hf_architecture_repo(page_url)).casefold()
        ):
            return []
        return [Reading(subject, value, "parameters")]
