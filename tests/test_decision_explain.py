"""Decisions and reports disclose the snapshot measurements they use."""

from dataclasses import replace
from datetime import date

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from decision import registry as registry_module
from decision import snapshot as decision_snapshot
from decision.contract import (
    NOT_COLLECTED_WARNING,
    Decision,
    FunnelStep,
    NotApplicableFacet,
    parse_spec,
)
from decision.engine import decide
from decision.registry import facet as facets
from decision.snapshot import SnapshotInputs, build_snapshot, load_snapshot
from tests.test_decision_snapshot import SOURCES, evidence, fact, model
from decision.optimise import NO_APPLICABLE_OBJECTIVE, NO_COMPLETE_OBJECTIVE_VALUES
from tests.snapshot_records import (
    NA_SENTENCE,
    loaded_index,
    loaded_inputs,
    not_applicable_inputs,
    not_applicable_registry,
    offering,
)

_TEST_PRIVATE = Ed25519PrivateKey.generate()
_TEST_SIGNER = decision_snapshot.Ed25519Signer(
    "test-explanation",
    _TEST_PRIVATE.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ),
)
_TEST_PUBLIC = _TEST_PRIVATE.public_key().public_bytes(
    serialization.Encoding.Raw,
    serialization.PublicFormat.Raw,
)


@pytest.fixture(autouse=True)
def _pin_test_snapshot_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        decision_snapshot,
        "load_public_keys",
        lambda: {"test-explanation": _TEST_PUBLIC},
    )


@pytest.fixture
def index(tmp_path):
    models = [
        model(
            "lab/" + name,
            facts=[
                fact("model", "lab/" + name, "model.weights_openness", "open_weights"),
                fact("model", "lab/" + name, "model.context_window", price),
                fact("model", "lab/" + name, "model.max_output_tokens", context),
            ],
        )
        for name, price, context in [("a", 3, 100), ("b", 1, 80), ("c", 2, 60)]
    ]
    for m in models:
        for f in m["facts"]:
            f["unit"] = "tokens"
    rows = [
        evidence(
            "lab/" + name,
            "swe_bench_pro",
            value,
            measured_by=measurer,
            effort="default",
            harness="codex-cli@1.4",
        )
        for name, value, measurer in [
            ("a", 70, "independent"),
            ("b", 90, "provider_self_report"),
            ("c", 50, "independent"),
        ]
    ]
    built = build_snapshot(
        SnapshotInputs(
            models=models,
            evidence=rows,
            sources=SOURCES,
            benchmark_domains={"swe_bench_pro": [("software_engineering", "direct")]},
        ),
        as_of=date(2026, 9, 24),
    )
    return load_snapshot(
        built.write(tmp_path / "snapshot.gz", key=None, ed25519_signer=_TEST_SIGNER),
        key=None,
        public_keys={"test-explanation": _TEST_PUBLIC},
    )


def spec(level="full", **updates):
    return parse_spec(
        dict(
            spec_version=1,
            where=["model.max_output_tokens >= 90"],
            optimize={"min": "model.context_window"},
            capabilities={"software_engineering": "required"},
            explain=level,
        )
        | updates,
        facets=None,
    )


def test_full_decision_keeps_unblended_evidence_and_fact_provenance(index):
    result = decide(spec(), index, facets=facets)
    assert result.results[0].offering.model == "lab/a"
    item = result.results[0].evidence[0].items[0]
    assert (item.value, item.version, item.unit, item.directness) == (
        70,
        "1.0",
        "percent",
        "direct",
    )
    assert item.harness == "codex-cli@1.4"
    part = result.results[0].contributions[0]
    assert part.raw_value == 3
    assert part.records == ["lab/a#model.context_window"]
    assert index.record(part.records[0])["verification"]["outcome"] == "verified"


def test_value_preference_explains_matches_unknowns_and_keeps_musts_as_gates():
    from decision.snapshot import FactValue

    snapshot = loaded_index({
        "lab/closed": {
            "model.context_window": 100,
            "model.weights_openness": "closed_weights",
        },
        "lab/open": {
            "model.context_window": 100,
            "model.weights_openness": "open_weights",
        },
        "lab/too-small": {
            "model.context_window": 10,
            "model.weights_openness": "open_weights",
        },
        "lab/unknown": {
            "model.context_window": 100,
            "model.weights_openness": FactValue("unknown", None),
        },
    }, hosted=True)
    request = parse_spec({
        "spec_version": 1,
        "where": ["model.context_window >= 50"],
        "optimize": {"weights": {
            "model.context_window": 0.1,
            "model.weights_openness": {"prefer": "open_weights", "weight": 0.9},
        }},
        "explain": "summary",
    }, facets=facets)

    answer = decide(request, snapshot, facets=facets)

    assert [row.offering.model for row in answer.results] == [
        "lab/open", "lab/closed", "lab/unknown",
    ]
    assert "lab/too-small" not in [row.offering.model for row in answer.results]
    preferred = answer.results[0].contributions[1]
    assert preferred.preferred_value == "open_weights"
    assert preferred.preference_status == "satisfied"
    assert preferred.value == 1
    unknown = answer.results[2]
    assert unknown.warnings == ["unknown_preference_value"]
    assert unknown.contributions[1].preference_status == "unknown"
    assert unknown.contributions[1].value == 0
    assert answer.may_qualify == []


def test_boolean_preference_scores_offerings_and_keeps_musts_as_gates():
    from tests.snapshot_records import fact as record, model as card, offering as sold

    def retained(provider, value, *, state="known", price=1.0):
        oid = f"{provider}/lab/m/global/standard"
        facts = [
            record("offering", oid, "offering.price.input", price, source="src-pricing"),
            record("offering", oid, "offering.data.zero_retention", value, state=state),
        ]
        return sold("lab/m", provider, facts=facts)

    built = build_snapshot(
        SnapshotInputs(
            models=[card("lab/m")],
            offerings=[
                retained("p-false", False),
                retained("p-true", True),
                retained("p-unknown", None, state="unknown"),
                retained("p-dear", True, price=99.0),
            ],
            evidence=[],
            sources=SOURCES,
        ),
        gate=False,
        as_of=date(2026, 9, 24),
    )
    snapshot = decision_snapshot.load_built_snapshot(
        built, include_archive=True, source="boolean preference test"
    )
    request = parse_spec({
        "spec_version": 1,
        "where": ["offering.price.input <= 10"],
        "optimize": {"weights": {
            "offering.data.zero_retention": {"prefer": True, "weight": 1},
        }},
        "explain": "summary",
    }, facets=facets)

    answer = decide(request, snapshot, facets=facets)

    by_provider = {row.offering.provider: row for row in answer.results}
    assert set(by_provider) == {"p-true", "p-false", "p-unknown"}, "the Must still gates"
    assert answer.results[0].offering.provider == "p-true"

    def part(provider):
        return by_provider[provider].contributions[0]

    assert (part("p-true").value, part("p-true").preference_status) == (1, "satisfied")
    assert (part("p-false").value, part("p-false").preference_status) == (0, "not_satisfied")
    assert (part("p-unknown").value, part("p-unknown").preference_status) == (0, "unknown")
    assert part("p-true").preferred_value is True
    assert by_provider["p-unknown"].warnings == ["unknown_preference_value"]
    assert by_provider["p-true"].warnings == [] and by_provider["p-false"].warnings == []


def test_costs_and_near_misses_measure_one_relaxed_condition(index):
    decision = decide(spec(), index, facets=facets)
    (cost,) = decision.constraint_costs
    assert cost.admits == 2
    assert cost.gain == {"-model.context_window": -2}
    assert cost.units == {"-model.context_window": "tokens"}
    assert [(m.offering.model, m.distance, m.unit) for m in decision.near_misses] == [
        ("lab/b", 10, "tokens"),
        ("lab/c", 30, "tokens"),
    ]
    both = decide(
        spec(where=["model.max_output_tokens >= 90", "model.context_window >= 2"]),
        index,
        facets=facets,
    )
    assert [m.offering.model for m in both.near_misses] == ["lab/c"]


def test_full_adds_all_values_and_reasons_while_none_skips_explanation(index):
    full = decide(spec(limit=1), index, facets=facets)
    assert {fact.value for fact in full.top[0].facts} == {3, 100, "open_weights"}
    assert len(full.eliminated.models) == 2
    assert "<svg" in full.chart
    summary = decide(spec("summary"), index, facets=facets)
    assert summary.top == [] and summary.eliminated.models == []
    none = decide(spec("none"), index, facets=facets)
    assert none.results[0].evidence == []
    assert none.results[0].contributions == []
    assert none.constraint_costs == [] and none.chart is None


def test_every_presented_number_resolves_to_snapshot_sources_and_verification(index):
    """MODEL-145's guarantee, walked over the compact 1.4 form."""
    from decision.explain import presented_values

    decision = decide(spec(), index, facets=facets)
    data = decision.model_dump(mode="json")
    origins = {origin.path: origin for origin in decision.number_origins}
    table = {source.id: source.url for source in decision.sources}
    presented = list(presented_values(data))
    assert presented and set(origins) == {path for path, _ in presented}
    for path, value in presented:
        origin = origins[path]
        assert origin.basis
        assert origin.sources == []
        assert set(origin.source_ids) <= set(table)
        for rid in origin.records:
            record = index.record(rid)
            verification = record["verification"]
            assert verification["outcome"] == "verified"
            assert verification["collector"]["agent"] != verification["verifier"]["agent"]
            assert {s["source_id"] for s in record["sources"]} <= set(origin.source_ids)
            assert all(table[s["source_id"]] == index.source_url(s["source_id"])
                       for s in record["sources"])
        if origin.basis == "snapshot measurement":
            assert origin.records
            assert any(
                value == index.record(rid).get("score", index.record(rid).get("value"))
                for rid in origin.records
            )
    # A shown fact carries its provenance itself: record and source IDs.
    for row in decision.top:
        for shown in row.facts:
            record = index.record(shown.record_id)
            assert record["verification"]["outcome"] == "verified"
            assert record["value"] == shown.value
            assert [s["source_id"] for s in record["sources"]] == shown.source_ids
            assert all(sid in table for sid in shown.source_ids)


def test_html_is_self_contained_escaped_and_labels_lab_reports(index):
    from html.parser import HTMLParser

    from decision.explain import render_html

    decision = decide(spec(where=[]), index, facets=facets)
    html = render_html(decision, index)
    assert "<svg" in html and "prefers-color-scheme: dark" in html
    assert "Lab-reported" in html and "90 percent" in html
    assert "codex-cli@1.4" in html and "2026-08-01" in html

    class Links(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for key, value in attrs:
                if key in ("href", "src"):
                    assert tag == "a" and key == "href" and value in SOURCES.values()

    Links().feed(html)
    assert "<script" not in html
    decision.results[0].contributions[0].unit = "<img src=x onerror=alert(1)>"
    assert "<img" not in render_html(decision, index)


def test_html_without_estimates_says_capability_estimates_are_not_available(index):
    from decision.explain import render_html

    decision = decide(spec(where=[]), index, facets=facets)
    assert decision.results and not any(result.estimates for result in decision.results)
    html = render_html(decision, index)
    assert "Capability estimates and probabilities are not available." in html
    assert "include uncertainty intervals" not in html


def test_none_bypasses_explanation_without_changing_decision(index, monkeypatch):
    from pathlib import Path

    import decision.engine as engine
    import decision.explain as explanation

    request = spec("none")
    # Compile the actual engine with only the explanation branch removed.
    source = Path(engine.__file__).read_text()
    start = source.index('    if spec.explain != "none":')
    end = source.index("    return decision", start)
    namespace = {"__name__": "decision.engine_bypassed"}
    exec(compile(source[:start] + source[end:], engine.__file__, "exec"), namespace)

    def forbidden(*args, **kwargs):
        raise AssertionError("none entered explanation code")

    monkeypatch.setattr(explanation, "explain", forbidden)

    def baseline():
        return namespace["decide"](request, index, facets=facets)

    def actual():
        return decide(request, index, facets=facets)

    assert actual() == baseline()


def test_cli_writes_full_html_from_local_snapshot(index, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ops_cli import decide_cmd
    from ops_cli.legacy import app

    monkeypatch.setattr(decide_cmd, "_facet_lookup", lambda: facets)
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(
        "spec_version: 1\noptimize: {min: model.context_window}\n"
        "capabilities: {software_engineering: required}\n"
    )
    report = tmp_path / "out.html"
    result = CliRunner().invoke(
        app,
        [
            "decide",
            str(spec_path),
            "--explain",
            "full",
            "--snapshot-file",
            str(tmp_path / "snapshot.gz"),
            "--html",
            str(report),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert report.exists()
    assert "Lab-reported" in report.read_text()
    assert __import__("json").loads(result.stdout)["results"][0]["offering"]["model"] == "lab/b"


def test_missing_provenance_and_unverified_measurements_do_not_get_explained(index):
    from dataclasses import replace

    from decision.explain import ExplanationError

    first = index._evidence["lab/a"][0]
    index._evidence["lab/a"] = (replace(first, record_id=None),)
    with pytest.raises(ExplanationError, match="provenance"):
        decide(spec("summary"), index, facets=facets)
    assert decide(spec("none"), index, facets=facets).results
    index._evidence["lab/a"] = (replace(first, value=999),)
    with pytest.raises(ExplanationError, match="differs"):
        decide(spec("summary"), index, facets=facets)


def test_retired_context_elimination_keeps_its_snapshot_record():
    """A retired model that misses a context floor still cites the measured fact."""
    from decision.snapshot import load_built_snapshot
    from tests.snapshot_records import SOURCES as record_sources
    from tests.snapshot_records import model as record_model

    built = build_snapshot(
        SnapshotInputs(
            models=[record_model("lab/old", lifecycle="retired", context=64)],
            sources=record_sources,
        ),
        gate=False,
        as_of=date(2026, 10, 8),
    )
    snapshot = load_built_snapshot(built, include_archive=True, source="retired near miss")
    decision = decide(parse_spec({
        "spec_version": 1,
        "where": ["model.lifecycle = retired", "model.context_window >= 128"],
        "optimize": {"max": "model.context_window"},
        "explain": "full",
    }, facets=facets), snapshot, facets=facets)
    rows = [
        row for row in decision.eliminated.models
        if row.condition == "model.context_window >= 128"
    ]
    assert len(rows) == 1
    assert rows[0].value == 64
    assert rows[0].unit == "tokens"
    assert rows[0].records == ["lab/old#model.context_window"]
    matched = [
        origin for origin in decision.number_origins
        if origin.records == ["lab/old#model.context_window"]
    ]
    assert len(matched) == 1
    assert matched[0].basis == "snapshot measurement"


def test_benchmark_objective_uses_optimize_tipping_points(index):
    decision = decide(
        spec(
            where=[],
            optimize={"weights": {"swe_bench_pro": 2, "-model.context_window": 1}},
        ),
        index,
        facets=facets,
    )
    assert decision.results[0].offering.model == "lab/b"
    assert decision.results[0].contributions[1].evidence[0].value == 90
    assert decision.results[0].contributions[1].evidence[0].measured_by == "provider_self_report"
    assert decision.results[0].estimates is None


def test_objective_qualifiers_reach_the_optimiser(index):
    decision = decide(
        spec(where=[], optimize={"max": "swe_bench_pro @independent @default_effort"}),
        index,
        facets=facets,
    )
    assert decision.results[0].offering.model == "lab/a"
    assert decision.results[0].contributions[0].evidence[0].measured_by == "independent"


def test_fact_units_come_from_the_real_facet_registry(tmp_path):
    from decision.registry import facet

    built = build_snapshot(
        SnapshotInputs(models=[model("lab/a")], sources=SOURCES),
        as_of=date(2026, 9, 24),
    )
    snapshot = load_snapshot(
        built.write(tmp_path / "units.gz", key=None, ed25519_signer=None),
        key=None,
        public_keys={},
    )
    request = parse_spec(
        {"spec_version": 1, "optimize": {"max": "model.context_window"}, "explain": "full"},
        facets=facet,
    )
    decision = decide(request, snapshot, facets=facet)
    assert decision.results[0].contributions[0].unit == "tokens"


def test_top_twenty_does_not_depend_on_result_limit(index):
    decision = decide(spec(where=[], limit=1), index, facets=facets)
    assert len(decision.results) == 1
    assert len(decision.top) == 3
    assert [row.offering.model for row in decision.top] == ["lab/b", "lab/c", "lab/a"]


def test_pareto_decision_reports_dominated_candidates_as_eliminated(index):
    decision = decide(
        spec(
            where=[],
            optimize={"pareto": ["model.context_window", "model.max_output_tokens"]},
        ),
        index,
        facets=facets,
    )

    assert [row.offering.model for row in decision.results] == ["lab/a"]
    assert [
        (row.model, row.condition) for row in decision.eliminated.models
    ] == [
        ("lab/b", "dominated by lab/a"),
        ("lab/c", "dominated by lab/a"),
    ]


def test_empty_feasible_set_and_domain_objectives_remain_honest(index):
    empty = decide(spec(where=["model.max_output_tokens > 1000"]), index, facets=facets)
    assert empty.status == "no_feasible"
    assert empty.relax == ["model.max_output_tokens > 1000"]
    assert empty.constraint_costs[0].gain == {}
    domain = decide(spec(optimize={"max": "software_engineering"}), index, facets=facets)
    assert domain.status == "no_feasible"
    assert domain.relax == [
        "no model that meets the requirements has a value for software_engineering",
    ]
    assert [row.model for row in domain.may_qualify] == ["lab/a"]


def test_tipping_point_is_the_optimiser_weight_crossing(index):
    decision = decide(
        spec(
            where=[],
            optimize={"weights": {"swe_bench_pro": 2, "model.max_output_tokens": 1}},
        ),
        index,
        facets=facets,
    )
    assert decision.results[0].offering.model == "lab/b"
    assert [(p.dimension, p.threshold, p.new_top) for p in decision.tipping_points] == [
        ("model.max_output_tokens", 2, "lab/a"),
        ("swe_bench_pro", 1, "lab/a"),
    ]


def test_source_links_refuse_non_http_registered_urls(index):
    from decision.explain import ExplanationError

    index._sources["src-lab-docs"] = "javascript:alert(1)"
    with pytest.raises(ExplanationError, match="http"):
        decide(spec(), index, facets=facets)


def test_numeric_list_values_are_measurements_not_counts(tmp_path):
    from decision.contract import Decision, ModelElimination, OfferingRef
    from decision.explain import number_origins

    raw = fact("model", "lab/a", "sizes", [4, 8])
    built = build_snapshot(SnapshotInputs(models=[model("lab/a", facts=[raw])], sources=SOURCES))
    index = load_snapshot(
        built.write(tmp_path / "list.gz", key=None, ed25519_signer=None),
        key=None,
        public_keys={},
    )
    decision = Decision(
        decision_id="dec_12345678",
        snapshot=index.snapshot_id,
        spec_hash="sha256:" + "0" * 64,
        status="answered",
        explain="full",
    )
    decision.eliminated.models.append(ModelElimination(
        model="lab/a", offering=OfferingRef(model="lab/a"), condition="sizes in [10, 20]",
        values=[4, 8], records=["lab/a#sizes"]))
    origins = list(number_origins(decision, index))
    assert [o.basis for o in origins] == ["snapshot measurement", "snapshot measurement"]
    assert all(o.records == ["lab/a#sizes"] for o in origins)
    assert all(o.source_ids == ["src-lab-docs"] for o in origins)


def test_full_explains_multiple_measurements_failing_an_evidence_window(tmp_path):
    rows = [
        evidence("lab/a", "swe_bench_pro", value, measured_by="independent")
        for value in (40, 50)
    ]
    built = build_snapshot(
        SnapshotInputs(
            models=[
                model(
                    "lab/a",
                    facts=[fact("model", "lab/a", "model.context_window", 1),
                           fact("model", "lab/a", "model.weights_openness", "open_weights")],
                )
            ],
            evidence=rows,
            sources=SOURCES,
            benchmark_domains={"swe_bench_pro": [("software_engineering", "direct")]},
        )
    )
    index = load_snapshot(
        built.write(tmp_path / "multi.gz", key=None, ed25519_signer=None),
        key=None,
        public_keys={},
    )
    decision = decide(
        spec(where=[{"facet": "swe_bench_pro", "between": [60, 90]}]),
        index,
        facets=facets,
    )
    (reason,) = decision.eliminated.models
    assert reason.value is None
    assert reason.values == [40, 50]
    assert len(reason.records) == 2


@pytest.mark.parametrize("relative", [
    ["model.context_window >= best(0)"],
    ["all(model.context_window >= best(0); model.max_output_tokens >= 5)"],
    ["model.context_window >= best(0)", "model.max_output_tokens >= best(0)"],
    ["model.max_output_tokens >= best(0)", "model.context_window >= best(0)"],
])
def test_full_explanation_uses_the_same_best_anchor_as_filtering(relative):
    index = loaded_index({
        "lab/a": {"model.context_window": 100, "model.max_output_tokens": 1},
        "lab/b": {"model.context_window": 10, "model.max_output_tokens": 10},
        "lab/c": {"model.context_window": 8, "model.max_output_tokens": 10},
    })
    requested = spec(
        where=["model.max_output_tokens >= 5", *relative],
        optimize={"max": "model.context_window"}, capabilities={},
    )
    result = decide(requested, index, facets=facets)
    assert [row.model for row in result.results] == ["lab/b"]
    assert {row.model for row in result.eliminated.models} == {"lab/a", "lab/c"}
    near = {row.offering.model: row.distance for row in result.near_misses}
    assert "lab/c" in near
    if relative == ["model.context_window >= best(0)"]:
        assert near == {"lab/a": 4, "lab/c": 2}


@pytest.mark.parametrize("where, admits, gain", [
    (["model.context_window >= 50"], 2, {}),
    (["model.context_window <= 5"], 1, {"model.context_window": 9}),
])
def test_constraint_costs_keep_the_requested_access_reach(where, admits, gain):
    from decision.snapshot import load_built_snapshot
    from tests.snapshot_records import model, offering

    built = build_snapshot(SnapshotInputs(
        models=[model("lab/api", context=1), model("lab/api-high", context=10),
                model("lab/local-only", context=100)],
        offerings=[offering("lab/api"), offering("lab/api-high")], sources=SOURCES,
    ), gate=False, as_of=date(2026, 9, 25))
    index = load_built_snapshot(built, include_archive=True)
    requested = spec(where=where, access="own_software",
                     optimize={"max": "model.context_window"}, capabilities={})
    result = decide(requested, index, facets=facets)
    rerun = decide(requested.model_copy(update={"where": []}), index, facets=facets)
    (cost,) = result.constraint_costs
    assert cost.admits == admits == len(rerun.results) - len(result.results)
    assert cost.gain == gain
    if not result.results:
        assert result.relax_single.gates[0].admits == admits


# ── a fact that does not apply (MODEL-639) ──────────────────────────────────

EMBED = "lab/embed"
TOOLS, OUTPUT, ACTIVE = "feature.tool_calling", "model.max_output_tokens", "model.parameters_active"
TOOLS_SUFFIX = f"; Tool calling does not apply to this model: {NA_SENTENCE}."
OUTPUT_SUFFIX = f"; Maximum output tokens does not apply to this model: {NA_SENTENCE}."


@pytest.fixture(scope="module")
def na_built(tmp_path_factory):
    registry = not_applicable_registry(tmp_path_factory.mktemp("na"))
    return registry, loaded_inputs(not_applicable_inputs(), registry=registry)


@pytest.fixture
def na_index(na_built, monkeypatch):
    """The lineup, with the fixture registry as the one loaded at decision time."""
    registry, index = na_built
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return index


def na_decide(index, level="full", **request):
    request = {"spec_version": 1, "explain": level, "limit": 10} | request
    return decide(parse_spec(request, facets=facets), index, facets=facets)


def _models(rows):
    return [row.offering.model for row in rows]


def assert_counts_add_up(decision):
    """Each step passes its rows on to the next, and every row is somewhere exactly once."""
    funnel = decision.eliminated.funnel
    for step, following in zip(funnel, funnel[1:]):
        assert (following.before, following.models_before, following.offerings_before) == (
            step.after, step.models_after, step.offerings_after)
    assert funnel[-1].after == len(decision.results)
    if decision.explain == "full":
        assert funnel[0].before == (len(decision.results) + len(decision.may_qualify)
                                    + len(decision.eliminated.models))
        removed = sum(step.before - step.after - step.may_qualify for step in funnel)
        assert removed == len(decision.eliminated.models)


def test_a_condition_on_a_fact_that_does_not_apply_names_it_and_the_sentence(na_index):
    decision = na_decide(na_index, where=["feature.tool_calling = true"],
                         optimize={"max": "model.context_window"})
    (row,) = [row for row in decision.eliminated.models if row.model == EMBED]
    assert row.condition == "feature.tool_calling = true" + TOOLS_SUFFIX
    assert row.not_applicable == [TOOLS]
    assert (row.value, row.values, row.records) == (None, [], [])
    (group,) = [group for group in decision.eliminated.model_groups if group.model == EMBED]
    (offering,) = group.offerings
    assert offering.condition == row.condition
    assert offering.not_applicable == [TOOLS]
    beta = next(row for row in decision.eliminated.models if row.model == "lab/beta")
    assert beta.condition == "feature.tool_calling = true"
    assert "not_applicable" not in beta.model_dump()


@pytest.mark.parametrize("level", ["none", "summary", "full"])
def test_a_model_the_condition_does_not_apply_to_is_left_out_at_every_level(na_index, level):
    decision = na_decide(na_index, level, where=["feature.tool_calling = true"],
                         optimize={"max": "model.context_window"})
    assert _models(decision.results) == ["lab/alpha"]
    assert decision.may_qualify == []
    assert EMBED not in {row.model for row in decision.by_model if row.status != "eliminated"}
    if level == "none":
        assert decision.eliminated.funnel == []
        return
    assert [step.condition for step in decision.eliminated.funnel] == [
        "feature.tool_calling = true"]
    assert_counts_add_up(decision)


def test_a_gate_that_does_not_apply_is_not_counted_as_data_not_collected(na_index):
    decision = na_decide(na_index, "none", where=["feature.tool_calling = true",
                                                  "offering.price.input <= 2"],
                         optimize={"min": "offering.price.input"})
    assert decision.status == "no_feasible"
    assert decision.may_qualify == []
    assert decision.warnings == []
    assert decision._uncollected == ()


def test_an_elimination_for_a_fact_that_does_not_apply_is_never_a_near_miss(na_index):
    decision = na_decide(na_index, where=["feature.tool_calling = true"],
                         optimize={"max": "model.context_window"})
    assert _models(decision.near_misses) == ["lab/beta"]
    assert all(miss.value is not None for miss in decision.near_misses)


@pytest.mark.parametrize("level", ["none", "summary", "full"])
def test_a_row_the_objective_removed_is_an_elimination_with_its_funnel_step(na_index, level):
    decision = na_decide(na_index, level, optimize={"max": "model.max_output_tokens"})
    assert decision.status == "answered"
    assert _models(decision.results) == ["lab/alpha", "lab/beta"]
    assert decision.may_qualify == []
    assert decision._feasible_models == ("lab/alpha", "lab/beta")
    if level == "none":
        assert decision.eliminated.funnel == []
        return
    assert decision.eliminated.funnel == [FunnelStep(
        condition="max model.max_output_tokens", before=3, after=2, may_qualify=0,
        models_before=3, models_after=2, offerings_before=3, offerings_after=2)]
    assert_counts_add_up(decision)
    if level == "summary":
        assert decision.eliminated.models == []
        return
    (row,) = decision.eliminated.models
    assert (row.model, row.offering.provider) == (EMBED, "sambanova")
    assert row.condition == "max model.max_output_tokens" + OUTPUT_SUFFIX
    assert row.not_applicable == [OUTPUT]
    assert row.value is None


RELEASED = "model.release_date >= 2020-01-01"
OBJECTIVE = "max model.max_output_tokens"
EVERY = ("lab/alpha", "lab/beta", EMBED)


def na_lineup(na_built, monkeypatch, *, released, models=EVERY):
    """The fixture lineup cut to ``models``. Only ``released`` have a release date, so
    ``RELEASED`` sets the others aside."""
    registry, _ = na_built
    inputs = not_applicable_inputs()
    cards = [card for card in inputs.models if card["id"] in models]
    for card in cards:
        if card["id"] in released:
            card["facts"].append(fact("model", card["id"], "model.release_date", "2024-01-01"))
    inputs = replace(
        inputs, models=cards,
        offerings=[row for row in inputs.offerings if row["model"] in models],
        evidence=[row for row in inputs.evidence if row["subject"]["id"] in models])
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return loaded_inputs(inputs, registry=registry)


def _steps(decision):
    return [(s.condition, s.before, s.after, s.may_qualify) for s in decision.eliminated.funnel]


@pytest.mark.parametrize("level", ["none", "summary", "full"])
def test_the_objective_removes_a_row_a_hard_condition_set_aside(na_built, monkeypatch, level):
    index = na_lineup(na_built, monkeypatch, released=("lab/alpha", "lab/beta"))
    decision = na_decide(index, level, where=[RELEASED], optimize={"max": OUTPUT})
    assert decision.status == "answered"
    assert _models(decision.results) == ["lab/alpha", "lab/beta"]
    assert decision.may_qualify == [] and decision.warnings == []
    assert _steps(decision) == ([] if level == "none" else [
        (RELEASED, 3, 2, 1), (OBJECTIVE, 2, 2, 0)])
    assert [(row.model, row.condition, row.not_applicable)
            for row in decision.eliminated.models] == (
        [(EMBED, OBJECTIVE + OUTPUT_SUFFIX, [OUTPUT])] if level == "full" else [])
    assert [row.status for row in decision.by_model if row.model == EMBED] == (
        ["eliminated"] if level == "full" else [])


@pytest.mark.parametrize("optimize", [
    {"weights": {OUTPUT: 0.5, "-offering.price.input": 0.5}},
    {"pareto": [OUTPUT, "-offering.price.input"]},
    {"lexicographic": [{"max": "model.context_window"}, {"max": OUTPUT}]},
], ids=["weights", "pareto", "later lexicographic step"])
def test_an_objective_that_removes_no_row_leaves_a_set_aside_row_listed(
        na_built, monkeypatch, optimize):
    index = na_lineup(na_built, monkeypatch, released=("lab/alpha", "lab/beta"))
    decision = na_decide(index, where=[RELEASED], optimize=optimize)
    assert decision.status == "partial"
    assert [(row.model, row.unknown) for row in decision.may_qualify] == [
        (EMBED, ["model.release_date"])]
    assert _steps(decision) == [(RELEASED, 3, 2, 1)]
    assert decision.eliminated.models == []


def test_nothing_is_uncollected_for_a_set_aside_row_the_objective_removed(na_built, monkeypatch):
    index = na_lineup(na_built, monkeypatch, released=("lab/alpha", "lab/beta"))
    decision = na_decide(index, where=[RELEASED, "offering.price.input <= 1"],
                         optimize={"max": OUTPUT})
    assert (decision.status, decision.may_qualify) == ("no_feasible", [])
    assert decision.warnings == [] and decision._uncollected == ()
    assert decision.relax == ["offering.price.input <= 1"]
    assert _steps(decision) == [(RELEASED, 3, 2, 1), ("offering.price.input <= 1", 2, 0, 0),
                                (OBJECTIVE, 0, 0, 0)]
    assert {row.model: row.condition for row in decision.eliminated.models} == {
        "lab/alpha": "offering.price.input <= 1", "lab/beta": "offering.price.input <= 1",
        EMBED: OBJECTIVE + OUTPUT_SUFFIX}


def test_the_objective_removes_a_row_the_reach_left_unknown(na_index):
    from decision.engine import _decide
    from decision.estate import Reach

    row = "sambanova/{}/global/standard".format
    reach = Reach(via={row("lab/alpha"): ("api", "sambanova"), row("lab/beta"): ("api", "sambanova")},
                  unknown={row(EMBED): ("model.fits_hardware",)}, hosted=frozenset(), marginal={})
    spec = parse_spec({"spec_version": 1, "explain": "full", "limit": 10,
                       "optimize": {"max": OUTPUT}}, facets=facets)
    decision = _decide(spec, na_index, facets=facets, _reach=reach)
    assert (decision.status, decision.may_qualify) == ("answered", [])
    assert decision.warnings == [] and decision._uncollected == ()
    assert _steps(decision) == [(OBJECTIVE, 2, 2, 0)]
    assert [(r.model, r.condition) for r in decision.eliminated.models] == [
        (EMBED, OBJECTIVE + OUTPUT_SUFFIX)]


class _Unread:
    """An index that fails when read."""

    def __getattr__(self, name):
        raise AssertionError(f"the index was read: {name}")


def test_the_seam_reads_nothing_without_a_set_aside_row_or_for_a_computed_fact(
        na_index, monkeypatch):
    from decision import engine as engine_module
    from decision.not_applicable import set_aside_unrankable

    output = parse_spec({"spec_version": 1, "optimize": {"max": OUTPUT}}, facets=facets).optimize
    cost = parse_spec({"spec_version": 1, "optimize": {"min": "offering.cost_per_task"}},
                      facets=facets).optimize
    assert set_aside_unrankable(_Unread(), output, ()) == ()
    assert set_aside_unrankable(_Unread(), cost, ["lab/alpha"]) == ()

    def unread(*_args, **_kwargs):
        raise AssertionError("the seam ran with no set-aside row")

    monkeypatch.setattr(engine_module, "set_aside_unrankable", unread)
    decision = na_decide(na_index, optimize={"max": OUTPUT})
    assert _models(decision.results) == ["lab/alpha", "lab/beta"]


def test_a_model_with_one_offering_kept_and_one_set_aside_is_removed_whole(na_built, monkeypatch):
    registry, _ = na_built
    inputs = not_applicable_inputs()
    second = "groq/lab/embed/global/standard"   # no input price: the price condition sets it aside
    inputs = replace(inputs, offerings=[*inputs.offerings, offering(EMBED, "groq", facts=[
        fact("offering", second, "offering.price.batch_input", "not_offered", source="src-pricing")])])
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    decision = na_decide(loaded_inputs(inputs, registry=registry),
                         where=["offering.price.input <= 5"], optimize={"max": OUTPUT})
    assert (decision.status, decision.may_qualify) == ("answered", [])
    gate, objective = decision.eliminated.funnel
    assert (gate.before, gate.after, gate.may_qualify, gate.models_may_qualify) == (4, 3, 1, 1)
    assert (objective.before, objective.after, objective.models_before, objective.models_after,
            objective.offerings_before, objective.offerings_after) == (3, 2, 3, 2, 3, 2)
    assert sorted((r.model, r.offering.provider) for r in decision.eliminated.models) == [
        (EMBED, "groq"), (EMBED, "sambanova")]
    (entry,) = [r for r in decision.by_model if r.model == EMBED]
    assert (entry.status, [o.status for o in entry.offerings]) == (
        "eliminated", ["eliminated", "eliminated"])


def test_the_conditions_keep_nothing_and_the_objective_removes_the_rest(na_built, monkeypatch):
    index = na_lineup(na_built, monkeypatch, released=(), models=(EMBED,))
    decision = na_decide(index, where=[RELEASED], optimize={"max": OUTPUT})
    assert (decision.status, decision.may_qualify) == ("no_feasible", [])
    assert decision.warnings == [] and decision._uncollected == ()
    # Dropping the condition leaves only a model the objective cannot rank.
    assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
    assert decision.relax_single.status == "none"
    assert _steps(decision) == [(RELEASED, 1, 0, 1), (OBJECTIVE, 0, 0, 0)]
    assert [(r.model, r.condition) for r in decision.eliminated.models] == [
        (EMBED, OBJECTIVE + OUTPUT_SUFFIX)]


def test_a_condition_whose_removal_admits_a_rankable_model_is_still_relax(na_built, monkeypatch):
    index = na_lineup(na_built, monkeypatch, released=("lab/alpha",), models=("lab/alpha", EMBED))
    cheap = "offering.price.input <= 1"
    decision = na_decide(index, where=[RELEASED, cheap], optimize={"max": OUTPUT})
    assert (decision.status, decision.may_qualify) == ("no_feasible", [])
    assert decision.relax == [cheap]
    assert {row.model: row.condition for row in decision.eliminated.models} == {
        "lab/alpha": cheap, EMBED: OBJECTIVE + OUTPUT_SUFFIX}


def test_a_rankable_row_still_set_aside_keeps_relax_off_the_objective(na_built, monkeypatch):
    # lab/alpha's class is unknown: the class condition sets it aside, and fewest() never
    # drops a class condition. The objective can rank it, so it does not apply to "none".
    index = na_lineup(na_built, monkeypatch, released=("lab/alpha",), models=("lab/alpha", EMBED))
    decision = na_decide(index, where=["any(model.class = text-generator; model.class = vectoriser)",
                                       RELEASED], optimize={"max": OUTPUT})
    assert decision.status == "no_feasible"
    assert "lab/alpha" in [row.model for row in decision.may_qualify]
    assert [(r.model, r.condition) for r in decision.eliminated.models] == [
        (EMBED, OBJECTIVE + OUTPUT_SUFFIX)]
    assert decision.relax != [NO_APPLICABLE_OBJECTIVE]
    assert decision.relax == [NO_COMPLETE_OBJECTIVE_VALUES]


def test_rows_the_objective_can_rank_stay_set_aside_when_it_removes_every_kept_row(
        na_built, monkeypatch):
    from decision.summary import summarize

    index = na_lineup(na_built, monkeypatch, released=(EMBED,))
    for level in ("full", "none"):
        spec = parse_spec({"spec_version": 1, "where": [RELEASED], "optimize": {"max": OUTPUT},
                           "explain": level}, facets=facets)
        decision = decide(spec, index, facets=facets)
        # Dropping RELEASED admits the two rankable text generators (MODEL-652).
        assert (decision.status, decision.relax) == ("no_feasible", [RELEASED])
        assert [(row.model, row.unknown) for row in decision.may_qualify] == [
            ("lab/alpha", ["model.release_date"]), ("lab/beta", ["model.release_date"])]
        assert decision.warnings == []
        text, _mentions = summarize(decision, spec)
        assert "exclude every model" not in text
        assert (f"The objective applies to none of the remaining models ({OUTPUT}), "
                "so ModelSpec cannot order them.") in text
        assert f"Removing only {RELEASED} would let " in text
        if level == "full":
            assert _steps(decision) == [(RELEASED, 3, 1, 2), (OBJECTIVE, 1, 0, 0)]


def test_the_objective_funnel_step_is_absent_when_it_removed_no_row(na_index):
    decision = na_decide(na_index, "summary", optimize={"max": "model.context_window"})
    assert decision.eliminated.funnel == []


def test_a_lexicographic_first_step_names_its_direction(na_index):
    decision = na_decide(na_index, optimize={"lexicographic": [
        {"min": "model.max_output_tokens"}, {"max": "model.context_window"}]})
    assert decision.eliminated.funnel[-1].condition == "min model.max_output_tokens"
    (row,) = decision.eliminated.models
    assert row.condition == "min model.max_output_tokens" + OUTPUT_SUFFIX


@pytest.mark.parametrize("level", ["none", "summary", "full"])
def test_an_objective_that_applies_to_none_is_no_feasible(na_index, level):
    decision = na_decide(na_index, level, where=["model.class = vectoriser unknown(fail)"],
                         optimize={"max": "model.max_output_tokens"})
    assert decision.status == "no_feasible"
    assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
    assert decision.results == decision.may_qualify == []
    assert decision._feasible_models == ()
    assert NOT_COLLECTED_WARNING not in decision.warnings
    if level == "none":
        return
    funnel = decision.eliminated.funnel
    assert [(step.condition, step.before, step.after) for step in funnel] == [
        ("model.class = vectoriser unknown(fail)", 3, 1), ("max model.max_output_tokens", 1, 0)]
    assert_counts_add_up(decision)
    if level == "full":
        removed = next(row for row in decision.eliminated.models if row.model == EMBED)
        assert removed.condition == "max model.max_output_tokens" + OUTPUT_SUFFIX


def test_the_top_picks_preference_earns_no_credit_and_says_why(na_index):
    decision = na_decide(na_index, optimize={"weights": {
        "-offering.price.input": 0.9, "feature.tool_calling": {"prefer": True, "weight": 0.1}}})
    top = decision.results[0]
    assert top.model == EMBED
    (part,) = [part for part in top.contributions if part.dimension == TOOLS]
    assert (part.preference_status, part.not_applicable_reason) == ("not_applicable", NA_SENTENCE)
    assert (part.value, part.raw_value, part.preferred_value) == (0.0, None, True)
    assert "unknown_preference_value" not in top.warnings
    others = [part for row in decision.results[1:] for part in row.contributions
              if part.dimension == TOOLS]
    assert {part.preference_status for part in others} == {"satisfied", "not_satisfied"}
    assert all(part.not_applicable_reason is None for part in others)
    (shown,) = [row for row in decision.top if row.offering.model == EMBED]
    assert shown.contributions == []
    assert shown.not_applicable_facets == [NotApplicableFacet(facet=TOOLS, reason=NA_SENTENCE)]
    assert TOOLS not in shown.unknown_facets


def test_a_weighted_term_that_does_not_apply_is_listed_on_the_row(na_index):
    decision = na_decide(na_index, optimize={"weights": {
        "model.max_output_tokens": 0.5, "-offering.price.input": 0.5}})
    embed = next(row for row in decision.results if row.model == EMBED)
    (part,) = [part for part in embed.contributions if part.dimension == OUTPUT]
    assert (part.value, part.raw_value, part.not_applicable_reason) == (0.0, None, NA_SENTENCE)
    assert part.preference_status is None
    assert "missing_objective_value" not in embed.warnings
    for row in decision.top:
        listed = [item.facet for item in row.not_applicable_facets]
        assert listed == ([OUTPUT] if row.offering.model == EMBED else [])
    assert all(part.not_applicable_reason is None
               for row in decision.results if row.model != EMBED for part in row.contributions)


def test_a_term_no_feasible_row_has_a_value_for_reports_no_range(na_index):
    decision = na_decide(na_index, where=["offering.price.input <= 1"], optimize={"weights": {
        "model.max_output_tokens": 0.5, "-offering.price.input": 0.5}})
    (row,) = decision.results
    (part,) = [part for part in row.contributions if part.dimension == OUTPUT]
    assert part.normalisation == (
        "feasible min-max; max; no feasible candidate has a value, so there is no range")
    assert "None" not in part.normalisation
    Decision.model_validate_json(decision.model_dump_json())


def test_an_architecture_fact_that_does_not_apply_is_not_listed_as_unknown(na_index):
    decision = na_decide(na_index, where=["model.parameters_active >= 1 soft(0.1)"],
                         optimize={"min": "offering.price.input"})
    shown = {row.offering.model: row for row in decision.top}
    assert shown[EMBED].not_applicable_facets == [
        NotApplicableFacet(facet=ACTIVE, reason=NA_SENTENCE)]
    assert ACTIVE not in shown[EMBED].unknown_facets
    assert "model.architecture" in shown[EMBED].unknown_facets
    assert shown["lab/alpha"].not_applicable_facets == []
    assert "model.architecture" in shown["lab/alpha"].unknown_facets


def test_the_html_report_says_a_fact_does_not_apply_and_never_unknown(na_index):
    from decision.explain import render_html

    decision = na_decide(na_index, optimize={"weights": {
        "model.max_output_tokens": 0.5, "-offering.price.input": 0.5}})
    html = render_html(decision, na_index)
    not_applicable = f"Not applicable: {NA_SENTENCE}."
    assert f"<p>{OUTPUT}: {not_applicable}; normalised value 0 dimensionless;" in html
    assert f"<p>{OUTPUT}: {not_applicable}</p>" in html
    assert f"{OUTPUT}: unknown" not in html


def test_an_offering_is_eliminated_with_the_same_words_as_its_models_other_offering(
        na_built, monkeypatch, tmp_path):
    """Review Focus 1, on a model sold through two offerings."""
    from tests.snapshot_records import offering

    registry, _ = na_built
    inputs = not_applicable_inputs()
    inputs.offerings.append(offering(EMBED, "fireworks-ai", price=1.5))
    index = loaded_inputs(inputs, registry=registry)
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    decision = na_decide(index, where=["feature.tool_calling = true"],
                         optimize={"max": "model.context_window"})
    (group,) = [group for group in decision.eliminated.model_groups if group.model == EMBED]
    assert sorted(row.offering.provider for row in group.offerings) == ["fireworks-ai", "sambanova"]
    assert {row.condition for row in group.offerings} == {
        "feature.tool_calling = true" + TOOLS_SUFFIX}
    assert [row.not_applicable for row in group.offerings] == [[TOOLS], [TOOLS]]
    (viewed,) = [row for row in decision.by_model if row.model == EMBED]
    assert sorted(item.offering.provider for item in viewed.offerings) == [
        "fireworks-ai", "sambanova"]
    assert [item.not_applicable_facets for item in viewed.offerings] == [
        [NotApplicableFacet(facet=TOOLS, reason=NA_SENTENCE)]] * 2


def test_an_objective_with_no_ranking_fact_refuses_a_removed_row():
    from types import SimpleNamespace

    from decision.contract import Objective
    from decision.explain import objective_eliminations

    ordered = SimpleNamespace(not_applicable=((EMBED, OUTPUT),))
    with pytest.raises(ValueError, match="ranks on no single fact"):
        objective_eliminations(Objective(weights={OUTPUT: 1.0}), ordered)


def test_the_objective_step_is_told_from_a_gates_step(na_index):
    from decision.explain import is_objective_condition

    decision = na_decide(na_index, "summary", where=["offering.price.input <= 2"],
                         optimize={"max": OUTPUT})
    gate, objective = decision.eliminated.funnel
    assert not is_objective_condition(gate.condition)
    assert is_objective_condition(objective.condition)
    assert not is_objective_condition("max_output(x) = 1")


def test_a_relaxation_admits_no_row_the_objective_cannot_rank(na_index):
    decision = na_decide(na_index, optimize={"max": OUTPUT},
                         where=["offering.price.input <= 1", "model.context_window >= 999999"])
    costs = {cost.condition: cost.admits for cost in decision.constraint_costs}
    assert costs == {"offering.price.input <= 1": 0, "model.context_window >= 999999": 0}
    rerun = na_decide(na_index, where=["offering.price.input <= 1"], optimize={"max": OUTPUT})
    assert rerun.results == []


@pytest.mark.parametrize(("optimize", "listed"), [
    ({"max": OUTPUT}, []),
    ({"lexicographic": [{"max": OUTPUT}, {"min": "offering.price.input"}]}, []),
    ({"weights": {OUTPUT: 0.5, "-offering.price.input": 0.5}}, [EMBED]),
    ({"pareto": [OUTPUT, "-offering.price.input"]}, [EMBED]),
], ids=["max", "lexicographic", "weights", "pareto"])
def test_a_near_miss_the_objective_cannot_rank_is_never_listed(na_index, optimize, listed):
    decision = na_decide(na_index, where=["offering.price.input <= 0.5"], optimize=optimize)
    assert [miss.offering.model for miss in decision.near_misses
            if miss.offering.model == EMBED] == listed
    assert {"lab/alpha", "lab/beta"} <= set(_models(decision.near_misses))
