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


# MODEL-671: a stored `offering.region` is the provider's region name or, as
# MODEL-326 allows (`countries_of`), a list of ISO 3166-1 alpha-2 codes: a known
# country set, empty included. Every region operator reads a country set without a
# TypeError. A country code is tested against the set as on any set facet: `in`
# passes on overlap and `not in` on none. A region name is proven by a set only when
# the set is non-empty and inside the countries the name guarantees; a set disjoint
# from them (the empty set included) is not that name; a set that only partly
# overlaps them is unknown. A name that guarantees no country, such as `global`, is
# never a country set. Anything else stored is refused at build and at load.

SETS = {
    "sg": ("SG", ["SG"]),
    "eu": ("DE", ["DE", "FR"]),
    "mix": ("singapore", ["SG", "DE"]),
    "empty": ("global", []),
}


def _set_oid(slug: str) -> str:
    return f"lab-api/lab/{slug}/{SETS[slug][0]}/standard"


def _set_offering(slug: str, value) -> dict:
    row = _offering(f"lab/{slug}", SETS[slug][0])
    row["facts"].append(fact("offering", _set_oid(slug), "offering.region", value,
                             source="src-pricing"))
    return row


def _set_inputs(values: dict | None = None) -> SnapshotInputs:
    values = values or {slug: value for slug, (_, value) in SETS.items()}
    return SnapshotInputs(
        models=[model(f"lab/{slug}") for slug in values],
        offerings=[_set_offering(slug, value) for slug, value in values.items()],
        sources=SOURCES,
    )


def _set_index():
    built = build_snapshot(_set_inputs(), gate=False)
    return load_built_snapshot(built, include_archive=True, source="region set test")


def _outcomes(index, where: str) -> dict[str, str]:
    result = _filter(index, where)
    out = {}
    for slug in SETS:
        oid = _set_oid(slug)
        if oid in result.feasible:
            out[slug] = "pass"
        elif any(row.candidate == oid and not row.unverified for row in result.eliminated):
            out[slug] = "fail"
        else:
            out[slug] = "unknown"
    return out


@pytest.mark.parametrize("where,expected", [
    ("offering.region = singapore", dict(sg="pass", eu="fail", mix="unknown", empty="fail")),
    ("offering.region != singapore", dict(sg="fail", eu="pass", mix="unknown", empty="pass")),
    ("offering.region in {singapore}", dict(sg="pass", eu="fail", mix="unknown", empty="fail")),
    ("offering.region not in {singapore}",
     dict(sg="fail", eu="pass", mix="unknown", empty="pass")),
    ("offering.region = SG", dict(sg="pass", eu="fail", mix="unknown", empty="fail")),
    ("offering.region != SG", dict(sg="fail", eu="pass", mix="unknown", empty="pass")),
    ("offering.region = global", dict(sg="fail", eu="fail", mix="fail", empty="fail")),
    ("offering.region != global", dict(sg="pass", eu="pass", mix="pass", empty="pass")),
    ("offering.region in {global}", dict(sg="fail", eu="fail", mix="fail", empty="fail")),
    ("offering.region not in {global}", dict(sg="pass", eu="pass", mix="pass", empty="pass")),
    ("offering.region in {SG}", dict(sg="pass", eu="fail", mix="pass", empty="fail")),
    ("offering.region not in {SG}", dict(sg="fail", eu="pass", mix="fail", empty="pass")),
    ("offering.region in {singapore, DE}", dict(sg="pass", eu="pass", mix="pass", empty="fail")),
    (EU_MEMBERS, dict(sg="fail", eu="pass", mix="pass", empty="fail")),
    ("known(offering.region)", dict(sg="pass", eu="pass", mix="pass", empty="pass")),
])
def test_every_region_operator_reads_a_stored_country_set(where, expected) -> None:
    assert _outcomes(_set_index(), where) == expected


@pytest.mark.parametrize("arg,passing", [
    (["DE", "FR"], {"eu"}),
    (["SG"], {"sg", "mix"}),
    (["singapore"], {"sg"}),
    ("SG", {"sg", "mix"}),
])
def test_contains_all_reads_a_stored_country_set(arg, passing) -> None:
    index = _set_index()
    op = "contains" if isinstance(arg, str) else "contains_all"
    bits = index.ids_where("offering.region", op, arg)
    assert set(index.ids(bits.passing)) == {_set_oid(slug) for slug in passing}


@pytest.mark.parametrize("arg,passing,unknown", [
    (["SG"], {"sg", "mix"}, set()),
    (["DE", "IT"], {"eu", "mix"}, set()),
    (["singapore"], {"sg"}, {"mix"}),
    (["singapore", "DE"], {"sg", "eu", "mix"}, set()),
    (["global"], set(), set()),
    (["US"], set(), set()),
])
def test_contains_any_reads_a_stored_country_set(arg, passing, unknown) -> None:
    index = _set_index()
    bits = index.ids_where("offering.region", "contains_any", arg)
    assert set(index.ids(bits.passing)) == {_set_oid(slug) for slug in passing}
    offerings = {_set_oid(slug) for slug in SETS}
    assert set(index.ids(bits.unknown)) & offerings == {_set_oid(slug) for slug in unknown}
    assert set(index.ids(bits.failing)) == offerings - {
        _set_oid(slug) for slug in passing | unknown}


def test_decide_over_stored_country_sets_reports_the_identity_name() -> None:
    index = _set_index()
    for where in ("offering.region in {SG}", "offering.region = singapore",
                  "offering.region not in {singapore}", "offering.region != global"):
        decision = decide(_spec(where), index, facets=facets)
        for row in decision.results:
            assert isinstance(row.offering.region, str)
    decision = decide(_spec("offering.region in {SG}"), index, facets=facets)
    assert {row.offering.model: row.offering.region for row in decision.results} == {
        "lab/sg": "SG", "lab/mix": "singapore"}


MALFORMED = [
    {"country": "SG"},
    5,
    True,
    [1],
    ["SG", None],
    [["SG"]],
    ["singapore"],
]


@pytest.mark.parametrize("value", [*MALFORMED, None])
def test_a_malformed_region_value_is_refused_at_build(value) -> None:
    with pytest.raises(SnapshotError) as caught:
        build_snapshot(_set_inputs({"sg": value}), gate=False)
    message = str(caught.value)
    assert _set_oid("sg") in message
    assert "offering.region" in message


def _loaded_with(value) -> dict:
    built = build_snapshot(_set_inputs({"sg": ["SG"]}), gate=False)
    envelope = copy.deepcopy(built.envelope(None))
    for section_name in ("lineup", "archive"):
        column = envelope["content"][section_name]["facets"].get("offering.region")
        if column is not None:
            column["value"] = [copy.deepcopy(value) for _ in column["value"]]
    return envelope


@pytest.mark.parametrize("value", [*MALFORMED, None])
def test_a_malformed_region_value_is_refused_at_load(value) -> None:
    with pytest.raises(SnapshotError) as caught:
        LoadedSnapshot(_loaded_with(value), include_archive=True, signature_verified=False)
    message = str(caught.value)
    assert _set_oid("sg") in message
    assert "offering.region" in message


@pytest.mark.parametrize("value", [["SG"], ["DE", "FR"], []])
def test_a_country_set_still_loads(value) -> None:
    index = LoadedSnapshot(_loaded_with(value), include_archive=True, signature_verified=False)
    assert index.fact(_set_oid("sg"), "offering.region").value == value


#: The published keys of a vocabulary facet row that come from the registry.
_REGISTRY_KEYS = ("id", "label", "definition", "subject", "value_type", "unit",
                  "unit_definition", "operators", "objective", "preference", "risk",
                  "computed_by")


def test_the_published_region_row_matches_the_live_vocabulary_byte_for_byte() -> None:
    import json
    from pathlib import Path

    from decision.vocabulary import build_vocabulary

    def pinned(row: dict) -> bytes:
        return json.dumps({key: row[key] for key in _REGISTRY_KEYS}, sort_keys=True,
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    fixture = Path(__file__).resolve().parents[1] / "web/src/decide/__fixtures__/live-vocabulary.json"
    (live,) = [f for f in json.loads(fixture.read_text(encoding="utf-8"))["facets"]
               if f["id"] == "offering.region"]
    for index in (index_of([("sg", "singapore"), ("world", "global")]), _set_index()):
        (row,) = [f for f in build_vocabulary(index)["facets"] if f["id"] == "offering.region"]
        assert pinned(row) == pinned(live)


# MODEL-672: verified EU and EEA+CH provider region names and their exact
# sourced ISO 3166-1 alpha-2 country sets.


def test_eu_provider_region_country_sets() -> None:
    from decision.regions import countries_of, is_country_code

    eu27 = frozenset({
        "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES",
        "FI", "FR", "GR", "HR", "HU", "IE", "IT", "LT", "LU",
        "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK",
    })
    eu_plus_efta = eu27 | frozenset({"CH", "IS", "LI", "NO"})

    # Generic eu-cross-region name guarantees no fixed country set on its own
    # because Bedrock EU destination regions vary by model/profile and source Region.
    assert countries_of("eu-cross-region") is None
    assert countries_of("eu-multi-region") == eu27
    assert countries_of("eu-data-zone") == eu_plus_efta
    assert countries_of("eu-data-zone-short-context") == eu_plus_efta
    assert countries_of("europe-eea-ch") == eu_plus_efta

    for name in (
        "eu-multi-region",
        "eu-data-zone",
        "eu-data-zone-short-context",
        "europe-eea-ch",
    ):
        countries = countries_of(name)
        assert countries is not None
        assert all(is_country_code(code) for code in countries)
        assert "GB" not in countries
        assert "US" not in countries

    eu_multi = countries_of("eu-multi-region")
    assert eu_multi is not None
    assert eu_multi <= eu27
    assert "CH" not in eu_multi
    assert "NO" not in eu_multi


def test_eu_provider_regions_filter_strict_eu_vs_efta_accurately() -> None:
    index = index_of([
        ("aws-eu-generic", "eu-cross-region"),
        ("gcp-eu", "eu-multi-region"),
        ("azure-dz", "eu-data-zone"),
        ("azure-dz-sc", "eu-data-zone-short-context"),
        ("openai-eu", "europe-eea-ch"),
        ("global", "global"),
    ])

    # Generic eu-cross-region without a per-offering country set stays may_qualify
    # (never falsely claims IT or DE).
    de = decide(_spec("offering.region in {DE}"), index, facets=facets)
    assert {row.offering.model for row in de.results} == {
        "lab/gcp-eu",
        "lab/azure-dz",
        "lab/azure-dz-sc",
        "lab/openai-eu",
    }
    assert {row.model for row in de.may_qualify} == {"lab/aws-eu-generic", "lab/global"}

    it = decide(_spec("offering.region in {IT}"), index, facets=facets)
    assert "lab/aws-eu-generic" not in {row.offering.model for row in it.results}
    assert {row.model for row in it.may_qualify} == {"lab/aws-eu-generic", "lab/global"}

    # CH is in Azure EU Data Zone and OpenAI EEA+CH, never in strict EU regions.
    ch = decide(_spec("offering.region in {CH}"), index, facets=facets)
    assert {row.offering.model for row in ch.results} == {
        "lab/azure-dz",
        "lab/azure-dz-sc",
        "lab/openai-eu",
    }
    assert {row.model for row in ch.eliminated.models} == {"lab/gcp-eu"}
    assert {row.model for row in ch.may_qualify} == {"lab/aws-eu-generic", "lab/global"}

    # GB is excluded by all guaranteed EU / EEA+CH regions.
    gb = decide(_spec("offering.region in {GB}"), index, facets=facets)
    assert gb.results == []
    assert {row.model for row in gb.eliminated.models} == {
        "lab/gcp-eu",
        "lab/azure-dz",
        "lab/azure-dz-sc",
        "lab/openai-eu",
    }
    assert {row.model for row in gb.may_qualify} == {"lab/aws-eu-generic", "lab/global"}


def test_eu_cross_region_per_offering_country_sets_separate_profiles_with_and_without_it() -> None:
    def _eu_cross_offering(mid: str, countries: list[str] | None) -> dict:
        row = _offering(mid, "eu-cross-region")
        if countries is not None:
            oid = f"lab-api/{mid}/eu-cross-region/standard"
            row["facts"].append(
                fact("offering", oid, "offering.region", countries, source="src-pricing")
            )
        return row

    built = build_snapshot(
        SnapshotInputs(
            models=[
                model("lab/with-it"),
                model("lab/no-it"),
                model("lab/generic"),
            ],
            offerings=[
                _eu_cross_offering("lab/with-it", ["DE", "ES", "FR", "IE", "IT", "SE"]),
                _eu_cross_offering("lab/no-it", ["DE", "ES", "FR", "IE", "SE"]),
                _eu_cross_offering("lab/generic", None),
            ],
            sources=SOURCES,
        ),
        gate=False,
    )
    index = load_built_snapshot(built, include_archive=True, source="eu-cross-region test")

    # Querying IT admits only the profile that actually lists IT, eliminates the
    # profile omitting IT, and keeps the unsourced generic name in may_qualify.
    it = decide(_spec("offering.region in {IT}"), index, facets=facets)
    assert [(row.offering.model, row.offering.region) for row in it.results] == [
        ("lab/with-it", "eu-cross-region"),
    ]
    assert {row.model for row in it.eliminated.models} == {"lab/no-it"}
    assert [row.model for row in it.may_qualify] == ["lab/generic"]

    # Both sourced profiles match DE and EU_MEMBERS, and both reject CH and GB.
    de = decide(_spec("offering.region in {DE}"), index, facets=facets)
    assert {row.offering.model for row in de.results} == {"lab/with-it", "lab/no-it"}
    assert [row.model for row in de.may_qualify] == ["lab/generic"]

    eu = decide(_spec(EU_MEMBERS), index, facets=facets)
    assert {row.offering.model for row in eu.results} == {"lab/with-it", "lab/no-it"}
    assert [row.model for row in eu.may_qualify] == ["lab/generic"]

    for non_eu in ("CH", "GB"):
        res = decide(_spec(f"offering.region in {{{non_eu}}}"), index, facets=facets)
        assert res.results == []
        assert {row.model for row in res.eliminated.models} == {"lab/with-it", "lab/no-it"}
        assert [row.model for row in res.may_qualify] == ["lab/generic"]
