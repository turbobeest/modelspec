"""MODEL-633: with_estate carries the data_not_collected warning and its sentence."""

from __future__ import annotations

from decision.contract import NOT_COLLECTED_WARNING, parse_spec
from decision.engine import decide
from decision.registry import facet as facets
from decision.summary import not_collected_sentence, summarize
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from tests.snapshot_records import SOURCES, fact, model
from tests.test_decision_regions import EU_MEMBERS

PROVIDER = "anthropic"


def index_of(regions: list[tuple[str, str]]):
    models, offerings = [], []
    for slug, region in regions:
        mid = f"lab/{slug}"
        oid = f"{PROVIDER}/{mid}/{region}/standard"
        models.append(model(mid))
        offerings.append({"model": mid, "provider": PROVIDER, "region": region, "tier": "standard",
                          "facts": [fact("offering", oid, "offering.price.input", 3.0,
                                         source="src-pricing")]})
    built = build_snapshot(SnapshotInputs(models=models, offerings=offerings, sources=SOURCES),
                           gate=False)
    return load_built_snapshot(built, include_archive=True, source="model-633 test")


def _spec(estate: dict | None):
    raw = {"spec_version": 1, "where": [EU_MEMBERS],
           "optimize": {"max": "model.context_window"}, "explain": "full"}
    if estate is not None:
        raw["estate"] = estate
    return parse_spec(raw, facets=facets)


def test_with_estate_carries_the_warning_and_the_sentence() -> None:
    index = index_of([("a", "global"), ("b", "global")])
    decision = decide(_spec({"providers": [PROVIDER]}), index, facets=facets)
    assert decision.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in decision.warnings
    held = decision.with_estate
    assert held is not None and held.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in held.warnings
    sentence, _ = summarize(decision, _spec(None))
    base = not_collected_sentence(decision, _spec(None))
    assert base and "settles offering.region" in base
    assert held.gap.summary.endswith(" " + base)
    assert held.gap.summary.count("ModelSpec has no data yet") == 1
    # The same sentence the base decision's summary_for_user carries.
    assert base in sentence


def test_no_warning_when_the_estate_reaches_nothing() -> None:
    index = index_of([("a", "global")])
    decision = decide(_spec({"providers": [PROVIDER], "exhausted": [PROVIDER]}),
                      index, facets=facets)
    held = decision.with_estate
    assert held is not None
    assert NOT_COLLECTED_WARNING not in held.warnings
    assert "no data yet" not in held.gap.summary


def test_a_feasible_estate_gets_neither_the_warning_nor_the_sentence() -> None:
    index = index_of([("a", "DE")])
    raw = {"spec_version": 1, "where": ["offering.region in {DE}"],
           "optimize": {"max": "model.context_window"}, "explain": "full",
           "estate": {"providers": [PROVIDER]}}
    decision = decide(parse_spec(raw, facets=facets), index, facets=facets)
    held = decision.with_estate
    assert decision.status != "no_feasible" and held.status != "no_feasible"
    assert held.results
    assert NOT_COLLECTED_WARNING not in held.warnings
    assert "no data yet" not in held.gap.summary


def _refinement_index():
    """lab/scored (openai) has long-context evidence; lab/blank (anthropic) has none."""
    from datetime import date

    from decision.registry import default
    from tests.snapshot_records import evidence, offering

    scores = {"lab/scored": 95, "lab/mid-a": 70, "lab/mid-b": 60, "lab/low": 20}
    ids = (*scores, "lab/blank")
    built = build_snapshot(SnapshotInputs(
        models=[model(mid, facts=[fact("model", mid, "model.class", "text-generator")])
                for mid in ids],
        sources=SOURCES,
        offerings=[offering(mid, PROVIDER if mid == "lab/blank" else "openai") for mid in ids],
        evidence=[evidence(mid, "quality", score, interval=[score - 0.1, score + 0.1])
                  for mid, score in scores.items()],
        benchmark_domains={"quality": [("software_engineering", "direct")]},
        benchmark_refinements={"quality": [("input_length_long_context", "direct")]},
        benchmark_metadata={"quality": {"random_baseline": 0, "sample_size": 500,
                                        "direction": "higher_is_better"}},
    ), registry=default(), gate=False, as_of=date(2026, 9, 25))
    return load_built_snapshot(built)


def _refinement_spec(estate: dict | None):
    raw = {"spec_version": 1, "optimize": {"weights": {"any/input_length_long_context": 1}},
           "explain": "full"}
    if estate is not None:
        raw["estate"] = estate
    return parse_spec(raw, facets=facets)


def test_a_cross_domain_refinement_keeps_the_warning_and_names_the_refinement() -> None:
    spec = _refinement_spec({"providers": [PROVIDER]})
    decision = decide(spec, _refinement_index(), facets=facets)
    # The unrestricted answer ranks the scored model; only the estate probe lacks the data.
    assert decision.status != "no_feasible"
    assert NOT_COLLECTED_WARNING not in decision.warnings
    held = decision.with_estate
    assert held.status == "no_feasible"
    assert NOT_COLLECTED_WARNING in held.warnings
    assert "settles input_length_long_context" in held.gap.summary
    assert "any/" not in held.gap.summary
    assert held.gap.summary.endswith(
        " ModelSpec has no data yet that settles input_length_long_context for the candidates "
        "that could qualify, so it cannot evaluate that requirement and does not guess.")
