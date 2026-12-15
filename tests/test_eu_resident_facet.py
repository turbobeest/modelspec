"""MODEL-672: additive `offering.eu_resident` boolean governance facet."""

from __future__ import annotations

from datetime import date

import pytest

from api.worker.src.display_vocabulary import facet_values, lookup, trim
from decision.contract import NOT_COLLECTED_WARNING, SpecError, parse_spec
from decision.engine import decide
from decision.filter import apply as filter_apply
from decision.registry import default as default_registry
from decision.registry import facet as registry_facet
from decision.resolve import resolve
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from decision.summary import uncollected_facets
from decision.vocabulary import build_vocabulary
from tests.snapshot_records import SOURCES, fact, model

FACET = "offering.eu_resident"
AS_OF = date(2026, 12, 14)


def _offering_with_eu(mid: str, eu_fact: dict | None = None, *, region: str = "global") -> dict:
    oid = f"sambanova/{mid}/{region}/standard"
    facts = [
        fact("offering", oid, "offering.price.input", 2.0, source="src-pricing"),
        fact("offering", oid, "offering.price.output", 6.0, source="src-pricing"),
    ]
    if eu_fact is not None:
        facts.append(eu_fact)
    return {
        "model": mid,
        "provider": "sambanova",
        "region": region,
        "tier": "standard",
        "facts": facts,
    }


def _snapshot_index(*, include_known: bool = True):
    models = [
        model("lab/eu-missing"),
        model("lab/eu-null"),
    ]
    offerings = [
        _offering_with_eu("lab/eu-missing"),
        _offering_with_eu(
            "lab/eu-null",
            fact(
                "offering",
                "sambanova/lab/eu-null/global/standard",
                FACET,
                None,
                state="not_disclosed",
                source="src-pricing",
                outcome=None,
            ),
        ),
    ]
    if include_known:
        models = [model("lab/eu-yes"), model("lab/eu-no"), *models]
        offerings = [
            _offering_with_eu(
                "lab/eu-yes",
                fact(
                    "offering",
                    "sambanova/lab/eu-yes/DE/standard",
                    FACET,
                    True,
                    source="src-pricing",
                ),
                region="DE",
            ),
            _offering_with_eu(
                "lab/eu-no",
                fact(
                    "offering",
                    "sambanova/lab/eu-no/global/standard",
                    FACET,
                    False,
                    source="src-pricing",
                ),
            ),
            *offerings,
        ]
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
        as_of=AS_OF,
        gate=False,
    )
    return load_built_snapshot(built, include_archive=True, source="eu-resident test")


def _spec(where: list[object]):
    return parse_spec(
        {
            "spec_version": 1,
            "where": where,
            "optimize": {"max": "model.context_window"},
            "explain": "full",
        },
        facets=registry_facet,
    )


def test_eu_resident_facet_registry_metadata() -> None:
    reg = default_registry()
    facet = reg.facet(FACET)

    assert facet.id == FACET
    assert facet.label == "EU data residency"
    assert facet.subject == "offering"
    assert facet.value_type.kind == "boolean"
    assert facet.tier == "best_effort"
    assert facet.risk == "governance"
    assert facet.unknown_policy == "not_satisfied"
    assert facet.addressable is True
    assert facet.identity is False
    assert facet.permitted_source_kinds == ("provider_documentation", "provider_terms")
    assert "European Union" in facet.definition
    assert "CH or GB" in facet.definition


@pytest.mark.parametrize(
    "condition",
    [
        "offering.eu_resident = true",
        {"facet": "offering.eu_resident", "op": "=", "value": True},
    ],
)
def test_eu_resident_true_admits_verified_eliminates_false_and_fails_closed_on_unknown(
    condition: object,
) -> None:
    index = _snapshot_index()
    spec = _spec([condition])

    filtered = filter_apply(resolve(spec, facets=registry_facet), index)
    assert [index.model_of(cid) for cid in filtered.feasible] == ["lab/eu-yes"]
    assert filtered.may_qualify == ()

    decision = decide(spec, index, facets=registry_facet)
    assert decision.status == "answered"
    assert [row.offering.model for row in decision.results] == ["lab/eu-yes"]
    assert decision.may_qualify == []

    eliminated = {row.model: row for row in decision.eliminated.models}
    assert set(eliminated) == {"lab/eu-no", "lab/eu-missing", "lab/eu-null"}
    assert eliminated["lab/eu-no"].value is False
    assert eliminated["lab/eu-no"].condition == "offering.eu_resident = true"
    assert "not verified" not in eliminated["lab/eu-no"].condition

    note = ": eliminated: EU data residency not verified; unknown(list)"
    for unknown_model in ("lab/eu-missing", "lab/eu-null"):
        assert eliminated[unknown_model].condition == f"offering.eu_resident = true{note}"


@pytest.mark.parametrize(
    "condition",
    [
        "offering.eu_resident = true unknown(list)",
        {"facet": "offering.eu_resident", "op": "=", "value": True, "unknown": "list"},
    ],
)
def test_eu_resident_unknown_list_places_unverified_offerings_in_may_qualify(
    condition: object,
) -> None:
    index = _snapshot_index()
    spec = _spec([condition])

    decision = decide(spec, index, facets=registry_facet)
    assert decision.status == "partial"
    assert [row.offering.model for row in decision.results] == ["lab/eu-yes"]
    assert {row.model: row.unknown for row in decision.may_qualify} == {
        "lab/eu-missing": [FACET],
        "lab/eu-null": [FACET],
    }
    eliminated = {row.model: row for row in decision.eliminated.models}
    assert set(eliminated) == {"lab/eu-no"}


def test_eu_resident_all_unknown_under_unknown_list_reports_data_not_collected() -> None:
    index = _snapshot_index(include_known=False)
    spec = _spec(["offering.eu_resident = true unknown(list)"])

    decision = decide(spec, index, facets=registry_facet)
    assert decision.status == "no_feasible"
    assert decision.results == []
    assert NOT_COLLECTED_WARNING in decision.warnings
    assert uncollected_facets(decision) == (FACET,)
    assert {row.model: row.unknown for row in decision.may_qualify} == {
        "lab/eu-missing": [FACET],
        "lab/eu-null": [FACET],
    }


def test_eu_resident_false_filter_admits_false_and_fails_closed_on_unknown() -> None:
    index = _snapshot_index()
    spec = _spec(["offering.eu_resident = false"])

    decision = decide(spec, index, facets=registry_facet)
    assert decision.status == "answered"
    assert [row.offering.model for row in decision.results] == ["lab/eu-no"]
    assert decision.may_qualify == []
    eliminated = {row.model: row for row in decision.eliminated.models}
    assert set(eliminated) == {"lab/eu-yes", "lab/eu-missing", "lab/eu-null"}
    assert eliminated["lab/eu-yes"].value is True


def test_eu_resident_rejects_non_boolean_condition_value() -> None:
    with pytest.raises(SpecError) as exc:
        _spec(["offering.eu_resident = yes"])
    [issue] = exc.value.issues
    assert issue.field == FACET
    assert issue.value == "yes"
    assert issue.allowed_values == (False, True)


def test_eu_resident_exposed_in_vocabulary_and_display_vocabulary() -> None:
    index = _snapshot_index()
    reg = default_registry()
    vocab = build_vocabulary(index, registry=reg)

    row = next(item for item in vocab["facets"] if item["id"] == FACET)
    assert row["label"] == "EU data residency"
    assert row["subject"] == "offering"
    assert row["value_type"] == "boolean"
    assert row["risk"] == "governance"
    assert row["operators"] == ["=", "!=", "known"]
    assert row["allowed_values"] == [True, False]
    assert row["known"] == 2
    assert row["of"] == 4
    assert {entry["value"]: entry["count"] for entry in row["values"]} == {
        True: 1,
        False: 1,
    }

    display = trim(
        vocab,
        model_ids=set(vocab["models"]),
        facet_values=facet_values(reg),
    )
    by_id = lookup(display, section="facets", ids=[FACET])["facets"]
    assert len(by_id) == 1
    assert by_id[0]["id"] == FACET
    assert by_id[0]["label"] == "EU data residency"
    assert by_id[0]["value_type"] == "boolean"
    assert [entry["value"] for entry in by_id[0]["values"]] == [True, False]

    searched = lookup(display, section="facets", search="EU data residency")["facets"]
    matched = next(item for item in searched if item["id"] == FACET)
    assert matched["allowed_values"] == [True, False]
