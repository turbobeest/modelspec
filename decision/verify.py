"""Two-key verification and quarantine (MODEL-140; design §5, "Two keys").

The agent that collects a value never verifies it. A verifier re-reads the
value from the cited region of the retained source copy, with its own
extractor, and compares:

- the **model identity** in the region is the subject, not a sibling variant
  ("GPT-6 Sol" is not "GPT-6 Astra"; "Nimbus 3 (max effort)" is Nimbus 3 at
  max effort, never at default);
- the **value** agrees after unit normalisation, within ``TOLERANCE_RULE``;
- the **unit** is the one the collector filed;
- the **conditions** (effort, harness, date) are the ones the source states.

Extractors are pluggable. The deterministic ones (``TableExtractor``,
``KeyValueExtractor``, ``CanonicalLicenceExtractor``) always run before any
other; ``LLMExtractor`` reads
prose through an injected completion function, so nothing here calls a model
or the network on its own: ``claude_extractor`` (Claude Sonnet, via the Claude
CLI) and ``mistral_extractor`` (Mistral Large, via ollama) are the two wired
readers. ``LicenceExtractor`` reads a ``licence.*`` claim through that same
completion function, and only from a source kind the facet permits.
``CanonicalLicenceExtractor`` reads a canonical MIT or Apache-2.0
``licence_text`` first, and the licence reader is not asked about a text it
accepts. ``LicenceTermsExtractor`` reads registered operative-sentence hashes
before the completion reader. It does not infer silence from prose. Other
cited regions are binding pages, not readings. Deterministic extractors
still read a ``licence_text`` source for every other claim. An absence
verifies only from a source kind the facet permits; a ``licence.*`` absence
needs that kind explicitly. A region of another kind is a ``source_kind``
mismatch only when the claim cites no permitted kind. When every permitted
region has no extractor, or every one raises ``ExtractorError``, the claim
is skipped. Each extractor's actor (agent, model family,
method) is the verifier the log records. Two keys means another model family
(MODEL-159): a reader from the collector's family is never asked, and a
same-family ``verified`` already in the log does not count
(``Verification.counts``).

Outcomes are ``verified``, ``mismatch`` (with a structured diff), ``cited``
(source policy forbids retained bytes; no Verification is logged) and
``unreachable`` (the copy, source or region is missing). A claim no
independent extractor could read is ``skipped``: nothing is logged and it
stays queued. ``StoredRegions`` can be asked to treat a copy that this cache
does not hold as that same ``skipped``, with reason
``no retained copy in this cache: <source>#<region>``. The default does not:
an absent copy stays ``unreachable`` and is logged. Anything whose latest
logged outcome is not ``verified``, and anything never verified, is
**quarantined**.

Files, under ``verification/`` at the repository root:

- ``log.jsonl``: the verification log, append-only, one
  ``decision.model.Verification`` per line. The latest counting outcome per
  target and checked value wins: latest ``date``, and on a tie the later line
  (the rule ``decision.snapshot`` applies when it reads
  ``verification/log.jsonl``).
- ``queue/events.jsonl``: append-only work queue. A collector files a claim
  (``collected``), change detection re-queues one (``changed``), a run records
  what it checked (``checked``). Mismatched and unreachable targets stay listed
  by ``Queue.recrawl_requests`` until a collector files them again.

Both logs rotate by month (MODEL-599, ``decision.log_segments``): the files above are frozen
as segment 0, appends go to ``log-YYYY-MM.jsonl`` and ``queue/events-YYYY-MM.jsonl`` by the UTC
month of the write, and readers see the legacy file, then the segments in name order, as one log.

Refs from ``decision.sources`` (``Citation.ref``, ``RecheckReport.requeue``)
are ``"fact:<id>"`` or ``"evidence:<id>"``.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import re
import subprocess
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urljoin, urlsplit

import yaml
from pydantic import JsonValue, ValidationError

from decision.cited_change import (  # noqa: F401  (the cite-only value-change gate, MODEL-531)
    CitedChange, cited_change, reread, reread_required,
)
from decision.derived_recompute import (
    RECOMPUTE,
    RecomputeRefusedError,
    is_derived_facet,
    recompute,
)
from decision.fact_state import is_state
from decision.licence_rules import (
    LICENCE_CONDITION_RULE,
    LICENCE_READING_RULES,
    licence_reading_rule,
)
from decision.model import (
    DETERMINISTIC,
    SourceRef,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
    evidence_verification_value,
    fact_verification_value,
    unordered_facet,
    verification_value_hash,
)
from decision.normalise import (
    NORMALISERS,
    Document,
    Locator,
    RuleSet,
    UnsupportedContentError,
    normalise_document,
    select_region,
)
from decision.perplexity_faq import PerplexityFaqExtractor
from decision.registry import UNREGISTERED
from decision.registry import default as default_registry
from decision.retention import cite_only_origin_status, cite_only_status, record_origin_status
from decision.sources import CopyStore, RecheckReport, Source, load_sources
from decision.units import _MAGNITUDE, UNITS, unit_id
from decision.xai_matrix import (
    XAI_MATRIX_TEMPLATES,
    TemplateDriftError,
    XaiMatrixTemplate,
    document_sha256,
    read_matrix,
)
from schema import private_errors
from schema.enums import ArchitectureType

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIRECTORY = REPO_ROOT / "verification"
#: The tree whose ``models/`` cards name catalogue IDs; ``None`` is ``REPO_ROOT``.
_CATALOGUE_ROOT: ContextVar[Path | None] = ContextVar("catalogue_root", default=None)
#: Cards that resolve a ``models_covered`` name the public cards do not hold (MODEL-608).
_FALLBACK_CATALOGUE: ContextVar[Path | None] = ContextVar("fallback_catalogue", default=None)


@contextmanager
def _catalogue_root(root: Path | None) -> Iterator[None]:
    token = _CATALOGUE_ROOT.set(root)
    try:
        yield
    finally:
        _CATALOGUE_ROOT.reset(token)


@contextmanager
def fallback_catalogue(root: Path | None) -> Iterator[None]:
    """Resolve published ``models_covered`` names the public cards lack against the
    cards under ``root`` (MODEL-608).

    The nightly checks a private correction with this: it can name catalogue IDs that
    only the private cards hold, which the public cards would drop from the reading,
    so the correction could never be supported. A name the public cards know keeps its
    public match, and nothing else (subject binding, README lookups) changes."""
    token = _FALLBACK_CATALOGUE.set(root)
    try:
        yield
    finally:
        _FALLBACK_CATALOGUE.reset(token)

Outcome = Literal["verified", "mismatch", "unreachable", "skipped", "cited"]
#: ``decision.cited_change.cited_change`` returns "cited_change" (a value written as cited,
#: Jamie 2026-11-22) or "refused"; ``verify`` itself never produces either.
CONDITION_KEYS = ("effort", "harness", "date", "effective_from", "effective_until")

# --- claims --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Claim:
    """One value as a collector filed it, with what the verifier needs to re-read it.

    ``names`` are the names the subject is published under, taken from the
    catalogue, never from the collector's own label for the row: that label is
    what a copied-score error gets wrong. ``label`` is the column or key the value
    sits under in the source (default: ``field`` with underscores as spaces).
    ``unit`` is a unit ID (``UNITS``); ``None`` means the base unit of whatever
    dimension the source states. ``conditions`` holds ``effort``, ``harness`` and
    ``date`` as the collector filed them. ``base_model`` is the card's
    ``lineage.base_model`` when the subject is a fine-tune. It is empty when
    the card names no base.
    """

    target: TargetRef
    subject: str
    names: tuple[str, ...]
    field: str
    value: JsonValue
    collector: VerificationActor
    sources: tuple[SourceRef, ...]
    unit: str | None = None
    label: str | None = None
    conditions: Mapping[str, str | None] = field(default_factory=dict)
    base_model: str | None = None
    #: The filed fact's state (``not_disclosed``, ``requires_contract``...); ``None`` when unknown.
    state: str | None = None
    #: The card's own registered names and aliases, for the effort-word test
    #: (``effort_word_is_name``, MODEL-568). Never the board label being read.
    #: ``None`` (a legacy queue line) keeps the old effort reading.
    registered_names: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not self.names:
            raise ValueError(f"{self.target.id}: a claim needs the subject's published names")
        if not self.sources:
            raise ValueError(f"{self.target.id}: a claim needs at least one source")
        unknown = set(self.conditions) - set(CONDITION_KEYS)
        if unknown:
            raise ValueError(f"{self.target.id}: unknown conditions {sorted(unknown)}")

    @classmethod
    def from_evidence(cls, evidence: Any, *, names: Sequence[str],
                      collector: VerificationActor, label: str | None = None) -> Claim:
        """A claim for a ``decision.model.Evidence`` row with an ID, subject and sources."""
        if evidence.id is None or evidence.subject is None:
            raise ValueError("evidence needs an ID and a subject to be verified")
        return cls(
            target=TargetRef(kind="evidence", id=evidence.id),
            subject=evidence.subject.id,
            names=tuple(names),
            field=evidence.benchmark_id,
            label=label,
            value=evidence_verification_value(evidence),
            unit=evidence.unit,
            conditions={"effort": evidence.effort, "harness": evidence.harness,
                        "date": evidence.evidence_date},
            collector=collector,
            sources=tuple(evidence.sources),
        )

    @classmethod
    def from_fact(cls, fact: Any, *, names: Sequence[str], collector: VerificationActor,
                  unit: str | None = None, label: str | None = None,
                  base_model: str | None = None) -> Claim:
        """A claim for a filed ``Fact``; ``unit`` is its facet's unit.

        A scoped source region can also confirm ``not_disclosed`` or
        ``requires_contract`` by naming the subject while omitting the facet.
        ``unknown`` is not a filed value and cannot be verified.
        """
        if is_state(fact.state, "unknown"):
            raise ValueError(f"{fact.id}: an unknown fact has no value to verify")
        return cls(
            target=TargetRef(kind="fact", id=fact.id),
            subject=fact.subject.id,
            names=tuple(names),
            field=fact.facet,
            label=label,
            value=fact.value,
            unit=unit,
            collector=collector,
            sources=tuple(fact.sources),
            base_model=base_model or None,
            state=getattr(fact, "state", None),
            conditions={key: getattr(fact, key).isoformat() if getattr(fact, key) else None
                        for key in ("effective_from", "effective_until")}
            if fact.effective_from or fact.effective_until else {},
        )

    def to_dict(self) -> dict[str, Any]:
        data = {
            "target": self.target.model_dump(),
            "subject": self.subject,
            "names": list(self.names),
            "field": self.field,
            "label": self.label,
            "value": self.value,
            "unit": self.unit,
            "conditions": dict(self.conditions),
            "collector": self.collector.model_dump(),
            "sources": [s.model_dump(mode="json") for s in self.sources],
        }
        if self.base_model:
            data["base_model"] = self.base_model
        if self.state:
            data["state"] = self.state
        if self.registered_names is not None:
            data["registered_names"] = list(self.registered_names)
        return data

    def same_as(self, other: Claim | None) -> bool:
        """Equal ignoring ``state``, which claims queued before it existed lack."""
        return other is not None and replace(self, state=None) == replace(other, state=None)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Claim:
        return cls(
            target=TargetRef.model_validate(data["target"]),
            subject=data["subject"],
            names=tuple(data["names"]),
            field=data["field"],
            label=data.get("label"),
            value=data["value"],
            unit=data.get("unit"),
            conditions=data.get("conditions") or {},
            collector=VerificationActor.model_validate(data["collector"]),
            sources=tuple(SourceRef.model_validate(s) for s in data["sources"]),
            base_model=data.get("base_model") or None,
            state=data.get("state") or None,
            registered_names=(None if data.get("registered_names") is None
                              else tuple(data["registered_names"])),
        )


def target_ref(ref: str | TargetRef) -> TargetRef:
    """``"fact:<id>"`` or ``"evidence:<id>"`` as a ``TargetRef``."""
    if isinstance(ref, TargetRef):
        return ref
    kind, sep, id_ = ref.partition(":")
    if not sep or kind not in ("fact", "evidence") or not id_:
        raise ValueError(f"not a verification ref (fact:<id> or evidence:<id>): {ref!r}")
    return TargetRef(kind=kind, id=id_)


def _key(target: TargetRef) -> tuple[str, str]:
    return (target.kind, target.id)


def dated_price_claim(claim: Claim) -> bool:
    return any(claim.conditions.get(key) is not None
               for key in ("effective_from", "effective_until"))


def claim_verification_value(claim: Claim) -> JsonValue:
    return fact_verification_value({"value": claim.value, **{
        key: claim.conditions.get(key) for key in ("effective_from", "effective_until")}})


# --- units and numbers ---------------------------------------------------------------------------



@dataclass(frozen=True)
class Quantity:
    number: int | float
    unit: str | None
    #: Decimal places as written: the precision the rounding tolerance uses.
    decimals: int
    #: The number as the source wrote it.
    text: str

    def show(self) -> str:
        return f"{self.text} {self.unit}" if self.unit else self.text


_NUMBER = re.compile(
    r"^\s*(?P<cur>\$|usd\s)?\s*(?P<num>[-+]?\d[\d,]*(?:\.\d+)?)\s*(?P<rest>.*?)\s*$",
    re.IGNORECASE,
)


def parse_quantity(text: str | None, hint: str | None = None) -> Quantity | None:
    """A number and its unit from a cell ("71.2%", "400K tokens", "$2.50 / 1M tokens").

    ``hint`` is the unit a column header states; a bare magnitude ("400K") scales it.
    """
    if text is None:
        return None
    text = text.replace(r"\$", "$")
    text = re.sub(r"(?i)^\s*(?:up to|about|approximately)\s+", "", text)
    m = _NUMBER.match(text)
    if not m:
        return None
    raw = m.group("num").replace(",", "")
    number: int | float = float(raw) if "." in raw else int(raw)
    decimals = len(raw.partition(".")[2])
    rest = m.group("rest")
    if m.group("cur"):
        hinted = unit_id(hint)
        if not rest and hinted and hinted.startswith("usd_per_"):
            spelled = hinted
        elif not rest and hinted in {"k_tokens", "m_tokens"}:
            magnitude = "1k" if hinted == "k_tokens" else "1m"
            spelled = f"usd/{magnitude} tokens"
        else:
            spelled = "usd" + rest
    elif not rest:
        spelled = hint
    elif rest.casefold() in _MAGNITUDE and hint:
        spelled = f"{rest} {hint}"
    else:
        spelled = rest
    return Quantity(number, unit_id(spelled), decimals, m.group("num"))


def _decimals(value: int | float) -> int:
    if isinstance(value, int):
        return 0
    exponent = Decimal(repr(value)).as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


TOLERANCE_RULE = (
    "Both values are converted to the base unit of their dimension. They agree when "
    "|claimed - found| <= 0.5 * max(ulp_claimed, ulp_found) + 1e-9 * max(|claimed|, |found|), "
    "where a value's ulp is one unit in its last written decimal place, in the base unit: "
    "a value rounded to the other's precision agrees, and nothing else does."
)


def numbers_agree(claimed: int | float, claimed_unit: str | None, found: Quantity) -> bool:
    """Whether ``claimed`` (in ``claimed_unit``) agrees with ``found``; see ``TOLERANCE_RULE``."""
    found_dim, found_factor = UNITS.get(found.unit or "", (found.unit, 1.0))
    claimed_unit = unit_id(claimed_unit)
    if claimed_unit is None:
        claimed_dim, claimed_factor = found_dim, 1.0
    else:
        claimed_dim, claimed_factor = UNITS.get(claimed_unit, (claimed_unit, 1.0))
    if claimed_dim != found_dim:
        return False
    a, b = claimed * claimed_factor, found.number * found_factor
    ulp = max(10.0 ** -_decimals(claimed) * claimed_factor, 10.0 ** -found.decimals * found_factor)
    return abs(a - b) <= 0.5 * ulp + 1e-9 * max(abs(a), abs(b))


# --- identity and conditions ---------------------------------------------------------------------

EFFORT_LEVELS = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max", "maximum", "default"})
_EFFORT_ALIASES = {"maximum": "max", "standard": "default"}
_QUALIFIER = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")
_EFFORT_QUALIFIER = re.compile(
    r"^(?:(?:(?:reasoning|thinking)\s+)?effort\s*[:=]?\s*)?(\w+)"
    r"(?:\s+(?:(?:reasoning|thinking)\s+)?effort)?$")
#: A level named inside a longer phrase: "adaptive thinking at max effort".
_EFFORT_IN_PHRASE = re.compile(r"\b(\w+)\s+(?:(?:reasoning|thinking)\s+)?effort\b")
#: A phrase with a negation in it ("without adaptive thinking at max effort")
#: names no level: which words it negates is not decided here.
_NEGATION = re.compile(
    r"\b(no|not|without|non|never|except|excluding|unlike|rather than|instead of|other than)\b")


def normalise_name(name: str) -> str:
    return re.sub(r"[^0-9a-z]+", " ", name.casefold()).strip()


#: Effort words ``structured_name_effort`` reads. A hyphenated slug is not in this set.
_COMPOUND_EFFORT = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


def _compound_token(part: str) -> bool:
    token = part.casefold()
    if token in _COMPOUND_EFFORT or token == "thinking":
        return True
    if re.fullmatch(r"\d+k", token):
        return True
    return re.fullmatch(r"\d{8}", part) is not None


def _compound_parts(qualifier: str) -> list[str] | None:
    """Tokens inside one compound qualifier, or None when the paren is not one.

    A compound qualifier is a comma- or space-separated list of at least two
    tokens. Each token is an effort word, ``Thinking``, a context size such as
    ``32K``, or an eight-digit date. ``Thinking`` counts only with a context
    size. A single effort word is not compound: ``(High)`` stays the old split.
    """
    parts = [part for part in re.split(r"[\s,]+", qualifier.strip()) if part]
    if len(parts) < 2 or not all(_compound_token(part) for part in parts):
        return None
    thinking = any(part.casefold() == "thinking" for part in parts)
    sized = any(re.fullmatch(r"\d+k", part.casefold()) for part in parts)
    if thinking and not sized:
        return None
    return parts


def _compound_qualifier(text: str) -> str | None:
    """The inside of the one compound parenthesis, or None."""
    groups = _QUALIFIER.findall(text)
    if len(groups) != 1 or _compound_parts(groups[0]) is None:
        return None
    return groups[0]


def _effort_word_in_compound(qualifier: str) -> str | None:
    """The one effort word in a compound qualifier, canonical, or None.

    ``Thinking`` is not an effort word. Two effort words is not one level.
    """
    parts = _compound_parts(qualifier)
    if parts is None:
        return None
    levels = [
        _EFFORT_ALIASES.get(part.casefold(), part.casefold())
        for part in parts
        if part.casefold() in _COMPOUND_EFFORT
    ]
    if len(levels) != 1:
        return None
    return levels[0]


def _compound_effort_stays_in_identity(text: str) -> bool:
    """True when a compound parenthesis names an effort and the tokens stay."""
    qualifier = _compound_qualifier(text)
    return qualifier is not None and _effort_word_in_compound(qualifier) is not None


def _ordered_tokens(text: str) -> tuple[str, ...]:
    return tuple(normalise_name(text.replace("+", " plus ")).split())


def _valid_date_token(token: str) -> bool:
    """An eight-digit token that is a real calendar date, YYYYMMDD."""
    if not re.fullmatch(r"\d{8}", token):
        return False
    try:
        date(int(token[:4]), int(token[4:6]), int(token[6:]))
    except ValueError:
        return False
    return True


def _compound_identity(text: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Ordered name tokens and the qualifier multiset, or None.

    A display name has exactly one compound parenthesis. Tokens outside it are
    the name, in order. Tokens inside it are the qualifier, as a multiset. The
    parenthesis must hold exactly one valid calendar date.

    A slug has no parenthesis. It must hold exactly one eight-digit token that
    is a valid calendar date. The slug is cut at that date: tokens before it
    are the name, in order. Tokens after it, plus the date, are the qualifier
    multiset. An effort word, ``thinking``, a size or a non-date eight-digit
    token before the date stays in the name.
    """
    qualifier = _compound_qualifier(text)
    if qualifier is not None:
        name = _ordered_tokens(_QUALIFIER.sub(" ", text, count=1))
        qual = _ordered_tokens(qualifier)
        if not name or sum(_valid_date_token(t) for t in qual) != 1:
            return None
        return name, tuple(sorted(qual))
    if "(" in text or ")" in text:
        return None
    tokens = _ordered_tokens(text)
    dates = [i for i, token in enumerate(tokens) if _valid_date_token(token)]
    if len(dates) != 1 or dates[0] == 0:
        return None
    cut = dates[0]
    return tokens[:cut], tuple(sorted(tokens[cut:]))


def _published_subject(published: str, names: Sequence[str]) -> str | None:
    """Match a whole published name to a registered name, retaining its spelling.

    A plus sign distinguishes plans such as Pro and Pro+. It is part of their
    identity even though other presentation punctuation is interchangeable.
    Callers parse a subject cell or title before passing it here, never a page.
    """
    identity = normalise_name(published.replace("+", " plus "))
    if identity and any(identity == normalise_name(name.replace("+", " plus "))
                        for name in names):
        return published.strip()
    return None


def _batch_subject(published: str, names: Sequence[str]) -> str | None:
    """A batch billing qualifier is separate from the complete model identity."""
    matched = re.fullmatch(r"(?i)(.+?)\s+\(batch\)", published.strip())
    if matched and _published_subject(matched.group(1), names):
        return published.strip()
    return None


def split_model_cell(cell: str) -> tuple[str, str | None]:
    """A model cell as (normalised identity, effort named in it, or ``None``).

    Only an effort qualifier is split off: "GPT-6 Sol (max effort)" is GPT-6 Sol at
    max effort, but "GPT-6 Sol (thinking)" stays a different identity.
    A compound parenthesis names its effort word and keeps every token, High
    included, in the identity. ``Thinking 16K`` is not an effort level.
    """
    effort = None

    def take(m: re.Match[str]) -> str:
        nonlocal effort
        raw = m.group(1).strip()
        q = _EFFORT_QUALIFIER.match(raw.casefold())
        if q and q.group(1) in EFFORT_LEVELS:
            effort = _EFFORT_ALIASES.get(q.group(1), q.group(1))
            return " "
        named = _effort_word_in_compound(raw)
        if named is not None and effort is None:
            effort = named
        return m.group(0)

    return normalise_name(_QUALIFIER.sub(take, cell)), effort


def _effort_levels_in(text: str) -> set[str]:
    """The effort levels ``text`` names as an effort: "max effort", "high reasoning effort"."""
    text = text.casefold()
    if _NEGATION.search(text):
        return set()
    return {_EFFORT_ALIASES.get(level, level)
            for level in _EFFORT_IN_PHRASE.findall(text) if level in EFFORT_LEVELS}


def _condition(key: str, value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    s = str(value).strip().casefold()
    if key == "effort":
        # "max effort", "maximum thinking effort": the level, as a table cell would give it.
        q = _EFFORT_QUALIFIER.match(s)
        if q and q.group(1) in EFFORT_LEVELS:
            s = q.group(1)
        else:
            # A caption's phrase names one level; a phrase naming two stays as written.
            named = _effort_levels_in(s)
            if len(named) == 1:
                s = named.pop()
        return _EFFORT_ALIASES.get(s, s)
    if key == "date":
        parsed = _parse_date(str(value).strip())
        return parsed.isoformat() if parsed else s
    return s


#: Effort inside a subject cell. A hyphen is not a separator.
_STRUCTURED_NAME_EFFORT = re.compile(
    r"(?:[_\s\(\[])(minimal|low|medium|high|xhigh|max)(?:\)|\]|$)",
    re.IGNORECASE,
)


def structured_name_effort(name: str, names: Sequence[str] = ()) -> str | None:
    """Effort the structured reader finds in a subject, or None.

    ``Example Model (High)`` names ``High``. ``example-model-high`` names none.
    ``names`` are the card's registered names: a last word that belongs to one
    of them is the name, not an effort (``effort_word_is_name``, MODEL-568).
    """
    match = _STRUCTURED_NAME_EFFORT.search(str(name))
    if match is None or effort_word_is_name(str(name), names):
        return None
    return match.group(1)


#: A plain trailing effort word: a space after a letter or digit. A separator
#: form, " - Max", "_max", "-max" or "(Max)", is always an effort label.
_SPACED_LAST_WORD = re.compile(
    r"(?<=[^\W_])\s+(minimal|low|medium|high|xhigh|max)\s*$", re.IGNORECASE)


def effort_word_is_name(subject: str, names: Sequence[str]) -> bool:
    """True when the effort word that ends ``subject`` is part of a registered name.

    "Mistral Medium" is a model, not Mistral at medium effort (MODEL-568). The
    word belongs to the name when ``subject`` spells one of ``names`` (or the
    first words of one, "Mistral Medium" of "Mistral Medium (latest)") and the
    subject without the word is none of them. "Example Model high" for a card
    named "Example Model" still names ``high``. Only a plain trailing word counts:
    "(High)", "_high", "-high" and " - High" are read as before. ``names`` are
    the card's own registered names and aliases, never the label being read.
    """
    match = _SPACED_LAST_WORD.search(subject)
    if match is None or not names:
        return False

    def tokens(text: str) -> tuple[str, ...]:
        return tuple(normalise_name(text.replace("+", " plus ")).split())

    whole, stem = tokens(subject), tokens(subject[:match.start()])
    registered = {tokens(name) for name in names} - {()}
    if not stem or stem in registered:
        return False
    return any(name[:len(whole)] == whole for name in registered)


_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y/%m/%d")


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


# --- extractors ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """One value an extractor found in a region, as written there."""

    subject: str | None
    value: JsonValue
    unit: str | None = None
    conditions: Mapping[str, str | None] = field(default_factory=dict)


class ExtractorError(Exception):
    """The extractor could not read the region: not evidence that a value is absent."""


class Extractor(Protocol):
    """Reads values from a cited region. ``actor`` is the verifier the log records."""

    actor: VerificationActor

    def accepts(self, text: str) -> bool: ...

    def extract(self, claim: Claim, text: str) -> list[Reading]: ...


VERIFY_AGENT = "modelspec-verify"


def _label(claim: Claim) -> str:
    return normalise_name(claim.label or claim.field.replace("_", " "))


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


class OfferingPriceExtractor:
    """Read provider pricing tables whose rows or cells carry price labels."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="offering-price-table@1")

    def accepts(self, text: str) -> bool:
        return (" | " in text or "<DocTable" in text) \
            and bool(re.search(r"(?i)\b(price|pricing|input|output)\b", text))

    @staticmethod
    def _wanted(field: str) -> str:
        return field.removeprefix("offering.price.")

    @staticmethod
    def _cell_value(cell: str, wanted: str) -> str | None:
        labels = {
            "input": "Input",
            "output": "Output",
            "cached_input": "Cached Input",
            "batch_input": "Input",
            "batch_output": "Output",
        }
        pattern = re.compile(
            rf"(?i)(?<!cached )\b{re.escape(labels[wanted])}\s*:\s*"
            r"(\\?\$\s*[0-9]+(?:\.[0-9]+)?)"
        )
        if wanted == "cached_input":
            pattern = re.compile(r"(?i)\bCached Input\s*:\s*(\\?\$\s*[0-9]+(?:\.[0-9]+)?)")
        match = pattern.search(cell)
        return match.group(1) if match else None

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        wanted = self._wanted(claim.field)
        if wanted == claim.field:
            raise ExtractorError("not an offering price")
        if tables := _literal_doc_tables(text):
            return [reading for table in tables for reading in self.extract(claim, table)]
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        simple_label = {"input": "input", "output": "output",
                        "cached_input": "cached input"}.get(wanted)
        if simple_label:
            markdown = False
            table_subject = None
            # The Markdown headings open above each table. A table counts only under
            # the claim model's own heading path, by MetricPriceTable's rule: the line
            # above it names the model, and no heading above it may name another
            # (MODEL-426). A page without Markdown headings has an empty path.
            path: tuple[tuple[int, str], ...] = ()
            for i, line in enumerate(lines):
                if "|" in line and (i == 0 or "|" not in lines[i - 1]):
                    markdown = line.startswith("|")  # the table's header row
                    heading = lines[i - 1].lstrip("#").strip() if i else ""
                    declared = re.sub(r"(?i)^models?\s*:\s*", "", heading)
                    table_subject = next((subject for name in declared.split(",")
                                          if (subject := _published_subject(name, claim.names))), None)
                    if path and not MetricPriceTable._under([h for _, h in path], claim.names):
                        table_subject = None
                path = _heading_path(path, line) or path
                if table_subject is None:
                    continue
                # In an HTML table a leading pipe is an empty first cell: the row
                # continues the model named above it (Vertex), so it is not this
                # page's own price (MODEL-235). Markdown rows all start with one.
                if line.startswith("|") and not markdown:
                    continue
                cells = [cell.strip() for cell in line.strip("| ").split("|")]
                if len(cells) >= 2 and normalise_name(cells[0]) == simple_label:
                    if match := re.search(r"\\?\$\s*[0-9]+(?:\.[0-9]+)?", cells[1]):
                        return [Reading(table_subject, match.group(0), claim.unit)]
                if len(cells) >= 2 and normalise_name(cells[0]) == "price per btok per mtok":
                    if wanted == "input":
                        match = re.search(r"\\?\$[0-9.]+\s*/\s*(\\?\$[0-9.]+)", cells[1])
                        if match:
                            return [Reading(table_subject, match.group(1), claim.unit)]
                    if wanted == "output" and i + 1 < len(lines) \
                            and normalise_name(lines[i + 1]) == "output tokens are free":
                        return [Reading(table_subject, "0", claim.unit)]
        if wanted == "cached_input":
            pattern = (r"(?im)^([^\n|]+?)\s+caching\b[^\n]{0,160}?"
                       r"\((\\?\$[0-9.]+)\s+USD per million tokens\)")
            for match in re.finditer(pattern, text):
                subject = match.group(1).strip()
                if _published_subject(subject, claim.names):
                    return [Reading(subject, match.group(2), claim.unit)]
        named_readings: list[Reading] = []
        label = {
            "input": "input price", "output": "output price",
            "cached_input": "context caching price",
            "batch_input": "input price", "batch_output": "output price",
        }[wanted]
        desired_mode = "batch" if wanted.startswith("batch_") else "standard"
        for published, section in _subject_sections(claim, text):
            if published is None:
                continue
            mode = None
            for line in section:
                normal = normalise_name(line)
                if normal in {"standard", "batch", "flex", "priority"}:
                    mode = normal
                    continue
                if mode == desired_mode and normal.startswith(label):
                    if match := re.search(r"\\?\$\s*[0-9]+(?:\.[0-9]+)?", line):
                        named_readings.append(Reading(published, match.group(0), claim.unit))
                        break
        if named_readings:
            return named_readings
        rows = [[part.strip() for part in re.split(r" ?\| ?", line)]
                for line in text.splitlines() if "|" in line]
        if len(rows) < 2:
            raise ExtractorError("no pricing table")
        headers = [normalise_name(cell) for cell in rows[0]]
        # A band-tiered table lists the token range beside the amount. The range
        # header contains "input tokens", so the column-header scan below would
        # read the range. The price column is the amount. The model's first row
        # is the lowest band, which is the base price (registry/facets.yaml).
        band_table = any(_TOKEN_BAND.search(cell) for row in rows for cell in row)
        price_col = _band_price_column(headers, wanted) if band_table else None
        current_subject: str | None = None
        readings: list[Reading] = []
        #: The readings taken from a Type column, one per printed row of that type.
        typed: list[tuple[Any, Reading]] = []

        for row in rows[1:]:
            if len(row) != len(headers):
                continue
            if row[0]:
                current_subject = row[0]
            subject = current_subject
            if subject and _batch_subject(subject, claim.names):
                if wanted.startswith("batch_"):
                    kind = wanted.removeprefix("batch_")
                    columns = [i for i, header in enumerate(headers)
                               if kind in header and "price" in header
                               and ("cache" not in header or "miss" in header)
                               and not re.search(r"\b(?:standard|priority|flex|fast|training|"
                                                 r"fine tuning)\b", header)]
                    batch_columns = [i for i in columns if "batch" in headers[i].split()]
                    index = next(iter(batch_columns or columns), None)
                    if index is not None and _PRICE_CELL.search(row[index]):
                        readings.append(Reading(subject, row[index], claim.unit))
                continue
            if not subject or not _published_subject(subject, claim.names):
                continue

            # Azure-style cells contain several labelled prices. Batch prices
            # live in the column whose header names the Batch API.
            columns = range(len(row))
            if wanted.startswith("batch_"):
                columns = [i for i, header in enumerate(headers) if "batch" in header]
            else:
                columns = [i for i, header in enumerate(headers) if "batch" not in header]
            for i in columns:
                if value := self._cell_value(row[i], wanted):
                    readings.append(Reading(subject, value, claim.unit))

            # Vertex-style continuation rows put the price kind in Type and
            # the value in the first price column.
            type_i = next((i for i, header in enumerate(headers) if header == "type"), None)
            if type_i is not None:
                batch_table = any("batch" in header or "flex" in header for header in headers)
                has_cache_hit = any(
                    len(other) == len(headers) and _is_cache_row(other[type_i])
                    for other in rows[1:]
                )
                # A label that equals or extends the type and names no other kind
                # (MODEL-481): "Output" is never "Batch Output", "Input (text, image)"
                # is an input row.
                if _row_fits(row[type_i], _row_kinds(wanted, batch_table, has_cache_hit)):
                    price_columns = [i for i, header in enumerate(headers)
                                     if "price" in header and i != type_i]
                    if wanted == "cached_input":
                        cached = [i for i in price_columns if "cached" in headers[i]]
                        # With no cache row, only a cached column on the Input row
                        # prices it; the plain Input price is never its cell (MODEL-481).
                        price_columns = cached or (price_columns if has_cache_hit else [])
                    elif price_columns:
                        uncached = [i for i in price_columns if "cached" not in headers[i]]
                        price_columns = uncached or price_columns
                    value = next(
                        (row[i] for i in price_columns if row[i] and row[i] != "N/A"),
                        None,
                    )
                    if value:
                        readings.append(Reading(subject, value, claim.unit))
                        context = tuple(cell for i, cell in enumerate(row)
                                        if i and i != type_i and i not in price_columns)
                        typed.append(((normalise_name(subject), context), readings[-1]))

            # AWS-style tables encode each price kind in its column header.
            # On a band-tiered table that scan hits the range column first.
            if type_i is None and price_col is not None:
                value = row[price_col]
                if value and _PRICE_CELL.search(value):
                    readings.append(Reading(subject, value, claim.unit))
            elif type_i is None:
                terms = {
                    "input": ("input tokens",),
                    "output": ("output tokens",),
                    "cached_input": ("cache read",),
                    "batch_input": ("input tokens batch", "input tokens (batch"),
                    "batch_output": ("output tokens batch", "output tokens (batch"),
                }[wanted]
                # Every header that names this kind and no other is read; their cells
                # must agree (MODEL-481).
                cells = []
                for i, header in enumerate(headers):
                    flat = header.replace("price per 1m ", "")
                    if any(term.replace(" ", "") in flat.replace(" ", "") for term in terms):
                        if wanted in {"input", "output"} and "batch" in header:
                            continue
                        if _header_fits(header, wanted):
                            cells.append((subject, Reading(subject, row[i], claim.unit)))
                if cells:
                    _agree(cells)
                    readings.append(cells[0][1])
        _agree(typed)
        return (readings or _peak_price_tables(claim, rows, wanted)
                or _grouped_header_tables(claim, text, wanted))

    def nothing_for_kind(self, claim: Claim, text: str) -> str | None:
        """What a ``not_disclosed`` price's region reads for its kind (MODEL-481).

        ``"nothing"``: the region read, the claim model's row is on it (another price
        kind of that model reads as a number) and no cell reads for the claimed kind.
        ``"unavailable"``: the same, and a cell for the kind says it is not available.
        ``None``: anything else, including a table that did not read, a model that is
        not on it, or a value that does read. This claims nothing about the price.
        """
        wanted = self._wanted(claim.field)
        if wanted == claim.field or wanted not in _PRICE_KINDS:
            return None
        try:
            if self.extract(claim, text):
                return None
        except ExtractorError:
            return None
        for other in sorted(_PRICE_KINDS - {wanted}):
            sibling = replace(claim, field=f"offering.price.{other}")
            try:
                readings = self.extract(sibling, text)
            except ExtractorError:
                continue
            if any(reading.subject and _published_subject(reading.subject, claim.names)
                   and parse_quantity(str(reading.value), claim.unit) is not None
                   for reading in readings):
                return "unavailable" if self._unavailable_cell(claim, text, wanted) else "nothing"
        return None

    def _unavailable_cell(self, claim: Claim, text: str, wanted: str) -> bool:
        """Whether a cell the reader would read for ``wanted`` says "not available"."""
        rows = [[part.strip() for part in re.split(r" ?\| ?", line)]
                for line in text.splitlines() if "|" in line]
        if len(rows) < 2:
            return False
        headers = [normalise_name(cell) for cell in rows[0]]
        type_i = next((i for i, header in enumerate(headers) if header == "type"), None)
        batch_table = any("batch" in header or "flex" in header for header in headers)
        has_cache_hit = type_i is not None and any(
            len(other) == len(headers) and _is_cache_row(other[type_i])
            for other in rows[1:])
        current: str | None = None
        for row in rows[1:]:
            if len(row) != len(headers):
                continue
            if row[0]:
                current = row[0]
            if not current or not _published_subject(current, claim.names):
                continue
            if type_i is not None:
                required = _row_kinds(wanted, batch_table, has_cache_hit)
                price = [i for i, header in enumerate(headers) if "price" in header and i != type_i]
                if wanted == "cached_input" and not has_cache_hit:
                    price = [i for i in price if "cached" in headers[i]]
                if _row_fits(row[type_i], required) and price \
                        and all(_UNAVAILABLE.fullmatch(normalise_name(row[i])) for i in price):
                    return True
            else:
                term = "batch" if wanted.startswith("batch_") else (
                    "cache" if wanted == "cached_input" else wanted)
                if any(term in header and _UNAVAILABLE.fullmatch(normalise_name(row[i]))
                       for i, header in enumerate(headers)):
                    return True
        return False


_PRICE_KINDS = frozenset({"input", "output", "cached_input", "batch_input", "batch_output"})
#: A cell that states the price is not available.
_UNAVAILABLE = re.compile(r"n a|na|not available|unavailable|not applicable|not supported")
#: Words that name a price kind in a row type or a column header. A label fits a wanted
#: kind when it names that kind and no other (MODEL-481). Other words are free.
_KIND_WORDS: dict[str, frozenset[str]] = {
    "input": frozenset({"input", "inputs", "prompt"}),
    "output": frozenset({"output", "outputs", "response", "completion"}),
    "batch": frozenset({"batch", "flex", "priority"}),
    "cache": frozenset({"cache", "cached", "caching"}),
    "write": frozenset({"write", "writes"}),
    "read": frozenset({"read", "reads"}),
}


def _kinds_named(label: str) -> frozenset[str]:
    tokens = set(normalise_name(label).split())
    return frozenset(kind for kind, words in _KIND_WORDS.items() if tokens & words)


def _is_cache_row(label: str) -> bool:
    """A cached-read row: names cache (and may name read or input), never write or miss.

    ``Cache hit``, ``Cache read``, ``Cache Hit / Cache read``, ``Cached input`` and
    ``Prompt caching`` fit; ``Cache write`` and ``Cache miss`` do not (MODEL-481).
    """
    tokens = set(normalise_name(label).split())
    named = _kinds_named(label)
    return ("cache" in named and named <= {"cache", "read", "input"} and "miss" not in tokens
            and bool(tokens & {"hit", "read", "reads"} or "input" in named))


def _row_kinds(wanted: str, batch_table: bool, has_cache_hit: bool) -> tuple[frozenset[str], str | None]:
    """The kinds a Type-column row label must name for ``wanted``, and a word it needs."""
    if wanted == "cached_input":
        return (frozenset({"cache"}), "*") if has_cache_hit else (frozenset({"input"}), None)
    kind = "input" if wanted.endswith("input") else "output"
    if wanted.startswith("batch_") and not batch_table:
        return frozenset({"batch", kind}), None
    return frozenset({kind}), None


def _row_fits(label: str, required: tuple[frozenset[str], str | None]) -> bool:
    """A label equals or extends the expected type and names no other kind."""
    kinds, word = required
    if word == "*":
        return _is_cache_row(label)
    return _kinds_named(label) == kinds and (
        word is None or word in normalise_name(label).split())


#: Header-scan kinds per wanted: the kinds a header must name, and those it may also name.
_HEADER_KINDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "input": (frozenset({"input"}), frozenset()),
    "output": (frozenset({"output"}), frozenset()),
    "cached_input": (frozenset({"cache", "read"}), frozenset({"input"})),
    "batch_input": (frozenset({"input", "batch"}), frozenset()),
    "batch_output": (frozenset({"output", "batch"}), frozenset()),
}


def _header_fits(header: str, wanted: str) -> bool:
    must, may = _HEADER_KINDS[wanted]
    named = _kinds_named(header)
    return must <= named <= must | may


def _amount(reading: Reading) -> Any:
    quantity = parse_quantity(str(reading.value), reading.unit)
    return quantity.number if quantity is not None else str(reading.value).strip()


def _agree(readings: Sequence[tuple[Any, Reading]]) -> None:
    """Raise unless the readings under one key are the same amount.

    ``verify`` passes when any one reading matches, so two different cells for one
    fact would pass on the wrong one. A key is the model plus the row's other
    non-price cells (a region column keeps its own rows apart).
    """
    seen: dict[Any, Reading] = {}
    for key, reading in readings:
        if key in seen and _amount(seen[key]) != _amount(reading):
            raise ExtractorError(
                f"the page prints {reading.subject!r} with cells that disagree for one "
                f"price kind: {seen[key].value!r} and {reading.value!r}")
        seen.setdefault(key, reading)


def read_not_disclosed(claim: Claim, regions: Regions) -> tuple[str, tuple[str, ...]] | None:
    """What the cited regions of a ``not_disclosed`` price read for it, or ``None``.

    ``("nothing", where)`` when every cited region read and none has a cell for the
    kind; ``("unavailable", where)`` when one says it is not available. ``where`` is
    ``source#region`` for each region read. ``None`` for a region that did not
    resolve, a page the price reader does not accept, or a model that is not on the
    table: the caller keeps the outcome it had. This confirms nothing (MODEL-481).
    """
    if claim.value is not None or not claim.field.startswith("offering.price."):
        return None
    reader = OfferingPriceExtractor()
    where: list[str] = []
    unavailable = False
    for source in claim.sources:
        for region_id in source.cited_regions:
            text = regions.text(source.source_id, source.snapshot_ref, region_id)
            if text is None:
                return None
            text = MetricPriceTable.outside(text)
            if not reader.accepts(text):
                return None
            verdict = reader.nothing_for_kind(claim, text)
            if verdict is None:
                return None
            unavailable = unavailable or verdict == "unavailable"
            where.append(f"{source.source_id}#{region_id}")
    if not where:
        return None
    return ("unavailable" if unavailable else "nothing", tuple(where))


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


_KEY_VALUE = re.compile(r"^([^:|]{1,60}?)\s*:\s+(.+)$")
_SUBJECT_KEYS = frozenset({"model", "model name", "name"})
_DATE_KEYS = frozenset({"date", "as of", "evaluated", "updated", "last updated"})


def _model_title(title: str, names: Sequence[str]) -> str:
    if _published_subject(title, names):
        return title
    title = re.sub(r"(?i)^Model Card for\s+", "", title)
    title = re.sub(r"(?i)\s+Model Card$", "", title)
    if _published_subject(title, names):
        return title
    return re.split(r":\s+", title, maxsplit=1)[0].strip()


def _metadata_prefix_length(lines: Sequence[str]) -> int:
    """Recognise normalised YAML front matter, including folded text and lists."""
    if not lines or not _KEY_LINE.match(lines[0]):
        return 0
    continuation = False
    for i, line in enumerate(lines):
        if re.match(r"#{1,6}\s", line):
            return i
        key = _KEY_LINE.match(line)
        if key:
            continuation = key.group("value") in {None, "|", "|-", ">", ">-"}
        elif _LIST_ITEM.match(line):
            continue
        elif not continuation:
            return i
    return len(lines)


def _subject_sections(claim: Claim, text: str, *, page_url: str | None = None
                      ) -> list[tuple[str | None, list[str]]]:
    """Keep label/value blocks under their own published model title.

    Explicit titles close the preceding block, including titles of other models.
    A plain title immediately above a label does too, as on HTML pages whose
    normalised text no longer carries heading markup.
    """
    lines: list[str] = []
    fence: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fence = None if fence == line[:3] else line[:3]
            continue
        if line and fence is None:
            lines.append(line)
    labels = {_label(claim), "input", "output", "cached input", "cached tokens",
              "context", "context window", "max output", "max output tokens",
              "function calling", "tool calling", "structured outputs", "streaming",
              "reasoning effort", "thinking", "batch api", "batch api price",
              "standard", "batch", "flex", "priority"}
    metadata_end = _metadata_prefix_length(lines)
    initial_subject = None
    if page_url and urlsplit(page_url).path.endswith("/README.md"):
        repository_claim = claim
        if claim.subject in claim.names and claim.subject in _catalogue_ids():
            aliases = tuple(name for name in claim.names if name != claim.subject)
            if aliases:
                repository_claim = replace(claim, names=aliases)
        initial_subject = _hf_bound_subject(repository_claim, text, page_url)
    generic_words = (_SECTION_WORDS | {"features", "capabilities", "specifications", "specs",
                                      "modalities", "introduction", "description", "tokenizer",
                                      "chat", "template", "encoding", "core"})
    sections: list[tuple[str | None, list[str]]] = []
    heading_owners: list[tuple[int, str | None]] = []
    subject = initial_subject
    block: list[str] = []
    for i, line in enumerate(lines):
        title = line
        heading = re.fullmatch(r"#{1,6}\s+(.+)", line)
        declaration = re.fullmatch(r"(?i)(?:model|model name|name)\s*[:|]\s*(.+)", line)
        named_feature = re.match(r"(?i)^([^:]+):\s*(?:supports?|offers?|provides?|includes?)\b", line)
        feature_list = re.fullmatch(
            r"(?i)(.+?)\s+(?:includes|offers|provides|has)\s+the following\s+"
            r"(?:capabilities|features|architectural choices)\s*:", line)
        if heading:
            title = _model_title(heading.group(1), claim.names)
        elif declaration:
            title = declaration.group(1)
        elif named_feature:
            title = named_feature.group(1)
        elif feature_list:
            title = feature_list.group(1)
        published = _published_subject(title, claim.names)
        next_line = lines[i + 1] if i + 1 < len(lines) else ""
        inverse_label = any(normalise_name(next_line).endswith(" " + label)
                            and parse_quantity(" ".join(next_line.split()[:-len(label.split())]))
                            is not None for label in labels)
        plain_title = (i >= metadata_end and "|" not in line and ":" not in line
                       and not line.startswith(("<", "- ", "* "))
                       and not next_line.startswith("<")
                       and re.search(r"[.!?](?:\s|$)", line) is None
                       and (normalise_name(next_line) in labels or _KEY_VALUE.match(next_line)
                            or inverse_label)
                       and normalise_name(line) not in labels
                       and re.search(r"[A-Za-z]", line) is not None
                       and parse_quantity(line) is None)
        price_tier = (claim.field.startswith("offering.price.")
                      and re.fullmatch(r"(?i)priority|flex|fine[- ]tuning|training|fast", title))
        if published or heading or declaration or named_feature or feature_list or plain_title or price_tier:
            generic_label = normalise_name(title)
            generic = not (declaration or named_feature or feature_list) and (
                set(generic_label.split()) <= generic_words
                or generic_label in {"chat completions", "built in tools"}
                or (not claim.field.startswith("offering.price.")
                    and generic_label in {"sale price", "m tokens"})
                or re.fullmatch(r"(?:(?:cached|batch) )?(?:input|output)(?: price| m tokens)?",
                                generic_label) is not None)
            if claim.field.startswith("offering.price.") and _OTHER_TIER.search(title):
                generic = False
            if heading:
                depth = len(line) - len(line.lstrip("#"))
                while heading_owners and heading_owners[-1][0] >= depth:
                    heading_owners.pop()
                inherited = heading_owners[-1][1] if heading_owners else initial_subject
                owner = published or (inherited if generic else None)
                heading_owners.append((depth, owner))
                if generic and subject != owner:
                    if block:
                        sections.append((subject, block))
                    subject, block = owner, []
            if published or not generic:
                owns_metadata = (published and heading and not sections and subject is None
                                 and metadata_end == i and i > 0
                                 and not any(key in _SUBJECT_KEYS
                                             for key in KeyValueExtractor._pairs("\n".join(block))))
                if block and not owns_metadata:
                    sections.append((subject, block))
                subject, block = published, block if owns_metadata else []
        block.append(line)
    if block:
        sections.append((subject, block))
    return sections


class KeyValueExtractor:
    """``Key: value`` lists about one subject, which the region names under a ``Model``
    (or ``Name``) key.

    It abstains (returns no reading) unless a section names the claim's model (MODEL-603): "the
    model's name was not found" is not a mismatch. For a claimed value, a named section that
    does not state the key is no reading either: an absent label is no evidence against a
    value. An absence claim keeps the named, scoped reading that the absence rules decide
    (``_absence_block``, unchanged); the rule-15 gate counts it as no reading
    (``cited_change._engine_reads``), so it never stands in for two readers."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="key-value-match@1")

    @staticmethod
    def _pairs(text: str) -> dict[str, str]:
        pairs: dict[str, str] = {}
        for line in text.splitlines():
            if m := _KEY_VALUE.match(line.strip()):
                key = normalise_name(m.group(1))
                if key in _SUBJECT_KEYS and line.lstrip().startswith(("- ", "* ")):
                    continue  # A nested model-index entry does not rename the page.
                pairs.setdefault(key, m.group(2).strip())
        return pairs

    def accepts(self, text: str) -> bool:
        return len(self._pairs(text)) >= 2

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        readings = []
        for subject, lines in _subject_sections(claim, text, page_url=page_url):
            pairs = self._pairs("\n".join(lines))
            stated = next((v for k, v in pairs.items() if k in _SUBJECT_KEYS), None)
            if stated is not None:
                subject = _published_subject(stated, claim.names)
            date_ = next((v for k, v in pairs.items() if k in _DATE_KEYS), None)
            readings.append(Reading(subject=subject, value=pairs.get(_label(claim)),
                                    unit=pairs.get("unit"),
                                    conditions={"effort": pairs.get("effort"),
                                                "harness": pairs.get("harness"), "date": date_}))
        # MODEL-603: a section the reader cannot name is no reading, so "the model's name was
        # not found" never becomes a mismatch. For a claimed value, a named section that does not
        # state the key is no reading either: an absent label is no evidence against a value.
        # An absence claim keeps the named, scoped reading the absence rules decide
        # (``_absence_block``); the rule-15 gate counts it as no reading (``_engine_reads``).
        # A named section that states a value outranks one that does not, as before.
        named = [r for r in readings if r.subject]
        if claim.value is not None or any(r.value is not None for r in named):
            return [r for r in named if r.value is not None]
        return named


#: Gap stops at a sentence or block break, so a heading cannot take the next block's count.
_RETENTION_DAYS = re.compile(
    r"(?is)(?:retained|stored)(?:(?![.!?](?:\s+|$)|\n).){0,100}?\b(\d+)\s*days?"
)
#: A clause conditioned on a model set or a mode head, not a later mention of "mode".
_RETENTION_SCOPE_BEGIN = re.compile(
    r"(?is)^for models requiring\b|^for the\b[^:.]+?\bmode\b\s*:"
)
#: A dot between digits is a version (5.1), not the end of the model list.
_RETENTION_CURRENTLY = re.compile(
    r"\b(?i:currently)\s+[A-Z](?:[^.:;)]|\.(?=\d))*"
)
#: Block-level tags whose edges are clause breaks. Other tags drop; their text stays.
_HTML_BLOCK = re.compile(
    r"(?i)</?p(?:\s[^>]*)?>|</?li(?:\s[^>]*)?>|<br(?:\s[^>]*)?/?>"
    r"|</?h[1-6](?:\s[^>]*)?>|</div(?:\s[^>]*)?>|</?t[dh](?:\s[^>]*)?>"
)
_HTML_TAG = re.compile(r"<[^>]+>")
_CLAUSE_BREAK = re.compile(r"[.!?](?:\s+|$)|\n+")


def _region_prose(text: str) -> str:
    """HTML region text as prose. Plain text, with no tag and no entity, is unchanged."""
    if "<" not in text and "&" not in text:
        return text
    broken = _HTML_BLOCK.sub("\n", text)
    return html.unescape(_HTML_TAG.sub("", broken))


def _clause_around(text: str, start: int, end: int) -> str:
    """The sentence or block containing ``text[start:end]``. Newlines are breaks too."""
    begin = 0
    for mark in _CLAUSE_BREAK.finditer(text[:start]):
        begin = mark.end()
    tail = _CLAUSE_BREAK.search(text[end:])
    stop = len(text) if tail is None else end + tail.end()
    return text[begin:stop]


def _retention_scope(clause: str) -> str | None:
    """The conditioning phrase, or ``None`` when the clause states a period outright."""
    body = clause.strip()
    parts: list[str] = []
    if _RETENTION_SCOPE_BEGIN.match(body):
        head, sep, _rest = body.partition(":")
        parts.append(head if sep else body)
    currently = _RETENTION_CURRENTLY.search(body)
    if currently:
        parts.append(currently.group(0))
    return " ".join(parts) or None


def _scope_subject(scope: str, names: tuple[str, ...]) -> str | None:
    listed = _RETENTION_CURRENTLY.search(scope)
    if listed is None:
        return None
    candidates = re.split(r"(?i),|\band\b", re.sub(r"(?i)^currently\s+", "", listed.group(0)))
    return next((subject for candidate in candidates
                 if (subject := _published_subject(candidate, names))), None)


def _retention_days(claim: Claim, text: str) -> Reading | None:
    """The first day count whose own clause is unscoped or names this subject.

    A count after "For models requiring …", "For the … mode:", or "currently
    <models>" applies only when that condition names one of ``claim.names``.
    The clause is the one around the count, not the one around an earlier
    "retained" or "stored".
    """
    text = _region_prose(text)
    for match in _RETENTION_DAYS.finditer(text):
        scope = _retention_scope(_clause_around(text, match.start(1), match.end(1)))
        subject = claim.names[0] if scope is None else _scope_subject(scope, claim.names)
        if subject is not None:
            return Reading(subject, match.group(1), "days")
    return None


class GovernanceProseExtractor:
    """Read explicit provider-wide governance statements with fixed phrase rules."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="governance-prose@1")

    def accepts(self, text: str) -> bool:
        corpus = text.casefold()
        return any(term in corpus for term in ("train", "retention", "retained", "stored",
                                                "soc 2", "business associate agreement", "baa"))

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        corpus = text.casefold()
        subject = claim.names[0]
        if claim.field == "offering.data.trains_on_customer_data":
            phrases = ("does not use your prompts", "never trains on your api",
                       "not used to train", "not fine-tuned or lora-adapted with customer data")
            if any(phrase in corpus for phrase in phrases):
                return [Reading(subject, "false")]
        elif claim.field == "offering.data.zero_retention":
            if "guaranteed zero data retention" in corpus and "use vertex ai" in corpus:
                return [Reading(subject, "false")]
            if "never persisted to disk" in corpus or "no storage of prompts" in corpus:
                return [Reading(subject, "true")]
        elif claim.field == "offering.data.retention":
            reading = _retention_days(claim, text)
            if reading is not None:
                return [reading]
        elif claim.field == "offering.attestation.soc2":
            if re.search(r"(?i)SOC\s*2\s*Type\s*(?:2|II)", text):
                return [Reading(subject, "SOC 2 Type 2")]
        elif claim.field == "offering.attestation.baa":
            if "business associate agreement" in corpus and any(
                phrase in corpus
                for phrase in ("review and accept", "enter into an agreement")
            ):
                return [Reading(subject, "BAA available")]
        return []


class SubscriptionPageExtractor:
    """Read consumer-plan facts from plan cards and comparison tables."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="subscription-page@1")

    @staticmethod
    def quote_candidates(claim: Claim, text: str) -> list[Reading]:
        """Possible recrawl replacements, each requiring separate verification."""
        if claim.field != "offering.subscription.coverage_quote":
            raise ExtractorError("not a coverage quote")
        if _HTML_TAG.search(text.replace("<API Key>", "")):
            return []
        lines = [line.strip().lstrip("#").strip() for line in _content_block(text).splitlines()
                 if line.strip()]
        candidates = [*lines, *(s for line in lines for s in _sentences(line)),
                      *(c.strip() for line in lines if "|" in line for c in line.split("|"))]
        candidates += ["\n".join(lines[i:i + n]) for n in range(2, 9)
                       for i in range(len(lines) - n + 1)]
        return [Reading(subject=claim.names[0], value=c)
                for c in dict.fromkeys(candidates) if c]

    def accepts(self, text: str) -> bool:
        return self._accepts_layout(text) or bool(re.search(
            r"(?im)\bavailability\b|"
            r"\bnew (?:subscribers|subscriptions|customers|buyers|purchases?|"
            r"sign[- ]ups?|signups)\b|"
            r"\bexisting subscribers\b|\b(?:no longer|not) offered to new\b|"
            r"\bplan\b.{0,80}\bretired\b|"
            r"^\s*retired\.?\s*$|\bdiscontinued for all subscribers\b|\bare legacy plans\b",
            text,
        ))

    def _accepts_layout(self, text: str) -> bool:
        """The established page layouts for every other subscription facet."""
        return bool(re.search(
            r"(?im)(?:\$[0-9.]+/(?:month|year)|billing cycle\s*\||plan\s*\|\s*limit|"
            r"everything in .+?, plus|\bcodex\b|claude code|more usage than pro|"
            r"google ai studio|\$\s?[0-9.]+\s*(?:/\s*(?:user/)?mo|per (?:member|user|seat))|"
            r"^\$[0-9.]+$|^all plans support |^supported models \||^#+ models$|"
            # MODEL-201's plan-fact layouts: a plans table with no price in it, a
            # yuan price, a plan's help article, a per-plan statement, a tier page.
            r"^(?:features|plan)\s*\||¥\s?[0-9]|^what is the .+ plan\?$|"
            r"\beach plan is\b|^quota windows\s*\||\bsupergrok\b)",
            text,
        ))

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        if not claim.field.startswith("offering.subscription."):
            raise ExtractorError("not a subscription claim")
        if claim.field == "offering.subscription.surfaces" and isinstance(claim.value, list) \
                and "coding_tool:*" in claim.value:
            return []
        # Normalized code examples can contain this literal credential placeholder.
        if _HTML_TAG.search(text.replace("<API Key>", "")):
            return []
        if claim.field == "offering.subscription.coverage_quote":
            matching = [r for r in self.quote_candidates(claim, text)
                        if normalise_name(r.value) == normalise_name(str(claim.value))]
            if matching or claim.value is None:
                return matching
            # Missing old wording is a value mismatch only on this plan's page.
            priced = replace(claim, field="offering.subscription.price")
            return [Reading(r.subject, None) for r in self._page_layouts(priced, text)
                    if r.subject and _published_subject(r.subject, claim.names)]
        if re.search(r"\bteams?\b", claim.subject.rsplit("/", 1)[-1]):
            names = tuple(name for name in claim.names
                          if len(normalise_name(name).split()) >= 2
                          or re.search(r"\bteams?\b", name, re.IGNORECASE))
            if not names:
                return []
            claim = replace(claim, names=names)
        text = _content_block(text)
        if claim.field == "offering.subscription.availability":
            return _plan_availability(claim, text)
        readings = self._page_layouts(claim, text)
        for more in (_plan_cards(claim, text), _plan_facts(claim, text),
                     _vendor_layouts(claim, text)):
            readings += [r for r in more if r not in readings]
        if claim.field in {"offering.subscription.usage_allowance",
                           "offering.subscription.programmatic_or_agent_use"}:
            wording = (r"\b(?:usage|allowances?|limits?|credits?|requests?|messages?|"
                       r"tokens?|quota|uses|queries|tasks?|completions?|consumption|"
                       r"windows?|unlimited|more)\b"
                       if claim.field.endswith("usage_allowance") else
                       r"\b(?:codex|claude code|kimi code|kimi claw|goal mode|"
                       r"grok build|ai studio|antigravity|"
                       r"jules|agents?|api|cli|bots?|terminal|coding|tools?|programmatic)\b")
            readings = [r for r in readings if r.value and not re.fullmatch(
                r"(?i)(?:[$¥]\s*[0-9,.]+(?:\s*/\s*(?:mo|month|year))?|"
                r"/\s*(?:mo|month|year).*|get .+|pricing)", r.value.strip()
            ) and re.search(wording, r.value, re.IGNORECASE)]
        if claim.field == "offering.subscription.models_covered":
            readings = [r for r in readings if r.value and (
                normalise_name(r.value) in _FALSE or any(
                _covered_model_matches(item.strip())
                for item in re.split(r",|;|\band\b", r.value) if item.strip()
            ))]
        return readings

    def _page_layouts(self, claim: Claim, text: str) -> list[Reading]:
        """The layouts MODEL-173's pages use (plan cards keyed by a price line)."""
        lines = [line.strip() for line in text.splitlines() if line.strip()]

        def matches(value: str) -> str | None:
            name = re.sub(r"(?i)\s*/(?:mo|month|year)\s*$", "", value).strip()
            return _published_subject(name, claim.names)

        products = (
            ("google ai studio", "Google AI Studio"),
            ("google antigravity", "Google Antigravity"),
            ("jules", "Jules"),
        )
        matrix_header = next(
            ([cell.strip() for cell in line.split("|")] for line in lines
             if normalise_name(line.split("|", 1)[0]) == "features"),
            None,
        )
        if claim.field == "offering.subscription.programmatic_or_agent_use" \
                and matrix_header is not None:
            columns = [i for i, heading in enumerate(matrix_header) if matches(heading)]
            found: list[tuple[str, set[str]]] = []
            for token, label in products:
                section = next(
                    (i for i, line in enumerate(lines) if token in normalise_name(line)),
                    None,
                )
                if section is None:
                    continue
                for line in lines[section + 1:]:
                    if "|" not in line:
                        break
                    row = [cell.strip() for cell in line.split("|")]
                    values = {
                        row[i].casefold() for i in columns if i < len(row) and row[i]
                    }
                    if values:
                        found.append((label, values))
                        break
            if found and len({tuple(sorted(values)) for _, values in found}) == 1:
                levels = set().union(*(values for _, values in found))
                level = " or ".join(sorted(levels))
                product_names = ", ".join(label for label, _ in found[:-1])
                product_names += f", and {found[-1][0]}" if len(found) > 1 else found[0][0]
                suffix = ", depending on subscription" if len(levels) > 1 else ""
                return [Reading(
                    subject=matches(matrix_header[columns[0]]),
                    value=f"{level.capitalize()} {product_names} limits{suffix}",
                )]

        tables: list[list[list[str]]] = []
        current: list[list[str]] = []
        for line in [*lines, ""]:
            if "|" in line:
                current.append([cell.strip().rstrip("*") for cell in line.split("|")])
            elif current:
                tables.append(current)
                current = []

        for table in tables:
            if len(table[0]) == 2 and normalise_name(table[0][0]) == "plan":
                if claim.field == "offering.subscription.usage_allowance":
                    for row in table[1:]:
                        if len(row) == 2 and matches(row[0]):
                            return [Reading(subject=row[0], value=row[1])]
                continue

            columns = [i for i, heading in enumerate(table[0]) if matches(heading)]
            if not columns:
                continue
            if claim.field == "offering.subscription.billing_period":
                for row in table[1:]:
                    if normalise_name(row[0]) == "billing cycle":
                        values = [row[i] for i in columns if i < len(row)]
                        if values and all("monthly" in value.casefold() for value in values):
                            return [Reading(subject=matches(table[0][columns[0]]), value="monthly")]
                if all("mo" in normalise_name(table[0][i]).split() for i in columns):
                    return [Reading(subject=matches(table[0][columns[0]]), value="monthly")]
        price = re.compile(r"^\$[0-9.]+/(?:month|year)$", re.IGNORECASE)
        starts = [i - 1 for i, line in enumerate(lines) if i and price.match(line)]
        sections = {
            lines[start]: (lines[start + 1], lines[start + 2:next_start])
            for start, next_start in zip(starts, [*starts[1:], len(lines)])
        }
        wanted = next((published for start in starts
                       if (published := _published_subject(lines[start], claim.names))), None)

        def features(plan: str, seen: set[str]) -> list[str]:
            key = next((name for name in sections if _published_subject(name, (plan,))), None)
            if key in seen or key not in sections:
                return []
            seen.add(key)
            _, body = sections[key]
            values = list(body)
            for line in body:
                inherited = re.match(r"Everything in (.+?), plus:?$", line, re.IGNORECASE)
                if inherited:
                    values.extend(features(inherited.group(1), seen))
            return values

        if claim.field == "offering.subscription.price":
            if wanted is not None:
                amount = re.match(r"^\$([0-9.]+)", sections[wanted][0])
                if amount:
                    return [Reading(subject=wanted, value=amount.group(1))]
            for published, statement in _plan_scope(claim, lines, articles=False):
                if re.match(r"(?i)^.+? unlocks\b", statement):
                    amount = re.search(r"\$([0-9.]+)", published)
                    if amount:
                        return [Reading(subject=published, value=amount.group(1))]
            for line in lines:
                # One amount, after the plan's name: a line quoting several prices,
                # or naming the plan after the amount ("... vs. AI Pro"), is not
                # the plan's price line.
                amounts = list(re.finditer(r"\$([0-9.]+)", line))
                if len(amounts) == 1 and (published := matches(line[:amounts[0].start()])):
                    return [Reading(subject=published, value=amounts[0].group(1))]
            return []

        if claim.field == "offering.subscription.billing_period":
            if wanted is not None and price.match(sections[wanted][0]):
                period = price.match(sections[wanted][0]).group(0).rsplit("/", 1)[1]
                return [Reading(subject=wanted, value={"month": "monthly", "year": "annual"}[period])]
            for line in lines:
                if price_line := re.fullmatch(
                    r"(?i)(.+?)\s+(?:\$[0-9.]+/month|(?:is )?billed monthly)\.?", line
                ):
                    if published := matches(price_line.group(1)):
                        return [Reading(subject=published, value="monthly")]
            return []

        if claim.field == "offering.subscription.usage_allowance":
            if wanted is not None:
                body = features(wanted, set())
                allowance = next((line for line in body if re.match(
                    r"(?i)(?:more usage|higher rate limits|significantly higher usage)", line
                )), None)
                if allowance is not None:
                    return [Reading(subject=wanted, value=allowance.rstrip("*"))]
            for line in lines:
                choice = re.fullmatch(r"(?i)Choose (\d+x) or (\d+x) more usage than Pro\.?", line)
                if choice:
                    for option in choice.groups():
                        if published := _published_subject(option, claim.names):
                            return [Reading(subject=published, value=f"{option} more usage than Pro")]
            return []

        if claim.field == "offering.subscription.programmatic_or_agent_use":
            if wanted is not None:
                body = features(wanted, set())
                access = next((line for line in body if re.search(
                    r"(?i)(?:bot access|claude code|ai studio|antigravity|jules)", line
                )), None)
                if access is not None:
                    return [Reading(subject=wanted, value=access)]
            codex_lines = [(published, line) for line in lines
                           if "codex" in line.casefold()
                           for published in _statement_subjects(line, claim.names)]
            restriction = next(((published, line) for published, line in codex_lines if re.search(
                r"(?i)(?:\b(?:do|does|did|will) not include\b.{0,80}\bcodex\b|"
                r"\b(?:don't|doesn't|didn't|won't) include\b.{0,80}\bcodex\b|"
                r"\b(?:never|no longer) include\b.{0,80}\bcodex\b|"
                r"\binclude no\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bnot included\b|"
                r"\bexclude(?:s|d)?\b.{0,80}\bcodex\b|"
                r"\bwithout\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bunavailable\b)",
                line,
            )), None)
            if restriction is not None:
                return [Reading(subject=restriction[0], value=restriction[1])]
            access = next((published for published, line in codex_lines if re.search(
                r"(?i)(?:\binclude(?:s|d)?\b.{0,80}\bcodex\b|"
                r"\bcodex\b.{0,80}\bincluded\b|"
                r"\baccess to\b.{0,80}\bcodex\b)",
                line,
            )), None)
            if access:
                return [Reading(subject=access, value="Codex")]
            for published, sentence in _plan_scope(claim, lines):
                claude = re.search(
                    r"(?i)access to both Claude on the web, desktop, and mobile apps and Claude Code "
                    r"in your terminal", sentence,
                )
                if claude:
                    return [Reading(subject=published, value=claude.group(0))]
            return []

        if claim.field == "offering.subscription.models_covered":
            # ChatGPT's comparison rows: "Plan: Plus, Feature: GPT-6 Astra, Yes". Any
            # cell but "No" lists the model for that plan ("Limited access in ...").
            row = re.compile(r"^Plan: (.+?), Feature: (GPT-\d.*?), (.+)$")
            listed = [
                (published, m.group(2)) for line in lines
                if (m := row.match(line)) and (published := matches(m.group(1)))
                and normalise_name(m.group(3)) != "no"
            ]
            if listed:
                return [Reading(subject=listed[0][0],
                                value=", ".join(dict.fromkeys(model for _, model in listed)))]

        if claim.field != "offering.subscription.models_covered" or wanted is None:
            return []

        models = [
            match.group(1).strip() + " model"
            for line in features(wanted, set())
            if (match := re.fullmatch(r"(.+?\d(?:[\w .-]*))\s+model", line, re.IGNORECASE))
        ]
        models = list(dict.fromkeys(models))
        return [Reading(subject=wanted, value=", ".join(models))] if models else []


def _availability_predicate(sentence: str, subjects: Sequence[str]) -> tuple[str, str] | None:
    """Words after a subject that opens the sentence or follows a comma.

    "With the launch of M Plan, Token Plan is no longer ..." names Token Plan.
    The predicate runs to the end of the sentence, so a later qualification
    still has to match an availability phrase exactly. A question has none.
    """
    if "?" in sentence:
        return None
    text = sentence.strip()
    legacy = re.fullmatch(r"(.+?) are legacy plans\.?", text, re.IGNORECASE)
    if legacy:
        plans = re.split(r",\s*(?:and\s+)?|\s+and\s+", legacy.group(1), flags=re.IGNORECASE)
        # This layout lists bare tier names, with no introductory proposition
        # such as "It is false that Andante and Moderato are legacy plans".
        if all(re.fullmatch(r"[A-Za-z][\w-]*", plan.strip()) for plan in plans):
            published = next((name for plan in plans
                              if (name := _published_subject(plan, subjects))), None)
            if published:
                return published, "existing subscribers only"
    for clause in re.split(r"[,;]\s*", text):
        match = re.fullmatch(
            r"(?i)(?:the\s+)?(.+?)\s+((?:is|has been|are|retired|discontinued|"
            r"closed|available|open|existing|no longer|not offered)\b.*)", clause)
        if match and (published := _published_subject(match.group(1), subjects)):
            return published, match.group(2)
    return None


def _availability_value(statement: str) -> str | None:
    """An explicit current availability statement, never a missing price or plan."""
    if "?" in statement:
        return None
    wording = normalise_name(statement)
    wording = re.sub(r"^(?:is (?:now )?|has been )", "", wording)
    if wording in {"open", "existing subscribers only", "retired"}:
        return wording.replace(" ", "_")
    audience = r"new (?:subscribers|customers|buyers)"
    purchases = r"new purchases?"
    signups = r"new sign ?ups|new signups"
    if re.fullmatch(
        rf"(?:open to {audience}|available to {audience}|available for new subscriptions)",
        wording,
    ):
        return "open"
    if re.fullmatch(
        rf"(?:available only to existing subscribers|only available to existing subscribers|"
        rf"closed to (?:{audience}|{signups})|"
        rf"(?:no longer|not) available "
        rf"(?:to {audience}|for new subscriptions|for {purchases})|"
        rf"(?:no longer|not) offered to {audience})",
        wording,
    ):
        return "existing_subscribers_only"
    if wording == "discontinued for all subscribers":
        return "retired"
    return None


def _family_availability_rows(claim: Claim, lines: Sequence[str]) -> list[tuple[str, str]]:
    """Bind a family notice to the tiers its current-plan table explicitly lists."""
    preceding: list[str] = []
    family = None
    notices: list[str] = []
    statements: list[tuple[str, str]] = []
    for line in lines:
        if "|" not in line:
            family = None
            if line.startswith("#"):
                preceding = []
            preceding.extend(_sentences(line))
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        heading = re.fullmatch(r"(?i)current\s+(.+?\s+plan)\s+tiers?", cells[0])
        if heading:
            family = heading.group(1)
            notices = [predicate[1] for sentence in preceding
                       if (predicate := _availability_predicate(sentence, (family,)))]
            continue
        if family:
            # In this header grammar "Plan" is a label; the printed family and
            # tier can also spell a registered slug such as "fixture-plus".
            stem = re.sub(r"(?i)\s+plan$", "", family)
            names = (f"{family} {cells[0]}", f"{stem} {cells[0]}")
            published = next((name for candidate in names
                              if (name := _published_subject(candidate, claim.names))), None)
            if published:
                statements.extend((published, statement) for statement in notices)
    return statements


def _plan_availability(claim: Claim, text: str) -> list[Reading]:
    """Availability in a named statement, plan section or labelled table cell.

    A name must be the statement's subject or an exact heading/cell. A family
    notice also covers a tier explicitly listed in that family's current table.
    """
    aliases = claim.names
    lines = [line.strip() for line in text.splitlines()]
    statements = _family_availability_rows(claim, lines)
    header: list[str] = []
    in_plan = None
    for i, line in enumerate(lines):
        if not line:
            header = []
            continue
        if "|" in line:
            in_plan = None
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            labels = [normalise_name(cell) for cell in cells]
            if not header:
                header = cells
            elif "availability" in labels or labels[0] in {"plan", "features"}:
                if labels[0] == "availability":
                    statements += [(published, cell) for j, cell in enumerate(cells)
                                   if j < len(header)
                                   and (published := _published_subject(header[j], aliases))]
                else:
                    header = cells
            elif published := _published_subject(cells[0], aliases):
                statements += [(published, cell) for j, cell in enumerate(cells)
                               if j < len(header) and normalise_name(header[j]) == "availability"]
            continue
        header = []
        if published := _card_heading(line, aliases):
            in_plan = published
            header = []
            continue
        # Stop at the next plan section/card, including bare plan names.
        if (line.startswith("#") or _PRICED_HEADING.match(line)
                or re.fullmatch(r"[\w -]+ [Pp]lan(?: [\w -]+)?", line.strip("*_"))
                or (len(line.split()) <= 3 and re.fullmatch(r"[\w -]+", line.strip("*_"))
                    and _availability_value(line) is None)
                or (len(line.split()) <= 3 and i + 1 < len(lines)
                    and re.match(r"[$¥]\s?[0-9]", lines[i + 1]))):
            in_plan = None
            header = []
        for sentence in _sentences(line):
            if "?" in sentence:
                continue
            predicate = _availability_predicate(sentence, aliases)
            if predicate is not None:
                statements.append(predicate)
            elif in_plan:
                statements.append((in_plan, sentence))
    values = dict.fromkeys((published, value) for published, statement in statements
                           if (value := _availability_value(statement)) is not None)
    return [Reading(subject=published, value=value) for published, value in values]


#: An amount in a currency symbol; ``$ 50``, ``$117.6`` and ``¥99`` included.
_AMOUNTS = {symbol: re.compile(re.escape(symbol) + r"\s?([0-9][0-9,]*(?:\.[0-9]+)?)")
            for symbol in ("$", "¥")}
_PLAN_LABEL = re.compile(r"(?i)(?:monthly|annual) plan:?\s*$")


def _priced(text: str, symbol: str = "$") -> list[tuple[str, str | None]]:
    """Each amount in ``symbol`` in ``text`` with the billing period its own words give.

    An amount's words run to the next amount; a "Monthly plan:" or "Annual plan:"
    label just before it belongs to it. "per month, billed annually" is annual.
    """
    found = list(_AMOUNTS[symbol].finditer(text))
    out = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        words = _PLAN_LABEL.sub("", text[m.end():end].split("|", 1)[0])
        label = _PLAN_LABEL.search(text[:m.start()])
        words = (label.group(0) if label else "") + words
        period = ("annual" if re.search(r"(?i)annual|/\s*y(?:ea)?r\b|per year", words)
                  else "monthly" if re.search(r"(?i)month|/\s*(?:user/)?mo\b", words)
                  else None)
        out.append((m.group(1).replace(",", ""), period))
    return out


def _price_readings(subject: str, field: str, text: str) -> list[Reading]:
    """Prices and periods for one plan from ``text``. When the plan publishes a
    monthly price, its annual rate is not read as the plan's price. A dollar price
    is read only from dollars and a yuan price only from yuan."""
    if field == "offering.subscription.billing_period":
        # As for the price: a plan that publishes a monthly price is billed monthly;
        # its annual option does not make "annual" a reading for it.
        periods = {p for symbol in _AMOUNTS for _, p in _priced(text, symbol) if p}
        period = "monthly" if "monthly" in periods else next(iter(periods), None)
        return [Reading(subject=subject, value=period)] if period else []
    symbol = {"offering.subscription.price": "$", "offering.subscription.price_cny": "¥"}.get(field)
    if symbol is None:
        return []
    priced = _priced(text, symbol)
    if symbol == "¥" and len({a for a, _ in priced}) > 1 and any(p is None for _, p in priced):
        return []
    monthly = [a for a, p in priced if p == "monthly"]
    amounts = monthly or [a for a, _ in priced]
    # A yuan monthly equivalent can also say "/month". Without billing labels,
    # distinct amounts cannot identify the plan's monthly subscription price.
    if symbol == "¥" and len(set(amounts)) > 1:
        return []
    return [Reading(subject=subject, value=a) for a in amounts]


def _model_list(cell: str) -> str:
    """A supported-models cell as a comma list: labels and qualifiers dropped."""
    cell = re.sub(r"(?i)only the following exact model versions are supported:|"
                  r"recommended models:|more models:|models not listed above are not "
                  r"supported\.?|\(vision\)", ",", cell)
    items = [i.strip() for i in re.split(r",|\band\b", cell) if i.strip()]
    return ", ".join(items)


#: A line that is page chrome, not plan content: a help centre's skip link, search
#: box and "Updated" stamp (MODEL-240).
_CHROME_LINE = re.compile(
    r"(?i)^(?:skip to (?:main )?content|search|updated (?:this|last) \w+|updated .+ ago)$")
#: A help centre's footer: nothing after it belongs to the article.
_FOOTER_LINE = re.compile(r"(?i)^(?:did this answer your question\??|related articles)$")


def _content_block(text: str) -> str:
    """The region without page chrome, so no reader offers a skip link or footer as
    a plan's value. A reader that finds nothing then says so, instead of reporting
    the page's first line as the value it found (MODEL-240)."""
    kept = []
    for line in text.splitlines():
        if _FOOTER_LINE.match(line.strip()):
            break
        if not _CHROME_LINE.match(line.strip()):
            kept.append(line)
    return "\n".join(kept)


#: "Premium seats: Team plan Premium seats include 6.25x the Pro plan's per-session
#: usage allowance and have a weekly usage limit…": what a labelled plan includes.
_INCLUDES = re.compile(r"\binclude[sd]?\s+(.+?)(?:\s+and\s+|[.;]?$)", re.IGNORECASE)


def _plan_cards(claim: Claim, text: str) -> list[Reading]:
    """Plan facts from generic plan-page layouts (MODEL-201).

    * a card: a line that is exactly the plan's name (markdown heading marks
      allowed), then within six lines its price line(s);
    * a tier line: "$199.99 / month: 20x higher usage limits vs. AI Pro", the tier
      named by its multiplier;
    * a table whose header names the plan as a column, or whose row starts with it;
    * a help article titled "What is the <plan>?", whose sentences are the plan's;
    * "All plans support A, B." and a "### Models" list, which apply to every plan
      on the page.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    aliases = claim.names
    subject, field = claim.names[0], claim.field
    readings: list[Reading] = []

    def heading(line: str) -> str | None:
        return _card_heading(line, aliases)

    for i, line in enumerate(lines):
        if not (published := heading(line)):
            continue
        window: list[str] = [line] if _PRICED_HEADING.match(line) else []
        for j in range(i + 1, min(len(lines), i + 7)):
            later = lines[j]
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or (j + 1 < len(lines) and re.match(r"[$¥]\s?[0-9]", lines[j + 1])
                        and _plan_title_boundary(later, aliases))):
                break
            priced = "$" in later or "¥" in later
            if window and not (priced or later.startswith("/")):
                break
            if priced or (window and later.startswith("/")):
                window.append(later)
        readings += _price_readings(published, field, " ".join(window))

    for line in lines:
        m = re.match(r"^\$\s?([0-9.]+)\s*/\s*month:\s*(\d+x)\b\s*(.*)$", line,
                     re.IGNORECASE)
        if m and (published := _published_subject(m.group(2), claim.names)):
            readings += _price_readings(published, field, f"${m.group(1)}/month")
            if field == "offering.subscription.usage_allowance":
                readings.append(Reading(subject=published,
                                        value=f"{m.group(2)} {m.group(3)}".strip()))

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip() for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    for table in tables:
        columns = [j for j, cell in enumerate(table[0]) if _published_subject(cell, aliases)]
        for row in table[1:]:
            label = normalise_name(row[0])
            cells = [(table[0][j], row[j]) for j in columns if j < len(row)]
            if label == "price":
                for published, cell in cells:
                    readings += _price_readings(published, field, cell)
            elif label == "supported models" and field == "offering.subscription.models_covered":
                readings += [Reading(subject=n, value=_model_list(c)) for n, c in cells]
            elif label in {"quota", "quota windows"} \
                    and field == "offering.subscription.usage_allowance":
                readings += [Reading(subject=n, value=c) for n, c in cells]
            if published := _published_subject(row[0], aliases):
                prices = " | ".join(
                    f"{cell} {table[0][j] if j < len(table[0]) else ''}"
                    for j, cell in enumerate(row[1:], start=1))
                readings += _price_readings(published, field, prices)
                if field in {"offering.subscription.programmatic_or_agent_use",
                             "offering.subscription.usage_allowance"}:
                    readings += [Reading(subject=published, value=c) for c in row[1:] if c]

    # A help article about one plan ("What is the Enterprise plan?"): its sentences
    # are that plan's wording.
    title = next((m.group(1) for line in lines[:3]
                  if (m := re.match(r"^What is the (.+?)\?$", line))), None)
    if title and (published := _published_subject(title, aliases)):
        if field in {"offering.subscription.programmatic_or_agent_use",
                     "offering.subscription.usage_allowance"}:
            readings += [Reading(subject=published, value=sentence) for line in lines
                         for sentence in re.split(r"(?<=[.!?])\s+", line) if sentence]
        if field == "offering.subscription.usage_allowance":
            # A line labelled with this plan ("Premium seats: …") states its allowance.
            for line in lines:
                label, sep, statement = line.partition(":")
                if sep and (published := _published_subject(label, aliases)) \
                        and (m := _INCLUDES.search(statement)):
                    readings.append(Reading(subject=published, value=m.group(1)))
        if field == "offering.subscription.billing_period":
            # Only what the plan itself is billed by: a sentence about its seat,
            # plan or subscription ("Billed monthly in arrears" for usage is not).
            for line in lines:
                for sentence in re.split(r"(?<=[.!?])\s+|\s*\|\s*", line):
                    text_ = sentence.casefold()
                    if not re.search(r"\b(?:seats?|plans?|subscriptions?|priced)\b", text_):
                        continue
                    for word, period in (("billed annually", "annual"),
                                         ("billed monthly", "monthly")):
                        if word in text_:
                            readings.append(Reading(subject=published, value=period))

    if field == "offering.subscription.models_covered":
        for i, line in enumerate(lines):
            if m := re.match(r"^All plans support (.+?)\.?$", line):
                readings.append(Reading(subject=subject, value=m.group(1)))
            if re.match(r"^#+\s*Models$", line):
                listed = []
                for later in lines[i + 1:]:
                    if later.startswith("#"):
                        break
                    listed.append(later)
                readings.append(Reading(subject=subject, value=", ".join(listed)))
    return readings


#: A card heading that carries its own price: "Moderato — ¥99/month".
_PRICED_HEADING = re.compile(r"^\S.*?\s[—–-]\s*[$¥]\s?[0-9]")


def _card_heading(line: str, aliases: Sequence[str]) -> str | None:
    """A plan card's heading: the plan's name alone (markdown marks allowed), or its
    name followed by a dash and a price."""
    if published := _published_subject(line.lstrip("#").strip(), aliases):
        return published
    if _PRICED_HEADING.match(line):
        name = re.split(r"\s[—–-]\s", line, maxsplit=1)[0]
        return _published_subject(name, aliases)
    return None


def _plan_title_boundary(line: str, names: Sequence[str]) -> bool:
    """Close a price search at another plan title; this never binds a reading."""
    if _published_subject(line, names):
        return True
    candidate = normalise_name(line.replace("+", " plus "))
    # A name extended by a tier prefix or suffix is only a rejection signal.
    # Generic descriptions before a price, such as "Power use", remain content.
    return any(candidate.startswith(name + " ") or candidate.endswith(" " + name)
               for raw in names if (name := normalise_name(raw.replace("+", " plus "))))


def _card_lines(lines: list[str], aliases: Sequence[str]) -> list[tuple[str, str]]:
    """The lines of the plan's card after its price, up to the next card.

    The next card starts at a markdown heading, a priced heading, or a short line
    (three words or fewer, no amount) that a price follows within four lines.
    """
    out: list[tuple[str, str]] = []
    for i, line in enumerate(lines):
        if not (published := _card_heading(line, aliases)):
            continue
        priced = bool(_PRICED_HEADING.match(line))
        taken = 0
        for j in range(i + 1, min(len(lines), i + 40)):
            later = lines[j]
            has_amount = bool(re.search(r"[$¥]\s?[0-9]", later))
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or (j + 1 < len(lines) and re.match(r"[$¥]\s?[0-9]", lines[j + 1])
                        and _plan_title_boundary(later, aliases))):
                break
            if not priced:
                priced = has_amount  # the card's price, a heading line included
                continue
            if (later.startswith("#") or _PRICED_HEADING.match(later)
                    or re.match(r"(?i)compare\b", later) or taken >= 15):
                break
            taken += 1
            short = len(later.split()) <= 3 and not has_amount and not re.search(r"[0-9]", later)
            # A short line with a bare price close after it is the next card's name;
            # a priced heading ("Allegretto — ¥199/month") ends the card itself.
            upcoming = next((n for n in lines[j + 1:j + 5] if re.search(r"[$¥]\s?[0-9]", n)), None)
            if short and upcoming is not None and not _PRICED_HEADING.match(upcoming):
                break
            out.append((published, re.sub(r"^[-*•]\s+", "", later)))
    return out


def _sentences(line: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", line.strip()) if s]


def _statement_subjects(statement: str, names: Sequence[str]) -> list[str]:
    """Published names in a clause's grammatical subject, never its predicate."""
    label, sep, _ = statement.partition(":")
    if sep and (published := _published_subject(label, names)):
        return [published]
    if inverse := re.fullmatch(r"(?i)Codex\s+is\s+(?:not\s+)?included\s+with\s+(.+?)\.?", statement):
        published = _published_subject(inverse.group(1), names)
        return [published] if published else []
    opening = re.sub(r"(?i)^(?:with|your|the)\s+", "", statement.strip())
    subject = re.split(
        r"(?i)\s+(?:also\s+)?(?:include[sd]?|unlock[sd]?|uses?|costs?|has|have|"
        r"is|are|doesn't|don't|does|do|will|can|no longer|never|covers?|provides?|offers?)\b|,",
        opening, maxsplit=1,
    )[0]
    candidates = [part.strip() for part in re.split(r"(?i)\s+(?:and|or)\s+|,\s*", subject)]
    found = []
    for candidate in candidates:
        plan_noun = re.search(r"(?i)\s+plans?$", candidate)
        variants = [candidate, candidate[:plan_noun.start()]] if plan_noun else [candidate]
        for variant in variants:
            if published := _published_subject(variant, names):
                found.append(published)
                break
    return list(dict.fromkeys(found))


def _plan_scope(claim: Claim, lines: list[str], *, articles: bool = True,
                tiers_only: bool = False) -> list[tuple[str, str]]:
    """Sentences and clauses that speak for the claim's plan.

    * every sentence of a help article titled "What is the <plan>?", unless
      ``articles`` is false (an article about a plan family also speaks for each
      of its tiers, so a tier's own number must come from a clause naming it);
    * a clause naming a distinctive alias (two words or more, such as "Max 5x" or
      "Pro $100"; a clause is split at ", while" and ";");
    * a sentence naming a one-word alias followed by "plan" or "plans" ("With Pro
      and Max plans, ...");
    * a sentence about "each plan", "every plan" or "all plans".

    ``tiers_only`` keeps only clauses naming a tier: a distinctive alias that is
    not a family name ("Team plan", "Max plan"), which sibling tiers share. It is
    what a tier's own number (a multiplier) is read from.
    """
    names = tuple(name for name in claim.names if not tiers_only
                  or (len(normalise_name(name).split()) >= 2
                      and not re.search(r"(?i) plans?$", name)))
    title = next((m.group(1) for line in lines[:3]
                  if (m := re.match(r"^What is the (.+?)\?$", line))), None)
    if articles and not tiers_only and title and (published := _published_subject(title, names)):
        return [(published, s) for line in lines for s in _sentences(line)]
    scoped: list[tuple[str, str]] = []
    for line in lines:
        for sentence in _sentences(line):
            normal = normalise_name(sentence)
            if not tiers_only and re.match(r"(?:each|every|all) (?:\w+ )?plans?\b", normal):
                scoped.append((claim.names[0], sentence))
                continue
            for clause in re.split(r",\s*while\s+|;\s+", sentence):
                # A label can introduce another sentence's scoped clause.
                clauses = [clause, clause.partition(":")[2]] if ":" in clause else [clause]
                for piece in clauses:
                    scoped.extend((published, piece)
                                  for published in _statement_subjects(piece, names))
    return scoped


def _without_aliases(clause: str, names: Sequence[str]) -> str:
    for name in sorted(names, key=len, reverse=True):
        clause = re.sub(re.escape(name), " ", clause, flags=re.IGNORECASE)
    return clause


_TIMES = {"two": 2, "four": 4, "five": 5, "six": 6, "ten": 10, "fourteen": 14, "twenty": 20}
_MULTIPLE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:[x×](?![a-z0-9])|times\b)|\b(two|four|five|six|ten|"
    r"fourteen|twenty)\s+times\b", re.IGNORECASE)
_BASE = re.compile(
    r"(?:\bthan\b|\bvs\.?|^\s*(?=the\b))\s*(?:the\s+)?([A-Z][A-Za-z0-9$ ]*?)"
    r"(?:'s\b|\s+plan\b|\s+limits?\b|\s*[.,;:*]|\s*$)")


def _multiples(provider: str, clause: str) -> list[tuple[float, str | None]]:
    """(multiplier, base plan id) for each "5x ... than Plus" or "five times the Pro
    plan's" in ``clause``. The base plan id is the provider's plan whose ID is the
    base's name: "AI Pro" is ``<provider>/subscription/ai-pro``."""
    out = []
    for m in _MULTIPLE.finditer(clause):
        number = float(m.group(1)) if m.group(1) else float(_TIMES[m.group(2).casefold()])
        tail = clause[m.end():]
        tail = re.sub(r"^\s*(?:(?:more|higher)\s+)?(?:usage\s+)?(?:limits\s+)?", " ", tail,
                      flags=re.IGNORECASE)
        base = _BASE.search(tail)
        plan = (f"{provider}/subscription/{normalise_name(base.group(1)).replace(' ', '-')}"
                if base else None)
        out.append((number, plan))
    return out


#: A five-hour allowance window, as providers write it.
_FIVE_HOURS = re.compile(r"\b(?:five|5)[- ]hours?\b", re.IGNORECASE)
_NOT_A_WINDOW = re.compile(r"\bno (?:five|5)[- ]hour|\bhours? per week\b", re.IGNORECASE)

#: Words that name where a plan can be used (MODEL-200's surfaces).
_SURFACE_WORDS = (
    (re.compile(r"\bweb\b", re.IGNORECASE), "chat_app"),
    (re.compile(r"\bdesktop\b", re.IGNORECASE), "desktop_app"),
    (re.compile(r"\b(?:mobile|iOS|Android)\b", re.IGNORECASE), "mobile_app"),
    (re.compile(r"\bClaude Code\b"), "coding_tool:claude-code"),
    (re.compile(r"\bCodex\b.*\bCLI\b|\bCLI\b.*\bCodex\b"), "coding_tool:codex-cli"),
    (re.compile(r"\bCopilot CLI\b"), "coding_tool:copilot-cli"),  # MODEL-205
)
#: Read only in a paragraph that opens with the plan's own list sentence
#: (``_vendor_layouts``): other providers' pages name Cursor as a place their own
#: tool runs ("VS Code, Cursor and other VS Code forks"), which is not a surface.
#: "Cursor Models" and the like are not the editor.
_VENDOR_SURFACE_WORDS = (
    *_SURFACE_WORDS,
    (re.compile(r"\bCursor\b(?!\s+(?:Models|Token|Router|SDK|CLI|for\s+iOS))"),
     "coding_tool:cursor"),
)


#: A sentence that opens with a list of plans and "include(s)": "Pro, Pro Plus, and
#: Ultra include unlimited tab completions", "Pro includes GPT-5.6 Terra, ...".
_LISTED_PLANS = re.compile(
    r"^(?P<plans>[A-Z][^.:;]{0,80}?)\s+(?:also\s+)?includes?\s+(?P<rest>.+?)\.?$")


def _listed_plan_sentences(claim: Claim, lines: list[str]) -> list[tuple[str, str, str, str]]:
    """(subject, paragraph, sentence, inclusion) for each sentence whose opening
    list of plans names the claim's plan exactly ("Pro" is not "Pro+")."""
    out = []
    for line in lines:
        for sentence in _sentences(line):
            m = _LISTED_PLANS.match(sentence)
            if not m:
                continue
            plans = [p.strip() for p in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group("plans"))
                     if p.strip()]
            if all(len(p.split()) <= 3 for p in plans):
                out.extend((published, line, sentence, m.group("rest")) for plan in plans
                           if (published := _published_subject(plan, claim.names)))
    return out


def _pool_models(pool: str, lines: list[str]) -> list[str]:
    """The models a usage pool covers: those "The <pool> pool includes ..." names, and
    the rows of the first table after a heading that is the pool's name."""
    out: list[str] = []
    named = re.compile(rf"^The {re.escape(pool)} pool includes (.+?)\.?$", re.IGNORECASE)
    for line in lines:
        for sentence in _sentences(line):
            if m := named.match(sentence):
                out += [s.strip() for s in re.split(r",|\band\b", m.group(1)) if s.strip()]
    for i, line in enumerate(lines):
        if line.casefold() != pool.casefold():
            continue
        rows: list[str] = []
        for later in lines[i + 1:]:
            if "|" in later:
                rows.append(later.split("|", 1)[0].strip())
            elif rows:
                break
        out += [row for row in rows if normalise_name(row) not in {"", "name"}]
        break
    return out


def _vendor_layouts(claim: Claim, text: str) -> list[Reading]:
    """The layouts of the subscription-only vendors' plan pages (MODEL-205).

    * a sentence opening with a list of plans and "include(s)": what follows is what
      those plans include (models, allowance, agent use), and the surfaces its
      paragraph names are where they work;
    * a plan-column table whose cells are "Included" or "Not included" (GitHub
      Docs, read with the ``html-icon-labels`` normaliser): the rows the plan's
      column includes are the models it covers;
    * a plan's row in a table: each cell is read with its column heading
      ("Total monthly AI credits: 1,500"), and a price "per month" is monthly;
    * a plan table whose pool columns say "Included" (Cursor's "Cursor Models",
      "Other Models"): the plan covers each included pool's models;
    * a plan card ending in "Get <plan>": the lines after its price are its features.

    Plan names are matched exactly, case aside, so a sibling ("Copilot Pro+" beside
    "Copilot Pro") never confirms the claim's plan.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    names = claim.names
    subject, field = claim.names[0], claim.field
    models = field == "offering.subscription.models_covered"
    wording = field in {"offering.subscription.usage_allowance",
                        "offering.subscription.programmatic_or_agent_use"}
    readings: list[Reading] = []

    for published, paragraph, sentence, rest in _listed_plan_sentences(claim, lines):
        if models:
            readings.append(Reading(subject=published, value=rest))
        if wording:
            readings.append(Reading(subject=published, value=sentence))
        if field == "offering.subscription.surfaces":
            found = sorted({s for word, s in _VENDOR_SURFACE_WORDS if word.search(paragraph)})
            if found:
                readings.append(Reading(subject=published, value=", ".join(found)))
    if field == "offering.subscription.programmatic_or_agent_use":
        readings += [Reading(subject=subject, value=s) for line in lines
                     for s in _sentences(line) if re.match(r"(?i)^all plans include\b", s)]

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip() for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    for table in tables:
        header, rows = table[0], table[1:]
        if models:
            for j in (j for j, cell in enumerate(header) if _published_subject(cell, names)):
                cells = [normalise_name(row[j]) for row in rows if j < len(row)]
                if cells and set(cells) <= {"included", "not included"}:
                    included = [row[0] for row in rows
                                if j < len(row) and normalise_name(row[j]) == "included"]
                    readings.append(Reading(subject=header[j], value=", ".join(included)))
        for row in rows:
            if not row or not (published := _published_subject(row[0], names)):
                continue
            pairs = [(h, c) for h, c in zip(header[1:], row[1:]) if h and c]
            if field == "offering.subscription.usage_allowance":
                readings += [Reading(subject=published, value=f"{h}: {c}") for h, c in pairs]
            if field == "offering.subscription.billing_period" and any(
                    re.search(r"[$¥]\s?[0-9]", c)
                    and re.search(r"(?i)\bper (?:\w+ ){0,3}month\b|/\s*mo\b", f"{h} {c}")
                    for h, c in pairs):
                readings.append(Reading(subject=published, value="monthly"))
            if normalise_name(header[0]) == "plan":
                pools = [h for h, c in pairs if normalise_name(c) == "included"]
                covered = [m for pool in pools for m in _pool_models(pool, lines)]
                if models and covered:
                    readings.append(Reading(subject=published,
                                            value=", ".join(dict.fromkeys(covered))))
                if field == "offering.subscription.usage_allowance" and pools:
                    readings += [Reading(subject=published, value=s) for line in lines
                                 for s in _sentences(line) if "usage pools" in s.casefold()]

    if wording:
        for i, line in enumerate(lines):
            get = re.fullmatch(r"(?i)Get\s+(.+)", line)
            if not get or not (published := _published_subject(get.group(1), names)):
                continue
            # The card's own price: walking back past another card's "Get ..." line
            # would borrow that card's price and features, so a card with no price of
            # its own gives no reading.
            price = None
            for j in range(i - 1, max(-1, i - 25), -1):
                if re.search(r"[$¥]\s?[0-9]", lines[j]):
                    price = j
                    break
                if re.match(r"(?i)^get \S", lines[j]):
                    break
            if price is not None:
                readings += [Reading(subject=published, value=later)
                             for later in lines[price + 1:i]]
    return readings


def _plan_facts(claim: Claim, text: str) -> list[Reading]:
    """MODEL-200's plan facts, read from text scoped to the plan (MODEL-201)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    aliases = claim.names
    field = claim.field
    provider = claim.subject.split("/", 1)[0]
    readings: list[Reading] = []

    if field in {"offering.subscription.usage_allowance",
                 "offering.subscription.programmatic_or_agent_use"}:
        readings += [Reading(subject=published, value=line)
                     for published, line in _card_lines(lines, aliases)]
        for line in lines:
            label, sep, statement = line.partition(":")
            if sep and statement.strip() and (published := _published_subject(label, aliases)):
                readings.append(Reading(subject=published, value=line))

    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in [*lines, ""]:
        if "|" in line:
            current.append([cell.strip().rstrip("*") for cell in line.split("|")])
        elif current:
            tables.append(current)
            current = []
    columns_of = [
        (table, [j for j, cell in enumerate(table[0]) if _published_subject(cell, aliases)])
        for table in tables
    ]

    if field == "offering.subscription.families_covered":
        families = default_registry().families()
        for table, columns in columns_of:
            for column in columns:
                covered = []
                for row in table[1:]:
                    label = normalise_name(row[0])
                    matched = [f.id for f in families
                               if normalise_name(f.name) == label
                               or normalise_name(f.name).endswith(" " + label)]
                    cell = normalise_name(row[column]) if column < len(row) else ""
                    if len(matched) == 1 and cell not in {"", "no", "usage credits", "n a"}:
                        covered.append(matched[0])
                if covered:
                    readings.append(Reading(subject=table[0][column], value=", ".join(covered)))
        return readings

    scope = _plan_scope(claim, lines)
    if field == "offering.subscription.allowance.window":
        quota = [(table[0][j], row[j]) for table, columns in columns_of for row in table[1:]
                 if normalise_name(row[0]) in {"quota", "quota windows"}
                 for j in columns if j < len(row)]
        for published, piece in [*scope, *quota]:
            if _FIVE_HOURS.search(piece) and not _NOT_A_WINDOW.search(piece):
                readings.append(Reading(subject=published, value="five hours"))
                break
    if field in {"offering.subscription.allowance.multiplier",
                 "offering.subscription.allowance.relative_to"}:
        tier = [(published, f"{m.group(1)} {m.group(2)}") for line in lines
                if (m := re.match(r"^\$\s?[0-9.]+\s*/\s*month:\s*(\d+x)\s*(.*)$", line,
                                  re.IGNORECASE))
                and (published := _published_subject(m.group(1), aliases))]
        own = _plan_scope(claim, lines, tiers_only=True)
        for published, clause in [*((name, _without_aliases(c, claim.names)) for name, c in own),
                                  *tier]:
            for number, plan in _multiples(provider, clause):
                if plan is None:
                    continue  # a multiple of nothing named ("Max 5x and 20x plans")
                value = plan if field.endswith("relative_to") else f"{number:g}"
                readings.append(Reading(subject=published, value=value))
    if field == "offering.subscription.surfaces":
        # Every surface the plan's text names: a surface it does not name is absent,
        # so a claim missing one the page names is wrong, not partial.
        found = sorted({surface for _, sentence in scope
                        for word, surface in _SURFACE_WORDS if word.search(sentence)})
        if found:
            readings.append(Reading(subject=scope[0][0], value=", ".join(found)))
    return readings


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


#: A Metric | Price row label, as normalised, and the price kind it states.
_METRIC_KINDS = {
    "input": "input", "cached input": "cached_input", "input cached": "cached_input",
    "output": "output", "batch input": "batch_input", "batch output": "batch_output",
}
#: Words in a section heading that make its tables something other than the
#: standard, cached or batch token prices of the page's model.
_OTHER_TIER = re.compile(
    r"(?i)fine[- ]?tun|training|flex|priority|fast|long[- ]context|regional|audio|image|"
    r"realtime|video|embedding|search|tool")
_BATCH_TIER = re.compile(r"(?i)(?<!non[- ])(?<!non)\bbatch\b")
_MODEL_DECLARATION = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:model id|default snapshot)\s*:\s*`?([A-Za-z0-9._:/-]+)`?\s*$")
_HALF_BATCH = re.compile(r"(?i)\bbatch(?: and flex)? (?:are |is )?priced at 50%")
#: A cell holding an amount of money; a pipe row with none is a table header.
_AMOUNT = re.compile(r"(?i)[$€£¥]\s*\d|\d\s*(?:usd|eur)\b")
_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?$")
#: Words a section heading may use without naming a model. A heading with any
#: other word may name a model, so a table under it is not the declared model's.
_SECTION_WORDS = frozenset(
    "pricing price prices text token tokens standard non batch cached caching cache prompt "
    "rate rates cost costs fee fees billing usage per 1m 1k api the and of model details "
    "fine tuning training flex priority fast long context regional audio image images "
    "realtime video embedding embeddings search tool tools processing mode modes tier tiers "
    "limits models overview available all list summary table tables plan plans paid on demand "
    "charges".split())
#: A parenthetical after "Price" that names the unit of a standard price.
_PRICE_UNIT = re.compile(r"(?i)\b(?:per|tokens?|mtok|ktok|million|thousand|units?|1m|1k)\b")


def _price_column_tier(header: str) -> str | None:
    """The tier a ``Price`` column states, ``"ambiguous"``, or None for another column.

    ``Price`` and ``Price (per 1M tokens)`` are the standard price. ``Price (batch)``,
    ``Batch price`` and the like are tier columns, never the standard price.
    """
    text = header.replace("*", "").replace("`", "").strip().lower()
    words = set(normalise_name(text).split())
    if "price" not in words and "prices" not in words:
        return None
    if words & {"batch"} and not re.search(r"non[- ]?batch", text):
        return "batch"
    if any(word.startswith("cach") for word in words):
        return "cached"
    if text == "price":
        return "standard"
    if (unit := re.fullmatch(r"price\s*\(([^)]*)\)", text)) and _PRICE_UNIT.search(unit.group(1)):
        return "standard"
    return "ambiguous"


def _cell(text: str) -> str:
    return normalise_name(text.replace("*", "").replace("`", ""))


def _heading_path(headings: tuple[tuple[int, str], ...], line: str
                  ) -> tuple[tuple[int, str], ...] | None:
    """The Markdown headings open after ``line``, or None when it is not a heading.

    Each entry is ``(level, text)``. A heading closes every open heading at its
    level or below. A line with a pipe is a table row, never a heading.
    """
    stripped = line.strip()
    if "|" in stripped or not (heading := re.match(r"^(#{1,6})\s+(.*)$", stripped)):
        return None
    level = len(heading.group(1))
    return (*((lvl, h) for lvl, h in headings if lvl < level), (level, heading.group(2)))


@dataclass(frozen=True)
class _PriceSection:
    """One ``Metric | Price`` table: its heading path, tier and stated amounts."""

    headings: tuple[str, ...]
    tier: str  # "standard", "batch", "other" or "ambiguous"
    found: Mapping[str, tuple[str, ...]]
    #: The table's line numbers in the text, its header and rules included.
    lines: tuple[int, ...] = ()


@dataclass(frozen=True)
class MetricPriceTable:
    """The token prices a model page states in ``Metric | Price`` tables.

    OpenAI's Markdown model pages state them as ``| Metric | Price | Unit |`` rows
    (MODEL-423). The parse is strict, and it reads the normalised text the
    verifier sees, which has no blank lines.

    - A table ends at a heading or any other line without a pipe, at a
      header-shaped row (no amount of money, or a ``|---|`` rule after its first
      row), and where the column count changes.
    - A table counts for a claim only when a heading above it names the claim's
      model, every other heading above it is a section heading (``Pricing``,
      ``Text tokens``), and the page declares exactly that one model ID. A
      heading that may name another model reads nothing.
    - The standard price column is ``Price`` or ``Price (<unit>)``. ``Price
      (batch)`` and ``Batch price`` are batch columns, ``Price (cached)`` a cached
      column. Any other price column, or two of a kind, reads nothing.
    - A standard section's table states standard prices, a batch section's table
      states batch prices, and cached, fine-tuning and other sections are not
      read. In a batch section a ``Price (batch)`` column is the batch price, and
      a plain ``Price`` column is one only when it is the only price column. A kind
      stated with two amounts, or two standard tables, reads nothing.
    """

    sections: tuple[_PriceSection, ...]
    #: Every model ID the page declares.
    models: frozenset[str]
    half_batch: bool

    @classmethod
    def read(cls, text: str) -> MetricPriceTable | None:
        """The page's price tables, or None when it has no Metric | Price table."""
        sections: list[_PriceSection] = []
        headings: tuple[tuple[int, str], ...] = ()
        table: list[list[str]] = []
        table_lines: list[int] = []

        def close() -> None:
            if not table:
                return
            table_header = list(table[0])
            header = [_cell(cell) for cell in table_header]
            rows = list(table[1:])
            lines = tuple(table_lines)
            table.clear()
            table_lines.clear()
            columns: dict[str, list[int]] = defaultdict(list)
            for i, cell in enumerate(table_header):
                if (column_tier := _price_column_tier(cell)) is not None:
                    columns[column_tier].append(i)
            if "metric" not in header or not columns:
                return
            path = " ".join(h for _, h in headings)
            tier = ("other" if _OTHER_TIER.search(path) or re.search(r"(?i)cach", path)
                    else "batch" if _BATCH_TIER.search(path) else "standard")
            if columns["ambiguous"] or any(len(columns[kind]) > 1
                                           for kind in ("standard", "batch", "cached")):
                tier = "ambiguous"  # which column states which price is not clear
            elif tier == "standard" and not columns["standard"]:
                tier = "ambiguous"
            elif tier == "batch" and (columns["cached"]
                                      or not (columns["standard"] or columns["batch"])):
                tier = "ambiguous"
            metric_col = header.index("metric")
            price_col = columns["standard"][0] if columns["standard"] else None
            batch_col = columns["batch"][0] if columns["batch"] else None
            cached_col = columns["cached"][0] if columns["cached"] else None
            found: dict[str, list[str]] = defaultdict(list)
            for row in rows:
                cells = [cell.replace("*", "").strip() for cell in row]
                kind = _METRIC_KINDS.get(_cell(cells[metric_col]))
                if kind is None or tier in {"other", "ambiguous"}:
                    continue
                if tier == "batch":
                    # In a batch section a "Price (batch)" column is the batch price,
                    # and a plain Price column is one only when it is the only price
                    # column. Both, stating different amounts, read nothing (MODEL-423).
                    kind = {"input": "batch_input", "output": "batch_output"}.get(kind, kind)
                    if kind in {"batch_input", "batch_output"}:
                        found[kind] += [cells[col] for col in (batch_col, price_col)
                                        if col is not None and cells[col]]
                    continue
                found[kind].append(cells[price_col])
                if batch_col is not None and kind in {"input", "output"} and cells[batch_col]:
                    found[f"batch_{kind}"].append(cells[batch_col])
                if cached_col is not None and kind == "input" and cells[cached_col] \
                        and tier == "standard":
                    found["cached_input"].append(cells[cached_col])
            sections.append(_PriceSection(
                tuple(h for _, h in headings), tier,
                {kind: tuple(values) for kind, values in found.items()}, lines))

        for number, line in enumerate(text.splitlines()):
            stripped = line.strip()
            if "|" not in stripped:
                close()
                headings = _heading_path(headings, stripped) or headings
                continue
            if _SEPARATOR.match(stripped):
                if len(table) != 1:  # a rule under a header belongs to it
                    close()
                else:
                    table_lines.append(number)
                continue
            cells = stripped.strip("|").split("|")
            if table and (len(cells) != len(table[0]) or not _AMOUNT.search(stripped)):
                close()  # a new column count or a header-shaped row starts a table
            table.append(cells)
            table_lines.append(number)
        close()
        if not sections:
            return None
        return cls(tuple(sections), frozenset(_MODEL_DECLARATION.findall(text)),
                    bool(_HALF_BATCH.search(text)))

    @classmethod
    def outside(cls, text: str) -> str:
        """``text`` without the tables this reader owns, for the looser price readers.

        Only this reader reads a ``Metric | Price`` table, so its refusal of one
        stands (MODEL-426). Prices stated elsewhere on the page stay readable.

        One exception keeps the looser readers' reading of HTML and plain-text
        pages, which have no Markdown headings: when the page's only table has no
        heading above it and clear price columns, the looser readers read it by the
        line directly above it, as before MODEL-426. With two or more tables and
        no headings, which table is whose is not clear, so none is left to them.
        """
        table = cls.read(text)
        if table is None:
            return text
        [only, *more] = table.sections
        if not more and not only.headings and only.tier != "ambiguous":
            return text
        owned = {number for section in table.sections for number in section.lines}
        return "\n".join(line for number, line in enumerate(text.splitlines())
                         if number not in owned)

    def reading(self, claim: Claim) -> Reading:
        """The page's price for the claim, or an empty reading when it states none."""
        name = (_published_subject(next(iter(self.models)), claim.names)
                if len(self.models) == 1 else None)
        own = [section for section in self.sections
               if name is not None and self._under(section.headings, claim.names)]
        prices = self._prices(own)
        value = prices.get(claim.field.removeprefix("offering.price."))
        return Reading(subject=name, value=value, unit=claim.unit)

    @staticmethod
    def _under(headings: Sequence[str], names: Sequence[str]) -> bool:
        """Whether a table under ``headings`` sits under the claim model's own heading.

        ``names`` lists the registered names and aliases. Every heading above
        the table must either name the claim's model or be a section heading
        (``Pricing``, ``Text tokens``), and one must name the model. Any other
        heading, above or below the model's own, may name another model, so the
        table is not read. ``OfferingPriceExtractor`` uses the same rule (MODEL-426).

        Headings are compared whole, and section words word by word. A heading that
        names two models (``Example Mini, Example Maxi``) or labels one
        (``Models: Example Mini``) is not the model's own heading, so a table under
        it reads nothing. That misses a price rather than risk another model's.
        """
        named = False
        for heading in headings:
            normal = normalise_name(heading.replace("*", "").replace("`", ""))
            if _published_subject(heading, names):
                named = True
            elif not set(normal.split()) <= _SECTION_WORDS:
                return False
        return named

    def _prices(self, sections: list[_PriceSection]) -> dict[str, str]:
        if any(section.tier == "ambiguous" for section in sections) \
                or sum(section.tier == "standard" for section in sections) != 1:
            return {}
        found: dict[str, set[str]] = defaultdict(set)
        for section in sections:
            for kind, values in section.found.items():
                found[kind].update(values)
        for kind in ("input", "output"):
            if self.half_batch and len(found[kind]) == 1:
                base = parse_quantity(next(iter(found[kind])), "usd_per_1m_tokens")
                if base is not None:
                    found[f"batch_{kind}"].add(f"${_decimal_text(base.number / 2)}")
        return {kind: next(iter(values)) for kind, values in found.items()
                if len({_price_key(v) for v in values}) == 1}


def _price_key(text: str) -> str:
    quantity = parse_quantity(text, "usd_per_1m_tokens")
    return text if quantity is None else repr(quantity.number)


def _decimal_text(number: float) -> str:
    return f"{number:.10f}".rstrip("0").rstrip(".")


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


ARCHITECTURE_FACTS = frozenset(
    {
        "model.architecture",
        "model.parameters_total",
        "model.parameters_active",
        "model.experts_total",
        "model.experts_per_token",
    }
)
DENSE_ARCHITECTURES = frozenset(
    {
        ArchitectureType.DENSE_TRANSFORMER.value,
        ArchitectureType.ENCODER_ONLY.value,
    }
)
_ROUTED_EXPERTS = ("n_routed_experts", "num_local_experts", "num_experts", "moe_num_experts")
_EXPERTS_PER_TOKEN = (
    "num_experts_per_tok",
    "num_experts_per_token",
    "moe_topk",
    "moe_top_k",
    "top_k_experts",
    "router_top_k",
)
_DENSE_DECODERS = frozenset(
    {
        "llama",
        "mistral",
        "qwen2",
        "qwen3",
        "gemma",
        "gemma2",
        "gemma3",
        "gemma3_text",
        "gemma4",
        "gemma4_text",
        "phi",
        "phi3",
        "phi4",
        "gpt2",
        "gpt_neox",
        "gptj",
        "opt",
        "bloom",
        "falcon",
        "mpt",
        "olmo",
        "olmo2",
        "stablelm",
        "starcoder2",
    }
)


def _hf_json(text: str) -> Mapping[str, Any] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, Mapping) else None


def _hf_config(text: str) -> Mapping[str, Any] | None:
    data = _hf_json(text)
    if data is None:
        return None
    if "config" in data:
        if not isinstance(data.get("id"), str) or not isinstance(data["config"], Mapping):
            return None
        data = data["config"]
    if "text_config" in data:
        if not isinstance(data["text_config"], Mapping):
            return None
    recognised = {
        "model_type",
        "architectures",
        "num_attention_heads",
        "n_head",
        "n_heads",
        "num_heads",
        *_ROUTED_EXPERTS,
    }
    if not any(set(part).intersection(recognised) for part in _config_maps(data)):
        return None
    return data


def _config_maps(
    config: Mapping[str, Any], *, text_only: bool = False,
) -> Iterable[Mapping[str, Any]]:
    pending: list[Any] = [config]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            yield item
            pending.extend(
                value for key, value in item.items()
                if not text_only or not _nontext_tower_key(key)
            )
        elif isinstance(item, list):
            pending.extend(item)


def _expert_count(config: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    values = []
    for part in _config_maps(config):
        for key in keys:
            if key not in part:
                continue
            raw = part[key]
            members = raw if isinstance(raw, list) else [raw]
            if not members or any(type(n) is not int or n < 0 for n in members):
                return None
            values.extend(n for n in members if n > 0)
    return values[0] if values and len(set(values)) == 1 else None


def _expert_settings_block_dense(config: Mapping[str, Any]) -> bool:
    flags = {"enable_moe_block", "enable_moe", "use_moe", "moe_enabled"}
    settings = [
        (key.casefold(), value)
        for part in _config_maps(config)
        for key, value in part.items()
        if "expert" in key.casefold() or "moe" in key.casefold()
    ]
    disabled = any(key in flags and value is False for key, value in settings)
    for key, value in settings:
        if value is None or (key in flags and value is False):
            continue
        if not disabled and key in {*_ROUTED_EXPERTS, *_EXPERTS_PER_TOKEN, "n_shared_experts"}:
            members = value if isinstance(value, list) else [value]
            if members and all(n is False or (type(n) is int and n in {0, 1}) for n in members):
                continue
        return True
    return False


def _populated_ple(config: Mapping[str, Any]) -> bool:
    return any(
        key == "hidden_size_per_layer_input"
        and type(value) in {int, float}
        and value > 0
        for part in _config_maps(config)
        for key, value in part.items()
    )


def _nontext_tower_key(key: str) -> bool:
    return key.casefold() in {"img_processor", "audio_processor", "visual"} or bool(
        re.search(
            r"(?:vision|audio|image|video|speech).*?(?:config|encoder|tower)"
            r"|(?:encoder|tower).*?(?:vision|audio|image|video|speech)",
            key, re.I,
        )
    )


def _nontext_tower(config: Mapping[str, Any]) -> bool:
    return any(
        value is not None
        and _nontext_tower_key(key)
        for part in _config_maps(config)
        for key, value in part.items()
    )


def hf_config_architecture(config: Mapping[str, Any]) -> str | None:
    """Inspect every level; routed experts win, and dense decoders are allowlisted.

    Shared experts never contribute to the routed count. Populated expert or
    MoE settings block dense; null placeholders and explicit disable flags do not.
    Embedding tasks do not determine a backbone's architecture.
    """
    parts = list(_config_maps(config))
    if any(
        type(n) is int and n > 1
        for part in parts
        for key in _ROUTED_EXPERTS
        for n in (part[key] if isinstance(part.get(key), list) else [part.get(key)])
    ):
        return ArchitectureType.MOE.value
    if _expert_settings_block_dense(config):
        return None
    recurrent = re.compile(r"mamba|ssm|hybrid|rwkv|recurrent", re.I)
    if any(
        recurrent.search(key)
        or (key == "model_type" and isinstance(value, str) and recurrent.search(value))
        or (
            key in {"layer_types", "layers_block_type"}
            and isinstance(value, list)
            and any(
                isinstance(layer, str)
                and (recurrent.search(layer) or layer in {"linear_attention", "linear-attention"})
                for layer in value
            )
        )
        for part in parts
        for key, value in part.items()
    ):
        backbone = config.get("text_config", config)
        if isinstance(backbone, Mapping):
            attention = any(
                type(part.get(key)) is int and part[key] > 0
                for part in _config_maps(backbone, text_only=True)
                for key in ("num_attention_heads", "n_head", "n_heads")
            ) or any(
                layer in {"attention", "full_attention", "self_attention"}
                or (
                    re.search(r"(?:^|[_-])attention(?:$|[_-])", layer, re.I)
                    and re.search(r"(?:^|[_-])hybrid(?:$|[_-])", layer, re.I)
                )
                for part in _config_maps(backbone, text_only=True)
                for key in ("layer_types", "layers_block_type")
                if isinstance(part.get(key), list)
                for layer in part[key] if isinstance(layer, str)
            )
            if attention:
                return ArchitectureType.HYBRID_SSM_TRANSFORMER.value
            ssm = re.compile(r"mamba|ssm|rwkv|recurrent", re.I)
            if any(
                ssm.search(key)
                or (key == "model_type" and isinstance(value, str) and ssm.search(value))
                or (
                    key in {"layer_types", "layers_block_type"}
                    and isinstance(value, list)
                    and any(
                        isinstance(layer, str)
                        and (ssm.search(layer) or layer in {"linear_attention", "linear-attention"})
                        for layer in value
                    )
                )
                for part in parts
                for key, value in part.items()
            ):
                return ArchitectureType.SSM.value
        return None
    backbone = config.get("text_config", config)
    if not isinstance(backbone, Mapping):
        return None
    if (
        (
            isinstance(backbone.get("model_type"), str)
            and backbone["model_type"]
            in {
                "bert",
                "roberta",
                "xlm-roberta",
                "distilbert",
                "albert",
                "electra",
                "deberta",
                "deberta-v2",
                "modernbert",
                "nomic_bert",
            }
        )
        or (
            isinstance(backbone.get("architectures"), list)
            and any(
                isinstance(name, str) and name.endswith("ForMaskedLM")
                for name in backbone["architectures"]
            )
        )
    ):
        return ArchitectureType.ENCODER_ONLY.value
    if (
        isinstance(backbone.get("model_type"), str)
        and backbone["model_type"] in _DENSE_DECODERS
        and any(
            type(backbone.get(key)) is int and backbone[key] > 0
            for key in ("num_attention_heads", "n_head", "n_heads", "num_heads")
        )
    ):
        return ArchitectureType.DENSE_TRANSFORMER.value
    return None


def _hf_architecture_repo(url: str | None) -> tuple[str, str] | None:
    parts = _url_parts(url or "")
    if not parts or parts[0].casefold() != "huggingface.co":
        return None
    path = parts[1:]
    if len(path) in (4, 6) and path[:2] == ["api", "models"]:
        if len(path) == 6 and path[4] != "revision":
            return None
        return path[2], path[3]
    if (
        len(path) == 5
        and path[2] in {"raw", "resolve", "blob"}
        and path[4] in {"config.json", "README.md"}
    ):
        return path[0], path[1]
    return None


def _hf_bound_subject(claim: Claim, text: str, page_url: str | None) -> str | None:
    repo = _hf_architecture_repo(page_url)
    if repo is None:
        return None
    full = "/".join(repo)
    qualified = [name for name in claim.names if "/" in name]
    if qualified:
        # The full repository ID binds the owner as well as the model.
        bound = _published_subject(full, qualified)
    else:
        bound = _published_subject(repo[1], claim.names)
    if bound is None:
        return None
    data = _hf_json(text)
    if data is not None and ("config" in data or "safetensors" in data):
        if not isinstance(data.get("id"), str) or data["id"].casefold() != full.casefold():
            return None
    return _published_subject(repo[1], claim.names) or bound


class HFConfigExtractor:
    """Read backbone architecture and routed expert counts from a retained config."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="hf-config@1")
    fields = frozenset({"model.architecture", "model.experts_total", "model.experts_per_token"})

    def accepts(self, text: str) -> bool:
        return _hf_config(text) is not None

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        page_url: str | None = None,
        bindings: Sequence[tuple[str, str | None]] = (),
    ) -> list[Reading]:
        if claim.field not in self.fields:
            return []
        config = _hf_config(text)
        subject = _hf_bound_subject(claim, text, page_url)
        if (
            config is None
            or subject is None
            or not (page_url.endswith("/config.json") or "/api/models/" in page_url)
        ):
            return []
        if claim.field == "model.architecture":
            value = hf_config_architecture(config)
            return [Reading(subject, value)] if value is not None else []
        keys = _ROUTED_EXPERTS if claim.field == "model.experts_total" else _EXPERTS_PER_TOKEN
        value = _expert_count(config, keys)
        if (
            value is None
            or value <= 0
            or hf_config_architecture(config) != ArchitectureType.MOE.value
        ):
            return []
        return [Reading(subject, value, "experts")]


# --- Hugging Face structured readers (MODEL-558, Jamie 2026-11-25) -------------------------------
#
# Three deterministic readers for facts a Hub repository states in structured form: the context
# window in ``config.json`` and in README spec tables, the modalities in the repository's declared
# task (``pipeline_tag``), and weights openness in its file list. Each reads only when the page is
# not in doubt and abstains otherwise: an abstention is no reading, never a mismatch.

#: Architecture names whose ``max_position_embeddings`` is a generative model's window.
_HF_GENERATIVE_ARCHITECTURE = re.compile(r"(?:ForCausalLM|ForConditionalGeneration)$")


def _rope_window(scaling: Any, window: int) -> bool:
    """Whether a RoPE scaling block leaves ``window`` the stated whole window (MODEL-558).

    No scaling does. A YaRN scaling does when ``original_max_position_embeddings`` times
    ``factor`` is the window. A ``rope_type`` and a ``type`` that name different kinds, any
    other kind, or a malformed block do not."""
    if scaling is None:
        return True
    if not isinstance(scaling, Mapping):
        return False
    kinds = {scaling[key] for key in ("rope_type", "type") if key in scaling}
    original = scaling.get("original_max_position_embeddings")
    factor = scaling.get("factor")
    return kinds == {"yarn"} and not isinstance(original, bool) and isinstance(original, int) \
        and not isinstance(factor, bool) and isinstance(factor, (int, float)) \
        and original * factor == window


#: Config fields that also state a window. One that differs from ``max_position_embeddings``
#: makes the window unclear.
_HF_OTHER_WINDOW_KEYS = ("n_positions", "n_ctx", "max_sequence_length", "seq_length",
                         "max_seq_len", "model_max_length", "max_position_embeddings")


def hf_config_context_window(config: Mapping[str, Any]) -> int | None:
    """The text model's ``max_position_embeddings``, when it is the model's whole window.

    Read only for a generative architecture (``*ForCausalLM`` or ``*ForConditionalGeneration``;
    an encoder's or embedder's positional range is not its documented input limit), and only
    from the top-level text model: the config itself, or its one ``text_config``. It abstains
    when any other nested map that is not a vision, audio or other non-text tower states a
    window (an encoder or decoder subconfig), when both levels state one, when the text map's
    RoPE scaling is not ``_rope_window``, and when the parent carries a RoPE scaling over a
    ``text_config`` window. Any doubt is no reading.
    """
    architectures = config.get("architectures")
    if not isinstance(architectures, list) or not architectures or not all(
        isinstance(name, str) and _HF_GENERATIVE_ARCHITECTURE.search(name) for name in architectures
    ):
        return None
    text = config.get("text_config")
    if text is not None and not isinstance(text, Mapping):
        return None
    top_has = "max_position_embeddings" in config
    text_has = isinstance(text, Mapping) and "max_position_embeddings" in text
    if top_has == text_has:
        return None  # none stated, or two levels that could disagree
    holder = config if top_has else text
    # Every other map with a window (an encoder or decoder subconfig) makes the limit unclear.
    for key, value in config.items():
        if key == "text_config" or _nontext_tower_key(key) \
                or not isinstance(value, (Mapping, list)):
            continue
        if any("max_position_embeddings" in part for part in _config_maps(value)):
            return None
    if text_has:
        for part in _config_maps(text):
            if part is not text and "max_position_embeddings" in part:
                return None
    window = holder["max_position_embeddings"]
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        return None
    # Another window field anywhere in the text model (the config, its ``text_config`` and every
    # text map below them, at any depth) that states a different number is a conflict.
    for part in _config_maps(config, text_only=True):
        for key in _HF_OTHER_WINDOW_KEYS:
            other = part.get(key)
            if other is not None and other != window:
                return None
    if text_has and any(key in config for key in ("rope_scaling", "rope_parameters")):
        return None  # scaling at the parent level: which window it extends is not stated
    if "rope_parameters" in holder or not _rope_window(holder.get("rope_scaling"), window):
        return None
    return window


def _hf_config_url(url: str | None) -> bool:
    parts = _url_parts(url or "")
    return bool(parts) and parts[0].casefold() == "huggingface.co" and len(parts) == 6 \
        and parts[3] in {"raw", "resolve", "blob"} and parts[5] == "config.json"


#: Prose that states a context window: "a context length of 262,144 tokens", "1M-token context".
_CONTEXT_PROSE = re.compile(
    r"(?i)\bcontext(?:[ -](?:length|window|size))?\b[^.\n|]{0,60}?\b\d[\d,.]*\s*"
    r"(?:k\b|m\b|million\b|tokens?\b)"
    # A bare integer after a context label: "a context length of 131072", "context window: 8192".
    r"|\bcontext(?:[ -](?:length|window|size))\b[^.\n|]{0,60}?(?<![\d,.])"
    r"(?:\d{1,3}(?:,\d{3})+|\d{3,})(?![\d,]*\.\d)"
    r"|\b\d[\d,.]*\s*(?:k|m|million)?[- ]?tokens?\b[^.\n|]{0,30}?\bcontext\b"
    r"|\b(?:one|two|four)[- ]million[- ]token\b[^.\n|]{0,30}?\bcontext\b")


def lab_states_context(text: str, names: Sequence[str]) -> bool:
    """Whether a lab page states a context window in any form: a spec cell under a context
    label (abbreviated or not) or a prose statement. Broad on purpose: a stated value, however
    written, is the value the facet stores (Jamie, MODEL-558)."""
    return bool(hf_readme_context_cells(text, names)) or bool(_CONTEXT_PROSE.search(text))


class HFConfigContextExtractor:
    """``model.context_window`` from a retained ``config.json`` (``hf_config_context_window``).

    The convention (Jamie, 2026-11-25, MODEL-558): the facet stores the value the lab states,
    in prose or a spec table. A config field never overrides a stated value; it may set the
    value only when the lab states none. So this reader reads only when the claim also cites
    the same repository's README, that README was read, and it states no context window
    (``lab_states_context``). Otherwise it abstains.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="hf-config-context@1")
    fields = frozenset({"model.context_window"})

    def bound_to(self, claim: Claim, source_url: str | None) -> bool:
        return claim.field in self.fields and _hf_config_url(source_url)

    def accepts(self, text: str) -> bool:
        return _hf_config(text) is not None

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None,
                bindings: Sequence[tuple[str, str | None]] = ()) -> list[Reading]:
        """``bindings`` are the claim's other cited pages as ``(text, url)``."""
        if not self.bound_to(claim, page_url):
            return []
        config = _hf_config(text)
        subject = _hf_bound_subject(claim, text, page_url)
        if config is None or subject is None:
            return []
        repo = (_url_parts(page_url or "") or [])[1:3]
        readmes = [page for page, url in bindings if _hf_readme_url(url)
                   and [part.casefold() for part in (_url_parts(url or "") or [])[1:3]]
                   == [part.casefold() for part in repo]]
        if not readmes or any(lab_states_context(page, claim.names)
                              for page, _ in bindings):
            return []  # the lab's own statement, if any, is the value; none read, no reading
        window = hf_config_context_window(config)
        return [Reading(subject, str(window), claim.unit)] if window is not None else []


#: Declared Hub tasks whose output modality is not in doubt.
_HF_TASK_OUTPUT = {
    "sentence-similarity": "embedding",
    "feature-extraction": "embedding",
    "text-generation": "text",
    "text2text-generation": "text",
    "image-text-to-text": "text",
}
#: Declared Hub tasks that take text alone (``image-text-to-text`` names no full input set).
_HF_TEXT_INPUT_TASKS = frozenset({
    "sentence-similarity", "feature-extraction", "text-generation", "text2text-generation",
})
#: A tag, architecture or model type that names another modality: a text-only reading abstains.
_HF_NONTEXT_HINT = re.compile(
    r"(?i)image|vision|visual|video|audio|speech|multimodal|multi-modal|omni|clip|siglip"
    r"|(?:^|[-_ ])vl(?:$|[-_ ])|(?-i:VL)(?=[A-Z]|$)|conditionalgeneration|any-to-any")
#: File suffixes that hold trained weights. Any one of them in a repository is no closed reading.
_HF_WEIGHT_SUFFIX = re.compile(
    r"(?i)\.(?:safetensors|gguf|bin|pt|pth|ckpt|onnx|h5|msgpack|tflite|mlmodel|nemo|keras|npz"
    r"|ggml|mlx)$")
#: The suffixes that are weights whatever the file's name.
_HF_STRONG_WEIGHT_SUFFIX = re.compile(r"(?i)\.(?:safetensors|gguf)$")
#: Checkpoint names that are weights in the other suffixes.
_HF_WEIGHT_NAME = re.compile(
    r"(?i)(?:^|/)(?:pytorch_model|model|tf_model|flax_model|consolidated)(?:[-.]\d+(?:-of-\d+)?)*"
    r"\.(?:bin|pt|pth|h5|msgpack|ckpt)$")


def _hf_api_repo(url: str | None) -> tuple[str, str] | None:
    """``(owner, repo)`` of a Hub model API URL (``/api/models/<owner>/<repo>``)."""
    parts = _url_parts(url or "")
    if not parts or parts[0].casefold() != "huggingface.co" or len(parts) != 5 \
            or parts[1:3] != ["api", "models"]:
        return None
    return parts[3], parts[4]


def _hf_readme_url(url: str | None) -> bool:
    parts = _url_parts(url or "")
    return bool(parts) and parts[0].casefold() == "huggingface.co" and len(parts) == 6 \
        and parts[3] in {"raw", "resolve", "blob"} and parts[5] == "README.md"


def _hf_declared(text: str, page_url: str | None) -> tuple[str, list[str], list[str]] | None:
    """``(pipeline_tag, tags, architectures and model type)`` the repository declares.

    From the API JSON of the URL's own repository (its ``id`` must be that repository), or from
    a README's front matter. ``None`` when either is malformed or declares no task.
    """
    if (repo := _hf_api_repo(page_url)) is not None:
        data = _hf_json(text)
        if data is None or not isinstance(data.get("id"), str) \
                or data["id"].casefold() != "/".join(repo).casefold():
            return None
        config = data.get("config") if isinstance(data.get("config"), Mapping) else {}
        model = [*(config.get("architectures") or []), config.get("model_type") or ""]
    else:
        return None  # a README's front matter has a task tag and no structural signal
    task, tags = data.get("pipeline_tag"), data.get("tags") or []
    if not isinstance(task, str) or not isinstance(tags, list) \
            or not all(isinstance(item, str) for item in [*tags, *model]):
        return None
    return task.strip().casefold(), list(tags), list(model)


#: Text-model architecture names (the structural signal for text input).
_HF_TEXT_ARCHITECTURE = re.compile(r"(?:ForCausalLM|Model|ForMaskedLM|EncoderModel)$")
#: Files of a processor for a non-text input: a repository with one is not text-only.
_HF_PROCESSOR_FILE = re.compile(
    r"(?i)(?:^|/)(?:preprocessor_config|processor_config|image_processor\w*|video_preprocessor\w*"
    r"|feature_extractor\w*|audio\w*)\.json$")
_HF_TOKENIZER_FILE = re.compile(r"(?i)(?:^|/)tokenizer(?:_config)?\.json$|(?:^|/)tokenizer\.model$")
#: A sentence-transformers pooling module: the structural signal for embedding output.
_HF_POOLING_FILE = re.compile(r"(?i)(?:^|/)\d+_Pooling/config\.json$")


def hf_structural_modality(field: str, value: str, data: Mapping[str, Any]) -> bool:
    """Whether the repository's structure confirms the one modality its task tag gave.

    A task tag never verifies a modality on its own (MODEL-558 review). Text input needs
    every architecture to be a text model, a tokenizer file, and no processor file for another
    input. Embedding output needs a sentence-transformers pooling module. Text output needs
    every architecture to be a ``*ForCausalLM`` decoder and no pooling module."""
    config = data.get("config") if isinstance(data.get("config"), Mapping) else {}
    arch = config.get("architectures")
    siblings = data.get("siblings")
    if not isinstance(arch, list) or not arch or not all(isinstance(a, str) for a in arch) \
            or not isinstance(siblings, list):
        return False
    names = [item.get("rfilename") for item in siblings if isinstance(item, Mapping)]
    if not names or not all(isinstance(name, str) for name in names):
        return False
    pooling = any(_HF_POOLING_FILE.search(name) for name in names)
    if field == "model.input_modalities" and value == "text":
        return all(_HF_TEXT_ARCHITECTURE.search(a) for a in arch) \
            and any(_HF_TOKENIZER_FILE.search(name) for name in names) \
            and not any(_HF_PROCESSOR_FILE.search(name) for name in names)
    if field == "model.output_modalities" and value == "embedding":
        return pooling
    if field == "model.output_modalities" and value == "text":
        return all(a.endswith("ForCausalLM") for a in arch) and not pooling
    return False


def hf_task_modalities(field: str, task: str, tags: Sequence[str],
                       model: Sequence[str] = ()) -> str | None:
    """The one modality a declared task proves, as the comma list ``compare`` reads.

    A task proves at most one modality: ``text`` input for a text-only task, and one output per
    task in ``_HF_TASK_OUTPUT``. Either way it is read only when no tag, architecture or model
    type (the task itself included) names another modality. ``HFRepoMetadataExtractor`` then
    reads it only when the filed set is exactly that one modality: a task tag never establishes
    a complete set. Otherwise ``None``.
    """
    if any(_HF_NONTEXT_HINT.search(item) for item in [task, *tags, *model]):
        return None
    if field == "model.output_modalities":
        return _HF_TASK_OUTPUT.get(task)
    if field == "model.input_modalities" and task in _HF_TEXT_INPUT_TASKS:
        return "text"
    return None


#: Files that describe a repository and hold no weights.
_HF_METADATA_FILE = re.compile(
    r"(?i)(?:^|/)(?:\.gitattributes|\.gitignore|readme(?:\.md)?|license(?:\.\w+)?|licence(?:\.\w+)?"
    r"|notice(?:\.\w+)?|[\w.-]*config[\w.-]*\.json|tokenizer[\w.-]*|vocab[\w.-]*|merges\.txt"
    r"|special_tokens_map\.json|added_tokens\.json|[\w.-]*\.(?:md|txt|png|jpe?g|gif|svg|yaml|yml))$")
#: Files or tags of an adapter (LoRA, PEFT): weights for a base model, not the model's own.
_HF_ADAPTER = re.compile(r"(?i)(?:^|/)adapter_(?:config|model)[\w.-]*$|^(?:peft|lora|adapter)")


def hf_weights_openness(data: Mapping[str, Any]) -> str | None:
    """``open_weights`` or ``closed_weights`` from a Hub API JSON's file list, else ``None``.

    Read only for a public repository that is not gated (``private`` and ``gated`` both
    ``False``), is not an adapter (no ``adapter_config``/``adapter_model`` file, no ``peft``,
    ``lora`` or ``adapter`` tag) and is not metadata only (some file is neither metadata nor
    docs). Open: a ``.safetensors`` or ``.gguf`` file or a checkpoint named as weights in the
    repository's own file listing, with no ``safetensors`` census or a populated one; a census
    without such a file, or an empty census beside one, is no reading. It never reads
    ``closed_weights``: a public repository with no weight file may link to weights elsewhere.
    Everything else is no reading.
    """
    siblings = data.get("siblings")
    if not isinstance(siblings, list) or not siblings:
        return None
    names = [item.get("rfilename") for item in siblings if isinstance(item, Mapping)]
    if len(names) != len(siblings) or not all(isinstance(name, str) and name for name in names):
        return None
    tags = data.get("tags") or []
    if data.get("private") is not False or data.get("gated") is not False \
            or not isinstance(tags, list) \
            or any(_HF_ADAPTER.search(str(item)) for item in [*names, *tags]) \
            or all(_HF_METADATA_FILE.search(name) for name in names):
        return None
    census = data.get("safetensors")
    files = any(_HF_STRONG_WEIGHT_SUFFIX.search(name) or _HF_WEIGHT_NAME.search(name)
                for name in names)
    # The repository's own file listing must hold the weights: a populated census alone, or a
    # census and a listing that disagree, is no reading (MODEL-558 review, round 3).
    if files and (census is None or (isinstance(census, Mapping) and census.get("parameters"))):
        return "open_weights"
    if isinstance(census, Mapping) and census.get("parameters") and not files:
        return None
    # No weight file here is no reading: the repository may link to weights elsewhere. Only a
    # gated or absent repository plus an explicit API-only statement can support
    # ``closed_weights``, and that is not this reader's to read (MODEL-558 review).
    return None


class HFRepoMetadataExtractor:
    """Modalities and weights openness from what a Hub repository declares (MODEL-558).

    ``model.input_modalities`` and ``model.output_modalities`` are read from the declared task
    (``pipeline_tag``) in the repository's API JSON (``hf_task_modalities``), only when the
    repository's structure confirms it (``hf_structural_modality``); ``model.weights_openness``
    from the API JSON's file list (``hf_weights_openness``, open only). The URL must be the
    subject's own repository's API JSON.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="hf-repo-metadata@1")
    fields = frozenset({"model.input_modalities", "model.output_modalities",
                        "model.weights_openness"})

    def bound_to(self, claim: Claim, source_url: str | None) -> bool:
        if claim.field not in self.fields:
            return False
        if _hf_api_repo(source_url) is not None:
            return True
        return False

    def accepts(self, text: str) -> bool:
        return bool(text.strip())

    def _subject(self, claim: Claim, page_url: str | None) -> str | None:
        repo = _hf_api_repo(page_url)
        if repo is None:
            parts = _url_parts(page_url or "") or []
            repo = (parts[1], parts[2]) if len(parts) >= 3 else None
        if repo is None:
            return None
        qualified = [name for name in claim.names if "/" in name]
        if qualified and _published_subject("/".join(repo), qualified) is None:
            return None
        return _published_subject(repo[1], claim.names)

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        if not self.bound_to(claim, page_url):
            return []
        subject = self._subject(claim, page_url)
        if subject is None:
            return []
        if claim.field == "model.weights_openness":
            data = _hf_json(text)
            repo = _hf_api_repo(page_url)
            if data is None or repo is None or not isinstance(data.get("id"), str) \
                    or data["id"].casefold() != "/".join(repo).casefold():
                return []
            value = hf_weights_openness(data)
        else:
            declared = _hf_declared(text, page_url)
            value = hf_task_modalities(claim.field, *declared) if declared else None
            data = _hf_json(text) or {}
            if value is not None and not hf_structural_modality(claim.field, value, data):
                value = None  # a task tag alone verifies nothing
            # A task proves one modality, never a complete set: a filed set that is not exactly
            # that modality is no reading (not a mismatch).
            filed = claim.value if isinstance(claim.value, list) else None
            if value is not None and (filed is None or [str(v) for v in filed] != [value]):
                value = None
        return [Reading(subject, value)] if value is not None else []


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


#: The readers above, which ``_readers_for`` routes by source URL.
HF_STRUCTURED_READERS = (HFConfigContextExtractor, HFRepoMetadataExtractor, HFReadmeSpecExtractor)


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


LLM_PROMPT = """\
You are checking a catalogue against a source. Read the source region below and
report every value it gives for "{label}", for any model.

Return only a JSON array. One object per value, with these string fields (null
when the region does not say): "subject" (the model name exactly as written),
"value" (the number or text exactly as written), "unit", "effort", "harness",
"date", "quoted_sentence" (the exact sentence containing the value) and
"condition_sentence" (the exact heading, caption or sentence that states the
effort or harness, when the quoted sentence does not).
Return [] if the region gives no such value. Do not infer, convert, combine
sentences, or use knowledge outside the source region. A quoted sentence must
appear verbatim in the source region.

A region can state a condition once for many values: in a heading such as
"Results (max reasoning effort)", or in a caption or note such as "all X results
use high effort". Give each value every condition the region states for it, unless
the region states a different condition for that value or that model.

The model being checked is published as: {names}.

Source region:
<<<
{text}
>>>
"""


class LLMCallBudgetExceededError(RuntimeError):
    """The configured live-reader call budget has been exhausted."""


class ClaudeCLICompletion:
    """Call the authenticated Claude CLI and return its assistant text."""

    def __init__(self, *, max_calls: int = 400) -> None:
        self.max_calls = max_calls
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        if self.calls >= self.max_calls:
            raise LLMCallBudgetExceededError(
                f"stopped before exceeding the {self.max_calls}-call budget"
            )
        self.calls += 1
        command = [
            "claude", "-p", prompt, "--model", "claude-sonnet-5", "--effort", "low",
            "--output-format", "json",
            # S7: the prompt can hold the text of a cite-only page; keep no session transcript.
            "--no-session-persistence",
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise ExtractorError(f"Claude CLI could not start: {exc}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"exit {completed.returncode}"
            raise ExtractorError(f"Claude CLI failed: {detail}")
        try:
            envelope = json.loads(completed.stdout)
            result = envelope["result"]
            if not isinstance(result, str):
                raise TypeError("result is not text")
        except (KeyError, TypeError, ValueError) as exc:
            raise ExtractorError(f"Claude CLI returned an invalid JSON envelope: {exc}") from exc
        return result


class LLMCache:
    """Persistent reader replies keyed by source copy, cited region, facet and the
    names the prompt asks about.

    The names are in the key because the prompt carries them: a reader answers
    mostly for the named subject, and reads a row with no subject as that one, so
    a reply for one plan or model must not answer for a sibling on the same page
    (MODEL-201). ``strict-reader-v3`` keys therefore miss every v2 reply.

    ``namespace`` keeps one reader's replies from answering for another's.
    """

    def __init__(self, root: str | Path | None = None, *, namespace: str | None = None) -> None:
        configured = os.environ.get("MODELSPEC_LLM_CACHE")
        self.root = Path(root or configured or Path.home() / ".cache/modelspec/llm-reader")
        self.namespace = namespace

    def _path(self, key: tuple[str, ...]) -> Path:
        scope = () if self.namespace is None else (self.namespace,)
        digest = hashlib.sha256(
            json.dumps(("strict-reader-v3", *scope, *key), ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return self.root / digest[:2] / f"{digest}.json"

    def get(self, key: tuple[str, ...]) -> str | None:
        path = self._path(key)
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def put(self, key: tuple[str, ...], reply: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(reply, encoding="utf-8")


def _check_effort_is_stated(claim: Claim, row: Mapping[str, Any], text: str,
                            subjects: Sequence[str] = ()) -> None:
    """Require an effort in the value's row or an exactly owned caption.

    A generic first-line effort heading can cover the region. A heading or
    caption naming a model must name this model or one of its registered aliases.
    The reader's subject qualifier counts only when it appears as a source cell.
    """
    stated = row.get("condition_sentence")
    if isinstance(stated, str) and normalise_name(stated) not in normalise_name(text):
        raise ValueError("condition_sentence is not verbatim source text")
    level = _condition("effort", _text(row.get("effort")))
    if level not in EFFORT_LEVELS:
        return  # no level, or none this module can name: it can only mismatch a claim
    subject = _text(row.get("subject")) or claim.names[0]
    _, own_effort = split_model_cell(subject)
    if own_effort is not None and not any(
        _published_subject(cell.strip().lstrip("# "), (subject,)) is not None
        for line in text.splitlines() for cell in line.split("|")
    ):
        own_effort = None  # the qualifier is the reader's, not the source's
    quote = str(row.get("quoted_sentence") or "")
    value = str(row.get("value") or "")
    lines = [line for line in quote.splitlines() if value and value in line] or [quote]
    cells = [normalise_name(c) for line in lines for c in line.split("|")]
    if own_effort == level or any(level in _effort_levels_in(line) for line in lines) or any(
            _EFFORT_ALIASES.get(c, c) == level for c in cells
            if c in EFFORT_LEVELS or c in _EFFORT_ALIASES):
        return
    def named_subjects(sentence: str) -> list[str]:
        candidates = []
        for match in re.finditer(
            r"(?:^|[.;]\s+)(.+?)\s+(?:results?|scores?|uses?)\b", sentence, re.I
        ):
            candidate = match[1].rsplit(",", 1)[-1].strip()
            candidate = re.sub(r"^(?:all|the)\s+", "", candidate, flags=re.I)
            candidates.append(candidate)
        heading = re.fullmatch(r"(.+?)\s*[\(\[]([^\)\]]+)[\)\]]", sentence.strip())
        if heading is None:
            heading = re.fullmatch(r"(.+?)(?:\s*:\s*|\s+at\s+|\s+with\s+)(.+)",
                                   sentence.strip(), re.I)
        if heading and not candidates and _effort_levels_in(heading[2]):
            candidate = heading[1].strip().lstrip("# ")
            if normalise_name(candidate) not in {
                "comparison with frontier models", "comparison", "results", "evaluation",
                "benchmark results",
            }:
                candidates.append(candidate)
        return candidates

    def names(sentence: str, aliases: Sequence[str]) -> bool:
        return any(_published_subject(candidate, aliases) is not None
                   for candidate in named_subjects(sentence))

    first = text.strip().splitlines()[0] if text.strip() else ""
    scoped = []
    first_subjects = named_subjects(first)
    if " | " not in first and all(
        _published_subject(candidate, (*claim.names, _label(claim))) is not None
        for candidate in first_subjects
    ):
        scoped.append(first)
    if isinstance(stated, str) and (names(stated, claim.names) or (
            names(stated, (_label(claim),)) and all(
                _published_subject(candidate, (*claim.names, _label(claim))) is not None
                for candidate in named_subjects(stated)
            ))):
        scoped.append(stated)
    if not any(level in _effort_levels_in(line) for line in scoped):
        raise ValueError(f"effort {level!r} is not stated for this value in the source region")


def _llm_published_subject(claim: Claim, row: Mapping[str, Any], text: str) -> str | None:
    stated = _text(row.get("subject"))
    if stated is None:
        return None
    names = claim.names if _reading_subject_matches(stated, claim.names) else (stated,)

    def candidates(body: str) -> tuple[list[str], list[str]]:
        explicit, bare = [], []
        for line in body.splitlines():
            line = line.strip()
            if "|" in line:
                cells = [cell.strip() for cell in line.strip("| ").split("|")]
                if cells and normalise_name(cells[0]) not in {
                    _label(claim), "model", "name", "model name", "model id", "metric",
                }:
                    explicit.append(cells[0])
                bare.extend(cells)
                continue
            title = re.fullmatch(r"#{1,6}\s+(.+)", line)
            declaration = re.fullmatch(r"(?i)(?:model|model name|name)\s*:\s*(.+)", line)
            if title or declaration:
                explicit.append((title or declaration).group(1))
                continue
            for sentence in _sentences(line):
                grammar = re.match(
                    r"(?i)^(.+?)\s+(?:is|are|has|have|uses?|costs?|accepts?|supports?|"
                    r"provides?|scores?|achieves?|contains?|activates?)\b", sentence)
                if grammar:
                    name = grammar.group(1).rsplit(",", 1)[-1].strip()
                    if normalise_name(name) not in {"it", "they", "this model", "the model", "we"}:
                        explicit.append(name)
            bare.append(line)
        return explicit, bare

    def match(values: Sequence[str]) -> str | None:
        return next((value for value in values if _reading_subject_matches(value, names)), None)

    quote = str(row.get("quoted_sentence") or "")
    explicit, bare = candidates(quote)
    if explicit:
        return match(explicit)
    if published := match(bare):
        return published
    # A pronoun or a label-only quote belongs to its own section, not another
    # model's title elsewhere on the page.
    scoped_claim = replace(claim, names=tuple(names))
    sections = _subject_sections(scoped_claim, text)
    for published, lines in sections:
        if normalise_name(quote) in normalise_name("\n".join(lines)) and published:
            return published
    if len(sections) > 1 or re.search(r"(?im)^\s*#{1,6}\s+|^(?:Model|Model name|Name)\s*:", text):
        return None
    explicit, bare = candidates(text)
    return match([*explicit, *bare])


class LLMExtractor:
    """Reads prose through ``complete(prompt) -> str``, an injected model call.

    The prompt never shows the collector's value: the verifier reads independently.
    A reply that is not the requested JSON raises ``ExtractorError``.
    """

    def __init__(self, complete: Callable[[str], str], *, agent: str, model: str,
                 model_family: str, cache: LLMCache | None = None) -> None:
        self.complete = complete
        self.cache = cache
        self.actor = VerificationActor(agent=agent, model_family=model_family,
                                       method=f"llm-extract:{model}")

    def accepts(self, text: str) -> bool:
        return bool(text.strip())

    def extract(self, claim: Claim, text: str, *,
                cache_key: tuple[str, ...] | None = None) -> list[Reading]:
        prompt = LLM_PROMPT.format(label=claim.label or claim.field.replace("_", " "),
                                   names=", ".join(claim.names), text=text)
        reply, store_key = _load_reply(self.complete, self.cache, LLM_PROMPT, prompt, cache_key)
        try:
            cleaned = reply.strip()
            if cleaned.startswith("```json") and cleaned.endswith("```"):
                cleaned = cleaned[7:-3].strip()
            rows = json.loads(cleaned)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError("not a list of objects")
            subjects = [split_model_cell(str(r["subject"]))[0] for r in rows if r.get("subject")]
            for row in rows:
                quote = row.get("quoted_sentence")
                if not isinstance(quote, str) or not quote.strip():
                    raise ValueError("quoted_sentence is missing or is not verbatim source text")
                if claim.field in {"offering.api_model_id", "offering.router_slug"}:
                    if " ".join(quote.split()) not in " ".join(text.split()):
                        raise ValueError("quoted_sentence is not verbatim source text")
                    identifier = _text(row.get("value"))
                    if identifier is not None and re.search(
                        rf"(?<![\w./:@+-]){re.escape(identifier)}"
                        r"(?=$|[^\w./:@+-]|\.(?=\s|$))", quote,
                    ) is None:
                        raise ValueError("identifier is not stated literally in quoted_sentence")
                elif normalise_name(quote) not in normalise_name(text):
                    raise ValueError("quoted_sentence is missing or is not verbatim source text")
                _check_effort_is_stated(claim, row, text, subjects)
            readings = [
                Reading(subject=_llm_published_subject(claim, r, text),
                        value=_text(r.get("value")),
                        unit=_text(r.get("unit")),
                        conditions={k: _text(r.get(k)) for k in CONDITION_KEYS})
                for r in rows
            ]
            if not rows:
                published = next((subject for name in claim.names
                                  if (subject := _llm_published_subject(
                                      claim, {"subject": name, "quoted_sentence": text}, text))), None)
                readings = [Reading(subject=published, value=None)]
            if self.cache is not None and store_key:
                self.cache.put(store_key, reply)
            return readings
        except ValueError as exc:
            raise ExtractorError(f"unparseable reply from {self.actor.method}: {exc}") from exc


def _load_reply(complete: Callable[[str], str], cache: LLMCache | None, template: str,
                prompt: str, cache_key: tuple[str, ...] | None, *,
                bound: str = "") -> tuple[str, tuple[str, ...] | None]:
    """A cached reply, or a fresh ``complete(prompt)``.

    The stored key includes a hash of ``template``. The licence reader also
    passes ``bound``, the reading rule, the facet definition and the allowed
    values that were filled into the prompt. A change to any of them asks
    again. The caller stores the reply only after it parses.
    """
    store_key = None
    if cache_key:
        material = template if not bound else f"{template}\n{bound}"
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
        store_key = (f"prompt:{digest}", *cache_key)
    reply = cache.get(store_key) if cache is not None and store_key else None
    if reply is None:
        reply = complete(prompt)
    return reply, store_key


#: Source kinds whose text is a licence or terms document.
LICENCE_SOURCE_KINDS = frozenset({"licence_text", "provider_terms"})

LICENCE_PROMPT = """\
You are reading a licence or terms of use. The document does not name a model.
Answer one question from the source region only. Follow the reading rule.
When the reading rule and another instruction disagree, follow the reading rule.

Facet: {facet_id}
Definition: {definition}
Reading rule: {reading_rule}
Allowed values: {allowed}

Return only a JSON object with:
- "value": the value the reading rule gives. It must be one allowed value.
- "clauses": one or more verbatim quotations from the source region that support the value

Do not infer from the licence's name or from knowledge outside the region.
Every quotation must appear verbatim in the source region.
When the reading rule says the text does not address the facet, set "value" to "not_disclosed" and still quote one verbatim clause from the region.

Source region:
<<<
{text}
>>>
"""

_LICENSE_SPDX = re.compile(
    r"(?im)^[ \t]*license:\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.+-]*)"
)
_LICENSE_LINK = re.compile(
    r"(?im)^[ \t]*license_link:\s*[\"']?(\S+?)[\"']?\s*$"
)
_HF_FILE_VERBS = frozenset({"raw", "resolve", "blob"})
#: SPDX ids for the shared generic texts. ``license: other`` is not one of them.
#: A shared text binds only through this table.
SPDX_LICENCE_URLS: dict[str, tuple[str, ...]] = {
    "apache-2.0": (
        "https://www.apache.org/licenses/LICENSE-2.0",
        "https://www.apache.org/licenses/LICENSE-2.0.txt",
    ),
    "mit": ("https://opensource.org/license/mit",),
}
#: Phrases a retained root file must contain before an id in
#: :data:`SPDX_LICENCE_URLS` binds that file. Every phrase has to appear.
#: An id outside the table is not checked.
SPDX_SIGNATURES: dict[str, tuple[str, ...]] = {
    "apache-2.0": ("Apache License", "Version 2.0"),
    "mit": ("Permission is hereby granted, free of charge",),
}
_ROOT_LICENCE_NAME = re.compile(r"(?i)^(license|licence|copying)")


def _licence_allowed(facet) -> list[str]:
    """The values the registry admits for a licence facet, including ``unbounded``."""
    value_type = facet.value_type
    allowed: list[str] = list(value_type.values or ())
    if value_type.kind == "number":
        unit = f" in {facet.unit}" if facet.unit else ""
        allowed.append(f"a number{unit}")
        if value_type.unbounded:
            allowed.append("unbounded")
    return allowed


def _licence_inputs(claim: Claim) -> tuple[str, str, str, str]:
    """Facet id, definition, reading rule and allowed values filled into the prompt."""
    facet = default_registry().facet(claim.field)
    rule = licence_reading_rule(facet.id)
    allowed = ", ".join(_licence_allowed(facet))
    return facet.id, facet.definition, rule, allowed


def _licence_prompt(claim: Claim, text: str) -> tuple[str, str]:
    """The prompt, and the filled inputs the cache key hashes."""
    facet_id, definition, rule, allowed = _licence_inputs(claim)
    prompt = LICENCE_PROMPT.format(
        facet_id=facet_id,
        definition=definition,
        reading_rule=rule,
        allowed=allowed,
        text=text,
    )
    return prompt, f"{rule}\n{definition}\n{allowed}"


def _strip_fence(reply: str) -> str:
    cleaned = reply.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _as_licence_value(raw: Any) -> JsonValue:
    if raw is None or (isinstance(raw, str) and normalise_name(raw) == "not disclosed"):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise ValueError("value is not a licence value")
    return raw


def _url_parts(url: str) -> list[str] | None:
    """Host and path segments, without a scheme, ``www.``, query or fragment."""
    text = url.strip().strip("\"'")
    if not text:
        return None
    text = re.sub(r"^https?://", "", text, flags=re.I)
    text = re.sub(r"^www\.", "", text, flags=re.I)
    text = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    parts = [part for part in text.split("/") if part]
    return parts or None


def _licence_url_key(url: str) -> str:
    """Scheme, host case, a leading ``www.`` and a trailing ``.txt`` do not differ.

    On huggingface.co, ``/raw/<rev>/<path>``, ``/resolve/<rev>/<path>`` and
    ``/blob/<rev>/<path>`` name the same file.
    """
    text = url.strip().strip("\"'")
    text = re.sub(r"^https?://", "", text, flags=re.I)
    text = re.sub(r"^www\.", "", text, flags=re.I)
    text = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if text.casefold().endswith(".txt"):
        text = text[:-4]
    parts = [part for part in text.split("/") if part]
    if (len(parts) >= 4 and parts[0].casefold() == "huggingface.co"
            and parts[3].casefold() in _HF_FILE_VERBS):
        del parts[3]
    return "/".join(parts).casefold()


def _hf_repo(url: str) -> tuple[str, str, str] | None:
    """``(host, org, repo)`` casefolded, when ``url`` is on huggingface.co."""
    parts = _url_parts(url)
    if parts is None or len(parts) < 3 or parts[0].casefold() != "huggingface.co":
        return None
    return parts[0].casefold(), parts[1].casefold(), parts[2].casefold()


def _hf_repo_name(url: str) -> str | None:
    """The repository segment of a huggingface.co URL, as published."""
    parts = _url_parts(url)
    if parts is None or len(parts) < 3 or parts[0].casefold() != "huggingface.co":
        return None
    return parts[2]


def _hf_file(url: str) -> bool:
    """A root licence file on huggingface.co.

    ``huggingface.co/<org>/<repo>/(raw|resolve|blob)/<rev>/<name>``. ``name``
    is one path segment and starts with ``LICENSE``, ``LICENCE`` or
    ``COPYING``, in any case. ``README.md``, ``config.json`` and a file in a
    subdirectory are not.
    """
    parts = _url_parts(url)
    if parts is None or len(parts) != 6 or parts[0].casefold() != "huggingface.co":
        return False
    if parts[3].casefold() not in _HF_FILE_VERBS:
        return False
    return _ROOT_LICENCE_NAME.match(parts[5]) is not None


def _front_matter(page: str) -> str:
    """YAML front matter when the page opens with fences. Otherwise the page.

    A Hugging Face README keeps ``license:`` and ``license_link:`` between
    the fences. A region that is only those fields has no fences.
    """
    if not page.startswith("---"):
        return page
    parts = page.split("---", 2)
    if len(parts) < 3 or parts[0].strip():
        return page
    return parts[1]


def _text_is_spdx(spdx_id: str, text: str | None) -> bool:
    """The retained text carries every signature phrase for this SPDX id."""
    phrases = SPDX_SIGNATURES.get(spdx_id)
    if not phrases or not text:
        return False
    return all(phrase in text for phrase in phrases)


def _resolve_license_link(link: str, page_url: str | None) -> str:
    """An absolute link unchanged. A relative link resolved in the page's repository."""
    link = link.strip().strip("\"'")
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", link) or not page_url:
        return link
    base = page_url if page_url.endswith("/") else page_url.rsplit("/", 1)[0] + "/"
    return urljoin(base, link)


def _catalogue_ids() -> frozenset[str]:
    return _catalogue_ids_under(_CATALOGUE_ROOT.get())


@cache
def _catalogue_ids_under(root: Path | None) -> frozenset[str]:
    ids: set[str] = set()
    for group in _catalogue_model_index(root)[0].values():
        ids.update(group)
    return frozenset(ids)


def _binding_name_tokens(names: Sequence[str], subject: str | None) -> list[str]:
    """Phrases that name this model: its display name or its repository id.

    A family name such as Gemma, Qwen or DeepSeek does not count. When the
    subject is a catalogue card, only that card's display name and repository
    id count, each as a whole phrase. A subject the catalogue does not hold
    uses the claim's names, still as whole phrases.
    """
    if subject and subject in _catalogue_ids():
        repo = subject.rsplit("/", 1)[-1]
        tokens = [repo] if repo else []
        for label, ids in _catalogue_display_names().items():
            if subject in ids and label:
                tokens.append(label)
        return list(dict.fromkeys(token for token in tokens if token))
    return [name for name in names if name.strip()]


def _name_segments(name: str) -> tuple[str, ...]:
    """Case-folded pieces of one name. ``-``, ``_``, ``.`` and spaces split it."""
    return tuple(part for part in re.split(r"[-_.\s]+", name.casefold()) if part)


def _page_names_subject(page: str, names: Sequence[str], subject: str | None = None,
                        page_url: str | None = None) -> str | None:
    """A complete published heading, declaration, sentence subject or repository."""
    tokens = _binding_name_tokens(names, subject)
    for line in page.splitlines():
        candidate = line.strip().lstrip("#").strip(" *`")
        if declaration := re.fullmatch(r"(?i)(?:model|model name|name)\s*:\s*(.+)", candidate):
            candidate = declaration.group(1).strip(" *`")
        if published := _published_subject(candidate, tokens):
            return published
        statement = re.match(r"(?i)^(.+?)\s+(?:is|are|provides?|supports?|uses?)\b", candidate)
        if statement and (published := _published_subject(statement.group(1), tokens)):
            return published
    repo = _hf_repo_name(page_url) if page_url else None
    if not repo:
        return None
    candidates = list(tokens)
    if subject:
        candidates.append(subject.rsplit("/", 1)[-1])
    return _published_subject(repo, candidates)


def _license_link_matches(page: str, licence_url: str, page_url: str | None) -> bool:
    source_key = _licence_url_key(licence_url)
    for match in _LICENSE_LINK.finditer(page):
        resolved = _resolve_license_link(match.group(1), page_url)
        if _licence_url_key(resolved) == source_key:
            return True
    return False


def _repo_location_binds(page: str, page_url: str | None, licence_url: str,
                         licence_text: str | None = None) -> bool:
    """A root licence file in the page's own repository, named by ``license:``.

    An id in :data:`SPDX_LICENCE_URLS` binds that file only when
    ``licence_text`` carries the signature in :data:`SPDX_SIGNATURES`.
    ``license: other``, and any id outside the table, binds the file by
    location alone.
    """
    match = _LICENSE_SPDX.search(_front_matter(page))
    if not page_url or match is None or not _hf_file(licence_url):
        return False
    page_repo = _hf_repo(page_url)
    if page_repo is None or page_repo != _hf_repo(licence_url):
        return False
    spdx_id = match.group(1).casefold()
    if spdx_id in SPDX_LICENCE_URLS:
        return _text_is_spdx(spdx_id, licence_text)
    return True


def _spdx_binds(page: str, licence_url: str) -> bool:
    source_key = _licence_url_key(licence_url)
    for match in _LICENSE_SPDX.finditer(page):
        canonical = SPDX_LICENCE_URLS.get(match.group(1).casefold(), ())
        if any(_licence_url_key(url) == source_key for url in canonical):
            return True
    return False


def _licence_rule(page: str, page_url: str | None, licence_url: str | None,
                  licence_text: str | None = None) -> str | None:
    """Which metadata rule names this licence: license_link, repo, or SPDX.

    A ``license_link`` in front matter is exclusive. A source that does not
    match it does not bind by repository location or SPDX.
    """
    if not licence_url:
        return None
    matter = _front_matter(page)
    if _LICENSE_LINK.search(matter):
        if _license_link_matches(matter, licence_url, page_url):
            return "license_link"
        return None
    if _repo_location_binds(page, page_url, licence_url, licence_text):
        return "repo-location"
    if _spdx_binds(matter, licence_url):
        return "SPDX"
    return None


def _bound_on_pages(names: Sequence[str], pages: Sequence[str], licence_url: str | None, *,
                    subject: str | None = None,
                    page_urls: Sequence[str | None] | None = None,
                    licence_text: str | None = None) -> str | None:
    """The metadata rule that binds this licence, or ``None``."""
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        page_url = urls[index] if index < len(urls) else None
        if _page_names_subject(page, names, subject, page_url):
            rule = _licence_rule(page, page_url, licence_url, licence_text)
            if rule:
                return rule
    return None


#: One sentence. The subject is the derivatives. They are or remain subject to,
#: or must or shall be distributed under, these or this terms, licence, or
#: agreement. ``derivatives`` opens the sentence or follows whitespace, so a
#: hyphen in ``non-derivatives`` does not count. ``not``, ``no``, ``none`` and
#: ``need not`` anywhere in the match reject the sentence. A grant preamble
#: and a notice-retention sentence do not match.
_DERIVATIVE_TERMS = re.compile(
    r"(?:^|(?<=\s))(?:model\s+)?derivatives?\b"
    r"[^.;!?]{0,220}?"
    r"(?:"
    r"(?:(?:must|shall)\s+)?(?:are|remain)\s+subject\s+to"
    r"|"
    r"(?:must|shall)\s+be\s+distributed\s+under"
    r")"
    r"[^.;!?]{0,80}?"
    r"\b(?:these|this)\b"
    r"[^.;!?]{0,40}?"
    r"\b(?:terms|licen[cs]es?|licences?|agreements?)\b",
    re.IGNORECASE,
)
_NEGATED_DUTY = re.compile(r"\b(?:not|no|none|need\s+not)\b", re.IGNORECASE)
#: The retained Gemma terms split this duty across the next sentence. Either
#: sentence alone is a Llama "copy of this Agreement" or an OpenRAIL
#: use-restriction carry-over, and neither of those matches on its own.
_GEMMA_DERIVATIVE_TERMS = re.compile(
    r"(?:^|(?<=\s))(?:model\s+)?derivatives?\s+are\s+subject\s+to\s+the\s+use\s+restrictions\b"
    r".{0,240}?"
    r"\ba\s+copy\s+of\s+this\s+agreement\b",
    re.IGNORECASE | re.DOTALL,
)


def licence_requires_derivative_terms(text: str | None) -> bool:
    """The licence says a derivative must be distributed under it, or stay subject to it.

    The sentence's subject is the derivatives. It says they are or remain
    subject to, or must or shall be distributed under, these or this terms,
    licence, or agreement. ``derivatives`` opens the sentence or follows
    whitespace. ``Non-derivatives`` does not count. ``not``, ``no``, ``none``
    and ``need not`` anywhere in the match reject it. A grant to prepare
    derivative works is not enough, and neither is a grant preamble that only
    says the grant is subject to the licence.

    The retained Gemma terms match by saying Model Derivatives are subject to
    the use restrictions and, in the next sentence, that recipients of those
    derivatives get a copy of this Agreement. A Llama sentence that only says
    to provide a copy of this Agreement, and an OpenRAIL sentence that only
    carries use restrictions onto derivatives, do not match. MIT and
    Apache-2.0 do not say this. Keeping their notices is not this duty.
    """
    if not text:
        return False
    flat = re.sub(r"\s+", " ", text)
    for match in _DERIVATIVE_TERMS.finditer(flat):
        if _NEGATED_DUTY.search(match.group(0)):
            continue
        return True
    gemma = _GEMMA_DERIVATIVE_TERMS.search(flat)
    return gemma is not None and _NEGATED_DUTY.search(gemma.group(0)) is None


def licence_is_bound(names: Sequence[str], pages: Sequence[str], licence_url: str | None, *,
                     subject: str | None = None,
                     page_urls: Sequence[str | None] | None = None,
                     licence_text: str | None = None,
                     base_model: str | None = None) -> str | None:
    """The rule that binds this licence to the subject, or ``None``.

    Registered provider terms require an exact binding template. Its source
    URL, complete retained region hash, governing URL and canonical model id
    must match. No legacy link, name or base-model rule can be its fallback.

    A page names the subject by its display name or repository id, as a whole
    name, or when the page URL's repository name is that same whole name.
    ``-``, ``_``, ``.`` and spaces separate segments. A prefix of a longer
    hyphen-joined name does not count: ``Querit`` is not ``Querit-4B``.
    A family name does not count.

    ``license:`` and ``license_link:`` are read from YAML front matter when
    the page has it, and from the whole page otherwise.

    The licence rule is the first that holds. A ``license_link`` is exclusive:
    when the front matter has one, only a source that matches it binds.
    A relative link resolves against the page URL's directory. On
    huggingface.co, ``raw``, ``resolve`` and ``blob`` name the same file.

    With no ``license_link``: ``repo-location`` (a root file named
    ``LICENSE*``, ``LICENCE*`` or
    ``COPYING*`` in the page's own repository, and the page has a
    ``license:`` field), or ``SPDX`` (the field names a shared text in
    :data:`SPDX_LICENCE_URLS`). A ``license:`` of ``mit`` or ``apache-2.0``
    binds that root file only when ``licence_text`` contains the signature
    in :data:`SPDX_SIGNATURES`. ``license: other``, and any id outside that
    table, binds the root file by location. ``README.md``, ``config.json``
    and a subdirectory do not. ``license: other`` does not bind a shared
    text. A file in a different repository binds only by ``license_link``.

    When none of those rules name the subject, a licence bound to
    ``base_model`` binds the subject too. The card field is ``base_model``.
    The binding page declares that base in ``base_model`` (a string or a list
    of repository ids, compared case-insensitively). Fenced YAML counts. So
    do the leading ``key: value`` lines of a normalised page, whose fences
    the text normaliser has already dropped, including a list written as
    ``base_model:`` and then ``- id``. A heading, a blank line, or any other
    line ends that block. A prose mention of the base does not count. The
    same license_link, repo-location and SPDX rules have to hold on that page,
    and :func:`licence_requires_derivative_terms` has to be true of the
    licence text. The returned rule is ``base-model``. No ``base_model``, a
    base the front matter does not list, or a licence that only grants
    modification, does not bind. MIT and Apache-2.0 do not require
    derivative terms, so they do not bind by this path. A direct rule still
    wins when the page names the subject itself.
    """
    # Reviewed provider terms never fall back to page-wide name/link inference.
    if licence_url and any(_licence_url_key(template.terms_url) == _licence_url_key(licence_url)
                           for template in LICENCE_BINDING_TEMPLATES):
        return "exact-template" if exact_licence_binding(
            subject, pages, page_urls, licence_url,
        ) else None
    direct = _bound_on_pages(
        names, pages, licence_url, subject=subject, page_urls=page_urls,
        licence_text=licence_text,
    )
    if direct:
        return direct
    base = (base_model or "").strip()
    if not base or (subject and base.casefold() == subject.casefold()):
        return None
    if not licence_requires_derivative_terms(licence_text):
        return None
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        if not _page_declares_base(page, base):
            continue
        page_url = urls[index] if index < len(urls) else None
        if _licence_rule(page, page_url, licence_url, licence_text):
            return "base-model"
    return None


def _licence_subject(claim: Claim, bindings: Sequence[str],
                     binding_urls: Sequence[str | None] | None, licence_url: str | None,
                     text: str) -> str | None:
    rule = licence_is_bound(claim.names, bindings, licence_url, subject=claim.subject,
                            page_urls=binding_urls, licence_text=text,
                            base_model=claim.base_model)
    if rule in {"base-model", "exact-template"}:
        # These bind canonical model IDs by reviewed metadata, not a page name.
        return claim.names[0]
    if rule is None:
        return None
    urls = tuple(binding_urls or ())
    return next((published for i, page in enumerate(bindings)
                 if (published := _page_names_subject(
                     page, claim.names, claim.subject, urls[i] if i < len(urls) else None))), None)


# A normalised page has no fences: ``---`` is only punctuation, so text-default
# drops it. The front matter is then the leading ``key: value`` lines. A colon
# has to be followed by a space, so a URL (``https://``) is not a key.
_KEY_LINE = re.compile(
    r"^[A-Za-z_][\w-]*[ \t]*:(?:[ \t]+(?P<value>\S(?:.*\S)?)|[ \t]*)$"
)
_LIST_ITEM = re.compile(r"^[ \t]*-[ \t]+\S")
_HEADING_LINE = re.compile(r"^[ \t]*#[ \t]*\S")


def _load_mapping(text: str) -> Mapping[str, Any] | None:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _fenced_front_matter(page: str) -> str | None:
    """The text between opening fences, or ``None`` when the page has none."""
    if not page.startswith("---"):
        return None
    parts = page.split("---", 2)
    if len(parts) < 3 or parts[0].strip():
        return None
    return parts[1]


def _leading_mapping_block(page: str) -> str:
    """Leading ``key: value`` lines, including ``base_model:`` then ``- id``.

    A heading, a blank line, or any other line ends the block. That is the
    front matter left after the text normaliser drops the fences.
    """
    taken: list[str] = []
    in_list = False
    for line in page.splitlines():
        if not line.strip():
            if taken:
                break
            continue
        if _HEADING_LINE.match(line):
            break
        key = _KEY_LINE.match(line)
        if key:
            taken.append(line)
            in_list = key.group("value") is None
            continue
        if in_list and _LIST_ITEM.match(line):
            taken.append(line)
            continue
        break
    return "\n".join(taken)


def _front_matter_mapping(page: str) -> Mapping[str, Any] | None:
    """The page's YAML mapping, fenced or the normalised leading keys."""
    text = page.lstrip("\ufeff")
    fenced = _fenced_front_matter(text)
    if fenced is not None:
        return _load_mapping(fenced)
    block = _leading_mapping_block(text)
    if not block:
        return None
    return _load_mapping(block)


def _declared_base_models(page: str) -> tuple[str, ...]:
    """Repository ids in the front matter ``base_model`` string or list."""
    data = _front_matter_mapping(page)
    if not data or "base_model" not in data:
        return ()
    raw = data["base_model"]
    if isinstance(raw, str):
        items: tuple[Any, ...] = (raw,)
    elif isinstance(raw, list):
        items = tuple(raw)
    else:
        return ()
    return tuple(item.strip() for item in items if isinstance(item, str) and item.strip())


def _page_declares_base(page: str, base: str) -> bool:
    """The front matter ``base_model`` entry lists this repository id."""
    wanted = base.strip().casefold()
    if not wanted:
        return False
    return any(item.casefold() == wanted for item in _declared_base_models(page))


class LicenceExtractor:
    """Reads one ``licence.*`` value from a licence or terms document.

    It uses the same injected ``complete(prompt)``, cache and call budget as
    ``LLMExtractor``. The prompt gives the facet's definition, the reading
    rule for that facet, and the allowed values. It never shows the collector's
    value. A missing or non-verbatim
    clause is unparseable, so it is not evidence. A licence does not name the
    model: the reading's subject is the claim's name only when a binding page
    passes :func:`licence_is_bound`. A licence bound to ``claim.base_model``
    also names the subject when the page's YAML front matter lists that base
    and the licence requires derivatives to carry its terms.
    """

    def __init__(self, complete: Callable[[str], str], *, agent: str, model: str,
                 model_family: str, cache: LLMCache | None = None) -> None:
        self.complete = complete
        self.cache = cache
        self.actor = VerificationActor(
            agent=agent, model_family=model_family, method=f"licence-extract:{model}",
        )

    def accepts(self, text: str) -> bool:
        # Selected only for a licence claim cited to a licence or terms source.
        return False

    def extract(self, claim: Claim, text: str, *,
                cache_key: tuple[str, ...] | None = None,
                bindings: Sequence[str] = (),
                binding_urls: Sequence[str | None] | None = None,
                licence_url: str | None = None) -> list[Reading]:
        prompt, bound = _licence_prompt(claim, text)
        reply, store_key = _load_reply(
            self.complete, self.cache, LICENCE_PROMPT, prompt, cache_key, bound=bound,
        )
        try:
            data = json.loads(_strip_fence(reply))
            if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
                data = data[0]
            if not isinstance(data, dict):
                raise ValueError("not an object")
            clauses = data.get("clauses")
            if not isinstance(clauses, list) or not clauses:
                raise ValueError("clauses are missing")
            normal_text = normalise_name(text)
            for clause in clauses:
                if not isinstance(clause, str) or not clause.strip() \
                        or normalise_name(clause) not in normal_text:
                    raise ValueError("quoted clause is missing or is not verbatim source text")
            value = _as_licence_value(data.get("value"))
        except (ValueError, TypeError) as exc:
            raise ExtractorError(f"unparseable reply from {self.actor.method}: {exc}") from exc
        if self.cache is not None and store_key:
            self.cache.put(store_key, reply)
        subject = _licence_subject(claim, bindings, binding_urls, licence_url, text)
        shown: JsonValue = None if value is None else str(value)
        unit = None
        if shown is not None and parse_quantity(shown) is not None:
            unit = default_registry().facet(claim.field).unit
        return [Reading(subject=subject, value=shown, unit=unit)]


class LicenceSentenceTemplate(NamedTuple):
    """One curated sentence in a reviewed source region; no retained legal text."""

    source_family: str
    source_url: str
    region_sha256: str
    sentence_sha256: str
    facet: str
    value: str
    label: str


class LicenceBindingTemplate(NamedTuple):
    """One reviewed policy region and the canonical model ids it binds."""

    source_url: str
    region_sha256: str
    terms_url: str
    model_ids: tuple[str, ...]


# Hash the complete StoredRegions text, retaining HTML attributes through the
# source's text-default normalizer. No rendered-name or href inference occurs.
LICENCE_BINDING_TEMPLATES: tuple[LicenceBindingTemplate, ...] = (
    LicenceBindingTemplate(
        source_url="https://dev.meta.ai/legal/geographic-use-policy",
        region_sha256="c52b1e5030e616c5753a228a847dc958cf05c473cabb2e377f7479ae3a114d1c",
        terms_url="https://dev.meta.ai/legal/terms-of-service",
        model_ids=("meta/muse-spark-1-1", "meta/muse-spark-1-3"),
    ),
    LicenceBindingTemplate(
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        region_sha256="b5a8f056b86b0b8d816c4d1b6f940460961ac2e0be9c80826458ab20bb78abd1",
        terms_url="https://ai.google.dev/gemini-api/terms",
        model_ids=("google/gemini-2-5-flash",),
    ),
    LicenceBindingTemplate(
        source_url="https://help.openai.com/en/articles/12003714-chatgpt-business-models-and-limits",
        region_sha256="c17bfc527d6d8089ef90dd127a6ba1c7eecbeb6327d1efc381e2249eb3391e8e",
        terms_url="https://openai.com/policies/services-agreement/",
        model_ids=("openai/gpt-6-luna",),
    ),
    LicenceBindingTemplate(
        source_url="https://docs.typesafe.ai/llms-full.txt",
        region_sha256="0269039d9ad6da4305d61a245ebfe54e98fd21b341b6cbb9a6efdea9cbe83ba0",
        terms_url="https://typesafe.ai/legal/mca",
        model_ids=("typesafe/jev-1-13",),
    ),
)


def exact_licence_binding(subject: str | None, pages: Sequence[str],
                          page_urls: Sequence[str | None] | None,
                          terms_url: str | None) -> bool:
    """Bind only a registered canonical id at its reviewed source and region."""
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        source_url = urls[index] if index < len(urls) else None
        digest = hashlib.sha256(page.encode("utf-8")).hexdigest()
        if any(template.source_url == source_url and template.region_sha256 == digest
               and template.terms_url == terms_url and subject in template.model_ids
               for template in LICENCE_BINDING_TEMPLATES):
            return True
    return False


class _LicenceProseParser(HTMLParser):
    """Remove markup once, preserving element text and literal angle brackets."""

    _blocks = frozenset({"p", "li", "br", "div", "td", "th", "h1", "h2", "h3",
                         "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._blocks:
            self.parts.append("\n")

    def handle_comment(self, data: str) -> None:
        # HTML comments are not rendered. Their words cannot alter the visible
        # operative sentence, even when they contain tags, bans or negation.
        pass


def _licence_prose(text: str) -> str:
    parser = _LicenceProseParser()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def _fold_licence_prose(prose: str) -> str:
    return re.sub(r"\s+", " ", prose.translate(_LICENCE_QUOTE_CHARS)).strip().casefold()


def normalise_licence_sentence(text: str) -> str:
    """Fold visible text, whitespace, quote forms and case, retaining punctuation."""
    return _fold_licence_prose(_licence_prose(text))


def licence_sentences(text: str) -> tuple[str, ...]:
    """Normalised plain sentences; decoded visible text is never parsed again."""
    prose = _licence_prose(text)
    return tuple(_fold_licence_prose(part)
                 for part in re.split(r"(?<=[.!?])\s+|\n+", prose) if part.strip())


def licence_sentence_hash(text: str) -> str:
    return hashlib.sha256(normalise_licence_sentence(text).encode("utf-8")).hexdigest()


# Seeded offline from data PR #80's retained regions. Sentence and context hashes
# are exact; labels paraphrase the rights read. No private source text is stored.
LICENCE_SENTENCE_TEMPLATES: tuple[LicenceSentenceTemplate, ...] = (
    LicenceSentenceTemplate(
        source_family="gemini-api-terms",
        source_url="https://ai.google.dev/gemini-api/terms",
        region_sha256="6c0e3166eca75ffdae0b11e7e6d35ffd2b49f643e7282f2bfb629a736a2734a5",
        sentence_sha256="5fd684fb3615098c9385a5f7fb6c021a205c9633a7841d72dd5c8ffc144097bc",
        facet="licence.output_training",
        value="restricted",
        label="Grounded-search output training restriction",
    ),
    LicenceSentenceTemplate(
        source_family="openai-services-agreement",
        source_url="https://openai.com/policies/services-agreement/",
        region_sha256="8a06c8a88c1e26e848092604bdd6fcb3f534aec80dd96e4f5462aedff9ac6c7f",
        sentence_sha256="3407fbe7a3601cb59daa07eb28a6fc746e868179c54be5318ae63e425ddc979f",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Customer access under agreement",
    ),
    LicenceSentenceTemplate(
        source_family="openai-services-agreement",
        source_url="https://openai.com/policies/services-agreement/",
        region_sha256="8a06c8a88c1e26e848092604bdd6fcb3f534aec80dd96e4f5462aedff9ac6c7f",
        sentence_sha256="fb9af22e755b31e4e967593a89796a263bdb0ba2408dfd0bcf8e2494456af9a1",
        facet="licence.output_training",
        value="restricted",
        label="Competing-model output limits with exceptions",
    ),
    LicenceSentenceTemplate(
        source_family="typesafe-mca",
        source_url="https://typesafe.ai/legal/mca",
        region_sha256="04680bf41c2aa2a4393a6856e228dd7800613118c638fc53a7200404a201e423",
        sentence_sha256="1276aa3df0476534ea590a4d7d0aaf94aea70be305982114333f2a73c5179da0",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Conditional customer/API licence",
    ),
    LicenceSentenceTemplate(
        source_family="typesafe-mca",
        source_url="https://typesafe.ai/legal/mca",
        region_sha256="04680bf41c2aa2a4393a6856e228dd7800613118c638fc53a7200404a201e423",
        sentence_sha256="86a6044662850300e9c71196059b4749c5f58e4e7157fcf711495e7edc7e54f9",
        facet="licence.output_training",
        value="restricted",
        label="Customer output distillation and imitation limits",
    ),
    LicenceSentenceTemplate(
        source_family="meta-api-terms",
        source_url="https://dev.meta.ai/legal/terms-of-service",
        region_sha256="d2c86ed7725d564d163114111fb629b28bd4e5989eeb893137aff91bbdfc70d4",
        sentence_sha256="748e8183fa0d3d264be2749157edd784eb57beb7ff5a2d9d6a6b6bee7b015af8",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Conditional integrated-product grant",
    ),
    LicenceSentenceTemplate(
        source_family="meta-api-terms",
        source_url="https://dev.meta.ai/legal/terms-of-service",
        region_sha256="d2c86ed7725d564d163114111fb629b28bd4e5989eeb893137aff91bbdfc70d4",
        sentence_sha256="cce2c816c4a0e5ea24e80f446806a927ae1909dcf244add087230fb4da86928c",
        facet="licence.output_training",
        value="restricted",
        label="Competing-model output training limits with authorization exception",
    ),
)


class LicenceTermsExtractor:
    """Read registered operative sentences within their reviewed source context.

    A changed sentence or region requires another review. Unknown clauses do not
    imply rights, prohibitions or an absent cap. Source-kind checks still apply.
    Binding requires an exact reviewed policy region and an explicit canonical
    model id. A numeric MAU agreement clause can also stand alone.
    """

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="licence-terms@3",
    )

    def __init__(self, *, templates: Sequence[LicenceSentenceTemplate] | None = None) -> None:
        self.templates = tuple(LICENCE_SENTENCE_TEMPLATES if templates is None else templates)

    def accepts(self, text: str) -> bool:
        return False  # Licence claims dispatch by source kind, URL and registered reading.

    def values(self, field: str, text: str, *, licence_url: str | None = None) -> set[str]:
        region_hash = licence_sentence_hash(text)
        hashes = {hashlib.sha256(sentence.encode("utf-8")).hexdigest()
                  for sentence in licence_sentences(text)}
        values = {
            template.value for template in self.templates
            if template.source_url == licence_url and template.facet == field
            and template.region_sha256 == region_hash and template.sentence_sha256 in hashes
        }
        if field == "licence.user_cap":
            # The entire cited region must be this one statement, with no other
            # context that could make the threshold illustrative or nonoperative.
            sentence = normalise_licence_sentence(text)
            match = re.fullmatch(
                r"if (?:you|the licensee) (?:exceed|serve more than) "
                r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?: (?:million|billion))?) "
                r"monthly active users, (?:you must obtain a separate (?:agreement|licen[cs]e)"
                r"|a separate (?:agreement|licen[cs]e) is required)\.",
                sentence,
            )
            if match:
                number, _, magnitude = match.group(1).partition(" ")
                scale = {"": 1, "million": 1_000_000, "billion": 1_000_000_000}[magnitude]
                values.add(str(Decimal(number.replace(",", "")) * scale))
        return values

    def extract(self, claim: Claim, text: str, *, bindings: Sequence[str] = (),
                binding_urls: Sequence[str | None] | None = None,
                licence_url: str | None = None, **_extra: object) -> list[Reading]:
        values = self.values(claim.field, text, licence_url=licence_url)
        if len(values) != 1:
            raise ExtractorError(f"no unambiguous registered sentence for {claim.field}")
        subject = claim.names[0] if exact_licence_binding(
            claim.subject, bindings, binding_urls, licence_url,
        ) else None
        unit = "monthly_active_users" if claim.field == "licence.user_cap" else None
        return [Reading(subject, values.pop(), unit)]


class CanonicalClause(NamedTuple):
    """A canonical licence facet: the value, a verbatim clause, and the rule key."""

    value: JsonValue
    clause: str
    rule: str


_LICENCE_QUOTE_CHARS = str.maketrans({
    "\u201c": '"',
    "\u201d": '"',
    "\u2018": "'",
    "\u2019": "'",
    "\u00a0": " ",
})


def _canonical_form(text: str) -> str:
    """The licence collapsed to one spacing, and one way of writing the warranty.

    Retained MIT files write the warranty as ``"AS IS"``, with curly quotes, or
    as ``*AS IS*`` (Phi-4). Signatures and the canonical body are compared
    after those three are the same sentence.
    """
    straight = text.translate(_LICENCE_QUOTE_CHARS).replace("*AS IS*", '"AS IS"')
    return re.sub(r"\s+", " ", straight).strip()


#: Verbatim operative sentences. Every phrase has to appear. The MIT warranty
#: is matched on :func:`_canonical_form`, so curly quotes and ``*AS IS*`` count.
CANONICAL_LICENCE_SIGNATURES: dict[str, tuple[str, ...]] = {
    "mit": (
        "Permission is hereby granted, free of charge",
        'THE SOFTWARE IS PROVIDED "AS IS"',
    ),
    "apache-2.0": (
        "Apache License",
        "Version 2.0, January 2004",
        "2. Grant of Copyright License. Subject to the terms and conditions of "
        "this License, each Contributor hereby grants to You a perpetual, "
        "worldwide, non-exclusive, no-charge, royalty-free, irrevocable "
        "copyright license to reproduce, prepare Derivative Works of",
    ),
}

#: A phrase that means the text adds terms the canonical licence does not have.
#: Extra guard beside :data:`CANONICAL_LICENCE_RESIDUALS`. A short restriction
#: can avoid every phrase here and still miss the residual list.
CANONICAL_LICENCE_RED_FLAGS: tuple[str, ...] = (
    "separate agreement",
    "monthly active users",
    "not intended for use",
    "prohibited use",
    "acceptable use",
)

#: Collapsed characters allowed outside the canonical body. The longest retained
#: residual is 1,092 characters on apache.org ``LICENSE-2.0.txt`` (the space
#: after the terms, then the appendix). 1,200 leaves a margin.
CANONICAL_LICENCE_OUTSIDE_LIMIT = 1200

_MIT_CANONICAL_TEXT = """\
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

_APACHE_CANONICAL_TEXT = """\
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/

   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

   1. Definitions.

      "License" shall mean the terms and conditions for use, reproduction,
      and distribution as defined by Sections 1 through 9 of this document.

      "Licensor" shall mean the copyright owner or entity authorized by
      the copyright owner that is granting the License.

      "Legal Entity" shall mean the union of the acting entity and all
      other entities that control, are controlled by, or are under common
      control with that entity. For the purposes of this definition,
      "control" means (i) the power, direct or indirect, to cause the
      direction or management of such entity, whether by contract or
      otherwise, or (ii) ownership of fifty percent (50%) or more of the
      outstanding shares, or (iii) beneficial ownership of such entity.

      "You" (or "Your") shall mean an individual or Legal Entity
      exercising permissions granted by this License.

      "Source" form shall mean the preferred form for making modifications,
      including but not limited to software source code, documentation
      source, and configuration files.

      "Object" form shall mean any form resulting from mechanical
      transformation or translation of a Source form, including but
      not limited to compiled object code, generated documentation,
      and conversions to other media types.

      "Work" shall mean the work of authorship, whether in Source or
      Object form, made available under the License, as indicated by a
      copyright notice that is included in or attached to the work
      (an example is provided in the Appendix below).

      "Derivative Works" shall mean any work, whether in Source or Object
      form, that is based on (or derived from) the Work and for which the
      editorial revisions, annotations, elaborations, or other modifications
      represent, as a whole, an original work of authorship. For the purposes
      of this License, Derivative Works shall not include works that remain
      separable from, or merely link (or bind by name) to the interfaces of,
      the Work and Derivative Works thereof.

      "Contribution" shall mean any work of authorship, including
      the original version of the Work and any modifications or additions
      to that Work or Derivative Works thereof, that is intentionally
      submitted to Licensor for inclusion in the Work by the copyright owner
      or by an individual or Legal Entity authorized to submit on behalf of
      the copyright owner. For the purposes of this definition, "submitted"
      means any form of electronic, verbal, or written communication sent
      to the Licensor or its representatives, including but not limited to
      communication on electronic mailing lists, source code control systems,
      and issue tracking systems that are managed by, or on behalf of, the
      Licensor for the purpose of discussing and improving the Work, but
      excluding communication that is conspicuously marked or otherwise
      designated in writing by the copyright owner as "Not a Contribution."

      "Contributor" shall mean Licensor and any individual or Legal Entity
      on behalf of whom a Contribution has been received by Licensor and
      subsequently incorporated within the Work.

   2. Grant of Copyright License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      copyright license to reproduce, prepare Derivative Works of,
      publicly display, publicly perform, sublicense, and distribute the
      Work and such Derivative Works in Source or Object form.

   3. Grant of Patent License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      (except as stated in this section) patent license to make, have made,
      use, offer to sell, sell, import, and otherwise transfer the Work,
      where such license applies only to those patent claims licensable
      by such Contributor that are necessarily infringed by their
      Contribution(s) alone or by combination of their Contribution(s)
      with the Work to which such Contribution(s) was submitted. If You
      institute patent litigation against any entity (including a
      cross-claim or counterclaim in a lawsuit) alleging that the Work
      or a Contribution incorporated within the Work constitutes direct
      or contributory patent infringement, then any patent licenses
      granted to You under this License for that Work shall terminate
      as of the date such litigation is filed.

   4. Redistribution. You may reproduce and distribute copies of the
      Work or Derivative Works thereof in any medium, with or without
      modifications, and in Source or Object form, provided that You
      meet the following conditions:

      (a) You must give any other recipients of the Work or
          Derivative Works a copy of this License; and

      (b) You must cause any modified files to carry prominent notices
          stating that You changed the files; and

      (c) You must retain, in the Source form of any Derivative Works
          that You distribute, all copyright, patent, trademark, and
          attribution notices from the Source form of the Work,
          excluding those notices that do not pertain to any part of
          the Derivative Works; and

      (d) If the Work includes a "NOTICE" text file as part of its
          distribution, then any Derivative Works that You distribute must
          include a readable copy of the attribution notices contained
          within such NOTICE file, excluding those notices that do not
          pertain to any part of the Derivative Works, in at least one
          of the following places: within a NOTICE text file distributed
          as part of the Derivative Works; within the Source form or
          documentation, if provided along with the Derivative Works; or,
          within a display generated by the Derivative Works, if and
          wherever such third-party notices normally appear. The contents
          of the NOTICE file are for informational purposes only and
          do not modify the License. You may add Your own attribution
          notices within Derivative Works that You distribute, alongside
          or as an addendum to the NOTICE text from the Work, provided
          that such additional attribution notices cannot be construed
          as modifying the License.

      You may add Your own copyright statement to Your modifications and
      may provide additional or different license terms and conditions
      for use, reproduction, or distribution of Your modifications, or
      for any such Derivative Works as a whole, provided Your use,
      reproduction, and distribution of the Work otherwise complies with
      the conditions stated in this License.

   5. Submission of Contributions. Unless You explicitly state otherwise,
      any Contribution intentionally submitted for inclusion in the Work
      by You to the Licensor shall be under the terms and conditions of
      this License, without any additional terms or conditions.
      Notwithstanding the above, nothing herein shall supersede or modify
      the terms of any separate license agreement you may have executed
      with Licensor regarding such Contributions.

   6. Trademarks. This License does not grant permission to use the trade
      names, trademarks, service marks, or product names of the Licensor,
      except as required for reasonable and customary use in describing the
      origin of the Work and reproducing the content of the NOTICE file.

   7. Disclaimer of Warranty. Unless required by applicable law or
      agreed to in writing, Licensor provides the Work (and each
      Contributor provides its Contributions) on an "AS IS" BASIS,
      WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
      implied, including, without limitation, any warranties or conditions
      of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A
      PARTICULAR PURPOSE. You are solely responsible for determining the
      appropriateness of using or redistributing the Work and assume any
      risks associated with Your exercise of permissions under this License.

   8. Limitation of Liability. In no event and under no legal theory,
      whether in tort (including negligence), contract, or otherwise,
      unless required by applicable law (such as deliberate and grossly
      negligent acts) or agreed to in writing, shall any Contributor be
      liable to You for damages, including any direct, indirect, special,
      incidental, or consequential damages of any character arising as a
      result of this License or out of the use or inability to use the
      Work (including but not limited to damages for loss of goodwill,
      work stoppage, computer failure or malfunction, or any and all
      other commercial damages or losses), even if such Contributor
      has been advised of the possibility of such damages.

   9. Accepting Warranty or Additional Liability. While redistributing
      the Work or Derivative Works thereof, You may choose to offer,
      and charge a fee for, acceptance of support, warranty, indemnity,
      or other liability obligations and/or rights consistent with this
      License. However, in accepting such obligations, You may act only
      on Your own behalf and on Your sole responsibility, not on behalf
      of any other Contributor, and only if You agree to indemnify,
      defend, and hold each Contributor harmless for any liability
      incurred by, or claims asserted against, such Contributor by reason
      of your accepting any such warranty or additional liability.

   END OF TERMS AND CONDITIONS
"""

#: The Apache how-to appendix, through the end of the boilerplate notice.
#: Verbatim apart from the copyright line, which the notice tells the holder
#: to fill in (Qwen writes ``Copyright 2024 Alibaba Cloud``).
_APACHE_APPENDIX_TEXT = """\
   APPENDIX: How to apply the Apache License to your work.

      To apply the Apache License to your work, attach the following
      boilerplate notice, with the fields enclosed by brackets "[]"
      replaced with your own identifying information. (Don't include
      the brackets!)  The text should be enclosed in the appropriate
      comment syntax for the file format. We also recommend that a
      file or class name and description of purpose be included on the
      same "printed page" as the copyright notice for easier
      identification within third-party archives.

   Copyright [yyyy] [name of copyright owner]

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
"""

_APACHE_APPENDIX_COPYRIGHT = "Copyright [yyyy] [name of copyright owner]"

CANONICAL_LICENCE_BODIES: dict[str, str] = {
    "mit": _canonical_form(_MIT_CANONICAL_TEXT),
    "apache-2.0": _canonical_form(_APACHE_CANONICAL_TEXT),
}

_APACHE_APPENDIX = _canonical_form(_APACHE_APPENDIX_TEXT)
if _APACHE_APPENDIX.count(_APACHE_APPENDIX_COPYRIGHT) != 1:
    raise RuntimeError("apache appendix copyright line is not verbatim once")
_APPENDIX_HEAD, _APPENDIX_TAIL = _APACHE_APPENDIX.split(_APACHE_APPENDIX_COPYRIGHT, 1)
if not _APPENDIX_HEAD.startswith("APPENDIX: How to apply the Apache License to your work."):
    raise RuntimeError("apache appendix does not start at the how-to heading")
if not _APPENDIX_TAIL.endswith("limitations under the License."):
    raise RuntimeError("apache appendix does not end at the boilerplate notice")
if _APPENDIX_HEAD in CANONICAL_LICENCE_BODIES["apache-2.0"]:
    raise RuntimeError("apache appendix heading is inside the canonical body")


#: Exact ``(before, after)`` text around a canonical body, after
#: :func:`_canonical_form` and whitespace stripping. For Apache-2.0, ``after``
#: is what remains once the canonical appendix is removed, so it is the
#: copyright line between the how-to and the boilerplate, or empty for complete
#: operative terms without that optional appendix.
#:
#: DeepSeek-V4-Pro, DeepSeek-V4.1-Flash, and ``model-143-deepseek-v4-license``
#: are the same retained bytes as DeepSeek-V3.1, so they share that pair.
#: A copyright line that is not listed here is not read by this extractor
#: until the residual is reviewed and added in code.
CANONICAL_LICENCE_RESIDUALS: dict[str, frozenset[tuple[str, str]]] = {
    "mit": frozenset({
        (
            "Popular / Strong Community The MIT License Version N/A "
            "SPDX short identifier: MIT Copyright <YEAR> <COPYRIGHT HOLDER>",
            "",
        ),
        ("Microsoft. Copyright (c) Microsoft Corporation. MIT License", ""),
        ("MIT License Copyright (c) 2023 DeepSeek", ""),
        ("MIT License Copyright (c) 2026 Zhipu AI", ""),
    }),
    "apache-2.0": frozenset({
        ("", ""),  # Complete operative terms; the application appendix is optional.
        ("", "Copyright [yyyy] [name of copyright owner]"),
        ("", "Copyright 2024 Alibaba Cloud"),
    }),
}
if set(CANONICAL_LICENCE_RESIDUALS) != set(CANONICAL_LICENCE_BODIES):
    raise RuntimeError("residual table does not match the canonical bodies")


def _canonical_clause(value: JsonValue, clause: str, rule: str) -> CanonicalClause:
    if rule not in LICENCE_READING_RULES:
        raise RuntimeError(f"no licence reading rule for {rule}")
    return CanonicalClause(value, clause, rule)


#: Facet values for a canonical text. ``rule`` is the ``LICENCE_READING_RULES``
#: key. ``None`` is ``not_disclosed``. Notice retention is not a condition
#: (``LICENCE_CONDITION_RULE``), so commercial use and fine-tuning are
#: ``permitted``.
CANONICAL_LICENCE_READINGS: dict[str, dict[str, CanonicalClause]] = {
    "mit": {
        "licence.commercial_use": _canonical_clause(
            "permitted", "sell copies of the Software", "licence.commercial_use",
        ),
        "licence.user_cap": _canonical_clause(
            "unbounded",
            "The above copyright notice and this permission notice shall be included "
            "in all copies or substantial portions of the Software.",
            "licence.user_cap",
        ),
        "licence.output_training": _canonical_clause(
            None,
            "to use, copy, modify, merge, publish, distribute, sublicense, and/or "
            "sell copies of the Software",
            "licence.output_training",
        ),
        "licence.fine_tuning": _canonical_clause(
            "permitted",
            "modify, merge, publish, distribute, sublicense, and/or sell copies "
            "of the Software",
            "licence.fine_tuning",
        ),
    },
    "apache-2.0": {
        "licence.commercial_use": _canonical_clause(
            "permitted",
            "make, have made, use, offer to sell, sell",
            "licence.commercial_use",
        ),
        "licence.user_cap": _canonical_clause(
            "unbounded",
            "copyright license to reproduce, prepare Derivative Works of",
            "licence.user_cap",
        ),
        "licence.output_training": _canonical_clause(
            None, "prepare Derivative Works", "licence.output_training",
        ),
        "licence.fine_tuning": _canonical_clause(
            "permitted", "prepare Derivative Works", "licence.fine_tuning",
        ),
    },
}

for _spdx, _phrases in CANONICAL_LICENCE_SIGNATURES.items():
    _body = CANONICAL_LICENCE_BODIES[_spdx]
    for _phrase in _phrases:
        if _phrase not in _body:
            raise RuntimeError(f"{_spdx} signature is not in the canonical body: {_phrase}")
for _spdx, _rows in CANONICAL_LICENCE_READINGS.items():
    _body = CANONICAL_LICENCE_BODIES[_spdx]
    for _facet, _row in _rows.items():
        if _row.rule != _facet or _row.clause not in _body:
            raise RuntimeError(f"{_spdx} {_facet} clause is not in the canonical body")


def _strip_apache_appendix(residual: str) -> str | None:
    """Remove one verbatim Apache how-to and boilerplate notice.

    The copyright line between them stays, so :data:`CANONICAL_LICENCE_RESIDUALS`
    can require that line exactly. ``None`` when an ``APPENDIX:`` is present
    and the how-to or the boilerplate is not the canonical text.
    """
    start = residual.find(_APPENDIX_HEAD)
    if start < 0:
        if "APPENDIX:" in residual:
            return None
        return residual
    holder_at = start + len(_APPENDIX_HEAD)
    tail_at = residual.find(_APPENDIX_TAIL, holder_at)
    if tail_at < 0 or "APPENDIX:" in residual[tail_at + len(_APPENDIX_TAIL):]:
        return None
    holder = residual[holder_at:tail_at].strip()
    if not holder:
        return None
    end = tail_at + len(_APPENDIX_TAIL)
    left = residual[:start].strip()
    right = residual[end:].strip()
    return " ".join(part for part in (left, holder, right) if part)


def _canonical_licence_id(text: str) -> str | None:
    """``mit`` or ``apache-2.0`` when the signature, body, and residual all match.

    The signature has to match and the canonical body has to be present. The
    text before and after that body, after :func:`_canonical_form` and
    whitespace stripping, has to be a pair in :data:`CANONICAL_LICENCE_RESIDUALS`.
    For Apache-2.0 an optional appendix how-to and boilerplate are removed first,
    and the copyright line that was between them is the ``after`` value.
    The complete operative terms alone have an empty residual pair.

    Returns ``None`` when the notice-retention rule is no longer the one this
    table applies, when a red-flag phrase is present, when the text outside
    the canonical body is longer than :data:`CANONICAL_LICENCE_OUTSIDE_LIMIT`,
    or when the residual pair is not one this code records. A new canonical
    file with a different copyright line is not read here until that residual
    is reviewed and added in code. The licence reader then reads the text.
    """
    if (
        "Keeping a copyright, licence, NOTICE or change notice is not attribution "
        "and not a condition."
        not in LICENCE_CONDITION_RULE
    ):
        return None
    form = _canonical_form(text)
    if any(flag in form.casefold() for flag in CANONICAL_LICENCE_RED_FLAGS):
        return None
    matched = [
        spdx for spdx, phrases in CANONICAL_LICENCE_SIGNATURES.items()
        if all(phrase in form for phrase in phrases)
    ]
    if len(matched) != 1:
        return None
    spdx = matched[0]
    body = CANONICAL_LICENCE_BODIES[spdx]
    start = form.find(body)
    if start < 0:
        return None
    if len(form) - len(body) > CANONICAL_LICENCE_OUTSIDE_LIMIT:
        return None
    before = form[:start].strip()
    after = form[start + len(body):].strip()
    if spdx == "apache-2.0":
        stripped = _strip_apache_appendix(after)
        if stripped is None:
            return None
        after = stripped.strip()
    if (before, after) not in CANONICAL_LICENCE_RESIDUALS[spdx]:
        return None
    return spdx


def _text_around_body(spdx: str, before: str, after: str, *, appendix: bool) -> str:
    body = CANONICAL_LICENCE_BODIES[spdx]
    if appendix:
        after = f"{_APPENDIX_HEAD}{after}{_APPENDIX_TAIL}"
    return " ".join(part for part in (before, body, after) if part)


for _spdx, _pairs in CANONICAL_LICENCE_RESIDUALS.items():
    for _before, _after in _pairs:
        _plain = _text_around_body(_spdx, _before, _after, appendix=False)
        if _canonical_licence_id(_plain) != _spdx:
            raise RuntimeError(f"{_spdx} residual is not recognised around the body")
        if _spdx == "apache-2.0" and _after and _canonical_licence_id(
            _text_around_body(_spdx, _before, _after, appendix=True)
        ) != _spdx:
            raise RuntimeError(f"{_spdx} residual is not recognised with the appendix")


class CanonicalLicenceExtractor:
    """Reads the four ``licence.*`` facets from a canonical MIT or Apache-2.0 text.

    A deterministic extractor, so it counts as an independent second key.
    It accepts a ``licence_text`` region only. The text has to carry that
    licence's signature and its canonical body. The text before and after the
    body, after :func:`_canonical_form` and whitespace stripping, has to be a
    pair in :data:`CANONICAL_LICENCE_RESIDUALS`. For Apache-2.0 the how-to
    appendix and the boilerplate notice are removed first. The copyright line
    that was between them is the ``after`` residual, and it has to match
    exactly. A new canonical file with a different copyright line is not read
    here until that residual is reviewed and added in code. The licence reader
    then reads the region. The red-flag list is a second guard.

    The value for each facet is the one ``LICENCE_READING_RULES`` gives, with
    ``LICENCE_CONDITION_RULE`` applied: a duty to keep a notice is not a
    condition. The table quotes the operative clause and records the rule key.
    The reading's subject is the claim's name only when :func:`licence_is_bound`
    passes. A licence bound to ``claim.base_model`` also names the subject
    when that licence requires derivatives to carry its terms.
    """

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="canonical-licence@1",
    )

    def accepts(self, text: str) -> bool:
        return _canonical_licence_id(text) is not None

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        bindings: Sequence[str] = (),
        binding_urls: Sequence[str | None] | None = None,
        licence_url: str | None = None,
        **_extra: object,
    ) -> list[Reading]:
        spdx = _canonical_licence_id(text)
        if spdx is None:
            raise ExtractorError("not a canonical MIT or Apache-2.0 licence")
        row = CANONICAL_LICENCE_READINGS[spdx].get(claim.field)
        if row is None or row.rule != claim.field or claim.field not in LICENCE_READING_RULES:
            raise ExtractorError(f"no canonical reading for {claim.field}")
        if row.clause not in _canonical_form(text):
            raise ExtractorError("operative clause is not in the licence text")
        subject = _licence_subject(claim, bindings, binding_urls, licence_url, text)
        shown: JsonValue = None if row.value is None else str(row.value)
        return [Reading(subject=subject, value=shown)]


def claude_extractor(*, cache: LLMCache | None = None,
                     complete: Callable[[str], str] | None = None,
                     max_calls: int = 400) -> LLMExtractor:
    """The independent Claude Sonnet reader used by ``modelspec verify``."""
    return LLMExtractor(
        complete or ClaudeCLICompletion(max_calls=max_calls),
        agent="claude-cli",
        model="claude-sonnet-5",
        model_family="anthropic",
        cache=cache or LLMCache(),
    )


OLLAMA_URL = "http://100.127.37.30:11434/api/chat"
MISTRAL_MODEL = "mistral-large:123b-instruct-2411-q4_K_M"
#: The only models the ollama reader may run, each with its own model family.
#: A model is added here by a code change that is reviewed, never by
#: configuration; the family is the lab that trained it and is never
#: ``anthropic`` (a Claude collector would make it a false second key).
_OLLAMA_READER_IDS = {
    "gpt-oss:120b": "openai",
    "gpt-oss:20b": "openai",
    "gemma4:31b": "google",
    "gemma4:26b": "google",
    "hf.co/aj9o9/nvidia-nemotron-3.5-lightning-30b:Q4_K_M": "nvidia",
    MISTRAL_MODEL: "mistral",
}
#: Lower-cased model id -> family. The id is matched whole: no namespace, tag
#: or prefix is stripped.
APPROVED_OLLAMA_READERS = {k.lower(): v for k, v in _OLLAMA_READER_IDS.items()}
_OLLAMA_CANONICAL = {k.lower(): k for k in _OLLAMA_READER_IDS}


def ollama_reader() -> tuple[str, str]:
    """The ollama reader's ``(model, family)``, from ``APPROVED_OLLAMA_READERS``.

    ``MODELSPEC_OLLAMA_MODEL`` (unset: Mistral Large) must be an approved id,
    compared lower-cased; anything else is refused. The family is the table's.
    ``MODELSPEC_OLLAMA_FAMILY`` is not a setting: if it is set and differs, the
    reader is refused.
    """
    model = os.environ.get("MODELSPEC_OLLAMA_MODEL") or MISTRAL_MODEL
    key = model.lower()
    family = APPROVED_OLLAMA_READERS.get(key)
    if family is None:
        raise ExtractorError(
            f"ollama model {model!r} is not an approved reader: "
            f"{sorted(APPROVED_OLLAMA_READERS)}")
    declared = os.environ.get("MODELSPEC_OLLAMA_FAMILY")
    if declared and declared.lower() != family:
        raise ExtractorError(
            f"MODELSPEC_OLLAMA_FAMILY {declared!r} differs from the table's {family!r} "
            f"for {model!r}")
    return _OLLAMA_CANONICAL[key], family
#: Ollama's ``format: json`` constrains a reply to one JSON object, so a bare
#: array cannot be returned: Mistral then reports only the first value in a
#: region. This system turn asks for the array inside an object; ``LLM_PROMPT``
#: itself is sent unchanged.
OLLAMA_JSON_MODE = (
    'Your reply must be one JSON object of the form {"values": [...]}, where the '
    "array is exactly the JSON array the user asks for, with one element per value."
)


def _as_array(content: str) -> str:
    """A JSON-mode reply as the array ``LLM_PROMPT`` asks for.

    Ollama's ``format: json`` tends to wrap the array in an object, or to return
    one row bare. ``{"rows": [...]}`` (any single key) gives its array, one row
    gives a one-row array, ``{}`` gives ``[]``. Anything else is returned as is,
    for ``LLMExtractor`` to accept or refuse.
    """
    try:
        data = json.loads(content)
    except ValueError:
        return content
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        if not data:
            data = []
        elif len(data) == 1 and len(lists) == 1:
            data = lists[0]
        elif "quoted_sentence" in data:
            data = [data]
    return json.dumps(data, ensure_ascii=False) if isinstance(data, list) else content


class OllamaChatCompletion:
    """Call a model served by ollama's ``/api/chat`` at temperature 0, in JSON mode."""

    def __init__(self, *, url: str | None = None, model: str | None = None,
                 max_calls: int = 400, timeout: float = 900) -> None:
        self.url = url or os.environ.get("MODELSPEC_OLLAMA_URL") or OLLAMA_URL
        if model is None:
            self.model = ollama_reader()[0]
        elif model.lower() in APPROVED_OLLAMA_READERS:
            self.model = _OLLAMA_CANONICAL[model.lower()]
        else:
            raise ExtractorError(
                f"ollama model {model!r} is not an approved reader: "
                f"{sorted(APPROVED_OLLAMA_READERS)}")
        self.max_calls = max_calls
        self.timeout = timeout
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        if self.calls >= self.max_calls:
            raise LLMCallBudgetExceededError(
                f"stopped before exceeding the {self.max_calls}-call budget"
            )
        self.calls += 1
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": OLLAMA_JSON_MODE},
                         {"role": "user", "content": prompt}],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
        }
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                envelope = json.loads(response.read())
        except (OSError, ValueError) as exc:
            raise ExtractorError(f"ollama at {self.url} failed: {exc}") from exc
        try:
            content = envelope["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("content is not text")
        except (KeyError, TypeError) as exc:
            raise ExtractorError(f"ollama returned an invalid chat envelope: {exc}") from exc
        return _as_array(content)


def mistral_extractor(*, cache: LLMCache | None = None,
                      complete: Callable[[str], str] | None = None,
                      max_calls: int = 400) -> LLMExtractor:
    """The local Mistral Large reader: a third model family, for Claude-collected values."""
    model, family = ollama_reader()
    return LLMExtractor(
        complete or OllamaChatCompletion(max_calls=max_calls),
        agent="ollama",
        model=model,
        model_family=family,
        # The namespace names the request shape too: a reply cached before the
        # JSON-mode system turn read only one value per region.
        cache=cache or LLMCache(namespace=f"ollama:{model}:values-object"),
    )


def claude_licence_extractor(*, cache: LLMCache | None = None,
                             complete: Callable[[str], str] | None = None,
                             max_calls: int = 400) -> LicenceExtractor:
    """Licence reader on the same Claude CLI completion as ``claude_extractor``."""
    return LicenceExtractor(
        complete or ClaudeCLICompletion(max_calls=max_calls),
        agent="claude-cli",
        model="claude-sonnet-5",
        model_family="anthropic",
        cache=cache if cache is not None else LLMCache(namespace="licence"),
    )


def mistral_licence_extractor(*, cache: LLMCache | None = None,
                              complete: Callable[[str], str] | None = None,
                              max_calls: int = 400) -> LicenceExtractor:
    """Licence reader on the same local Mistral completion as ``mistral_extractor``."""
    model, family = ollama_reader()
    return LicenceExtractor(
        complete or OllamaChatCompletion(max_calls=max_calls),
        agent="ollama",
        model=model,
        model_family=family,
        cache=cache if cache is not None else LLMCache(
            namespace=f"ollama:{model}:licence"),
    )


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


# USPS abbreviations as the SEC writes stateOfIncorporation for a US state.
# Kentucky is "KY" here. That is not the Cayman Islands (country KY).
_USPS_STATE = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
})
_SEC_STATE = re.compile(r'"stateOfIncorporation"\s*:\s*"([A-Z]{2})"')
_SEC_DESC = re.compile(r'"stateOfIncorporationDescription"\s*:\s*"([^"]+)"')
_JURISDICTION_CUE = re.compile(
    r"incorporat|organi[sz]ed under|laws of the state of|"
    r"jurisdiction of incorporation|company limited by shares|\bamtsgericht\b",
    re.IGNORECASE,
)
_US_STATE_NAME = (
    r"delaware|california|nevada|washington|new york|texas|massachusetts|florida|"
    r"illinois|colorado|virginia|maryland|georgia|pennsylvania|new jersey|ohio|"
    r"north carolina|arizona|oregon|utah|michigan|minnesota|wisconsin|connecticut|"
    r"district of columbia"
)
_FORMED = r"(?:incorporated|registered|formed|organi[sz]ed)"
# A country counts only from a phrase that states incorporation, not a headquarters
# or a governing-law mention. "laws of the state of Delaware" alone is governing law.
# The same words followed by Law, Act, or Code name a statute.
# Order does not matter; the reading is sorted.
_INCORPORATION_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(
        r"(?i)\b(?:" + _US_STATE_NAME + r") (?:public benefit corporation|"
        r"(?:(?:non-?profit|not-for-profit|nonstock) )?corporation|"
        r"limited liability company|llc|company)\b(?! (?:law|act|code)\b)"
    ), "US"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of)(?: the)?(?: state of)? (?:" + _US_STATE_NAME + r")\b"), "US"),
    (re.compile(r"(?i)\b(?:" + _FORMED + r" )(?:in|under the laws of) the cayman islands\b"), "KY"),
    (re.compile(r"(?i)\bcayman islands (?:exempted )?company\b"), "KY"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the )?(?:people's republic of china|prc)\b"), "CN"),
    (re.compile(r"(?i)\bincorporated in (?:mainland )?china\b"), "CN"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) hong kong\b"), "HK"),
    (re.compile(r"(?i)\b(?:incorporated|registered) in england and wales\b"), "GB"),
    (re.compile(r"(?i)\borgani[sz]ed under the laws of england and wales\b"), "GB"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the )?united kingdom\b"), "GB"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the federal republic of )?germany\b"), "DE"),
    (re.compile(r"(?i)\bgesellschaft mit beschr[aä]nkter haftung\b"), "DE"),
    (re.compile(r"(?i)\bamtsgericht\b(?:\s+\S+){0,6}\s+hrb\b"), "DE"),
    # Formation next to France or Paris, a French legal form the same sentence
    # says was incorporated or registered, or the Paris RCS entry. "French" as
    # a language and "governed by French law" are not incorporation.
    (re.compile(
        r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the french republic|france)\b"
    ), "FR"),
    (re.compile(r"(?i)\b" + _FORMED + r" in paris\b"), "FR"),
    (re.compile(
        r"(?i)\ba french (?:"
        r"limited joint-stock corporation|société par actions simplifiée|société anonyme|"
        r"company|corporation|sas|sa)\b(?! (?:law|act|code)\b)"
        r"[^.]*\b(?:incorporated|registered)\b"
    ), "FR"),
    (re.compile(r"(?i)\bsociété par actions simplifiée\b"), "FR"),
    (re.compile(r"(?i)\br\.?c\.?s\.?\s+paris\b"), "FR"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the republic of )?singapore\b"), "SG"),
    # An Exhibit 21 row is a whole legal suffix, a pipe, then the state, and the
    # state ends the cell. "Zinc" is not "Inc". A pipe before a state name in
    # any other table is not incorporation.
    (re.compile(
        r"(?i)\b(?:llc|l\.l\.c\.|inc\.?|corp\.?|corporation|ltd\.?|limited|l\.p\.)\s*\|\s*(?:"
        + _US_STATE_NAME + r")\s*(?:\||$)"
    ), "US"),
    (re.compile(r"(?i)\b" + _FORMED + r" in japan\b"), "JP"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the republic of korea|south korea)\b"), "KR"),
    (re.compile(r"(?i)\b" + _FORMED + r" in ireland\b"), "IE"),
    (re.compile(r"(?i)\b" + _FORMED + r" in the republic of ireland\b"), "IE"),
    (re.compile(r"(?i)\(cayman(?: islands)?\)"), "KY"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the )?netherlands\b"), "NL"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the )?british virgin islands\b"), "VG"),
    (re.compile(r"(?i)\b" + _FORMED + r" in bermuda\b"), "BM"),
    (re.compile(r"(?i)\bincorporated in (?:the )?cayman islands\b"), "KY"),
)
# SEC submissions name the country in stateOfIncorporationDescription. A US
# filer repeats the postal code there ("DE"). A foreign filer names the country
# ("Cayman Islands"). Map only that field, not a prose mention of the same words.
_SEC_DESC_COUNTRY = {
    "cayman islands": "KY",
    "hong kong": "HK",
    "china": "CN",
    "people's republic of china": "CN",
    "singapore": "SG",
    "ireland": "IE",
    "united kingdom": "GB",
    "netherlands": "NL",
    "bermuda": "BM",
    "british virgin islands": "VG",
    "japan": "JP",
    "korea": "KR",
    "republic of korea": "KR",
    "germany": "DE",
    "taiwan": "TW",
    "israel": "IL",
    "canada": "CA",
    "australia": "AU",
    "france": "FR",
    "switzerland": "CH",
    "luxembourg": "LU",
    "united states": "US",
}
# A cited region whose whole text is the incorporation jurisdiction, as on an
# SEC cover element. A longer page that merely mentions the name does not match.
_BARE_JURISDICTION = {
    "cayman islands": "KY",
    "hong kong": "HK",
    "delaware": "US",
    "singapore": "SG",
    "ireland": "IE",
    "bermuda": "BM",
    "british virgin islands": "VG",
    "people's republic of china": "CN",
    "china": "CN",
    "japan": "JP",
    "netherlands": "NL",
    "germany": "DE",
    "united kingdom": "GB",
    "england and wales": "GB",
    "united states": "US",
    # "Georgia" alone is the country as often as the US state. A state name
    # still counts when the phrase says "Georgia corporation".
    **{name: "US" for name in _US_STATE_NAME.split("|") if name != "georgia"},
}


def jurisdiction_codes(text: str) -> frozenset[str]:
    """ISO codes a legal page or registry filing states as incorporation."""
    found: set[str] = set()
    for match in _SEC_STATE.finditer(text):
        if match.group(1) in _USPS_STATE:
            found.add("US")
    for match in _SEC_DESC.finditer(text):
        label = match.group(1).strip()
        if label in _USPS_STATE:
            found.add("US")
            continue
        code = _SEC_DESC_COUNTRY.get(label.casefold())
        if code:
            found.add(code)
    for pattern, code in _INCORPORATION_PHRASES:
        if pattern.search(text):
            found.add(code)
    bare = re.sub(r"\s+", " ", text).strip().casefold()
    code = _BARE_JURISDICTION.get(bare)
    if code:
        found.add(code)
    return frozenset(found)


class LabJurisdictionExtractor:
    """Read country of incorporation with fixed phrases (``lab-jurisdiction@1``).

    The reading's subject is the claim's published name, so a lab page verifies
    a lab fact without the model's name appearing on it. No reading means the
    page did not state incorporation. That does not confirm a null.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="lab-jurisdiction@1")

    def accepts(self, text: str) -> bool:
        if jurisdiction_codes(text):
            return True
        return _JURISDICTION_CUE.search(text) is not None

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        if claim.field != "origin.lab_jurisdiction":
            return []
        codes = jurisdiction_codes(text)
        if not codes:
            return []
        return [Reading(claim.names[0], ", ".join(sorted(codes)))]


class XaiMatrixExtractor:
    """Read only source-bound reviewed xAI matrices through exclusive dispatch."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="xai-exact-template@1")

    def __init__(self, *, templates: Sequence[XaiMatrixTemplate] = XAI_MATRIX_TEMPLATES):
        self.templates = tuple(templates)

    def accepts(self, text: str) -> bool:
        return False  # A generic text-only call lacks the required source binding.

    def extract(self, claim: Claim, text: str, *, source_url: str | None = None,
                region_id: str | None = None, copy_ref: str | None = None) -> list[Reading]:
        digest = document_sha256(text)
        matches = [template for template in self.templates
                   if template.source_url == source_url and template.region_id == region_id
                   and copy_ref == "sha256:" + template.copy_sha256
                   and template.document_sha256 == digest
                   and any(column.subject == claim.subject for column in template.columns)]
        if len(matches) != 1:
            raise TemplateDriftError("no unique approved document for this offering")
        subject, value = read_matrix(matches[0], text, subject=claim.subject, facet=claim.field,
                                     catalogue_ids=_catalogue_ids())
        return [Reading(subject, value)]


def deterministic_extractors() -> list[Extractor]:
    return [XaiMatrixExtractor(), HFConfigExtractor(), HFConfigContextExtractor(),
            HFRepoMetadataExtractor(), HFReadmeSpecExtractor(), ModelCardParamsExtractor(),
            DenseActiveEqualsTotalExtractor(),
            HFParametersExtractor(), CanonicalLicenceExtractor(), LicenceTermsExtractor(),
            StructuredDataExtractor(),
            OfferingPriceExtractor(),
            SubscriptionPageExtractor(), PerplexityFaqExtractor(),
            TableExtractor(), TransposedTableExtractor(),
            GovernanceProseExtractor(), KeyValueExtractor(), ModelPageExtractor(),
            MistralOutputModalitiesExtractor(),
            LabJurisdictionExtractor()]


# --- regions -------------------------------------------------------------------------------------


class Regions(Protocol):
    def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
        """The cited region's text in that retained copy, or ``None`` when unreachable."""


class StoredRegions:
    """Regions read from retained copies in a ``CopyStore``.

    The copy is normalised with its source's rules but with volatile text (dates,
    times) kept: a date the verifier must compare is not boilerplate here.
    """

    def __init__(self, store: CopyStore, sources: Mapping[str, Source], *,
                 cache_documents: bool = False,
                 skip_absent_copies: bool = False,
                 data_root: Path | None = None) -> None:
        self.store = store
        self.sources = sources
        self.skip_absent_copies = skip_absent_copies
        #: The data repository a derived fact's inputs are read from (MODEL-577).
        self.data_root = data_root
        self._pdf_copies: dict[str, bool] = {}
        self._documents: dict[tuple[str, RuleSet], Document] | None = \
            {} if cache_documents else None

    def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
        if self.cite_only(source_id, copy_ref):
            return None
        source = self.sources.get(source_id)
        region = next((r for r in source.cited_regions if r.id == region_id), None) \
            if source else None
        if source is None or region is None or not self.store.has(copy_ref):
            return None
        if NORMALISERS[source.normaliser].content == "pdf":
            from decision.pdf_templates import retention_approved

            if not retention_approved(str(source.url), copy_ref):
                return None
        rules = replace(NORMALISERS[source.normaliser], strip_volatile=False)
        try:
            key = (copy_ref, rules)
            doc = self._documents.get(key) if self._documents is not None else None
            if doc is None:
                doc = normalise_document(self.store.get(copy_ref), rules)
                if self._documents is not None:
                    self._documents[key] = doc
            kind = "heading" if region.locator.kind == "heading_anchor" else region.locator.kind
            return select_region(doc, Locator(kind, region.locator.value))
        except (UnsupportedContentError, ValueError):
            return None

    def miss_reason(self, source_id: str, copy_ref: str, region_id: str) -> str:
        """Why ``text`` is ``None``: ``no_copy`` or ``unreachable``.

        ``no_copy`` is returned only when this store was asked to skip a copy
        the cache does not hold. A corrupt copy, an unreadable citation, and
        an unregistered source or region stay ``unreachable``.
        """
        if not self.skip_absent_copies:
            return "unreachable"
        try:
            citation = self.store.citation(copy_ref)
        except ValueError:
            return "unreachable"
        if citation is not None:
            return "unreachable"
        source = self.sources.get(source_id)
        region = next((item for item in source.cited_regions if item.id == region_id), None) \
            if source else None
        if source is None or region is None or self.store.has(copy_ref):
            return "unreachable"
        try:
            slot = self.store.path(copy_ref)
        except ValueError:
            return "unreachable"
        # Bytes at the path that do not hash to the ref were retained and
        # cannot be read. An absent path was never stored.
        if os.path.lexists(slot):
            return "unreachable"
        return "no_copy"

    def is_pdf(self, source_id: str, copy_ref: str) -> bool:
        source = self.sources.get(source_id)
        if source is not None and NORMALISERS[source.normaliser].content == "pdf":
            return True
        if copy_ref not in self._pdf_copies:
            self._pdf_copies[copy_ref] = (
                self.store.has(copy_ref) and self.store.get(copy_ref).lstrip().startswith(b"%PDF")
            )
        return self._pdf_copies[copy_ref]

    def cite_only_status(self, source_id: str, copy_ref: str) -> bool | None:
        """Whether the source or its copy is cite-only; None when either is unreadable."""
        source = self.sources.get(source_id)
        status = False if source is None else cite_only_status(source.url)
        try:
            record = self.store.citation(copy_ref)
        except ValueError:
            return None
        # Every stored origin is validated before the record's presence can
        # grant the "cited" skip.
        if record is not None and record_origin_status(record) is None:
            return None
        return None if status is None else status or record is not None

    def cite_only(self, source_id: str, copy_ref: str) -> bool:
        """Restrictive: withhold the copy when it is cite-only or unreadable."""
        return self.cite_only_status(source_id, copy_ref) is not False

    def source_kind(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else source.kind

    def source_publisher(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else source.publisher

    def dated_prices(self, claim: Claim, source: SourceRef, region_id: str) -> list[Reading]:
        from decision.dated_prices import read_dated_prices

        text = self.text(source.source_id, source.snapshot_ref, region_id)
        registered = self.sources.get(source.source_id)
        if text is None or registered is None:
            return []
        region = next(r for r in registered.cited_regions if r.id == region_id)
        kind = "heading" if region.locator.kind == "heading_anchor" else region.locator.kind
        locator = Locator(kind, region.locator.value)
        rules = replace(NORMALISERS[registered.normaliser], strip_volatile=False)
        try:
            body = self.store.get(source.snapshot_ref)
            doc = normalise_document(body, rules)
        except (UnsupportedContentError, ValueError):
            return []
        return [Reading(row.subject, row.value, claim.unit, row.conditions) for row in
                read_dated_prices(doc, locator, names=claim.names, subject=claim.subject,
                                  facet=claim.field, url=str(registered.url), body=body)]

    def source_url(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else str(source.url)

    def page_html(self, source_id: str, copy_ref: str) -> str | None:
        """Raw retained HTML for sources whose retention policy permits it."""
        if self.cite_only(source_id, copy_ref):
            return None
        if source_id not in self.sources or not self.store.has(copy_ref):
            return None
        try:
            body = self.store.get(copy_ref)
        except (OSError, ValueError):
            return None
        if body.startswith(b"\xef\xbb\xbf"):
            body = body[3:]
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def is_whole_document(self, source_id: str, region_id: str, normaliser: str) -> bool:
        source = self.sources.get(source_id)
        return source is not None and source.normaliser == normaliser and any(
            region.id == region_id and region.locator.kind == "page" and region.locator.value == ""
            for region in source.cited_regions
        )


# --- comparison ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Diff:
    field: str
    expected: JsonValue
    found: JsonValue

    def to_dict(self) -> dict[str, JsonValue]:
        return {"field": self.field, "expected": self.expected, "found": self.found}


_TRUE = frozenset({"yes", "true", "supported", "available", "y", "✓", "✔"})
_FALSE = frozenset({
    "no", "none", "false", "not supported", "unsupported", "unavailable", "n", "✗", "✘",
})


def _show(claim: Claim) -> JsonValue:
    if isinstance(claim.value, (int, float)) and not isinstance(claim.value, bool):
        return f"{claim.value} {claim.unit}" if claim.unit else str(claim.value)
    return claim.value


def _catalogue_model_aliases() -> Mapping[str, frozenset[str]]:
    """Canonical model IDs indexed by names published on their cards."""
    return _catalogue_model_index(_CATALOGUE_ROOT.get())[0]


def _catalogue_display_names() -> Mapping[str, frozenset[str]]:
    """Canonical model IDs indexed by their cards' display names only."""
    return _catalogue_model_index(_CATALOGUE_ROOT.get())[1]


@cache
def _catalogue_model_index(
    root: Path | None = None,
) -> tuple[Mapping[str, frozenset[str]], Mapping[str, frozenset[str]]]:
    aliases: dict[str, set[str]] = {}
    display: dict[str, set[str]] = {}
    for path in ((root or REPO_ROOT) / "models").rglob("*.md"):
        model_id = display_name = None
        with path.open(encoding="utf-8", errors="replace") as card:
            for line in card:
                if line.startswith("model_id:"):
                    model_id = line.split(":", 1)[1].strip().strip("'\"")
                elif line.startswith("display_name:"):
                    display_name = line.split(":", 1)[1].strip().strip("'\"")
                elif line.strip() == "---" and model_id is not None:
                    break
        if not model_id:
            continue
        for alias in (model_id, model_id.rsplit("/", 1)[-1], display_name):
            if alias:
                aliases.setdefault(normalise_name(alias.replace("+", " plus ")), set()).add(model_id)
        if display_name:
            display.setdefault(normalise_name(display_name.replace("+", " plus ")), set()).add(model_id)
    return ({alias: frozenset(ids) for alias, ids in aliases.items()},
            {name: frozenset(ids) for name, ids in display.items()})


def _catalogue_model_matches(published: str) -> frozenset[str]:
    """The cards a published name can mean. When it matches several, a card whose
    display name is exactly that name is the one (MODEL-205: "Claude Haiku 4.5" is
    the dated card so named, not the alias card whose ID stem reads the same)."""
    raw = re.sub(r"(?i)\s+model$", "", published.strip())
    label = normalise_name(raw.replace("+", " plus "))
    matches = _catalogue_model_aliases().get(label, frozenset())
    if len(matches) > 1:
        # A literal ID ("claude-haiku-4-5") is that card; a name is the card so named.
        literal = frozenset(m for m in matches
                            if raw.casefold() in {m.casefold(), m.rsplit("/", 1)[-1].casefold()})
        named = _catalogue_display_names().get(label, frozenset()) & matches
        for narrowed in (literal, named):
            if len(narrowed) == 1:
                return narrowed
    return matches


def _covered_model_matches(published: str) -> frozenset[str]:
    """A ``models_covered`` name's cards: the public match, or, with none and a
    ``fallback_catalogue`` set, the fallback cards' match (MODEL-608)."""
    matches = _catalogue_model_matches(published)
    fallback = _FALLBACK_CATALOGUE.get()
    if not matches and fallback is not None:
        with _catalogue_root(fallback):
            matches = _catalogue_model_matches(published)
    return matches


def _catalogue_model_id(published: str) -> str | None:
    matches = _catalogue_model_matches(published)
    return next(iter(matches)) if len(matches) == 1 else None


@cache
def _catalogue_readme_repositories() -> Mapping[str, str]:
    repositories: dict[str, str] = {}
    for path in (REPO_ROOT / "models").rglob("*.md"):
        model_id = url = None
        in_sources = False
        with path.open(encoding="utf-8", errors="replace") as card:
            if next(card, "").strip() != "---":
                continue
            for line in card:
                if line.strip() == "---":
                    break
                if line.startswith("model_id:"):
                    model_id = line.split(":", 1)[1].strip().strip("'\"")
                if line and not line[0].isspace():
                    in_sources = line.strip() == "sources:"
                if in_sources and (match := re.match(r"\s+huggingface_url:\s*(.+)", line)):
                    url = match.group(1).strip().strip("'\"")
        if not model_id or not url:
            continue
        parsed = urlsplit(url)
        repo = parsed.path.strip("/").split("/")
        if parsed.hostname == "huggingface.co" and len(repo) == 2 and all(repo):
            repositories[model_id] = "/".join(repo)
    return repositories


def _registered_readme_claim(claim: Claim, source_url: str | None) -> Claim:
    """Expose a card's registered repository identity only at that exact README."""
    if not source_url or not urlsplit(source_url).path.endswith("/README.md"):
        return claim
    repo = _hf_architecture_repo(source_url)
    if repo is None:
        return claim
    registered = _catalogue_readme_repositories()
    subjects = {claim.subject} if claim.subject in registered else set()
    if not subjects:
        for name in claim.names:
            identity = normalise_name(name.replace("+", " plus "))
            matches = _catalogue_model_aliases().get(identity, frozenset())
            if len(matches) > 1:
                display = _catalogue_display_names().get(identity, frozenset())
                matches = display if len(display) == 1 else matches
            if len(matches) == 1:
                subjects.update(matches)
        subjects &= registered.keys()
        if len(subjects) != 1:
            return claim
    repository = _published_subject("/".join(repo), tuple(
        registered[subject] for subject in subjects if subject in registered))
    if repository is None:
        return claim
    names = tuple(dict.fromkeys((*claim.names, repository, repo[1])))
    return replace(claim, names=names)


def _value_diff(claim: Claim, reading: Reading) -> Diff | None:
    expected, value = _show(claim), claim.value
    if reading.value is None:
        return None if value is None else Diff("value", expected, None)
    if claim.field in {"offering.api_model_id", "offering.router_slug"}:
        return None if value == reading.value else Diff("value", expected, reading.value)
    if isinstance(value, bool):
        s = reading.value.strip().casefold()
        explicit_no_training = (
            "train" in s
            and any(phrase in s for phrase in (
                "do not use", "does not use", "will not use", "won't use", "not used",
                "never use",
            ))
        )
        explicit_available = (
            (
                "zero data retention" in s
                and not any(x in s for x in ("not available", "unavailable"))
            )
            or ("baa" in s and any(x in s for x in ("available", "eligible")))
        )
        found = (True if s in _TRUE or explicit_available
                 else False if s in _FALSE or explicit_no_training else None)
        return None if found is value else Diff("value", expected, reading.value)
    if isinstance(value, (int, float)):
        if value == 0 and claim.unit == "days" and normalise_name(reading.value) in {
            "none", "no retention", "zero data retention",
        }:
            return None
        q = parse_quantity(reading.value, reading.unit)
        if q is None:
            return Diff("value", expected, reading.value)
        if claim.field in {"offering.subscription.price", "offering.subscription.price_cny"} \
                or (claim.field.startswith("offering.price.")
                    and unit_id(q.unit) == unit_id(claim.unit)):
            # A list price is exact: $19.99 is not $20, and $0.25 is not 0.2
            # (MODEL-235; a rounding tolerance would hide a price change).
            return None if Decimal(str(q.number)) == Decimal(str(value)) \
                else Diff("value", expected, q.show())
        if numbers_agree(value, claim.unit, q):
            return None
        unit_differs = claim.unit is not None and claim.unit != q.unit
        return Diff("unit" if unit_differs else "value", expected, q.show())
    if isinstance(value, list):
        if not value and normalise_name(reading.value) in _FALSE:
            return None
        published_items = {
            s.strip() for s in re.split(r",|;|\band\b", reading.value) if s.strip()
        }
        found_items = {item.casefold() for item in published_items}
        claimed_items = {str(v).strip().casefold() for v in value}
        if claimed_items and all("/" in item for item in claimed_items) \
                and claim.field != "offering.subscription.families_covered":
            # models_covered holds catalogue IDs, so a published model the
            # catalogue lacks cannot be claimed there; it is dropped. Anywhere
            # else, and for an ambiguous label, the name is kept and must match.
            found_items = set()
            for item in published_items:
                matches = (_covered_model_matches(item)
                           if claim.field == "offering.subscription.models_covered"
                           else _catalogue_model_matches(item))
                if len(matches) == 1:
                    found_items.add(next(iter(matches)).casefold())
                elif matches or claim.field != "offering.subscription.models_covered":
                    found_items.add(normalise_name(re.sub(r"(?i)\s+model$", "", item)))
        return None if found_items == claimed_items else Diff("value", expected, reading.value)
    expected_name = normalise_name(str(value))
    found_name = normalise_name(reading.value)
    if expected_name == "not offered" and found_name in {
        "n a", "na", "not available", "not supported",
    }:
        return None
    if expected_name == found_name:
        return None
    if expected_name == "type 2" and (
        "type 2" in found_name or "type ii" in found_name
    ):
        return None
    return Diff("value", expected, reading.value)


def _diffs(claim: Claim, reading: Reading) -> list[Diff]:
    diffs = [d for d in [_value_diff(claim, reading)] if d is not None]
    name_effort = split_model_cell(reading.subject)[1] if reading.subject else None
    for key in CONDITION_KEYS:
        claimed = _condition(key, claim.conditions.get(key))
        found = _condition(key, reading.conditions.get(key))
        if key == "effort" and found is None:
            found = name_effort
        # High in "(High, 32K, date)" stays in the identity. A claim that names
        # no effort is not contradicted by that token. A claim that names one
        # still has to match it. "(High)" alone is stripped, so this does not apply.
        if (
            key == "effort"
            and claimed is None
            and found is not None
            and _condition(key, reading.conditions.get(key)) is None
            and reading.subject
            and _compound_effort_stays_in_identity(reading.subject)
        ):
            continue
        if key == "date" and claimed is None:
            continue  # a date the claim does not carry is not checked
        if key == "harness" and claimed == UNREGISTERED and found is not None \
                and default_registry().resolve_harness(found) == UNREGISTERED:
            continue  # the registry reports a named, unregistered harness as `unregistered`
        if claimed != found:
            diffs.append(Diff(key, claim.conditions.get(key), found))
    return diffs


def _reading_subject_matches(subject: str, names: Sequence[str], *, field: str | None = None) -> bool:
    if field in {"offering.price.batch_input", "offering.price.batch_output"} \
            and _batch_subject(subject, names):
        return True
    # Effort is a separate condition. Other qualifiers and '+' remain identity.
    identity = split_model_cell(subject.replace("+", " plus "))[0]
    # Two names that each carry a compound parenthesis are compared by their ordered
    # name and qualifier multiset below, never flattened: "Max (High, 32K, d)" and
    # "(Max, High, 32K, d)" flatten to one string and are different names. A slug has no
    # parenthesis, so a display name still matches its slug by the flat identity.
    flat = [name for name in names
            if not (_compound_qualifier(subject) is not None
                    and _compound_qualifier(name) is not None)]
    aliases = tuple(split_model_cell(name.replace("+", " plus "))[0] for name in flat)
    if _published_subject(identity, aliases) is not None:
        return True
    # The name outside a compound parenthesis is ordered. The qualifier is a
    # multiset. A subset, a reordered version, or a collapsed repeat does not match.
    if _compound_qualifier(subject) is None:
        return False
    subject_key = _compound_identity(subject)
    if subject_key is None:
        return False
    return any(_compound_identity(name) == subject_key for name in names)


def _colliding_compound_identities(
    readings: Sequence[Reading], names: Sequence[str],
) -> set[tuple[tuple[str, ...], tuple[str, ...]]]:
    """Compound rows that share one identity with each other and a claim name.

    The identity is the ordered name plus the qualifier multiset, the same
    comparison as ``_reading_subject_matches``. Two rows with that identity
    are not one row. The caller refuses the claim.
    """
    claim_keys = {key for name in names if (key := _compound_identity(name)) is not None}
    counts: dict[tuple[tuple[str, ...], tuple[str, ...]], int] = {}
    for reading in readings:
        subject = reading.subject or ""
        if _compound_qualifier(subject) is None:
            continue
        key = _compound_identity(subject)
        if key is None or key not in claim_keys:
            continue
        counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count > 1}


def compare(claim: Claim, readings: Sequence[Reading]) -> list[Diff]:
    """The diffs between a claim and what a region says; empty when it agrees."""
    if not readings:
        return [Diff("value", _show(claim), None)]
    own = [r for r in readings if r.subject
           and _reading_subject_matches(r.subject, claim.names, field=claim.field)]
    others = [r for r in readings if r not in own and r.subject]
    sibling = next((r for r in others if not _diffs(claim, r)), None)
    expected_name = claim.names[0]
    if not own:
        return [Diff("model", expected_name, sibling.subject if sibling else None)]
    candidates = [_diffs(claim, r) for r in own]
    if any(not c for c in candidates):
        return []
    best = min(candidates, key=lambda c: (any(d.field in ("value", "unit") for d in c), len(c)))
    if sibling and any(d.field in ("value", "unit") for d in best):
        best = [*best, Diff("model", expected_name, sibling.subject)]
    return best


# --- verification --------------------------------------------------------------------------------

#: The verifier recorded for an unreachable outcome: no extractor ran, a lookup did.
REGION_LOOKUP = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                                  method="region-lookup@1")


@dataclass(frozen=True)
class Result:
    target: TargetRef
    outcome: Outcome
    verification: Verification | None = None
    diffs: tuple[Diff, ...] = ()
    #: Why a claim was skipped, or which region was unreachable.
    reason: str | None = None


def _no_copy_reason(regions: Regions, source_id: str, copy_ref: str, region_id: str) -> str | None:
    """The skip reason when an opted-in cache holds no copy of this region.

    A regions object that cannot say so (a test double with only ``text``)
    keeps the unreachable outcome.
    """
    classify = getattr(regions, "miss_reason", None)
    if not callable(classify) or classify(source_id, copy_ref, region_id) != "no_copy":
        return None
    return f"no retained copy in this cache: {source_id}#{region_id}"


def _verification(claim: Claim, actor: VerificationActor, outcome: str, today: date,
                  diffs: Sequence[Diff] = ()) -> Verification:
    """Raises ``ValidationError`` when ``actor`` is not independent of the collector."""
    return Verification(
        target=VerificationTarget(
            kind=claim.target.kind,
            id=claim.target.id,
            value_hash=verification_value_hash(
                claim_verification_value(claim),
                unordered=claim.target.kind == "fact"
                and unordered_facet(_facet_or_none(claim.field)),
            ),
        ),
        collector=claim.collector,
        verifier=actor,
        method=actor.method,
        outcome=outcome,
        date=today,
        diff=json.dumps([d.to_dict() for d in diffs], ensure_ascii=False) if diffs else None,
    )


def _independent(claim: Claim, actor: VerificationActor, today: date) -> bool:
    """A second key: another agent or family (parse rule), and another family unless
    deterministic (``Verification.independent``)."""
    try:
        return _verification(claim, actor, "verified", today).independent
    except ValidationError:
        return False


def _number_agrees(expected: int | float, found: object, unit: str | None = None) -> bool:
    quantity = parse_quantity(str(found), unit)
    return quantity is not None and numbers_agree(expected, unit, quantity)


#: How an evidence claim's skip says that the stored copy was read and no row was its own.
#: Each reason starts with one of these; the refresh files them under one skip class.
UNOWNED_REASONS = (
    "no reader accepts the stored copy",
    "no independent reader for the stored copy",
    "no row matched this model's names",
    "the reader found no rows in the stored copy",
)


def _verify_evidence_reading(
    claim: Claim,
    regions: Regions,
    extractors: Sequence[Extractor],
    *,
    today: date,
) -> Result:
    """Verify a score and its decision-affecting metadata across cited regions."""
    expected = claim.value
    assert isinstance(expected, dict)
    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
    benchmark_names = (claim.field, claim.label or "")
    confirmed: set[str] = set()
    found_flags: set[str] = set()
    actor: VerificationActor | None = None
    reachable = False
    reasons: list[str] = []
    no_copy: list[str] = []
    #: Why a region read but unowned says nothing else: used only when no other reason is.
    silent: list[str] = []
    diffs: list[Diff] = []

    for source in claim.sources:
        for region_id in source.cited_regions:
            where = f"{source.source_id}#{region_id}"
            text = regions.text(source.source_id, source.snapshot_ref, region_id)
            if text is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    reasons.append(f"unreachable:{where}")
                continue
            reachable = True
            accepting = [item for item in ordered if item.accepts(text)]
            readers_here = [item for item in accepting if _independent(claim, item.actor, today)]
            if not accepting:
                silent.append(f"no reader accepts the stored copy: {where}")
            elif not readers_here:
                silent.append(f"no independent reader for the stored copy: {where}")
            for extractor in readers_here:
                try:
                    readings = extractor.extract(claim, text)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if _colliding_compound_identities(readings, claim.names):
                    actor = actor or extractor.actor
                    diffs.append(Diff("model", claim.names[0], None))
                    continue
                matched_here = False
                for reading in readings:
                    if not isinstance(reading.value, dict) or not reading.subject:
                        continue
                    own = _reading_subject_matches(reading.subject, claim.names)
                    benchmark = _published_subject(reading.subject, benchmark_names) is not None
                    if not own and not benchmark:
                        continue
                    matched_here = True
                    actor = actor or extractor.actor
                    found = reading.value
                    if own and "score" in found:
                        scalar_claim = replace(claim, value=expected["score"])
                        scalar_reading = replace(reading, value=found["score"])
                        score_diffs = _diffs(scalar_claim, scalar_reading)
                        if score_diffs:
                            diffs.extend(score_diffs)
                        else:
                            confirmed.add("score")
                    if own and expected.get("interval") is not None and "interval" in found:
                        wanted = expected["interval"]
                        actual = found["interval"]
                        if (
                            isinstance(wanted, list)
                            and isinstance(actual, list)
                            and len(wanted) == len(actual) == 2
                            and all(
                                _number_agrees(want, got, claim.unit)
                                for want, got in zip(wanted, actual, strict=True)
                            )
                        ):
                            confirmed.add("interval")
                        else:
                            diffs.append(Diff("interval", wanted, actual))
                    if own and expected.get("n") is not None and "n" in found:
                        if _number_agrees(expected["n"], found["n"]):
                            confirmed.add("n")
                        else:
                            diffs.append(Diff("n", expected["n"], found["n"]))
                    found_flags.update(str(flag) for flag in found.get("quality_flags", []))
                if not matched_here:
                    silent.append(
                        f"no row matched this model's names ({len(readings)} rows read): "
                        f"{where}" if readings else
                        f"the reader found no rows in the stored copy: {where}")

    expected_flags = set(expected.get("quality_flags") or [])
    if found_flags == expected_flags:
        confirmed.add("quality_flags")
    elif found_flags or expected_flags:
        diffs.append(Diff("quality_flags", sorted(expected_flags), sorted(found_flags)))
    required = {"score", "quality_flags"}
    required.update(key for key in ("interval", "n") if expected.get(key) is not None)
    if required <= confirmed and actor is not None:
        return Result(claim.target, "verified", _verification(claim, actor, "verified", today))
    for key in sorted(required - confirmed):
        if not any(diff.field == key for diff in diffs):
            diffs.append(Diff(key, expected.get(key), None))
    if actor is not None:
        return Result(
            claim.target,
            "mismatch",
            _verification(claim, actor, "mismatch", today, diffs),
            tuple(diffs),
        )
    if not reachable and no_copy and not reasons:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    if not reachable:
        return Result(
            claim.target,
            "unreachable",
            _verification(claim, REGION_LOOKUP, "unreachable", today),
            reason="; ".join(reasons),
        )
    return Result(claim.target, "skipped",
                  reason="; ".join([*reasons, *no_copy]) or "; ".join(silent))


def _verify_jurisdiction_set(claim: Claim, regions: Regions, extractors: Sequence[Extractor], *,
                            today: date) -> Result:
    """A lab-jurisdiction set is the union of its cited regions, not any one of them.

    Every cited region has to be reachable and contribute a non-empty set of
    codes. ``lab-jurisdiction@1`` reads the region when it returns a reading.
    An earlier extractor that accepts the page for another facet and returns
    nothing does not decide the claim. Each region's codes are a subset of the
    claim. The union equals the claim. One region that states only part of the
    set does not verify it, and a region that adds a code the claim does not
    name is a mismatch.
    """
    claimed = {str(code).strip().upper() for code in claim.value}
    union: set[str] = set()
    actor: VerificationActor | None = None
    reasons: list[str] = []
    diffs: list[Diff] = []
    unreachable = False
    no_copy: list[str] = []
    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        for region_id in source.cited_regions:
            where = f"{source.source_id}#{region_id}"
            text = regions.text(source.source_id, source.snapshot_ref, region_id)
            if text is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    unreachable = True
                    reasons.append(f"unreachable:{where}")
                continue
            accepting = _readers_for(ordered, claim, text, kind)
            independent = [item for item in accepting if _independent(claim, item.actor, today)]
            prefer = [item for item in independent if item.actor.method == "lab-jurisdiction@1"]
            readers = prefer + [item for item in independent if item not in prefer]
            extractor = None
            for item in readers:
                try:
                    got = item.extract(claim, text)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if got:
                    extractor = item
                    break
            if extractor is None:
                reasons.append("no_independent_extractor" if accepting else f"no_extractor:{where}")
                diffs.append(Diff("value", sorted(claimed), None))
                continue
            actor = extractor.actor
            codes = jurisdiction_codes(text)
            if not codes:
                reasons.append(f"no_codes:{where}")
                diffs.append(Diff("value", sorted(claimed), None))
                continue
            if not codes <= claimed:
                diffs.append(Diff("value", sorted(claimed), ", ".join(sorted(codes))))
                continue
            union |= set(codes)
    if unreachable:
        if not _independent(claim, REGION_LOOKUP, today):
            return Result(claim.target, "skipped", reason="no_independent_extractor")
        return Result(claim.target, "unreachable",
                      _verification(claim, REGION_LOOKUP, "unreachable", today),
                      reason="; ".join(reasons))
    if no_copy:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    if union == claimed and not diffs and actor is not None:
        return Result(claim.target, "verified",
                      _verification(claim, actor, "verified", today))
    if actor is not None or diffs:
        if union != claimed and not any(d.field == "value" and d.found is not None for d in diffs):
            diffs.append(Diff("value", sorted(claimed), ", ".join(sorted(union)) or None))
        who = actor or REGION_LOOKUP
        return Result(claim.target, "mismatch",
                      _verification(claim, who, "mismatch", today, diffs), tuple(diffs))
    return Result(claim.target, "skipped", reason="; ".join(reasons))


def _source_kind(regions: Regions, source_id: str) -> tuple[bool, str | None]:
    """``(tracked, kind)``. Untracked regions predate source kinds."""
    method = getattr(regions, "source_kind", None)
    if not callable(method):
        return False, None
    return True, method(source_id)


def _publisher(regions: Regions, source_id: str) -> str | None:
    """The source's recorded ``publisher``; ``None`` when unknown or untracked."""
    method = getattr(regions, "source_publisher", None)
    return method(source_id) if callable(method) else None


def _provider_of_lab(provider_id: str, lab: str) -> bool:
    try:
        return default_registry().provider(provider_id).lab == lab
    except KeyError:
        return False


def _provider_has_no_trust_centre(provider_id: str) -> bool:
    try:
        return default_registry().provider(provider_id).trust_centre == "none"
    except KeyError:
        return False


def _kind_admitted(claim: Claim, facet, kind: str | None, publisher: str | None) -> bool:
    """Whether a source of ``kind`` and ``publisher`` may back ``claim`` (MODEL-530).

    Every place that checks a source kind against a facet calls this. A kind the facet
    admits passes. Otherwise a lab's own page passes either way: (a) a facet that admits
    ``lab_documentation`` takes a ``provider_documentation`` source whose publisher is
    the model's lab; (b) a facet that admits ``provider_documentation`` takes a
    ``lab_documentation`` source whose publisher is the offering's provider, when that
    provider is the own API of the same lab. A reseller, an unknown publisher, or an
    unknown kind never passes by this route.

    One more route: an ``offering.attestation.*`` fact that is ``not_disclosed`` passes on a
    ``provider_terms`` source whose publisher is the offering's provider, when the
    registry records that provider with ``trust_centre: none``. A value claim never does.
    """
    permitted = facet.permitted_source_kinds
    if kind in permitted:
        return True
    if kind is None or not publisher:
        return False
    parts = claim.subject.split("/")
    if (kind == "provider_terms" and claim.value is None and is_state(claim.state, "not_disclosed")
            and claim.field.startswith("offering.attestation.")
            and getattr(facet, "subject", None) == "offering" and len(parts) >= 4):
        # An attestation absence may rest on the provider's own terms only when that
        # provider has no trust or compliance page at all (registry `trust_centre: none`).
        return publisher == parts[0] and _provider_has_no_trust_centre(parts[0])
    if getattr(facet, "subject", None) == "offering" and len(parts) >= 4:
        provider, lab = parts[0], parts[1]
    elif getattr(facet, "subject", None) == "model" and len(parts) == 2:
        provider, lab = None, parts[0]
    else:
        return False
    if kind == "provider_documentation" and "lab_documentation" in permitted:
        return publisher == lab
    if kind == "lab_documentation" and "provider_documentation" in permitted:
        return provider is not None and publisher == provider \
            and _provider_of_lab(provider, lab)
    return False


def _facet_or_none(field: str):
    try:
        return default_registry().facet(field)
    except KeyError:
        return None


def _binding_page(claim: Claim, regions: Regions, kind: str | None,
                  source_id: str) -> bool:
    """A licence region whose kind the facet does not permit, beside a permitted one.

    The region can name the licence. It is not a reading, and it gives no
    outcome. A ``source_kind`` mismatch is only for a claim that cites no
    permitted kind at all.
    """
    if claim.value is not None or not claim.field.startswith("licence."):
        return False
    facet = _facet_or_none(claim.field)
    if facet is None:
        return False
    if _kind_admitted(claim, facet, kind, _publisher(regions, source_id)):
        return False
    for source in claim.sources:
        if not source.cited_regions:
            continue
        _, cited = _source_kind(regions, source.source_id)
        if _kind_admitted(claim, facet, cited, _publisher(regions, source.source_id)):
            return True
    return False


def _absence_block(claim: Claim, regions: Regions, source_id: str) -> list[Diff] | None:
    """Mismatch when an absence is cited to a source kind the facet does not permit.

    A source whose kind is unknown still supports a non-licence absence, so
    registries written before ``kind`` keep verifying. A ``licence.*`` absence
    needs an explicit permitted kind: a README that never states the term is
    not evidence that the licence is silent.
    """
    if claim.value is not None:
        return None
    facet = _facet_or_none(claim.field)
    if facet is None:
        return None
    permitted = list(facet.permitted_source_kinds)
    tracked, kind = _source_kind(regions, source_id)
    if _kind_admitted(claim, facet, kind, _publisher(regions, source_id)):
        return None
    if not claim.field.startswith("licence.") and (not tracked or kind is None):
        return None
    return [Diff("source_kind", permitted, kind if kind is not None else "unknown")]


def _readers_for(extractors: Sequence[Extractor], claim: Claim, text: str,
                 kind: str | None, *, source_url: str | None = None) -> list[Extractor]:
    """Who may read this region.

    A ``licence.*`` claim is read only from a source kind in that facet's
    ``permitted_source_kinds``. ``CanonicalLicenceExtractor`` takes a
    ``licence_text`` region whose text is the canonical MIT licence or the
    Apache License 2.0 terms, and the licence reader is not asked about that
    text. ``LicenceTermsExtractor`` reads registered operative sentences before
    ``LicenceExtractor`` on other permitted regions. Any other
    cited region is a binding page. It is not a reading, for a known value or
    an absence. Deterministic extractors still read a ``licence_text`` source
    for every other claim, including ``model.weights_openness`` and ``origin.*``.
    """
    if dated_price_claim(claim):
        return []  # Dated claims use StoredRegions.dated_prices exclusively.
    if claim.field.startswith("licence."):
        facet = _facet_or_none(claim.field)
        if facet is None or not _kind_admitted(claim, facet, kind, None):
            return []
        if kind == "licence_text":
            canonical = [
                extractor for extractor in extractors
                if isinstance(extractor, CanonicalLicenceExtractor) and extractor.accepts(text)
            ]
            if canonical:
                return canonical
        return [extractor for extractor in extractors if isinstance(extractor, LicenceExtractor)
                or isinstance(extractor, LicenceTermsExtractor)
                and len(extractor.values(claim.field, text, licence_url=source_url)) == 1]
    faq = [
        extractor for extractor in extractors
        if isinstance(extractor, PerplexityFaqExtractor) and extractor.bound_to(claim, source_url)
    ]
    if faq:
        return faq
    specialized = [extractor for extractor in extractors if (
        isinstance(extractor, MistralOutputModalitiesExtractor)
        and extractor.bound_to(claim, kind, source_url)
    ) and extractor.accepts(text)]
    if specialized:
        return specialized
    # The Hugging Face structured readers (MODEL-558) read only the URL they are bound to. A
    # config or API JSON is theirs alone; a README is read by them beside the other readers.
    structured = [extractor for extractor in extractors
                  if isinstance(extractor, HF_STRUCTURED_READERS)
                  and extractor.bound_to(claim, source_url) and extractor.accepts(text)]
    if structured and not _hf_readme_url(source_url):
        return structured
    chosen = list(structured)
    for extractor in extractors:
        if isinstance(extractor, (
            LicenceExtractor, CanonicalLicenceExtractor, LicenceTermsExtractor, HFConfigExtractor,
            HFParametersExtractor, ModelCardParamsExtractor, DenseActiveEqualsTotalExtractor,
            MistralOutputModalitiesExtractor, PerplexityFaqExtractor, XaiMatrixExtractor,
            *HF_STRUCTURED_READERS,
        )):
            continue
        accepts = extractor.accepts
        if isinstance(extractor, SubscriptionPageExtractor) \
                and claim.field != "offering.subscription.availability":
            accepts = extractor._accepts_layout
        if accepts(text):
            chosen.append(extractor)
    return chosen


def _binding_pages(claim: Claim, regions: Regions, source_id: str,
                   region_id: str) -> tuple[list[str], list[str | None]]:
    """Text and source URL of the claim's other cited regions."""
    pages: list[str] = []
    urls: list[str | None] = []
    url_of = getattr(regions, "source_url", None)
    for source in claim.sources:
        for cited in source.cited_regions:
            if source.source_id == source_id and cited == region_id:
                continue
            text = regions.text(source.source_id, source.snapshot_ref, cited)
            if text:
                pages.append(text)
                urls.append(url_of(source.source_id) if callable(url_of) else None)
    return pages, urls


def _verify_architecture_fact(
    claim: Claim, regions: Regions, extractors: Sequence[Extractor], today: date
) -> Result:
    """Hardware readings use only scoped HF copies and deterministic readers.

    Config facets and totals have no absence rule. Active-parameter absence
    needs a cited non-dense config, census and README without active/effective
    wording, and no dense equality reading. Failed fetches are listed
    in checked_sources by the collector, never cited as readings.
    """
    readers = [
        e
        for e in extractors
        if isinstance(
            e,
            (
                HFConfigExtractor,
                HFParametersExtractor,
                ModelCardParamsExtractor,
                DenseActiveEqualsTotalExtractor,
            ),
        )
        and claim.field in e.fields
        and _independent(claim, e.actor, today)
    ]
    if not readers:
        return Result(claim.target, "skipped", reason="no_independent_extractor")
    url_of = getattr(regions, "source_url", None)
    pages = []
    facet = default_registry().facet(claim.field)
    permitted = set(facet.permitted_source_kinds)
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        if kind is not None and not _kind_admitted(
                claim, facet, kind, _publisher(regions, source.source_id)):
            diffs = [Diff("source_kind", sorted(permitted), kind)]
            return Result(
                claim.target,
                "mismatch",
                _verification(claim, REGION_LOOKUP, "mismatch", today, diffs),
                tuple(diffs),
            )
        url = url_of(source.source_id) if callable(url_of) else None
        for region in source.cited_regions:
            text = regions.text(source.source_id, source.snapshot_ref, region)
            if text is None:
                absent = _no_copy_reason(regions, source.source_id, source.snapshot_ref, region)
                if absent:
                    return Result(claim.target, "skipped", reason=absent)
                return Result(
                    claim.target,
                    "unreachable",
                    _verification(claim, REGION_LOOKUP, "unreachable", today),
                )
            if _hf_bound_subject(claim, text, url) is None:
                return Result(claim.target, "skipped", reason="unbound_hf_copy")
            pages.append((text, url))
    retained_config = any(
        url.endswith("/config.json") and _hf_config(text) is not None for text, url in pages
    )
    retained_readme = any(
        url.endswith("/README.md") and _hf_json(text) is None for text, url in pages
    )
    if claim.value is None and claim.field in HFConfigExtractor.fields and not retained_config:
        return Result(claim.target, "skipped", reason="retained_config_required")
    mismatch = None
    confirmed = None
    own_values = set()
    for text, url in pages:
        for reader in readers:
            if not reader.accepts(text):
                continue
            readings = reader.extract(claim, text, page_url=url, bindings=pages)
            if not readings:
                continue
            own_values.update(reading.value for reading in readings)
            diffs = compare(
                claim,
                [
                    replace(reading, value=str(reading.value))
                    if type(reading.value) in (int, float)
                    else reading
                    for reading in readings
                ],
            )
            if not diffs:
                confirmed = confirmed or reader.actor
                continue
            mismatch = mismatch or (reader.actor, diffs)
    if mismatch:
        actor, diffs = mismatch
        return Result(
            claim.target,
            "mismatch",
            _verification(claim, actor, "mismatch", today, diffs),
            tuple(diffs),
        )
    if len(own_values) > 1:
        return Result(claim.target, "skipped", reason="ambiguous_hf_reading")
    if confirmed is not None:
        return Result(claim.target, "verified", _verification(claim, confirmed, "verified", today))
    if claim.value is None and claim.field == "model.parameters_active":
        if not retained_readme:
            return Result(claim.target, "skipped", reason="retained_readme_required")
        if any(active_parameter_wording(text) for text, url in pages if url.endswith("/README.md")):
            return Result(claim.target, "skipped", reason="active_wording_unparsed")
        if not any(
            "/api/models/" in url and _hf_parameters(text) is not None
            for text, url in pages
        ):
            return Result(claim.target, "skipped", reason="retained_census_required")
        if not retained_config:
            return Result(claim.target, "skipped", reason="retained_config_required")
        if not any(
            url.endswith("/config.json")
            and (config := _hf_config(text)) is not None
            and hf_config_architecture(config) in {
                ArchitectureType.MOE.value,
                ArchitectureType.HYBRID_SSM_TRANSFORMER.value,
                ArchitectureType.SSM.value,
            }
            for text, url in pages
        ):
            return Result(claim.target, "skipped", reason="non_dense_config_required")
        actor = VerificationActor(
            agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="hf-architecture-absence@1"
        )
        return Result(claim.target, "verified", _verification(claim, actor, "verified", today))
    return Result(claim.target, "skipped", reason="no_hf_reading")


def _verify_dated_price(claim: Claim, regions: Regions, *, today: date) -> Result:
    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="dated-offering-price-table@1")
    if not claim.field.startswith("offering.price.") or not _independent(claim, actor, today):
        return Result(claim.target, "skipped", reason="no_independent_dated_price_reader")
    reader = getattr(regions, "dated_prices", None)
    reachable = False
    unreadable = False
    no_copy: list[str] = []
    diffs = []
    for source in claim.sources:
        for region_id in source.cited_regions:
            if regions.text(source.source_id, source.snapshot_ref, region_id) is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    unreadable = True
                continue
            reachable = True
            readings = reader(claim, source, region_id) if callable(reader) else []
            matching = [r for r in readings if all(
                r.conditions.get(key) == claim.conditions.get(key)
                for key in ("effective_from", "effective_until"))]
            if len(matching) == 1:
                differences = compare(claim, matching)
                if not differences:
                    return Result(claim.target, "verified",
                                  _verification(claim, actor, "verified", today))
                diffs.extend(differences)
            else:
                diffs.append(Diff("dated_price_row", dict(claim.conditions),
                                  [dict(row.conditions) for row in readings]))
    if not reachable and (unreadable or not no_copy):
        return Result(claim.target, "unreachable",
                      _verification(claim, actor, "unreachable", today),
                      reason="cited dated price region is unreachable")
    if not reachable:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    return Result(claim.target, "mismatch",
                  _verification(claim, actor, "mismatch", today, diffs), tuple(diffs))


def _xai_matrix_claim(subject: str, field: str) -> bool:
    prefix = "offering.subscription."
    return (
        subject in {f"xai/subscription/{plan}" for plan in (
            "free", "plus", "premium", "super", "ultra", "teams", "enterprise",
        )}
        and field in {prefix + suffix for suffix in (
            "price", "billing_period", "models_covered", "programmatic_or_agent_use",
            "usage_allowance", "coverage_quote",
        )}
    ) or (
        subject in {"xai/subscription/supergrok-lite", "xai/subscription/supergrok-heavy"}
        and field in {prefix + suffix for suffix in (
            "models_covered", "programmatic_or_agent_use", "usage_allowance", "coverage_quote",
        )}
    ) or (subject == "xai/subscription/business" and field in {
        prefix + "models_covered", prefix + "coverage_quote",
    })


def _verify_xai_matrix(claim: Claim, regions: Regions, extractors: Sequence[Extractor],
                       today: date) -> Result:
    actor = XaiMatrixExtractor.actor
    if not _independent(claim, actor, today):
        return Result(claim.target, "skipped", reason="no_independent_extractor")

    def drift(detail: str) -> Result:
        reason = str(TemplateDriftError(detail))
        diffs = (Diff("template", "reviewed xAI matrix", reason),)
        return Result(claim.target, "mismatch",
                      _verification(claim, actor, "mismatch", today, diffs), diffs, reason)

    if claim.target.kind != "fact" or claim.target.id != f"{claim.subject}#{claim.field}" \
            or not _xai_matrix_claim(claim.subject, claim.field):
        return drift("canonical fact and offering differ")
    readers = [reader for reader in extractors if isinstance(reader, XaiMatrixExtractor)]
    if len(readers) != 1:
        return drift("exact reader is unavailable or ambiguous")
    source_url = "https://x.ai/grok/business" if claim.subject == "xai/subscription/business" \
        else "https://x.ai/pricing"
    url_of = getattr(regions, "source_url", None)
    whole_document = getattr(regions, "is_whole_document", None)
    readings = []
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        if not callable(url_of) or url_of(source.source_id) != source_url \
                or kind != "provider_documentation" or source.cited_regions != ["page"] \
                or not callable(whole_document) \
                or not whole_document(source.source_id, "page", "text-default"):
            return drift("source URL, kind or whole-page citation differs")
        text = regions.text(source.source_id, source.snapshot_ref, "page")
        if text is None:
            absent = _no_copy_reason(regions, source.source_id, source.snapshot_ref, "page")
            if absent:
                return Result(claim.target, "skipped", reason=absent)
            return Result(claim.target, "unreachable",
                          _verification(claim, actor, "unreachable", today),
                          reason=f"unreachable:{source.source_id}#page")
        try:
            readings.extend(readers[0].extract(
                claim, text, source_url=source_url, region_id="page", copy_ref=source.snapshot_ref,
            ))
        except TemplateDriftError as exc:
            reason = str(exc)
            diffs = (Diff("template", "reviewed xAI matrix", reason),)
            return Result(claim.target, "mismatch",
                          _verification(claim, actor, "mismatch", today, diffs), diffs, reason)
    # This reader binds the canonical offering ID directly, without alias matching.
    if not readings or any(reading.subject != claim.subject for reading in readings):
        return drift("reading does not bind the canonical offering")
    diffs = tuple(diff for reading in readings for diff in _diffs(claim, reading))
    outcome = "mismatch" if diffs else "verified"
    return Result(claim.target, outcome, _verification(claim, actor, outcome, today, diffs), diffs)


def _verify_derived(claim: Claim, regions: Regions, today: date) -> Result:
    """Recompute a derived hardware-fit fact from in-repo data (MODEL-577).

    No page is read and no reader runs. Anything ``derived_recompute.recompute``
    refuses is skipped, never verified: a recompute is not a page reading.
    """
    if claim.target.kind != "fact" or claim.target.id != f"{claim.subject}#{claim.field}":
        return Result(claim.target, "skipped", reason="derived recompute refused: the target "
                      "is not this subject's fact for this facet")
    kind_of = getattr(regions, "source_kind", None)
    try:
        expected = recompute(
            getattr(regions, "data_root", None),
            subject=claim.subject,
            facet=claim.field,
            sources=[(source.source_id, source.snapshot_ref) for source in claim.sources],
            source_kind=kind_of if callable(kind_of) else (lambda _source_id: None),
        )
    except RecomputeRefusedError as exc:
        return Result(claim.target, "skipped", reason=f"derived recompute refused: {exc}")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, OverflowError,
            yaml.YAMLError):
        # Malformed in-repo data is skipped, never verified, and never stops the run.
        return Result(claim.target, "skipped",
                      reason="derived recompute refused: malformed in-repo input")
    value = claim.value
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        diffs: tuple[Diff, ...] = (Diff("value", value, list(expected)),)
    elif tuple(sorted(value)) != expected or len(set(value)) != len(value):
        diffs = (Diff("value", sorted(value), list(expected)),)
    else:
        diffs = ()
    outcome = "mismatch" if diffs else "verified"
    try:
        verification = _verification(claim, RECOMPUTE, outcome, today, diffs)
    except ValidationError:
        return Result(claim.target, "skipped", reason="derived recompute is not independent")
    return Result(claim.target, outcome, verification, diffs)


def verify(claim: Claim, regions: Regions, extractors: Sequence[Extractor], *,
           today: date) -> Result:
    """Re-read ``claim`` from each cited region of its sources and compare.

    Deterministic extractors are tried before the rest, whatever the order given;
    the first that accepts a region and is independent of the collector reads it.
    A ``licence.*`` claim is read from a source kind in that facet's
    ``permitted_source_kinds``. ``CanonicalLicenceExtractor`` reads a
    ``licence_text`` region when the text is the canonical MIT licence or the
    Apache License 2.0 terms, and ``LicenceExtractor`` is not asked about that
    text. ``LicenceTermsExtractor`` reads registered operative sentences before
    ``LicenceExtractor`` on the other permitted regions. Other cited
    regions are binding pages. A binding page gives
    no outcome while the claim also cites a permitted kind. It is a
    ``source_kind`` mismatch only when the claim cites no permitted kind.
    Verified if any reading confirms the value; otherwise the first mismatch
    from a reading bound to this subject. Empty readings abstain. Unbound
    readings also abstain, except licence readers report a failed document
    binding as a model mismatch.
    A claim whose permitted regions all have no extractor, or all raised
    ``ExtractorError``, is skipped.
    ``origin.lab_jurisdiction`` is the exception: the cited regions are unioned,
    and every one of them has to contribute.
    A stricter reader's refusal is not overridden by a looser one. For an
    ``offering.price.*`` claim, a ``Metric | Price`` table that ``MetricPriceTable``
    owns is read by ``ModelPageExtractor`` alone: every other reader, an LLM reader
    included, reads the region without that table (``MetricPriceTable.outside``).
    When the strict reader finds the table ambiguous or another model's, the
    table verifies nothing, and prices stated elsewhere in the region stay
    readable (MODEL-426).
    """
    url_of = getattr(regions, "source_url", None)
    copy_status = getattr(regions, "cite_only_status", None)
    protected_copy = getattr(regions, "cite_only", None)
    # Granting: "cited" skips verification, so a malformed URL or an unreadable
    # citation record refuses instead (MODEL-420). No bytes are read either way.
    statuses = []
    for source in claim.sources:
        statuses.append(cite_only_origin_status(
            url_of(source.source_id) if callable(url_of) else "", source.resolved_urls))
        if callable(copy_status):
            statuses.append(copy_status(source.source_id, source.snapshot_ref))
        elif callable(protected_copy):
            statuses.append(bool(protected_copy(source.source_id, source.snapshot_ref)))
    if None in statuses:
        return Result(claim.target, "skipped",
                      reason="malformed source URL or citation record; not verified")
    if any(statuses):
        return Result(claim.target, "cited", reason="cite-only retention policy; not machine-verified")
    if is_derived_facet(claim.field):
        return _verify_derived(claim, regions, today)
    if isinstance(regions, StoredRegions) and any(
        regions.is_pdf(source.source_id, source.snapshot_ref) for source in claim.sources
    ):
        from decision.pdf_templates import verify_pdf

        result = verify_pdf(claim, regions, today=today)
        non_pdf = tuple(source for source in claim.sources if not regions.is_pdf(
            source.source_id, source.snapshot_ref,
        ))
        # Jurisdiction is a union across all citations; dropping one loses members.
        if result.outcome != "verified" and non_pdf and claim.field != "origin.lab_jurisdiction":
            other = verify(replace(claim, sources=non_pdf), regions, extractors, today=today)
            if other.outcome == "verified" or result.outcome == "skipped":
                return other
        return result
    if _xai_matrix_claim(claim.subject, claim.field) or _xai_matrix_claim(
        claim.target.id.rsplit("#", 1)[0], claim.target.id.rsplit("#", 1)[-1]
    ):
        return _verify_xai_matrix(claim, regions, extractors, today)
    if dated_price_claim(claim):
        return _verify_dated_price(claim, regions, today=today)
    if isinstance(claim.value, dict) and "score" in claim.value:
        return _verify_evidence_reading(claim, regions, extractors, today=today)
    if claim.field == "origin.lab_jurisdiction" and isinstance(claim.value, list):
        return _verify_jurisdiction_set(claim, regions, extractors, today=today)
    if claim.field in ARCHITECTURE_FACTS and callable(url_of) and any(
        _hf_architecture_repo(url_of(source.source_id)) is not None for source in claim.sources
    ):
        return _verify_architecture_fact(claim, regions, extractors, today)

    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
    reachable = False
    mismatch: tuple[VerificationActor, list[Diff]] | None = None
    reasons: list[str] = []
    no_copy: list[str] = []
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        for region_id in source.cited_regions:
            where = f"{source.source_id}#{region_id}"
            text = regions.text(source.source_id, source.snapshot_ref, region_id)
            if text is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    reasons.append(f"unreachable:{where}")
                continue
            reachable = True
            source_url = url_of(source.source_id) if callable(url_of) else None
            read_claim = _registered_readme_claim(claim, source_url)
            accepting = _readers_for(ordered, read_claim, text, kind, source_url=source_url)
            independent = [e for e in accepting if _independent(claim, e.actor, today)]
            if not independent:
                if _binding_page(claim, regions, kind, source.source_id):
                    continue
                if claim.value is None and claim.field.startswith("licence."):
                    blocked = _absence_block(claim, regions, source.source_id)
                    if blocked:
                        found = blocked[0].found
                        reasons.append(
                            f"absence_source_kind:{where}: {found} is not a permitted source kind"
                        )
                        mismatch = mismatch or (REGION_LOOKUP, blocked)
                        continue
                reasons.append("no_independent_extractor" if accepting else f"no_extractor:{where}")
                continue
            # Only the strict reader reads the Metric | Price tables it owns (MODEL-426).
            loose = MetricPriceTable.outside(text) \
                if claim.field.startswith("offering.price.") else text
            for extractor in independent:
                read = text if isinstance(extractor, ModelPageExtractor) else loose
                licence_reader = isinstance(extractor, (
                    LicenceExtractor, CanonicalLicenceExtractor, LicenceTermsExtractor,
                ))
                try:
                    if licence_reader:
                        pages, page_urls = _binding_pages(
                            claim, regions, source.source_id, region_id,
                        )
                        readings = extractor.extract(
                            read_claim,
                            text,
                            cache_key=(source.snapshot_ref, region_id, claim.field),
                            bindings=pages,
                            binding_urls=page_urls,
                            licence_url=source_url,
                        )
                    elif isinstance(extractor, LLMExtractor):
                        readings = extractor.extract(
                            read_claim,
                            read,
                            cache_key=(source.snapshot_ref, region_id, claim.field,
                                       *read_claim.names),
                        )
                    elif isinstance(extractor, PerplexityFaqExtractor):
                        reader = getattr(regions, "page_html", None)
                        html = (reader(source.source_id, source.snapshot_ref)
                                if callable(reader) else None)
                        if not html:
                            raise ExtractorError("template drifted")
                        readings = extractor.extract(read_claim, html)
                    elif isinstance(extractor, HFConfigContextExtractor):
                        pages, page_urls = _binding_pages(
                            claim, regions, source.source_id, region_id,
                        )
                        readings = extractor.extract(read_claim, read, page_url=source_url,
                                                     bindings=list(zip(pages, page_urls)))
                    elif isinstance(extractor, (KeyValueExtractor, ModelPageExtractor,
                                                *HF_STRUCTURED_READERS)):
                        readings = extractor.extract(read_claim, read, page_url=source_url)
                    else:
                        readings = extractor.extract(read_claim, read)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if not readings or (not licence_reader and not any(
                        reading.subject and _reading_subject_matches(
                            reading.subject, read_claim.names, field=claim.field)
                        for reading in readings)):
                    reasons.append(f"no_reading:{where}: {extractor.actor.method}")
                    continue
                diffs = compare(read_claim, readings)
                if not diffs:
                    blocked = _absence_block(claim, regions, source.source_id)
                    if blocked:
                        found = blocked[0].found
                        reasons.append(
                            f"absence_source_kind:{where}: {found} is not a permitted source kind"
                        )
                        mismatch = mismatch or (extractor.actor, blocked)
                        continue
                    return Result(claim.target, "verified",
                                  _verification(claim, extractor.actor, "verified", today))
                mismatch = mismatch or (extractor.actor, diffs)

    if mismatch is not None:
        actor, diffs = mismatch
        return Result(claim.target, "mismatch",
                      _verification(claim, actor, "mismatch", today, diffs), tuple(diffs))
    if not reachable and no_copy and not reasons:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    reason = "; ".join([*reasons, *no_copy])
    if not reachable:
        if not _independent(claim, REGION_LOOKUP, today):
            return Result(claim.target, "skipped", reason="no_independent_extractor")
        return Result(claim.target, "unreachable",
                      _verification(claim, REGION_LOOKUP, "unreachable", today),
                      reason="; ".join(reasons))
    return Result(claim.target, "skipped", reason=reason)


# --- the log -------------------------------------------------------------------------------------


class VerificationLog:
    """``verification/log.jsonl``: append-only; the latest outcome per target wins.

    ``path`` is the frozen legacy file; appends go to ``log-YYYY-MM.jsonl`` and reads see the
    legacy file then the segments, in order (MODEL-599, ``decision.log_segments``).
    Only this log is read, as ``decision.snapshot.collect_repo`` reads it. Other
    streams in the directory, such as ``supersessions.jsonl`` (MODEL-415), are not
    verifications.
    """

    def __init__(self, directory: str | Path = DEFAULT_DIRECTORY, *,
                 private: bool = False) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "log.jsonl"
        #: MODEL-491: the caller states the log is the private data's, so its rows count by the
        #: private rule (``verification_row_counts(..., retire=True)``); the public rule else.
        self.private = private

    def _counts(self, record: Verification) -> bool:
        from decision.model import verification_row_counts

        return verification_row_counts(record, retire=self.private)

    def append(self, verification: Verification) -> None:
        """Append to the segment of the UTC month, under the log's lock (MODEL-599,
        ``decision.log_segments.append_lines``); ``log.jsonl`` is frozen."""
        from decision.log_segments import append_lines

        append_lines(self.path, (verification.model_dump_json() + "\n").encode("utf-8"))

    def records(self) -> list[Verification]:
        """Every record. A line that repeats a key, in any spelling, is refused as the build
        refuses it (MODEL-554), never read as its last value."""
        from decision.log_segments import log_files
        from decision.owner_ruling import RepeatedKeyError, loads

        records = []
        # The legacy file, then the monthly segments in name order (MODEL-599).
        for path in log_files(self.path):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    with private_errors(path, line=number):
                        try:
                            loads(line)
                        except RepeatedKeyError:
                            raise RepeatedKeyError(f"{path}: line {number}: a JSON object "
                                                   "repeats a key") from None
                        records.append(Verification.model_validate_json(line))
        return records

    def latest(self) -> dict[tuple[str, str], Verification]:
        """Latest ``date`` wins; on a tie, the later line (as ``decision.snapshot`` reads it).

        A record that does not count (a same-family ``verified``) is skipped.
        """
        latest: dict[tuple[str, str], Verification] = {}
        for record in self.records():
            if not self._counts(record):
                continue
            key = _key(record.target)
            if key not in latest or record.date >= latest[key].date:
                latest[key] = record
        return latest

    def requarantined(self) -> list[VerificationTarget]:
        """Values a same-family ``verified`` vouches for that no counting record admits.

        Keyed by target and checked value, as ``decision.snapshot`` admits them:
        what MODEL-159's family rule keeps out until another family verifies it.
        """
        vouched: dict[tuple[str, str, str], VerificationTarget] = {}
        counting: dict[tuple[str, str, str], Verification] = {}
        for record in self.records():
            key = (record.target.kind, record.target.id, record.target.value_hash)
            if not self._counts(record):
                vouched[key] = record.target
            elif key not in counting or record.date >= counting[key].date:
                counting[key] = record
        return [target for key, target in sorted(vouched.items())
                if key not in counting or counting[key].outcome != "verified"]

    def is_quarantined(self, target: TargetRef | str) -> bool:
        record = self.latest().get(_key(target_ref(target)))
        return record is None or record.quarantined

    def quarantined_values(self, targets: Iterable[TargetRef | str] | None = None
                           ) -> list[TargetRef | VerificationTarget]:
        """Quarantined targets: of ``targets`` (never-verified ones included), else of the log."""
        latest = self.latest()
        if targets is None:
            return [r.target for key, r in sorted(latest.items()) if r.quarantined]
        refs = [target_ref(t) for t in targets]
        return [t for t in refs if _key(t) not in latest or latest[_key(t)].quarantined]


def is_quarantined(target: TargetRef | str, *, directory: str | Path = DEFAULT_DIRECTORY) -> bool:
    return VerificationLog(directory).is_quarantined(target)


def quarantined_values(targets: Iterable[TargetRef | str] | None = None, *,
                       directory: str | Path = DEFAULT_DIRECTORY
                       ) -> list[TargetRef | VerificationTarget]:
    return VerificationLog(directory).quarantined_values(targets)


# --- the queue -----------------------------------------------------------------------------------


@dataclass
class _Pending:
    claim: Claim | None = None
    trigger: Literal["new", "changed"] | None = None
    copies: dict[str, str] = field(default_factory=dict)
    last: dict[str, Any] | None = None


def data_row_targets(root: str | Path) -> set[tuple[str, str]]:
    """Every ``(kind, id)`` a card fact, an offering fact or an evidence row in ``root``
    holds, keyed as ``decision.snapshot.collect_repo`` keys them (MODEL-557)."""
    from decision.snapshot import collect_repo

    inputs = collect_repo(Path(root))
    rows: set[tuple[str, str]] = set()
    for record in (*inputs.models, *inputs.offerings, *inputs.subscriptions):
        for fact in record.get("facts") or []:
            if fact.get("id"):
                rows.add(("fact", str(fact["id"])))
    for row in inputs.evidence:
        if row.get("id"):
            rows.add(("evidence", str(row["id"])))
    return rows


#: Why ``Queue.retire`` retires a claim. ``no_data_row``: no card, offering or evidence row
#: holds the target any more, so nothing the claim describes is published (MODEL-557).
RETIRE_REASONS = frozenset({"no_data_row"})


class Queue:
    """``verification/queue/events.jsonl``: what to verify, and what to re-crawl.

    ``path`` is the frozen legacy file; appends go to ``events-YYYY-MM.jsonl`` and reads see
    the legacy file then the segments, in order (MODEL-599, ``decision.log_segments``).

    Events: ``collected`` (a claim filed), ``changed`` (a cited source changed),
    ``checked`` (a verification ran) and ``retired`` (the target's claim no longer
    stands; a later ``collected`` files it again).
    """

    def __init__(self, directory: str | Path = DEFAULT_DIRECTORY) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "queue" / "events.jsonl"

    def _append(self, events: Iterable[dict[str, Any]]) -> None:
        """Append to the segment of the UTC month, under the queue's lock (MODEL-599,
        ``decision.log_segments.append_lines``); ``events.jsonl`` is frozen."""
        from decision.log_segments import append_lines

        data = "".join(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n"
                       for event in events)
        if data:
            append_lines(self.path, data.encode("utf-8"))

    def file(self, claim: Claim, *, at: datetime) -> None:
        """A collector files a new or re-collected value: verify it before first use."""
        self._append([{"event": "collected", "at": at.isoformat(), "claim": claim.to_dict()}])

    def requeue(self, changed: RecheckReport | Iterable[str | TargetRef], *, at: datetime) -> None:
        """Re-verify what change detection re-queued, against each source's new copy."""
        copies: dict[str, str] = {}
        if isinstance(changed, RecheckReport):
            copies = {sid: st.snapshot.copy_ref for sid, st in changed.states.items()
                      if st.snapshot is not None}
            changed = changed.requeue
        self._append({"event": "changed", "at": at.isoformat(),
                      "target": target_ref(ref).model_dump(), "copies": copies}
                     for ref in changed)

    def checked(self, result: Result, *, at: datetime) -> None:
        self._append([{"event": "checked", "at": at.isoformat(),
                       "target": result.target.model_dump(), "outcome": result.outcome,
                       "diff": [d.to_dict() for d in result.diffs]}])

    def retire(self, targets: str | TargetRef | Iterable[str | TargetRef], *, at: datetime,
               reason: str, root: str | Path | None = None) -> None:
        """Retire filed claims whose data row is gone (MODEL-557): nothing is pending, filed
        or drawn for a target until a collector files it again.

        ``reason`` is one of ``RETIRE_REASONS``, a fixed code, never page text. The data
        checkout is always the parent of this queue's ``verification`` directory, so the
        rows checked are the rows of the checkout the event is written to; a ``root`` that
        names another directory is refused. The whole call is refused, and nothing is
        appended, when the queue is not at ``<root>/verification``, when the root holds no
        ``models`` directory, when a target has no filed claim, or when a card fact,
        offering fact or evidence row in the root still holds it (``data_row_targets``).
        No line is edited: the claim lines stay as history.
        """
        if reason not in RETIRE_REASONS:
            raise ValueError(f"retire reason must be one of {sorted(RETIRE_REASONS)}")
        refs = [target_ref(t) for t in ([targets] if isinstance(targets, (str, TargetRef))
                                        else targets)]
        keys = [_key(ref) for ref in refs]
        if not refs or len(set(keys)) != len(keys):
            raise ValueError("retire needs at least one target, each named once")
        if self.directory.name != "verification":
            raise ValueError("retire needs a queue at <data root>/verification")
        derived = self.directory.resolve().parent
        if root is not None and Path(root).resolve() != derived:
            raise ValueError("retire refused: root is not the checkout of this queue")
        root = derived
        if not (root / "models").is_dir():
            raise ValueError("retire needs the data checkout: no models directory at its root")
        filed, rows = self.filed(), data_row_targets(root)
        unfiled = sum(key not in filed for key in keys)
        live = sum(key in rows for key in keys)
        if unfiled or live:
            raise ValueError(f"retire refused: {unfiled} targets have no filed claim, "
                             f"{live} still have a data row; nothing appended")
        self._append([{"event": "retired", "at": at.isoformat(), "target": ref.model_dump(),
                       "reason": reason} for ref in refs])

    def _state(self) -> dict[tuple[str, str], _Pending]:
        from decision.log_segments import iter_lines

        state: dict[tuple[str, str], _Pending] = {}
        # The legacy file, then the monthly segments in name order (MODEL-599).
        events = [json.loads(line) for line in iter_lines(self.path) if line.strip()]

        def event_time(event: dict[str, Any]) -> datetime:
            at = datetime.fromisoformat(event["at"])
            return at if at.tzinfo is not None else at.replace(tzinfo=UTC)

        # Appended history can predate current state; equal instants keep line order.
        events.sort(key=event_time)
        for event in events:
            if event["event"] == "collected":
                claim = Claim.from_dict(event["claim"])
                state[_key(claim.target)] = _Pending(claim, "new", {}, event)
                continue
            if event["event"] == "retired":
                # The claim filed before is retired: no claim, no trigger, no recrawl.
                state[_key(TargetRef.model_validate(event["target"]))] = _Pending(last=event)
                continue
            entry = state.setdefault(_key(TargetRef.model_validate(event["target"])), _Pending())
            entry.last = event
            if event["event"] == "changed":
                entry.trigger = entry.trigger or "changed"
                entry.copies.update(event.get("copies") or {})
            elif event["event"] == "checked":
                entry.trigger, entry.copies = None, {}
        return state

    def pending(self, *, changed_only: bool = False) -> tuple[list[Claim], list[TargetRef]]:
        """Claims to verify (each source pinned to its newest copy), and re-queued refs
        no collector has filed a claim for."""
        claims, unknown = [], []
        for key, entry in self._state().items():
            if entry.trigger is None or (changed_only and entry.trigger != "changed"):
                continue
            if entry.claim is None:
                unknown.append(TargetRef(kind=key[0], id=key[1]))
                continue
            sources = tuple(
                s.model_copy(update={"snapshot_ref": entry.copies[s.source_id]})
                if s.source_id in entry.copies else s
                for s in entry.claim.sources
            )
            claims.append(replace(entry.claim, sources=sources))
        return claims, unknown

    def filed(self) -> dict[tuple[str, str], Claim]:
        """The latest claim a collector filed for each target, keyed ``(kind, id)``."""
        return {key: entry.claim for key, entry in self._state().items()
                if entry.claim is not None}

    def recrawl_requests(self) -> list[tuple[TargetRef, str]]:
        """Targets whose last check failed and that no collector has filed again."""
        return [
            (TargetRef(kind=key[0], id=key[1]), entry.last["outcome"])
            for key, entry in self._state().items()
            if entry.last and entry.last["event"] == "checked"
            and entry.last["outcome"] not in {"verified", "cited"}
        ]


# --- a run ---------------------------------------------------------------------------------------


@dataclass
class RunReport:
    changed_only: bool
    results: list[Result] = field(default_factory=list)
    #: Re-queued refs with no filed claim: nothing to verify them against.
    unknown: list[TargetRef] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("verified", "mismatch", "unreachable", "skipped"), 0)
        skipped_no_copy = 0
        for r in self.results:
            if r.outcome == "cited":
                counts.setdefault("cited", 0)
            counts[r.outcome] += 1
            if r.outcome == "skipped" and _only_no_copy(r.reason):
                skipped_no_copy += 1
        counts["skipped_no_copy"] = skipped_no_copy
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_only": self.changed_only,
            "counts": self.counts,
            "results": [
                {"target": ref_str(r.target), "outcome": r.outcome,
                 "diff": [d.to_dict() for d in r.diffs], "reason": r.reason,
                 "verifier": r.verification.verifier.model_dump() if r.verification else None}
                for r in self.results
            ],
            "unknown": [ref_str(t) for t in self.unknown],
        }


def _only_no_copy(reason: str | None) -> bool:
    """True when every segment of ``reason`` is an absent-copy skip."""
    if not reason:
        return False
    parts = [part.strip() for part in reason.split(";")]
    return all(part.startswith("no retained copy in this cache:") for part in parts)


def ref_str(target: TargetRef) -> str:
    return f"{target.kind}:{target.id}"


def run(queue: Queue, log: VerificationLog, regions: Regions, extractors: Sequence[Extractor],
        *, today: date, changed_only: bool = False, at: datetime | None = None,
        only: str | None = None) -> RunReport:
    """Verify queued claims and log checks. Cited claims are checked without a
    Verification record; skipped claims stay queued and unlogged.

    ``only`` keeps claims whose target id starts with that prefix. Other pending
    claims are not checked and not logged.
    """
    at = at or datetime.now(UTC)
    claims, unknown = queue.pending(changed_only=changed_only)
    if only:
        claims = [claim for claim in claims if claim.target.id.startswith(only)]
        unknown = [target for target in unknown if target.id.startswith(only)]
    report = RunReport(changed_only, unknown=unknown)
    for claim in claims:
        result = verify(claim, regions, extractors, today=today)
        report.results.append(result)
        if result.verification is not None:
            log.append(result.verification)
            queue.checked(result, at=at)
        elif result.outcome == "cited":
            queue.checked(result, at=at)
    return report


__all__ = [
    "Claim", "CanonicalLicenceExtractor", "ClaudeCLICompletion", "CONDITION_KEYS", "Diff",
    "Extractor", "ExtractorError",
    "GovernanceProseExtractor", "KeyValueExtractor", "LLMCache", "LLMCallBudgetExceededError",
    "LabJurisdictionExtractor", "LicenceTermsExtractor",
    "LLMExtractor", "MISTRAL_MODEL", "ModelPageExtractor", "OLLAMA_URL", "OfferingPriceExtractor",
    "APPROVED_OLLAMA_READERS", "OLLAMA_JSON_MODE", "OllamaChatCompletion", "ollama_reader", "Quantity", "Queue", "Reading",
    "Regions", "Result", "RETIRE_REASONS", "data_row_targets",
    "RunReport", "StoredRegions", "StructuredDataExtractor", "SubscriptionPageExtractor",
    "TableExtractor", "TOLERANCE_RULE",
    "UNITS", "VerificationLog", "compare",
    "claude_extractor", "deterministic_extractors", "is_quarantined", "load_sources",
    "mistral_extractor",
    "numbers_agree",
    "parse_quantity", "quarantined_values", "run", "split_model_cell", "target_ref", "unit_id",
    "verify",
]
