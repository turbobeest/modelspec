"""MODEL-141: resolve a spec, then filter it with three-valued logic."""

from __future__ import annotations

import random
import gc
import time
from collections.abc import Sequence
from datetime import date
from types import SimpleNamespace

import pytest

from decision import contract as c
from decision import registry
from decision.filter import (
    UNVERIFIED_MAY_QUALIFY,
    Bits,
    FilterResult,
    _leg_of,
    _Run,
    bit_and,
    bit_not,
    bit_or,
    tri_and,
    tri_not,
    tri_or,
)
from decision.filter import apply as filter_apply
from decision.resolve import resolve
from decision.snapshot import (
    CapabilityEstimateValue,
    EvidenceValue,
    FactValue,
    SnapshotInputs,
    build_snapshot,
    load_snapshot,
)
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    fact,
    loaded_index,
    loaded_inputs,
    model,
    offering,
    registry_with_not_applicable,
    thirty_models,
)

LEGS = ("pass", "fail", "unknown", "not_applicable")
NA = "not_applicable"
# all: fail, then not applicable, then unknown, then pass. any: pass, then
# unknown, then not applicable, then fail. not: swaps pass and fail only.
AND = {
    ("pass", "pass"): "pass", ("pass", "fail"): "fail", ("pass", "unknown"): "unknown",
    ("fail", "pass"): "fail", ("fail", "fail"): "fail", ("fail", "unknown"): "fail",
    ("unknown", "pass"): "unknown", ("unknown", "fail"): "fail", ("unknown", "unknown"): "unknown",
    ("pass", NA): NA, ("fail", NA): "fail", ("unknown", NA): NA, (NA, NA): NA,
    (NA, "pass"): NA, (NA, "fail"): "fail", (NA, "unknown"): NA,
}
OR = {
    ("pass", "pass"): "pass", ("pass", "fail"): "pass", ("pass", "unknown"): "pass",
    ("fail", "pass"): "pass", ("fail", "fail"): "fail", ("fail", "unknown"): "unknown",
    ("unknown", "pass"): "pass", ("unknown", "fail"): "unknown", ("unknown", "unknown"): "unknown",
    ("pass", NA): "pass", ("fail", NA): NA, ("unknown", NA): "unknown", (NA, NA): NA,
    (NA, "pass"): "pass", (NA, "fail"): NA, (NA, "unknown"): "unknown",
}
NOT = {"pass": "fail", "fail": "pass", "unknown": "unknown", NA: NA}


def _one(leg: str) -> Bits:
    return {"pass": Bits(1, 0, 0), "fail": Bits(0, 1, 0), "unknown": Bits(0, 0, 1),
            NA: Bits(0, 0, 0, 1)}[leg]


def _leg(bits: Bits) -> str:
    if bits.passing:
        return "pass"
    if bits.failing:
        return "fail"
    if bits.not_applicable:
        return NA
    return "unknown"


def spec_of(*where: str, profile: dict | str | None = None, snapshot: str = "latest",
            optimize: dict | None = None, **extra: object) -> c.Spec:
    data: dict = {
        "spec_version": 1,
        "snapshot": snapshot,
        "optimize": optimize or {"max": "model.context_window"},
        "where": list(where),
    }
    if profile is not None:
        data["profile"] = profile
    data.update(extra)
    return c.parse_spec(data, facets=registry.facet)


class RecordingSnapshot:
    """Record calls while delegating every index operation to a real snapshot."""

    def __init__(self, snapshot, estimates: dict[str, dict[str, float]] | None = None):
        self.snapshot = snapshot
        self.estimates = estimates or {}
        self.calls: list[tuple[object, ...]] = []

    def __getattr__(self, name: str):
        return getattr(self.snapshot, name)

    def capability_estimate(self, cid: str, domain: str):
        value = self.estimates.get(cid, {}).get(domain)
        return None if value is None else CapabilityEstimateValue(value, value - 1, value + 1, 0.5)

    def ids_where(self, facet_id: str, op: str, arg: object):
        self.calls.append(("ids_where", facet_id, op, arg))
        return self.snapshot.ids_where(facet_id, op, arg)

    def evidence(self, cid: str, benchmark_id: str, **qualifiers):
        self.calls.append((
            "evidence", cid, benchmark_id, qualifiers.get("measured_by"),
            qualifiers.get("effort"), qualifiers.get("harness"), qualifiers.get("after"),
        ))
        return self.snapshot.evidence(cid, benchmark_id, **qualifiers)

    def evidence_where(self, benchmark_id: str, op: str, arg: object, **qualifiers):
        for cid in self.snapshot.candidates():
            self.calls.append((
                "evidence", cid, benchmark_id, qualifiers.get("measured_by"),
                qualifiers.get("effort"), qualifiers.get("harness"), qualifiers.get("after"),
            ))
        return self.snapshot.evidence_where(benchmark_id, op, arg, **qualifiers)


def run(*where: str, rows: dict[str, dict], life: dict[str, str] | None = None,
        evidence: dict | None = None, extras: dict[str, dict] | None = None,
        estimates: dict[str, dict[str, float]] | None = None,
        snapshot: str = "latest", index_id: str | None = None, **spec_kw: object):
    del index_id
    real = loaded_index(
        rows,
        lifecycle=life,
        evidence_rows={key: tuple(value) for key, value in (evidence or {}).items()},
        extras=extras,
    )
    index = RecordingSnapshot(real, estimates)
    resolved = resolve(spec_of(*where, snapshot=snapshot, **spec_kw), facets=registry.facet)
    return filter_apply(resolved, index), index, resolved


def names(result: FilterResult, kind: str) -> list[str]:
    if kind == "feasible":
        return list(result.feasible)
    if kind == "maybe":
        return [row.candidate for row in result.may_qualify]
    return [row.candidate for row in result.eliminated]


def assert_partition(result: FilterResult, candidates: Sequence[str]) -> None:
    got = names(result, "feasible") + names(result, "maybe") + names(result, "eliminated")
    assert sorted(got) == sorted(candidates)
    assert len(got) == len(set(got))
    assert list(result.feasible) == sorted(cid for cid in candidates if cid in result.feasible)


def evidence_row(benchmark: str, value: float, **kw: object) -> EvidenceValue:
    data = {
        "benchmark_id": benchmark, "version": "1", "subcategory": None, "value": value,
        "unit": "percent", "measured_by": "independent", "effort": "default", "harness": None,
        "date": date(2026, 9, 1), "source_ids": ("src",), "verified": True, "directness": "direct",
    }
    data.update(kw)
    return EvidenceValue(**data)  # type: ignore[arg-type]


# ── truth tables ──────────────────────────────────────────────────────────


def test_four_valued_truth_tables() -> None:
    for leg in LEGS:
        assert tri_not(leg) == NOT[leg]
        assert _leg(bit_not(_one(leg), 1)) == NOT[leg]
    for left in LEGS:
        for right in LEGS:
            assert tri_and(left, right) == AND[(left, right)]
            assert tri_or(left, right) == OR[(left, right)]
            assert _leg(bit_and(_one(left), _one(right), 1)) == AND[(left, right)]
            assert _leg(bit_or(_one(left), _one(right), 1)) == OR[(left, right)]


def _unpack(bits: Bits, bit: int) -> Bits:
    return Bits(bits.passing & bit, bits.failing & bit, bits.unknown & bit,
                bits.not_applicable & bit)


def test_bitset_ops_match_the_truth_table_on_every_bit() -> None:
    rng = random.Random(141)
    for _ in range(30):
        universe = (1 << 8) - 1
        legs_a = [rng.choice(LEGS) for _ in range(8)]
        legs_b = [rng.choice(LEGS) for _ in range(8)]

        def pack(legs: list[str]) -> Bits:
            passing = failing = unknown = not_applicable = 0
            for i, leg in enumerate(legs):
                bit = 1 << i
                if leg == "pass":
                    passing |= bit
                elif leg == "fail":
                    failing |= bit
                elif leg == NA:
                    not_applicable |= bit
                else:
                    unknown |= bit
            return Bits(passing, failing, unknown, not_applicable)

        got_and = bit_and(pack(legs_a), pack(legs_b), universe)
        got_or = bit_or(pack(legs_a), pack(legs_b), universe)
        got_not = bit_not(pack(legs_a), universe)
        for i, (left, right) in enumerate(zip(legs_a, legs_b, strict=True)):
            bit = 1 << i
            assert _leg(_unpack(got_and, bit)) == tri_and(left, right)
            assert _leg(_unpack(got_or, bit)) == tri_or(left, right)
            assert _leg(_unpack(got_not, bit)) == tri_not(left)
        for got in (got_and, got_or, got_not):
            sets = (got.passing, got.failing, got.unknown, got.not_applicable)
            assert sum(part.bit_count() for part in sets) == 8
            assert got.passing | got.failing | got.unknown | got.not_applicable == universe


# ── resolve ───────────────────────────────────────────────────────────────


def test_free_text_task_is_rejected_with_the_contract_reason() -> None:
    spec = c.Spec.model_validate({
        "spec_version": 1, "optimize": {"max": "software_engineering"}, "task": "refactor the parser",
    })
    with pytest.raises(c.SpecError) as info:
        resolve(spec, facets=registry.facet)
    assert any(issue.field == "task" and "not yet in slice 1" in issue.reason
               for issue in info.value.issues)


def test_unknown_facet_is_rejected() -> None:
    spec = c.Spec.model_validate({
        "spec_version": 1, "optimize": {"max": "software_engineering"}, "where": ["no.such.facet = 1"],
    })
    with pytest.raises(c.SpecError) as info:
        resolve(spec, facets=registry.facet)
    assert any("no.such.facet" in (issue.field or "") for issue in info.value.issues)


def test_task_and_unknown_facet_are_both_reported() -> None:
    spec = c.Spec.model_validate({
        "spec_version": 1, "optimize": {"max": "software_engineering"}, "task": "hello",
        "where": ["no.such.facet = 1"],
    })
    with pytest.raises(c.SpecError) as info:
        resolve(spec, facets=registry.facet)
    fields = {issue.field for issue in info.value.issues}
    assert "task" in fields
    assert "no.such.facet" in fields


def test_an_unordered_facet_cannot_be_ordered() -> None:
    spec = c.Spec.model_validate({
        "spec_version": 1, "optimize": {"max": "software_engineering"}, "where": ["licence.commercial_use >= 1"],
    })
    with pytest.raises(c.SpecError):
        resolve(spec, facets=registry.facet)


def test_profile_rules_are_placed_before_where() -> None:
    spec = spec_of(
        "model.context_window >= 1",
        profile={
            "profile_version": 1,
            "rules": ["licence.commercial_use = permitted"],
            "budget": {"max_cost_per_task_usd": 2},
        },
    )
    resolved = resolve(spec, facets=registry.facet)
    assert [c.render_condition(cond) for cond in resolved.conditions] == [
        "licence.commercial_use = permitted", "offering.cost_per_task <= 2",
        "model.context_window >= 1",
    ]
    assert resolved.profile is not None
    assert resolved.profile.budget is not None


def test_a_profile_id_must_be_loaded() -> None:
    spec = spec_of(profile="profile:acme-prod")
    with pytest.raises(c.SpecError) as info:
        resolve(spec, facets=registry.facet)
    assert info.value.issues[0].field == "profile"


def test_a_loaded_profile_id_contributes_its_rules() -> None:
    spec = spec_of("model.context_window >= 1", profile="profile:acme-prod")
    profile = c.InventoryProfile.model_validate({
        "profile_version": 1, "id": "profile:acme-prod",
        "rules": ["origin.lab_jurisdiction in {US}"],
    })
    resolved = resolve(spec, facets=registry.facet, profiles={"profile:acme-prod": profile})
    assert c.render_condition(resolved.conditions[0]) == "origin.lab_jurisdiction in {US}"
    assert resolved.include_retired is False


def test_lifecycle_membership_opts_retired_models_in() -> None:
    opted = resolve(spec_of("model.lifecycle in {retired, active}"), facets=registry.facet)
    equal = resolve(spec_of("model.lifecycle = retired"), facets=registry.facet)
    nested = resolve(spec_of("any(model.lifecycle = retired; model.context_window >= 1)"),
                     facets=registry.facet)
    excluded = resolve(spec_of("model.lifecycle not in {retired}"), facets=registry.facet)
    negated = resolve(spec_of("not(model.lifecycle = retired)"), facets=registry.facet)
    assert opted.include_retired and equal.include_retired and nested.include_retired
    assert not excluded.include_retired and not negated.include_retired


# ── filter: comparisons, windows, sets, known, groups ─────────────────────


def test_comparisons_windows_and_sets() -> None:
    rows = {
        "lab/low": {
            "model.context_window": 10, "licence.commercial_use": "prohibited", "model.release_date": date(2026, 1, 1),
        },
        "lab/mid": {
            "model.context_window": 50, "licence.commercial_use": "permitted", "model.release_date": date(2026, 6, 1),
        },
        "lab/high": {"model.context_window": 80, "licence.commercial_use": "permitted_with_conditions", "model.release_date": date(2026, 8, 1)},
    }
    result, index, _ = run("model.context_window >= 50", rows=rows)
    assert names(result, "feasible") == ["lab/high", "lab/mid"]
    assert ("ids_where", "model.context_window", ">=", 50) in index.calls
    gone = result.eliminated[0]
    assert gone.candidate == "lab/low" and gone.value == 10 and gone.threshold == 50

    window, windex, _ = run("model.release_date in [2026-01-01, 2026-06-01]", rows=rows)
    assert names(window, "feasible") == ["lab/low", "lab/mid"]
    assert ("ids_where", "model.release_date", ">=", date(2026, 1, 1)) in windex.calls
    assert ("ids_where", "model.release_date", "<=", date(2026, 6, 1)) in windex.calls

    inside, sindex, _ = run("licence.commercial_use in {permitted, permitted_with_conditions}", rows=rows)
    assert names(inside, "feasible") == ["lab/high", "lab/mid"]
    assert ("ids_where", "licence.commercial_use", "=", "permitted") in sindex.calls

    outside, _, _ = run("licence.commercial_use not in {prohibited}", rows=rows)
    assert names(outside, "feasible") == ["lab/high", "lab/mid"]
    assert outside.eliminated[0].value == "prohibited"


def test_known_fails_closed_and_is_never_itself_unknown() -> None:
    rows = {
        "lab/known": {"model.parameters_total": 7},
        "lab/missing": {"model.parameters_total": FactValue("unknown")},
        "lab/quiet": {"model.parameters_total": FactValue("not_disclosed")},
        "lab/contract": {"model.parameters_total": FactValue("requires_contract")},
    }
    result, _, _ = run("known(model.parameters_total)", rows=rows)
    assert names(result, "feasible") == ["lab/known"]
    assert names(result, "maybe") == []
    states = {row.candidate: row.value for row in result.eliminated}
    assert states == {
        "lab/missing": "unknown", "lab/quiet": "not_disclosed", "lab/contract": "requires_contract",
    }
    assert all(row.unverified is False and row.threshold == "known" for row in result.eliminated)


def test_known_fails_when_the_index_leaves_the_bit_unknown() -> None:
    class Sloppy(RecordingSnapshot):
        def ids_where(self, facet_id: str, op: str, arg: object):
            bits = super().ids_where(facet_id, op, arg)
            if op == "known":
                return type(bits)(bits.passing, 0, bits.failing)
            return bits

    index = Sloppy(loaded_index({
        "lab/quiet": {"model.parameters_total": FactValue("not_disclosed")},
    }))
    resolved = resolve(spec_of("known(model.parameters_total)"), facets=registry.facet)
    result = filter_apply(resolved, index)
    assert names(result, "feasible") == []
    assert names(result, "maybe") == []
    assert result.eliminated[0].candidate == "lab/quiet"


def test_groups_follow_the_truth_table() -> None:
    rows = {
        "lab/both": {"model.context_window": 20, "licence.commercial_use": "permitted"},
        "lab/ctx": {"model.context_window": 20, "licence.commercial_use": "prohibited"},
        "lab/lic": {"model.context_window": 5, "licence.commercial_use": "permitted"},
        "lab/neither": {"model.context_window": 5, "licence.commercial_use": "prohibited"},
        "lab/unknown": {"model.context_window": FactValue("unknown"), "licence.commercial_use": "permitted"},
    }
    any_of, _, _ = run("any(model.context_window >= 10; licence.commercial_use = permitted)", rows=rows)
    assert names(any_of, "feasible") == ["lab/both", "lab/ctx", "lab/lic", "lab/unknown"]
    assert names(any_of, "eliminated") == ["lab/neither"]

    all_of, _, _ = run("all(model.context_window >= 10; licence.commercial_use = permitted)", rows=rows)
    assert names(all_of, "feasible") == ["lab/both"]
    assert "lab/unknown" in names(all_of, "maybe")
    assert {row.candidate for row in all_of.eliminated} == {"lab/ctx", "lab/lic", "lab/neither"}

    negated, _, _ = run("not(licence.commercial_use = prohibited)", rows=rows)
    assert "lab/both" in names(negated, "feasible")
    assert "lab/ctx" in names(negated, "eliminated")
    failed = next(row for row in negated.eliminated if row.candidate == "lab/ctx")
    assert failed.value == "prohibited" and failed.threshold == "prohibited"


def test_a_later_pass_does_not_restore_may_qualify() -> None:
    rows = {"lab/gap": {"model.context_window": FactValue("unknown")}}
    result, _, _ = run("model.context_window >= 1", "software_engineering >= 1", rows=rows,
                       estimates={"lab/gap": {"software_engineering": 5.0}})
    assert names(result, "feasible") == []
    assert names(result, "maybe") == ["lab/gap"]
    assert result.may_qualify[0].unknown == ("model.context_window",)


def test_a_later_known_fail_removes_may_qualify() -> None:
    rows = {"lab/gap": {"model.context_window": FactValue("unknown"), "licence.commercial_use": "prohibited"}}
    result, _, _ = run("model.context_window >= 1", "licence.commercial_use = permitted", rows=rows)
    assert names(result, "maybe") == []
    assert names(result, "feasible") == []
    assert result.eliminated[0].candidate == "lab/gap"
    assert result.eliminated[0].value == "prohibited"
    assert result.funnel[0].may_qualify == 1
    assert result.funnel[1].before == 0 and result.funnel[1].after == 0


def test_two_capability_unknowns_accumulate_facets() -> None:
    rows = {"lab/gap": {"model.context_window": FactValue("unknown"), "software_engineering": FactValue("unknown")}}
    result, _, _ = run("model.context_window >= 1", "software_engineering >= 1", rows=rows)
    assert result.may_qualify[0].unknown == ("model.context_window", "software_engineering")


def test_profile_rules_eliminate_before_where() -> None:
    rows = {
        "lab/ok": {"licence.commercial_use": "permitted", "model.context_window": 10},
        "lab/blocked": {"licence.commercial_use": "prohibited", "model.context_window": 10},
    }
    result, _, resolved = run(
        "model.context_window >= 1", rows=rows,
        profile={"profile_version": 1, "rules": ["licence.commercial_use = permitted"]},
    )
    assert result.funnel[0].condition == c.render_condition(resolved.conditions[0])
    assert result.funnel[0].before == 2 and result.funnel[0].after == 1
    assert result.eliminated[0].candidate == "lab/blocked"
    assert result.eliminated[0].condition == "licence.commercial_use = permitted"
    assert names(result, "feasible") == ["lab/ok"]


# ── unknown policy ────────────────────────────────────────────────────────


def test_not_disclosed_and_requires_contract_take_the_unknown_leg() -> None:
    rows = {
        "lab/quiet": {"model.context_window": FactValue("not_disclosed"), "licence.commercial_use": "permitted"},
        "lab/contract": {"model.context_window": 20, "licence.commercial_use": FactValue("requires_contract")},
    }
    capability, _, _ = run("model.context_window >= 1", rows={"lab/quiet": rows["lab/quiet"]})
    assert names(capability, "maybe") == ["lab/quiet"]
    governance, _, _ = run("licence.commercial_use = permitted", rows={"lab/contract": rows["lab/contract"]})
    assert names(governance, "feasible") == []
    assert governance.eliminated[0].unverified
    assert governance.eliminated[0].surface == UNVERIFIED_MAY_QUALIFY


def test_unknown_policy_override() -> None:
    rows = {
        "lab/cap": {"model.context_window": FactValue("unknown")},
        "lab/gov": {"licence.commercial_use": FactValue("unknown"), "model.context_window": 10},
    }
    dropped, _, _ = run("model.context_window >= 1 unknown(fail)", rows={"lab/cap": rows["lab/cap"]})
    assert names(dropped, "maybe") == []
    assert dropped.eliminated[0].unverified

    admitted, _, _ = run(
        "licence.commercial_use = permitted unknown(pass)", rows={"lab/gov": rows["lab/gov"]},
    )
    assert names(admitted, "feasible") == ["lab/gov"]

    listed, _, _ = run(
        "licence.commercial_use = permitted unknown(list)", rows={"lab/gov": rows["lab/gov"]},
    )
    assert names(listed, "maybe") == ["lab/gov"]
    assert listed.eliminated == ()



@pytest.mark.parametrize("condition, disposition", [
    ("all(licence.commercial_use = permitted unknown(pass); model.context_window >= 1)", "maybe"),
    ("all(licence.commercial_use = permitted unknown(fail); model.context_window >= 1)", "eliminated"),
    ("any(licence.commercial_use = permitted unknown(pass); model.context_window >= 1)", "feasible"),
    ("any(licence.commercial_use = permitted unknown(fail); model.context_window >= 1)", "maybe"),
    ("not(licence.commercial_use = permitted unknown(pass))", "eliminated"),
    ("not(licence.commercial_use = permitted unknown(fail))", "feasible"),
    ("all(not(licence.commercial_use = permitted unknown(fail)); model.context_window >= 1)", "maybe"),
    ("any(not(licence.commercial_use = permitted unknown(pass)); model.context_window >= 1)", "maybe"),
    ("not(any(licence.commercial_use = permitted unknown(fail); model.context_window >= 1))", "maybe"),
    ("all(any(licence.commercial_use = permitted; model.max_output_tokens >= 1) unknown(pass); model.context_window >= 1)", "maybe"),
])
def test_nested_unknown_overrides_preserve_boolean_participation(condition, disposition):
    result, _, _ = run(condition, rows={"lab/a": {
        "model.context_window": FactValue("unknown"),
        "licence.commercial_use": FactValue("unknown"),
        "model.max_output_tokens": FactValue("unknown"),
    }})
    assert names(result, disposition) == ["lab/a"]
    assert_partition(result, ["lab/a"])
    if disposition == "maybe":
        assert result.may_qualify[0].unknown == ("model.context_window",)


@pytest.mark.parametrize("condition", [
    "licence.commercial_use = permitted",
    "offering.data.retention = 0",
    "offering.region in {US}",
])
def test_nested_missing_governance_remains_fail_closed(condition):
    result, _, _ = run(f"all({condition}; model.context_window >= 1)", rows={
        "lab/a": {"model.context_window": FactValue("unknown")},
    })
    assert result.feasible == ()
    assert result.may_qualify == ()
    assert names(result, "eliminated") == ["lab/a"]
    assert result.eliminated[0].unverified

def test_all_with_a_governance_unknown_does_not_pass() -> None:
    rows = {"lab/gap": {"licence.commercial_use": FactValue("unknown"), "model.context_window": FactValue("unknown")}}
    result, _, _ = run("all(licence.commercial_use = permitted; model.context_window >= 1)", rows=rows)
    assert names(result, "feasible") == []
    assert result.eliminated[0].unverified
    assert result.eliminated[0].surface == UNVERIFIED_MAY_QUALIFY


def test_any_passes_when_another_branch_is_a_known_pass() -> None:
    rows = {"lab/gap": {"licence.commercial_use": FactValue("unknown"), "model.context_window": 50}}
    result, _, _ = run("any(licence.commercial_use = permitted; model.context_window >= 10)", rows=rows)
    assert names(result, "feasible") == ["lab/gap"]


# ── relative, evidence, soft ──────────────────────────────────────────────


def test_relative_condition_resolves_the_reference_then_compares() -> None:
    rows = {
        "lab/a": {"model.context_window": 10},
        "lab/b": {"model.context_window": 20},
        "lab/c": {"model.context_window": FactValue("unknown")},
    }
    result, index, _ = run(
        "model.context_window >= model(lab/ref)", rows=rows,
        extras={"lab/ref": {"model.context_window": 15}},
    )
    assert names(result, "feasible") == ["lab/b"]
    assert "lab/c" in names(result, "maybe")
    assert ("ids_where", "model.context_window", ">=", 15) in index.calls
    failed = next(row for row in result.eliminated if row.candidate == "lab/a")
    assert failed.value == 10 and failed.threshold == 15


def test_a_domain_condition_reads_the_capability_estimate() -> None:
    """A built snapshot holds no fact for a domain: its value is the estimate."""
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b", "lab/c")}
    estimates = {"lab/a": {"software_engineering": 0.4}, "lab/b": {"software_engineering": 1.3}}

    absolute, index, _ = run("software_engineering >= 0.5", rows=rows, estimates=estimates)
    assert names(absolute, "feasible") == ["lab/b"]
    assert names(absolute, "maybe") == ["lab/c"]
    failed = next(row for row in absolute.eliminated if row.candidate == "lab/a")
    assert (failed.value, failed.threshold, failed.facet) == (0.4, 0.5, "software_engineering")
    assert not [call for call in index.calls if call[1] == "software_engineering"]

    windowed, _, _ = run("software_engineering in [1.0, 2.0]", rows=rows, estimates=estimates)
    assert names(windowed, "feasible") == ["lab/b"]

    known, _, _ = run("known(software_engineering)", rows=rows, estimates=estimates)
    assert names(known, "feasible") == ["lab/a", "lab/b"]
    missing = next(row for row in known.eliminated if row.candidate == "lab/c")
    assert missing.value == "unknown"


def test_a_relative_domain_condition_compares_estimates() -> None:
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b", "lab/c")}
    estimates = {
        "lab/a": {"software_engineering": 0.9},
        "lab/b": {"software_engineering": 1.6},
        "lab/c": {"software_engineering": 1.2},
        "lab/ref": {"software_engineering": 1.2},
    }
    result, _, _ = run(
        "software_engineering >= model(lab/ref)", rows=rows,
        extras={"lab/ref": {"model.context_window": 1}}, estimates=estimates,
    )
    assert names(result, "feasible") == ["lab/b", "lab/c"]
    assert names(result, "maybe") == []
    failed = next(row for row in result.eliminated if row.candidate == "lab/a")
    assert (failed.value, failed.threshold) == (0.9, 1.2)


SE = "software_engineering"


def test_best_keeps_the_candidates_within_the_margin_of_the_highest() -> None:
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b", "lab/c", "lab/d")}
    estimates = {"lab/a": {SE: 1.5}, "lab/b": {SE: 0.75}, "lab/c": {SE: 0.25}}
    result, _, _ = run("software_engineering >= best(1.0)", rows=rows, estimates=estimates)
    assert names(result, "feasible") == ["lab/a", "lab/b"]
    assert names(result, "maybe") == ["lab/d"]
    [failed] = result.eliminated
    assert (failed.candidate, failed.value, failed.threshold) == ("lab/c", 0.25, 0.5)
    assert failed.condition == "software_engineering >= best(1.0)"


def test_best_anchors_on_what_every_other_condition_leaves() -> None:
    """Listed first, best(m) still runs last: the leader the context floor
    removes, and the model that only may qualify, set no bar."""
    rows = {
        "lab/lead": {"model.context_window": 5},
        "lab/maybe": {"model.context_window": FactValue("unknown")},
        "lab/a": {"model.context_window": 50},
        "lab/b": {"model.context_window": 50},
    }
    estimates = {"lab/lead": {SE: 3.0}, "lab/maybe": {SE: 2.5},
                 "lab/a": {SE: 1.0}, "lab/b": {SE: 0.25}}
    result, _, _ = run("software_engineering >= best(0.5)", "model.context_window >= 10",
                       rows=rows, estimates=estimates)
    assert names(result, "feasible") == ["lab/a"]
    assert names(result, "maybe") == ["lab/maybe"]
    assert [step.condition for step in result.funnel] == [
        "model.context_window >= 10", "software_engineering >= best(0.5)",
    ]
    failed = next(row for row in result.eliminated if row.candidate == "lab/b")
    assert (failed.value, failed.threshold) == (0.25, 0.5)


def test_two_best_conditions_share_one_anchor() -> None:
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b", "lab/c")}
    estimates = {
        "lab/a": {SE: 2.0, "reasoning": 0.0},
        "lab/b": {SE: 1.5, "reasoning": 1.0},
        "lab/c": {SE: 0.0, "reasoning": 2.0},
    }
    forward, _, _ = run("software_engineering >= best(1.0)", "reasoning >= best(1.0)",
                        rows=rows, estimates=estimates)
    backward, _, _ = run("reasoning >= best(1.0)", "software_engineering >= best(1.0)",
                         rows=rows, estimates=estimates)
    assert names(forward, "feasible") == names(backward, "feasible") == ["lab/b"]
    thresholds = {(row.candidate, row.threshold) for row in forward.eliminated}
    assert thresholds == {("lab/a", 1.0), ("lab/c", 1.0)}


def test_best_with_no_known_value_is_unknown_for_everyone() -> None:
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b")}
    result, _, _ = run("software_engineering >= best(1.0)", rows=rows)
    assert names(result, "maybe") == ["lab/a", "lab/b"]
    assert result.eliminated == ()


def test_best_on_evidence_reads_each_candidates_admitted_best_value() -> None:
    bench = "swe_bench_pro"
    evidence = {
        ("lab/a", bench): (evidence_row(bench, 70),
                           evidence_row(bench, 90, measured_by="provider_self_report")),
        ("lab/b", bench): (evidence_row(bench, 62),),
        ("lab/c", bench): (evidence_row(bench, 55),),
    }
    rows = {cid: {"model.context_window": 1} for cid, _ in evidence}
    result, _, _ = run("swe_bench_pro >= best(10) @independent", rows=rows, evidence=evidence)
    assert names(result, "feasible") == ["lab/a", "lab/b"]
    [failed] = result.eliminated
    assert (failed.candidate, failed.value, failed.threshold) == ("lab/c", 55, 60)


def test_a_soft_best_penalises_and_removes_no_one() -> None:
    rows = {cid: {"model.context_window": 1} for cid in ("lab/a", "lab/b")}
    estimates = {"lab/a": {SE: 2.0}, "lab/b": {SE: 0.5}}
    result, _, _ = run("software_engineering >= best(1.0) soft(0.3)", rows=rows,
                       estimates=estimates)
    assert names(result, "feasible") == ["lab/a", "lab/b"]
    [penalty] = result.penalties
    assert (penalty.condition, penalty.penalty, penalty.failing) == (
        "software_engineering >= best(1.0) soft(0.3)", 0.3, ("lab/b",))


def test_an_unknown_reference_makes_the_condition_unknown() -> None:
    rows = {"lab/a": {"model.context_window": 10}}
    result, _, _ = run(
        "model.context_window >= model(lab/ref)", rows=rows,
        extras={"lab/ref": {"model.context_window": FactValue("unknown")}},
    )
    assert names(result, "maybe") == ["lab/a"]


def test_a_missing_reference_model_is_an_error() -> None:
    rows = {"lab/a": {"model.context_window": 10}}
    with pytest.raises(c.SpecError) as info:
        run("model.context_window >= model(lab/missing)", rows=rows)
    assert "not in the snapshot" in info.value.issues[0].reason


def test_evidence_qualifiers_admit_only_matching_rows() -> None:
    bench = "swe_bench_pro"
    evidence = {
        ("lab/good", bench): (
            evidence_row(bench, 60, measured_by="independent", date=date(2026, 7, 2)),
            evidence_row(bench, 90, measured_by="provider_self_report", date=date(2026, 8, 1)),
        ),
        ("lab/self", bench): (evidence_row(bench, 80, measured_by="provider_self_report"),),
        ("lab/low", bench): (
            evidence_row(bench, 40, measured_by="independent", date=date(2026, 7, 2)),
        ),
        ("lab/old", bench): (
            evidence_row(bench, 70, measured_by="independent", date=date(2026, 6, 1)),
        ),
        ("lab/unverified", bench): (evidence_row(bench, 99, verified=False),),
        ("lab/proxy", bench): (evidence_row(bench, 99, directness="proxy"),),
        ("lab/direct", bench): (
            evidence_row(bench, 70, directness="direct"),
            evidence_row(bench, 10, directness="proxy"),
        ),
        ("lab/effort", bench): (
            evidence_row(bench, 70, effort="high", harness="claude-code@2.1"),
        ),
    }
    rows = {cid: {"model.context_window": 10} for cid, _bench in evidence}
    result, index, _ = run(
        "swe_bench_pro >= 55 @independent measured_after 2026-06-01",
        rows=rows, evidence=evidence,
    )
    assert "lab/good" in names(result, "feasible")
    assert "lab/self" in names(result, "maybe")
    low = next(row for row in result.eliminated if row.candidate == "lab/low")
    assert low.value == 40 and low.threshold == 55 and low.unverified is False
    assert "lab/old" in names(result, "maybe")
    assert "lab/unverified" in names(result, "maybe")
    call = next(item for item in index.calls if item[0] == "evidence" and item[1] == "lab/good")
    assert call[3] == {
        "benchmark_author", "independent", "independent_evaluator", "modelspec",
        "outcome_protocol",
    }
    assert call[6] == date(2026, 6, 1)

    harness, _, _ = run(
        "swe_bench_pro >= 55 @effort(high) @harness(claude-code@2.1)",
        rows=rows, evidence=evidence,
    )
    assert names(harness, "feasible") == ["lab/effort"]


def test_provider_self_report_qualifier_keeps_only_that_measurer() -> None:
    bench = "swe_bench_pro"
    evidence = {
        ("lab/m", bench): (
            evidence_row(bench, 10, measured_by="independent"),
            evidence_row(bench, 80, measured_by="provider_self_report"),
        ),
    }
    result, _, _ = run(
        "swe_bench_pro >= 55 @provider_self_report",
        rows={"lab/m": {"model.context_window": 1}}, evidence=evidence,
    )
    assert names(result, "feasible") == ["lab/m"]


def test_evidence_not_equal_passes_when_any_admitted_measurement_differs() -> None:
    benchmark = "evidence.benchmark"
    evidence = {
        ("lab/mixed", benchmark): (
            evidence_row(benchmark, 50),
            evidence_row(benchmark, 60),
        ),
        ("lab/equal", benchmark): (evidence_row(benchmark, 50),),
        ("lab/missing", benchmark): (),
    }
    rows = {cid: {"model.context_window": 10} for cid, _benchmark in evidence}
    result, _, _ = run(f"{benchmark} != 50 @independent", rows=rows, evidence=evidence)
    assert names(result, "feasible") == ["lab/mixed"]
    assert names(result, "maybe") == ["lab/missing"]
    assert names(result, "eliminated") == ["lab/equal"]


def test_soft_conditions_do_not_filter_and_are_passed_on_as_penalties() -> None:
    rows = {
        "lab/short": {"model.context_window": 1000},
        "lab/long": {"model.context_window": 300000},
        "lab/gap": {"model.context_window": FactValue("unknown")},
    }
    result, _, _ = run("model.context_window >= 200000 soft(0.2)", rows=rows)
    assert names(result, "feasible") == ["lab/gap", "lab/long", "lab/short"]
    assert names(result, "maybe") == []
    assert result.funnel[0].before == result.funnel[0].after == 3
    assert result.funnel[0].may_qualify == 0
    [penalty] = result.penalties
    assert penalty.penalty == 0.2
    assert penalty.failing == ("lab/short",)
    assert penalty.unknown == ("lab/gap",)
    assert list(result.feasible) == ["lab/gap", "lab/long", "lab/short"]


def test_a_soft_child_does_not_satisfy_or_fail_a_group() -> None:
    rows = {
        "lab/licensed": {"model.context_window": 10, "licence.commercial_use": "permitted"},
        "lab/big": {"model.context_window": 500000, "licence.commercial_use": "prohibited"},
    }
    result, _, _ = run(
        "any(model.context_window >= 200000 soft(0.2); licence.commercial_use = permitted)", rows=rows,
    )
    assert names(result, "feasible") == ["lab/licensed"]
    assert names(result, "eliminated") == ["lab/big"]
    assert result.penalties[0].failing == ("lab/licensed",)


def test_no_condition_adds_a_score_or_reorders_by_value() -> None:
    rows = {
        "lab/small": {"model.context_window": 10},
        "lab/huge": {"model.context_window": 1_000_000},
    }
    result, _, _ = run("model.context_window >= 1", rows=rows)
    assert names(result, "feasible") == ["lab/huge", "lab/small"]
    assert "score" not in FilterResult.__dataclass_fields__
    text = open(filter_apply.__code__.co_filename, encoding="utf-8").read()
    assert "rank_score" not in text
    assert "api.ranking" not in text
    assert "pipeline.ranking" not in text


# ── lifecycle ─────────────────────────────────────────────────────────────


def test_retired_models_are_excluded_unless_the_spec_asks() -> None:
    rows = {
        "lab/live": {"model.context_window": 10, "model.lifecycle": "active"},
        "lab/old": {"model.context_window": 10, "model.lifecycle": "deprecated"},
        "lab/gone": {"model.context_window": 10, "model.lifecycle": "retired"},
    }
    life = {"lab/live": "active", "lab/old": "deprecated", "lab/gone": "retired"}
    result, _, _ = run("model.context_window >= 1", rows=rows, life=life)
    assert names(result, "feasible") == ["lab/live", "lab/old"]
    assert result.deprecated == ("lab/old",)
    retired = next(row for row in result.eliminated if row.candidate == "lab/gone")
    assert retired.value == "retired" and retired.condition == "model.lifecycle not in {retired}"
    assert result.funnel[0].before == 2

    asked, _, _ = run("model.lifecycle in {retired}", rows=rows, life=life)
    assert names(asked, "feasible") == ["lab/gone"]
    assert {row.candidate for row in asked.eliminated} == {"lab/live", "lab/old"}


def test_snapshot_id_must_match_a_pinned_spec() -> None:
    with pytest.raises(c.SpecError) as info:
        run("model.context_window >= 1", rows={"lab/a": {"model.context_window": 1}},
            snapshot="snap_other", index_id="snap_test")
    assert info.value.issues[0].field == "snapshot"


def test_overlapping_bitsets_are_refused() -> None:
    class Overlap(RecordingSnapshot):
        def ids_where(self, facet_id: str, op: str, arg: object):
            return SimpleNamespace(passing=1, failing=1, unknown=0, not_applicable=0)

    index = Overlap(loaded_index({"lab/a": {"model.context_window": 1}}))
    resolved = resolve(spec_of("model.context_window >= 1"), facets=registry.facet)
    with pytest.raises(ValueError, match="overlapping"):
        filter_apply(resolved, index)


def test_an_index_result_without_the_fourth_set_is_an_error() -> None:
    class ThreeSets(RecordingSnapshot):
        def ids_where(self, facet_id: str, op: str, arg: object):
            bits = super().ids_where(facet_id, op, arg)
            return SimpleNamespace(passing=bits.passing, failing=bits.failing,
                                   unknown=bits.unknown)

    index = ThreeSets(loaded_index({"lab/a": {"model.context_window": 1}}))
    resolved = resolve(spec_of("model.context_window >= 1"), facets=registry.facet)
    with pytest.raises(AttributeError, match="not_applicable"):
        filter_apply(resolved, index)


def test_empty_lineup() -> None:
    result, _, _ = run("model.context_window >= 1", rows={})
    assert result.feasible == () and result.funnel[0].before == 0 and result.eliminated == ()


# ── properties, determinism, speed ────────────────────────────────────────


def _partition_holds(result: FilterResult, candidates: Sequence[str]) -> None:
    assert_partition(result, candidates)
    for step in result.funnel:
        assert step.after <= step.before
        assert step.after + step.may_qualify <= step.before


def test_a_known_passing_model_is_never_dropped() -> None:
    rng = random.Random(141)
    for _ in range(40):
        n = rng.randint(1, 12)
        threshold = rng.randint(0, 40)
        cids = [f"lab/m{i}" for i in range(n)]
        rows = {}
        estimates = {}
        passing = []
        for cid in cids:
            ctx = rng.randint(0, 80)
            rows[cid] = {"model.context_window": ctx}
            estimates[cid] = {"software_engineering": float(rng.randint(0, 5))}
            if ctx >= threshold:
                passing.append(cid)
        result, _, _ = run(
            f"model.context_window >= {threshold}", "software_engineering >= 0",
            "model.context_window >= 100000 soft(0.2)", rows=rows, estimates=estimates,
        )
        for cid in passing:
            assert cid in result.feasible
            assert cid not in names(result, "eliminated")
            assert cid not in names(result, "maybe")
        _partition_holds(result, cids)


def test_an_unknown_capability_value_lands_in_may_qualify() -> None:
    rng = random.Random(1410)
    for _ in range(40):
        n = rng.randint(1, 10)
        cids = [f"lab/m{i}" for i in range(n)]
        gap = rng.randrange(n)
        rows = {}
        for i, cid in enumerate(cids):
            if i == gap:
                rows[cid] = {
                    "model.context_window": FactValue("unknown"), "software_engineering": 5, "licence.commercial_use": "permitted",
                }
            else:
                rows[cid] = {
                    "model.context_window": rng.randint(0, 30), "software_engineering": 5, "licence.commercial_use": "permitted",
                }
        result, _, _ = run("model.context_window >= 10", "licence.commercial_use = permitted", rows=rows)
        target = cids[gap]
        assert target in names(result, "maybe")
        assert target not in result.feasible
        assert target not in names(result, "eliminated")
        assert "model.context_window" in result.may_qualify[names(result, "maybe").index(target)].unknown
        _partition_holds(result, cids)


def test_a_governance_unknown_never_passes() -> None:
    rng = random.Random(1411)
    for trial in range(40):
        n = rng.randint(1, 10)
        cids = [f"lab/m{i}" for i in range(n)]
        gap = rng.randrange(n)
        state = "unknown" if trial % 2 == 0 else rng.choice(("not_disclosed", "requires_contract"))
        rows = {}
        for i, cid in enumerate(cids):
            if i == gap:
                rows[cid] = {"licence.commercial_use": FactValue(state), "model.context_window": 20}
            else:
                rows[cid] = {"licence.commercial_use": "permitted", "model.context_window": 20}
        result, _, _ = run("model.context_window >= 1", "licence.commercial_use = permitted", rows=rows)
        target = cids[gap]
        assert target not in result.feasible
        assert target not in names(result, "maybe")
        row = next(item for item in result.eliminated if item.candidate == target)
        assert row.unverified and row.surface == UNVERIFIED_MAY_QUALIFY and row.value is None
        _partition_holds(result, cids)


def test_filter_is_deterministic() -> None:
    rows = {
        "lab/a": {"model.context_window": 10, "licence.commercial_use": "permitted"},
        "lab/b": {"model.context_window": FactValue("unknown"), "licence.commercial_use": "permitted"},
        "lab/c": {"model.context_window": 3, "licence.commercial_use": "prohibited"},
    }
    first, _, _ = run("model.context_window >= 5", "licence.commercial_use = permitted", rows=rows)
    second, _, _ = run("model.context_window >= 5", "licence.commercial_use = permitted", rows=rows)
    assert first == second
    assert list(first.feasible) == ["lab/a"]


def test_funnel_and_elimination_text_is_rendered_only_when_read(monkeypatch) -> None:
    import decision.filter as filtering

    rendered = []
    original = filtering.render_condition

    def record(condition):
        rendered.append(condition)
        return original(condition)

    monkeypatch.setattr(filtering, "render_condition", record)
    result, _, _ = run(
        "model.context_window >= 10",
        rows={
            "lab/pass": {"model.context_window": 20},
            "lab/fail": {"model.context_window": 5},
        },
    )
    assert rendered == []
    assert result.funnel[0].condition == "model.context_window >= 10"
    assert result.eliminated[0].condition == "model.context_window >= 10"
    assert len(rendered) == 2


def _scan_leg(value: FactValue, predicate) -> str:
    if value.state != "known":
        return "unknown"
    return "pass" if predicate(value.value) else "fail"


def test_bitset_index_matches_a_brute_force_scan_on_randomized_facts() -> None:
    rng = random.Random(152)
    states = ("unknown", "not_disclosed", "requires_contract")
    for _ in range(30):
        rows: dict[str, dict[str, object]] = {}
        for i in range(rng.randint(1, 14)):
            cid = f"lab/m{i:02d}"
            context: object = rng.randint(1, 300)
            if rng.random() < 0.25:
                context = FactValue(rng.choice(states))
            openness: object = rng.choice(("open_weights", "closed_weights"))
            if rng.random() < 0.2:
                openness = FactValue(rng.choice(states))
            modalities: object = sorted(rng.sample(
                ["text", "image", "audio", "document"], rng.randint(1, 4),
            ))
            if rng.random() < 0.2:
                modalities = FactValue(rng.choice(states))
            rows[cid] = {
                "model.context_window": context,
                "model.weights_openness": openness,
                "model.input_modalities": modalities,
            }
        index = loaded_index(rows)
        threshold = rng.randint(1, 300)
        low, high = sorted((rng.randint(1, 300), rng.randint(1, 300)))
        queries = (
            ("model.context_window", "=", threshold, lambda value: value == threshold),
            ("model.context_window", "!=", threshold, lambda value: value != threshold),
            ("model.context_window", "<", threshold, lambda value: value < threshold),
            ("model.context_window", "<=", threshold, lambda value: value <= threshold),
            ("model.context_window", ">", threshold, lambda value: value > threshold),
            ("model.context_window", ">=", threshold, lambda value: value >= threshold),
            ("model.context_window", "between", (low, high), lambda value: low <= value <= high),
            ("model.weights_openness", "in", ["open_weights"],
             lambda value: value == "open_weights"),
            ("model.weights_openness", "not_in", ["closed_weights"],
             lambda value: value != "closed_weights"),
            ("model.input_modalities", "=", ["image", "text"],
             lambda value: sorted(value) == ["image", "text"]),
            ("model.input_modalities", "contains", "image", lambda value: "image" in value),
            ("model.input_modalities", "contains_all", ["image", "text"],
             lambda value: {"image", "text"} <= set(value)),
            ("model.input_modalities", "contains_any", ["audio", "image"],
             lambda value: bool({"audio", "image"} & set(value))),
        )
        for facet_id, op, arg, predicate in queries:
            got = index.ids_where(facet_id, op, arg)
            expected = {"pass": set(), "fail": set(), "unknown": set()}
            for cid in index.candidates():
                expected[_scan_leg(index.fact(cid, facet_id), predicate)].add(cid)
            assert set(index.ids(got.passing)) == expected["pass"]
            assert set(index.ids(got.failing)) == expected["fail"]
            assert set(index.ids(got.unknown)) == expected["unknown"]


def test_nested_filter_matches_a_brute_force_scan_on_randomized_evidence() -> None:
    rng = random.Random(152_141)
    benchmark = "evidence.benchmark"
    independent = {
        "benchmark_author", "independent", "independent_evaluator", "modelspec",
        "outcome_protocol",
    }
    states = ("unknown", "not_disclosed", "requires_contract")
    for _ in range(30):
        rows: dict[str, dict[str, object]] = {}
        evidence: dict[tuple[str, str], tuple[EvidenceValue, ...]] = {}
        source: dict[str, tuple[FactValue, FactValue, tuple[EvidenceValue, ...]]] = {}
        for i in range(rng.randint(1, 12)):
            cid = f"lab/m{i:02d}"
            context = FactValue("known", rng.randint(1, 300))
            if rng.random() < 0.25:
                context = FactValue(rng.choice(states))
            openness = FactValue("known", rng.choice(("open_weights", "closed_weights")))
            if rng.random() < 0.2:
                openness = FactValue(rng.choice(states))
            measurements = tuple(
                evidence_row(
                    benchmark,
                    rng.randint(0, 100),
                    measured_by=rng.choice(("independent", "provider_self_report")),
                    effort=rng.choice(("low", "high")),
                    date=rng.choice((date(2026, 5, 1), date(2026, 7, 1), None)),
                )
                for _ in range(rng.randint(0, 3))
            )
            rows[cid] = {
                "model.context_window": context,
                "model.weights_openness": openness,
            }
            evidence[(cid, benchmark)] = measurements
            source[cid] = (context, openness, measurements)

        low, high = sorted((rng.randint(1, 250), rng.randint(50, 300)))
        ceiling = rng.randint(100, 300)
        evidence_threshold = rng.randint(20, 80)
        condition = (
            f"all(any(model.context_window in [{low}, {high}]; "
            "model.weights_openness in {open_weights}); "
            f"not(model.context_window > {ceiling}); "
            f"{benchmark} >= {evidence_threshold} @independent @effort(low) "
            "measured_after 2026-06-01)"
        )
        result, _, _ = run(condition, rows=rows, evidence=evidence)

        expected = {"pass": set(), "fail": set(), "unknown": set()}
        for cid, (context, openness, measurements) in source.items():
            if openness.state != "known" or openness.value != "open_weights":
                expected["fail"].add(cid)
                continue
            window = _scan_leg(context, lambda value: low <= value <= high)
            open_weights = _scan_leg(openness, lambda value: value == "open_weights")
            first = tri_or(window, open_weights)
            below_ceiling = tri_not(_scan_leg(context, lambda value: value > ceiling))
            admitted = [
                row.value for row in measurements
                if row.verified
                and row.measured_by in independent
                and row.effort == "low"
                and row.date is not None
                and row.date > date(2026, 6, 1)
            ]
            evidence_leg = (
                "unknown" if not admitted
                else "pass" if any(value >= evidence_threshold for value in admitted)
                else "fail"
            )
            expected[tri_and(tri_and(first, below_ceiling), evidence_leg)].add(cid)

        assert set(result.feasible) == expected["pass"]
        assert {row.candidate for row in result.may_qualify} == expected["unknown"]
        assert {row.candidate for row in result.eliminated} == expected["fail"]


@pytest.mark.perf
def test_filtering_a_30_candidate_index_is_sub_millisecond(tmp_path) -> None:
    facets = registry.default()
    built = build_snapshot(
        thirty_models(include_offerings=False), registry=facets, as_of=date(2026, 9, 24),
    )
    path = tmp_path / "thirty.json.gz"
    built.write(path, key=None, ed25519_signer=None)
    index = load_snapshot(path, key=None, public_keys={})
    assert len(index.candidates()) == 30
    spec = c.parse_spec({
        "spec_version": 1,
        "snapshot": index.snapshot_id,
        "optimize": {"max": "model.context_window"},
        "where": [
            "model.weights_openness = open_weights",
            "model.weights_openness in {open_weights, closed_weights}",
            "model.context_window >= 8000",
            "model.context_window in [40000, 224000]",
            "any(model.context_window >= 100000; model.context_window <= 80000)",
            "not(model.weights_openness = closed_weights)",
            "evidence.benchmark >= 25 @independent",
            "model.context_window >= 200000 soft(0.2)",
        ],
    }, facets=facets.facet)
    resolved = resolve(spec, facets=facets.facet)
    result = filter_apply(resolved, index)
    assert_partition(result, index.candidates())
    assert result.feasible == (
        "lab1/model-07", "lab1/model-13", "lab1/model-19", "lab1/model-25",
        "lab3/model-09", "lab3/model-15", "lab3/model-21", "lab3/model-27",
        "lab5/model-17", "lab5/model-23",
    )
    assert [step.after for step in result.funnel] == [15, 15, 15, 12, 11, 11, 10, 10]
    assert result.penalties[0].penalty == 0.2
    assert "lab1/model-07" in result.penalties[0].failing
    for _ in range(5):
        filter_apply(resolved, index)
    # Best of many, with GC paused: a shared CI runner under xdist adds noise
    # that says nothing about the filter. The bound itself stays at 1 ms.
    samples = []
    gc.disable()
    try:
        for _ in range(200):
            start = time.perf_counter()
            filter_apply(resolved, index)
            samples.append(time.perf_counter() - start)
    finally:
        gc.enable()
    best = min(samples)
    assert best < 0.001, f"filtering took {best * 1000:.3f} ms (best of 200)"


def test_strict_capability_ceiling_excludes_estimate_at_threshold() -> None:
    """software_engineering < lab/b's fitted value keeps lab/a and drops lab/b."""
    from decision.engine import decide
    from decision.registry import facet
    from decision.snapshot import SnapshotInputs, load_built_snapshot
    from tests.snapshot_records import SOURCES, evidence, model

    metadata = {"direction": "higher_is_better", "sample_size": 500, "random_baseline": 0}
    snapshot = load_built_snapshot(build_snapshot(SnapshotInputs(
        models=[model("lab/a", context=8000), model("lab/b", context=16000)],
        evidence=[
            evidence("lab/a", "swe_bench_pro", 60),
            evidence("lab/b", "swe_bench_pro", 70),
        ],
        sources=SOURCES,
        benchmark_domains={"swe_bench_pro": [("software_engineering", "direct")]},
        benchmark_metadata={"swe_bench_pro": metadata},
    ), as_of=date(2026, 9, 25)))
    estimate = snapshot.capability_estimate("lab/b", "software_engineering")
    assert estimate is not None
    assert estimate.value == 0.585283977
    spec = c.parse_spec({
        "spec_version": 1,
        "where": [{"facet": "software_engineering", "op": "<", "value": estimate.value}],
        "optimize": {"max": "model.context_window"},
        "explain": "none",
    }, facets=facet)
    answer = decide(spec, snapshot, facets=facet)
    assert answer.status == "answered"
    assert answer.answer.members == ["lab/a"]
    assert [row.offering.model for row in answer.results] == ["lab/a"]


# ── not applicable (MODEL-638, design §8.3) ───────────────────────────────

NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"
EMBEDDER = "lab/embed"
VECTORISER = "lab/vector"
VECTORISER_OFFERING = f"sambanova/{VECTORISER}/global/standard"
TOOLS = "feature.tool_calling"
OUTPUT = "model.max_output_tokens"


def _card(mid: str, tools: object, output: object) -> dict:
    """A text model with tool calling, an output cap, a commercial licence and a release date."""
    def row(facet_id: str, value: object) -> dict:
        if isinstance(value, FactValue):
            return fact("model", mid, facet_id, None, state=value.state)
        return fact("model", mid, facet_id, value)

    return model(mid, facts=[
        *model(mid)["facts"], row(TOOLS, tools), row(OUTPUT, output),
        row("licence.commercial_use", "permitted"), row("model.release_date", "2025-01-01"),
    ])


@pytest.fixture(scope="module")
def na_registry(tmp_path_factory):
    """The shipped registry with two rules: tool calling and the output cap do not apply
    to a vectoriser."""
    return registry_with_not_applicable(
        tmp_path_factory.mktemp("na"),
        {TOOLS: {"vectoriser": NA_SENTENCE}, OUTPUT: {"vectoriser": NA_SENTENCE}},
    )


@pytest.fixture(scope="module")
def na_index(na_registry):
    """Three text models and an embedding model, none sold, so each is its own row. The
    embedding model has no licence or release date: those are unknown for it."""
    return loaded_inputs(SnapshotInputs(
        models=[
            _card("lab/alpha", True, 8000),
            _card("lab/beta", False, 4000),
            _card("lab/quiet", True, FactValue("not_disclosed")),
            embedding_model(EMBEDDER),
        ],
        offerings=[], evidence=[], sources=SOURCES,
    ), registry=na_registry)


@pytest.fixture(scope="module")
def na_sold_index(na_registry):
    """A text model and an embedding model, each sold through one offering."""
    return loaded_inputs(SnapshotInputs(
        models=[_card("lab/alpha", True, 8000), embedding_model(VECTORISER)],
        offerings=[offering("lab/alpha"), offering(VECTORISER)], evidence=[], sources=SOURCES,
    ), registry=na_registry)


def na_run(index, *where: str) -> FilterResult:
    return filter_apply(resolve(spec_of(*where), facets=registry.facet), index)


def reason(result: FilterResult, cid: str):
    (found,) = [row for row in result.eliminated if row.candidate == cid]
    return found


LEAF_FORMS = (
    f"{OUTPUT} = 4000",
    f"{OUTPUT} != 4000",
    f"{OUTPUT} < 4000",
    f"{OUTPUT} <= 4000",
    f"{OUTPUT} > 4000",
    f"{OUTPUT} >= 4000",
    f"{OUTPUT} in [1000, 9000]",
    f"{OUTPUT} in {{4000, 8000}}",
    f"{OUTPUT} not in {{4000, 8000}}",
    f"known({OUTPUT})",
    f"{OUTPUT} >= model(lab/alpha)",
    f"{OUTPUT} >= best(1000)",
)


#: The index as the engine hands it to the filter: bare, through ``ComputedFacets``
#: (``with_computed``), through a ``BenchmarkExclusionView`` (``excluding_benchmarks``), and
#: through the first over the second, the engine's own order.
INDEX_VIEWS = ("snapshot", "computed", "benchmark_exclusion", "both")


def _view(index, view: str):
    from decision.capability import BenchmarkExclusionView, fit_capabilities
    from decision.computed import with_computed

    if view in ("benchmark_exclusion", "both"):
        fit = fit_capabilities((), {}, as_of=date(2026, 9, 25))
        index = BenchmarkExclusionView(index, frozenset({"bench_00"}), fit)
    if view in ("computed", "both"):
        index = with_computed(index, c.DEFAULT_TASK_TOKENS)
    return index


@pytest.mark.parametrize("view", INDEX_VIEWS)
@pytest.mark.parametrize("text", LEAF_FORMS)
def test_every_leaf_on_a_fact_that_does_not_apply_is_not_applicable(na_index, text,
                                                                    view) -> None:
    na_index = _view(na_index, view)
    resolved = resolve(spec_of(text), facets=registry.facet)
    state = _Run(resolved, na_index)
    state.anchor = state.universe
    bits = state._eval(resolved.conditions[0])
    assert _leg_of(bits, 1 << state.pos[EMBEDDER]) == "not_applicable"
    for cid in ("lab/alpha", "lab/beta", "lab/quiet"):
        assert _leg_of(bits, 1 << state.pos[cid]) != "not_applicable"
    out = na_run(na_index, text)
    assert EMBEDDER in names(out, "eliminated")
    assert EMBEDDER not in names(out, "feasible") + names(out, "maybe")
    assert reason(out, EMBEDDER).not_applicable is True
    assert reason(out, EMBEDDER).unverified is False


@pytest.mark.parametrize("view", INDEX_VIEWS)
def test_a_may_qualify_row_does_not_list_a_fact_that_does_not_apply_as_unknown(na_index, view):
    out = na_run(_view(na_index, view),
                 "any(feature.tool_calling = true; model.release_date >= 2020-01-01)")
    (row,) = [row for row in out.may_qualify if row.candidate == EMBEDDER]
    assert row.unknown == ("model.release_date",)


def test_a_negative_condition_does_not_pass_a_model_the_fact_does_not_apply_to(na_index):
    for text in ("feature.tool_calling != true", "not(feature.tool_calling = true)"):
        out = na_run(na_index, text)
        assert EMBEDDER in names(out, "eliminated")
        assert EMBEDDER not in names(out, "feasible") + names(out, "maybe")
        assert reason(out, EMBEDDER).not_applicable is True


@pytest.mark.parametrize("policy", ["pass", "list", "fail"])
def test_the_unknown_policy_does_not_touch_it(na_index, policy):
    out = na_run(na_index, f"feature.tool_calling = true unknown({policy})")
    assert EMBEDDER in names(out, "eliminated") and EMBEDDER not in names(out, "maybe")
    assert reason(out, EMBEDDER).not_applicable is True
    assert reason(out, EMBEDDER).unverified is False


def test_a_class_scope_keeps_the_model(na_index):
    out = na_run(na_index, "any(model.class = vectoriser; feature.tool_calling = true)")
    assert EMBEDDER in out.feasible


@pytest.mark.parametrize("text", [
    f"all({TOOLS} = true soft(0.2); {OUTPUT} >= 5000 soft(0.1))",
    f"any({TOOLS} = true soft(0.2); {OUTPUT} >= 5000 soft(0.1))",
    f"not({TOOLS} = true soft(0.2))",
], ids=["all", "any", "not"])
def test_a_group_with_no_hard_part_passes(na_index, text):
    """Its soft parts fail, are unknown or do not apply, and still remove no model."""
    out = na_run(na_index, text)
    assert names(out, "feasible") == sorted(["lab/alpha", "lab/beta", "lab/quiet", EMBEDDER])
    assert names(out, "maybe") == names(out, "eliminated") == []
    assert out.penalties[0].failing == ("lab/beta",)
    assert out.penalties[0].not_applicable == (EMBEDDER,)


def test_a_soft_condition_charges_the_full_penalty(na_index):
    out = na_run(na_index, "feature.tool_calling = true soft(0.2)")
    assert EMBEDDER in out.feasible and out.penalties[0].not_applicable == (EMBEDDER,)
    assert out.penalties[0].failing == ("lab/beta",)
    assert out.penalties[0].unknown == ()


def test_the_engine_charges_a_soft_condition_on_a_fact_that_does_not_apply(na_index, monkeypatch):
    from decision import engine

    out = na_run(na_index, "feature.tool_calling = true soft(0.2)")
    charged: dict = {}
    monkeypatch.setattr(engine, "optimise",
                        lambda *args, penalties, **kwargs: charged.update(penalties))
    engine.run_optimise(na_index, out, SimpleNamespace(optimize=None), {}, frozenset())
    assert charged == {
        "lab/beta": {"feature.tool_calling = true soft(0.2)": 0.2},
        EMBEDDER: {"feature.tool_calling = true soft(0.2)": 0.2},
    }


def test_the_elimination_names_the_fact_and_carries_no_value(na_index):
    out = na_run(na_index, "feature.tool_calling = true")
    gone = reason(out, EMBEDDER)
    assert (gone.condition, gone.facet, gone.value, gone.threshold) == (
        "feature.tool_calling = true", TOOLS, None, True)
    assert gone.not_applicable is True and gone.unverified is False and gone.surface is None
    failed = reason(out, "lab/beta")
    assert failed.not_applicable is False and failed.value is False


def test_an_offering_of_the_model_is_eliminated_the_same_way(na_index, na_sold_index):
    """Review Focus 1: the offering answers its model's fact, so it leaves the same way."""
    bare = reason(na_run(na_index, "feature.tool_calling = true"), EMBEDDER)
    out = na_run(na_sold_index, "feature.tool_calling = true")
    sold = reason(out, VECTORISER_OFFERING)
    fields = ("condition", "value", "threshold", "facet", "unverified", "not_applicable",
              "surface")
    assert {f: getattr(sold, f) for f in fields} == {f: getattr(bare, f) for f in fields}
    assert names(out, "feasible") == ["sambanova/lab/alpha/global/standard"]
    assert names(out, "maybe") == []
    # The bare model row is represented by its offering and is not reported.
    assert VECTORISER not in names(out, "eliminated")


def test_a_self_host_weights_fact_that_does_not_apply_is_not_unverified(na_index):
    class NoWeights(RecordingSnapshot):
        def fact(self, cid: str, facet_id: str):
            if cid == EMBEDDER and facet_id == "model.weights_openness":
                return FactValue("not_applicable")
            return self.snapshot.fact(cid, facet_id)

    out = na_run(NoWeights(na_index), "model.context_window >= 1")
    gone = reason(out, EMBEDDER)
    assert gone.condition == "model.weights_openness = open_weights unknown(fail)"
    assert gone.not_applicable is True and gone.unverified is False
    assert gone.value is None and gone.surface is None


def test_a_reference_whose_own_fact_does_not_apply_is_an_unknown_reference(na_index):
    """Review Focus 5: model(X) with X's fact not applicable answers as when X's is unknown."""
    na_ref = na_run(na_index, f"{OUTPUT} >= model({EMBEDDER})")
    unknown_ref = na_run(na_index, f"{OUTPUT} >= model(lab/quiet)")
    for out in (na_ref, unknown_ref):
        assert names(out, "feasible") == []
        assert names(out, "maybe") == ["lab/alpha", "lab/beta", "lab/quiet"]
        assert names(out, "eliminated") == [EMBEDDER]
        assert reason(out, EMBEDDER).not_applicable is True
    assert [row.unknown for row in na_ref.may_qualify] == [
        row.unknown for row in unknown_ref.may_qualify]


def test_best_ignores_rows_the_fact_does_not_apply_to(na_index):
    out = na_run(na_index, f"{OUTPUT} >= best(5000)")
    assert names(out, "feasible") == ["lab/alpha", "lab/beta"]
    assert reason(out, EMBEDDER).not_applicable is True
    assert names(out, "maybe") == ["lab/quiet"]


@pytest.mark.parametrize(("condition", "disposition", "not_applicable"), [
    # all: fail, then not applicable, then unknown, then pass.
    ("all(feature.tool_calling = true; licence.commercial_use = permitted)", "eliminated", True),
    ("all(feature.tool_calling = true; model.release_date >= 2020-01-01)", "eliminated", True),
    ("all(feature.tool_calling = true; model.context_window >= 1000000)", "eliminated", False),
    ("all(feature.tool_calling = true; model.context_window >= 1)", "eliminated", True),
    ("all(feature.tool_calling = true unknown(pass); model.context_window >= 1)",
     "eliminated", True),
    ("all(feature.tool_calling = true; model.release_date >= 2020-01-01) unknown(pass)",
     "eliminated", True),
    # any: pass, then unknown, then not applicable, then fail.
    ("any(feature.tool_calling = true; model.release_date >= 2020-01-01)", "maybe", False),
    ("any(feature.tool_calling = true; model.context_window >= 1000000)", "eliminated", True),
    ("any(feature.tool_calling = true; model.context_window >= 1)", "feasible", False),
    ("any(feature.tool_calling = true unknown(pass); model.context_window >= 1000000)",
     "eliminated", True),
    ("any(feature.tool_calling = true; licence.commercial_use = permitted)", "eliminated", False),
    # not: swaps pass and fail only.
    ("not(all(feature.tool_calling = true; model.release_date >= 2020-01-01))",
     "eliminated", True),
    ("not(any(feature.tool_calling = true; model.release_date >= 2020-01-01))", "maybe", False),
    ("not(any(feature.tool_calling = true; model.context_window >= 1000000))",
     "eliminated", True),
    ("not(any(all(feature.tool_calling = true; model.context_window >= 1); "
     "model.context_window >= 1000000))", "eliminated", True),
    ("not(any(all(feature.tool_calling = true; model.context_window >= 1); "
     "model.context_window >= 1))", "eliminated", False),
    # The two negated forms differ on purpose (docs/design/not-applicable-state.md, 8.3).
    ("any(not(feature.tool_calling = true); not(model.release_date >= 2020-01-01))",
     "maybe", False),
    ("any(feature.tool_calling = true; model.release_date >= 2020-01-01) unknown(pass)",
     "feasible", False),
    # unknown(fail) below the top level: a fact that does not apply is not folded into fail.
    ("not(feature.tool_calling = true unknown(fail))", "eliminated", True),
    ("not(all(feature.tool_calling = true unknown(fail); model.context_window >= 1))",
     "eliminated", True),
    ("any(feature.tool_calling = true unknown(fail); model.context_window >= 1000000)",
     "eliminated", True),
])
def test_groups_carry_not_applicable_as_the_tables_say(na_index, condition, disposition,
                                                       not_applicable):
    out = na_run(na_index, condition)
    assert {kind for kind in ("feasible", "maybe", "eliminated")
            if EMBEDDER in names(out, kind)} == {disposition}
    if disposition == "eliminated":
        gone = reason(out, EMBEDDER)
        assert gone.not_applicable is not_applicable
        if not_applicable:
            assert gone.unverified is False and gone.facet == TOOLS and gone.value is None
    assert_partition(out, na_index.candidates())


@pytest.mark.parametrize(("condition", "disposition"), [
    ("any(feature.tool_calling = true; model.release_date >= 2020-01-01) unknown(pass)", "feasible"),
    ("any(feature.tool_calling = true; model.release_date >= 2020-01-01) unknown(list)", "maybe"),
    ("any(feature.tool_calling = true; model.release_date >= 2020-01-01) unknown(fail)",
     "eliminated"),
    # A governance fact's default policy is fail.
    ("any(feature.tool_calling = true; licence.commercial_use = permitted)", "eliminated"),
])
def test_an_unknown_branch_of_any_leaves_it_to_the_unknown_policy(na_index, condition,
                                                                  disposition):
    out = na_run(na_index, condition)
    assert {kind for kind in ("feasible", "maybe", "eliminated")
            if EMBEDDER in names(out, kind)} == {disposition}
    if disposition == "eliminated":
        gone = reason(out, EMBEDDER)
        assert gone.unverified is True and gone.not_applicable is False


@pytest.mark.parametrize(("condition", "disposition", "charged"), [
    ("all(feature.tool_calling = true soft(0.2); model.context_window >= 1)", "feasible", True),
    ("any(feature.tool_calling = true soft(0.2); model.context_window >= 1000000)",
     "eliminated", True),
])
def test_a_soft_part_takes_no_part_in_its_groups_result(na_index, condition, disposition,
                                                        charged):
    out = na_run(na_index, condition)
    assert {kind for kind in ("feasible", "maybe", "eliminated")
            if EMBEDDER in names(out, kind)} == {disposition}
    if disposition == "eliminated":
        assert reason(out, EMBEDDER).not_applicable is False
    assert (EMBEDDER in out.penalties[0].not_applicable) is charged


def test_a_may_qualify_row_the_next_condition_does_not_apply_to_is_eliminated(na_index):
    out = na_run(na_index, "model.release_date >= 2020-01-01", "feature.tool_calling = true")
    assert out.funnel[0].may_qualify == 1
    assert names(out, "maybe") == []
    assert reason(out, EMBEDDER).not_applicable is True
    assert_partition(out, na_index.candidates())


def test_the_funnel_adds_up_when_a_fact_does_not_apply(na_index):
    out = na_run(na_index, "feature.tool_calling = true", f"{OUTPUT} >= 1")
    assert_partition(out, na_index.candidates())
    first, second = out.funnel
    gone_first = [row for row in out.eliminated if row.condition == first.condition]
    assert (first.before, first.after, first.may_qualify, len(gone_first)) == (4, 2, 0, 2)
    assert (second.before, second.after, second.may_qualify) == (2, 1, 1)
    assert len(out.feasible) + len(out.may_qualify) + len(out.eliminated) == 4
