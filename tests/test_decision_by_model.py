"""Flat per-result fields, the model-grouped view, and ``why_not`` (MODEL-180).

Gaps 10 and 11 of the CLI-for-agents brief: an agent reads model, offering, cost
and rank from flat fields, and asks "why not X" without searching three lists.
"""

from __future__ import annotations

from datetime import date

import pytest

from decision import registry as registry_module
from decision.contract import Decision, NotApplicableFacet, parse_spec
from decision.engine import decide
from decision.registry import facet as facets
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from decision.why_not import why_not
from tests.snapshot_records import (
    NA_SENTENCE,
    SOURCES,
    embedding_model,
    evidence,
    fact,
    loaded_inputs,
    model,
    not_applicable_inputs,
    not_applicable_registry,
    offering,
    registry_with_not_applicable,
)

# model, context window (None: not published), quality, [(provider, price in, price out)]
LINEUP = [
    ("lab/alpha", 200_000, 92.0, [("fireworks-ai", 3.0, 12.0), ("nvidia-nim", 2.0, 8.0)]),
    ("lab/beta", 128_000, 72.0, [("fireworks-ai", 1.0, 4.0)]),
    ("lab/gamma", 64_000, 88.0, [("fireworks-ai", 2.0, 8.0)]),
    ("lab/delta", None, 80.0, [("fireworks-ai", 2.5, 10.0)]),
]


def built_snapshot():
    models, offerings, rows = [], [], []
    for mid, context, quality, sellers in LINEUP:
        models.append(model(mid, facts=[
            fact("model", mid, "model.class", "text-generator"),
            fact("model", mid, "model.lifecycle", "active"),
            fact("model", mid, "model.context_window", context,
                 state="known" if context is not None else "unknown"),
            fact("model", mid, "model.weights_openness", "closed_weights"),
        ]))
        for provider, price_in, price_out in sellers:
            oid = f"{provider}/{mid}/global/standard"
            offerings.append(offering(mid, provider, facts=[
                fact("offering", oid, "offering.price.input", price_in, source="src-pricing"),
                fact("offering", oid, "offering.price.output", price_out, source="src-pricing"),
            ]))
        rows.append(evidence(mid, "quality", quality))
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, evidence=rows, sources=SOURCES,
                       benchmark_domains={"quality": [("software_engineering", "direct")]}),
        gate=False,
        as_of=date(2026, 9, 28),
    )
    return built


@pytest.fixture(scope="module")
def index():
    return load_built_snapshot(built_snapshot(), include_archive=True, source="by_model test build")


def spec(explain: str = "full", **updates):
    return parse_spec(
        {
            "spec_version": 1,
            "task_type": "refactor",
            "capabilities": {"software_engineering": "required"},
            "task_tokens": {"input": 40000, "output": 4000},
            "where": ["model.class = text-generator", "model.context_window >= 100000"],
            "optimize": {"weights": {"quality": 0.78, "-offering.cost_per_task": 0.22}},
            "explain": explain,
            "limit": 20,
        } | updates,
        facets=facets,
    )


def run(index, explain: str = "full", **updates) -> Decision:
    return decide(spec(explain, **updates), index, facets=facets)


# ── flat fields on each result ─────────────────────────────────────────────


def test_each_offering_result_names_its_model_rank_and_cost(index):
    decision = run(index)
    flat = [
        (r.offering.model, r.offering.provider, r.rank, r.model_rank) for r in decision.results
    ]
    assert flat == [
        ("lab/alpha", "nvidia-nim", 1, 1),
        ("lab/alpha", "fireworks-ai", 2, 1),
        ("lab/beta", "fireworks-ai", 3, 2),
    ]
    assert all(r.model == r.offering.model for r in decision.results)


def test_cost_per_task_is_the_priced_task_and_matches_its_contribution(index):
    decision = run(index)
    # 40k tokens in and 4k out: alpha@nvidia-nim at $2 / $8 per million tokens.
    assert decision.results[0].cost_per_task == pytest.approx(0.08 + 0.032)
    for result in decision.results:
        part = next(c for c in result.contributions if c.dimension == "-offering.cost_per_task")
        assert result.cost_per_task == part.raw_value


def test_the_flat_fields_do_not_depend_on_the_explanation_level(index):
    none = run(index, "none")
    full = run(index, "full")
    assert none.results[0].contributions == []
    assert [(r.model, r.model_rank, r.cost_per_task) for r in none.results] == [
        (r.model, r.model_rank, r.cost_per_task) for r in full.results
    ]


def test_model_rank_counts_models_not_offerings(index):
    decision = run(index)
    ranks = sorted({r.model_rank for r in decision.results})
    assert ranks == list(range(1, len(ranks) + 1))
    assert len(ranks) == 2


# ── by_model ───────────────────────────────────────────────────────────────


def test_by_model_has_one_row_per_model_ranked_then_may_qualify_then_eliminated(index):
    decision = run(index)
    assert [(row.model, row.status, row.rank) for row in decision.by_model] == [
        ("lab/alpha", "ranked", 1),
        ("lab/beta", "ranked", 2),
        ("lab/delta", "may_qualify", None),
        ("lab/gamma", "eliminated", None),
    ]


def test_a_ranked_models_offerings_are_listed_best_first_with_flat_cost(index):
    alpha = run(index).by_model[0]
    assert [(o.offering.provider, o.status, o.rank) for o in alpha.offerings] == [
        ("nvidia-nim", "ranked", 1),
        ("fireworks-ai", "ranked", 2),
    ]
    assert alpha.offerings[0].cost_per_task == pytest.approx(0.112)
    assert alpha.offerings[1].cost_per_task == pytest.approx(0.168)


def test_by_model_says_why_an_offering_is_not_ranked(index):
    rows = {row.model: row for row in run(index).by_model}
    (unknown,) = rows["lab/delta"].offerings
    assert unknown.status == "may_qualify" and unknown.unknown == ["model.context_window"]
    (failed,) = rows["lab/gamma"].offerings
    assert failed.status == "eliminated" and failed.reason.startswith("model.context_window >=")
    assert failed.rank is None


def test_by_model_lists_eliminated_models_only_when_the_explanation_carries_them(index):
    summary = run(index, "summary")
    assert [(row.model, row.status) for row in summary.by_model] == [
        ("lab/alpha", "ranked"), ("lab/beta", "ranked"), ("lab/delta", "may_qualify"),
    ]
    assert run(index, "full").by_model[-1].status == "eliminated"


def test_by_model_agrees_with_results_on_every_model_rank(index):
    decision = run(index)
    by_rank = {row.model: row.rank for row in decision.by_model if row.status == "ranked"}
    assert by_rank == {r.model: r.model_rank for r in decision.results}


# ── why_not ────────────────────────────────────────────────────────────────


def test_why_not_an_eliminated_model_names_the_must_it_failed(index):
    answer = why_not(run(index), "lab/gamma")
    assert answer.verdict == "eliminated"
    assert answer.model_rank is None
    (failed,) = answer.failed
    assert failed.condition.startswith("model.context_window >=")
    assert failed.value == 64_000
    (cost,) = answer.constraint_costs
    assert cost.condition == failed.condition and cost.admits >= 1
    assert "model.context_window" in answer.summary


def test_why_not_a_may_qualify_model_lists_what_is_unknown(index):
    answer = why_not(run(index), "lab/delta")
    assert answer.verdict == "may_qualify"
    assert answer.unknown == ["model.context_window"]
    assert answer.failed == []
    assert "not known" in answer.summary


def test_why_not_a_ranked_model_says_where_it_ranked_and_what_moves_it_up(index):
    decision = run(index)
    answer = why_not(decision, "lab/beta")
    assert answer.verdict == "ranked"
    assert answer.model_rank == 2
    assert [(o.offering.provider, o.rank) for o in answer.offerings] == [("fireworks-ai", 3)]
    assert answer.tipping_points, "beta only takes the top at some weight"
    assert {p.new_top for p in answer.tipping_points} == {"lab/beta"}
    assert "#2" in answer.summary


def test_why_not_the_leader_says_it_is_first(index):
    answer = why_not(run(index), "lab/alpha")
    assert (answer.verdict, answer.model_rank) == ("ranked", 1)
    assert answer.tipping_points == []


def test_why_not_a_model_the_decision_never_saw_says_so(index):
    answer = why_not(run(index), "lab/nowhere")
    assert answer.verdict == "not_in_decision"
    assert "lab/nowhere" in answer.summary


def test_why_not_a_model_cut_by_the_limit_says_the_limit_did_it(index):
    decision = run(index, limit=1)
    assert decision.truncated.models == 1
    answer = why_not(decision, "lab/beta")
    assert answer.verdict == "not_in_decision"
    assert "limit" in answer.summary


def _context_index(contexts, *, hosted):
    models = [
        model(mid, facts=[
            fact(
                "model", mid, "model.context_window", context,
                state="known" if context is not None else "unknown",
            ),
        ])
        for mid, context in contexts.items()
    ]
    offerings = [offering(mid, "p1") for mid in contexts] if hosted else []
    built = build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
        gate=False,
        as_of=date(2026, 10, 1),
    )
    return load_built_snapshot(built, include_archive=True, source="by_model test build")


def _context_decision(index, where, *, own_hardware=False):
    request = {
        "spec_version": 1,
        "where": where,
        "optimize": {"max": "model.context_window"},
        "explain": "full",
    }
    if own_hardware:
        request["access"] = {"kind": "own_hardware"}
    return decide(parse_spec(request, facets=facets), index, facets=facets)


def test_why_not_counts_only_ranked_models():
    decision = _context_decision(
        _context_index(
            {"lab/a": 200_000, "lab/b": 128_000, "lab/c": 64_000, "lab/d": None},
            hosted=True,
        ),
        ["model.context_window >= 100000"],
    )
    assert {row.model: row.status for row in decision.by_model} == {
        "lab/a": "ranked",
        "lab/b": "ranked",
        "lab/c": "eliminated",
        "lab/d": "may_qualify",
    }
    answer = why_not(decision, "lab/b")
    assert answer.model_rank == 2
    assert answer.ranked_models == 2
    assert answer.summary == (
        "lab/b ranked #2 of 2 model(s). No single weight change puts it first."
    )


def test_why_not_keeps_relaxation_cost_for_unverified_governance_must():
    """A suffixed jurisdiction Must still keeps its relaxation cost.

    The own-hardware reach admits no candidate once that Must is removed,
    so the retained cost reports admits 0.
    """
    decision = _context_decision(
        _context_index({"lab/a": 128_000}, hosted=False),
        ["origin.lab_jurisdiction in {US}"],
        own_hardware=True,
    )
    answer = why_not(decision, "lab/a")
    assert [failed.condition for failed in answer.failed] == [
        "origin.lab_jurisdiction in {US}: eliminated: "
        "Lab jurisdiction not verified; unknown(list)",
    ]
    assert [(cost.condition, cost.admits) for cost in answer.constraint_costs] == [
        ("origin.lab_jurisdiction in {US}", 0),
    ]
    assert answer.summary == (
        "lab/a was eliminated: it failed origin.lab_jurisdiction in {US}: eliminated: "
        "Lab jurisdiction not verified; unknown(list). "
        "Relaxing origin.lab_jurisdiction in {US} would admit 0 candidate(s)."
    )


def test_why_not_does_not_extend_tie_to_outside_model():
    decision = _context_decision(
        _context_index(
            {"lab/a": 200_000, "lab/b": 200_000, "lab/c": 64_000},
            hosted=True,
        ),
        [],
    )
    assert decision.answer is not None
    assert decision.answer.kind == "tied"
    assert list(decision.answer.members) == ["lab/a", "lab/b"]
    answer = why_not(decision, "lab/c")
    assert answer.verdict == "ranked"
    assert answer.model_rank == 3
    assert answer.ranked_models == 3
    assert "tied for the answer" not in answer.summary
    assert answer.summary == (
        "lab/c ranked #3 of 3 model(s). No single weight change puts it first."
    )


# ── a fact that does not apply (MODEL-638) ─────────────────────────────────


def test_a_model_its_fact_does_not_apply_to_is_eliminated_with_its_one_offering(tmp_path):
    """Tool calling does not apply to a vectoriser: the embedding model and its one offering
    are both eliminated, as a failed model is, and never may qualify."""
    tools = "feature.tool_calling"
    registry = registry_with_not_applicable(
        tmp_path, {tools: {"vectoriser": "this kind of model returns vectors or scores, "
                                         "not generated text"}})
    index = loaded_inputs(SnapshotInputs(
        models=[model("lab/alpha", facts=[*model("lab/alpha")["facts"],
                                          fact("model", "lab/alpha", tools, True)]),
                embedding_model("lab/embed")],
        offerings=[offering("lab/alpha"), offering("lab/embed")], evidence=[], sources=SOURCES,
    ), registry=registry)
    for where in (["feature.tool_calling = true"], ["feature.tool_calling != true"]):
        decision = _context_decision(index, where)
        rows = {row.model: row for row in decision.by_model}
        assert rows["lab/embed"].status == "eliminated"
        assert [o.status for o in rows["lab/embed"].offerings] == ["eliminated"]
        assert "lab/embed" not in {row.model for row in decision.may_qualify}
        if where == ["feature.tool_calling = true"]:
            assert rows["lab/alpha"].status == "ranked"


# ── the facts that do not apply, on each row (MODEL-639) ─────────────────────

EMBED = "lab/embed"
TOOLS, OUTPUT = "feature.tool_calling", "model.max_output_tokens"


@pytest.fixture(scope="module")
def na_built(tmp_path_factory):
    registry = not_applicable_registry(tmp_path_factory.mktemp("na"))
    return registry, loaded_inputs(not_applicable_inputs(), registry=registry)


@pytest.fixture
def na_index(na_built, monkeypatch):
    registry, index = na_built
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return index


def na_decide(index, level, **request):
    request = {"spec_version": 1, "explain": level, "limit": 10} | request
    return decide(parse_spec(request, facets=facets), index, facets=facets)


@pytest.mark.parametrize("level", ["none", "summary", "full"])
def test_a_row_kept_by_a_soft_condition_lists_the_fact_and_pays_the_failing_penalty(
        na_index, level):
    decision = na_decide(na_index, level, where=["feature.tool_calling = true soft(0.2)"],
                         optimize={"min": "offering.price.input"})
    penalty = {row.model: row.soft_penalty for row in decision.results}
    assert penalty == {EMBED: 0.2, "lab/beta": 0.2, "lab/alpha": 0.0}
    rows = {row.model: row for row in decision.by_model}
    assert [row.status for row in rows.values()] == ["ranked"] * 3
    (embed,) = rows[EMBED].offerings
    assert embed.not_applicable_facets == [NotApplicableFacet(facet=TOOLS, reason=NA_SENTENCE)]
    assert embed.unknown == []
    for model_id in ("lab/alpha", "lab/beta"):
        assert all(not o.not_applicable_facets for o in rows[model_id].offerings)
    if level == "full":
        shown = next(row for row in decision.top if row.offering.model == EMBED)
        assert [item.facet for item in shown.not_applicable_facets] == [TOOLS]


def test_by_model_shows_a_row_the_objective_removed(na_index):
    decision = na_decide(na_index, "full", optimize={"max": "model.max_output_tokens"})
    rows = {row.model: row for row in decision.by_model}
    assert [rows[m].status for m in ("lab/alpha", "lab/beta", EMBED)] == [
        "ranked", "ranked", "eliminated"]
    (embed,) = rows[EMBED].offerings
    assert embed.reason == (
        f"max model.max_output_tokens; Maximum output tokens does not apply to this model: "
        f"{NA_SENTENCE}.")
    assert embed.not_applicable_facets == [NotApplicableFacet(facet=OUTPUT, reason=NA_SENTENCE)]


def test_an_eliminated_row_lists_the_fact_its_condition_names(na_index):
    decision = na_decide(na_index, "full", where=["feature.tool_calling = true"],
                         optimize={"min": "offering.price.input"})
    (embed,) = next(row for row in decision.by_model if row.model == EMBED).offerings
    assert embed.status == "eliminated"
    assert embed.not_applicable_facets == [NotApplicableFacet(facet=TOOLS, reason=NA_SENTENCE)]


# ── why_not for a fact that does not apply (MODEL-639) ──────────────────────

WHY_NOT_TOOLS = (f"Tool calling does not apply to lab/embed: {NA_SENTENCE}. Drop the condition")
NA_ADVICE = ("verif", "unknown(", "research", "wait")


def test_why_not_a_condition_that_does_not_apply_offers_to_drop_or_scope_it(na_index):
    decision = na_decide(na_index, "full", where=["feature.tool_calling = true"],
                         optimize={"min": "offering.price.input"})
    answer = why_not(decision, EMBED, snapshot=na_index)
    assert answer.verdict == "eliminated"
    assert answer.summary == (
        f"{WHY_NOT_TOOLS}, or scope it with any(model.class = vectoriser; "
        "feature.tool_calling = true).")
    (failed,) = answer.failed
    assert failed.condition.startswith("feature.tool_calling = true; Tool calling does not apply")
    assert not any(word in answer.summary for word in NA_ADVICE)
    assert why_not(decision, EMBED).summary == f"{WHY_NOT_TOOLS}."


def test_why_not_a_model_the_objective_removed_names_the_objective(na_index):
    decision = na_decide(na_index, "full", optimize={"max": OUTPUT})
    expected = (f"Maximum output tokens does not apply to lab/embed: {NA_SENTENCE}. "
                "The objective max model.max_output_tokens cannot rank it.")
    for answer in (why_not(decision, EMBED, snapshot=na_index), why_not(decision, EMBED)):
        assert answer.verdict == "eliminated"
        assert answer.summary == expected
        assert "failed" not in answer.summary
        assert answer.constraint_costs == []


def test_why_not_a_plain_failure_is_worded_as_before(na_index):
    decision = na_decide(na_index, "full", where=["feature.tool_calling = true"],
                         optimize={"min": "offering.price.input"})
    answer = why_not(decision, "lab/beta", snapshot=na_index)
    assert answer.summary.startswith(
        "lab/beta was eliminated: it failed feature.tool_calling = true")
