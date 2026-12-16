"""Optimise through its public boundary with the real snapshot index."""
from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest

from decision import optimise as optimise_module
from decision.contract import NOT_COLLECTED_WARNING, EvidenceQualifiers, Objective, parse_spec
from decision.engine import _score_distribution, decide, split_missing
from decision.explain import normalisation_text
from decision.optimise import (
    NO_APPLICABLE_OBJECTIVE,
    NO_COMPLETE_OBJECTIVE_VALUES,
    OPTIMISER_DIAGNOSTICS,
    DimensionContribution,
    EvidenceSelector,
    Normalisation,
    OptimisedResult,
    optimise,
)
from decision.registry import facet as registry_facet
from decision.snapshot import CapabilityEstimateValue, EvidenceValue, FactValue, SnapshotInputs
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    fact,
    loaded_index,
    loaded_inputs,
    model,
    offering,
    registry_with_not_applicable,
)


def evidence_value(**overrides) -> EvidenceValue:
    values = {
        "benchmark_id": "bench",
        "version": "1",
        "subcategory": None,
        "value": 50,
        "unit": "percent",
        "measured_by": "independent",
        "effort": "default",
        "harness": "test@1.0",
        "date": None,
        "source_ids": ("src-board",),
        "verified": True,
        "interval": None,
        "n": None,
        "quality_flags": (),
    }
    values.update(overrides)
    return EvidenceValue(**values)


def run(rows, objective, **kwargs):
    return optimise(loaded_index(rows), list(rows), Objective.model_validate(objective), **kwargs)


def ids(result):
    return [row.candidate_id for row in result.results]


def test_single_normalises_penalty_and_places_missing_after_known():
    result = run({"b": {"speed": 100}, "a": {"speed": 90}, "c": {}},
                 {"max": "speed"}, penalties={"b": {"preference": 1.1}})
    assert ids(result) == ["a", "b", "c"]
    assert result.results[1].soft_penalty == 1.1
    assert result.results[1].contributions[0].raw_value == 100
    assert result.results[1].contributions[0].value == 1
    assert result.results[2].warnings == ("missing_objective_value",)


def test_weights_normalise_only_feasible_set_and_record_contributions():
    snapshot = loaded_index({"a": {"x": 10, "cost": 20}, "b": {"x": 20, "cost": 40},
                             "outside": {"x": 10000}})
    result = optimise(snapshot, ["b", "a"], Objective(weights={"x": 2, "-cost": 1}))
    assert ids(result) == ["b", "a"]
    assert result.results[0].score == 2
    assert result.results[0].contributions[1].normalisation.maximum == 20


def _ranked_view(result):
    """Each ranked row: its ID, score, and each term's value and range."""
    return [(row.candidate_id, row.score,
             [(c.dimension, c.value, c.normalisation) for c in row.contributions])
            for row in result.results if row.candidate_id not in result.missing]


@pytest.mark.parametrize("objective", [
    {"weights": {"quality": 0.6, "-cost": 0.4}},
    {"lexicographic": [{"max": "quality", "within": 0.5}, {"min": "cost"}]},
])
def test_a_row_missing_a_value_sets_no_range_for_the_ranked_rows(objective):
    """MODEL-658: a row the objective cannot rank (no cost) has an extreme quality. It waits
    in may_qualify, and must not stretch the quality range: the ranked rows score and order
    exactly as they do without it."""
    ranked = {"a": {"quality": 90, "cost": 10}, "b": {"quality": 70, "cost": 2}}
    alone = run(ranked, objective)
    beside = run({**ranked, "outlier": {"quality": 1000}}, objective)
    assert beside.missing == ("outlier",)
    assert _ranked_view(beside) == _ranked_view(alone)
    quality = beside.results[0].contributions[0 if "lexicographic" in objective else 1]
    assert (quality.normalisation.minimum, quality.normalisation.maximum) == (70, 90)
    if "weights" in objective:
        # The stretched range would have put b first (0.4 to 0.013).
        assert ids(beside)[:2] == ["a", "b"]


def test_value_preference_reorders_without_excluding_and_flags_unknown() -> None:
    result = run(
        {
            "a-closed": {"model.weights_openness": "closed_weights"},
            "b-unknown": {"model.weights_openness": FactValue("unknown")},
            "z-open": {"model.weights_openness": "open_weights"},
        },
        {"weights": {
            "model.weights_openness": {"prefer": "open_weights", "weight": 0.4},
        }},
    )

    assert ids(result) == ["z-open", "a-closed", "b-unknown"]
    assert result.status == "answered"
    assert result.missing == ()
    assert [row.score for row in result.results] == [0.4, 0.0, 0.0]
    assert result.results[0].contributions[0].preference_status == "satisfied"
    assert result.results[1].contributions[0].preference_status == "not_satisfied"
    assert result.results[2].contributions[0].preference_status == "unknown"
    assert result.results[2].warnings == ("unknown_preference_value",)


def test_boolean_preference_scores_true_as_one_false_as_zero_unknown_as_zero_with_warning() -> None:
    result = run(
        {
            "a-false": {"offering.data.zero_retention": False},
            "b-unknown": {},
            "z-true": {"offering.data.zero_retention": True},
        },
        {"weights": {
            "offering.data.zero_retention": {"prefer": True, "weight": 0.5},
        }},
    )

    assert ids(result) == ["z-true", "a-false", "b-unknown"]
    assert result.status == "answered"
    assert [row.score for row in result.results] == [0.5, 0.0, 0.0]
    parts = [row.contributions[0] for row in result.results]
    assert [p.value for p in parts] == [1.0, 0.0, 0.0]
    assert [p.preference_status for p in parts] == [
        "satisfied", "not_satisfied", "unknown",
    ]
    assert all(p.preferred_value is True for p in parts)
    assert [row.warnings for row in result.results] == [
        (), (), ("unknown_preference_value",),
    ]


def test_boolean_preference_for_false_favours_false() -> None:
    result = run(
        {
            "a-true": {"offering.data.zero_retention": True},
            "z-false": {"offering.data.zero_retention": False},
        },
        {"weights": {
            "offering.data.zero_retention": {"prefer": False, "weight": 1},
        }},
    )

    assert ids(result) == ["z-false", "a-true"]
    assert [row.contributions[0].value for row in result.results] == [1.0, 0.0]


def test_unknown_preference_warning_survives_a_missing_scale_value() -> None:
    result = run(
        {
            "a-complete": {"x": 1, "model.weights_openness": "open_weights"},
            "b-unknown": {"model.weights_openness": FactValue("unknown")},
        },
        {"weights": {
            "x": 0.6,
            "model.weights_openness": {"prefer": "open_weights", "weight": 0.4},
        }},
    )

    assert result.results[1].warnings == (
        "missing_objective_value",
        "unknown_preference_value",
    )


def test_score_intervals_use_the_unclamped_point_estimate_transform():
    index = evidence_index({
        "leader": [evidence_value(value=20, interval=(18, 22))],
        "other": [evidence_value(value=10, interval=(9, 11))],
    })

    result = optimise(
        index,
        index.candidates(),
        Objective(max="quality"),
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    assert result.results[0].score_interval == (0.8, 1.2)
    assert result.results[1].score_interval == (-0.1, 0.1)


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize(
    ("direction", "constant", "interval"),
    [("max", 1.0, (0.5, 1.5)), ("min", 0.0, (-0.5, 0.5))],
)
def test_a_degenerate_span_stays_dimensionless(count, direction, constant, interval):
    """One known value, or several equal values, is a zero span.

    The reference ranker maps that span to 1 before direction, so a maximum is
    1 and a minimum is 0. The interval uses the candidate's own raw width, so
    an uncertain estimate is not the point [0, 0] and is not in the raw unit.
    """
    index = evidence_index({
        f"c{i}": [evidence_value(value=20, interval=(18, 22))] for i in range(count)
    })
    objective = Objective(max="quality") if direction == "max" else Objective(min="quality")

    result = optimise(
        index,
        index.candidates(),
        objective,
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    assert len(result.results) == count
    for row in result.results:
        contribution = row.contributions[0]
        assert row.score == constant
        assert row.score_interval == interval
        assert contribution.value == constant
        assert contribution.interval == interval
        assert contribution.raw_value == 20
        assert contribution.value != contribution.raw_value
        assert "dimensionless" in normalisation_text(contribution.normalisation, "percent")
        assert "left in its own unit" not in normalisation_text(
            contribution.normalisation, "percent")


def test_a_real_span_says_a_zero_span_maps_to_one_or_zero():
    """A real span does not say a constant dimension contributes zero.

    A zero span maps to 1 when the dimension is maximised and to 0 when it
    is minimised. The real-span line says that.
    """
    index = evidence_index({
        "leader": [evidence_value(value=20)],
        "other": [evidence_value(value=10)],
    })

    result = optimise(
        index,
        index.candidates(),
        Objective(max="quality"),
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    norm = result.results[0].contributions[0].normalisation
    text = normalisation_text(norm, "percent")
    assert not norm.zero_span()
    assert text.endswith("a zero span maps to 1 (max) or 0 (min) dimensionless")
    assert "constant dimensions contribute zero" not in text


@pytest.mark.parametrize("direction, constant", [("max", 1.0), ("min", 0.0)])
def test_an_exact_degenerate_span_is_the_constant_point(direction, constant):
    index = evidence_index({"a": [evidence_value(value=20)], "b": [evidence_value(value=20)]})
    objective = Objective(max="quality") if direction == "max" else Objective(min="quality")

    result = optimise(
        index,
        index.candidates(),
        objective,
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    assert [row.score for row in result.results] == [constant, constant]
    assert [row.score_interval for row in result.results] == [(constant, constant), (constant, constant)]


def test_a_span_under_the_reference_epsilon_uses_the_direction_constant():
    """reference.ts n() treats b - a < 1e-9 as a zero span and returns 1."""
    index = evidence_index({
        "low": [evidence_value(value=10, interval=(9, 11))],
        "high": [evidence_value(value=10 + 5e-10, interval=(9, 11))],
    })

    maximised = optimise(
        index, index.candidates(), Objective(max="quality"),
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )
    minimised = optimise(
        index, index.candidates(), Objective(min="quality"),
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    assert {row.score for row in maximised.results} == {1.0}
    assert {row.score for row in minimised.results} == {0.0}


def test_a_degenerate_capability_keeps_variance_from_its_own_width():
    estimate = CapabilityEstimateValue(20.0, 18.0, 22.0, 1.0)
    row = OptimisedResult(
        "only",
        (DimensionContribution(
            "quality", 20.0, 1.0, 1.0, Normalisation(20.0, 20.0, "max"),
            estimate=estimate, interval=(0.5, 1.5),
        ),),
        1.0, 0.0, (), score_interval=(0.5, 1.5),
    )

    found = _score_distribution(row)

    assert found is not None
    assert found.value == 1.0
    assert found.sd == 0.25


def test_a_real_span_still_scales_capability_variance_by_the_feasible_set():
    estimate = CapabilityEstimateValue(20.0, 18.0, 22.0, 2.0)
    row = OptimisedResult(
        "leader",
        (DimensionContribution(
            "quality", 20.0, 1.0, 1.0, Normalisation(10.0, 20.0, "max"),
            estimate=estimate, interval=(0.8, 1.2),
        ),),
        1.0, 0.0, (), score_interval=(0.8, 1.2),
    )

    found = _score_distribution(row)

    assert found is not None
    assert found.sd == 0.2


def test_lexicographic_tolerance_is_anchored_not_pairwise_chained():
    rows = {"a": {"speed": 100, "cost": 30}, "b": {"speed": 96, "cost": 20},
            "c": {"speed": 92, "cost": 10}, "missing": {"speed": 1000}}
    result = run(rows, {"lexicographic": [{"max": "speed", "within": "5%"},
                                         {"min": "cost"}]})
    assert ids(result) == ["b", "a", "c", "missing"]


def test_pareto_returns_front_and_explains_dominance():
    result = run({"a": {"x": 4, "cost": 4}, "b": {"x": 2, "cost": 2},
                  "c": {"x": 1, "cost": 5}, "d": {"x": 4, "cost": 4}, "e": {}},
                 {"pareto": ["x", "-cost"]})
    assert ids(result) == ["a", "b", "d"]
    assert result.dominance["c"] == ("a", "b", "d")
    assert result.missing == ("e",)


def test_tipping_point_is_nearest_single_weight_crossing():
    result = run({"a": {"x": 10, "y": 0}, "b": {"x": 0, "y": 10}},
                 {"weights": {"x": 0.6, "y": 0.4}})
    assert len(result.tipping_points) == 2
    by_dimension = {point.dimension: point for point in result.tipping_points}
    assert abs(by_dimension["x"].threshold - 0.4) < 1e-12
    assert by_dimension["x"].direction == "decrease"
    assert by_dimension["y"].direction == "increase"
    assert abs(by_dimension["y"].threshold - 0.6) < 1e-12


def test_tipping_points_match_brute_force_with_penalties():
    import random
    rng = random.Random(142)
    for _ in range(15):
        rows = {str(i): {"x": rng.randrange(100), "y": rng.randrange(100)} for i in range(5)}
        weights = {"x": 0.7, "-y": 0.3}
        penalties = {"0": {"preference": 0.15}}
        result = run(rows, {"weights": weights}, penalties=penalties)
        points = result.tipping_points
        for dimension, original in weights.items():
            for direction, sign in [("increase", 1), ("decrease", -1)]:
                point = next((p for p in points if p.dimension == dimension
                              and p.direction == direction), None)
                # Independent grid search through the actual public ranking operation.
                first = None
                for step in range(1, 151):
                    delta = step * 0.01
                    changed = original + sign * delta
                    if changed <= 0:
                        break
                    trial = run(rows, {"weights": {**weights, dimension: changed}},
                                penalties=penalties)
                    if ids(trial)[0] != ids(result)[0]:
                        first = delta
                        break
                if first is not None:
                    assert point is not None
                    assert first - 0.01000001 <= point.change <= first + 1e-10
                if point is not None:
                    changed = point.threshold + sign * 1e-7
                    trial = run(rows, {"weights": {**weights, dimension: changed}},
                                penalties=penalties)
                    assert ids(trial)[0] != ids(result)[0]




def evidence_index(values: dict[str, list[EvidenceValue]]):
    return loaded_index(
        {cid: {} for cid in values},
        evidence_rows={(cid, "bench"): tuple(rows) for cid, rows in values.items()},
    )


def test_objective_qualifiers_create_the_complete_evidence_selector():
    selector = EvidenceSelector.from_qualifiers(
        "bench",
        EvidenceQualifiers(
            measured_by="independent",
            effort="max",
            harness="test@1.0",
            measured_after=date(2026, 8, 1),
            direct=True,
        ),
    )
    assert selector.benchmark_id == "bench"
    assert selector.measured_by is not None
    assert "independent_evaluator" in selector.measured_by
    assert selector.effort == "max"
    assert selector.harness == "test@1.0"
    assert selector.after == date(2026, 8, 1)
    assert selector.direct is True


def test_evidence_qualifiers_and_provenance_without_picking_best_measurement():
    from datetime import date

    from decision.optimise import EvidenceSelector
    index = evidence_index({
        "a": [evidence_value(value=40, date=date(2026, 9, 1)),
              evidence_value(value=99, effort="max", date=date(2026, 9, 1))],
        "b": [evidence_value(value=90, verified=False, date=date(2026, 9, 1))],
        "c": [evidence_value(value=60, date=date(2026, 9, 1)),
              evidence_value(value=70, date=date(2026, 9, 2))]})
    result = optimise(index, index.candidates(), Objective(max="quality"),
                      evidence_selectors={"quality": EvidenceSelector(
                          "bench", version="1", measured_by=frozenset({"independent"}),
                          effort="default", harness="test@1.0", after=date(2026, 8, 1))})
    assert ids(result) == ["a", "b", "c"]
    assert [row.value for row in result.results[0].contributions[0].evidence] == [40]
    assert result.results[0].contributions[0].sources == ("src-board",)
    assert result.results[2].warnings == ("missing_objective_value",)


def test_deprecated_or_contaminated_evidence_is_not_a_direct_answer():
    index = evidence_index({
        "deprecated": [evidence_value(value=99, quality_flags=("deprecated",))],
        "contaminated": [evidence_value(
            value=98, quality_flags=("contamination_warning",)
        )],
        "clean": [evidence_value(value=80)],
    })

    result = optimise(
        index,
        index.candidates(),
        Objective(max="quality"),
        evidence_selectors={"quality": EvidenceSelector("bench")},
    )

    assert ids(result) == ["clean", "contaminated", "deprecated"]
    assert result.missing == ("contaminated", "deprecated")


def test_domain_objective_refuses_blending():
    result = run({"a": {"coding": 100}}, {"max": "coding"}, domains={"coding"})
    assert result.status == "no_feasible"
    assert result.reason == "no complete objective values"
    assert result.missing == ("a",)
    assert result.unknown == {"a": ("coding",)}


def _string_constants(expr: ast.expr, constants: dict[str, str]) -> set[str] | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.Name):
        value = constants.get(expr.id)
        return None if value is None else {value}
    if isinstance(expr, ast.IfExp):
        body = _string_constants(expr.body, constants)
        other = _string_constants(expr.orelse, constants)
        if body is None or other is None:
            return None
        return body | other
    return None


def test_every_no_feasible_reason_optimise_returns_is_a_diagnostic():
    """A new no_feasible reason has to join OPTIMISER_DIAGNOSTICS in the same edit."""
    source = Path(optimise_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = node.value.value
    reasons: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "Optimisation":
            continue
        status_expr = node.args[0] if node.args else None
        reason_expr = node.args[2] if len(node.args) >= 3 else None
        for keyword in node.keywords:
            if keyword.arg == "status":
                status_expr = keyword.value
            elif keyword.arg == "reason":
                reason_expr = keyword.value
        assert status_expr is not None
        status = _string_constants(status_expr, constants)
        assert status is not None, ast.dump(status_expr)
        if "no_feasible" not in status:
            continue
        assert reason_expr is not None
        reason = _string_constants(reason_expr, constants)
        assert reason is not None, ast.dump(reason_expr)
        reasons |= reason
    assert reasons
    assert reasons == set(OPTIMISER_DIAGNOSTICS)


def test_min_negative_values_ties_and_non_numeric_missing():
    result = run({"z": {"x": -10}, "a": {"x": -10}, "b": {"x": -2},
                  "c": {"x": True}, "d": {"x": "not-a-number"}}, {"min": "x"})
    assert ids(result) == ["a", "z", "b", "c", "d"]
    assert [r.score for r in result.results] == [1, 1, 0, None, None]


def test_equal_values_score_the_direction_constant_and_have_no_tipping_point():
    maximised = run({"b": {"x": 8}, "a": {"x": 8}}, {"weights": {"x": 5}})
    assert ids(maximised) == ["a", "b"]
    assert [r.score for r in maximised.results] == [5, 5]
    assert maximised.tipping_points == ()
    minimised = run({"b": {"x": 8}, "a": {"x": 8}}, {"weights": {"-x": 5}})
    assert [r.score for r in minimised.results] == [0, 0]
    assert minimised.tipping_points == ()


def test_lexicographic_absolute_tolerance_and_penalty():
    rows = {"a": {"x": 10, "cost": 4}, "b": {"x": 9, "cost": 1},
            "c": {"x": 0, "cost": 2}}
    objective = {"lexicographic": [{"max": "x", "within": 1}, {"min": "cost"}]}
    assert ids(run(rows, objective)) == ["b", "a", "c"]
    assert ids(run(rows, objective, penalties={"b": {"rule": 0.3}})) == ["a", "b", "c"]


def test_pareto_penalty_applies_to_each_dimension():
    result = run({"a": {"x": 10, "y": 10}, "b": {"x": 0, "y": 0}},
                 {"pareto": ["x", "y"]}, penalties={"a": {"rule": 1.1}})
    assert ids(result) == ["b"]
    assert result.dominance == {"a": ("b",)}


def test_empty_and_all_missing_objectives_have_no_feasible_result():
    assert run({}, {"max": "x"}).status == "no_feasible"
    result = run({"a": {}, "b": {"y": 1}}, {"weights": {"x": 1, "y": 1}})
    assert result.status == "no_feasible"
    assert result.results == ()
    assert result.missing == ("a", "b")


def test_pareto_matches_independent_integer_fixture():
    rows = {f"{x}{y}": {"x": x, "y": y} for x in range(4) for y in range(4)
            if x + y <= 3}
    result = run(rows, {"pareto": ["x", "y"]})
    assert ids(result) == ["03", "12", "21", "30"]
    assert result.dominance["11"] == ("12", "21")


def test_candidate_and_weight_order_do_not_change_results():
    rows = {"b": {"x": 10, "y": 0}, "a": {"x": 0, "y": 10}, "c": {}}
    first = run(rows, {"weights": {"x": 1, "y": 1}})
    second = run(dict(reversed(list(rows.items()))), {"weights": {"y": 1, "x": 1}})
    assert first == second
    assert first.tipping_points[0].change == 0


def test_penalty_and_weight_nonfinite_inputs_are_rejected():
    import pytest
    for penalty in [-1, float("nan"), float("inf")]:
        with pytest.raises(ValueError, match="penalties"):
            run({"a": {"x": 1}}, {"max": "x"}, penalties={"a": {"rule": penalty}})
    with pytest.raises(ValueError, match="weights"):
        run({"a": {"x": 1}}, {"weights": {"x": float("inf")}})




def test_lexicographic_without_tolerance_preserves_small_differences():
    result = run({"a": {"x": 1 - 1e-13, "y": 10}, "b": {"x": 1, "y": 0},
                  "c": {"x": 0, "y": 1}},
                 {"lexicographic": [{"max": "x"}, {"max": "y"}]})
    assert ids(result) == ["b", "a", "c"]


def test_all_evidence_selectors_exclude_other_measurement_conditions():
    from dataclasses import replace

    from decision.optimise import EvidenceSelector

    measurement = evidence_value(value=40, date=date(2026, 9, 1))
    other_conditions = [replace(measurement, **change) for change in [
        {"measured_by": "provider_self_report"}, {"harness": "other@1.0"},
        {"date": date(2026, 8, 1)}, {"version": "2"}, {"subcategory": "part"},
        {"benchmark_id": "other"}, {"verified": False}]]
    index = evidence_index({"a": [measurement, *other_conditions],
                            "b": [replace(measurement, value=60)]})
    selector = EvidenceSelector("bench", version="1", effort="default", harness="test@1.0",
                                after=date(2026, 8, 1), measured_by=frozenset({"independent"}))
    result = optimise(index, index.candidates(), Objective(min="coding"),
                      domains={"coding"}, evidence_selectors={"coding": selector})
    assert ids(result) == ["a", "b"]
    assert result.results[0].contributions[0].raw_value == 40


def test_span_exactly_at_reference_epsilon_is_not_degenerate():
    maximised = run({"a": {"x": 0.0}, "b": {"x": 1e-9}}, {"max": "x"})
    assert ids(maximised) == ["b", "a"]
    assert [row.score for row in maximised.results] == [1.0, 0.0]
    minimised = run({"a": {"x": 0.0}, "b": {"x": 1e-9}}, {"min": "x"})
    assert ids(minimised) == ["a", "b"]
    assert [row.score for row in minimised.results] == [1.0, 0.0]


def test_weight_tipping_points_exclude_zero_thresholds():
    result = run({"a": {"x": 1.0}, "b": {"x": 0.0}}, {"weights": {"x": 1.0}})
    assert result.tipping_points == ()


def test_multiple_soft_penalties_accumulate_and_can_change_the_winner():
    result = run(
        {"a": {"x": 1.0}, "b": {"x": 0.5}},
        {"max": "x"},
        penalties={"a": {"gate1": 0.6, "gate2": 0.6}},
    )
    assert ids(result) == ["b", "a"]
    penalised = result.results[1]
    assert penalised.candidate_id == "a"
    assert penalised.score == pytest.approx(-0.2)
    assert penalised.soft_penalty == 1.2


# ── not applicable (MODEL-638, design §8.4) ───────────────────────────────

NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"
OUTPUT = "model.max_output_tokens"
TOOLS = "feature.tool_calling"
PARAMS = "model.parameters_total"
EXPERTS = "model.experts_total"
CONTEXT = "model.context_window"
# The embedding models sort before the text models, so an ID tie-break alone
# would put them first.
EMBED, EMBED_TWO = "lab/a-embed", "lab/a-embed-two"
LONG, SHORT, QUIET = "lab/b-long", "lab/c-short", "lab/d-quiet"
VECTOR_OFFERING = "sambanova/lab/vector/global/standard"


def _text_card(mid: str, output: object, tools: bool, params: float) -> dict:
    """A text model: an output cap, tool calling, a size and an expert count."""
    cap = (fact("model", mid, OUTPUT, None, state=output.state)
           if isinstance(output, FactValue) else fact("model", mid, OUTPUT, output))
    return model(mid, facts=[
        *model(mid)["facts"], cap, fact("model", mid, TOOLS, tools),
        fact("model", mid, PARAMS, params), fact("model", mid, EXPERTS, 8),
    ])


@pytest.fixture(scope="module")
def na_index(tmp_path_factory):
    """Three text models and three embedding models, one sold through an offering. The
    output cap and tool calling do not apply to a vectoriser; no embedding model records
    an expert count; every model has the same context window."""
    rules = registry_with_not_applicable(
        tmp_path_factory.mktemp("na"),
        {TOOLS: {"vectoriser": NA_SENTENCE}, OUTPUT: {"vectoriser": NA_SENTENCE}},
    )
    return loaded_inputs(SnapshotInputs(
        models=[
            _text_card(LONG, 8000, True, 70),
            _text_card(SHORT, 4000, False, 7),
            _text_card(QUIET, FactValue("not_disclosed"), True, 0.2),
            embedding_model(EMBED, fact("model", EMBED, PARAMS, 0.3)),
            embedding_model(EMBED_TWO, fact("model", EMBED_TWO, PARAMS, 0.1)),
            embedding_model("lab/vector", fact("model", "lab/vector", PARAMS, 0.5)),
        ],
        offerings=[offering("lab/vector")], evidence=[], sources=SOURCES,
    ), registry=rules)


def test_the_fixture_serves_the_output_cap_as_not_applicable(na_index):
    for cid in (EMBED, EMBED_TWO, VECTOR_OFFERING):
        assert na_index.fact(cid, OUTPUT).state == "not_applicable"
        assert na_index.fact(cid, TOOLS).state == "not_applicable"
    assert na_index.fact(QUIET, OUTPUT).state == "not_disclosed"


@pytest.mark.parametrize("kind, order", [("max", [LONG, SHORT, QUIET]),
                                         ("min", [SHORT, LONG, QUIET])])
def test_max_and_min_remove_a_row_the_fact_does_not_apply_to(na_index, kind, order):
    result = optimise(na_index, [LONG, SHORT, QUIET, EMBED, VECTOR_OFFERING],
                      Objective(**{kind: OUTPUT}))

    assert ids(result) == order
    assert result.status == "partial"
    assert result.missing == (QUIET,)
    assert result.unknown == {QUIET: (OUTPUT,)}
    assert result.not_applicable == ((EMBED, OUTPUT), (VECTOR_OFFERING, OUTPUT))


def test_when_the_objective_applies_to_none_the_answer_is_no_feasible(na_index):
    result = optimise(na_index, [EMBED, VECTOR_OFFERING], Objective(max=OUTPUT))

    assert result.status == "no_feasible"
    assert result.reason == NO_APPLICABLE_OBJECTIVE
    assert result.reason in OPTIMISER_DIAGNOSTICS
    assert result.results == ()
    assert result.missing == ()
    assert result.unknown == {}
    assert result.not_applicable == ((EMBED, OUTPUT), (VECTOR_OFFERING, OUTPUT))


def test_a_missing_value_still_names_the_gap_when_the_rest_do_not_apply(na_index):
    result = optimise(na_index, [QUIET, EMBED], Objective(max=OUTPUT))

    assert result.status == "no_feasible"
    assert result.reason == NO_COMPLETE_OBJECTIVE_VALUES
    assert result.missing == (QUIET,)
    assert result.unknown == {QUIET: (OUTPUT,)}
    assert result.not_applicable == ((EMBED, OUTPUT),)


def test_the_first_lexicographic_step_removes_the_row(na_index):
    result = optimise(na_index, [LONG, SHORT, EMBED],
                      Objective(lexicographic=[{"max": OUTPUT}, {"max": PARAMS}]))

    assert ids(result) == [LONG, SHORT]
    assert result.status == "answered"
    assert result.not_applicable == ((EMBED, OUTPUT),)


def test_a_later_lexicographic_step_puts_the_row_after_every_row_with_a_value(na_index):
    # Every row ties on the context window, and the tolerance ties the two output caps.
    # The embedding model would lead on the last step, and on ID, were it tied there.
    result = optimise(na_index, [LONG, SHORT, EMBED], Objective(lexicographic=[
        {"max": CONTEXT}, {"max": OUTPUT, "within": 10000}, {"min": PARAMS}]))

    assert ids(result) == [SHORT, LONG, EMBED]
    assert result.status == "answered"
    assert result.missing == ()
    assert result.not_applicable == ()
    last = result.results[-1]
    assert last.contributions[1].not_applicable is True
    assert last.contributions[1].value is None
    assert last.warnings == ()


def test_rows_a_later_step_does_not_apply_to_are_ordered_by_the_next_step(na_index):
    """They tie on that step, so the existing tie-break applies: the next step, then ID."""
    three = optimise(na_index, [LONG, EMBED, EMBED_TWO, VECTOR_OFFERING], Objective(
        lexicographic=[{"max": CONTEXT}, {"max": OUTPUT}, {"max": PARAMS}]))
    two = optimise(na_index, [LONG, VECTOR_OFFERING, EMBED_TWO, EMBED], Objective(
        lexicographic=[{"max": CONTEXT}, {"max": OUTPUT}]))

    assert ids(three) == [LONG, VECTOR_OFFERING, EMBED, EMBED_TWO]
    assert ids(two) == [LONG, EMBED, EMBED_TWO, VECTOR_OFFERING]


@pytest.mark.parametrize("term", [OUTPUT, f"-{OUTPUT}"])
def test_a_weights_term_that_does_not_apply_contributes_zero(na_index, term):
    result = optimise(na_index, [LONG, SHORT, EMBED, VECTOR_OFFERING],
                      Objective(weights={term: 1, PARAMS: 1}))

    assert result.status == "answered"
    assert result.missing == ()
    assert result.not_applicable == ()
    rows = {row.candidate_id: row for row in result.results}
    for cid, params in ((EMBED, 0.3), (VECTOR_OFFERING, 0.5)):
        row = rows[cid]
        output = row.contributions[0]
        assert output.not_applicable is True
        assert (output.raw_value, output.value, output.interval) == (None, 0.0, (0.0, 0.0))
        assert row.contributions[1].not_applicable is False
        assert isinstance(row.score, float)
        assert row.score == pytest.approx((params - 0.3) / (70 - 0.3))
        assert row.score_interval == (row.score, row.score)
        assert "missing_objective_value" not in row.warnings
    assert rows[LONG].contributions[0].not_applicable is False


@pytest.mark.parametrize("term", [OUTPUT, f"-{OUTPUT}"])
def test_a_row_no_weights_term_applies_to_scores_zero_and_is_ranked(na_index, term):
    result = optimise(na_index, [LONG, SHORT, EMBED], Objective(weights={term: 1}))
    alone = optimise(na_index, [EMBED, VECTOR_OFFERING], Objective(weights={term: 1}))

    assert result.status == "answered"
    assert EMBED in ids(result)
    assert {row.candidate_id: row.score for row in result.results}[EMBED] == 0.0
    assert alone.status == "answered"
    assert ids(alone) == [EMBED, VECTOR_OFFERING]
    assert [row.score for row in alone.results] == [0.0, 0.0]
    assert all(row.warnings == () for row in alone.results)


def test_a_term_that_does_not_apply_beside_a_missing_one_leaves_the_row_incomplete(na_index):
    result = optimise(na_index, [LONG, EMBED], Objective(weights={OUTPUT: 1, EXPERTS: 1}))

    assert result.status == "partial"
    assert ids(result) == [LONG, EMBED]
    assert result.missing == (EMBED,)
    assert result.unknown == {EMBED: (EXPERTS,)}
    row = result.results[1]
    assert row.score is None
    assert row.warnings == ("missing_objective_value",)


def test_pareto_treats_a_dimension_that_does_not_apply_as_worst(na_index):
    # Equal context windows: only the output cap separates the short model from the
    # embedding model, and the short model's cap normalises to the floor, 0.0.
    result = optimise(na_index, [LONG, SHORT, EMBED],
                      Objective(pareto=[OUTPUT, f"-{CONTEXT}"]))

    assert ids(result) == [LONG]
    assert result.dominance == {SHORT: (LONG,), EMBED: (LONG, SHORT)}
    assert result.missing == ()
    assert result.not_applicable == ()


def test_pareto_counts_the_penalty_between_rows_a_dimension_does_not_apply_to(na_index):
    # Neither dimension applies to either embedding model: only the soft penalty separates them.
    result = optimise(na_index, [EMBED, EMBED_TWO], Objective(pareto=[OUTPUT, TOOLS]),
                      penalties={EMBED: {"rule": 1.1}})

    assert ids(result) == [EMBED_TWO]
    assert result.dominance == {EMBED: (EMBED_TWO,)}
    assert result.not_applicable == ()


def test_pareto_keeps_a_row_best_on_another_dimension(na_index):
    result = optimise(na_index, [LONG, SHORT, EMBED, VECTOR_OFFERING],
                      Objective(pareto=[OUTPUT, f"-{PARAMS}"]))

    assert ids(result) == [EMBED, LONG, SHORT]
    assert result.dominance == {VECTOR_OFFERING: (EMBED,)}
    (output,) = [part for part in result.results[0].contributions if part.dimension == OUTPUT]
    assert output.not_applicable is True
    assert output.value is None


def test_a_row_that_does_not_apply_stays_out_of_the_normalisation_range(na_index):
    objective = Objective(weights={OUTPUT: 1})
    without = optimise(na_index, [LONG, SHORT], objective)
    with_row = optimise(na_index, [LONG, SHORT, EMBED], objective)

    for result in (without, with_row):
        norm = result.results[0].contributions[0].normalisation
        assert (norm.minimum, norm.maximum) == (4000, 8000)
    scores = {row.candidate_id: row.score for row in with_row.results}
    assert scores[LONG] == without.results[0].score
    assert scores[SHORT] == without.results[1].score


def test_a_preference_that_does_not_apply_earns_nothing_without_a_warning(na_index):
    result = optimise(na_index, [LONG, SHORT, EMBED, VECTOR_OFFERING],
                      Objective(weights={TOOLS: {"prefer": True, "weight": 0.5}}))

    assert result.status == "answered"
    assert result.missing == ()
    rows = {row.candidate_id: row for row in result.results}
    for cid in (EMBED, VECTOR_OFFERING):
        part = rows[cid].contributions[0]
        assert (part.preference_status, part.value) == ("not_applicable", 0.0)
        assert part.not_applicable is True
        assert part.raw_value is None
        assert part.sources == ()
        assert rows[cid].score == 0.0
        assert "unknown_preference_value" not in rows[cid].warnings
    assert rows[LONG].contributions[0].preference_status == "satisfied"
    assert rows[SHORT].contributions[0].preference_status == "not_satisfied"


# ── the engine around the optimiser ──

def _na_decide(index, where: list[str], optimize: dict):
    spec = parse_spec({"spec_version": 1, "where": where, "optimize": optimize},
                      facets=registry_facet)
    return decide(spec, index, facets=registry_facet)


def test_a_row_the_objective_removed_is_neither_ranked_nor_may_qualify(na_index):
    stage, objective_unknown = split_missing(optimise(
        na_index, [LONG, QUIET, EMBED], Objective(max=OUTPUT)))
    assert ids(stage) == [LONG]
    assert objective_unknown == {QUIET: [OUTPUT]}

    decision = _na_decide(na_index, [], {"max": OUTPUT})
    ranked = {row.offering.model for row in decision.results}
    assert ranked == {LONG, SHORT}
    assert [row.model for row in decision.may_qualify] == [QUIET]
    assert NOT_COLLECTED_WARNING not in decision.warnings


def test_an_objective_that_applies_to_no_remaining_model_says_so(na_index):
    # With a class condition keeping only the embedding model, no relaxable removal
    # admits a rankable model.
    decision = _na_decide(na_index, ["model.class = vectoriser", f"{PARAMS} < 0.4", f"{PARAMS} > 0.25"],
                          {"max": OUTPUT})

    assert decision.status == "no_feasible"
    assert decision.results == []
    assert decision.may_qualify == []
    assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
    assert NOT_COLLECTED_WARNING not in decision.warnings

    # Without the class condition, dropping the upper cap admits rankable models (MODEL-652).
    relaxable = _na_decide(na_index, [f"{PARAMS} < 0.4", f"{PARAMS} > 0.25"], {"max": OUTPUT})
    assert relaxable.status == "no_feasible"
    assert relaxable.relax == [f"{PARAMS} < 0.4"]
    assert NOT_COLLECTED_WARNING not in relaxable.warnings


def test_data_not_collected_counts_only_the_rows_missing_a_value(na_index):
    decision = _na_decide(na_index, [f"{PARAMS} < 1"], {"max": OUTPUT})

    assert decision.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in decision.warnings
    assert decision._uncollected == (OUTPUT,)
    assert [row.model for row in decision.may_qualify] == [QUIET]
    assert decision.relax == [
        "no model that meets the requirements has a value for " + OUTPUT
    ]
