"""Residency filters follow the countries a provider region name guarantees."""

from __future__ import annotations

import copy

import pytest

from decision.contract import SpecError, parse_spec
from decision.engine import decide
from decision.explain import render_html
from decision.filter import apply as filter_apply
from decision.regions import PROVIDER_REGIONS
from decision.registry import facet as facets
from decision.resolve import resolve
from decision.snapshot import (
    FactValue,
    LoadedSnapshot,
    SnapshotBuildError,
    SnapshotError,
    SnapshotInputs,
    build_snapshot,
    load_built_snapshot,
)
from decision.why_not import why_not
from tests.snapshot_records import SOURCES, fact, model

GLOBAL_REASON = "provider region 'global' does not guarantee where inference runs"
EU_MEMBERS = (
    "offering.region in {AT, BE, BG, CY, CZ, DE, DK, EE, ES, FI, FR, GR, HR, "
    "HU, IE, IT, LT, LU, LV, MT, NL, PL, PT, RO, SE, SI, SK}"
)


def _offering(mid: str, region: str) -> dict:
    oid = f"lab-api/{mid}/{region}/standard"
    return {
        "model": mid,
        "provider": "lab-api",
        "region": region,
        "tier": "standard",
        "facts": [fact("offering", oid, "offering.price.input", 3.0, source="src-pricing")],
    }


def index_of(regions: list[tuple[str, str]]):
    """One model and one offering per ``(slug, region)``."""
    models, offerings = [], []
    for slug, region in regions:
        mid = f"lab/{slug}"
        models.append(model(mid))
        offerings.append(_offering(mid, region))
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
        gate=False,
    )
    return load_built_snapshot(built, include_archive=True, source="region test")


def _spec(where: str):
    return parse_spec(
        {
            "spec_version": 1,
            "where": [where],
            "optimize": {"max": "model.context_window"},
            "explain": "full",
        },
        facets=facets,
    )


def _filter(index, where: str):
    return filter_apply(resolve(_spec(where), facets=facets), index)


def test_a_region_filter_matches_a_documented_country_and_its_iso_code() -> None:
    index = index_of([
        ("sg-name", "singapore"),
        ("sg-code", "SG"),
        ("de", "DE"),
        ("global", "global"),
    ])
    decision = decide(_spec("offering.region in {SG}"), index, facets=facets)

    ranked = {row.offering.model: row.offering.region for row in decision.results}
    assert ranked == {"lab/sg-name": "singapore", "lab/sg-code": "SG"}

    eliminated = {row.model: row for row in decision.eliminated.models}
    assert eliminated["lab/de"].value == "DE"
    assert eliminated["lab/de"].condition == "offering.region in {SG}"
    assert "unverified" not in eliminated["lab/de"].condition
    assert "lab/de" not in {row.model for row in decision.may_qualify}

    (maybe,) = [row for row in decision.may_qualify if row.model == "lab/global"]
    assert maybe.unknown == ["offering.region"]
    assert "lab/global" not in ranked
    assert "lab/global" not in eliminated

    by_model = next(row for row in decision.by_model if row.model == "lab/global")
    assert by_model.status == "may_qualify"
    assert by_model.offerings[0].reason == GLOBAL_REASON
    assert by_model.offerings[0].unknown == ["offering.region"]

    answer = why_not(decision, "lab/global")
    assert answer.verdict == "may_qualify"
    assert answer.failed == []
    assert answer.unknown == ["offering.region"]
    assert answer.summary == (
        "lab/global may qualify but is not ranked: "
        "provider region 'global' does not guarantee where inference runs. "
        "Unknown is never ranked last and never dropped."
    )
    html = render_html(decision, index)
    assert (
        "lab/global may qualify; unknown: offering.region. "
        "provider region &#x27;global&#x27; does not guarantee where inference runs"
    ) in html


def test_filter_lists_a_global_offering_as_may_qualify() -> None:
    index = index_of([("global", "global")])
    oid = "lab-api/lab/global/global/standard"
    result = _filter(index, "offering.region in {SG}")
    assert result.feasible == ()
    assert [row.candidate for row in result.may_qualify] == [oid]
    assert result.may_qualify[0].unknown == ("offering.region",)
    assert oid not in [row.candidate for row in result.eliminated]

    known = _filter(index, "known(offering.region)")
    assert known.feasible == (oid,)
    assert known.may_qualify == ()


def test_singapore_outside_the_requested_set_fails() -> None:
    index = index_of([("sg-name", "singapore"), ("de", "DE")])
    result = _filter(index, "offering.region in {DE}")
    eliminated = {row.candidate: row for row in result.eliminated}
    singapore = eliminated["lab-api/lab/sg-name/singapore/standard"]
    assert singapore.value == "singapore"
    assert singapore.unverified is False
    assert singapore.condition == "offering.region in {DE}"
    assert result.may_qualify == ()
    assert result.feasible == ("lab-api/lab/de/DE/standard",)


def test_not_in_on_a_global_offering_stays_unknown() -> None:
    index = index_of([("global", "global")])
    oid = "lab-api/lab/global/global/standard"
    result = _filter(index, "offering.region not in {DE}")
    assert result.feasible == ()
    assert [row.candidate for row in result.may_qualify] == [oid]
    assert result.may_qualify[0].unknown == ("offering.region",)
    assert oid not in [row.candidate for row in result.eliminated]


def test_the_eu_member_set_matches_de_and_fails_singapore() -> None:
    index = index_of([("de", "DE"), ("sg-name", "singapore")])
    result = _filter(index, EU_MEMBERS)
    assert result.feasible == ("lab-api/lab/de/DE/standard",)
    assert result.may_qualify == ()
    (singapore,) = result.eliminated
    assert singapore.candidate == "lab-api/lab/sg-name/singapore/standard"
    assert singapore.value == "singapore"
    assert singapore.unverified is False
    assert singapore.condition == EU_MEMBERS


def test_contains_all_of_de_and_fr_fails_a_single_country_de_offering() -> None:
    index = index_of([("de", "DE")])
    bits = index.ids_where("offering.region", "contains_all", ["DE", "FR"])
    assert index.ids(bits.passing) == ()
    assert index.ids(bits.failing) == ("lab-api/lab/de/DE/standard",)
    assert index.ids(bits.unknown) == ("lab/de",)


def test_a_missing_region_fact_is_an_unverified_governance_fail() -> None:
    built = build_snapshot(
        SnapshotInputs(
            models=[model("lab/row")],
            offerings=[_offering("lab/row", "DE")],
            sources=SOURCES,
        ),
        gate=False,
    )
    envelope = copy.deepcopy(built.envelope(None))
    for section_name in ("lineup", "archive"):
        column = envelope["content"][section_name]["facets"].get("offering.region")
        if column is None:
            continue
        column["state"] = ["unknown"] * len(column["state"])
        column["value"] = [None] * len(column["value"])
    index = LoadedSnapshot(envelope, include_archive=True, signature_verified=False)
    oid = "lab-api/lab/row/DE/standard"
    assert index.fact(oid, "offering.region") == FactValue("unknown")

    result = _filter(index, "offering.region in {SG}")
    assert result.feasible == ()
    assert result.may_qualify == ()
    (row,) = result.eliminated
    assert row.candidate == oid
    assert row.unverified is True
    assert row.value is None
    assert row.surface == "unverified: may qualify"
    assert row.condition == "offering.region in {SG}"


def _region_does_not_apply(region: str) -> tuple[LoadedSnapshot, str]:
    """One offering whose ``offering.region`` is stored ``not_applicable`` (MODEL-638). No
    rule names an offering fact, so the state is written into the content by hand."""
    built = build_snapshot(
        SnapshotInputs(models=[model("lab/row")], offerings=[_offering("lab/row", region)],
                       sources=SOURCES),
        gate=False,
    )
    envelope = copy.deepcopy(built.envelope(None))
    for section_name in ("lineup", "archive"):
        column = envelope["content"][section_name]["facets"].get("offering.region")
        if column is None:
            continue
        column["state"] = ["not_applicable"] * len(column["state"])
        column["value"] = [None] * len(column["value"])
        column["sources"] = [[] for _ in column["sources"]]
    oid = f"lab-api/lab/row/{region}/standard"
    envelope["content"]["fact_records"].get(oid, {}).pop("offering.region", None)
    index = LoadedSnapshot(envelope, include_archive=True, signature_verified=False)
    assert index.fact(oid, "offering.region").state == "not_applicable"
    return index, oid


@pytest.mark.parametrize("where", [
    "offering.region in {SG}",
    "offering.region not in {SG}",
    EU_MEMBERS,
    "all(offering.region in {SG}; offering.price.output >= 0)",
    "any(offering.region in {SG}; offering.price.input > 100)",
])
@pytest.mark.parametrize("region", ["DE", "global"])
def test_a_region_that_does_not_apply_is_eliminated_not_unverified(region, where) -> None:
    index, oid = _region_does_not_apply(region)
    result = _filter(index, where)
    assert result.feasible == ()
    assert result.may_qualify == ()
    (row,) = result.eliminated
    assert row.candidate == oid
    assert row.not_applicable is True
    assert row.unverified is False and row.surface is None
    assert row.value is None and row.facet == "offering.region"
    assert row.condition == where


def test_a_region_gap_inside_all_stays_may_qualify_beside_another_unknown() -> None:
    index = index_of([("global", "global")])
    oid = "lab-api/lab/global/global/standard"
    result = _filter(
        index, "all(offering.region in {SG}; offering.price.output >= 0)",
    )
    assert result.feasible == ()
    assert result.eliminated == ()
    assert [(row.candidate, row.unknown) for row in result.may_qualify] == [
        (oid, ("offering.region", "offering.price.output")),
    ]


def test_a_region_gap_inside_all_still_fails_on_another_governance_unknown() -> None:
    index = index_of([("global", "global")])
    oid = "lab-api/lab/global/global/standard"
    where = "all(offering.region in {SG}; offering.data.trains_on_customer_data = false)"
    result = _filter(index, where)
    assert result.feasible == ()
    assert result.may_qualify == ()
    (row,) = result.eliminated
    assert row.candidate == oid
    assert row.unverified is True
    assert row.value is None
    assert row.surface == "unverified: may qualify"
    assert row.condition == where


@pytest.mark.parametrize("region", [
    "global", "global-short-context", "global-cross-region",
])
def test_a_global_variant_does_not_pass_or_fail_a_region_filter(region: str) -> None:
    index = index_of([("row", region)])
    oid = f"lab-api/lab/row/{region}/standard"
    result = _filter(index, "offering.region in {SG}")
    assert result.feasible == ()
    assert [row.candidate for row in result.may_qualify] == [oid]
    assert oid not in [row.candidate for row in result.eliminated]

    decision = decide(_spec("offering.region in {SG}"), index, facets=facets)
    (maybe,) = decision.may_qualify
    assert maybe.model == "lab/row"
    assert maybe.unknown == ["offering.region"]
    assert decision.results == []
    answer = why_not(decision, "lab/row")
    assert answer.verdict == "may_qualify"
    assert answer.failed == []
    assert answer.summary == (
        "lab/row may qualify but is not ranked: "
        f"provider region {region!r} does not guarantee where inference runs. "
        "Unknown is never ranked last and never dropped."
    )


def test_the_snapshot_refuses_an_unknown_region_name() -> None:
    inputs = SnapshotInputs(
        models=[model("lab/world")],
        offerings=[_offering("lab/world", "atlantis")],
        sources=SOURCES,
    )
    with pytest.raises(SnapshotError, match="atlantis"):
        build_snapshot(inputs, gate=False)

    with pytest.raises(SnapshotError, match="globalfoo"):
        build_snapshot(
            SnapshotInputs(
                models=[model("lab/world")],
                offerings=[_offering("lab/world", "globalfoo")],
                sources=SOURCES,
            ),
            gate=False,
        )

    with pytest.raises(SnapshotError, match="global-eu"):
        build_snapshot(
            SnapshotInputs(
                models=[model("lab/world")],
                offerings=[_offering("lab/world", "global-eu")],
                sources=SOURCES,
            ),
            gate=False,
        )


def test_a_loaded_snapshot_refuses_an_unknown_region_name() -> None:
    built = build_snapshot(
        SnapshotInputs(
            models=[model("lab/world")],
            offerings=[_offering("lab/world", "global")],
            sources=SOURCES,
        ),
        gate=False,
    )
    envelope = built.envelope(None)

    renamed = copy.deepcopy(envelope)
    offering = next(
        cand for cand in renamed["content"]["lineup"]["candidates"] if cand["kind"] == "offering"
    )
    offering["id"] = offering["id"].replace("/global/", "/atlantis/")
    with pytest.raises(SnapshotError, match="atlantis"):
        LoadedSnapshot(renamed, include_archive=True, signature_verified=False)

    rewritten = copy.deepcopy(envelope)
    column = rewritten["content"]["lineup"]["facets"]["offering.region"]
    column["value"] = ["atlantis" if value == "global" else value for value in column["value"]]
    with pytest.raises(SnapshotError, match="atlantis"):
        LoadedSnapshot(rewritten, include_archive=True, signature_verified=False)


# MODEL-659: a region name compares the stored name, as `=` and `!=` do. Only an
# ISO 3166-1 alpha-2 code asks where inference runs. A value that is neither is
# refused like any other value outside a facet's vocabulary (MODEL-318).

NAMED = [
    ("sg-name", "singapore"),
    ("sg-code", "SG"),
    ("de", "DE"),
    ("global", "global"),
    ("cross", "global-cross-region"),
    ("short", "global-short-context"),
]
REGION_NAMES = sorted(PROVIDER_REGIONS)


def _outcome(index, where: str) -> tuple:
    result = _filter(index, where)
    return (
        result.feasible,
        tuple((row.candidate, row.unknown) for row in result.may_qualify),
        tuple((row.candidate, row.unverified) for row in result.eliminated),
    )


@pytest.mark.parametrize("name", REGION_NAMES)
def test_in_a_region_name_gives_what_equals_gives(name: str) -> None:
    index = index_of(NAMED)
    assert _outcome(index, f"offering.region in {{{name}}}") == _outcome(
        index, f"offering.region = {name}")


@pytest.mark.parametrize("name", REGION_NAMES)
def test_not_in_a_region_name_gives_what_not_equals_gives(name: str) -> None:
    index = index_of(NAMED)
    assert _outcome(index, f"offering.region not in {{{name}}}") == _outcome(
        index, f"offering.region != {name}")


def test_in_singapore_ranks_the_singapore_offering() -> None:
    index = index_of([("sg-name", "singapore"), ("global", "global")])
    member = decide(_spec("offering.region in {singapore}"), index, facets=facets)
    equal = decide(_spec("offering.region = singapore"), index, facets=facets)
    assert member.status == equal.status != "no_feasible"
    ranked = [(row.offering.model, row.offering.region) for row in member.results]
    assert ranked == [("lab/sg-name", "singapore")]
    assert ranked == [(row.offering.model, row.offering.region) for row in equal.results]
    assert member.may_qualify == []


def test_a_name_and_a_code_in_one_set_match_either_way() -> None:
    index = index_of(NAMED)
    feasible, maybe, eliminated = _outcome(index, "offering.region in {global, DE}")
    assert feasible == ("lab-api/lab/de/DE/standard", "lab-api/lab/global/global/standard")
    # The code asks where inference runs, so another global name stays unsettled.
    assert [candidate for candidate, _ in maybe] == [
        "lab-api/lab/cross/global-cross-region/standard",
        "lab-api/lab/short/global-short-context/standard",
    ]
    assert [candidate for candidate, _ in eliminated] == [
        "lab-api/lab/sg-code/SG/standard",
        "lab-api/lab/sg-name/singapore/standard",
    ]


def test_equals_still_compares_the_stored_name() -> None:
    index = index_of(NAMED)
    assert _filter(index, "offering.region = singapore").feasible == (
        "lab-api/lab/sg-name/singapore/standard",)
    assert _filter(index, "offering.region = SG").feasible == ("lab-api/lab/sg-code/SG/standard",)
    assert _filter(index, "offering.region = global").feasible == (
        "lab-api/lab/global/global/standard",)
    assert _filter(index, "offering.region != global").feasible == tuple(sorted(
        f"lab-api/lab/{slug}/{region}/standard" for slug, region in NAMED if region != "global"))


@pytest.mark.parametrize("value,hint", [
    ("us", "US"),
    ("USA", None),
    ("Singapore", "singapore"),
    ("sg", "SG"),
    ("atlantis", None),
])
@pytest.mark.parametrize("form", [
    "offering.region in {{{v}}}",
    "offering.region not in {{{v}}}",
    "offering.region in {{SG, {v}}}",
    "offering.region = {v}",
])
def test_a_region_value_the_vocabulary_does_not_know_is_refused(form, value, hint) -> None:
    where = form.format(v=value)
    with pytest.raises(SpecError) as caught:
        _spec(where)
    (issue,) = caught.value.issues
    row = issue.as_dict()
    assert row["field"] == "offering.region"
    assert row["path"] == "where[0]"
    assert row["value"] == value
    assert row["value_type"] == "set"
    assert "allowed_values" not in row
    assert repr(value) in row["reason"]
    if hint is None:
        assert "did you mean" not in row["reason"]
    else:
        assert row["reason"].endswith(f"did you mean {hint!r}?")


@pytest.mark.parametrize("value", [*REGION_NAMES, "SG", "DE", "US"])
def test_every_region_name_and_country_code_is_accepted(value: str) -> None:
    _spec(f"offering.region in {{{value}}}")
    _spec(f"offering.region = {value}")


# MODEL-671: `offering.region` stores the provider's region name, a string. Its
# published value_type stays `set` because the engine expands the name to its
# countries for `in` and `not in`. A stored list is refused at build and at load,
# so no filter reaches `region_matches` with a value it cannot hash.

LISTED_REGIONS = [["SG"], ["DE", "FR"], []]


def _listed_region_inputs(value: list[str]) -> tuple[SnapshotInputs, str]:
    oid = "lab-api/lab/row/singapore/standard"
    row = _offering("lab/row", "singapore")
    row["facts"].append(fact("offering", oid, "offering.region", value,
                             source="src-pricing"))
    return SnapshotInputs(models=[model("lab/row")], offerings=[row], sources=SOURCES), oid


@pytest.mark.parametrize("value", LISTED_REGIONS)
def test_a_built_offering_with_a_listed_region_is_refused(value) -> None:
    inputs, oid = _listed_region_inputs(value)
    with pytest.raises(SnapshotBuildError) as caught:
        build_snapshot(inputs, gate=False)
    message = str(caught.value)
    assert oid in message
    assert "offering.region" in message
    assert "region name" in message


def _listed_region_envelope(value: list[str]) -> tuple[dict, str]:
    built = build_snapshot(
        SnapshotInputs(models=[model("lab/row")], offerings=[_offering("lab/row", "singapore")],
                       sources=SOURCES),
        gate=False,
    )
    envelope = copy.deepcopy(built.envelope(None))
    for section_name in ("lineup", "archive"):
        column = envelope["content"][section_name]["facets"].get("offering.region")
        if column is not None:
            column["value"] = [list(value) for _ in column["value"]]
    return envelope, "lab-api/lab/row/singapore/standard"


@pytest.mark.parametrize("value", LISTED_REGIONS)
def test_a_loaded_snapshot_with_a_listed_region_is_refused(value) -> None:
    envelope, oid = _listed_region_envelope(value)
    with pytest.raises(SnapshotError) as caught:
        LoadedSnapshot(envelope, include_archive=True, signature_verified=False)
    message = str(caught.value)
    assert oid in message
    assert "offering.region" in message
    assert "region name" in message


@pytest.mark.parametrize("where", [
    "offering.region = singapore",
    "offering.region in {SG}",
    "offering.region in {singapore}",
    "offering.region not in {SG}",
    "offering.region not in {global}",
])
def test_no_region_filter_meets_a_listed_region_as_a_type_error(where) -> None:
    envelope, _ = _listed_region_envelope(["SG"])
    try:
        index = LoadedSnapshot(envelope, include_archive=True, signature_verified=False)
    except SnapshotError:
        return
    try:
        _filter(index, where)
    except TypeError as exc:  # pragma: no cover - the failure this test guards
        pytest.fail(f"{where!r} raised TypeError: {exc}")
    pytest.fail("a listed region loaded")


@pytest.mark.parametrize("where,feasible", [
    ("offering.region = singapore", ("lab-api/lab/sg/singapore/standard",)),
    ("offering.region in {singapore}", ("lab-api/lab/sg/singapore/standard",)),
    ("offering.region in {SG}", ("lab-api/lab/sg/singapore/standard",)),
    ("offering.region not in {singapore}", ("lab-api/lab/de/DE/standard",)),
    ("offering.region not in {SG}", ("lab-api/lab/de/DE/standard",)),
])
def test_a_region_name_string_still_filters(where, feasible) -> None:
    index = index_of([("sg", "singapore"), ("de", "DE")])
    assert _filter(index, where).feasible == feasible


def test_the_published_region_facet_row_is_unchanged() -> None:
    from decision.vocabulary import build_vocabulary

    index = index_of([("sg", "singapore"), ("world", "global")])
    vocabulary = build_vocabulary(index)
    (row,) = [f for f in vocabulary["facets"] if f["id"] == "offering.region"]
    assert row["value_type"] == "set"
    assert row["operators"] == ["in", "not in", "known"]
    assert row["definition"] == facets("offering.region").definition
    assert facets("offering.region").value_type.kind == "set"
    assert facets("offering.region").value_type.values_from == "iso_3166_1_alpha_2"
