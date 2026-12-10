"""MODEL-133: the facet, provider, harness and domain registries.

Design §4.1 and §8 (`docs/design/decision-engine.md` on the design branch):
facets, providers, harnesses and domains are open, registered sets. Adding one
is a registry entry, never an engine change (ADR 0002), and an unknown ID fails
loudly rather than being silently ignored (§6.1).
"""

from __future__ import annotations

import re
import shutil
import sys
from datetime import date
from functools import cache
from pathlib import Path

import pytest
import yaml

from decision import registry as reg
from decision.registry import RegistryError, UnknownIdError
from pipeline.load import load_benchmarks
from schema.benchmark import BenchmarkCard

ROOT = Path(__file__).resolve().parent.parent


def test_offering_region_definition_names_the_provider_region_names():
    """The stored value is the provider's region name. ISO alpha-2 is the country map."""
    text = reg.default().facet("offering.region").definition
    assert text == (
        "The provider's region name for this offering, such as global, "
        "global-cross-region, global-short-context or singapore. "
        "A name maps to the countries it guarantees through `decision/regions.py`, "
        "and a global name guarantees none. "
        "An ISO 3166-1 alpha-2 code names a country; it is not the value stored here."
    )


def test_parameterised_vocabularies_are_cached_for_one_loaded_registry():
    values = {"example-benchmark"}
    calls = []

    def produce():
        calls.append(1)
        return frozenset(values)

    def loaded():
        template = reg.default().facet("evidence.benchmark")
        return reg.Registry(units={}, source_kinds={}, facets={template.id: template},
                            providers={}, harnesses={}, domains={},
                            named_lists={"benchmarks": produce})

    registry = loaded()
    for _ in range(3):
        assert registry.facet("example-benchmark").id == "example-benchmark"
    assert len(calls) == 1
    values.add("new-benchmark")
    with pytest.raises(UnknownIdError):
        registry.facet("new-benchmark")
    assert loaded().facet("new-benchmark").id == "new-benchmark"

#: Every guaranteed facet in design §8, by the ID this registry gives it. The
#: test fails if one is missing or has been downgraded to best effort.
GUARANTEED = {
    # Model: class and output; modalities; context; maximum output
    "model.class", "model.input_modalities", "model.output_modalities",
    "model.context_window", "model.max_output_tokens",
    # Model: open or closed weights (G); parameters and architecture are B
    "model.weights_openness",
    # Model: licence rights
    "licence.commercial_use", "licence.user_cap", "licence.output_training",
    "licence.fine_tuning",
    # Model: origin, each defined separately
    "origin.lab_jurisdiction", "origin.base_lineage", "origin.weights_hosting",
    # Model: release and lifecycle (knowledge cutoff and deprecation are B)
    "model.release_date", "model.lifecycle",
    # Model: features
    "feature.tool_calling", "feature.structured_output",
    "feature.effort_controls", "feature.batch", "feature.streaming",
    # Offering: provider, region, tier
    "offering.provider", "offering.region", "offering.tier",
    # Offering: price (input, output, cached, batch)
    "offering.price.input", "offering.price.output",
    "offering.price.cached_input", "offering.price.batch_input",
    "offering.price.batch_output",
    # Offering: data handling
    "offering.data.retention", "offering.data.trains_on_customer_data",
    "offering.data.zero_retention",
    # Offering: attestations SOC 2 and BAA availability
    "offering.attestation.soc2", "offering.attestation.baa",
    # Estimate: capability per domain, G for the premier set
    "estimate.capability",
}

#: §8's "Derived" row: cost per task follows its inputs, the guaranteed list
#: prices, so it is guaranteed wherever they are (MODEL-153).
DERIVED = {"offering.cost_per_task"}

BEST_EFFORT = {
    "model.parameters_total", "model.parameters_active", "model.architecture",
    "model.experts_total", "model.experts_per_token",
    "model.knowledge_cutoff", "model.deprecation_date", "model.languages",
    "model.fits_hardware", "offering.speed.time_to_first_token",
    "offering.speed.throughput", "offering.rate_limit.requests",
    "offering.rate_limit.tokens", "offering.sla_uptime",
    "offering.attestation.fedramp", "offering.attestation.iso_27001",
    "offering.fine_tuning", "offering.private_deployment",
    "offering.harness_compatibility", "evidence.benchmark", "evidence.outcome",
}

#: §8's launch domains plus the slice-1 domains this ticket tags.
DOMAINS = {
    "software_engineering", "engineering_stem", "maths", "reasoning", "legal",
    "medical", "finance", "writing", "marketing_seo", "agentic_tool_use",
    "vision_documents", "multilingual", "chat_preference", "retrieval",
}

HARNESSES = {"claude-code", "codex-cli", "aider", "openhands", "cursor-agent", "dpf-native"}


@pytest.fixture(autouse=True)
def public_fixture_diagnostics(monkeypatch):
    """These synthetic catalogue fixtures exercise the public diagnostic mode.

    Private loader diagnostics are covered by test_private_data_errors.py.
    """
    monkeypatch.setattr("schema.private_data", lambda path=None: False)


@pytest.fixture(scope="module")
def registry() -> reg.Registry:
    return reg.load()


# ── the shipped registries ─────────────────────────────────────────────────


def test_every_guaranteed_facet_in_section_8_is_registered_as_guaranteed(registry):
    ids = {f.id for f in registry.facets()}
    assert GUARANTEED <= ids, sorted(GUARANTEED - ids)
    assert {f.id for f in registry.facets() if f.tier == "guaranteed"} == GUARANTEED | DERIVED
    assert all(registry.facet(f).computed_by for f in DERIVED)


def test_every_best_effort_facet_in_section_8_is_registered(registry):
    ids = {f.id for f in registry.facets() if f.tier == "best_effort"}
    assert BEST_EFFORT <= ids, sorted(BEST_EFFORT - ids)


def test_subscription_facets_are_record_only_until_holder_costs_exist(registry):
    subscriptions = [
        facet for facet in registry.facets()
        if facet.id.startswith("offering.subscription.")
    ]

    # MODEL-173's five, MODEL-200's surfaces, families, quote and allowance,
    # MODEL-201's CNY price, MODEL-210's open coding-tool quote, and MODEL-384's availability.
    assert len(subscriptions) == 15
    assert all(not facet.addressable for facet in subscriptions)
    availability = registry.facet("offering.subscription.availability")
    assert availability.subject == "offering"
    assert availability.value_type.kind == "enum"
    assert registry.allowed_values(availability) == frozenset({
        "open", "existing_subscribers_only", "retired",
    })
    assert availability.addressable is False


def test_parameterized_facet_ids_resolve_through_the_real_registry(registry):
    benchmark = registry.facet("swe_bench_pro")
    assert benchmark.id == "swe_bench_pro"
    assert benchmark.subject == "evidence"
    assert benchmark.value_type.kind == "number"

    domain = registry.facet("software_engineering")
    assert domain.id == "software_engineering"
    assert domain.subject == "model"
    assert domain.value_type.kind == "range"


def test_every_facet_has_an_exact_definition(registry):
    for f in registry.facets():
        # A sentence or more, not a label.
        assert len(f.definition.split()) >= 12, f.id


def test_every_numeric_facet_has_a_registered_unit(registry):
    units = {u.id for u in registry.units()}
    for f in registry.facets():
        if f.value_type.kind in ("number", "range"):
            assert f.unit in units, f.id


def test_price_speed_and_context_units_are_precise(registry):
    for i in ("input", "output", "cached_input", "batch_input", "batch_output"):
        assert registry.facet(f"offering.price.{i}").unit == "usd_per_1m_tokens"
    assert registry.facet("offering.speed.throughput").unit == "tokens_per_second"
    assert registry.facet("offering.speed.time_to_first_token").unit == "milliseconds"
    assert registry.facet("model.context_window").unit == "tokens"
    assert registry.facet("model.max_output_tokens").unit == "tokens"
    assert "1,000,000" in registry.unit("usd_per_1m_tokens").definition


# MODEL-297: which way is better is registry data, so Prefer never has to guess
# from a facet ID. A price preferred with a positive weight is maximised.
LOWER_IS_BETTER = {
    "offering.price.input", "offering.price.output", "offering.price.cached_input",
    "offering.price.batch_input", "offering.price.batch_output", "offering.cost_per_task",
    "offering.speed.time_to_first_token", "offering.data.retention",
    "offering.subscription.price", "offering.subscription.price_cny",
    "offering.plan.price_monthly",
    "hardware.weights_gb",
}
HIGHER_IS_BETTER = {
    "model.context_window", "model.max_output_tokens", "licence.user_cap",
    "offering.speed.throughput", "offering.rate_limit.requests", "offering.rate_limit.tokens",
    "offering.sla_uptime", "offering.subscription.allowance.multiplier",
    "offering.subscription.allowance.tokens", "evidence.outcome",
    "hardware.decode_tps_estimate",
}


def test_every_number_facet_declares_which_way_is_better(registry):
    for f in registry.facets():
        if f.value_type.kind == "number":
            assert f.better in ("higher", "lower", "neither"), f.id
        else:
            assert f.better is None, f.id
    assert {f.id for f in registry.facets() if f.better == "lower"} == LOWER_IS_BETTER
    assert HIGHER_IS_BETTER <= {f.id for f in registry.facets() if f.better == "higher"}


def test_origin_is_three_separately_defined_facets(registry):
    origin = [f for f in registry.facets() if f.id.startswith("origin.")]
    assert {f.id for f in origin} >= {
        "origin.lab_jurisdiction", "origin.base_lineage", "origin.weights_hosting"}
    assert len({f.definition for f in origin}) == len(origin)
    assert all(f.risk == "governance" for f in origin)


def test_unknown_policy_follows_risk(registry):
    assert registry.facet("model.context_window").unknown_policy == "may_qualify"
    assert registry.facet("offering.data.trains_on_customer_data").unknown_policy == "not_satisfied"
    for f in registry.facets():
        expected = "may_qualify" if f.risk == "capability" else "not_satisfied"
        assert f.unknown_policy == expected, f.id


def test_licence_data_handling_and_attestations_are_governance(registry):
    for f in registry.facets():
        if f.id.startswith(("licence.", "origin.", "offering.data.", "offering.attestation.")):
            assert f.risk == "governance", f.id


_INHERITS = (
    "A fine-tune carries its base model's terms where the base licence requires "
    "derivatives to be distributed under, or remain subject to, those terms."
)


def test_licence_definitions_record_the_notice_output_and_base_readings(registry):
    """Jamie's readings, with MODEL-390's provider-terms cap permission."""
    commercial = registry.facet("licence.commercial_use")
    assert commercial.definition == (
        "Whether the licence governing the model lets a customer use the model or "
        "its outputs in a commercial product. `permitted_with_conditions` covers any "
        "condition, for example a display or naming duty, a user cap or a "
        "field-of-use limit. Attribution means a display or naming duty; keeping a "
        "copyright, licence or NOTICE notice, as MIT and Apache-2.0 require, is not "
        "a condition. The other `licence.*` facets say which condition applies. " + _INHERITS
    )
    assert commercial.value_type.values == (
        "permitted", "permitted_with_conditions", "prohibited",
    )
    assert commercial.permitted_source_kinds == ("licence_text", "provider_terms")
    assert "not a condition" in commercial.definition

    user_cap = registry.facet("licence.user_cap")
    assert user_cap.definition == (
        "The largest number of monthly active users a licensee may serve before the "
        "licence requires a separate agreement. `unbounded` when the licence sets "
        "no such cap. " + _INHERITS
    )
    assert user_cap.value_type.kind == "number"
    assert user_cap.value_type.unbounded is True
    assert user_cap.value_type.values is None
    assert user_cap.permitted_source_kinds == ("licence_text", "provider_terms")

    output = registry.facet("licence.output_training")
    assert output.definition == (
        "Whether the licence or terms let a customer use the model's outputs to "
        "train or improve another model. `restricted` or `prohibited` only where "
        "the licence or terms expressly address training on those outputs, on "
        "synthetic data from them, or distillation from them. `restricted` when "
        "the text expressly allows or forbids it only for some purposes or models, for "
        "example not for a competing model, or makes a model trained on outputs a "
        "derivative subject to the licence's restrictions. `prohibited` when the "
        "text expressly forbids it for every purpose. A generic "
        "modification or derivative-works clause that never mentions outputs is "
        "not that. Silence is not disclosed. " + _INHERITS
    )
    assert output.value_type.values == ("permitted", "restricted", "prohibited")
    assert output.permitted_source_kinds == ("licence_text", "provider_terms")

    tuning = registry.facet("licence.fine_tuning")
    assert tuning.definition == (
        "Whether the licence lets a customer modify the model's weights by further "
        "training and use the result. Whether a provider offers fine-tuning as a "
        "service is `offering.fine_tuning`, a different fact. " + _INHERITS
    )
    assert tuning.value_type.values == (
        "permitted", "permitted_with_conditions", "prohibited",
    )
    assert tuning.permitted_source_kinds == ("licence_text", "provider_terms")
    for facet in (commercial, user_cap, output, tuning):
        assert facet.tier == "guaranteed"
        assert facet.risk == "governance"


def test_permitted_source_kinds_are_registered(registry):
    kinds = {k.id for k in registry.source_kinds()}
    for f in registry.facets():
        assert f.permitted_source_kinds, f.id
        assert set(f.permitted_source_kinds) <= kinds, f.id


def test_seeded_providers(registry):
    ids = {p.id for p in registry.providers()}
    assert {
        "openai", "anthropic", "google-gemini-api", "xai", "mistral", "deepseek",
        "aws-bedrock", "google-vertex-ai", "azure-ai-foundry", "groq",
        "together-ai", "fireworks-ai", "deepinfra", "cerebras", "sambanova",
        "nvidia-nim", "openrouter",
    } <= ids
    # App-only platforms are not providers of offerings.
    assert not ids & {"chatgpt", "claude-ai", "gemini-app", "cursor", "poe", "perplexity"}


def test_provider_facts_are_sourced_or_unknown(registry):
    for p in registry.providers():
        for fact in (p.jurisdiction, *p.attestations.values()):
            if fact.known:
                assert fact.source.startswith("https://"), p.id
                assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", fact.read), p.id


def test_offering_provider_facet_draws_on_the_provider_registry(registry):
    facet = registry.facet("offering.provider")
    assert facet.value_type.values_from == "registry:providers"
    assert "anthropic" in registry.allowed_values(facet)


def test_seeded_harnesses_and_canonical_ids(registry):
    assert HARNESSES <= {h.id for h in registry.harnesses()}
    for h in registry.harnesses():
        for v in h.versions:
            assert re.fullmatch(rf"{re.escape(h.id)}@\d+\.\d+", v), v
    assert "dpf-native@1.0" in registry.harness("dpf-native").versions


def test_harness_ids_resolve_or_are_unregistered(registry):
    assert registry.resolve_harness("dpf-native@1.0") == "dpf-native@1.0"
    # A patch version resolves to its registered major.minor.
    assert registry.resolve_harness("dpf-native@1.0.7") == "dpf-native@1.0"
    assert registry.resolve_harness("dpf-native@9.9") == reg.UNREGISTERED
    assert registry.resolve_harness("some-new-agent@1.0") == reg.UNREGISTERED
    assert registry.resolve_harness("free text, not an id") == reg.UNREGISTERED
    assert registry.resolve_harness("") == reg.UNREGISTERED


def test_launch_domains_are_registered(registry):
    assert DOMAINS <= {d.id for d in registry.domains()}
    assert registry.domain("marketing_seo").proxy_only is True


def test_the_refinement_registry_contains_the_129_surveyed_refinements(registry):
    refinements = registry.refinements()
    assert len(refinements) == 129
    assert registry.refinement("software_engineering", "python").kind == "language"
    assert registry.refinement("software_engineering", "bug_fix").kind == "task"
    assert registry.refinement("software_engineering", "agentic_repo_level").kind == "mode"
    assert registry.refinement("vision_documents", "ocr_scanned_documents").kind == "material"
    assert registry.refinement("any", "input_length_long_context").parent_domain == "any"
    assert registry.refinement("software_engineering", "python").weight_key == (
        "software_engineering/python"
    )
    assert registry.refinement("software_engineering", "python").eligible_classes == (
        "text-generator",
    )
    assert registry.refinement(
        "retrieval", "retrieval_vs_reranking_task_type"
    ).eligible_classes == ("orderer", "vectoriser")


# ── unknown IDs fail loudly ────────────────────────────────────────────────


@pytest.mark.parametrize("accessor,bad", [
    ("facet", "model.contxt_window"),
    ("provider", "open-ai"),
    ("harness", "claude_code"),
    ("domain", "software-engineering"),
    ("unit", "usd"),
])
def test_unknown_ids_fail_loudly(registry, accessor, bad):
    with pytest.raises(UnknownIdError) as exc:
        getattr(registry, accessor)(bad)
    message = str(exc.value)
    assert bad in message and accessor in message
    assert isinstance(exc.value, KeyError)


def test_unknown_id_error_suggests_the_near_miss(registry):
    with pytest.raises(UnknownIdError, match="model.context_window"):
        registry.facet("model.contxt_window")


def test_unknown_refinement_fails_loudly(registry):
    with pytest.raises(UnknownIdError, match="unknown refinement"):
        registry.refinement("software_engineering", "python3")


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda row: row.update(parent_domain="missing_domain"), "parent_domain"),
        (lambda row: row.update(kind="audience"), "kind"),
        (lambda row: row.update(definition=""), "definition"),
        (lambda row: row.update(id="Not Snake Case"), "snake_case"),
        (lambda row: row.update(eligible_classes=["not-a-class"]), "eligible_classes"),
    ],
)
def test_refinement_registry_rejects_invalid_entries(tmp_path, mutate, message):
    root = _copy(tmp_path)

    def edit(data):
        mutate(data["refinements"][0])

    _edit(root, "refinements", edit)
    with pytest.raises(reg.RegistryError, match=message):
        _load(root)


def test_refinement_ids_are_unique_within_their_parent(tmp_path):
    root = _copy(tmp_path)

    def duplicate(data):
        data["refinements"].append(dict(data["refinements"][0]))

    _edit(root, "refinements", duplicate)
    with pytest.raises(reg.RegistryError, match="duplicate id within parent_domain"):
        _load(root)


# ── validation ─────────────────────────────────────────────────────────────


def _copy(tmp_path: Path) -> Path:
    dest = tmp_path / "registry"
    shutil.copytree(ROOT / "registry", dest)
    return dest


def _edit(root: Path, name: str, fn) -> None:
    path = root / f"{name}.yaml"
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


def _load(root: Path) -> reg.Registry:
    return reg.load(root, repo_root=ROOT)


def _facet(**over):
    base = {
        "id": "model.example", "subject": "model",
        "value_type": {"kind": "boolean"},
        "definition": "True when the example property holds for the model, as documented by its lab.",
        "tier": "best_effort", "risk": "capability",
        "permitted_source_kinds": ["lab_documentation"],
    }
    base.update(over)
    return base


def test_registry_schema_versions_are_independent_compatibility_gates():
    expected = {
        "facets": 5,
        "providers": 1,
        "harnesses": 1,
        "domains": 1,
        "refinements": 1,
        "families": 1,
    }

    assert reg.REGISTRY_SCHEMA_VERSIONS == expected
    for name, version in expected.items():
        document = yaml.safe_load((ROOT / "registry" / f"{name}.yaml").read_text())
        assert document["schema_version"] == version


@pytest.mark.parametrize(("name", "version", "expected"), [
    ("facets", 4, 5),
    ("facets", 3, 5),
    ("facets", 2, 5),
    ("providers", 2, 1),
])
def test_registry_loader_rejects_an_incompatible_file_version(
    tmp_path, name, version, expected
):
    root = _copy(tmp_path)
    _edit(root, name, lambda document: document.update(schema_version=version))

    with pytest.raises(
        RegistryError,
        match=rf"{name}\.yaml: schema_version must be {expected}",
    ):
        _load(root)


@pytest.mark.parametrize("entry,needle", [
    (_facet(subject="lab"), "subject"),
    (_facet(tier="core"), "tier"),
    (_facet(risk="safety"), "risk"),
    (_facet(value_type={"kind": "number"}), "unit"),
    (_facet(value_type={"kind": "number"}, unit="furlongs"), "furlongs"),
    (_facet(value_type={"kind": "enum"}), "values"),
    (_facet(value_type={"kind": "enum", "values_from": "registry:nowhere"}), "registry:nowhere"),
    (_facet(value_type={"kind": "colour"}), "kind"),
    (_facet(permitted_source_kinds=["a_blog"]), "a_blog"),
    (_facet(permitted_source_kinds=[]), "permitted_source_kinds"),
    (_facet(definition="Short."), "definition"),
    (_facet(id="Model Example"), "id"),
    (_facet(surprise=True), "surprise"),
    (_facet(id="model.context_window"), "duplicate"),
    (_facet(value_type={"kind": "enum", "values": ["a_b"]}, value_labels={"c_d": "C"}), "c_d"),
    (_facet(value_type={"kind": "enum", "values": ["a_b"]}, value_labels={"a_b": " "}),
     "value_labels"),
    (_facet(value_labels={"x": "X"}), "value_labels"),
    (_facet(value_type={"kind": "number"}, unit="milliseconds"), "better"),
    (_facet(value_type={"kind": "number"}, unit="milliseconds", better="up"), "better"),
    (_facet(better="higher"), "better"),
    (_facet(definition_version=0), "definition_version"),
    (_facet(definition_version=True), "definition_version"),
    (_facet(definition_version="2"), "definition_version"),
])
def test_invalid_facets_are_rejected(tmp_path, entry, needle):
    root = _copy(tmp_path)
    _edit(root, "facets", lambda d: d["facets"].append(entry))
    with pytest.raises(RegistryError, match=re.escape(needle)):
        _load(root)


_NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"


def _na_registry(tmp_path, entry):
    root = _copy(tmp_path)
    _edit(root, "facets", lambda d: d["facets"].append(entry))
    return _load(root)


def test_a_not_applicable_pair_round_trips_through_both_accessors(tmp_path):
    loaded = _na_registry(tmp_path, _facet(not_applicable_to={"vectoriser": _NA_SENTENCE}))

    assert dict(loaded.facet("model.example").not_applicable_to) == {"vectoriser": _NA_SENTENCE}
    assert dict(loaded.not_applicable_facts("vectoriser")) == {"model.example": _NA_SENTENCE}
    assert dict(loaded.not_applicable_facts("scorer")) == {}
    assert dict(loaded.not_applicable_facts(None)) == {}
    assert dict(loaded.not_applicable_facts("no-such-class")) == {}


def test_not_applicable_to_cannot_be_changed_from_outside(tmp_path):
    loaded = _na_registry(tmp_path, _facet(not_applicable_to={"vectoriser": _NA_SENTENCE}))

    with pytest.raises(TypeError):
        loaded.facet("model.example").not_applicable_to["scorer"] = "x"
    with pytest.raises(TypeError):
        loaded.not_applicable_facts("vectoriser")["model.other"] = "x"


@pytest.mark.parametrize("entry,needle", [
    (_facet(subject="offering", not_applicable_to={"vectoriser": _NA_SENTENCE}), "subject"),
    (_facet(computed_by="MODEL-348", not_applicable_to={"vectoriser": _NA_SENTENCE}),
     "computed_by"),
    (_facet(not_applicable_to={"no-such-class": _NA_SENTENCE}), "no-such-class"),
    (_facet(not_applicable_to={"vectoriser": ""}), "not_applicable_to"),
    (_facet(not_applicable_to={"vectoriser": "x" * 121}), "120"),
    (_facet(not_applicable_to={"vectoriser": "first line\nsecond line"}), "line break"),
    (_facet(not_applicable_to={"vectoriser": "first line\rsecond line"}), "line break"),
    (_facet(not_applicable_to={"vectoriser": " this kind of model has no text"}), "whitespace"),
    (_facet(not_applicable_to={"vectoriser": "this kind of model has no text "}), "whitespace"),
    (_facet(not_applicable_to={"vectoriser": "This kind of model has no text"}), "capital"),
    (_facet(not_applicable_to={"vectoriser": "this kind of model has no text."}), "full stop"),
    (_facet(not_applicable_to=["vectoriser"]), "not_applicable_to"),
])
def test_invalid_not_applicable_pairs_are_rejected(tmp_path, entry, needle):
    with pytest.raises(RegistryError, match=re.escape(needle)) as caught:
        _na_registry(tmp_path, entry)
    assert "model.example" in str(caught.value)


def test_not_applicable_to_is_refused_on_the_class_facet(tmp_path):
    root = _copy(tmp_path)

    def add(d):
        next(f for f in d["facets"] if f["id"] == "model.class")["not_applicable_to"] = {
            "vectoriser": _NA_SENTENCE}
    _edit(root, "facets", add)
    with pytest.raises(RegistryError, match="model.class"):
        _load(root)


def test_the_shipped_table_is_empty_until_the_contract_carries_the_state():
    assert [f.id for f in reg.default().facets() if f.not_applicable_to] == [], (
        "Before the first rule is added, MODEL-649 must be closed: a row under may_qualify "
        "that the objective cannot rank, and the vocabulary's coverage count.")


def test_provider_attestation_must_be_sourced_or_unknown(tmp_path):
    root = _copy(tmp_path)

    def add(d):
        d["providers"].append({
            "id": "example-cloud", "name": "Example Cloud", "url": "https://example.com/",
            "kind": "inference", "jurisdiction": "unknown",
            "attestations": {"soc2": {"value": "type_2"}},
        })
    _edit(root, "providers", add)
    with pytest.raises(RegistryError, match="source"):
        _load(root)


def test_harness_version_must_be_canonical(tmp_path):
    root = _copy(tmp_path)

    def add(d):
        d["harnesses"].append({
            "id": "example-agent", "name": "Example agent", "url": "https://example.com/",
            "versions": [{"id": "example-agent@1.2.3", "source": "https://example.com/", "read": "2026-09-24"}],
        })
    _edit(root, "harnesses", add)
    with pytest.raises(RegistryError, match="major.minor"):
        _load(root)


# ── adding needs only a registry entry ─────────────────────────────────────


def test_adding_a_facet_provider_harness_and_domain_needs_only_registry_entries(tmp_path):
    root = _copy(tmp_path)
    _edit(root, "facets", lambda d: d["facets"].append(_facet(
        id="offering.example_latency", subject="offering",
        value_type={"kind": "number"}, unit="milliseconds", better="lower")))
    _edit(root, "providers", lambda d: d["providers"].append({
        "id": "example-cloud", "name": "Example Cloud", "url": "https://example.com/",
        "kind": "cloud",
        "jurisdiction": {"value": "US", "entity": "Example Cloud, Inc.",
                         "shown_by": "address", "basis": "service_terms",
                         "source": "https://example.com/terms", "read": "2026-09-24"},
        "attestations": {"soc2": "unknown"},
    }))
    _edit(root, "harnesses", lambda d: d["harnesses"].append({
        "id": "example-agent", "name": "Example agent", "url": "https://example.com/",
        "versions": [{"id": "example-agent@3.1", "source": "https://example.com/", "read": "2026-09-24"}],
    }))
    _edit(root, "domains", lambda d: d["domains"].append({
        "id": "example_domain", "name": "Example",
        "definition": "Capability at an example task family, defined here only to prove the registry is open.",
    }))

    r = _load(root)
    assert r.facet("offering.example_latency").unknown_policy == "may_qualify"
    assert r.provider("example-cloud").jurisdiction.value == "US"
    assert "example-cloud" in r.allowed_values(r.facet("offering.provider"))
    assert r.resolve_harness("example-agent@3.1.4") == "example-agent@3.1"
    assert r.domain("example_domain").proxy_only is False


# ── domain tags on benchmark pages ─────────────────────────────────────────


def test_benchmark_domains_field_is_optional_and_additive():
    minimal = {"id": "example_bench", "name": "Example", "category": "coding"}
    assert BenchmarkCard.model_validate(minimal).domains == []
    card = BenchmarkCard.model_validate({
        **minimal, "domains": [{"id": "software_engineering", "directness": "direct"}]})
    assert card.domains[0].directness == "direct"


def test_benchmark_refinements_field_is_optional_and_additive():
    minimal = {"id": "example_bench", "name": "Example", "category": "coding"}
    assert BenchmarkCard.model_validate(minimal).refinements == []
    card = BenchmarkCard.model_validate({
        **minimal,
        "refinements": [{"id": "python", "directness": "direct"}],
    })
    assert card.refinements[0].model_dump() == {"id": "python", "directness": "direct"}


@pytest.mark.parametrize("refinements,needle", [
    ([{"id": "python", "directness": "indirect"}], "directness"),
    ([{"id": "python", "directness": "direct"},
      {"id": "python", "directness": "proxy"}], "python"),
    ([{"id": "python"}], "directness"),
])
def test_benchmark_refinements_field_rejects_bad_tags(refinements, needle):
    with pytest.raises(ValueError, match=needle):
        BenchmarkCard.model_validate({
            "id": "example_bench",
            "name": "Example",
            "category": "coding",
            "refinements": refinements,
        })


@pytest.mark.parametrize("domains,needle", [
    ([{"id": "maths", "directness": "indirect"}], "directness"),
    ([{"id": "maths", "directness": "direct"}, {"id": "maths", "directness": "proxy"}], "maths"),
    ([{"id": "maths"}], "directness"),
])
def test_benchmark_domains_field_rejects_bad_tags(domains, needle):
    with pytest.raises(ValueError, match=needle):
        BenchmarkCard.model_validate(
            {"id": "example_bench", "name": "Example", "category": "coding", "domains": domains})


@cache
def _tagged():
    return tuple(b for b in load_benchmarks() if "domains" in b.front)


def test_every_benchmark_domain_tag_is_registered(registry):
    tagged = 0
    for b in _tagged():
        for tag in BenchmarkCard.model_validate(b.front).domains:
            registry.domain(tag.id)  # raises on an unregistered domain
            tagged += 1
    assert tagged > 0


def test_every_benchmark_refinement_tag_is_registered(registry):
    tagged = 0
    for benchmark in load_benchmarks():
        card = BenchmarkCard.model_validate(benchmark.front)
        for tag in card.refinements:
            matches = [
                refinement
                for refinement in registry.refinements()
                if refinement.id == tag.id
            ]
            assert matches, (benchmark.benchmark_id, tag.id)
            tagged += 1
    assert tagged > 0


def test_proxy_only_domains_are_never_tagged_direct(registry):
    for b in _tagged():
        for tag in BenchmarkCard.model_validate(b.front).domains:
            if registry.domain(tag.id).proxy_only:
                assert tag.directness == "proxy", (b.benchmark_id, tag.id)


@pytest.mark.parametrize("benchmark,domain", [
    ("swe_bench_verified", "software_engineering"),
    ("aime_2025", "maths"),
    ("arena_elo_overall", "chat_preference"),
    ("mteb_v2_retrieval", "retrieval"),
    # The retrieval domain covers rerankers too; without this tag the
    # reranker lineup had no domain evidence at all.
    ("mteb_v2_reranking", "retrieval"),
    ("docvqa", "vision_documents"),
])
def test_slice_1_domains_have_direct_benchmarks(benchmark, domain):
    card = next(BenchmarkCard.model_validate(b.front) for b in _tagged() if b.benchmark_id == benchmark)
    assert {"id": domain, "directness": "direct"} in [t.model_dump() for t in card.domains]


def test_module_level_shortcuts_use_the_default_registry():
    from decision import registry

    assert registry.facet("origin.lab_jurisdiction").tier == "guaranteed"
    with pytest.raises(KeyError):
        registry.facet("no.such.facet")


# ── value labels (MODEL-153) ─────────────────────────────────────────────────


def test_every_closed_enum_value_has_a_plain_label(registry):
    """What the page shows for an enum value is a label, never the token."""
    missing = []
    for facet in registry._facets.values():
        if facet.value_type.kind not in ("enum", "set"):
            continue
        if facet.id in (
            "offering.provider",
            "offering.harness_compatibility",
            "model.fits_hardware",
            "model.hardware_fit_indeterminate",
            "offering.subscription.surfaces",
            "offering.subscription.families_covered",
        ):
            continue  # named by providers.yaml, harnesses.yaml, families.yaml and hardware/
        for value in sorted(registry.allowed_values(facet) or ()):
            if not facet.value_label(value):
                missing.append(f"{facet.id}={value}")
    assert not missing, missing


def test_a_value_label_reads_as_words(registry):
    commercial = registry.facet("licence.commercial_use")
    assert commercial.value_label("permitted_with_conditions") == "Permitted with conditions"
    assert registry.facet("model.weights_openness").value_label("open_weights") == "Open weights"
    assert commercial.value_label("not_a_value") is None


def test_software_engineering_preselects_swe_bench_pro_for_drilldown(registry):
    """The explicit coding benchmark drill-down starts on SWE-bench Pro."""
    domains = {d.id: d for d in registry.domains()}
    assert domains["software_engineering"].default_benchmark == "swe_bench_pro"


def test_chat_preference_preselects_the_overall_text_board(registry):
    """The explicit chat drill-down starts on Arena's overall board."""
    domains = {d.id: d for d in registry.domains()}
    assert domains["chat_preference"].default_benchmark == "arena_elo_style_control"


def test_retrieval_preselects_the_retrieval_task_type(registry):
    """The explicit retrieval drill-down starts on MTEB Retrieval."""
    domains = {d.id: d for d in registry.domains()}
    assert domains["retrieval"].default_benchmark == "mteb_v2_retrieval"


def test_every_registry_document_read_has_a_schema_version_gate() -> None:
    # #322 added registry/refinements.yaml without a REGISTRY_SCHEMA_VERSIONS
    # entry; the loader raised KeyError only in the site build.
    import re
    from pathlib import Path

    import yaml

    from decision import registry

    source = Path(registry.__file__).read_text(encoding="utf-8")
    names = set(re.findall(r'_read\(root, "([a-z_]+)"', source))
    assert "refinements" in names
    root = Path(registry.__file__).resolve().parent.parent / "registry"
    for name in sorted(names):
        assert name in registry.REGISTRY_SCHEMA_VERSIONS, name
        declared = yaml.safe_load((root / f"{name}.yaml").read_text(encoding="utf-8"))
        assert declared["schema_version"] == registry.REGISTRY_SCHEMA_VERSIONS[name], name


_NONE = {"trust_centre": "none", "trust_centre_checked": "2026-11-20",
         "trust_centre_searched": ["https://example.com/trust", "https://example.com/security"]}


_TRUST_CENTRE_KEYS = ("trust_centre", "trust_centre_checked", "trust_centre_searched")


def _provider_with(tmp_path: Path, **over) -> Path:
    root = _copy(tmp_path)

    def edit(document):
        entry = next(p for p in document["providers"] if p["id"] == "zai")
        # A private registry may already carry these on the base entry; each
        # test sets them in full through `over`.
        for key in _TRUST_CENTRE_KEYS:
            entry.pop(key, None)
        entry.update(over)

    _edit(root, "providers", edit)
    return root


def test_trust_centre_none_loads_with_its_companions(tmp_path):
    provider = _load(_provider_with(tmp_path, **_NONE)).provider("zai")
    assert provider.trust_centre == "none"
    assert provider.trust_centre_checked == "2026-11-20"
    assert provider.trust_centre_searched == tuple(_NONE["trust_centre_searched"])


def test_a_provider_has_no_trust_centre_claim_by_default(registry):
    assert all(p.trust_centre is None for p in registry.providers() if p.id != "zai")


def test_refusals_hold_when_the_base_provider_already_carries_trust_centre_keys(
    tmp_path, monkeypatch,
):
    # A private registry can carry all three keys on the base entry.
    plain_copy = _copy

    def carrying_copy(path: Path) -> Path:
        root = plain_copy(path)
        _edit(root, "providers", lambda d: next(
            p for p in d["providers"] if p["id"] == "zai").update(_NONE))
        return root

    monkeypatch.setitem(_provider_with.__globals__, "_copy", carrying_copy)
    with pytest.raises(RegistryError, match="trust_centre_checked"):
        _load(_provider_with(
            tmp_path / "a", **{k: v for k, v in _NONE.items() if k != "trust_centre_checked"}))
    with pytest.raises(RegistryError, match="need trust_centre: none"):
        _load(_provider_with(tmp_path / "b", trust_centre_checked="2026-11-20"))


@pytest.mark.parametrize("drop", ["trust_centre_checked", "trust_centre_searched"])
def test_trust_centre_none_without_a_companion_is_refused(tmp_path, drop):
    over = {k: v for k, v in _NONE.items() if k != drop}
    with pytest.raises(RegistryError, match=drop):
        _load(_provider_with(tmp_path, **over))


def test_companions_without_trust_centre_none_are_refused(tmp_path):
    with pytest.raises(RegistryError, match="need trust_centre: none"):
        _load(_provider_with(tmp_path, trust_centre_checked="2026-11-20"))


def test_a_future_trust_centre_checked_date_is_refused(tmp_path):
    over = {**_NONE, "trust_centre_checked": "2999-01-01"}
    with pytest.raises(RegistryError, match="must not be in the future"):
        _load(_provider_with(tmp_path, **over))


def _epoch_day() -> date:
    """The UTC day as the Worker sees it outside a request: the clock reads 1970-01-01."""
    return date(1970, 1, 1)


def test_the_workers_frozen_clock_does_not_reject_a_trust_centre_date(tmp_path, monkeypatch):
    # The Worker loads the registry at module scope, where Cloudflare's clock is
    # not today's date. Before the fix this raised "must not be in the future"
    # and the deploy was rejected (code 10021, "invalid registry").
    root = _provider_with(tmp_path, **_NONE)
    monkeypatch.setattr(reg, "_utc_today", _epoch_day)
    monkeypatch.setattr(sys, "platform", "emscripten")
    assert _load(root).provider("zai").trust_centre_checked == "2026-11-20"


def test_a_frozen_clock_off_the_worker_still_refuses_the_date(tmp_path, monkeypatch):
    # The exemption is the Worker runtime only, not any odd clock.
    monkeypatch.setattr(reg, "_utc_today", _epoch_day)
    with pytest.raises(RegistryError, match="must not be in the future"):
        _load(_provider_with(tmp_path, **_NONE))
