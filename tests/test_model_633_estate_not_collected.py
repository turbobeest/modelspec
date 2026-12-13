"""MODEL-633: with_estate carries the data_not_collected warning and its sentence."""

from __future__ import annotations

from decision.contract import NOT_COLLECTED_WARNING, parse_spec
from decision.engine import decide
from decision.registry import facet as facets
from decision.summary import summarize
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
    assert "ModelSpec has no data yet that settles offering.region" in held.gap.summary
    assert "ModelSpec has no data yet that settles offering.region" in sentence
    assert held.gap.summary.count("ModelSpec has no data yet") == 1


def test_no_warning_when_the_estate_reaches_nothing() -> None:
    index = index_of([("a", "global")])
    decision = decide(_spec({"providers": [PROVIDER], "exhausted": [PROVIDER]}),
                      index, facets=facets)
    held = decision.with_estate
    assert held is not None
    assert NOT_COLLECTED_WARNING not in held.warnings
    assert "no data yet" not in held.gap.summary


def test_a_decision_without_the_gap_has_no_warning_on_with_estate() -> None:
    index = index_of([("a", "DE")])
    raw = {"spec_version": 1, "where": ["offering.region in {SG}"],
           "optimize": {"max": "model.context_window"}, "explain": "full",
           "estate": {"providers": [PROVIDER]}}
    decision = decide(parse_spec(raw, facets=facets), index, facets=facets)
    assert NOT_COLLECTED_WARNING not in decision.with_estate.warnings
