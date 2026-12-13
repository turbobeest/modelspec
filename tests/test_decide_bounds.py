"""Every decide input answers or is refused with invalid_spec, in bounded time (MODEL-661).

A spec past one of the size limits in ``decision.contract`` is refused with the
contract's 400 ``invalid_spec`` naming the path, before anything is built. A
spec inside them answers with strict JSON. The Worker returns the same 400
through ``Default.fetch``; never a 5xx.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import json
import sys
from datetime import date
from time import perf_counter
from types import SimpleNamespace

import pytest

from decision import contract
from decision.contract import (
    MAX_CONDITION_DEPTH,
    MAX_CONDITIONS,
    MAX_LEXICOGRAPHIC_STEPS,
    MAX_SET_VALUES,
    SpecError,
    parse_spec,
)
from decision.registry import facet as facets
from decision.snapshot import build_snapshot, load_snapshot_bytes
from tests.snapshot_records import fact, thirty_models
from tests.test_decide_worker import KEY, _load_service
from tests.test_x402 import _entry_env, _Req, entry  # noqa: F401

#: The worst admitted spec must finish well inside the Worker's one-second budget.
WORST_ADMITTED_SECONDS = 1.0

#: Text a caller sends is parsed as YAML before the spec is checked; a loaded CI
#: runner can take a few tenths of a second on a deep document. The defect these
#: tests guard against took minutes, so text and CLI refusals get the Worker's
#: budget. In-memory refusals keep their tighter ceilings.
YAML_REFUSAL_SECONDS = WORST_ADMITTED_SECONDS


@pytest.fixture(scope="module")
def service():
    return _load_service()


@pytest.fixture(scope="module")
def lineup_bytes() -> bytes:
    """Thirty models, three offerings each, evidence on forty benchmarks and a fitted
    capability, so every path has work to do. Signed, for the Worker."""
    inputs = thirty_models()
    inputs = dataclasses.replace(inputs, benchmark_metadata={
        benchmark: {"direction": "higher_is_better"} for benchmark in inputs.benchmark_domains})
    return build_snapshot(inputs, as_of=date(2026, 9, 25)).to_bytes(key=KEY)


@pytest.fixture(scope="module")
def lineup(lineup_bytes):
    return load_snapshot_bytes(lineup_bytes, key=KEY, include_archive=True, source="bounds test")


@pytest.fixture(scope="module")
def priced_bytes() -> bytes:
    """The thirty models with an output price too, so each offering has a cost per task."""
    inputs = thirty_models()
    offerings = [{**row, "facts": [*row["facts"], fact(
        "offering", f"{row['provider']}/{row['model']}/global/standard",
        "offering.price.output", 9.0, source="src-pricing")]} for row in inputs.offerings]
    return build_snapshot(dataclasses.replace(inputs, offerings=offerings),
                          as_of=date(2026, 9, 25)).to_bytes(key=KEY)


def _strict(text: str | bytes) -> object:
    """``text`` parsed as strict JSON: no Infinity, -Infinity or NaN."""
    def refuse(constant: str) -> None:
        raise AssertionError(f"non-standard JSON constant {constant}")

    return json.loads(text, parse_constant=refuse)


def _spec(**extra) -> dict:
    spec = {"spec_version": 1, "where": [], "optimize": {"max": "model.context_window"},
            "explain": "full"}
    spec.update(extra)
    return spec


def _nested(levels: int, leaf: str) -> str:
    """``leaf`` at ``levels`` deep, alternating all(…) and any(…) groups around it."""
    text = leaf
    for level in range(levels - 1):
        group = "all" if level % 2 else "any"
        text = f"{group}(model.context_window >= {level}; {text})"
    return text


def _nested_mapping(levels: int) -> dict:
    cond: dict = {"facet": "model.context_window", "op": ">=", "value": 2}
    for _ in range(levels - 1):
        cond = {"not": cond}
    return cond


def _set(count: int, start: int = 0) -> str:
    values = ", ".join(str(8000 * (start + i)) for i in range(count))
    return "model.context_window in {" + values + "}"


# Each class refused, at one past its limit, with the path the issue names.
REFUSED = [
    ("compact_nesting_past_the_limit",
     _spec(where=[_nested(MAX_CONDITION_DEPTH + 1, "model.context_window >= 1")]), "where[0]"),
    ("mapping_nesting_past_the_limit",
     _spec(where=[_nested_mapping(MAX_CONDITION_DEPTH + 1)]), "where[0]"),
    ("too_many_top_level_conditions",
     _spec(where=[f"model.context_window >= {i}" for i in range(MAX_CONDITIONS + 1)]), "where"),
    ("too_many_conditions_inside_groups",
     _spec(where=["all(" + "; ".join(f"model.context_window >= {i}"
                                     for i in range(MAX_CONDITIONS - 1)) + ")",
                  "model.context_window >= 1"]), "where"),
    ("a_group_wider_than_a_spec",
     _spec(where=["any(" + "; ".join(f"model.context_window <= {i}"
                                     for i in range(MAX_CONDITIONS + 1)) + ")"]), "where"),
    ("profile_rules_count_with_where",
     _spec(where=[f"model.context_window >= {i}" for i in range(MAX_CONDITIONS // 2 + 1)],
           profile={"profile_version": 1,
                    "rules": [f"model.context_window <= {10**7 + i}"
                              for i in range(MAX_CONDITIONS // 2)]}), "where"),
    ("one_set_past_the_limit", _spec(where=[_set(MAX_SET_VALUES + 1)]), "where"),
    ("sets_together_past_the_limit",
     _spec(where=[_set(MAX_SET_VALUES // 2), _set(MAX_SET_VALUES // 2 + 1, 1000)]), "where"),
    ("too_many_lexicographic_steps",
     _spec(optimize={"lexicographic": [{"max": "model.context_window"}]
                     * (MAX_LEXICOGRAPHIC_STEPS + 1)}), "optimize.lexicographic"),
    ("a_task_token_count_past_the_limit",
     _spec(task_tokens={"input": 7 * 10**310, "output": 1}), "task_tokens.input"),
]

# The largest spec of each shape the limits admit.
ADMITTED = [
    ("deepest_nesting", _spec(where=[_nested(MAX_CONDITION_DEPTH, "model.context_window >= 1")])),
    ("most_conditions",
     _spec(where=[f"model.context_window >= {i}" for i in range(MAX_CONDITIONS)])),
    ("largest_set", _spec(where=[_set(MAX_SET_VALUES)])),
    ("most_lexicographic_steps",
     _spec(optimize={"lexicographic": [{"max": "model.context_window"}]
                     * MAX_LEXICOGRAPHIC_STEPS})),
]


def _names(path: str, paths: list[str]) -> bool:
    """An issue sits at ``path`` or inside it, such as the nested condition too deep."""
    return any(found == path or found.startswith(path + ".") for found in paths)


@pytest.mark.parametrize(("name", "body", "path"), REFUSED, ids=[row[0] for row in REFUSED])
def test_a_spec_past_a_limit_is_invalid_spec(service, lineup, name, body, path) -> None:
    del name
    with pytest.raises(SpecError) as refused:
        parse_spec(body, facets=facets)
    assert _names(path, [issue.path for issue in refused.value.issues])
    status, answer = service.decide(body, lineup)
    assert status == 400
    assert answer["error"]["code"] == "invalid_spec"
    assert _names(path, [issue["path"] for issue in answer["error"]["issues"]])


@pytest.mark.parametrize(("name", "body"), ADMITTED, ids=[row[0] for row in ADMITTED])
def test_a_spec_at_each_limit_still_decides(service, lineup, name, body) -> None:
    del name
    status, answer = service.decide(body, lineup)
    assert status == 200, answer
    json.dumps(answer, allow_nan=False)


@pytest.mark.parametrize("weight", [2.0**600, 1e250, 1.5e308], ids=["2^600", "1e250", "1.5e308"])
def test_a_weight_anywhere_in_the_float_range_answers(service, lineup, weight) -> None:
    """Any finite weight answers, and ranks and bands as the same ratio does."""
    body = _spec(optimize={"weights": {"software_engineering": weight,
                                       "model.context_window": weight / 4}})
    status, answer = service.decide(body, lineup)
    assert status == 200, answer
    json.dumps(answer, allow_nan=False)
    small = _spec(optimize={"weights": {"software_engineering": 4.0,
                                        "model.context_window": 1.0}})
    _, reference = service.decide(small, lineup)
    assert reference["answer"]["kind"] in ("separated", "tied")

    def standing(body):
        return [(row["offering"]["model"], row.get("p_best"), row.get("top3_stability"))
                for row in body["results"]]

    assert standing(answer) == standing(reference)
    assert answer["answer"] == reference["answer"]


@pytest.mark.parametrize("value", [10**320, -(10**320)], ids=["positive", "negative"])
def test_a_whole_number_of_any_size_in_a_condition_answers(service, lineup, value) -> None:
    for where in ([{"facet": "model.context_window", "op": ">=", "value": value}],
                  [f"model.context_window <= {value}"],
                  [{"facet": "model.context_window", "between": [0, abs(value)]}]):
        status, answer = service.decide(_spec(where=where), lineup)
        assert status == 200, answer
        json.dumps(answer, allow_nan=False)


def test_a_token_count_inside_the_limit_answers(service, lineup) -> None:
    status, answer = service.decide(
        _spec(task_tokens={"input": 3 * 10**300, "output": 1},
              where=["offering.cost_per_task <= 0.5"]), lineup)
    assert status == 200, answer
    json.dumps(answer, allow_nan=False)


def _worst_admitted() -> list[tuple[str, dict]]:
    """Specs at every limit at once, shaped to make the relaxations do the most work:
    nothing passes, so each condition is tried away in turn, and every explanation
    is asked for."""
    evidence = [f"bench_{i % 39 + 1:02d} >= {500 + i} @independent" for i in range(MAX_CONDITIONS)]
    per_set = MAX_SET_VALUES // MAX_CONDITIONS
    sets = [_set(per_set, 7 + i * per_set) for i in range(MAX_CONDITIONS)]
    deep = [_nested(MAX_CONDITION_DEPTH, f"bench_{i + 1:02d} >= {700 + i}")
            for i in range(MAX_CONDITIONS // (2 * MAX_CONDITION_DEPTH - 1))]
    lexicographic = {"lexicographic": [{"max": "software_engineering", "within": "5%"}]
                     * (MAX_LEXICOGRAPHIC_STEPS - 1) + [{"min": "offering.cost_per_task"}]}
    return [
        ("evidence_conditions", _spec(where=evidence,
                                      capabilities={"software_engineering": "required"})),
        ("set_conditions", _spec(where=sets)),
        ("nested_conditions", _spec(where=deep)),
        ("lexicographic_with_conditions", _spec(where=evidence[: MAX_CONDITIONS - 1]
                                                + ["model.weights_openness = open_weights"],
                                                optimize=lexicographic)),
    ]


WORST = _worst_admitted()


@pytest.mark.parametrize(("name", "body"), WORST, ids=[row[0] for row in WORST])
def test_the_worst_admitted_spec_finishes_well_under_a_second(service, lineup, name, body) -> None:
    del name
    service.decide(body, lineup)  # warm the snapshot's caches, as a warm isolate holds them
    start = perf_counter()
    status, answer = service.decide(body, lineup)
    elapsed = perf_counter() - start
    assert status == 200, answer
    assert elapsed < WORST_ADMITTED_SECONDS, f"{elapsed:.3f} s"


# The classes the raw size check refuses; a token count is the field's own check.
PRECHECKED = [row for row in REFUSED if row[0] != "a_task_token_count_past_the_limit"]


@pytest.mark.parametrize(("name", "body", "path"), PRECHECKED,
                         ids=[row[0] for row in PRECHECKED])
def test_a_spec_past_a_limit_is_refused_before_anything_is_built(
        monkeypatch, name, body, path) -> None:
    del name
    reached = {"check_facets": 0, "parse_condition": 0}

    def counting(name, real):
        def wrapper(*args, **kwargs):
            reached[name] += 1
            return real(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(contract, "check_facets", counting("check_facets", contract.check_facets))
    monkeypatch.setattr(contract, "parse_condition",
                        counting("parse_condition", contract.parse_condition))
    with pytest.raises(SpecError) as refused:
        parse_spec(body, facets=facets)
    assert _names(path, [issue.path for issue in refused.value.issues])
    assert reached == {"check_facets": 0, "parse_condition": 0}


def test_the_limits_a_spec_passes_are_named_together(service, lineup) -> None:
    """Depth, the first count past its limit and the objective, in one refusal;
    the scan stops at the first count past its limit."""
    body = _spec(where=[_nested(MAX_CONDITION_DEPTH + 1, "model.context_window >= 1"),
                        _set(MAX_SET_VALUES + 1)]
                 + [f"model.context_window >= {i}" for i in range(MAX_CONDITIONS)],
                 optimize={"lexicographic": [{"max": "model.context_window"}]
                           * (MAX_LEXICOGRAPHIC_STEPS + 1)})
    status, answer = service.decide(body, lineup)
    assert status == 400
    paths = sorted(issue["path"] for issue in answer["error"]["issues"])
    assert paths == ["optimize.lexicographic", "where", "where[0]"]


def test_refusing_an_oversized_body_is_fast(service, lineup) -> None:
    """A spec near the body cap, far past the condition limit, is refused quickly."""
    body = _spec(where=[f"model.context_window >= {i}" for i in range(2000)])
    assert len(json.dumps(body)) < 64 * 1024
    start = perf_counter()
    status, _ = service.decide(body, lineup)
    assert status == 400
    assert perf_counter() - start < WORST_ADMITTED_SECONDS


def test_an_engine_error_the_limits_missed_is_invalid_spec(service, lineup, monkeypatch) -> None:
    """The last guard: an admitted spec the engine cannot evaluate is refused, not a 5xx."""
    def overflowing(*args, **kwargs):
        raise OverflowError("synthetic")

    monkeypatch.setattr(service, "run_decision", overflowing)
    status, answer = service.decide(_spec(), lineup)
    assert status == 400
    assert answer["error"]["code"] == "invalid_spec"
    assert answer["error"]["issues"][0]["reason"] == service.UNEVALUABLE_REASON


# ── through the Worker ─────────────────────────────────────────────────────


def _worker(entry, monkeypatch, snapshot_bytes):  # noqa: F811
    bundle = SimpleNamespace(read=lambda path: snapshot_bytes
                             if path == "/api/decision/snapshot.json.gz" else None)
    monkeypatch.setitem(sys.modules, "bundled_data", bundle)
    spec = importlib.util.spec_from_file_location("bounds_decide_entry", entry.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    worker = module.Default()
    worker.env = _entry_env(MODELSPEC_SNAPSHOT_KEY=KEY.decode(), X402_ENABLED="false")
    return worker


WORKER_REFUSED = [row for row in REFUSED if row[0] in {
    "compact_nesting_past_the_limit", "too_many_top_level_conditions",
    "sets_together_past_the_limit", "a_task_token_count_past_the_limit",
}]


@pytest.mark.parametrize(("name", "body", "path"), WORKER_REFUSED,
                         ids=[row[0] for row in WORKER_REFUSED])
def test_the_worker_answers_400_not_5xx(entry, monkeypatch, lineup_bytes,  # noqa: F811
                                         name, body, path) -> None:
    del name
    worker = _worker(entry, monkeypatch, lineup_bytes)
    response = asyncio.run(worker.fetch(_Req("/v1/decide", body)))
    assert response.status == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_spec"
    assert _names(path, [issue["path"] for issue in error["issues"]])


def test_the_worker_answers_a_weight_anywhere_in_the_float_range(
        entry, monkeypatch, lineup_bytes) -> None:  # noqa: F811
    worker = _worker(entry, monkeypatch, lineup_bytes)
    body = {"spec_version": 1, "capabilities": {"software_engineering": "required"},
            "optimize": {"weights": {"software_engineering": 2.0**700,
                                     "model.context_window": 2.0**699}},
            "explain": "full"}
    response = asyncio.run(worker.fetch(_Req("/v1/decide", body)))
    assert response.status == 200, response.body[:300]
    _strict(response.body)


@pytest.mark.parametrize("tokens", [{"input": 10**308, "output": 1},
                                    {"input": 6 * 10**307, "output": 6 * 10**307}],
                         ids=["input", "both"])
def test_the_worker_answers_any_token_count_inside_the_limit_with_strict_json(
        entry, monkeypatch, priced_bytes, tokens) -> None:  # noqa: F811
    """A cost per task too large to compute is unknown; the body stays strict JSON."""
    worker = _worker(entry, monkeypatch, priced_bytes)
    for optimize in ({"min": "offering.cost_per_task"},
                     {"weights": {"-offering.cost_per_task": 1.0, "model.context_window": 1.0}},
                     {"max": "model.context_window"}):
        for where in ([], ["offering.cost_per_task <= 1"]):
            body = _spec(task_tokens=tokens, optimize=optimize, where=where)
            response = asyncio.run(worker.fetch(_Req("/v1/decide", body)))
            assert response.status == 200, response.body[:300]
            _strict(response.body)


# ── shapes only YAML or a mapping can build ────────────────────────────────


def _deep_mapping_text(levels: int) -> str:
    leaf = "{facet: model.context_window, op: '>=', value: 2}"
    return ("spec_version: 1\noptimize: {max: model.context_window}\nwhere:\n  - "
            + "{not: " * (levels - 1) + leaf + "}" * (levels - 1) + "\n")


def _shared_text(levels: int) -> str:
    """A condition whose two children are one anchored node, ``levels`` deep."""
    node = "&n0 {facet: model.context_window, op: '>=', value: 2}"
    for level in range(1, levels):
        node = f"&n{level} {{all: [{node}, *n{level - 1}]}}"
    return "spec_version: 1\noptimize: {max: model.context_window}\nwhere:\n  - " + node + "\n"


def _shared_mapping(levels: int) -> dict:
    node: dict = {"facet": "model.context_window", "op": ">=", "value": 2}
    for _ in range(levels - 1):
        node = {"all": [node, node]}
    return _spec(where=[node])


DEEP_OR_SHARED = [
    ("a_very_deep_mapping", lambda: _spec(where=[_nested_mapping(1500)])),
    ("a_very_deep_yaml_mapping", lambda: _deep_mapping_text(1500)),
    ("shared_nodes_past_the_depth", lambda: _shared_mapping(22)),
    ("shared_yaml_nodes_past_the_depth", lambda: _shared_text(22)),
    ("shared_nodes_inside_the_depth", lambda: _shared_mapping(MAX_CONDITION_DEPTH)),
    ("shared_yaml_nodes_inside_the_depth", lambda: _shared_text(MAX_CONDITION_DEPTH)),
]


@pytest.mark.parametrize(("name", "build"), DEEP_OR_SHARED, ids=[row[0] for row in DEEP_OR_SHARED])
def test_a_deep_or_shared_spec_is_refused_quickly(name, build) -> None:
    ceiling = YAML_REFUSAL_SECONDS if "yaml" in name else 0.2
    raw = build()
    start = perf_counter()
    with pytest.raises(SpecError):
        parse_spec(raw, facets=facets)
    assert perf_counter() - start < ceiling


@pytest.mark.parametrize(("name", "text"), [
    ("deep", _deep_mapping_text(1500)), ("shared", _shared_text(22)),
    ("shared_inside_the_depth", _shared_text(MAX_CONDITION_DEPTH))],
    ids=["deep", "shared", "shared_inside_the_depth"])
def test_the_cli_refuses_a_deep_or_shared_spec_as_invalid_spec(tmp_path, name, text) -> None:
    from typer.testing import CliRunner

    from cli.modelspec import legacy as cli_mod

    del name
    spec = tmp_path / "spec.yaml"
    spec.write_text(text)
    start = perf_counter()
    result = CliRunner().invoke(cli_mod.app, ["decide", str(spec), "--json"])
    assert perf_counter() - start < YAML_REFUSAL_SECONDS
    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["error"]["code"] == "invalid_spec"


# ── wide input from any caller ─────────────────────────────────────────────

WIDE = 100_000

WIDE_SPECS = [
    ("one_group_of_many_compact_leaves", lambda: _spec(where=["any(" + "; ".join(
        f"model.context_window >= {i}" for i in range(WIDE)) + ")"])),
    ("one_compact_set_of_many_values", lambda: _spec(where=[_set(WIDE)])),
    ("many_empty_entries", lambda: _spec(where=[None] * WIDE)),
    ("many_entries_of_another_type", lambda: _spec(where=[7] * WIDE)),
    ("a_tuple_of_many_conditions", lambda: _spec(where=tuple(
        f"model.context_window >= {i}" for i in range(WIDE)))),
    ("a_generator_of_conditions", lambda: _spec(where=(
        f"model.context_window >= {i}" for i in range(WIDE)))),
    ("profile_rules_of_many_empty_entries", lambda: _spec(
        profile={"profile_version": 1, "rules": [None] * WIDE})),
    ("compact_nesting_far_past_the_limit", lambda: _spec(where=[
        "not(" * WIDE + "model.context_window >= 1" + ")" * WIDE])),
]


@pytest.mark.parametrize(("name", "build"), WIDE_SPECS, ids=[row[0] for row in WIDE_SPECS])
def test_a_wide_spec_is_refused_quickly_with_few_issues(name, build) -> None:
    del name
    raw = build()
    start = perf_counter()
    with pytest.raises(SpecError) as refused:
        parse_spec(raw, facets=facets)
    assert perf_counter() - start < 0.1
    assert 1 <= len(refused.value.issues) <= 3


def test_a_tuple_of_conditions_inside_the_limits_still_parses() -> None:
    spec = parse_spec(_spec(where=("model.context_window >= 1", "model.context_window <= 9")),
                      facets=facets)
    assert len(spec.where) == 2


NOT_LISTS = [
    ("where_a_number", _spec(where=1)),
    ("where_a_string", _spec(where="x")),
    ("where_a_boolean", _spec(where=True)),
    ("profile_rules_a_number", _spec(profile={"profile_version": 1, "rules": 1})),
]


@pytest.mark.parametrize(("name", "body"), NOT_LISTS, ids=[row[0] for row in NOT_LISTS])
def test_conditions_that_are_not_a_list_are_invalid_spec(entry, monkeypatch,  # noqa: F811
                                                         lineup_bytes, name, body) -> None:
    del name
    with pytest.raises(SpecError):
        parse_spec(body, facets=facets)
    worker = _worker(entry, monkeypatch, lineup_bytes)
    response = asyncio.run(worker.fetch(_Req("/v1/decide", body)))
    assert response.status == 400, response.body[:300]
    assert _strict(response.body)["error"]["code"] == "invalid_spec"
