"""MODEL-181 decision comparisons and retained-generation resolution."""

from __future__ import annotations

import json
import os
from datetime import date

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cli.modelspec.snapshot import resolve_decision_generation
from decision import snapshot as decision_snapshot
from decision.compare import compare
from decision.contract import (
    CandidateValues,
    Contribution,
    Decision,
    DomainEvidence,
    Estimate,
    EvidenceItem,
    OfferingRef,
    Result,
    ShownFact,
    parse_spec,
)
from decision.engine import decide
from decision.registry import facet
from decision.snapshot import (
    Snapshot,
    SnapshotInputs,
    build_snapshot,
    content_hash,
    load_built_snapshot,
    snapshot_id_for,
)
from tests.snapshot_records import SOURCES, fact, model, offering

_TEST_PRIVATE = Ed25519PrivateKey.generate()
_TEST_SIGNER = decision_snapshot.Ed25519Signer(
    "test-comparison",
    _TEST_PRIVATE.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ),
)
_TEST_PUBLIC = _TEST_PRIVATE.public_key().public_bytes(
    serialization.Encoding.Raw,
    serialization.PublicFormat.Raw,
)


def _decision(snapshot: str, rows: list[tuple[str, int, float]]) -> Decision:
    results, top = [], []
    for model_id, rank, price in rows:
        offering = OfferingRef(model=model_id)
        results.append(Result(rank=rank, offering=offering, contributions=[Contribution(
            dimension="-offering.cost_per_task", raw_value=price,
            unit="usd_per_task", records=[f"{model_id}#price"],
        )]))
        top.append(CandidateValues(offering=offering, facts=[ShownFact(
            facet="model.context_window", value=128000,
            unit="tokens", record_id=f"{model_id}#context",
        )]))
    return Decision(
        decision_id="dec_" + snapshot.removeprefix("snap_")[:24], snapshot=snapshot,
        spec_hash="sha256:" + "1" * 64, explain="full", status="answered",
        results=results, top=top,
    )


def _engine_snapshot(
    prices: dict[str, float],
    as_of: date,
    *,
    contexts: dict[str, int] | None = None,
):
    models = []
    offerings = []
    for name, price in prices.items():
        model_id = f"lab/{name}"
        model_facts = [
            fact("model", model_id, "model.class", "text-generator"),
            fact("model", model_id, "model.lifecycle", "active"),
        ]
        if contexts is not None:
            model_facts.append(
                fact("model", model_id, "model.context_window", contexts[name])
            )
        models.append(model(model_id, facts=model_facts))
        offering_id = f"p1/{model_id}/global/standard"
        offerings.append(offering(model_id, "p1", facts=[
            fact("offering", offering_id, "offering.price.input", price,
                 source="src-pricing"),
            fact("offering", offering_id, "offering.price.output", price,
                 source="src-pricing"),
        ]))
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
        gate=False,
        as_of=as_of,
    )
    return load_built_snapshot(built, include_archive=True, source="comparison test build")


def _priced_lineup(sellers, *, modalities=None, record_suffix=""):
    """Priced synthetic lineup: one row per (model, provider, input price)."""
    model_ids = sorted({mid for mid, _provider, _price in sellers})
    models = []
    for mid in model_ids:
        records = [
            fact("model", mid, "model.context_window", 128000),
            fact("model", mid, "model.class", "text-generator"),
        ]
        if modalities is not None:
            records.append(fact("model", mid, "model.input_modalities", modalities))
        models.append(model(mid, facts=records))
    offerings = []
    for mid, provider, price in sellers:
        offering_id = f"{provider}/{mid}/global/standard"
        rows = [
            fact("offering", offering_id, f"offering.price.{side}", price, source="src-pricing")
            for side in ("input", "output")
        ]
        if record_suffix:
            for row in rows:
                row["id"] += record_suffix
                row["verification"]["target"]["id"] = row["id"]
        offerings.append(offering(mid, provider, facts=rows))
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
        gate=False,
        as_of=date(2026, 10, 1),
    )
    return load_built_snapshot(built, include_archive=True, source="comparison test build")


def _cost_decision(index, *, where=None, optimize=None):
    request = {
        "spec_version": 1,
        "optimize": optimize or {"min": "offering.cost_per_task"},
        "explain": "full",
        "limit": 20,
    }
    if where is not None:
        request["where"] = where
    return decide(parse_spec(request, facets=facet), index, facets=facet)


def test_price_change_and_new_model_name_exactly_those_models():
    old_index = _engine_snapshot({"a": 1.0, "b": 2.0}, date(2026, 9, 26))
    new_index = _engine_snapshot({"a": 1.2, "b": 2.0, "new": 3.0}, date(2026, 9, 27))
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = text-generator"],
        "optimize": {"min": "offering.cost_per_task"},
        "explain": "full",
    }, facets=facet)
    old = decide(spec, old_index, facets=facet)
    new = decide(spec, new_index, facets=facet)

    result = compare(old, new, old_as_of="2026-09-26", new_as_of="2026-09-27")

    assert [row["model"] for row in result["models"]] == ["lab/a", "lab/new"]
    assert result["counts"] == {"entered": 1, "left": 0, "rank_changed": 0,
                                "may_qualify_changed": 0, "models_changed": 2}
    price = result["models"][0]["values"]
    assert [(row["kind"], row["old"]["value"], row["new"]["value"])
            for row in price] == [("cost_per_task", 0.044, 0.0528)]
    assert set(price[0]["old"]["records"]) == {
        "p1/lab/a/global/standard#offering.price.input",
        "p1/lab/a/global/standard#offering.price.output",
    }


def test_price_change_is_reported_when_cost_is_not_an_objective():
    old_index = _engine_snapshot(
        {"a": 1.0}, date(2026, 9, 26), contexts={"a": 128000}
    )
    new_index = _engine_snapshot(
        {"a": 1.2}, date(2026, 9, 27), contexts={"a": 128000}
    )
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = text-generator"],
        "optimize": {"max": "model.context_window"},
        "explain": "full",
    }, facets=facet)

    result = compare(
        decide(spec, old_index, facets=facet),
        decide(spec, new_index, facets=facet),
    )

    row, = result["models"]
    value, = row["values"]
    assert result["changed"] is True
    assert row["model"] == "lab/a"
    assert value["kind"] == "cost_per_task"
    assert value["old"]["value"] == 0.044
    assert value["new"]["value"] == 0.0528
    assert set(value["old"]["records"]) == {
        "p1/lab/a/global/standard#offering.price.input",
        "p1/lab/a/global/standard#offering.price.output",
    }
    assert set(value["new"]["records"]) == {
        "p1/lab/a/global/standard#offering.price.input",
        "p1/lab/a/global/standard#offering.price.output",
    }


def test_price_change_survives_a_selected_offering_switch():
    def decision(snapshot: str, provider: str, price: float) -> Decision:
        model_id = "lab/a"
        offering = OfferingRef(
            model=model_id, provider=provider, region="global", tier="standard"
        )
        return Decision(
            decision_id="dec_" + snapshot.removeprefix("snap_")[:24],
            snapshot=snapshot,
            spec_hash="sha256:" + "1" * 64,
            explain="full",
            status="answered",
            results=[Result(
                rank=1,
                offering=offering,
                contributions=[Contribution(
                    dimension="-offering.cost_per_task",
                    raw_value=price,
                    unit="usd_per_task",
                    records=[f"{provider}/{model_id}/global/standard#price"],
                )],
            )],
        )

    result = compare(
        decision("snap_" + "a" * 64, "p1", 0.044),
        decision("snap_" + "b" * 64, "p2", 0.088),
    )

    row, = result["models"]
    value, = row["values"]
    assert result["changed"] is True
    assert row["model"] == "lab/a"
    assert value == {
        "kind": "cost_per_task",
        "offering": {
            "old": {"model": "lab/a", "provider": "p1", "region": "global",
                    "tier": "standard"},
            "new": {"model": "lab/a", "provider": "p2", "region": "global",
                    "tier": "standard"},
        },
        "old": {"value": 0.044, "unit": "usd_per_task",
                "records": ["p1/lab/a/global/standard#price"]},
        "new": {"value": 0.088, "unit": "usd_per_task",
                "records": ["p2/lab/a/global/standard#price"]},
    }


def test_capability_estimate_change_includes_values_intervals_and_records():
    def decision(snapshot: str, value: float, interval: tuple[float, float], record: str):
        evidence = EvidenceItem(
            requested_domain="software_engineering",
            record_id=record,
            benchmark="repo_work",
            version="1.0",
            value=55.0,
            unit="percent",
            measured_by="independent",
            date=date(2026, 9, 20),
            date_type="observed",
            source="https://board.example.org/results",
            directness="direct",
        )
        return Decision(
            decision_id="dec_" + snapshot.removeprefix("snap_")[:24],
            snapshot=snapshot,
            spec_hash="sha256:" + "1" * 64,
            explain="full",
            status="answered",
            results=[Result(
                rank=1,
                offering=OfferingRef(model="lab/a"),
                evidence=[DomainEvidence(domain="software_engineering", items=[evidence])],
                estimates=[Estimate(
                    domain="software_engineering", value=value, interval=interval,
                )],
            )],
        )

    result = compare(
        decision("snap_" + "a" * 64, 0.61, (0.52, 0.70), "lab/a#repo_work#old"),
        decision("snap_" + "b" * 64, 0.68, (0.60, 0.76), "lab/a#repo_work#new"),
    )

    row, = result["models"]
    assert row["model"] == "lab/a"
    assert row["values"] == [{
        "kind": "capability",
        "domain": "software_engineering",
        "offering": {"model": "lab/a", "provider": None, "region": None, "tier": None},
        "old": {"value": 0.61, "interval": [0.52, 0.70],
                "records": ["lab/a#repo_work#old"]},
        "new": {"value": 0.68, "interval": [0.60, 0.76],
                "records": ["lab/a#repo_work#new"]},
    }]


def test_newly_passed_and_failed_musts_include_both_values_and_records():
    old_index = _engine_snapshot(
        {"entered": 1.0, "left": 1.0},
        date(2026, 9, 26),
        contexts={"entered": 100, "left": 200},
    )
    new_index = _engine_snapshot(
        {"entered": 1.0, "left": 1.0},
        date(2026, 9, 27),
        contexts={"entered": 200, "left": 100},
    )
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.context_window >= 150"],
        "optimize": {"min": "offering.cost_per_task"},
        "explain": "full",
    }, facets=facet)

    result = compare(
        decide(spec, old_index, facets=facet, comparison=True),
        decide(spec, new_index, facets=facet, comparison=True),
    )

    rows = {row["model"]: row for row in result["models"]}
    assert rows["lab/entered"]["entered"] is True
    assert rows["lab/left"]["left"] == {"reason": "model.context_window >= 150"}
    for model_id, old_value, new_value in (
        ("lab/entered", 100, 200),
        ("lab/left", 200, 100),
    ):
        assert rows[model_id]["values"] == [{
            "kind": "facet",
            "facet": "model.context_window",
            "offering": {"model": model_id, "provider": "p1", "region": "global",
                         "tier": "standard"},
            "old": {"value": old_value, "unit": "tokens",
                    "records": [f"{model_id}#model.context_window"]},
            "new": {"value": new_value, "unit": "tokens",
                    "records": [f"{model_id}#model.context_window"]},
        }]


def test_changed_must_value_is_reported_beyond_the_full_explanation_top_twenty():
    unchanged = {f"a{index:02d}": 200 for index in range(20)}
    prices = {**{name: 1.0 for name in unchanged}, "edge": 1.0}
    old_index = _engine_snapshot(
        prices, date(2026, 9, 26), contexts={**unchanged, "edge": 100}
    )
    new_index = _engine_snapshot(
        prices, date(2026, 9, 27), contexts={**unchanged, "edge": 200}
    )
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.context_window >= 150"],
        "optimize": {"min": "offering.cost_per_task"},
        "explain": "full",
        "limit": 21,
    }, facets=facet)

    result = compare(
        decide(spec, old_index, facets=facet, comparison=True),
        decide(spec, new_index, facets=facet, comparison=True),
    )

    edge = next(row for row in result["models"] if row["model"] == "lab/edge")
    assert edge["entered"] is True
    assert edge["rank_changed"] is None
    assert edge["values"] == [{
        "kind": "facet",
        "facet": "model.context_window",
        "offering": {"model": "lab/edge", "provider": "p1", "region": "global",
                     "tier": "standard"},
        "old": {"value": 100, "unit": "tokens",
                "records": ["lab/edge#model.context_window"]},
        "new": {"value": 200, "unit": "tokens",
                "records": ["lab/edge#model.context_window"]},
    }]


def test_a_newly_unknown_must_keeps_the_old_value_and_provenance():
    old_index = _engine_snapshot(
        {"a": 1.0}, date(2026, 9, 26), contexts={"a": 200}
    )
    new_index = _engine_snapshot({"a": 1.0}, date(2026, 9, 27))
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.context_window >= 150"],
        "optimize": {"min": "offering.cost_per_task"},
        "explain": "full",
    }, facets=facet)

    result = compare(
        decide(spec, old_index, facets=facet),
        decide(spec, new_index, facets=facet),
    )

    row, = result["models"]
    assert row["may_qualify"] == {"old": None, "new": ["model.context_window"]}
    value, = row["values"]
    assert value["old"] == {
        "value": 200,
        "unit": "tokens",
        "records": ["lab/a#model.context_window"],
    }
    assert value["new"] == {"value": None, "unit": None, "records": []}


def test_comparing_a_snapshot_to_itself_has_no_changes():
    decision = _decision("snap_" + "a" * 64, [("lab/a", 1, 0.10)])
    result = compare(decision, decision, old_as_of="2026-09-27", new_as_of="2026-09-27")
    assert result["changed"] is False
    assert result["models"] == []


def _generation(cache, as_of: str) -> str:
    content = {
        "format_version": 1, "as_of": as_of, "facet_subjects": {},
        "lineup": {"candidates": [], "facets": {}, "evidence": {}},
        "archive": {"candidates": [], "facets": {}, "evidence": {}},
        "out_of_lineup": 0, "benchmark_domains": {}, "capability": {},
        "sources": {}, "excluded": {},
    }
    digest = content_hash(content)
    snapshot_id = snapshot_id_for(digest)
    generation = cache / "decision" / snapshot_id
    generation.mkdir(parents=True)
    Snapshot(content, digest, snapshot_id).write(
        generation / "snapshot.json.gz",
        key=None,
        ed25519_signer=_TEST_SIGNER,
    )
    (generation / "vocabulary.json").write_text(json.dumps({"snapshot": snapshot_id}))
    return snapshot_id


def test_previous_resolves_the_retained_non_current_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        decision_snapshot,
        "load_public_keys",
        lambda: {"test-comparison": _TEST_PUBLIC},
    )
    old = _generation(tmp_path, "2026-09-26")
    new = _generation(tmp_path, "2026-09-27")
    os.utime(tmp_path / "decision" / old, (1, 1))
    os.utime(tmp_path / "decision" / new, (2, 2))
    (tmp_path / "decision" / "current").write_text(new + "\n")
    assert resolve_decision_generation("previous", tmp_path).parent.name == old


def test_unknown_snapshot_lists_the_cached_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(
        decision_snapshot,
        "load_public_keys",
        lambda: {"test-comparison": _TEST_PUBLIC},
    )
    first = _generation(tmp_path, "2026-09-26")
    second = _generation(tmp_path, "2026-09-27")
    (tmp_path / "decision" / "current").write_text(second + "\n")
    with pytest.raises(ValueError) as caught:
        resolve_decision_generation("snap_missing", tmp_path)
    assert first in str(caught.value) and second in str(caught.value)


def test_compare_uses_best_offering_rank_when_another_offering_moves():
    before = [("lab/a", "p1", 1), ("lab/b", "p1", 2), ("lab/a", "p2", 3), ("lab/c", "p1", 4)]
    after = [("lab/a", "p1", 1), ("lab/b", "p1", 2), ("lab/a", "p2", 3), ("lab/c", "p1", 2.5)]
    old = _cost_decision(_priced_lineup(before))
    new = _cost_decision(_priced_lineup(after))

    assert [row.rank for row in old.results if row.offering.model == "lab/a"] == [1, 3]
    assert [row.rank for row in new.results if row.offering.model == "lab/a"] == [1, 4]
    compared = compare(old, new)
    assert [row for row in compared["models"] if row["model"] == "lab/a"] == []


def test_compare_does_not_pair_multiple_replacement_offerings():
    old = _cost_decision(_priced_lineup([("lab/a", "p1", 1), ("lab/a", "p2", 2)]))
    new = _cost_decision(_priced_lineup([("lab/a", "p3", 1), ("lab/a", "p4", 2)]))

    assert [row.offering.provider for row in old.results] == ["p1", "p2"]
    assert [row.offering.provider for row in new.results] == ["p3", "p4"]
    compared = compare(old, new)
    assert compared["changed"] is False
    assert compared["models"] == []


def _task_cost_records(decision):
    return [
        part.records
        for row in decision.results
        for part in row.contributions
        if part.dimension == "-offering.cost_per_task"
    ]


def test_compare_ignores_rotated_records_for_unchanged_values():
    sellers = [("lab/a", "p1", 1)]
    old = _cost_decision(_priced_lineup(sellers))
    new = _cost_decision(_priced_lineup(sellers, record_suffix="@reread"))
    old_cost = next(
        part for row in old.results for part in row.contributions
        if part.dimension == "-offering.cost_per_task"
    )
    new_cost = next(
        part for row in new.results for part in row.contributions
        if part.dimension == "-offering.cost_per_task"
    )

    assert old.results[0].offering.provider == new.results[0].offering.provider == "p1"
    assert old_cost.raw_value == new_cost.raw_value == 0.044
    assert _task_cost_records(old) == [[
        "p1/lab/a/global/standard#offering.price.input",
        "p1/lab/a/global/standard#offering.price.output",
    ]]
    assert _task_cost_records(new) == [[
        "p1/lab/a/global/standard#offering.price.input@reread",
        "p1/lab/a/global/standard#offering.price.output@reread",
    ]]
    compared = compare(old, new)
    assert compared["changed"] is False
    assert compared["models"] == []


def test_compare_tracks_changed_collection_must_values():
    sellers = [("lab/a", "p1", 1)]
    where = ["model.input_modalities in {audio}"]
    optimize = {"max": "model.context_window"}
    old = _cost_decision(
        _priced_lineup(sellers, modalities=["text"]), where=where, optimize=optimize,
    )
    new = _cost_decision(
        _priced_lineup(sellers, modalities=["image"]), where=where, optimize=optimize,
    )

    compared = compare(old, new)
    assert compared["models"] == [{
        "model": "lab/a",
        "entered": False,
        "left": None,
        "rank_changed": None,
        "may_qualify": None,
        "values": [{
            "kind": "facet",
            "facet": "model.input_modalities",
            "offering": {
                "model": "lab/a", "provider": "p1", "region": "global", "tier": "standard",
            },
            "old": {
                "value": ["text"], "unit": None,
                "records": ["lab/a#model.input_modalities"],
            },
            "new": {
                "value": ["image"], "unit": None,
                "records": ["lab/a#model.input_modalities"],
            },
        }],
    }]


# ── a fact that does not apply (MODEL-639) ──────────────────────────────────

EMBED = "lab/embed"
OUTPUT = "model.max_output_tokens"
TOOLS = "feature.tool_calling"


def _na_lineup(registry, **embed_facts):
    """The not-applicable lineup; ``embed_facts`` gives the embedding model values for a build
    without the rules."""
    from tests.snapshot_records import embedding_model, loaded_inputs, not_applicable_inputs

    inputs = not_applicable_inputs()
    rows = [fact("model", EMBED, facet_id, value) for facet_id, value in embed_facts.items()]
    inputs.models[-1] = embedding_model(EMBED, *rows)
    return loaded_inputs(inputs, registry=registry)


@pytest.fixture
def na_registry(tmp_path, monkeypatch):
    from decision import registry as registry_module
    from tests.snapshot_records import not_applicable_registry

    registry = not_applicable_registry(tmp_path)
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return registry


def _na_decision(index, **request):
    request = {"spec_version": 1, "explain": "full", "limit": 10} | request
    return decide(parse_spec(request, facets=facet), index, facets=facet)


def _embed_change(result, facet_id):
    (row,) = [row for row in result["models"] if row["model"] == EMBED]
    (change,) = [item for item in row["values"] if item.get("facet") == facet_id]
    return change


def test_a_weighted_fact_that_stops_applying_is_told_from_one_that_goes_missing(na_registry):
    from tests.snapshot_records import NA_SENTENCE

    weighted = {"optimize": {"weights": {OUTPUT: 0.5, "-offering.price.input": 0.5}}}
    known = _na_decision(_na_lineup(None, **{OUTPUT: 512}), **weighted)
    inapplicable = _na_decision(_na_lineup(na_registry), **weighted)
    missing = _na_decision(_na_lineup(None), **weighted)

    change = _embed_change(compare(known, inapplicable), OUTPUT)
    assert change["old"] == {"value": 512, "unit": "tokens",
                             "records": [f"{EMBED}#{OUTPUT}"]}
    assert change["new"] == {"not_applicable_reason": NA_SENTENCE}
    gone = _embed_change(compare(known, missing), OUTPUT)
    assert gone["new"] == {"value": None, "unit": None, "records": []}


def test_a_condition_that_stops_applying_says_so_where_the_value_was(na_registry):
    from tests.snapshot_records import NA_SENTENCE

    required = {"where": [f"{TOOLS} = true"], "optimize": {"min": "offering.price.input"}}
    known = _na_decision(_na_lineup(None, **{TOOLS: False}), **required)
    inapplicable = _na_decision(_na_lineup(na_registry), **required)
    change = _embed_change(compare(known, inapplicable), TOOLS)
    assert change["old"] == {"value": False, "unit": None, "records": [f"{EMBED}#{TOOLS}"]}
    assert change["new"] == {"not_applicable_reason": NA_SENTENCE}
    assert compare(inapplicable, inapplicable)["changed"] is False


def test_without_the_state_no_comparison_carries_the_reason(na_registry):
    weighted = {"optimize": {"weights": {OUTPUT: 0.5, "-offering.price.input": 0.5}}}
    result = compare(_na_decision(_na_lineup(None, **{OUTPUT: 512}), **weighted),
                     _na_decision(_na_lineup(None), **weighted))
    assert "not_applicable_reason" not in json.dumps(result)


def test_a_cost_contribution_that_does_not_apply_carries_its_reason_and_no_value():
    old = _decision("snap_" + "a" * 64, [("lab/a", 1, 0.10)])
    new = old.model_copy(deep=True)
    new.results[0].contributions[0] = Contribution(
        dimension="-offering.cost_per_task", value=0.0, not_applicable_reason="a reason")
    (row,) = compare(old, new)["models"]
    (change,) = row["values"]
    assert change["old"] == {"value": 0.10, "unit": "usd_per_task", "records": ["lab/a#price"]}
    assert change["new"] == {"not_applicable_reason": "a reason"}
