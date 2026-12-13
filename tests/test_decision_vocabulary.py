"""The decision vocabulary, published as data (MODEL-153).

`/api/decision/vocabulary.json` tells the decide page which facets and which
benchmarks exist, so the page never ships a hard-coded list. Facets come from
the registry; benchmarks only when the snapshot holds verified evidence for
them. Every condition and objective the page can build from it must be a valid
contract spec.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from decision.contract import CONTRACT_VERSION, DEFAULT_TASK_TOKENS, parse_spec
from decision import registry as registry_module
from decision.engine import decide
from decision.registry import default as registry
from decision.registry import facet as registry_facet
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from decision.templates import load_catalogue, load_templates
from decision.vocabulary import (
    VOCABULARY_VERSION,
    FrontierCoverageError,
    build_vocabulary,
    frontier_coverage,
    require_frontier_coverage,
)
from tests.snapshot_records import (
    NA_SENTENCE,
    SOURCES,
    evidence,
    fact,
    loaded_inputs,
    model,
    not_applicable_inputs,
    not_applicable_registry,
    offering,
    registry_with_not_applicable,
)

AS_OF = date(2026, 9, 24)
DOMAINS = {
    "swe_bench_verified": [("software_engineering", "direct")],
    "terminal_bench_v4_0": [("agentic_tool_use", "direct"), ("software_engineering", "proxy")],
    "swe_bench_pro": [("software_engineering", "direct")],
}
PAGES = {
    "swe_bench_verified": {"id": "swe_bench_verified", "name": "SWE-bench Verified",
                           "metric": {"direction": "higher_is_better", "unit": "%"},
                           "refinements": [
                               {"id": "python", "directness": "direct"},
                               {"id": "bug_fix", "directness": "direct"},
                           ]},
    "terminal_bench_v4_0": {
        "id": "terminal_bench_v4_0",
        "name": "Terminal-Bench 4.0",
        "refinements": [{"id": "terminal_agent", "directness": "proxy"}],
    },
    "swe_bench_promax": {
        "id": "swe_bench_promax",
        "name": "SWE-bench ProMax",
        "refinements": [{"id": "refactor", "directness": "direct"}],
    },
    "mteb_v2_retrieval": {
        "id": "mteb_v2_retrieval",
        "name": "MTEB v2 Retrieval",
        "refinements": [
            {"id": "retrieval_vs_reranking_task_type", "directness": "direct"}
        ],
    },
}


def generator(mid, openness="closed_weights"):
    return model(mid, facts=[
        fact("model", mid, "model.class", "text-generator"),
        fact("model", mid, "model.lifecycle", "active"),
        fact("model", mid, "model.context_window", 200000),
        fact("model", mid, "model.weights_openness", openness),
        fact("model", mid, "origin.lab_jurisdiction", ["US"]),
    ])


def model_in_class(mid, class_id):
    return model(mid, facts=[
        fact("model", mid, "model.class", class_id),
        fact("model", mid, "model.lifecycle", "active"),
    ])


def sold(mid, provider, price_in, price_out=None):
    oid = f"{provider}/{mid}/global/standard"
    facts = [fact("offering", oid, "offering.price.input", price_in, source="src-pricing")]
    if price_out is not None:
        facts.append(fact("offering", oid, "offering.price.output", price_out, source="src-pricing"))
    # The lineup's regions are all ``global``. The training Must is known so
    # the regional template's unavailable reason is the region, not a second
    # governance unknown that drops the may-qualify set.
    facts.append(fact(
        "offering", oid, "offering.data.trains_on_customer_data", False, source="src-pricing",
    ))
    return offering(mid, provider, facts=facts)


@pytest.fixture(scope="module")
def snapshot():
    inputs = SnapshotInputs(
        models=[generator("lab/a"), generator("lab/b", "open_weights"), generator("lab/c"),
                model("lab/old", lifecycle="retired")],
        offerings=[sold("lab/a", "p1", 1.0, 5.0), sold("lab/a", "p2", 1.2, 6.0),
                   sold("lab/b", "p1", 0.2, 0.8), sold("lab/c", "p1", 3.0)],
        evidence=[
            evidence("lab/a", "swe_bench_verified", 70.0),
            evidence("lab/b", "swe_bench_verified", 55.0),
            evidence("lab/a", "terminal_bench_v4_0", 40.0),
            evidence("lab/c", "swe_bench_pro", 30.0, outcome="mismatch"),
        ],
        sources=SOURCES,
        benchmark_domains=DOMAINS,
    )
    built = build_snapshot(inputs, gate=False, as_of=AS_OF)
    return load_built_snapshot(built, include_archive=True, source="vocabulary test build")


CARDS = {
    "lab/a": {"display_name": "Alpha 4.7", "provider": "lab", "provider_display": "Lab Inc."},
    "lab/old": {"display_name": "Old One", "provider": "lab", "provider_display": "Lab Inc."},
}


@pytest.fixture(scope="module")
def vocabulary(snapshot):
    return build_vocabulary(snapshot, pages=PAGES, cards=CARDS)


#: The facts the version-1 table names, each for the vectoriser and the orderer (MODEL-639).
NA_FACTS = ("model.max_output_tokens", "feature.streaming", "feature.structured_output",
            "feature.tool_calling", "feature.effort_controls")


@pytest.fixture(scope="module")
def na_vocabulary(snapshot, tmp_path_factory):
    """The vocabulary built with a registry whose table names the version-1 pairs."""
    rules = {facet: {"vectoriser": NA_SENTENCE, "orderer": NA_SENTENCE} for facet in NA_FACTS}
    fixture = registry_with_not_applicable(tmp_path_factory.mktemp("na-vocabulary"), rules)
    return build_vocabulary(snapshot, pages=PAGES, cards=CARDS, registry=fixture)


def by_id(rows):
    return {row["id"]: row for row in rows}


def test_it_names_the_snapshot_and_the_contract(snapshot, vocabulary):
    assert vocabulary["vocabulary_version"] == VOCABULARY_VERSION
    assert vocabulary["snapshot"] == snapshot.snapshot_id
    assert vocabulary["contract_version"] == CONTRACT_VERSION
    assert vocabulary["default_task_tokens"] == {
        "input": DEFAULT_TASK_TOKENS.input, "output": DEFAULT_TASK_TOKENS.output}
    json.dumps(vocabulary, allow_nan=False)


def test_templates_are_published_with_the_pinned_shape(vocabulary):
    catalogue = load_catalogue()
    templates = vocabulary["templates"]
    assert [row["id"] for row in templates] == [row["id"] for row in catalogue["templates"]]
    # The ids MODEL-178 published stay valid for `modelspec decide --template`.
    assert {"budget-coding", "private-self-host", "regulated-data", "maths",
            "retrieval-embeddings", "high-volume", "long-documents", "eu-data",
            } <= {row["id"] for row in templates}
    assert vocabulary["template_categories"] == catalogue["categories"]
    assert vocabulary["template_tiers"] == catalogue["tiers"]
    budget = by_id(templates)["budget-coding"]
    assert set(budget) == {
        "id", "category", "tier", "name", "tradeoff", "purpose", "where", "weights", "needs",
        "canvas", "teaches", "spec", "available", "unavailable_reason",
    }
    assert set(by_id(templates)["high-volume"]) == set(budget) | {"task_tokens"}
    assert (budget["category"], budget["tier"]) == ("coding", "budget")
    assert budget["canvas"] == {
        "x": "facet:offering.cost_per_task", "y": "capability:software_engineering"}
    assert budget["spec"] == {
        "spec_version": 1,
        "where": [
            "model.class = text-generator",
            "model.lifecycle = active",
            "model.context_window >= 200000",
            "offering.cost_per_task <= 0.05",
        ],
        "optimize": {"weights": {
            "software_engineering": 0.6,
            "-offering.cost_per_task": 0.4,
        }},
    }


def test_template_availability_matches_every_engine_answer(snapshot, vocabulary):
    """A template is a starting point only when the engine ranks something."""
    facets = lookup(snapshot)
    for template in vocabulary["templates"]:
        spec = parse_spec(template["spec"] | {"explain": "none"}, facets=facets)
        decision = decide(spec, snapshot, facets=facets)
        assert template["available"] is bool(decision.results), template["id"]
        assert (template["unavailable_reason"] is None) is template["available"], template["id"]


def test_a_template_whose_candidates_only_may_qualify_names_the_missing_facet(vocabulary):
    fastest = by_id(vocabulary["templates"])["high-volume-fastest"]
    assert fastest["available"] is False
    # MODEL-212 gave the Fastest tiers a capability term, which this lineup also
    # lacks; the reason names the facet most candidates are missing.
    assert fastest["unavailable_reason"] == (
        "No model has a known Capability estimate yet — 4 models may qualify once it "
        "is published"
    )


def test_a_regional_template_names_the_unknown_region(snapshot, vocabulary):
    eu_data = by_id(vocabulary["templates"])["eu-data"]
    assert eu_data["available"] is False
    assert eu_data["unavailable_reason"] == (
        "No offering has a known Inference region yet — 4 offerings may qualify "
        "once it is published"
    )


@pytest.mark.parametrize("template", load_templates(), ids=lambda row: row["id"])
def test_every_template_parses_resolves_and_runs_against_the_engine(snapshot, template):
    facets = lookup(snapshot)
    spec = parse_spec(template["spec"], facets=facets)
    decide(spec, snapshot, facets=facets)


def test_every_lineup_and_archive_model_is_named_from_its_card(vocabulary):
    assert vocabulary["models"] == {
        "lab/a": {"display_name": "Alpha 4.7", "lab": "lab", "lab_name": "Lab Inc.", "class": "text-generator"},
        "lab/b": {"display_name": None, "lab": "lab", "lab_name": None, "class": "text-generator"},
        "lab/c": {"display_name": None, "lab": "lab", "lab_name": None, "class": "text-generator"},
        "lab/old": {"display_name": "Old One", "lab": "lab", "lab_name": "Lab Inc.", "class": None},
    }


def test_a_model_without_a_card_is_never_named_from_its_slug(snapshot):
    rows = build_vocabulary(snapshot, pages=PAGES)["models"]
    assert all(row["display_name"] is None and row["lab_name"] is None for row in rows.values())


def test_every_decision_facet_is_listed_with_label_unit_subject_type_and_operators(vocabulary):
    facets = by_id(vocabulary["facets"])
    assert set(facets) == {
        f.id for f in registry().facets()
        if f.addressable and f.parameter is None and not f.id.startswith("offering.plan.")
    }
    record_only_facets = {f.id for f in registry().facets() if not f.addressable}
    assert record_only_facets.isdisjoint(facets)
    for row in facets.values():
        assert row["label"] and row["subject"] in ("model", "offering")
        assert row["value_type"] in ("number", "enum", "boolean", "date", "set")
        assert "known" in row["operators"]
    price = facets["offering.price.input"]
    assert (price["label"], price["unit"], price["value_type"]) == (
        "Input price", "usd_per_1m_tokens", "number")
    assert {"<=", ">=", "between"} <= set(price["operators"])
    assert price["objective"] is True
    assert set(facets["origin.lab_jurisdiction"]["operators"]) == {"in", "not in", "known"}
    assert "<" not in facets["model.weights_openness"]["operators"]
    assert facets["model.weights_openness"]["objective"] is False


def test_a_fact_the_table_names_lists_the_classes_it_does_not_apply_to(na_vocabulary):
    klass = registry().facet("model.class")
    facets = by_id(na_vocabulary["facets"])
    for facet_id in NA_FACTS:
        assert facets[facet_id]["not_applicable_to"] == [
            {"class": "orderer", "label": klass.value_label("orderer"), "reason": NA_SENTENCE},
            {"class": "vectoriser", "label": klass.value_label("vectoriser"),
             "reason": NA_SENTENCE},
        ], facet_id
    assert (klass.value_label("orderer"), klass.value_label("vectoriser")) == (
        "Reranker", "Embedding model")


def test_a_fact_the_table_does_not_name_has_no_such_key(na_vocabulary):
    unnamed = [row for row in na_vocabulary["facets"] if row["id"] not in NA_FACTS]
    assert unnamed and all("not_applicable_to" not in row for row in unnamed)


def test_the_key_is_the_only_difference_the_table_makes(snapshot, vocabulary, tmp_path):
    """With a table that names no pair no entry carries the key; the shipped table adds it to
    exactly the facts it names and changes nothing else."""
    empty = build_vocabulary(snapshot, pages=PAGES, cards=CARDS,
                             registry=registry_with_not_applicable(tmp_path, {}))
    assert all("not_applicable_to" not in row for row in empty["facets"])
    assert {row["id"] for row in vocabulary["facets"] if "not_applicable_to" in row} == set(
        NA_FACTS)
    stripped = [{key: value for key, value in row.items() if key != "not_applicable_to"}
                for row in vocabulary["facets"]]
    assert stripped == empty["facets"]
    assert vocabulary | {"facets": empty["facets"]} == empty


def test_coverage_counts_what_the_snapshot_actually_knows(vocabulary):
    facets = by_id(vocabulary["facets"])
    assert (facets["offering.price.input"]["known"], facets["offering.price.input"]["of"]) == (4, 4)
    assert facets["offering.speed.throughput"]["known"] == 0
    assert facets["model.context_window"]["known"] == 3
    assert facets["model.context_window"]["range"] == {"min": 200000, "max": 200000}
    assert facets["model.weights_openness"]["values"] == [
        {"value": "closed_weights", "count": 2, "label": "Closed weights"},
        {"value": "open_weights", "count": 1, "label": "Open weights"}]
    assert facets["origin.lab_jurisdiction"]["values"] == [{"value": "US", "count": 3}]
    assert facets["model.release_date"]["range"] is None


def test_lineup_coverage_is_counted_per_class_and_per_domain(vocabulary):
    """What an empty answer is measured against (MODEL-153): counted, never written."""
    coverage = vocabulary["coverage"]
    assert coverage["as_of"] == AS_OF.isoformat()
    # lab/old is retired; lab/c's only evidence failed verification.
    assert (coverage["models"], coverage["verified"]) == (3, 2)
    classes = by_id(coverage["classes"])
    assert set(classes) == set(registry().allowed_values(registry().facet("model.class")))
    assert classes["text-generator"] == {
        "id": "text-generator", "models": 3, "verified": 2,
        "domains": [{"id": "software_engineering", "verified": 2},
                    {"id": "agentic_tool_use", "verified": 1}]}
    assert classes["transcriber"] == {
        "id": "transcriber", "models": 0, "verified": 0, "domains": []}
    domains = by_id(coverage["domains"])
    assert {d.id for d in registry().domains()} == set(domains)
    assert domains["software_engineering"] == {
        "id": "software_engineering", "name": "Software engineering",
        "verified": 2, "direct": 2}
    # Terminal-Bench is direct for agentic tool use, a proxy for engineering.
    assert domains["agentic_tool_use"] == {
        "id": "agentic_tool_use", "name": "Agentic and tool use", "verified": 1, "direct": 1}
    assert domains["retrieval"] == {
        "id": "retrieval", "name": registry().domain("retrieval").name,
        "verified": 0, "direct": 0}


def test_proxy_evidence_counts_toward_a_domain_but_not_as_direct():
    built = build_snapshot(SnapshotInputs(
        models=[generator("lab/x")], offerings=[],
        evidence=[evidence("lab/x", "terminal_bench_v4_0", 40.0)],
        sources=SOURCES, benchmark_domains=DOMAINS,
    ), gate=False, as_of=AS_OF)
    coverage = build_vocabulary(load_built_snapshot(built, source="coverage test build"))["coverage"]
    engineering = by_id(coverage["domains"])["software_engineering"]
    assert (engineering["verified"], engineering["direct"]) == (1, 0)


def test_providers_are_named_as_the_registry_names_them(vocabulary):
    providers = vocabulary["providers"]
    assert providers == {p.id: p.name for p in registry().providers()}
    assert providers["anthropic"] == "Anthropic API"
    assert providers["zai"] == "Z.ai API"


def test_cost_per_task_is_listed_as_computed_from_both_prices(vocabulary):
    cost = by_id(vocabulary["facets"])["offering.cost_per_task"]
    assert cost["computed_by"] == "MODEL-153"
    assert cost["unit"] == "usd_per_task"
    # lab/c's offering has no output price, so its cost per task is unknown.
    assert (cost["known"], cost["of"]) == (3, 4)
    # At the default 40k in / 4k out: lab/b 0.0112, lab/a p2 0.072.
    assert cost["range"] == {"min": pytest.approx(0.0112), "max": pytest.approx(0.072)}


def test_only_benchmarks_with_verified_evidence_are_listed(vocabulary):
    benchmarks = by_id(vocabulary["benchmarks"])
    assert set(benchmarks) == {"swe_bench_verified", "terminal_bench_v4_0"}
    swe = benchmarks["swe_bench_verified"]
    assert swe == {
        "id": "swe_bench_verified", "name": "SWE-bench Verified", "unit": "percent",
        "higher_is_better": True, "models": 2, "independent_models": 2,
        "range": {"min": 55.0, "max": 70.0},
        "domains": [{"id": "software_engineering", "directness": "direct"}],
    }
    assert benchmarks["terminal_bench_v4_0"]["name"] == "Terminal-Bench 4.0"
    assert benchmarks["terminal_bench_v4_0"]["domains"] == [
        {"id": "agentic_tool_use", "directness": "direct"},
        {"id": "software_engineering", "directness": "proxy"}]


def test_refinement_evidence_states_and_counts_use_distinct_lineup_models():
    inputs = SnapshotInputs(
        models=[generator("lab/a"), generator("lab/b"), generator("lab/c")],
        offerings=[
            sold("lab/a", "p1", 1.0),
            sold("lab/a", "p2", 2.0),
            sold("lab/b", "p1", 3.0),
        ],
        evidence=[
            evidence("lab/a", "swe_bench_verified", 70.0),
            evidence("lab/b", "swe_bench_verified", 65.0),
            evidence("lab/c", "swe_bench_verified", 60.0),
            evidence("lab/a", "terminal_bench_v4_0", 50.0),
            evidence("lab/b", "terminal_bench_v4_0", 45.0),
            evidence("lab/c", "terminal_bench_v4_0", 40.0),
        ],
        sources=SOURCES,
        benchmark_domains=DOMAINS,
    )
    built = build_snapshot(inputs, gate=False, as_of=AS_OF)
    snapshot = load_built_snapshot(built, source="refinement coverage test build")
    rows = by_id(build_vocabulary(snapshot, pages=PAGES)["refinements"])

    assert rows["python"]["evidence_state"] == "live"
    assert (rows["python"]["measured_models"], rows["python"]["of_models"]) == (3, 3)
    assert rows["terminal_agent"]["evidence_state"] == "thin"
    assert rows["refactor"]["evidence_state"] == "not_measured"
    assert rows["code_review"]["evidence_state"] == "no_benchmark"


def test_refinement_counts_use_the_eligible_lineup_classes_for_each_domain():
    inputs = SnapshotInputs(
        models=[
            generator("lab/generator"),
            model_in_class("lab/vectoriser", "vectoriser"),
            model_in_class("lab/orderer", "orderer"),
        ],
        offerings=[],
        evidence=[
            evidence("lab/generator", "swe_bench_verified", 70.0),
            evidence("lab/vectoriser", "mteb_v2_retrieval", 65.0),
        ],
        sources=SOURCES,
        benchmark_domains=DOMAINS | {
            "mteb_v2_retrieval": [("retrieval", "direct")],
        },
    )
    built = build_snapshot(inputs, gate=False, as_of=AS_OF)
    snapshot = load_built_snapshot(built, source="refinement class coverage test build")

    rows = by_id(build_vocabulary(snapshot, pages=PAGES)["refinements"])

    assert (rows["python"]["measured_models"], rows["python"]["of_models"]) == (1, 1)
    retrieval = rows["retrieval_vs_reranking_task_type"]
    assert (retrieval["measured_models"], retrieval["of_models"]) == (1, 2)


def test_refinement_vocabulary_rows_match_the_pinned_shape_exactly(vocabulary):
    expected = {
        "id",
        "parent_domain",
        "kind",
        "name",
        "definition",
        "evidence_state",
        "measured_models",
        "of_models",
        "benchmarks",
        "weight_key",
    }
    assert vocabulary["refinements"]
    assert all(set(row) == expected for row in vocabulary["refinements"])
    python = by_id(vocabulary["refinements"])["python"]
    assert python["benchmarks"] == [
        {"id": "swe_bench_verified", "directness": "direct"}
    ]


def test_domains_list_their_benchmarks_direct_first_then_by_coverage(vocabulary):
    domains = by_id(vocabulary["domains"])
    assert domains["software_engineering"]["name"] == "Software engineering"
    assert domains["software_engineering"]["benchmarks"] == ["swe_bench_verified", "terminal_bench_v4_0"]
    assert "legal" not in domains


def conditions_for(row):
    """One condition per operator the vocabulary claims, with a value it lists."""
    if "operators" not in row:  # a benchmark: a number of evidence
        return [f"{row['id']} >= 1", f"{row['id']} >= 1 @independent", f"{row['id']} in [1, 2]"]
    kind, values = row["value_type"], [v["value"] for v in row.get("values", [])]
    # An unlisted placeholder must still fit the facet: a country code list takes a code
    # (MODEL-663).
    placeholder = ("US" if getattr(registry_facet(row["id"]).value_type, "values_from", None)
                   == "iso_3166_1_alpha_2" else "x")
    sample = {"number": (row.get("range") or {}).get("min", 1), "date": "2026-01-01",
              "boolean": "true"}.get(kind, (row.get("allowed_values") or values or [placeholder])[0])
    if isinstance(sample, bool):
        sample = "true" if sample else "false"
    out = []
    for op in row["operators"]:
        if op == "known":
            out.append(f"known({row['id']})")
        elif op == "between":
            out.append(f"{row['id']} in [{sample}, {sample}]")
        elif op in ("in", "not in"):
            out.append(f"{row['id']} {op} {{{sample}}}")
        else:
            out.append(f"{row['id']} {op} {sample}")
    return out


def lookup(snapshot):
    benchmarks = frozenset(snapshot.benchmark_ids())

    def facet(facet_id):
        if facet_id in benchmarks:
            return replace(registry_facet("evidence.benchmark"), id=facet_id)
        return registry_facet(facet_id)

    return facet


def test_every_condition_and_objective_the_page_can_build_is_a_valid_spec(snapshot, vocabulary):
    facets = lookup(snapshot)
    built = 0
    for row in [*vocabulary["facets"], *vocabulary["benchmarks"]]:
        context = ({"estate": {"devices": ["nvidia_rtx_4090"]}}
                   if row["id"].startswith("hardware.") else {})
        for condition in conditions_for(row):
            parse_spec({"spec_version": 1, "where": [condition], "optimize": {"max": "swe_bench_verified"},
                        "task_tokens": vocabulary["default_task_tokens"], **context}, facets=facets)
            built += 1
        if row.get("objective", True):
            for signed in (row["id"], "-" + row["id"]):
                spec = parse_spec({"spec_version": 1, "optimize": {"weights": {signed: 1}}, **context},
                                  facets=facets)
                decide(spec, snapshot, facets=facets)
                built += 1
    assert built > 100


def test_number_facets_publish_which_way_is_better(vocabulary) -> None:
    """MODEL-297: the page and agents read the direction; they never guess it."""
    for row in vocabulary["facets"]:
        if row["value_type"] == "number":
            assert row["better"] == registry().facet(row["id"]).better, row["id"]
        else:
            assert "better" not in row, row["id"]
    by_id = {row["id"]: row for row in vocabulary["facets"]}
    assert by_id["offering.price.input"]["better"] == "lower"
    assert by_id["offering.speed.throughput"]["better"] == "higher"


def test_every_template_weight_points_the_better_way() -> None:
    """MODEL-297: a template never maximises a price or minimises throughput."""
    from decision.templates import load_templates

    checked = 0
    for template in load_templates():
        for key in template["weights"]:
            try:
                facet = registry().facet(key.removeprefix("-"))
            except KeyError:
                continue  # a domain, not a facet
            if facet.better in ("higher", "lower"):
                checked += 1
                assert key.startswith("-") == (facet.better == "lower"), (template["id"], key)
    assert checked > 0


def test_every_facet_reports_whether_and_how_it_can_be_preferred(vocabulary) -> None:
    by_id = {row["id"]: row for row in vocabulary["facets"]}

    assert by_id["model.context_window"]["preference"] == {
        "kind": "continuous",
        "directions": ["max", "min"],
        "threshold": "where",
    }
    assert by_id["model.weights_openness"]["preference"] == {
        "kind": "value",
        "term": {"prefer": "enum value", "weight": "positive number"},
    }
    assert by_id["offering.data.zero_retention"]["preference"] == {
        "kind": "value",
        "term": {"prefer": "boolean value", "weight": "positive number"},
    }
    assert by_id["model.input_modalities"]["preference"] is None


def test_the_site_build_writes_the_vocabulary_beside_the_snapshot(tmp_path, monkeypatch):
    from decision import snapshot as snap
    from pipeline import build as site_build
    from tests.test_decision_snapshot import COMPLETENESS_REGISTRY, KEY, _mini_repo

    root = _mini_repo(tmp_path)
    monkeypatch.setattr(snap, "default_registry", lambda: COMPLETENESS_REGISTRY)
    monkeypatch.setattr("decision.vocabulary.MIN_FRONTIER_COVERAGE", 0)
    monkeypatch.setenv(snap.KEY_ENV, KEY.decode())
    target = tmp_path / "site" / "api" / "decision" / "snapshot.json.gz"
    stale = target.parent / "vocabulary.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}")

    published = site_build.write_decision_snapshot_if_ready(
        root, target, premier=root / "premier" / "slice-1.yaml", as_of=AS_OF)

    assert published is True
    written = json.loads(stale.read_text())
    assert written["snapshot"] == snap.load_snapshot(target, key=KEY).snapshot_id
    assert [b["id"] for b in written["benchmarks"]] == ["swe_bench_pro"]
    assert written["models"] == {
        "lab/alpha": {"display_name": None, "lab": "lab", "lab_name": None,
                      "class": None}}


def test_the_site_build_signs_the_vocabulary_with_the_snapshot_key(tmp_path, monkeypatch):
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from decision import snapshot as snap
    from pipeline import build as site_build
    from tests.test_decision_snapshot import COMPLETENESS_REGISTRY, KEY, _mini_repo

    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_set = tmp_path / "snapshot-keys.json"
    key_set.write_text(json.dumps({
        "format": "modelspec.snapshot-keys", "version": 1,
        "keys": [{"alg": "ed25519", "key_id": "test-ci",
                  "public_key": base64.b64encode(public).decode()}],
    }))
    root = _mini_repo(tmp_path)
    monkeypatch.setattr(snap, "PUBLIC_KEY_SET_PATH", key_set)
    monkeypatch.setenv(snap.ED25519_KEY_ENV, base64.b64encode(private.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
        serialization.NoEncryption())).decode())
    monkeypatch.setattr(snap, "default_registry", lambda: COMPLETENESS_REGISTRY)
    monkeypatch.setattr("decision.vocabulary.MIN_FRONTIER_COVERAGE", 0)
    monkeypatch.setenv(snap.KEY_ENV, KEY.decode())
    target = tmp_path / "site" / "api" / "decision" / "snapshot.json.gz"

    assert site_build.write_decision_snapshot_if_ready(
        root, target, premier=root / "premier" / "slice-1.yaml", as_of=AS_OF) is True

    written = json.loads((target.parent / "vocabulary.json").read_text())
    assert written["signatures"][0]["key_id"] == "test-ci"
    assert snap.verify_vocabulary(written) == "verified"
    written["models"]["lab/alpha"]["display_name"] = "Tampered"
    with pytest.raises(snap.SnapshotIntegrityError):
        snap.verify_vocabulary(written)


def test_no_snapshot_means_no_vocabulary(tmp_path, monkeypatch):
    from decision import snapshot as snap
    from pipeline import build as site_build

    monkeypatch.delenv(snap.KEY_ENV, raising=False)
    target = tmp_path / "api" / "decision" / "snapshot.json.gz"
    target.parent.mkdir(parents=True)
    (target.parent / "vocabulary.json").write_text("{}")
    site_build.write_decision_snapshot_if_ready(
        tmp_path, target, premier=tmp_path / "premier.yaml", as_of=AS_OF)
    assert not (target.parent / "vocabulary.json").exists()


def test_enum_values_carry_the_registry_label(snapshot):
    """The page shows `label`, never the value token (MODEL-153)."""
    vocabulary = build_vocabulary(snapshot)
    rows = {row["id"]: row for row in vocabulary["facets"]}
    openness = {v["value"]: v.get("label") for v in rows["model.weights_openness"]["values"]}
    assert openness == {"closed_weights": "Closed weights", "open_weights": "Open weights"}
    for row in vocabulary["facets"]:
        for item in row.get("values") or []:
            token = isinstance(item["value"], str) and any(c in item["value"] for c in "_-")
            if token and row["id"] != "offering.provider":  # providers are named separately
                assert item.get("label"), (row["id"], item["value"])


def test_the_registry_drilldown_preselection_needs_verified_evidence(vocabulary):
    """A mismatched-only board is not preselected for explicit drill-down."""
    domain = by_id(vocabulary["domains"])["software_engineering"]
    assert domain["default_benchmark"] is None
    assert domain["benchmarks"][0] == "swe_bench_verified"


def test_a_verified_registry_benchmark_preselects_the_drilldown():
    inputs = SnapshotInputs(
        models=[generator("lab/a"), generator("lab/b"), generator("lab/c")],
        offerings=[sold("lab/a", "p1", 1.0, 5.0)],
        evidence=[
            evidence("lab/a", "swe_bench_verified", 70.0),
            evidence("lab/b", "swe_bench_verified", 55.0),
            evidence("lab/c", "swe_bench_pro", 30.0),
        ],
        sources=SOURCES,
        benchmark_domains=DOMAINS,
    )
    built = build_snapshot(inputs, gate=False, as_of=AS_OF)
    snap = load_built_snapshot(built, include_archive=True, source="archive test build")
    domain = by_id(build_vocabulary(snap, pages=PAGES, cards=CARDS)["domains"])["software_engineering"]
    assert domain["default_benchmark"] == "swe_bench_pro"
    assert domain["benchmarks"][0] == "swe_bench_pro"


def test_domain_estimate_passes_frontier_coverage_that_swe_bench_pro_fails():
    """The default ranks most directly measured models; one sparse board does not."""
    models = [generator(f"lab/{name}") for name in "abcdef"]
    rows = [
        evidence("lab/a", "swe_bench_pro", 70.0),
        evidence("lab/b", "swe_bench_pro", 60.0),
        *[
            evidence(f"lab/{name}", "swe_bench_verified", score)
            for name, score in zip("abcdef", (72.0, 68.0, 65.0, 61.0, 57.0, 53.0))
        ],
    ]
    built = build_snapshot(
        SnapshotInputs(
            models=models,
            evidence=rows,
            sources=SOURCES,
            benchmark_domains={
                "swe_bench_pro": [("software_engineering", "direct")],
                "swe_bench_verified": [("software_engineering", "direct")],
                "terminal_bench_v4_0": [("software_engineering", "direct")],
            },
            benchmark_metadata={
                benchmark: {"direction": "higher_is_better"}
                for benchmark in ("swe_bench_pro", "swe_bench_verified")
            },
        ),
        gate=False,
        as_of=AS_OF,
    )
    index = load_built_snapshot(built, source="range test build")

    estimate = frontier_coverage(index, "software_engineering")
    sparse_benchmark = frontier_coverage(
        index, "software_engineering", benchmark="swe_bench_pro"
    )

    assert estimate == {"ranked": 6, "direct": 6, "ratio": 1.0}
    assert sparse_benchmark == {"ranked": 2, "direct": 6, "ratio": pytest.approx(1 / 3)}
    require_frontier_coverage(index, "software_engineering")
    with pytest.raises(FrontierCoverageError, match="swe_bench_pro.*2 of 6.*33.3%"):
        require_frontier_coverage(
            index, "software_engineering", benchmark="swe_bench_pro"
        )


def test_vocabulary_publishes_the_estimate_as_each_domains_default_basis(vocabulary):
    domain = by_id(vocabulary["domains"])["software_engineering"]
    assert domain["default_basis"] == "capability_estimate"
    assert domain["estimate_models"] == 0
    assert domain["direct_models"] == 2


@pytest.fixture
def state_facets(tmp_path, monkeypatch):
    """Builds a lineup that holds the state and returns its vocabulary's facet rows by id."""
    fixture = not_applicable_registry(tmp_path)
    monkeypatch.setattr(registry_module, "default", lambda: fixture)

    def build(inputs):
        index = loaded_inputs(inputs, registry=fixture)
        return by_id(build_vocabulary(index, registry=fixture)["facets"])
    return build


def _coverage(row):
    return row["known"], row["of"]


def test_coverage_leaves_out_the_models_a_fact_does_not_apply_to(state_facets):
    facets = state_facets(not_applicable_inputs())
    for facet_id in ("feature.tool_calling", "model.max_output_tokens", "model.parameters_active"):
        assert _coverage(facets[facet_id]) == (2, 2), facet_id
    assert facets["model.max_output_tokens"]["range"] == {"min": 4000, "max": 8000}
    assert facets["feature.tool_calling"]["values"] == [
        {"value": False, "count": 1}, {"value": True, "count": 1}]
    # A fact with no rule counts every model, and an unknown still counts against it.
    assert _coverage(facets["model.context_window"]) == (3, 3)
    assert _coverage(facets["model.release_date"]) == (0, 3)
    assert _coverage(facets["offering.price.input"]) == (3, 3)


def test_known_never_exceeds_of(vocabulary, na_vocabulary, state_facets):
    lineup = state_facets(not_applicable_inputs())
    for rows in (by_id(vocabulary["facets"]), by_id(na_vocabulary["facets"]), lineup):
        counted = {facet_id: row for facet_id, row in rows.items()
                   if row.get("known") is not None and row.get("of") is not None}
        assert counted
        for facet_id, row in counted.items():
            assert row["known"] <= row["of"], facet_id


def test_an_unknown_on_a_model_the_fact_applies_to_still_counts_against_it(state_facets):
    inputs = not_applicable_inputs()
    alpha = next(card for card in inputs.models if card["id"] == "lab/alpha")
    alpha["facts"] = [row for row in alpha["facts"] if row["facet"] != "model.max_output_tokens"]
    assert _coverage(state_facets(inputs)["model.max_output_tokens"]) == (1, 2)


def test_a_fact_that_applies_to_no_lineup_model_has_of_zero(state_facets):
    inputs = not_applicable_inputs()
    facets = state_facets(replace(
        inputs, models=[card for card in inputs.models if card["id"] == "lab/embed"],
        offerings=[row for row in inputs.offerings if row["model"] == "lab/embed"],
        evidence=[row for row in inputs.evidence if row["subject"]["id"] == "lab/embed"]))
    assert _coverage(facets["model.max_output_tokens"]) == (0, 0)
    assert facets["model.max_output_tokens"]["range"] is None
    assert _coverage(facets["model.context_window"]) == (1, 1)
