"""Value comparison and structured diff calculation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from pydantic import JsonValue

from decision.registry import UNREGISTERED, default as default_registry
from decision.units import unit_id
from .catalogue import _catalogue_model_matches, _covered_model_matches
from .identity import (
    _batch_subject,
    _compound_effort_stays_in_identity,
    _compound_identity,
    _compound_qualifier,
    _condition,
    _published_subject,
    normalise_name,
    split_model_cell,
)
from .models import CONDITION_KEYS, Claim, Reading, numbers_agree, parse_quantity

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
