"""MODEL-657: an inventory profile's budget and offerings constrain the decision.

The decision contract lists ``budget`` and ``offerings`` (and ``local``) as
fields of an inventory profile, and says nothing is silently ignored. A
profile's ``budget.max_cost_per_task_usd`` is applied as the condition
``offering.cost_per_task <= <budget>``, after the profile's ``rules`` and before
``where``. A profile that lists ``offerings`` or ``local`` is the inventory:
only those offering rows and self-hosted model rows are candidates.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from decision import contract as c
from decision.engine import decide as run_decision
from decision.registry import facet as facets
from decision.resolve import resolve
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from tests.snapshot_records import SOURCES, fact, model
from tests.test_decide_worker import KEY
from tests.test_x402 import _entry_env, _Req, entry  # noqa: F401

WORKER_SRC = Path(__file__).resolve().parent.parent / "api" / "worker" / "src"

#: (model, provider, input USD per 1M, output USD per 1M). At the default
#: task_tokens (40,000 in, 4,000 out) these cost 0.60, 0.000044, 0.06, 0.12
#: and 0.18 USD a task.
PRICED = (
    ("lab/a", "sambanova", 10.0, 50.0),
    ("lab/a", "fireworks-ai", 0.001, 0.001),
    ("lab/b", "sambanova", 1.0, 5.0),
    ("lab/c", "nvidia-nim", 2.0, 10.0),
    ("lab/e", "nvidia-nim", 3.0, 15.0),
)


def _offering(mid: str, provider: str, price_in: float, price_out: float) -> dict:
    oid = f"{provider}/{mid}/global/standard"
    return {
        "model": mid, "provider": provider, "region": "global", "tier": "standard",
        "facts": [
            fact("offering", oid, "offering.price.input", price_in, source="src-pricing"),
            fact("offering", oid, "offering.price.output", price_out, source="src-pricing"),
        ],
    }


def _model(mid: str, context: int, weights: str) -> dict:
    return model(mid, facts=[
        fact("model", mid, "model.context_window", context),
        fact("model", mid, "model.weights_openness", weights),
    ])


@pytest.fixture(scope="module")
def built():
    return build_snapshot(
        SnapshotInputs(
            models=[
                _model("lab/a", 400_000, "closed_weights"),
                _model("lab/b", 300_000, "closed_weights"),
                _model("lab/c", 200_000, "closed_weights"),
                # Open weights and sold by no provider: a self-hosted row.
                _model("lab/d", 100_000, "open_weights"),
                # Open weights and also sold: self-hosted only when named in local.
                _model("lab/e", 50_000, "open_weights"),
            ],
            offerings=[_offering(*row) for row in PRICED],
            evidence=[],
            sources=SOURCES,
        ),
        gate=False,
        as_of=date(2026, 9, 25),
    )


@pytest.fixture(scope="module")
def snapshot(built):
    return load_built_snapshot(built, include_archive=True, source="inline profile test build")


@pytest.fixture(scope="module")
def service():
    spec = importlib.util.spec_from_file_location(
        "modelspec_decide_service_model_657", WORKER_SRC / "decide_service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _payload(*where: str, profile: dict | None = None) -> dict:
    payload: dict = {
        "spec_version": 1,
        "where": list(where),
        "optimize": {"max": "model.context_window"},
        "explain": "summary",
        "limit": 50,
    }
    if profile is not None:
        payload["profile"] = {"profile_version": 1, **profile}
    return payload


def _decide(snapshot, payload: dict) -> c.Decision:
    return run_decision(c.parse_spec(payload, facets=facets), snapshot, facets=facets)


def _rows(results) -> list[tuple]:
    return [(r.offering.model, r.offering.provider, r.cost_per_task) for r in results]


def _worker_rows(body: dict) -> list[tuple]:
    return [(r["offering"]["model"], r["offering"].get("provider"), r.get("cost_per_task"))
            for r in body["results"]]


# ── the budget ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("budget", [0.01, 0.0001])
def test_a_tiny_profile_budget_leaves_no_row_above_it(snapshot, budget) -> None:
    decision = _decide(snapshot, _payload(profile={"budget": {"max_cost_per_task_usd": budget}}))
    rows = _rows(decision.results)
    assert rows, "the cheap offering is within the budget"
    assert all(cost is not None and cost <= budget for _, _, cost in rows), rows
    assert ("lab/a", "sambanova") not in {(m, p) for m, p, _ in rows}


def test_a_profile_budget_is_the_cost_condition_a_where_list_would_write(snapshot) -> None:
    budget = 0.1
    by_profile = _decide(snapshot, _payload(profile={"budget": {"max_cost_per_task_usd": budget}}))
    by_where = _decide(snapshot, _payload(f"offering.cost_per_task <= {budget}"))
    assert _rows(by_profile.results) == _rows(by_where.results)
    assert by_profile.status == by_where.status
    assert ([(s.condition, s.before, s.after) for s in by_profile.eliminated.funnel]
            == [(s.condition, s.before, s.after) for s in by_where.eliminated.funnel])


def test_the_budget_follows_the_rules_and_precedes_where() -> None:
    spec = c.parse_spec(_payload(
        "model.context_window >= 1",
        profile={"rules": ["licence.commercial_use = permitted"],
                 "budget": {"max_cost_per_task_usd": 2}},
    ), facets=facets)
    resolved = resolve(spec, facets=facets)
    assert [c.render_condition(cond) for cond in resolved.conditions] == [
        "licence.commercial_use = permitted",
        "offering.cost_per_task <= 2",
        "model.context_window >= 1",
    ]


def test_a_profile_budget_and_a_where_cost_bound_both_apply(snapshot) -> None:
    decision = _decide(snapshot, _payload(
        "offering.cost_per_task <= 0.1",
        profile={"budget": {"max_cost_per_task_usd": 0.01}},
    ))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {("lab/a", "fireworks-ai")}


# ── the inventory ────────────────────────────────────────────────────────────

TWO_OFFERINGS = [
    {"model": "lab/a", "provider": "fireworks-ai"},
    {"model": "lab/b", "provider": "sambanova"},
]


def test_a_two_offering_inventory_returns_only_those_offerings(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={"offerings": TWO_OFFERINGS}))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {
        ("lab/a", "fireworks-ai"), ("lab/b", "sambanova"),
    }
    assert not decision.may_qualify


def test_an_inventory_entry_matches_region_and_tier_when_given(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={"offerings": [
        {"model": "lab/b", "provider": "sambanova", "region": "global", "tier": "standard"},
        {"model": "lab/c", "provider": "nvidia-nim", "tier": "enterprise"},
    ]}))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {("lab/b", "sambanova")}


def test_local_models_are_part_of_the_inventory(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={
        "offerings": [{"model": "lab/b", "provider": "sambanova"}],
        "local": [{"model": "lab/d"}],
    }))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {
        ("lab/b", "sambanova"), ("lab/d", None),
    }


def test_a_sold_open_weights_model_named_in_local_keeps_its_self_hosted_row(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={"local": [{"model": "lab/e"}]}))
    assert decision.status == "answered"
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {("lab/e", None)}


def test_a_sold_model_in_local_and_offerings_has_both_routes(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={
        "offerings": [{"model": "lab/e", "provider": "nvidia-nim"}],
        "local": [{"model": "lab/e"}],
    }))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {
        ("lab/e", "nvidia-nim"), ("lab/e", None),
    }


def test_a_closed_weights_model_in_local_has_no_self_hosted_route(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={"local": [{"model": "lab/a"}]}))
    assert decision.status == "no_feasible"
    assert not decision.results


def test_inventory_and_budget_together(snapshot) -> None:
    decision = _decide(snapshot, _payload(profile={
        "offerings": TWO_OFFERINGS, "budget": {"max_cost_per_task_usd": 0.01},
    }))
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {("lab/a", "fireworks-ai")}


def test_a_referenced_profile_applies_its_budget_and_inventory(snapshot) -> None:
    profile = c.InventoryProfile.model_validate({
        "profile_version": 1, "id": "profile:lab",
        "offerings": TWO_OFFERINGS, "budget": {"max_cost_per_task_usd": 0.01},
    })
    payload = _payload()
    payload["profile"] = "profile:lab"
    decision = run_decision(c.parse_spec(payload, facets=facets), snapshot, facets=facets,
                            profiles={"profile:lab": profile})
    assert {(m, p) for m, p, _ in _rows(decision.results)} == {("lab/a", "fireworks-ai")}


# ── rules, unchanged ─────────────────────────────────────────────────────────


def test_a_rules_only_profile_keeps_the_whole_catalogue_and_acts_as_where(snapshot) -> None:
    rule = "model.context_window >= 250000"
    by_profile = _decide(snapshot, _payload(profile={"rules": [rule]}))
    by_where = _decide(snapshot, _payload(rule))
    assert _rows(by_profile.results) == _rows(by_where.results)
    assert {(m, p) for m, p, _ in _rows(by_profile.results)} == {
        ("lab/a", "sambanova"), ("lab/a", "fireworks-ai"), ("lab/b", "sambanova"),
    }
    assert [s.condition for s in by_profile.eliminated.funnel] == [rule]


# ── the Worker route ─────────────────────────────────────────────────────────


def test_the_worker_applies_an_inline_budget(service, snapshot) -> None:
    status, body = service.decide(
        _payload(profile={"budget": {"max_cost_per_task_usd": 0.0001}}), snapshot)
    assert status == 200, body
    rows = _worker_rows(body)
    assert rows and all(cost is not None and cost <= 0.0001 for _, _, cost in rows), rows


def test_the_worker_applies_an_inline_inventory(service, snapshot) -> None:
    status, body = service.decide(_payload(profile={"offerings": TWO_OFFERINGS}), snapshot)
    assert status == 200, body
    assert {(m, p) for m, p, _ in _worker_rows(body)} == {
        ("lab/a", "fireworks-ai"), ("lab/b", "sambanova"),
    }


def test_the_worker_keeps_inline_rules_as_they_were(service, snapshot) -> None:
    rule = "model.context_window >= 250000"
    status, by_profile = service.decide(_payload(profile={"rules": [rule]}), snapshot)
    status_where, by_where = service.decide(_payload(rule), snapshot)
    assert status == status_where == 200
    assert _worker_rows(by_profile) == _worker_rows(by_where)


def test_the_worker_fetch_route_applies_an_inline_profile(
    entry, monkeypatch, built,  # noqa: F811
) -> None:
    """POST /v1/decide through ``entry.Default.fetch``, with a signed bundled snapshot."""
    signed = built.to_bytes(key=KEY)
    bundle = SimpleNamespace(read=lambda path: signed
                             if path == "/api/decision/snapshot.json.gz" else None)
    monkeypatch.setitem(sys.modules, "bundled_data", bundle)
    spec = importlib.util.spec_from_file_location("model_657_decide_entry", entry.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    worker = module.Default()
    worker.env = _entry_env(MODELSPEC_SNAPSHOT_KEY=KEY.decode(), X402_ENABLED="false")
    payload = _payload(profile={
        "offerings": TWO_OFFERINGS, "budget": {"max_cost_per_task_usd": 0.01},
    })
    response = asyncio.run(worker.fetch(_Req("/v1/decide", payload)))
    assert response.status == 200, response.body
    assert {(m, p) for m, p, _ in _worker_rows(response.json())} == {
        ("lab/a", "fireworks-ai"),
    }


# ── an inventory that holds no candidate (MODEL-662) ─────────────────────────

#: The relax entry when no row of the profile's inventory is a candidate.
NO_INVENTORY_RELAX = ("the inventory profile holds no candidate: "
                      "no row its offerings or local name is in the lineup")

EMPTY_INVENTORIES = [
    pytest.param({"offerings": [{"model": "lab/zz", "provider": "nobody"}]},
                 id="an offering the snapshot does not list"),
    pytest.param({"offerings": [{"model": "lab/a", "provider": "nvidia-nim"}]},
                 id="a listed model at a provider that does not sell it"),
    pytest.param({"local": [{"model": "lab/a"}]},
                 id="a closed-weights model in local"),
]


@pytest.mark.parametrize("profile", EMPTY_INVENTORIES)
def test_an_inventory_with_no_candidate_names_the_inventory_in_relax(
    snapshot, profile,
) -> None:
    decision = _decide(snapshot, _payload(profile=profile))
    assert decision.status == "no_feasible"
    assert not decision.results
    assert decision.relax == [NO_INVENTORY_RELAX]


def test_the_inventory_relax_entry_follows_the_profile_whatever_where_says(snapshot) -> None:
    decision = _decide(snapshot, _payload(
        "model.context_window >= 1",
        profile={"offerings": [{"model": "lab/zz", "provider": "nobody"}]},
    ))
    assert decision.status == "no_feasible"
    assert decision.relax == [NO_INVENTORY_RELAX]


def test_a_condition_that_empties_a_held_inventory_is_still_the_relax_entry(snapshot) -> None:
    rule = "model.context_window >= 999999"
    decision = _decide(snapshot, _payload(rule, profile={"offerings": TWO_OFFERINGS}))
    assert decision.status == "no_feasible"
    assert decision.relax == [rule]


def test_a_profile_without_an_inventory_keeps_its_relax(snapshot) -> None:
    rule = "model.context_window >= 999999"
    by_profile = _decide(snapshot, _payload(rule, profile={"rules": []}))
    by_spec = _decide(snapshot, _payload(rule))
    assert by_profile.status == by_spec.status == "no_feasible"
    assert by_profile.relax == by_spec.relax == [rule]


def test_the_worker_names_an_inventory_with_no_candidate(service, snapshot) -> None:
    status, body = service.decide(
        _payload(profile={"offerings": [{"model": "lab/zz", "provider": "nobody"}]}), snapshot)
    assert status == 200, body
    assert body["status"] == "no_feasible"
    assert body["relax"] == [NO_INVENTORY_RELAX]


def test_the_worker_fetch_route_names_an_inventory_with_no_candidate(
    entry, monkeypatch, built,  # noqa: F811
) -> None:
    """POST /v1/decide through ``entry.Default.fetch``, with a signed bundled snapshot."""
    signed = built.to_bytes(key=KEY)
    bundle = SimpleNamespace(read=lambda path: signed
                             if path == "/api/decision/snapshot.json.gz" else None)
    monkeypatch.setitem(sys.modules, "bundled_data", bundle)
    spec = importlib.util.spec_from_file_location("model_662_decide_entry", entry.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    worker = module.Default()
    worker.env = _entry_env(MODELSPEC_SNAPSHOT_KEY=KEY.decode(), X402_ENABLED="false")
    payload = _payload(profile={"local": [{"model": "lab/a"}]})
    response = asyncio.run(worker.fetch(_Req("/v1/decide", payload)))
    assert response.status == 200, response.body
    body = response.json()
    assert body["status"] == "no_feasible"
    assert body["relax"] == [NO_INVENTORY_RELAX]


# ── recorded, not applied (MODEL-662) ────────────────────────────────────────


def test_runtime_hardware_and_harnesses_do_not_change_the_answer(snapshot) -> None:
    """The contract records these fields with the profile; they constrain nothing."""
    base = {"offerings": TWO_OFFERINGS, "local": [{"model": "lab/d"}]}
    recorded = {
        "offerings": TWO_OFFERINGS,
        "local": [{"model": "lab/d", "runtime": "vllm",
                   "hardware": {"class": "nvidia-dgx-spark", "count": 2, "memory_gb": 256}}],
        "harnesses": ["claude-code@2.1"],
    }
    without = _decide(snapshot, _payload(profile=base))
    with_fields = _decide(snapshot, _payload(profile=recorded))
    assert with_fields.status == without.status == "answered"
    assert _rows(with_fields.results) == _rows(without.results)
    assert with_fields.relax == without.relax
    assert ([(s.condition, s.before, s.after) for s in with_fields.eliminated.funnel]
            == [(s.condition, s.before, s.after) for s in without.eliminated.funnel])


# ── an inventory under an access reach (MODEL-662) ───────────────────────────


def _with_access(payload: dict, access: str) -> dict:
    return {**payload, "access": access}


def test_an_inventory_with_no_snapshot_row_is_named_under_an_access_reach(snapshot) -> None:
    decision = _decide(snapshot, _with_access(_payload(
        profile={"offerings": [{"model": "lab/zz", "provider": "nobody"}]}), "own_hardware"))
    assert decision.status == "no_feasible"
    assert decision.relax == [NO_INVENTORY_RELAX]


def test_an_inventory_the_access_reach_excludes_is_not_named(snapshot) -> None:
    # own_hardware reaches self-hosted rows only, so it excludes this offering:
    # the reach, not the inventory, emptied the lineup.
    decision = _decide(snapshot, _with_access(_payload(
        profile={"offerings": [{"model": "lab/a", "provider": "fireworks-ai"}]}), "own_hardware"))
    assert decision.status == "no_feasible"
    assert not decision.results
    assert NO_INVENTORY_RELAX not in decision.relax
