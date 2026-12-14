"""Core verification data models, claims, quantities, and extractor protocol."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import JsonValue

from decision.fact_state import is_state
from decision.model import (
    SourceRef,
    TargetRef,
    VerificationActor,
    evidence_verification_value,
    fact_verification_value,
)
from decision.units import UNITS, _MAGNITUDE, unit_id
from .identity import normalise_name

REPO_ROOT = Path(__file__).resolve().parents[2]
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


def _text(value: Any) -> str | None:
    return None if value is None else str(value)
