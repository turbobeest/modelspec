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


#: The 249 officially assigned ISO 3166-1 alpha-2 codes (ISO 3166-1:2020 and its
#: Maintenance Agency newsletters). Reserved codes (``EU``, ``UK``, ``EL``), user-assigned
#: codes (``AA``, ``ZZ``, ``X*``) and withdrawn codes are not countries (MODEL-663).
ISO_3166_1_ALPHA_2: frozenset[str] = frozenset("""
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ
    BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
    CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ
    DE DJ DK DM DO DZ
    EC EE EG EH ER ES ET
    FI FJ FK FM FO FR
    GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY
    HK HM HN HR HT HU
    ID IE IL IM IN IO IQ IR IS IT
    JE JM JO JP
    KE KG KH KI KM KN KP KR KW KY KZ
    LA LB LC LI LK LR LS LT LU LV LY
    MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
    NA NC NE NF NG NI NL NO NP NR NU NZ
    OM
    PA PE PF PG PH PK PL PM PN PR PS PT PW PY
    QA
    RE RO RS RU RW
    SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ
    TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
    UA UG UM US UY UZ
    VA VC VE VG VI VN VU
    WF WS
    YE YT
    ZA ZM ZW
""".split())

#: A reserved code a client may mean, and the assigned code for that country.
_RESERVED_HINTS = {"UK": "GB"}


def is_alpha2(value: str) -> bool:
    """The two-capital-letter shape the offering region path accepts (MODEL-659)."""
    return _ALPHA2.fullmatch(value) is not None


def is_country_code(value: str) -> bool:
    """An officially assigned ISO 3166-1 alpha-2 code (MODEL-663)."""
    return value in ISO_3166_1_ALPHA_2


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
    """Why a condition value is not an assigned ISO 3166-1 alpha-2 code (MODEL-663),
    with the code it differs from only in case, or the assigned code a reserved one
    stands for (``UK`` for ``GB``), when there is one."""
    reason = f"{value!r} is not an ISO 3166-1 alpha-2 code of {facet_id}"
    upper = value.upper()
    hint = upper if is_country_code(upper) else _RESERVED_HINTS.get(upper)
    return reason if hint is None else f"{reason}; did you mean {hint!r}?"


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
