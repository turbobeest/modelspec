"""Provider region names and the countries they guarantee.

An offering's identity keeps the provider's region name
(``offering.provider`` / ``offering.region`` / ``offering.tier``).
A residency condition asks which countries that name guarantees.
A name that guarantees none is unknown: never a pass, never a hard fail.

A membership test names regions or countries (MODEL-659). A registered region
name compares the stored name, exactly as ``=`` and ``!=`` do. An ISO 3166-1
alpha-2 code asks where inference runs. Any other value is refused when the
spec is checked.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# The registry's open ISO check (decision.registry.COUNTRY). Duplicated so
# this module does not import the registry.
_ALPHA2 = re.compile(r"^[A-Z]{2}$")

_MEMBERSHIP = frozenset({"contains", "contains_all", "contains_any", "in", "not_in"})

#: ``None`` means the name is known and guarantees no country.
PROVIDER_REGIONS: dict[str, frozenset[str] | None] = {
    "global": None,
    "global-cross-region": None,
    "global-short-context": None,
    "singapore": frozenset({"SG"}),
}


def is_alpha2(value: str) -> bool:
    return _ALPHA2.fullmatch(value) is not None


def accepted_identity_region(region: str) -> bool:
    return region in PROVIDER_REGIONS or is_alpha2(region)


def unknown_region_reason(value: str, facet_id: str = "offering.region") -> str:
    """Why a condition value is not a region name or a country code, with the
    spelling it differs from only in case when there is one."""
    reason = (f"{value!r} is not a registered region name or an ISO 3166-1 "
              f"alpha-2 code of {facet_id}")
    folded = value.casefold()
    hint = next((name for name in sorted(PROVIDER_REGIONS) if name.casefold() == folded), None)
    if hint is None and is_alpha2(value.upper()):
        hint = value.upper()
    return reason if hint is None else f"{reason}; did you mean {hint!r}?"


def unknown_country_reason(value: str, facet_id: str) -> str:
    """Why a condition value is not an ISO 3166-1 alpha-2 code (MODEL-663), with the
    code it differs from only in case when there is one."""
    reason = f"{value!r} is not an ISO 3166-1 alpha-2 code of {facet_id}"
    return f"{reason}; did you mean {value.upper()!r}?" if is_alpha2(value.upper()) else reason


def require_identity_region(region: str) -> None:
    if not accepted_identity_region(region):
        raise ValueError(
            f"offering region {region!r} is not a registered region name "
            "or an ISO 3166-1 alpha-2 code"
        )


def identity_region(offering_id: str) -> str:
    """The region segment of ``provider/model/region/tier``.

    Model ids contain a slash, so the region is the second piece from the right.
    """
    parts = offering_id.rsplit("/", 2)
    if len(parts) != 3:
        return offering_id
    return parts[1]


def no_guarantee_reason(name: str) -> str:
    return f"provider region {name!r} does not guarantee where inference runs"


def countries_of(value: object) -> frozenset[str] | None:
    """Countries ``value`` guarantees, or ``None`` when it guarantees none.

    An empty country list is a known empty set, not an unknown.
    """
    if isinstance(value, str):
        if value in PROVIDER_REGIONS:
            return PROVIDER_REGIONS[value]
        if is_alpha2(value):
            return frozenset({value})
        return None
    if isinstance(value, list | tuple):
        codes: list[str] = []
        for item in value:
            if not isinstance(item, str) or not is_alpha2(item):
                return None
            codes.append(item)
        return frozenset(codes)
    return None


def guarantees_countries(value: object) -> bool:
    return countries_of(value) is not None


def is_membership_op(op: str) -> bool:
    return op in _MEMBERSHIP


def _wanted(arg: object) -> frozenset[str]:
    if isinstance(arg, str):
        return frozenset({arg})
    if isinstance(arg, Iterable):
        return frozenset(str(item) for item in arg)
    return frozenset({str(arg)})


def region_matches(stored: object, countries: frozenset[str] | None, op: str,
                   arg: object) -> bool | None:
    """Whether a stored region satisfies a membership test, or ``None`` when unknown.

    ``stored`` is the offering's region name and ``countries`` what it guarantees
    (``countries_of``). A requested region name matches the stored name, as ``=``
    does. A requested country code matches the guaranteed countries; a name that
    guarantees none cannot settle a code, so that test is unknown.
    """
    if op not in _MEMBERSHIP:
        raise ValueError(f"not a region membership operator: {op!r}")
    wanted = _wanted(arg)
    names = frozenset(value for value in wanted if value in PROVIDER_REGIONS)
    codes = wanted - names
    if op == "contains_all":
        if names - {stored}:
            return False
        if not codes:
            return True
        return None if countries is None else codes <= countries
    if op == "contains" and not isinstance(arg, str):
        return False
    hit = stored in names or (countries is not None and bool(countries & codes))
    if not hit and countries is None and codes:
        return None
    return not hit if op == "not_in" else hit
