"""MODEL-135: the decision contract.

The contract comes before the engine so the engine tickets (MODEL-141, 142,
145) can build against it in parallel. These tests hold what a caller relies
on: every type round-trips, the condition grammar reads the same in its YAML
and compact forms, an invalid spec names the condition, field and reason, the
spec hash is canonical, and the public document, the generated JSON Schema and
the types agree.

Facet validation uses the real MODEL-133 registry.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import textwrap
from datetime import date
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from decision import contract as c  # noqa: E402
from decision import decide  # noqa: E402
from decision.registry import facet as registry_facet  # noqa: E402
from decision.schema import output_enums, widened  # noqa: E402

DOC = REPO_ROOT / "docs" / "decision-contract.md"
SCHEMA = REPO_ROOT / "docs" / "decision-contract.schema.json"
BASELINE = REPO_ROOT / "tests" / "fixtures" / "contract-output-enums.json"


#: Loads the contract as the Worker's older pydantic sees it: no native exclude_if.
LEGACY_PYDANTIC = textwrap.dedent("""
    import json
    import pydantic
    from pydantic.fields import FieldInfo

    native_field = pydantic.Field
    def legacy_field(*args, **kwargs):
        predicate = kwargs.pop("exclude_if", None)
        if predicate is not None:
            extra = dict(kwargs.pop("json_schema_extra", None) or {})
            extra["exclude_if"] = predicate
            kwargs["json_schema_extra"] = extra
        return native_field(*args, **kwargs)

    pydantic.Field = legacy_field
    # Hide native support from the feature probe while preserving the
    # actual slots that pydantic needs to copy FieldInfo instances.
    class LegacySlots(tuple):
        def __contains__(self, name):
            return name != "exclude_if" and super().__contains__(name)
    FieldInfo.__slots__ = LegacySlots(FieldInfo.__slots__)
    from decision import contract as c
    assert c.NATIVE_EXCLUDE_IF is False
""")


def test_offering_identifiers_serialize_in_pre_212_compatibility_mode() -> None:
    """Run the Worker's serializer even when the test env has native exclude_if."""
    script = LEGACY_PYDANTIC + textwrap.dedent("""
        field = c.OfferingRef.model_fields["api_model_id"]
        assert getattr(field, "exclude_if", None) is None
        assert callable(field.json_schema_extra["exclude_if"])

        rows = [
            c.OfferingRef(model="lab/alpha"),
            c.OfferingRef(model="lab/alpha", api_model_id=None, router_slug=None),
            c.OfferingRef(model="lab/alpha", api_model_id="Alpha.API-1",
                          router_slug="router/alpha-v1"),
        ]
        print(json.dumps([
            {"dump": row.model_dump(mode="json"),
             "json": json.loads(row.model_dump_json()),
             "nested": c.CandidateValues(offering=row).model_dump(mode="json")}
            for row in rows
        ]))
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT,
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    absent = {"model": "lab/alpha", "provider": None, "region": None, "tier": None}
    present = absent | {"api_model_id": "Alpha.API-1", "router_slug": "router/alpha-v1"}
    expected = []
    for offering in (absent, absent, present):
        expected.append({
            "dump": offering,
            "json": offering,
            "nested": {"offering": offering, "facts": [], "contributions": [], "evidence": []},
        })
    assert json.loads(result.stdout) == expected


# ── not_applicable: the fifth fact state (MODEL-639) ─────────────────────

NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"
NA_OFFERING = {"model": "lab/alpha"}
NA_FACETS = [{"facet": "feature.tool_calling", "reason": NA_SENTENCE}]

#: Each type that gained a not-applicable field: a row without it, the field, and a row with it.
NOT_APPLICABLE_FIELDS = [
    ("Contribution", {"dimension": "feature.tool_calling"}, "not_applicable_reason",
     {"dimension": "feature.tool_calling", "preference_status": "not_applicable",
      "not_applicable_reason": NA_SENTENCE}),
    ("CandidateValues", {"offering": NA_OFFERING}, "not_applicable_facets",
     {"offering": NA_OFFERING, "not_applicable_facets": NA_FACETS}),
    ("ModelOffering", {"offering": NA_OFFERING, "status": "ranked"}, "not_applicable_facets",
     {"offering": NA_OFFERING, "status": "ranked", "not_applicable_facets": NA_FACETS}),
    ("ModelEvidence", {"model": "lab/alpha", "status": "ranked", "offering": NA_OFFERING},
     "not_applicable_facets",
     {"model": "lab/alpha", "status": "ranked", "offering": NA_OFFERING,
      "not_applicable_facets": NA_FACETS}),
    ("ModelElimination", {"model": "lab/alpha", "condition": "feature.tool_calling = true"},
     "not_applicable",
     {"model": "lab/alpha", "condition": "feature.tool_calling = true",
      "not_applicable": ["feature.tool_calling"]}),
    ("OfferingElimination", {"offering": NA_OFFERING, "condition": "feature.tool_calling = true"},
     "not_applicable",
     {"offering": NA_OFFERING, "condition": "feature.tool_calling = true",
      "not_applicable": ["feature.tool_calling"]}),
    ("ComparisonFact",
     {"facet": "feature.tool_calling", "state": "unknown", "value": None, "unit": None},
     "not_applicable_reason",
     {"facet": "feature.tool_calling", "state": "not_applicable", "value": None, "unit": None,
      "not_applicable_reason": NA_SENTENCE}),
]


def test_the_three_contract_versions() -> None:
    assert (c.CONTRACT_VERSION, c.MODEL_COMPARISON_VERSION, c.BOUNDED_VERSION) == (
        "3.0", "2.0", "2.0")


@pytest.mark.parametrize("name, empty, field, filled", NOT_APPLICABLE_FIELDS,
                         ids=[entry[0] for entry in NOT_APPLICABLE_FIELDS])
def test_a_not_applicable_field_is_left_out_until_it_is_filled(name, empty, field, filled) -> None:
    model_type = getattr(c, name)
    row = model_type.model_validate(empty)
    assert field not in row.model_dump(mode="json", by_alias=True)
    assert field not in json.loads(row.model_dump_json())
    assert model_type.model_validate(filled).model_dump(mode="json")[field] == filled[field]


def test_not_applicable_fields_are_left_out_on_the_workers_older_pydantic() -> None:
    script = LEGACY_PYDANTIC + textwrap.dedent(f"""
        out = []
        for name, empty, field, filled in {NOT_APPLICABLE_FIELDS!r}:
            model_type = getattr(c, name)
            out.append([field in model_type.model_validate(empty).model_dump(mode="json"),
                        field in model_type.model_validate(filled).model_dump(mode="json")])
        print(json.dumps(out))
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT,
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [[False, True]] * len(NOT_APPLICABLE_FIELDS)


def test_a_not_applicable_facet_names_the_facet_and_the_sentence() -> None:
    entry = c.NotApplicableFacet.model_validate(NA_FACETS[0])
    assert entry.model_dump(mode="json") == NA_FACETS[0]
    with pytest.raises(ValueError):
        c.NotApplicableFacet.model_validate({"facet": "feature.tool_calling"})
    with pytest.raises(ValueError):
        c.NotApplicableFacet.model_validate(NA_FACETS[0] | {"value": True})


def test_a_not_applicable_facet_without_a_sentence_is_refused_on_both_pydantic_paths() -> None:
    with pytest.raises(ValueError, match="at least 1 character"):
        c.NotApplicableFacet.model_validate(NA_FACETS[0] | {"reason": ""})
    script = LEGACY_PYDANTIC + textwrap.dedent(f"""
        try:
            c.NotApplicableFacet.model_validate({NA_FACETS[0]!r} | {{"reason": ""}})
        except ValueError as error:
            print("refused" if "at least 1 character" in str(error) else str(error))
        else:
            print("accepted")
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT,
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "refused"


def test_the_comparison_fact_states_are_the_fact_states() -> None:
    from typing import get_args

    from decision.fact_state import FACT_STATES

    assert set(get_args(c.ComparisonFact.model_fields["state"].annotation)) == set(FACT_STATES)
    assert set(FACT_STATES) <= set(c.closed_values())


NA_FACT = {"facet": "feature.tool_calling", "state": "not_applicable", "value": None,
           "unit": None, "not_applicable_reason": NA_SENTENCE}


def test_a_not_applicable_comparison_fact_carries_the_sentence_and_nothing_else() -> None:
    fact = c.ComparisonFact.model_validate(NA_FACT)
    assert fact.model_dump(mode="json") == {**NA_FACT, "record_id": None, "source_ids": []}


@pytest.mark.parametrize("change, refusal", [
    ({"value": True}, "carries no value"),
    ({"value": False}, "carries no value"),
    ({"source_ids": ["src-a"]}, "carries no value"),
    ({"record_id": "rec-a"}, "carries no value"),
    ({"citation": {"status": "cited", "sources": [{
        "source_id": "src-a", "url": "https://example.org/a", "snapshot_ref": "sha256:" + "1" * 64,
    }]}}, "carries no value"),
    ({"verified_at": "2026-09-20"}, "carries no value"),
    ({"not_applicable_reason": None}, "needs not_applicable_reason"),
    ({"not_applicable_reason": ""}, "needs not_applicable_reason"),
], ids=["value", "false-value", "sources", "record", "citation", "verified-at", "no-reason",
        "empty-reason"])
def test_a_not_applicable_comparison_fact_is_refused_with_a_value_or_a_source(
        change, refusal) -> None:
    with pytest.raises(ValueError, match=refusal):
        c.ComparisonFact.model_validate(NA_FACT | change)


@pytest.mark.parametrize("state", ["known", "unknown", "not_disclosed", "requires_contract"])
def test_only_a_not_applicable_comparison_fact_has_a_reason(state) -> None:
    row = {"facet": "feature.tool_calling", "state": state, "value": None, "unit": None}
    c.ComparisonFact.model_validate(row)
    with pytest.raises(ValueError, match="only a not_applicable fact carries not_applicable_reason"):
        c.ComparisonFact.model_validate(row | {"not_applicable_reason": NA_SENTENCE})


def test_a_preference_on_a_fact_that_does_not_apply_validates() -> None:
    row = c.Contribution.model_validate({
        "dimension": "feature.tool_calling", "preferred_value": True,
        "preference_status": "not_applicable", "not_applicable_reason": NA_SENTENCE,
    })
    dumped = row.model_dump(mode="json")
    assert dumped["preference_status"] == "not_applicable"
    assert dumped["not_applicable_reason"] == NA_SENTENCE
    assert "not_applicable" in c.closed_values()


def test_the_optimiser_spells_the_preference_status_through_the_contract() -> None:
    import inspect

    from decision import optimise

    assert optimise.DimensionContribution.__annotations__["preference_status"] == (
        "PreferenceStatus | None")
    assert optimise.PreferenceStatus is c.PreferenceStatus
    assert '"not_applicable"]' not in inspect.getsource(optimise)


# ── the DPF example, the one every section below leans on ────────────────

DPF_SPEC = """
spec_version: 1
snapshot: latest
profile: profile:acme-prod
task_type: refactor
capabilities:
  coding.rust: required
  formal_verification: preferred
where:
  - offering.price.input in [0.50, 3.00]
  - swe_bench_pro >= 55 @independent @default_effort measured_after 2026-06-01
  - any: [ offering.provider = aws-bedrock, model.weights_openness = open_weights ]
  - not: licence.commercial_use = prohibited
  - software_engineering >= model(openai/gpt-6-sol)
  - model.context_window >= 200000 soft(0.2)
optimize:
  weights: { software_engineering: 0.6, -offering.price.output: 0.3, offering.speed.throughput: 0.1 }
unknowns: default
explain: summary
limit: 20
save_as: acme-rust-refactor
"""


def _spec(text: str = DPF_SPEC) -> c.Spec:
    return c.parse_spec(text, facets=registry_facet)


# ── the compact condition grammar ─────────────────────────────────────────


COMPACT = [
    "offering.price.input in [0.5, 3.0]",
    "swe_bench_pro >= 55 @independent @default_effort measured_after 2026-06-01",
    "offering.provider = aws-bedrock",
    "licence.commercial_use != prohibited",
    "software_engineering >= model(openai/gpt-6-sol)",
    "software_engineering >= best(1.0)",
    "swe_bench_pro >= best(5) @independent soft(0.2)",
    "model.context_window >= 200000 soft(0.2)",
    "model.context_window >= 200000 soft(penalty: 0.2)",
    "origin.lab_jurisdiction in {US}",
    "origin.lab_jurisdiction not in {CN, RU}",
    "known(model.parameters_total)",
    "known(model.parameters_total) soft(0.1)",
    "swe_bench_pro > 40 @provider_self_report @max_effort",
    "swe_bench_pro > 40 @any @effort(high) @harness(claude-code@2.1) @direct",
    "offering.data.trains_on_customer_data = false unknown(fail)",
    "offering.data.trains_on_customer_data = false unknown: fail",
    "model.release_date >= 2026-01-01 unknown(pass)",
    'offering.provider = "odd value, with a comma"',
    "any(offering.provider = aws-bedrock; model.weights_openness = open_weights)",
    "all(offering.price.input <= 3; not(licence.commercial_use = prohibited)) soft(0.5)",
    "not(licence.commercial_use = prohibited) unknown(list)",
    "offering.price.input < -1.5",
]


@pytest.mark.parametrize("text", COMPACT)
def test_compact_conditions_round_trip(text: str) -> None:
    cond = c.parse_condition(text)
    rendered = c.render_condition(cond)
    again = c.parse_condition(rendered)
    assert again == cond
    assert c.render_condition(again) == rendered


@pytest.mark.parametrize("text", COMPACT)
def test_compact_and_yaml_forms_are_the_same_condition(text: str) -> None:
    cond = c.parse_condition(text)
    as_yaml = cond.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert c.parse_condition(as_yaml) == cond


def test_evidence_qualifiers_parse_into_named_fields() -> None:
    cond = c.parse_condition(
        "swe_bench_pro >= 55 @independent @default_effort @harness(codex-cli@1.4) "
        "@direct measured_after 2026-06-01"
    )
    assert isinstance(cond, c.Compare)
    q = cond.qualifiers
    assert q is not None
    assert q.measured_by == "independent"
    assert q.effort == "default"
    assert q.harness == "codex-cli@1.4"
    assert q.direct is True
    assert q.measured_after == date(2026, 6, 1)


def test_real_registry_allows_qualifiers_only_on_evidence_facets() -> None:
    from decision.registry import facet

    accepted = c.parse_spec(
        {
            "spec_version": 1,
            "where": ["swe_bench_pro >= 55 @independent"],
            "optimize": {"max": "swe_bench_pro"},
        },
        facets=facet,
    )
    assert accepted.where[0].qualifiers.measured_by == "independent"

    with pytest.raises(c.SpecError, match="qualifiers are only valid on evidence facets"):
        c.parse_spec(
            {
                "spec_version": 1,
                "where": ["model.context_window >= 128000 @independent"],
                "optimize": {"max": "model.context_window"},
            },
            facets=facet,
        )


def test_objective_terms_accept_evidence_qualifiers() -> None:
    from decision.registry import facet

    spec = c.parse_spec(
        {
            "spec_version": 1,
            "optimize": {"max": "swe_bench_pro @independent @default_effort"},
        },
        facets=facet,
    )
    assert spec.optimize.max == "swe_bench_pro"
    assert spec.optimize.qualifiers["swe_bench_pro"] == c.EvidenceQualifiers(
        measured_by="independent", effort="default"
    )
    assert '"qualifiers"' in c.canonical_json(spec)
    assert c.CONTRACT_VERSION == "3.0"


def test_relative_condition_names_the_model() -> None:
    cond = c.parse_condition("software_engineering >= model(openai/gpt-6-sol)")
    assert isinstance(cond, c.Compare)
    assert cond.value == c.ModelRef(model="openai/gpt-6-sol")


def test_best_is_a_margin_below_the_best_in_both_forms() -> None:
    compact = c.parse_condition("software_engineering >= best(1)")
    as_dict = c.parse_condition(
        {"facet": "software_engineering", "op": ">=", "value": {"best": 1.0}})
    assert compact == as_dict
    assert compact.value == c.BestRef(best=1.0)
    assert c.render_condition(compact) == "software_engineering >= best(1.0)"


def test_best_on_a_facet_without_a_number_is_rejected() -> None:
    raw = {"spec_version": 1, "where": ["model.release_date >= best(1)"],
           "optimize": {"max": "software_engineering"}}
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=registry_facet)
    [issue] = info.value.issues
    assert issue.field == "model.release_date"
    assert issue.reason == "model.release_date is a date facet; best(m) needs a numeric facet"


def test_set_values_are_canonically_ordered() -> None:
    assert c.parse_condition("x in {b, a}") == c.parse_condition("x in {a, b, a}")


def test_iso_dates_are_dates_in_both_forms() -> None:
    compact = c.parse_condition("model.release_date >= 2026-01-01")
    as_dict = c.parse_condition({"facet": "model.release_date", "op": ">=", "value": "2026-01-01"})
    assert compact == as_dict
    assert compact.value == date(2026, 1, 1)


# ── invalid conditions name the condition, the field and the reason ───────


BAD_CONDITIONS = [
    ("swe_bench_pro >= 55 @independnt", "swe_bench_pro", "@independnt"),
    ("swe_bench_pro >= 55 @independent @provider_self_report", "swe_bench_pro", "measured_by"),
    ("swe_bench_pro >=", "swe_bench_pro", "value"),
    ("offering.price.input in [3, 1]", "offering.price.input", "low"),
    ("known(model.parameters_total) unknown(list)", "model.parameters_total", "known()"),
    ("model.context_window >= 1 soft(0)", "model.context_window", "penalty"),
    ("swe_bench_pro > 1 @harness(claude-code)", "swe_bench_pro", "name@major.minor"),
    ("software_engineering >= model(GPT 6)", "software_engineering", "model"),
    ("software_engineering == 3", "software_engineering", "operator"),
    ("software_engineering <= best(1.0)", "software_engineering",
     "best(m) keeps candidates within m of the highest value; write facet >= best(m)"),
    ("software_engineering >= best(-1)", "software_engineering", "a number, 0 or more"),
    ("software_engineering >= best()", "software_engineering", "needs a margin"),
    ("software_engineering >= 3 unknown(maybe)", "software_engineering", "unknown"),
    ("software_engineering >= 3 measured_after yesterday", "software_engineering", "date"),
    ("Coding >= 3", "Coding", "facet"),
    ("x in {}", "x", "empty"),
    ("any(a = 1)", None, "at least two"),
]


@pytest.mark.parametrize(("text", "field", "reason"), BAD_CONDITIONS)
def test_bad_conditions_name_condition_field_and_reason(text, field, reason) -> None:
    with pytest.raises(c.SpecError) as info:
        c.parse_spec({"spec_version": 1, "where": [text], "optimize": {"max": "software_engineering"}},
                     facets=None)
    [issue] = info.value.issues
    assert issue.condition == text
    assert issue.field == field
    assert reason in issue.reason
    assert issue.path == "where[0]"
    # the message a person reads carries all three
    message = str(info.value)
    assert text in message and reason in message


def test_a_bad_nested_condition_points_at_its_own_path() -> None:
    raw = {
        "spec_version": 1,
        "where": ["software_engineering >= 1", {"any": ["model.weights_openness = open_weights", "software_engineering >= @x"]}],
        "optimize": {"max": "software_engineering"},
    }
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=None)
    [issue] = info.value.issues
    assert issue.path == "where[1].any[1]"
    assert issue.condition == "software_engineering >= @x"
    assert issue.field == "software_engineering"


def test_yaml_splitting_a_compact_condition_gets_a_useful_error() -> None:
    text = "spec_version: 1\noptimize: {max: software_engineering}\nwhere:\n  - software_engineering >= 1 soft(penalty: 0.2)\n"
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(text, facets=None)
    [issue] = info.value.issues
    assert "soft(0.2)" in issue.reason and "quote" in issue.reason
    assert issue.path == "where[0]"


def test_a_bad_yaml_form_condition_is_reported_too() -> None:
    raw = {"spec_version": 1, "optimize": {"max": "software_engineering"},
           "where": [{"facet": "software_engineering", "op": ">=", "value": 3, "soft": {"penalty": 2}}]}
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=None)
    [issue] = info.value.issues
    assert issue.field == "software_engineering"
    assert "penalty" in issue.reason
    assert issue.path == "where[0]"


# ── the registry: unknown facet names fail loudly ─────────────────────────


def test_unknown_facet_fails_naming_it() -> None:
    text = DPF_SPEC.replace("offering.price.input in", "input_prize in")
    with pytest.raises(c.SpecError) as info:
        _spec(text)
    [issue] = info.value.issues
    assert issue.field == "input_prize"
    # registry checks run on the parsed spec, so the condition is quoted canonically
    assert issue.condition == "input_prize in [0.5, 3.0]"
    assert "unknown facet" in issue.reason
    assert issue.path == "where[0]"


def test_every_facet_reference_is_checked() -> None:
    raw = {
        "spec_version": 1,
        "where": [{"not": "nope_a = 1"}],
        "optimize": {"weights": {"software_engineering": 1, "-nope_b": 1}},
        "profile": {"profile_version": 1, "rules": ["nope_c = true"]},
    }
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=registry_facet)
    fields = {i.field for i in info.value.issues}
    assert fields == {"nope_a", "nope_b", "nope_c"}
    paths = {i.path for i in info.value.issues}
    assert paths == {"where[0].not", "optimize.weights", "profile.rules[0]"}


def test_ordering_an_unordered_facet_is_rejected() -> None:
    raw = {"spec_version": 1, "where": ["offering.data.trains_on_customer_data >= true"],
           "optimize": {"max": "software_engineering"}}
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=registry_facet)
    [issue] = info.value.issues
    assert issue.field == "offering.data.trains_on_customer_data"
    assert "bool" in issue.reason


def test_optimising_an_unordered_facet_is_rejected() -> None:
    raw = {"spec_version": 1, "optimize": {"max": "licence.commercial_use"}}
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=registry_facet)
    [issue] = info.value.issues
    assert issue.field == "licence.commercial_use"
    assert issue.path == "optimize.max"


def test_weights_accept_a_registered_value_preference() -> None:
    raw = {
        "spec_version": 1,
        "optimize": {
            "weights": {
                "software_engineering": 0.6,
                "model.weights_openness": {"prefer": "open_weights", "weight": 0.4},
            }
        },
    }

    spec = c.parse_spec(raw, facets=registry_facet)

    preference = spec.optimize.weights["model.weights_openness"]
    assert preference.prefer == "open_weights"
    assert preference.weight == 0.4


@pytest.mark.parametrize(
    ("weights", "reason"),
    [
        ({"model.weights_openness": 1}, "preferred value"),
        ({"model.context_window": {"prefer": 128000, "weight": 1}}, "continuous"),
        ({"model.weights_openness": {"prefer": "ajar", "weight": 1}}, "registered value"),
        ({"-model.weights_openness": {"prefer": "open_weights", "weight": 1}}, "minus"),
    ],
)
def test_weights_reject_preference_forms_the_facet_does_not_support(weights, reason) -> None:
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(
            {"spec_version": 1, "optimize": {"weights": weights}},
            facets=registry_facet,
        )

    assert reason in info.value.issues[0].reason
    assert info.value.issues[0].path == "optimize.weights"


def test_weights_accept_a_boolean_preference_and_reject_a_non_boolean_one() -> None:
    def parse(prefer):
        return c.parse_spec({
            "spec_version": 1,
            "optimize": {"weights": {
                "offering.data.zero_retention": {"prefer": prefer, "weight": 1},
            }},
        }, facets=registry_facet)

    assert parse(True).optimize.weights["offering.data.zero_retention"].prefer is True
    assert parse(False).optimize.weights["offering.data.zero_retention"].prefer is False
    for wrong in ("yes", 1):
        with pytest.raises(c.SpecError) as info:
            parse(wrong)
        assert "true or false" in info.value.issues[0].reason


@pytest.mark.parametrize(
    "facet",
    ["model.weights_openness", "offering.data.zero_retention"],
)
def test_weights_reject_evidence_qualifiers_on_a_value_preference(facet) -> None:
    prefer = "open_weights" if facet == "model.weights_openness" else True
    with pytest.raises(c.SpecError) as info:
        c.parse_spec({
            "spec_version": 1,
            "optimize": {"weights": {
                f"{facet} @independent": {"prefer": prefer, "weight": 1},
            }},
        }, facets=registry_facet)

    [issue] = info.value.issues
    assert issue.field == facet
    assert "evidence qualifiers are only valid on evidence facets" in issue.reason
    assert issue.path == "optimize.weights"


@pytest.mark.parametrize(
    ("raw", "path"),
    [
        (
            {
                "spec_version": 1,
                "where": ["offering.subscription.price <= 20"],
                "optimize": {"max": "software_engineering"},
            },
            "where[0]",
        ),
        (
            {
                "spec_version": 1,
                "optimize": {"min": "offering.subscription.price"},
            },
            "optimize.min",
        ),
    ],
)
def test_record_only_subscription_facets_are_rejected(raw, path) -> None:
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=registry_facet)

    [issue] = info.value.issues
    assert issue.field == "offering.subscription.price"
    assert issue.path == path
    assert "record-only" in issue.reason
    assert "MODEL-" not in issue.reason


# ── the spec ──────────────────────────────────────────────────────────────


def test_the_dpf_example_parses() -> None:
    spec = _spec()
    assert spec.spec_version == 1
    assert spec.snapshot == "latest"
    assert spec.profile == "profile:acme-prod"
    assert spec.task_type == "refactor"
    assert spec.capabilities == {"coding.rust": "required", "formal_verification": "preferred"}
    assert len(spec.where) == 6
    assert isinstance(spec.where[2], c.AnyOf)
    assert isinstance(spec.where[3], c.NotOf)
    assert spec.optimize.weights == {"software_engineering": 0.6, "-offering.price.output": 0.3, "offering.speed.throughput": 0.1}
    assert spec.explain == "summary"
    assert spec.limit == 20
    assert spec.save_as == "acme-rust-refactor"


def test_excluded_benchmarks_are_a_canonical_optional_set() -> None:
    base = {"spec_version": 1, "optimize": {"max": "software_engineering"}}
    omitted = c.parse_spec(base, facets=registry_facet)
    empty = c.parse_spec(base | {"exclude_benchmarks": []}, facets=registry_facet)
    selected = c.parse_spec(
        base
        | {
            "exclude_benchmarks": [
                "novel_repo_work",
                "novel_patch_work",
                "novel_repo_work",
            ]
        },
        facets=registry_facet,
    )

    assert omitted.exclude_benchmarks == []
    assert selected.exclude_benchmarks == ["novel_patch_work", "novel_repo_work"]
    assert c.canonical_json(omitted) == c.canonical_json(empty)
    assert '"exclude_benchmarks":["novel_patch_work","novel_repo_work"]' in (
        c.canonical_json(selected)
    )


def test_free_text_task_is_parsed_but_rejected_in_slice_1() -> None:
    text = DPF_SPEC + 'task: "Refactor the Rust parser module"\n'
    with pytest.raises(c.SpecError) as info:
        _spec(text)
    [issue] = info.value.issues
    assert issue.field == "task"
    assert "not yet in slice 1" in issue.reason
    # the parser itself accepts it; the rejection is a slice-1 rule
    assert c.Spec.model_validate(yaml.safe_load(text)).task.startswith("Refactor")


@pytest.mark.parametrize(
    ("patch", "field", "reason"),
    [
        ({"spec_version": 2}, "spec_version", "1"),
        ({"snapshot": "yesterday"}, "snapshot", "snap_"),
        ({"profile": "acme"}, "profile", "profile:"),
        ({"explain": "verbose"}, "explain", "summary"),
        ({"limit": 0}, "limit", "1"),
        ({"save_as": "Has Spaces"}, "save_as", "pattern"),
        ({"task_type": "vibes"}, "task_type", "refactor"),
        ({"capabilities": {"software_engineering": "nice"}}, "capabilities.software_engineering", "required"),
        ({"unknowns": "pass"}, "unknowns", "default"),
        ({"wher": []}, "wher", "not a spec field"),
        ({"optimize": {}}, "optimize", "exactly one"),
        ({"optimize": {"max": "software_engineering", "min": "offering.price.input"}}, "optimize", "exactly one"),
        ({"optimize": {"weights": {"software_engineering": 0}}}, "optimize.weights", "positive"),
        ({"optimize": {"weights": {"software_engineering": 1, "-software_engineering": 1}}}, "optimize.weights", "twice"),
        ({"optimize": {"pareto": ["software_engineering"]}}, "optimize.pareto", "two"),
        ({"optimize": {"lexicographic": [{"max": "software_engineering"}]}}, "optimize.lexicographic", "two"),
        ({"optimize": {"lexicographic": [{"max": "software_engineering"}, {"min": "offering.price.input within 5%"}]}},
         "optimize.lexicographic", "last"),
    ],
)
def test_invalid_spec_fields_name_field_and_reason(patch, field, reason) -> None:
    raw = {"spec_version": 1, "optimize": {"max": "software_engineering"}} | patch
    with pytest.raises(c.SpecError) as info:
        c.parse_spec(raw, facets=None)
    issues = info.value.issues
    assert any(i.field == field and reason in i.reason for i in issues), issues


def test_optimize_is_required() -> None:
    with pytest.raises(c.SpecError) as info:
        c.parse_spec({"spec_version": 1}, facets=None)
    assert [i.field for i in info.value.issues] == ["optimize"]


def test_lexicographic_tolerances() -> None:
    spec = c.parse_spec(
        {"spec_version": 1, "optimize": {"lexicographic": [
            {"max": "offering.speed.throughput within 5%"},
            {"min": "offering.price.output", "within": 0.25},
            {"max": "software_engineering"},
        ]}},
        facets=registry_facet,
    )
    steps = spec.optimize.lexicographic
    assert steps[0].max == "offering.speed.throughput" and steps[0].within == c.Tolerance(relative=0.05)
    assert steps[1].min == "offering.price.output" and steps[1].within == c.Tolerance(absolute=0.25)
    assert steps[2].within is None


def test_duplicate_yaml_keys_are_rejected() -> None:
    with pytest.raises(c.SpecError) as info:
        c.parse_spec("spec_version: 1\nlimit: 5\nlimit: 6\noptimize: {max: software_engineering}\n",
                     facets=None)
    assert "limit" in str(info.value)


def test_inline_profile() -> None:
    spec = c.parse_spec(
        {
            "spec_version": 1,
            "optimize": {"max": "software_engineering"},
            "profile": {
                "profile_version": 1,
                "id": "profile:acme-prod",
                "offerings": [{"model": "anthropic/claude-opus-5-5", "provider": "aws-bedrock",
                               "region": "us-east-1", "tier": "enterprise"}],
                "local": [{"model": "qwen/qwen3-8-27b", "runtime": "vllm",
                           "hardware": {"class": "nvidia-dgx-spark", "count": 2,
                                        "memory_gb": 256}}],
                "harnesses": ["claude-code@2.1", "dpf-native@1.0"],
                "rules": ["origin.lab_jurisdiction in {US}", "licence.commercial_use != prohibited"],
                "budget": {"max_cost_per_task_usd": 2.0},
            },
        },
        facets=registry_facet,
    )
    assert isinstance(spec.profile, c.InventoryProfile)
    assert spec.profile.local[0].hardware.class_ == "nvidia-dgx-spark"
    assert len(spec.profile.rules) == 2


# ── the canonical spec hash ───────────────────────────────────────────────


def test_hash_has_the_published_shape() -> None:
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", c.spec_hash(_spec()))


def test_hash_is_stable_under_key_order_and_whitespace() -> None:
    reordered = """
optimize:
    weights:   {offering.speed.throughput: 0.1,   -offering.price.output: 0.3, software_engineering: 0.6}
save_as: acme-rust-refactor
limit: 20
explain:    summary
where:
  - "offering.price.input   in [0.5,3]"
  - swe_bench_pro >= 55   @independent  @default_effort measured_after 2026-06-01
  - any: [ offering.provider = aws-bedrock, model.weights_openness = open_weights ]
  - not: licence.commercial_use = prohibited
  - software_engineering >= model(openai/gpt-6-sol)
  - model.context_window >= 200000.0   soft(0.2)
capabilities: {formal_verification: preferred, coding.rust: required}
task_type: refactor
profile: profile:acme-prod
snapshot: latest
spec_version: 1
"""
    assert c.spec_hash(_spec(reordered)) == c.spec_hash(_spec())


def test_hash_is_the_same_for_compact_and_yaml_conditions() -> None:
    compact = {"spec_version": 1, "optimize": {"max": "software_engineering"},
               "where": ["swe_bench_pro >= 55 @independent measured_after 2026-06-01"]}
    structured = {"spec_version": 1, "optimize": {"max": "software_engineering"},
                  "where": [{"facet": "swe_bench_pro", "op": ">=", "value": 55,
                             "qualifiers": {"measured_by": "independent",
                                            "measured_after": "2026-06-01"}}]}
    assert c.spec_hash(c.parse_spec(compact, facets=registry_facet)) == \
        c.spec_hash(c.parse_spec(structured, facets=registry_facet))


def test_hash_treats_omitted_defaults_as_the_defaults() -> None:
    bare = {"spec_version": 1, "optimize": {"max": "software_engineering"}}
    explicit = bare | {"snapshot": "latest", "explain": "summary", "limit": 20,
                       "unknowns": "default", "where": []}
    assert c.spec_hash(c.parse_spec(bare, facets=None)) == \
        c.spec_hash(c.parse_spec(explicit, facets=None))


def test_hash_changes_when_the_spec_does() -> None:
    assert c.spec_hash(_spec()) != c.spec_hash(_spec(DPF_SPEC.replace("0.6", "0.7")))
    # condition order is part of the spec: it orders the elimination funnel
    swapped = DPF_SPEC.replace(
        "  - offering.price.input in [0.50, 3.00]\n  - swe_bench_pro",
        "  - swe_bench_pro",
    ).replace("  - any:", "  - offering.price.input in [0.50, 3.00]\n  - any:")
    assert c.spec_hash(_spec(swapped)) != c.spec_hash(_spec())


def test_hash_is_pinned() -> None:
    """A change here changes every published spec_hash: that is a contract change."""
    spec = c.parse_spec({"spec_version": 1, "optimize": {"max": "software_engineering"}}, facets=None)
    assert c.canonical_json(spec) == (
        '{"explain":"summary","limit":20,"optimize":{"max":"software_engineering"},'
        '"snapshot":"latest","spec_version":1,"unknowns":"default","where":[]}'
    )


# ── the decision ──────────────────────────────────────────────────────────


EVIDENCE = {
    "benchmark": "multi_swe_bench", "version": "1.0", "sub_category": "rust",
    "value": 48.2, "unit": "percent", "measured_by": "independent", "effort": "default",
    "harness": "claude-code@2.1", "date": "2026-09-20", "date_type": "observed",
    "source": "https://example.org/leaderboard", "directness": "direct",
}

DECISION = {
    "contract_version": c.CONTRACT_VERSION,
    "decision_id": "dec_01J8ZK3Q7Y",
    "snapshot": "snap_2026-09-24T06:00Z",
    "spec_hash": "sha256:" + "0" * 64,
    "explain": "full",
    "status": "answered",
    "results": [{
        "rank": 1,
        "offering": {"model": "anthropic/claude-opus-5-5", "provider": "aws-bedrock",
                     "region": "us-east-1", "tier": "enterprise"},
        "harness": "claude-code@2.1",
        "effort": "high",
        "evidence": [{"domain": "coding.rust", "items": [EVIDENCE]}],
        "estimates": [{"domain": "coding.rust", "value": 0.81, "interval": [0.74, 0.87]}],
        "p_best": 0.62,
        "top3_stability": 0.94,
        "soft_penalty": 0.0,
        "contributions": [{"dimension": "coding.rust", "weight": 0.6, "value": 0.81,
                           "normalisation": "min-max over the feasible set",
                           "evidence": [EVIDENCE]}],
        "warnings": ["provisional_released_2_days_ago"],
    }],
    "may_qualify": [{"model": "google/gemini-3-8-pro",
                     "unknown": ["offering.data.trains_on_customer_data"]}],
    "eliminated": {
        "funnel": [{"condition": "offering.price.input in [0.5, 3.0]", "before": 212, "after": 64,
                    "may_qualify": 3}],
        "models": [{"model": "acme/slow-1", "condition": "swe_bench_pro >= 55 @independent",
                    "value": 41.0}],
    },
    "constraint_costs": [{"condition": "origin.lab_jurisdiction in {US}", "admits": 12,
                          "gain": {"coding.rust": 0.06}}],
    "tipping_points": [{"description": "rank 1 holds unless the cost weight exceeds 0.35",
                        "dimension": "-offering.price.output", "threshold": 0.35,
                        "new_top": "openai/gpt-6-sol"}],
    "relax": [],
    "warnings": [],
}


def test_answer_variants_make_a_tied_leader_unrepresentable() -> None:
    tie_breakers = {
        "cheapest": "openai/gpt-6-sol",
        "open_weights": None,
        "most_independently_measured": "anthropic/claude-opus-5-5",
        "fastest": None,
    }
    tied = c.TiedAnswer(
        kind="tied",
        members=["anthropic/claude-opus-5-5", "openai/gpt-6-sol"],
        basis="leader-overlap score intervals; capability estimates use 80% intervals",
        tie_breakers=tie_breakers,
        deterministic_order=["anthropic/claude-opus-5-5", "openai/gpt-6-sol"],
    )
    separated = c.SeparatedAnswer(
        kind="separated",
        members=["anthropic/claude-opus-5-5"],
        leader="anthropic/claude-opus-5-5",
        basis="leader-overlap score intervals; capability estimates use 80% intervals",
        tie_breakers={key: None for key in tie_breakers},
        deterministic_order=["anthropic/claude-opus-5-5"],
    )

    assert c.Decision.model_validate(DECISION | {"answer": tied}).answer == tied
    assert c.Decision.model_validate(DECISION | {"answer": separated}).answer == separated
    with pytest.raises(ValueError):
        c.Decision.model_validate(
            DECISION
            | {
                "answer": tied.model_dump() | {"leader": "anthropic/claude-opus-5-5"}
            }
        )


def test_decision_round_trips() -> None:
    decision = c.Decision.model_validate(DECISION)
    dumped = decision.model_dump(mode="json", by_alias=True)
    assert c.Decision.model_validate(dumped) == decision
    assert dumped["results"][0]["evidence"][0]["items"][0]["date"] == "2026-09-20"


def test_named_comparison_keeps_complete_and_bounded_decision_versions() -> None:
    from decision.bounded import project

    decision = c.Decision.model_validate(DECISION)
    assert decision.model_dump(mode="json")["contract_version"] == "3.0"
    bounded = project(decision, c.ResponseOptions(fields=["cost_per_task"]), not_applied=[])
    assert bounded["bounded_version"] == "2.0"
    assert bounded["projects_contract"] == "3.0"
    assert "contract_version" not in bounded
    c.BoundedDecision.model_validate(bounded)


def test_named_comparison_has_an_independent_contract_version() -> None:
    raw = {
        "comparison_version": "2.0",
        "endpoint": "compare-models",
        "snapshot": "snap_compare",
        "models": [
            {"model": mid, "lifecycle": "active", "facts": [], "offerings": [], "evidence": []}
            for mid in ("lab/a", "lab/b")
        ],
        "sources": [],
        "omitted": {"facts": 0, "offerings": 0, "evidence": 0},
    }
    comparison = c.ModelComparison.model_validate(raw)
    assert comparison.model_dump(mode="json") == raw
    properties = c.ModelComparison.model_json_schema(mode="serialization")["properties"]
    assert properties["comparison_version"]["const"] == "2.0"
    assert "contract_version" not in properties
    for old_or_unknown in ("1.3", "3.0"):
        with pytest.raises(ValueError, match="comparison_version"):
            c.ModelComparison.model_validate(raw | {"comparison_version": old_or_unknown})
    with pytest.raises(ValueError, match="contract_version"):
        c.ModelComparison.model_validate(raw | {"contract_version": "2.16"})


def test_no_feasible_names_what_to_relax() -> None:
    raw = DECISION | {"status": "no_feasible", "results": [], "relax": []}
    with pytest.raises(ValueError, match="relax"):
        c.Decision.model_validate(raw)
    ok = c.Decision.model_validate(raw | {"relax": ["offering.price.input in [0.5, 3.0]"]})
    assert ok.relax == ["offering.price.input in [0.5, 3.0]"]


def test_no_feasible_has_no_results_and_answered_has_no_relax() -> None:
    with pytest.raises(ValueError, match="no_feasible"):
        c.Decision.model_validate(DECISION | {"status": "no_feasible", "relax": ["x = 1"]})
    with pytest.raises(ValueError, match="relax"):
        c.Decision.model_validate(DECISION | {"relax": ["x = 1"]})


def test_a_decision_cites_a_concrete_snapshot() -> None:
    with pytest.raises(ValueError, match="snap_"):
        c.Decision.model_validate(DECISION | {"snapshot": "latest"})


def test_estimates_and_p_best_are_optional_in_slice_1() -> None:
    result = dict(DECISION["results"][0])
    for key in ("estimates", "p_best", "top3_stability"):
        result.pop(key)
    decision = c.Decision.model_validate(DECISION | {"results": [result]})
    assert decision.results[0].estimates is None
    assert decision.results[0].p_best is None


def test_ranks_are_one_to_n() -> None:
    second = dict(DECISION["results"][0]) | {"rank": 3}
    with pytest.raises(ValueError, match="rank"):
        c.Decision.model_validate(DECISION | {"results": [DECISION["results"][0], second]})


# ── round-trip every type ─────────────────────────────────────────────────


def _samples() -> list:
    comparison_fact = c.ComparisonFact(
        facet="model.context_window", state="known", value=128000, unit="tokens",
        record_id="r_context", source_ids=["context-source"])
    comparison_offering = c.ComparisonOffering(
        offering=c.OfferingRef(model="lab/a", provider="provider-a"), facts=[comparison_fact])
    comparison_evidence = c.ComparisonEvidence(
        benchmark="gpqa_diamond", value=85.0, unit="percent", record_id="r_gpqa",
        source_ids=["context-source"], version="1.0", effort="default", harness="eval@1.0",
        measured_by="independent", date="2026-10-13")
    comparison_model = c.ComparisonModel(
        model="lab/a", lifecycle="active", facts=[comparison_fact],
        offerings=[comparison_offering], evidence=[comparison_evidence])
    comparison_source = c.ComparisonSource(id="context-source", url="https://example.com/context")
    comparison_omitted = c.ComparisonOmitted(facts=0, offerings=0, evidence=0)
    plan_price = c.PlanPrice(amount=200, currency="USD", period="monthly")
    plan_coverage = c.PlanCoverage(
        family="anthropic/claude-opus", quote="Opus and Sonnet models",
        resolves_to=["anthropic/claude-opus-5-5"],
        rule="every lineup model whose ID starts with anthropic/claude-opus-")
    plan_allowance = c.PlanAllowance(relative_to="anthropic/subscription/pro", multiplier=20)
    spec = _spec()
    decision = c.Decision.model_validate(DECISION)
    result = decision.results[0]
    tie_breakers = c.TieBreakers()
    separated_answer = c.SeparatedAnswer(
        kind="separated",
        members=[result.offering.model],
        leader=result.offering.model,
        basis="leader-overlap score intervals; capability estimates use 80% intervals",
        tie_breakers=tie_breakers,
        deterministic_order=[result.offering.model],
    )
    tied_answer = c.TiedAnswer(
        kind="tied",
        members=[result.offering.model, "openai/gpt-6-sol"],
        basis="leader-overlap score intervals; capability estimates use 80% intervals",
        tie_breakers=tie_breakers,
        deterministic_order=[result.offering.model, "openai/gpt-6-sol"],
    )
    band_estimate = c.DimensionEstimate(dimension="software_engineering", value=1.3,
                                        interval=(0.35, 2.29), benchmarks=2,
                                        direct_benchmarks=2)
    band_entry = c.BandEntry(model=result.offering.model, offering=result.offering, score=0.6,
                             score_interval=(0.39, 0.81), p_best=0.04, cost_per_task=0.24,
                             estimates=[band_estimate])
    estate_hold = c.EstateHold(kind="plan", id="anthropic/subscription/pro")
    estate_mark = c.EstateMark(via=estate_hold, cost_basis="plan_included",
                               marginal_cost_per_task_usd=0)
    estate_result = c.EstateResult(rank=1, offering=result.offering, estate=estate_mark)
    estate_gap = c.EstateGap(same_answer=True, summary="What you hold reaches the answer.")
    from decision.bounded import project
    options = c.ResponseOptions(fields=["cost_per_task"])
    bounded = c.BoundedDecision.model_validate(project(decision, options, not_applied=[]))
    bounded.answer = separated_answer
    return [
        c.ModelComparisonRequest(models=["lab/a", "lab/b"]),
        comparison_fact,
        comparison_offering,
        comparison_evidence,
        comparison_model,
        comparison_source,
        comparison_omitted,
        c.ModelComparison(snapshot="snap_compare", models=[comparison_model],
                          sources=[comparison_source], omitted=comparison_omitted),
        options,
        c.SavingsReceiptVolume(period="monthly", input_tokens=1_000_000, output_tokens=200_000, cached_input_tokens=0),
        c.SavingsReceiptRequest(
            baseline_offering_id="globex/lab/model-b/global/standard",
            volume=c.SavingsReceiptVolume(period="monthly", input_tokens=1_000_000, output_tokens=200_000),
        ),
        c.DecideRequest.model_validate({**spec.model_dump(mode="json", by_alias=True), "fields": ["cost_per_task"]}),
        bounded,
        bounded.results[0],
        bounded.explanation,
        c.ModelEvidence(model=result.model, status="ranked", offering=result.offering,
                        rank=1, evidence=result.evidence, contributions=result.contributions),
        c.MemberEvidence(model=result.model, evidence=result.evidence, omitted_items=2),
        spec,
        spec.optimize,
        c.Objective(max="software_engineering"),
        c.Objective(pareto=["software_engineering", "-offering.price.output"]),
        c.Preference(prefer="open_weights", weight=0.4),
        c.Objective(lexicographic=[c.LexStep(max="offering.speed.throughput", within=c.Tolerance(relative=0.05)),
                                   c.LexStep(min="offering.price.output")]),
        c.LexStep(min="offering.price.output", within=c.Tolerance(relative=0.1)),
        c.Tolerance(absolute=1.5),
        c.Hardware(class_="nvidia-dgx-spark", count=2, memory_gb=256),
        c.EvidenceQualifiers(measured_by="any", effort="max", harness="aider@0.9",
                             measured_after=date(2026, 1, 1), direct=True),
        c.Soft(penalty=0.2),
        c.ModelRef(model="openai/gpt-6-sol"),
        c.BestRef(best=1.0),
        *[c.parse_condition(t) for t in COMPACT],
        c.InventoryProfile(profile_version=1, harnesses=["claude-code@2.1"]),
        c.ProfileOffering(model="openai/gpt-6-sol", provider="openai"),
        c.LocalModel(model="qwen/qwen3-8-27b", hardware=c.Hardware(class_="dgx", count=1)),
        c.Budget(max_cost_per_task_usd=2.0),
        decision,
        tie_breakers,
        separated_answer,
        tied_answer,
        result,
        c.ModelRow(
            model=result.offering.model, status="ranked", rank=1, cost_per_task=0.06,
            offerings=[c.ModelOffering(offering=result.offering, status="ranked", rank=1,
                                       cost_per_task=0.06)],
        ),
        c.ModelOffering(offering=result.offering, status="eliminated",
                        reason="context >= 90"),
        result.offering,
        result.evidence[0],
        result.evidence[0].items[0],
        result.estimates[0],
        c.BenchmarkEstimateChange(
            model=result.offering.model,
            domain=result.estimates[0].domain,
            before=result.estimates[0],
            after=result.estimates[0],
            removed_drivers=[result.evidence[0].items[0]],
        ),
        c.BenchmarkExclusions(benchmarks=["swe_bench_pro"]),
        result.contributions[0],
        decision.may_qualify[0],
        decision.eliminated,
        decision.eliminated.funnel[0],
        decision.eliminated.models[0],
        decision.truncated,
        c.OfferingElimination(
            offering=result.offering, condition="context >= 90", value=80
        ),
        c.ModelEliminationGroup(
            model=result.offering.model,
            offerings=[c.OfferingElimination(
                offering=result.offering, condition="context >= 90", value=80
            )],
        ),
        decision.constraint_costs[0],
        decision.tipping_points[0],
        c.NearMiss(offering=result.offering, condition="context >= 90", distance=10),
        c.ShownFact(facet="context", value=80, unit="tokens"),
        c.FactInterval(low=12.6, high=30.5),
        c.HardwareEstimate(facet="hardware.decode_tps_estimate", value=25.1,
                    unit="tokens_per_second", device="nvidia_dgx_spark",
                    quantisation="bf16", formula="Estimate at bf16",
                    interval=c.FactInterval(low=12.6, high=30.5)),
        c.ShownFact(facet="offering.cost_per_task", value=0.06, unit="usd_per_task",
                    records=["r1", "r2"], formula="(1 × 40,000 + 5 × 4,000) ÷ 1,000,000 = 0.06"),
        c.TaskTokens(input=40000, output=4000),
        c.CandidateValues(offering=result.offering),
        c.NotApplicableFacet(facet="feature.tool_calling", reason=NA_SENTENCE),
        c.CandidateValues(offering=result.offering, not_applicable_facets=[
            c.NotApplicableFacet(facet="feature.tool_calling", reason=NA_SENTENCE)]),
        c.NumberOrigin(path="/results/0/rank", basis="ordinal"),
        c.CitedSource(id="src-board", url="https://board.example.org/results",
                      date=date(2026, 9, 20)),
        c.Estate(providers=["anthropic"], plans=["anthropic/subscription/pro"],
                 devices=["apple_m3_max"], exhausted=["anthropic/subscription/pro"]),
        estate_hold,
        estate_mark,
        estate_result,
        estate_gap,
        c.GainItem(add=estate_hold, status="answered", leader=result.offering.model,
                   answer=separated_answer),
        c.WithEstate(status="answered", answer=separated_answer, results=[estate_result],
                     gap=estate_gap, gain=[c.GainItem(add=estate_hold, status="answered")]),
        c.Relaxation(condition="offering.price.input <= 0.2",
                     relaxed="offering.price.input <= 0.75", facet="offering.price.input",
                     value=0.75, unit="usd_per_1m_tokens", admits=2),
        c.SingleGate(condition="model.context_window >= 8192", admits=3),
        c.RelaxSingle(
            status="found",
            gates=[c.SingleGate(condition="model.context_window >= 8192", admits=3)],
            together_admits=3,
            question_admits=False,
        ),
        c.Access(kind="coding_tool", harness="claude-code"),
        band_estimate,
        band_entry,
        c.Bands(basis="probability bands", band_probability=0.25, thin_interval_width=2.8,
                leader=result.offering.model, best=[band_entry]),
        c.BlendTerm(dimension="software_engineering", weight=0.6, share=0.6, estimated=True,
                    leaders=[result.offering.model], value=1.3, p_best=0.55,
                    runner_up="openai/gpt-6-sol", p_runner_up=0.39,
                    order=[result.offering.model, "openai/gpt-6-sol"],
                    thin=["qwen/qwen3-8-max"]),
        plan_price,
        c.PlanExclusion(plan="anthropic/subscription/max-20x",
                        reason="Claude Max 20x is closed to new buyers."),
        plan_coverage,
        plan_allowance,
        c.PlanRoute(plan="anthropic/subscription/max-20x", name="Claude Max 20x",
                    surface="coding_tool:claude-code", price=plan_price, price_monthly_usd=200,
                    coverage=plan_coverage, allowance=plan_allowance,
                    break_even_tasks_per_month=303.0, basis="200 USD a month ÷ 0.66 USD a task"),
        c.FeedbackPointer(),
        c.NextMove(
            kind="decide_by_testing",
            say="Next step: ModelSpec has no answer here, so decide by testing these 2 candidates on your own work.",
            options=[], steps=[], candidates=["lab/a", "lab/b"], candidates_total=2,
        ),
        c.CoveredClass(id="text-generator", models=2),
        c.CoverageRefusal(message="Transcription is outside this snapshot.",
                          snapshot=decision.snapshot, as_of="2026-10-03",
                          classes=[c.CoveredClass(id="text-generator", models=2)],
                          domains=["software_engineering"], requested_classes=["transcriber"]),
        c.Reading(tied=["lab/a", "lab/b"], not_applied=["task"],
                  estimates=["model.fits_hardware"],
                  do_not_claim=["Do not name a single winner among tied."]),
    ]


def test_every_contract_type_has_a_round_trip_sample() -> None:
    covered = {type(s) for s in _samples()}
    missing = {t.__name__ for t in c.CONTRACT_TYPES} - {t.__name__ for t in covered}
    assert not missing


@pytest.mark.parametrize("sample", _samples(), ids=lambda s: type(s).__name__)
def test_every_type_round_trips_through_json(sample) -> None:
    kind = type(sample)
    as_json = json.dumps(sample.model_dump(mode="json", by_alias=True, exclude_none=True))
    again = kind.model_validate(json.loads(as_json))
    assert again == sample


# ── library entry point ───────────────────────────────────────────────────


def test_decide_requires_a_snapshot() -> None:
    with pytest.raises(ValueError, match="snapshot is required"):
        decide(_spec(), None)


# ── the public document, the JSON Schema and the types agree ─────────────


def test_a_wrong_access_value_names_the_accepted_form() -> None:
    with pytest.raises(c.SpecError) as caught:
        c.parse_spec({
            "spec_version": 1,
            "access": "hosted",
            "optimize": {"max": "model.context_window"},
        }, facets=None)
    assert caught.value.issues[0].reason == (
        "access is {kind: chat_app|coding_tool|own_software|own_hardware} "
        "or one of those kinds as a string"
    )
    spec = c.parse_spec({
        "spec_version": 1,
        "access": "own_hardware",
        "optimize": {"max": "model.context_window"},
    }, facets=None)
    assert spec.access is not None and spec.access.kind == "own_hardware"
    for kind in ("chat_app", "coding_tool", "own_software", "own_hardware"):
        parsed = c.parse_spec({
            "spec_version": 1,
            "access": {"kind": kind},
            "optimize": {"max": "model.context_window"},
        }, facets=None)
        assert parsed.access is not None and parsed.access.kind == kind


@pytest.mark.parametrize("kind", [[], {}, ["chat_app"]])
def test_a_non_string_access_kind_names_the_accepted_form(kind) -> None:
    with pytest.raises(c.SpecError) as caught:
        c.parse_spec({
            "spec_version": 1,
            "access": {"kind": kind},
            "optimize": {"max": "model.context_window"},
        }, facets=None)
    assert caught.value.issues[0].path.startswith("access")
    assert caught.value.issues[0].reason == (
        "access is {kind: chat_app|coding_tool|own_software|own_hardware} "
        "or one of those kinds as a string"
    )


def test_schema_file_is_generated_from_the_types() -> None:
    expected = c.render_json_schema()
    assert SCHEMA.read_text() == expected, (
        "docs/decision-contract.schema.json is stale; regenerate with "
        "`python -m decision.schema`"
    )


def test_doc_names_the_contract_version() -> None:
    text = DOC.read_text()
    assert f"Contract version: **{c.CONTRACT_VERSION}**" in text
    assert json.loads(SCHEMA.read_text())["x-contract-version"] == c.CONTRACT_VERSION


def _all_fields(model: type) -> set[str]:
    return {f.alias or name for name, f in model.model_fields.items()}


def test_doc_names_every_field_of_every_type() -> None:
    text = DOC.read_text()
    missing = sorted(
        f"{t.__name__}.{name}"
        for t in c.CONTRACT_TYPES
        for name in _all_fields(t)
        if f"`{name}`" not in text
    )
    assert not missing, f"fields not documented in {DOC.name}: {missing}"


def test_doc_names_every_closed_value() -> None:
    text = DOC.read_text()
    missing = sorted(v for v in c.closed_values() if f"`{v}`" not in text)
    assert not missing, f"values not documented in {DOC.name}: {missing}"


def _doc_section(heading: str) -> str:
    """The text under ``heading``, up to the next heading of the same or a higher level."""
    level = heading.split(" ", 1)[0]
    body = DOC.read_text().split(f"\n{heading}\n", 1)[1]
    return re.split(rf"\n#{{1,{len(level)}}} ", body, maxsplit=1)[0]


def test_the_versioning_rule_names_preference_status_and_the_comparison_state_as_closed() -> None:
    closed = next(item for item in _doc_section("## Versioning (MODEL-59)").split("\n- ")
                  if "**closed**" in item)
    assert "`preference_status`" in closed
    assert "`ComparisonFact` `state`" in closed


def test_the_comparison_section_lists_every_fact_state() -> None:
    from decision.fact_state import FACT_STATES

    section = _doc_section("## Comparing named models (MODEL-364)")
    listed = re.search(r"`state` is ([^.]*)\.", section)
    assert listed is not None
    assert set(re.findall(r"`([a-z_]+)`", listed[1])) == set(FACT_STATES)


def test_the_doc_quotes_every_text_for_a_fact_that_does_not_apply() -> None:
    from decision import not_applicable as na
    from decision.explain import normalisation_text
    from decision.next_move import ASK_USER_OBJECTIVE, CHANGE_OBJECTIVE
    from decision.optimise import NO_APPLICABLE_OBJECTIVE, Normalisation
    from decision.summary import _NO_APPLICABLE_OBJECTIVE

    text = " ".join(DOC.read_text().split())
    texts = [
        na.elimination_suffix("{label}", "{sentence}"),
        na.preference_text("{label}"),
        na.comparison_text("{sentence}"),
        na.comparison_heading("{model}"),
        na.why_not_text("{label}", "{model}", "{sentence}", "{class}", "{condition}"),
        na.why_not_text("{label}", "{model}", "{sentence}", None, "{condition}"),
        na.why_not_objective_text("{label}", "{model}", "{sentence}", "{objective}"),
        na.NO_REASON_RECORDED,
        normalisation_text(Normalisation(None, None, "{direction}"), None),
        NO_APPLICABLE_OBJECTIVE,
        _NO_APPLICABLE_OBJECTIVE.format(objective=" ({objective})"),
        ASK_USER_OBJECTIVE,
        CHANGE_OBJECTIVE,
    ]
    missing = [quoted for quoted in texts if f"`{quoted}`" not in text]
    assert not missing, f"texts not quoted in {DOC.name}: {missing}"


def test_the_doc_states_how_groups_combine_a_fact_that_does_not_apply() -> None:
    from decision.filter import tri_and, tri_not, tri_or

    section = " ".join(_doc_section("### Facts that do not apply (MODEL-639)").split())
    rules = (
        "`not(...)` of not applicable is not applicable.",
        "`all(...)` fails if any part fails; otherwise it is not applicable if any part is; "
        "otherwise it is unknown if any part is unknown; otherwise it passes.",
        "`any(...)` passes if any part passes; otherwise it is unknown if any part is unknown; "
        "otherwise it is not applicable if any part is; otherwise it fails.",
    )
    missing = [rule for rule in rules if rule not in section]
    assert not missing, missing
    assert ("A branch of an `any(...)` that passes keeps the model. A branch that is unknown "
            "makes the whole `any(...)` unknown, and the condition's `unknown` policy then "
            "decides as for any unknown condition: `unknown(pass)` keeps the model, "
            "`unknown(list)` lists it under `may_qualify`, and `unknown(fail)` eliminates it as "
            "unverified, never as not applicable.") in section
    assert ("A soft part takes no part in its group's result; it costs its own penalty when it "
            "fails, is unknown or comes out not applicable. A group with no hard part "
            "passes.") in section
    # tests/test_decision_filter.py pins both: the all-soft group and the class scope.
    assert ("unverified, never as not applicable. For example, `any(model.class = vectoriser; "
            "feature.tool_calling = true)` keeps an embedding model: its first branch "
            "passes.") in section
    assert "So `any(model.class = vectoriser" not in section
    assert "that passes or is unknown keeps it" not in section
    design = " ".join((REPO_ROOT / "docs" / "design" / "not-applicable-state.md").read_text().split())
    assert ("A test on a fact that does not apply to a model cannot be met by that model, "
            "whatever the form of the test.") in design
    assert "A condition that names a fact which does not apply" not in design
    # The order the sentences give is the order the filter keeps.
    na = "not_applicable"
    assert tri_not(na) == na
    assert [tri_and("fail", na), tri_and(na, "unknown"), tri_and("unknown", "pass")] == [
        "fail", na, "unknown"]
    assert [tri_or("pass", "unknown"), tri_or("unknown", na), tri_or(na, "fail")] == [
        "pass", "unknown", na]


def test_the_doc_never_says_naming_a_fact_that_does_not_apply_is_enough() -> None:
    text = " ".join(DOC.read_text().split())
    for wrong in ("a hard condition on it removes the model",
                  "A condition whose fact does not apply to a model removes",
                  "A model whose fact does not apply to a soft condition"):
        assert wrong not in text
    unknown_values = " ".join(_doc_section("### Unknown values").split())
    soft = " ".join(_doc_section("### Soft conditions").split())
    section = " ".join(_doc_section("### Facts that do not apply (MODEL-639)").split())
    hard_rule = section.split("**Hard conditions.**", 1)[1].split("**The objective.**", 1)[0]
    soft_rule = section.split("**Soft conditions.**", 1)[1].split("**Rows.**", 1)[0]
    for paragraph in (unknown_values, soft, hard_rule, soft_rule):
        assert "comes out not applicable" in paragraph
    for paragraph in (unknown_values, soft):
        assert "(#facts-that-do-not-apply-model-639)" in paragraph


def test_the_doc_says_the_objective_removes_a_row_wherever_the_hard_conditions_left_it() -> None:
    section = " ".join(_doc_section("### Facts that do not apply (MODEL-639)").split())
    objective = section.split("**The objective.**", 1)[1].split("Later `lexicographic` steps", 1)[0]
    assert objective.startswith(
        " `max`, `min` and the first step of `lexicographic` remove a model whose ranking fact "
        "does not apply to it, whether the hard conditions kept its row or set it aside as "
        "unknown (MODEL-649).")
    assert ("A set-aside row that a later step removes, a later hard condition or the objective, "
            "changes no count: it stays in the `may_qualify` count of the step that set it aside, "
            "and the objective's step can read `before` equal to `after`.") in objective
    assert ("never makes the decision `partial` and is never a reason for "
            "`data_not_collected`") in objective
    assert ("When the hard conditions kept rows and the objective removes every one of them, the "
            "decision is `no_feasible`") in objective
    assert ("The same holds when the hard conditions keep no row and the objective removes every "
            "row they had set aside, unless removing hard conditions admits a row the objective "
            "can rank: `relax` then names those conditions.") in objective
    for gone in ("from the rows the hard conditions kept", "is not examined"):
        assert gone not in objective
    log = " ".join(_doc_section("## Change log").split())
    entry = log.split("- **MODEL-649, under 3.0 without a version change:**", 1)[1]
    entry = entry.split("- **3.0, MODEL-639:**", 1)[0]
    assert "wherever the hard conditions left it" in entry
    assert "can read `before` equal to `after`" in entry
    assert ("When the hard conditions keep no row and the objective removes every row they had "
            "set aside, `relax` is `the objective applies to none of the remaining models`, not "
            "`no complete objective values`") in entry
    # The 3.0 entry is history and keeps its wording.
    assert "to, from the rows the hard conditions kept, as an elimination" in log
    design = " ".join((REPO_ROOT / "docs" / "design" / "not-applicable-state.md").read_text().split())
    assert ("a model the fact does not apply to is removed, whether the hard conditions kept its "
            "row or left it unknown (MODEL-649).") in design
    assert "is open (MODEL-649)" not in design
    assert ("If the hard conditions kept rows and that removes every one of them, the decision is "
            "`no_feasible` and says the objective applies to none of them. If they kept none and "
            "that removes every row they had set aside, it says the same, unless removing a hard "
            "condition admits a row the objective can rank; `relax` then names that "
            "condition.") in design
    assert "If that removes every row the hard conditions kept" not in design


def test_the_change_log_names_what_3_0_adds_beyond_the_fields() -> None:
    from decision.explain import normalisation_text
    from decision.optimise import NO_APPLICABLE_OBJECTIVE, Normalisation

    entry = " ".join(_doc_section("## Change log").split()).split("- **3.0, MODEL-639:**", 1)[1]
    entry = entry.split("- **Comparison 2.0, MODEL-639:**", 1)[0]
    assert ("Bounded moves 1.5 to 2.0 and projects 3.0: its contributions' `preference_status` "
            "gains the same value, and `model_evidence` adds `not_applicable_facets`.") in entry
    assert (f"When the objective removes every remaining row, the decision is `no_feasible` and "
            f"`relax` is the single entry `{NO_APPLICABLE_OBJECTIVE}`, a new cause of "
            f"`no_feasible`.") in entry
    no_range = normalisation_text(Normalisation(None, None, "{direction}"), None)
    assert (f"When no feasible row has a value for a `weights` term, its `normalisation` reads "
            f"`{no_range}`.") in entry


def test_the_vocabulary_bullet_names_the_mcp_vocab_result() -> None:
    """mcp/test/vocabulary.test.ts pins that the compact rows keep ``not_applicable_to``."""
    text = " ".join(DOC.read_text().split())
    assert ("The Worker's display vocabulary and its compact and full lookups keep the key. The "
            "MCP `vocab` result keeps it too.") in text


def test_doc_examples_are_valid() -> None:
    text = DOC.read_text()
    specs = re.findall(r"```yaml spec\n(.*?)```", text, re.S)
    decisions = re.findall(r"```json decision\n(.*?)```", text, re.S)
    conditions = re.findall(r"```text conditions\n(.*?)```", text, re.S)
    assert specs and decisions and conditions
    for block in specs:
        c.parse_spec(block, facets=None)
    for block in decisions:
        c.Decision.model_validate_json(block)
    for block in conditions:
        for line in block.splitlines():
            if line.strip():
                c.parse_condition(line.strip())


def test_every_decision_names_the_feedback_endpoint_the_worker_serves() -> None:
    """MODEL-221: the pointer on a decision is the endpoint that exists, with its ratings."""
    import sys
    src = str(REPO_ROOT / "api" / "worker" / "src")
    sys.path.insert(0, src)
    try:
        import feedback_service
    finally:
        sys.path.remove(src)
    pointer = c.FeedbackPointer()
    assert pointer.endpoint == feedback_service.ENDPOINT_URL
    assert pointer.request_schema == feedback_service.SCHEMA_URL
    assert tuple(pointer.ratings) == feedback_service.RATINGS
    assert pointer.cli.startswith("modelspec feedback ")


def _enum_problem_message(entries: list) -> str:
    widenings = [e for e in entries if e[2] != ["regenerate the baseline"]]
    stale = [e for e in entries if e[2] == ["regenerate the baseline"]]
    parts = []
    if widenings:
        parts.append(
            f"A published output enum gained a value: {widenings}. That needs a contract major "
            "(MODEL-59), and a contract major is Jamie's decision (AGENTS.md): do not widen "
            "without it. After an approved major bump, run "
            "`python -m decision.schema --enum-baseline`."
        )
    if stale:
        parts.append(
            f"The baseline is out of date: {stale}. Run "
            "`python -m decision.schema --enum-baseline` and review the fixture's diff."
        )
    return " ".join(parts)


def test_an_output_enum_cannot_widen_without_a_major() -> None:
    """MODEL-59: a new value in a published output enum needs a contract major."""
    entries = widened(json.loads(BASELINE.read_text()), output_enums())
    assert entries == [], _enum_problem_message(entries)


def test_the_check_names_a_widened_enum() -> None:
    now = copy.deepcopy(base := output_enums())
    path = next(iter(now["decision"]["enums"]))
    now["decision"]["enums"][path].append("new_value")
    assert widened(base, now) == [("decision", path, ["new_value"])]


def test_a_major_bump_needs_a_new_baseline() -> None:
    now = copy.deepcopy(base := output_enums())
    now["decision"]["major"] += 1
    assert widened(base, now) == [("decision", "major", ["regenerate the baseline"])]


def test_a_path_new_in_the_current_enums_needs_a_new_baseline() -> None:
    now = copy.deepcopy(base := output_enums())
    now["decision"]["enums"]["Decision.brand_new"] = ["a", "b"]
    assert widened(base, now) == [("decision", "Decision.brand_new", ["regenerate the baseline"])]


def test_a_removed_value_needs_a_new_baseline() -> None:
    now = copy.deepcopy(base := output_enums())
    path = next(p for p, v in now["decision"]["enums"].items() if len(v) > 1)
    now["decision"]["enums"][path].pop()
    assert widened(base, now) == [("decision", path, ["regenerate the baseline"])]


def test_a_removed_path_needs_a_new_baseline() -> None:
    now = copy.deepcopy(base := output_enums())
    path = next(iter(now["comparison"]["enums"]))
    del now["comparison"]["enums"][path]
    assert widened(base, now) == [("comparison", path, ["regenerate the baseline"])]


def test_the_failure_message_does_not_tell_a_reader_to_bump_the_major_alone() -> None:
    msg = _enum_problem_message([("decision", "Decision.status", ["x"])])
    assert "Jamie" in msg and "do not widen" in msg and "--enum-baseline" in msg
    stale = _enum_problem_message([("decision", "Decision.status", ["regenerate the baseline"])])
    assert "out of date" in stale and "review the fixture's diff" in stale


def test_the_schema_walk_reads_inline_nested_nullable_and_array_enums() -> None:
    from decision.schema import _collect_enums
    schema = {
        "properties": {
            "outer": {
                "type": "object",
                "properties": {"inner": {"enum": ["b", "a"]}},
            },
            "maybe": {"anyOf": [{"enum": ["y", "x"]}, {"type": "null"}]},
            "many": {"type": "array", "items": {"enum": ["p", "q"]}},
            "ref": {"$ref": "#/$defs/Other"},
            "one": {"const": "only"},
        }
    }
    out: dict[str, set[str]] = {}
    _collect_enums(schema, "Root", out)
    assert out == {
        "Root.outer.inner": {"a", "b"},
        "Root.maybe": {"x", "y"},
        "Root.many": {"p", "q"},
        "Root.one": {"only"},
    }


def _run_enum_baseline(monkeypatch, path: Path) -> int:
    from decision import schema
    monkeypatch.setattr(schema, "ENUM_BASELINE_PATH", path)
    return schema.main(["--enum-baseline"])


def test_enum_baseline_refuses_to_hide_a_widening_at_the_same_major(
    tmp_path, monkeypatch, capsys
) -> None:
    now = output_enums()
    old = copy.deepcopy(now)
    path = next(iter(old["decision"]["enums"]))
    old["decision"]["enums"][path] = old["decision"]["enums"][path][:-1] or ["gone"]
    target = tmp_path / "enums.json"
    target.write_text(json.dumps(old))
    assert _run_enum_baseline(monkeypatch, target) == 1
    assert json.loads(target.read_text()) == old
    assert "widened" in capsys.readouterr().out


def test_enum_baseline_writes_for_a_new_path_and_after_a_major_change(
    tmp_path, monkeypatch
) -> None:
    now = output_enums()
    target = tmp_path / "enums.json"
    old = copy.deepcopy(now)
    del old["decision"]["enums"][next(iter(old["decision"]["enums"]))]
    target.write_text(json.dumps(old))
    assert _run_enum_baseline(monkeypatch, target) == 0
    assert json.loads(target.read_text()) == now
    old = copy.deepcopy(now)
    old["decision"]["major"] -= 1
    old["decision"]["enums"][next(iter(old["decision"]["enums"]))] = ["gone"]
    target.write_text(json.dumps(old))
    assert _run_enum_baseline(monkeypatch, target) == 0
    assert json.loads(target.read_text()) == now
    fresh = tmp_path / "none.json"
    assert _run_enum_baseline(monkeypatch, fresh) == 0 and fresh.is_file()


def test_the_doc_says_what_the_vocabularys_of_counts() -> None:
    section = " ".join(_doc_section("## The published vocabulary (MODEL-153)").split())
    assert ("`of` counts the models or offerings the fact applies to: a model whose class the "
            "fact does not apply to is left out (MODEL-649), so `of` is 0 when the fact applies "
            "to no model in the lineup.") in section
    log = " ".join(_doc_section("## Change log").split())
    assert ("In the vocabulary, a facet's `of` leaves out the models the fact does not apply to; "
            "`vocabulary_version` stays 1.") in log
