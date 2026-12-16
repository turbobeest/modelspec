"""Relaxation never changes what the question is about (MODEL-153).

Recall Q10 asks for a chat model at no more than $0.20 per million input
tokens. Nothing in the lineup is that cheap, and the engine's `relax` said to
drop `model.class = text-generator`, because the one model under the cap is a
decider. The page offered it as a one-click button, which would have answered
a different question.

`relax` still names the fewest conditions whose removal gives a feasible
answer, but never the class or a condition on a requested capability domain,
and among equally few it prefers a numeric cap or floor. `relax_to` (contract
1.5) states for each numeric cap or floor the smallest change that admits a
model: the relaxed condition, the new threshold and its unit.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from decision.contract import CONTRACT_VERSION, Decision, parse_spec
from decision.engine import decide
from decision.optimise import NO_APPLICABLE_OBJECTIVE
from decision.registry import facet as facets
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from tests.snapshot_records import SOURCES, evidence, fact, model, offering

ARENA = "arena_elo_overall"
Q10 = Path(__file__).resolve().parent / "recall" / "specs" / "Q10.yaml"


def member(mid: str, cls: str, *, context: int = 200_000):
    return model(mid, facts=[
        fact("model", mid, "model.class", cls),
        fact("model", mid, "model.context_window", context),
        fact("model", mid, "model.weights_openness", "closed_weights"),
    ])


def q10_snapshot():
    """Q10's shape: generators all over the cap, one decider under it."""
    built = build_snapshot(
        SnapshotInputs(
            models=[member("lab/cheap-chat", "text-generator"),
                    member("lab/dear-chat", "text-generator"),
                    member("lab/judge", "decider")],
            offerings=[offering("lab/cheap-chat", price=2.0),
                       offering("lab/dear-chat", price=10.0),
                       offering("lab/judge", price=0.1)],
            evidence=[evidence("lab/cheap-chat", ARENA, 1400.0),
                      evidence("lab/dear-chat", ARENA, 1450.0),
                      evidence("lab/judge", ARENA, 1300.0)],
            sources=SOURCES,
            benchmark_domains={ARENA: [("chat_preference", "direct")]},
        ),
        gate=False,
        as_of=date(2026, 9, 25),
    )
    return load_built_snapshot(built, include_archive=True, source="relaxation test build")


def q10(explain: str = "none"):
    spec = parse_spec(Q10.read_text(encoding="utf-8"), facets=facets)
    return spec.model_copy(update={"explain": explain})


def test_q10_never_suggests_dropping_the_class():
    decision = decide(q10(), q10_snapshot(), facets=facets)
    assert decision.status == "no_feasible"
    assert "model.class = text-generator" not in decision.relax
    assert decision.relax == ["offering.price.input <= 0.2"]


def test_q10_states_the_smallest_price_change_in_real_units():
    decision = decide(q10(), q10_snapshot(), facets=facets)
    assert [r.model_dump() for r in decision.relax_to] == [{
        "condition": "offering.price.input <= 0.2",
        "relaxed": "offering.price.input <= 2",
        "facet": "offering.price.input",
        "value": 2.0,
        "unit": "usd_per_1m_tokens",
        "admits": 1,
    }]


def test_the_smallest_change_admits_only_what_it_must():
    """A floor lowers to the best value that fails it, not further."""
    snapshot = q10_snapshot()
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = text-generator", f"{ARENA} >= 1500"],
        "optimize": {"max": ARENA},
    }, facets=facets)
    decision = decide(spec, snapshot, facets=facets)
    assert decision.relax == [f"{ARENA} >= 1500"]
    [floor] = decision.relax_to
    assert (floor.relaxed, floor.value, floor.admits) == (f"{ARENA} >= 1450", 1450.0, 1)


def test_relax_to_counts_distinct_models_when_one_model_has_two_offerings():
    built = build_snapshot(
        SnapshotInputs(
            models=[
                member("lab/cheap-chat", "text-generator"),
                member("lab/dear-chat", "text-generator"),
            ],
            offerings=[
                offering("lab/cheap-chat", provider="alpha", price=2.0),
                offering("lab/cheap-chat", provider="beta", price=2.0),
                offering("lab/dear-chat", price=10.0),
            ],
            evidence=[
                evidence("lab/cheap-chat", ARENA, 1400.0),
                evidence("lab/dear-chat", ARENA, 1450.0),
            ],
            sources=SOURCES,
            benchmark_domains={ARENA: [("chat_preference", "direct")]},
        ),
        gate=False,
        as_of=date(2026, 9, 25),
    )
    snapshot = load_built_snapshot(built, include_archive=True, source="relaxation test build")
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = text-generator", "offering.price.input <= 0.2"],
        "optimize": {"max": ARENA},
    }, facets=facets)
    decision = decide(spec, snapshot, facets=facets)
    [change] = decision.relax_to
    assert change.relaxed == "offering.price.input <= 2"
    assert change.value == 2.0
    assert change.admits == 1


def test_when_only_the_class_would_admit_a_model_relax_says_why_instead():
    snapshot = q10_snapshot()
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = vectoriser"],
        "optimize": {"max": ARENA},
    }, facets=facets)
    decision = decide(spec, snapshot, facets=facets)
    assert decision.status == "no_feasible"
    assert all("model.class" not in r for r in decision.relax)
    assert decision.relax  # the contract requires a reason when nothing can be dropped
    assert decision.relax_to == []


def test_an_answered_decision_suggests_nothing():
    snapshot = q10_snapshot()
    spec = parse_spec({
        "spec_version": 1,
        "where": ["model.class = text-generator"],
        "optimize": {"max": ARENA},
    }, facets=facets)
    decision = decide(spec, snapshot, facets=facets)
    assert decision.status != "no_feasible"
    assert decision.relax == [] and decision.relax_to == []


def test_relax_to_remains_in_the_current_contract():
    assert CONTRACT_VERSION == "3.0"


def _counted_apply(monkeypatch):
    from decision import relax

    original = relax.apply
    calls = {"n": 0}

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(relax, "apply", counted)
    return calls


def test_duplicate_gates_stay_within_a_quadratic_filter_budget(monkeypatch):
    from decision import relax
    from decision.resolve import resolve
    from tests.snapshot_records import loaded_index

    count = 12
    where = ["model.context_window >= 100"] * count
    index = loaded_index({"lab/a": {"model.context_window": 1}})
    resolved = resolve(parse_spec({
        "spec_version": 1,
        "where": where,
        "optimize": {"max": "model.context_window"},
        "explain": "full",
    }, facets=facets), facets=facets)
    calls = _counted_apply(monkeypatch)
    assert relax.fewest(resolved, index, frozenset()) == where
    assert calls["n"] <= count * count


def test_distinct_gates_stay_within_a_quadratic_filter_budget(monkeypatch):
    from decision import relax
    from decision.resolve import resolve
    from tests.snapshot_records import loaded_index

    count = 12
    where = [f"model.context_window >= {100 + i}" for i in range(count)]
    index = loaded_index({"lab/a": {"model.context_window": 1}})
    resolved = resolve(parse_spec({
        "spec_version": 1,
        "where": where,
        "optimize": {"max": "model.context_window"},
        "explain": "none",
    }, facets=facets), facets=facets)
    calls = _counted_apply(monkeypatch)
    assert relax.fewest(resolved, index, frozenset()) == where
    assert calls["n"] <= count * count


def test_a_best_margin_does_not_change_which_gate_is_fewest():
    from decision import relax
    from decision.resolve import resolve
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/high": {"model.context_window": 50},
        "lab/low": {"model.context_window": 10},
    })
    resolved = resolve(parse_spec({
        "spec_version": 1,
        "where": ["model.context_window >= 100", "model.context_window >= best(0)"],
        "optimize": {"max": "model.context_window"},
        "explain": "none",
    }, facets=facets), facets=facets)
    assert relax.fewest(resolved, index, frozenset()) == ["model.context_window >= 100"]


def test_a_best_gate_outside_the_relaxation_returns_the_other_gate():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {"model.context_window": 8000, "model.max_output_tokens": 100},
        "lab/b": {"model.context_window": 1000, "model.max_output_tokens": 50},
    })
    where = ["model.context_window >= best(0)", "model.max_output_tokens >= 1000"]
    resolved = _resolved(where)
    assert relax.fewest(resolved, index, frozenset({"model.context_window"})) == [
        "model.max_output_tokens >= 1000",
    ]


def test_a_best_gate_on_a_requested_domain_stays_a_decision():
    snapshot = q10_snapshot()
    wheres = (
        ["offering.price.input <= 0.01", "chat_preference >= best(0)"],
        [
            "model.class = text-generator",
            "offering.price.input <= 0.20",
            "chat_preference >= best(0)",
        ],
        [
            "model.class = text-generator",
            "offering.price.input <= 0.20",
            "chat_preference >= best(0.5)",
            "model.context_window >= best(0)",
        ],
    )
    for where in wheres:
        spec = parse_spec({
            "spec_version": 1,
            "task_type": "analysis",
            "capabilities": {"chat_preference": "required"},
            "where": where,
            "optimize": {"max": "arena_elo_overall @independent"},
            "explain": "full",
        }, facets=facets)
        decision = decide(spec, snapshot, facets=facets)
        text = json.dumps(decision.model_dump(mode="json"), allow_nan=False)
        restored = Decision.model_validate_json(text)
        assert restored.status == "no_feasible"
        assert restored.relax == ["no complete objective values"]


def test_equally_few_relaxations_prefer_a_numeric_cap():
    from decision import relax
    from decision.resolve import resolve
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/wide": {"model.context_window": 200, "licence.commercial_use": "prohibited"},
        "lab/permitted": {"model.context_window": 10, "licence.commercial_use": "permitted"},
    })
    where = ["model.context_window >= 100", "licence.commercial_use = permitted"]
    resolved = resolve(parse_spec({
        "spec_version": 1,
        "where": where,
        "optimize": {"max": "model.context_window"},
        "explain": "none",
    }, facets=facets), facets=facets)
    assert relax.fewest(resolved, index, frozenset()) == ["model.context_window >= 100"]


def _resolved(where):
    from decision.resolve import resolve

    return resolve(parse_spec({
        "spec_version": 1,
        "where": where,
        "optimize": {"max": "model.context_window"},
        "explain": "none",
    }, facets=facets), facets=facets)


def _per_index(resolved, snapshot, domains=frozenset()) -> list[str]:
    """The old search: size ascending, caps first, then index order."""
    from itertools import combinations

    from decision.contract import render_condition
    from decision.filter import apply
    from decision.relax import _cap_or_floor, _relaxable
    from decision.resolve import without

    conditions = resolved.conditions
    hard = _relaxable(resolved, domains)
    for size in range(1, len(hard) + 1):
        groups = sorted(
            combinations(hard, size),
            key=lambda group: -sum(_cap_or_floor(conditions[index]) for index in group),
        )
        for dropped in groups:
            if apply(without(resolved, dropped), snapshot).feasible:
                return [render_condition(conditions[index]) for index in dropped]
    return []


@pytest.mark.parametrize("count", [12, 14, 16])
def test_caps_with_a_best_margin_stay_within_the_filter_budget(count, monkeypatch):
    from decision import relax
    from tests.snapshot_records import loaded_index

    where = [f"model.context_window >= {100 + i}" for i in range(count)]
    where.append("model.context_window >= best(0)")
    index = loaded_index({"lab/a": {"model.context_window": 1}})
    calls = _counted_apply(monkeypatch)
    assert relax.fewest(_resolved(where), index, frozenset()) == where[:-1]
    assert calls["n"] <= 32


def _many_blocking_sets(copies: int):
    from tests.snapshot_records import loaded_index

    levels = (500, 1500, 2500, 3500, 4500, 5500, 6500, 7500)
    floors = (1000, 2000, 3000, 4000, 5000, 6000, 7000)
    rows = {
        f"lab/m{i}{j}": {"model.context_window": ctx, "model.max_output_tokens": out}
        for i, ctx in enumerate(levels)
        for j, out in enumerate(levels)
        if not (ctx == levels[-1] and out == levels[-1])
    }
    base = list(rows.items())
    extra = 0
    while len(rows) < copies:
        for key, value in base:
            if len(rows) >= copies:
                break
            rows[f"lab/e{extra}"] = value
            extra += 1
    where = [f"model.context_window >= {bound}" for bound in floors]
    where += [f"model.max_output_tokens >= {bound}" for bound in floors]
    where.append("model.max_output_tokens >= best(10000)")
    return where, loaded_index(rows)


@pytest.mark.parametrize("copies", [63, 120])
def test_one_gate_among_many_blocking_sets_stays_inside_a_fixed_bound(copies, monkeypatch):
    from decision import relax
    from decision.filter import _has_best
    from decision.relax import _candidate_blocks, _equivalent_groups, _relaxable

    where, index = _many_blocking_sets(copies)
    resolved = _resolved(where)
    hard = _relaxable(resolved, frozenset())
    groups = [
        group for group in _equivalent_groups(resolved.conditions, hard)
        if not _has_best(resolved.conditions[group[0]])
    ]
    blocking = {
        indexes
        for indexes, _bit in _candidate_blocks(
            resolved, index, resolved.conditions, hard, groups,
        )
    }
    assert len(blocking) >= 63
    calls = _counted_apply(monkeypatch)
    assert relax.fewest(resolved, index, frozenset()) == ["model.context_window >= 7000"]
    assert calls["n"] <= 8


def test_a_feasible_duplicate_gate_drops_one_copy():
    from decision import relax
    from tests.snapshot_records import loaded_index

    where = ["model.context_window >= 1", "model.context_window >= 1"]
    index = loaded_index({"lab/a": {"model.context_window": 100}})
    assert relax.fewest(_resolved(where), index, frozenset()) == ["model.context_window >= 1"]


def test_a_feasible_tie_prefers_the_numeric_cap():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/wide": {
            "model.context_window": 200,
            "licence.commercial_use": "permitted",
        },
    })
    where = ["licence.commercial_use = permitted", "model.context_window >= 10"]
    assert relax.fewest(_resolved(where), index, frozenset()) == ["model.context_window >= 10"]


def test_a_negated_best_gate_matches_the_per_index_search():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {"model.context_window": 100, "licence.commercial_use": "permitted"},
        "lab/b": {"model.context_window": 40, "licence.commercial_use": "prohibited"},
    })
    specs = (
        ["model.context_window <= 50", "not(model.context_window >= best(30))"],
        ["not(model.context_window >= best(30))", "model.context_window <= 50"],
        [
            "model.context_window <= 50",
            "any(not(model.context_window >= best(30)); licence.commercial_use = permitted)",
        ],
    )
    for where in specs:
        resolved = _resolved(where)
        assert relax.fewest(resolved, index, frozenset()) == _per_index(resolved, index)


def test_a_negated_best_gate_on_a_requested_domain_matches_the_per_index_search():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {"model.context_window": 100, "model.max_output_tokens": 30},
        "lab/b": {"model.context_window": 40, "model.max_output_tokens": 90},
        "lab/c": {"model.context_window": 70, "model.max_output_tokens": 60},
    })
    domains = frozenset({"model.context_window"})
    positive = (
        (
            [
                "model.max_output_tokens >= best(0)",
                "model.context_window >= best(10)",
                "model.max_output_tokens >= 80",
            ],
            ["model.max_output_tokens >= best(0.0)"],
        ),
        (
            [
                "any(model.context_window >= best(0); model.max_output_tokens <= 40)",
                "model.max_output_tokens >= best(10)",
                "model.max_output_tokens >= 80",
            ],
            ["model.max_output_tokens >= best(10.0)"],
        ),
    )
    for where, literal in positive:
        resolved = _resolved(where)
        answer = relax.fewest(resolved, index, domains)
        assert answer == _per_index(resolved, index, domains)
        assert answer == literal
    negated = (
        (
            [
                "model.max_output_tokens >= best(0)",
                "not(model.context_window >= best(10))",
                "model.max_output_tokens >= 80",
            ],
            ["model.max_output_tokens >= 80"],
        ),
        (
            [
                "any(not(model.context_window >= best(0)); model.max_output_tokens <= 40)",
                "model.max_output_tokens >= best(10)",
                "model.max_output_tokens >= 80",
            ],
            ["model.max_output_tokens >= 80"],
        ),
    )
    got = []
    oracle = []
    literals = []
    for where, literal in negated:
        resolved = _resolved(where)
        got.append(relax.fewest(resolved, index, domains))
        oracle.append(_per_index(resolved, index, domains))
        literals.append(literal)
    assert got == oracle
    assert got == literals


def test_not_around_any_best_matches_the_per_index_search():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {
            "model.context_window": 100,
            "model.max_output_tokens": 30,
            "licence.commercial_use": "permitted",
        },
        "lab/b": {
            "model.context_window": 40,
            "model.max_output_tokens": 90,
            "licence.commercial_use": "prohibited",
        },
    })
    where = [
        "not(any(model.max_output_tokens >= best(0); model.context_window <= 30))",
        "not(any(model.max_output_tokens >= best(0); model.context_window <= 30))",
        "model.max_output_tokens <= 40",
    ]
    resolved = _resolved(where)
    answer = relax.fewest(resolved, index, frozenset())
    assert answer == _per_index(resolved, index)
    assert answer == ["model.max_output_tokens <= 40"]


def test_a_confirmed_relaxation_is_kept_when_a_later_set_is_larger():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {"model.context_window": 200, "model.max_output_tokens": 10},
        "lab/b": {"model.context_window": 180, "model.max_output_tokens": 90},
        "lab/c": {"model.context_window": 50, "model.max_output_tokens": 95},
        "lab/d": {"model.context_window": 40, "model.max_output_tokens": 20},
    })
    where = [
        "model.max_output_tokens >= best(0)",
        "model.context_window >= 90",
        "model.context_window >= best(0)",
    ]
    domains = frozenset({"model.max_output_tokens"})
    resolved = _resolved(where)
    answer = relax.fewest(resolved, index, domains)
    assert answer == _per_index(resolved, index, domains)
    assert answer == ["model.context_window >= best(0.0)"]


def test_a_requested_domain_best_gate_is_left_out_of_the_anchor():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {"model.context_window": 200, "model.max_output_tokens": 10},
        "lab/b": {"model.context_window": 180, "model.max_output_tokens": 90},
        "lab/c": {"model.context_window": 50, "model.max_output_tokens": 95},
        "lab/d": {"model.context_window": 40, "model.max_output_tokens": 20},
    })
    where = [
        "model.max_output_tokens >= best(40)",
        "model.context_window >= best(0)",
        "model.context_window >= best(40)",
        "model.max_output_tokens >= best(40)",
    ]
    domains = frozenset({"model.max_output_tokens"})
    resolved = _resolved(where)
    answer = relax.fewest(resolved, index, domains)
    assert answer == _per_index(resolved, index, domains)
    assert answer == ["model.context_window >= best(0.0)"]


def test_relaxable_best_gates_are_left_out_of_their_own_anchor():
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {
            "model.context_window": 100,
            "model.max_output_tokens": 30,
            "licence.commercial_use": "permitted",
        },
        "lab/b": {
            "model.context_window": 40,
            "model.max_output_tokens": 90,
            "licence.commercial_use": "prohibited",
        },
        "lab/c": {
            "model.context_window": 70,
            "model.max_output_tokens": 60,
            "licence.commercial_use": "permitted",
        },
    })
    where = [
        "licence.commercial_use = permitted",
        "model.max_output_tokens >= best(10)",
        "model.context_window >= best(10)",
    ]
    domains = frozenset({"licence.commercial_use"})
    resolved = _resolved(where)
    answer = relax.fewest(resolved, index, domains)
    assert answer == _per_index(resolved, index, domains)
    assert answer == ["model.max_output_tokens >= best(10.0)"]


def test_an_empty_proposal_still_searches_within_a_fixed_call_count(monkeypatch):
    from decision import relax
    from tests.snapshot_records import loaded_index

    index = loaded_index({
        "lab/a": {
            "model.context_window": 100,
            "model.max_output_tokens": 30,
            "licence.commercial_use": "permitted",
        },
        "lab/b": {
            "model.context_window": 40,
            "model.max_output_tokens": 90,
            "licence.commercial_use": "prohibited",
        },
    })
    where = [
        "all(model.context_window >= best(0); model.max_output_tokens >= 40)",
        "model.context_window >= 150",
        "model.lifecycle = retired",
        "model.max_output_tokens >= best(10)",
    ]
    domains = frozenset({"model.max_output_tokens"})
    resolved = _resolved(where)
    calls = _counted_apply(monkeypatch)
    answer = relax.fewest(resolved, index, domains)
    assert answer == _per_index(resolved, index, domains)
    assert answer == []
    assert calls["n"] == 5


_GENERATED_POOL = (
    "model.context_window >= 50",
    "model.context_window >= 80",
    "model.context_window >= 150",
    "model.context_window <= 30",
    "model.context_window <= 90",
    "model.context_window <= 200",
    "model.max_output_tokens >= 40",
    "model.max_output_tokens >= 80",
    "model.max_output_tokens <= 40",
    "model.max_output_tokens <= 90",
    "licence.commercial_use = permitted",
    "licence.commercial_use = prohibited",
    "model.context_window >= best(0)",
    "model.context_window >= best(10)",
    "model.context_window >= best(40)",
    "model.max_output_tokens >= best(0)",
    "model.max_output_tokens >= best(10)",
    "model.max_output_tokens >= best(40)",
    "not(model.context_window >= best(0))",
    "not(model.context_window >= best(30))",
    "not(model.max_output_tokens >= best(0))",
    "not(model.max_output_tokens >= best(10))",
    "not(model.max_output_tokens >= best(40))",
    "any(not(model.context_window >= best(0)); model.context_window <= 30)",
    "any(not(model.max_output_tokens >= best(0)); model.max_output_tokens <= 40)",
    "not(any(model.context_window >= best(0); model.max_output_tokens <= 30))",
    "not(any(model.max_output_tokens >= best(0); model.context_window <= 30))",
    "not(any(model.context_window >= best(10); model.max_output_tokens >= 80))",
    "not(any(model.max_output_tokens >= best(10); model.context_window >= 50))",
)


def _draw_domain_best(rng, negated):
    """A best gate on a requested domain beside one relaxable best gate."""
    facet, other = rng.choice((
        ("model.context_window", "model.max_output_tokens"),
        ("model.max_output_tokens", "model.context_window"),
    ))
    gate = f"{facet} >= best({rng.choice(('0', '10', '40'))})"
    if negated:
        gate = f"not({gate})"
    where = [gate, f"{other} >= best({rng.choice(('0', '10', '40'))})"]
    if rng.random() < 0.5:
        where.append(rng.choice(_GENERATED_POOL))
    if len(where) < 4 and rng.random() < 0.3:
        where.append(rng.choice(where))
    return where, frozenset({facet})


def _draw_licence_requested(rng):
    """A licence gate, with that facet as the requested domain."""
    pool = (
        "model.context_window >= 50",
        "model.context_window >= 80",
        "model.context_window >= 150",
        "model.context_window <= 30",
        "model.context_window <= 90",
        "model.context_window <= 200",
        "licence.commercial_use = permitted",
        "licence.commercial_use = prohibited",
        "model.context_window >= best(0)",
        "model.context_window >= best(10)",
        "model.context_window >= best(40)",
        "not(model.context_window >= best(0))",
        "not(model.context_window >= best(30))",
        "any(not(model.context_window >= best(0)); model.context_window <= 30)",
    )
    count = rng.randint(1, 4)
    extra = [rng.choice(pool) for _ in range(count)]
    if rng.random() < 0.4:
        extra.append(rng.choice(extra))
    return ["licence.commercial_use = permitted", *extra], frozenset({"licence.commercial_use"})


def _draw_generated(rng):
    """At most four gates. The draw covers numeric facets, ``not(any(best))`` and a licence request."""
    roll = rng.randrange(12)
    if roll < 2:
        return _draw_licence_requested(rng)
    if roll < 4:
        return _draw_domain_best(rng, negated=False)
    if roll < 6:
        return _draw_domain_best(rng, negated=True)
    if roll < 8:
        facet, other, bound = rng.choice((
            ("model.context_window", "model.max_output_tokens", "30"),
            ("model.max_output_tokens", "model.context_window", "40"),
            ("model.context_window", "model.max_output_tokens", "80"),
            ("model.max_output_tokens", "model.context_window", "50"),
        ))
        margin = rng.choice(("0", "10", "40"))
        where = [f"not(any({facet} >= best({margin}); {other} <= {bound}))"]
        for _ in range(rng.randint(0, 2)):
            where.append(rng.choice(_GENERATED_POOL))
        if len(where) < 4 and rng.random() < 0.4:
            where.append(where[0])
        return where, frozenset()
    count = rng.randint(1, 4)
    where = [rng.choice(_GENERATED_POOL) for _ in range(count)]
    if len(where) < 4 and rng.random() < 0.4:
        where.append(rng.choice(where))
    return where, frozenset()


def _generated_lineups():
    from tests.snapshot_records import loaded_index

    return [
        loaded_index({
            "lab/a": {
                "model.context_window": 100,
                "model.max_output_tokens": 30,
                "licence.commercial_use": "permitted",
            },
            "lab/b": {
                "model.context_window": 40,
                "model.max_output_tokens": 90,
                "licence.commercial_use": "prohibited",
            },
        }),
        loaded_index({
            "lab/a": {
                "model.context_window": 10,
                "model.max_output_tokens": 80,
                "licence.commercial_use": "prohibited",
            },
            "lab/b": {
                "model.context_window": 20,
                "model.max_output_tokens": 15,
                "licence.commercial_use": "prohibited",
            },
        }, lifecycle={"lab/a": "retired"}),
        loaded_index({
            f"lab/w{i}": {
                "model.context_window": 10 + i * 15,
                "model.max_output_tokens": 20 + (23 - i) * 8,
                "licence.commercial_use": "permitted" if i % 2 == 0 else "prohibited",
            }
            for i in range(24)
        }),
    ]


def test_fewest_matches_the_per_index_search_on_generated_cases():
    import random

    from decision import relax

    def check(lineup, where, domains, mismatches):
        resolved = _resolved(where)
        got = relax.fewest(resolved, lineup, domains)
        expected = _per_index(resolved, lineup, domains)
        if got != expected:
            mismatches.append((where, sorted(domains), got, expected))

    rng = random.Random(458)
    mismatches = []
    licence_requested = 0
    pair, retired, wide = _generated_lineups()
    for lineup, count in ((pair, 80), (retired, 80), (wide, 24)):
        for _ in range(count):
            where, domains = _draw_generated(rng)
            if (
                domains == frozenset({"licence.commercial_use"})
                and where[0] == "licence.commercial_use = permitted"
            ):
                licence_requested += 1
            check(lineup, where, domains, mismatches)
    full_where, many = _many_blocking_sets(63)
    cut = full_where[4:7] + full_where[11:]
    for _ in range(8):
        count = rng.randint(1, 3)
        where = [rng.choice(cut) for _ in range(count)]
        check(many, where, frozenset(), mismatches)
    assert mismatches == []
    assert licence_requested > 0


def test_excluded_bits_match_who_the_filter_can_admit():
    from decision.filter import _Run, apply
    from decision.relax import _excluded_bits
    from tests.snapshot_records import loaded_index

    def feasible_ids(index, where):
        resolved = _resolved(where)
        run = _Run(resolved, index)
        retired, structural = _excluded_bits(run)
        feasible = apply(resolved, index).feasible
        bits = 0
        for cid in feasible:
            bits |= 1 << run.pos[cid]
        assert bits & structural == 0
        if resolved.include_retired:
            assert bits & retired == retired & ~structural
        else:
            assert bits & retired == 0
        return set(feasible)

    active = loaded_index({
        "lab/open": {"model.weights_openness": "open_weights", "model.context_window": 10},
        "lab/closed": {"model.weights_openness": "closed_weights", "model.context_window": 10},
    })
    assert feasible_ids(active, []) == {"lab/open"}

    retired = loaded_index({
        "lab/old": {
            "model.weights_openness": "open_weights",
            "model.context_window": 10,
            "model.lifecycle": "retired",
        },
        "lab/open": {"model.weights_openness": "open_weights", "model.context_window": 10},
    }, lifecycle={"lab/old": "retired"})
    assert feasible_ids(retired, []) == {"lab/open"}
    assert feasible_ids(retired, ["model.lifecycle = retired"]) == {"lab/old"}

    closed_retired = loaded_index({
        "lab/old": {
            "model.weights_openness": "closed_weights",
            "model.context_window": 10,
            "model.lifecycle": "retired",
        },
    }, lifecycle={"lab/old": "retired"})
    assert feasible_ids(closed_retired, ["model.lifecycle = retired"]) == set()

    hosted = loaded_index({
        "lab/open": {"model.weights_openness": "open_weights", "model.context_window": 10},
    }, hosted=True)
    admitted = feasible_ids(hosted, [])
    assert "lab/open" not in admitted
    assert any(cid.startswith("sambanova/") for cid in admitted)


def test_equally_small_relaxations_prefer_a_numeric_gate():
    from tests.test_relax_single import _decide, _row, _snapshot

    snapshot = _snapshot([
        _row("lab/a", "text-generator", 1000, fits=["apple_m3_max"]),
        _row("lab/b", "text-generator", 10000, fits=["nvidia_rtx_5090"]),
    ])
    answer = _decide(snapshot, [
        "model.fits_hardware in {apple_m3_max}",
        "model.context_window >= 8000",
    ])
    assert answer.relax == ["model.context_window >= 8000"]


# ── a fact that does not apply (MODEL-639) ──────────────────────────────────

NA_TOOLS = "feature.tool_calling = true"
NA_OUTPUT = "model.max_output_tokens"
NA_WORDS = ("verif", "unknown(")


@pytest.fixture(scope="module")
def na_built(tmp_path_factory):
    from tests.snapshot_records import (
        loaded_inputs,
        not_applicable_inputs,
        not_applicable_registry,
    )

    registry = not_applicable_registry(tmp_path_factory.mktemp("na"))
    return registry, loaded_inputs(not_applicable_inputs(), registry=registry)


@pytest.fixture
def na_index(na_built, monkeypatch):
    from decision import registry as registry_module

    registry, index = na_built
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return index


def na_decide(index, where, optimize, explain="full"):
    return decide(parse_spec({"spec_version": 1, "where": where, "optimize": optimize,
                              "explain": explain, "limit": 10}, facets=facets),
                  index, facets=facets)


def test_a_condition_that_does_not_apply_blocks_its_model_even_under_unknown_pass(na_index):
    from decision.filter import _Run
    from decision.relax import _blocked_bits
    from decision.resolve import resolve

    lenient = f"{NA_TOOLS} unknown(pass)"
    spec = parse_spec({"spec_version": 1, "where": ["model.class = vectoriser", lenient],
                       "optimize": {"min": "offering.price.input"}}, facets=facets)
    run = _Run(resolve(spec), na_index)
    blocked = _blocked_bits(run, resolve(spec).conditions[1])
    assert {cid for cid in run.ids if blocked & 1 << run.pos[cid]} == {
        "lab/beta", "sambanova/lab/beta/global/standard",
        "lab/embed", "sambanova/lab/embed/global/standard"}
    decision = decide(spec, na_index, facets=facets)
    assert decision.status == "no_feasible"
    assert decision.relax == [lenient]


def test_a_cap_on_a_fact_that_does_not_apply_is_offered_only_as_a_drop(na_index):
    cap = f"{NA_OUTPUT} >= 5000"
    decision = na_decide(na_index, ["offering.price.input <= 1", cap],
                         {"min": "offering.price.input"})
    assert decision.status == "no_feasible"
    assert decision.relax == ["offering.price.input <= 1"]
    assert [(item.condition, item.relaxed, item.admits) for item in decision.relax_to] == [
        ("offering.price.input <= 1", "offering.price.input <= 3", 1)]
    assert [(gate.condition, gate.admits) for gate in decision.relax_single.gates] == [
        ("offering.price.input <= 1", 1), (cap, 1)]
    costs = {cost.condition: cost.admits for cost in decision.constraint_costs}
    assert costs == {gate.condition: gate.admits for gate in decision.relax_single.gates}
    assert costs == {"offering.price.input <= 1": 1, cap: 1}
    texts = [*decision.relax, *(item.relaxed for item in decision.relax_to),
             *(gate.condition for gate in decision.relax_single.gates)]
    assert not any(word in text for text in texts for word in NA_WORDS)


def test_no_relaxation_offers_a_change_the_objective_still_cannot_rank(na_index):
    where = ["offering.price.input <= 1", "model.context_window >= 999999"]
    decision = na_decide(na_index, where, {"max": NA_OUTPUT})
    assert decision.status == "no_feasible"
    # Dropping the context floor alone admits only the embedding model, which the
    # objective then removes: only dropping both gives an answer.
    assert decision.relax == where
    assert decision.relax_to == []
    assert decision.relax_single.model_dump() == {
        "status": "none", "gates": [], "together_admits": 2, "question_admits": False}
    assert {cost.condition: cost.admits for cost in decision.constraint_costs} == {
        condition: 0 for condition in where}
    answered = na_decide(na_index, [], {"max": NA_OUTPUT})
    assert answered.status == "answered"
    # Dropping the price cap alone admits the rankable text generators (MODEL-652).
    alone = na_decide(na_index, where[:1], {"max": NA_OUTPUT})
    assert (alone.status, alone.relax) == ("no_feasible", where[:1])
    # Scoped to vectorisers, no relaxable removal admits a rankable model.
    scoped = na_decide(na_index, ["model.class = vectoriser", where[0]], {"max": NA_OUTPUT})
    assert (scoped.status, scoped.relax) == ("no_feasible", [NO_APPLICABLE_OBJECTIVE])


def test_without_the_state_the_same_request_is_relaxed_as_before(na_built):
    from tests.snapshot_records import loaded_inputs, not_applicable_inputs

    shipped = loaded_inputs(not_applicable_inputs())
    where = ["offering.price.input <= 1", "model.context_window >= 999999"]
    decision = na_decide(shipped, where, {"max": NA_OUTPUT})
    assert decision.relax == ["model.context_window >= 999999"]
    assert [(gate.condition, gate.admits) for gate in decision.relax_single.gates] == [
        ("model.context_window >= 999999", 1)]
    assert {cost.condition: cost.admits for cost in decision.constraint_costs} == {
        "offering.price.input <= 1": 0, "model.context_window >= 999999": 1}


def test_binding_constraint_names_the_emptying_condition_only_when_admits_allows_it(na_index):
    from decision.filter import FunnelCount, apply
    from decision.not_applicable import objective_cannot_rank
    from decision.relax import admits_rankable, binding_constraint
    from decision.resolve import resolve

    floor = "model.context_window >= 999999"
    (cond,) = _resolved([floor]).conditions
    funnel = (FunnelCount(cond, 3, 0, 0, 3, 0, 3, 0, 0, 0),)
    assert binding_constraint(funnel, frozenset()) == floor
    asked = []
    assert binding_constraint(funnel, frozenset(),
                              admits=lambda c: asked.append(c) or True) == floor
    assert asked == [cond] and asked[0] is cond
    assert binding_constraint(funnel, frozenset(), admits=lambda c: False) is None

    def named(where):
        spec = parse_spec({"spec_version": 1, "where": where,
                           "optimize": {"max": NA_OUTPUT}}, facets=facets)
        resolved = resolve(spec)
        unrankable = objective_cannot_rank(na_index, spec.optimize)
        assert unrankable
        return binding_constraint(
            apply(resolved, na_index).funnel, frozenset(),
            admits=lambda c: admits_rankable(resolved, na_index, None, unrankable, c))

    # Removing the condition admits only the embedding model: it is refused.
    assert named(["offering.price.input <= 1", "model.context_window >= 999999"]) is None
    # Removing the condition admits nothing: the condition is named.
    assert named(["model.context_window >= 999999", "model.context_window >= 9999999"]) == (
        "model.context_window >= 999999")
