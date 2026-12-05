"""MODEL-628: an empty answer caused by unrecorded data says so, by facet."""

from __future__ import annotations

from cli.modelspec.decide_cmd import _readable_lines
from decision import reading
from decision.contract import NOT_COLLECTED_WARNING, Decision, parse_spec
from decision.engine import decide
from decision.registry import facet as facets
from decision.summary import summarize, uncollected_facets
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from tests.snapshot_records import SOURCES, fact, model, offering
from tests.test_decision_regions import EU_MEMBERS, index_of


def _spec(where: list[str], optimize: dict, explain: str = "full"):
    return parse_spec(
        {"spec_version": 1, "where": where, "optimize": optimize, "explain": explain},
        facets=facets,
    )


def _reloaded(decision: Decision) -> Decision:
    """The decision as a client reads it back: no in-process attributes."""
    return Decision.model_validate(decision.model_dump(mode="json"))


def test_an_unrecorded_residency_names_the_facet_and_ranks_nothing() -> None:
    index = index_of([("a", "global"), ("b", "global")])
    spec = _spec([EU_MEMBERS], {"max": "model.context_window"})
    decision = decide(spec, index, facets=facets)

    assert decision.status == "no_feasible"
    assert decision.results == []
    assert NOT_COLLECTED_WARNING in decision.warnings
    assert {row.model for row in decision.may_qualify} == {"lab/a", "lab/b"}
    # relax keeps naming the condition exactly, so the page can still offer to drop it.
    assert decision.relax == [EU_MEMBERS]
    assert decision.reading is not None
    assert decision.reading.not_applied == []
    assert any("offering.region" in claim and "No data yet settles" in claim
               for claim in decision.reading.do_not_claim)
    assert uncollected_facets(decision) == ("offering.region",)
    assert uncollected_facets(_reloaded(decision)) == ("offering.region",)

    text, _mentions = summarize(decision, spec)
    assert "ModelSpec has no data yet that settles offering.region" in text
    assert "cannot evaluate that requirement" in text

    lines = _readable_lines(_reloaded(decision))
    assert lines[0] == "status: no_feasible"
    assert lines[1].startswith("not collected: offering.region (")
    assert "2 may qualify" in lines[1]
    assert lines[2] == f"relax: {EU_MEMBERS}"


def test_an_unrecorded_objective_names_only_the_objective() -> None:
    index = index_of([("a", "DE"), ("b", "FR")])
    spec = _spec([], {"max": "offering.speed.throughput"})
    decision = decide(spec, index, facets=facets)

    assert decision.status == "no_feasible"
    assert decision.results == []
    assert NOT_COLLECTED_WARNING in decision.warnings
    assert decision.relax == [
        "no model that meets the requirements has a value for offering.speed.throughput"
    ]
    assert uncollected_facets(decision) == ("offering.speed.throughput",)
    assert uncollected_facets(_reloaded(decision)) == ("offering.speed.throughput",)
    text, _mentions = summarize(decision, spec)
    assert "ModelSpec has no data yet that settles offering.speed.throughput" in text


def test_the_same_holds_at_explain_none() -> None:
    index = index_of([("a", "global")])
    decision = decide(_spec([EU_MEMBERS], {"max": "model.context_window"}, "none"),
                      index, facets=facets)
    assert decision.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in decision.warnings


def test_no_warning_when_known_values_decide() -> None:
    index = index_of([("sg", "SG"), ("de", "DE"), ("global", "global")])
    answered = decide(_spec(["offering.region in {SG}"], {"max": "model.context_window"}),
                      index, facets=facets)
    assert answered.results
    assert NOT_COLLECTED_WARNING not in answered.warnings
    assert uncollected_facets(answered) == ()

    failed = decide(_spec(["offering.region in {SG}"], {"max": "model.context_window"}),
                    index_of([("de", "DE")]), facets=facets)
    assert failed.status == "no_feasible"
    assert NOT_COLLECTED_WARNING not in failed.warnings
    assert all("not collected" not in line for line in _readable_lines(failed))


def test_a_known_objective_dimension_is_never_named_as_missing() -> None:
    index = index_of([("a", "DE"), ("b", "FR")])
    spec = _spec([], {"weights": {"-offering.price.input": 0.5,
                                  "offering.speed.throughput": 0.5}})
    decision = decide(spec, index, facets=facets)
    assert decision.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in decision.warnings
    assert uncollected_facets(decision) == ("offering.speed.throughput",)
    assert uncollected_facets(_reloaded(decision)) == ("offering.speed.throughput",)
    (line,) = [line for line in _readable_lines(_reloaded(decision))
               if line.startswith("not collected:")]
    assert "offering.price.input" not in line


def test_many_unrecorded_facets_stay_within_the_reading_budget() -> None:
    names = [f"offering.facet_{i:02d}_with_a_long_identifier" for i in range(40)]
    index = index_of([("a", "global")])
    decision = decide(_spec([EU_MEMBERS], {"max": "model.context_window"}), index, facets=facets)
    shown = reading.for_decision(decision, hardware_fit=True, quality_objective=False,
                                 hardware_estimates=True, uncollected=names)
    assert shown is not None
    claim = next(c for c in shown.do_not_claim if c.startswith("No data yet settles"))
    assert "and 37 more" in claim


def test_a_gate_facet_in_the_objective_is_not_named_after_reload() -> None:
    """Codex round 2: lab/b is set aside by the context gate, lab/a lacks throughput."""
    unknown_context = [fact("model", "lab/b", "model.weights_openness", "open_weights")]
    index = load_built_snapshot(build_snapshot(SnapshotInputs(
        models=[model("lab/a"), model("lab/b", facts=unknown_context)],
        offerings=[offering("lab/a"), offering("lab/b")], sources=SOURCES,
    ), gate=False), include_archive=True, source="model-628 test")
    spec = _spec(["model.context_window >= 1000"],
                 {"weights": {"model.context_window": 0.5, "offering.speed.throughput": 0.5}})
    decision = decide(spec, index, facets=facets)
    assert decision.status == "no_feasible"
    unknown = {row.model: row.unknown for row in decision.may_qualify}
    assert unknown["lab/b"] == ["model.context_window"]
    assert uncollected_facets(decision) == ("offering.speed.throughput",)
    assert uncollected_facets(_reloaded(decision)) == ("offering.speed.throughput",)
