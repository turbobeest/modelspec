"""The shipped not-applicable table (MODEL-640): its ten pairs, and what they do on the
repository's frozen public image."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from decision import registry as registry_module
from decision.bounded import project
from decision.contract import ResponseOptions, parse_spec
from decision.engine import decide
from decision.excluded import excluded_sources
from decision.not_applicable import elimination_suffix, ranking_fact, rule_class_of
from decision.optimise import NO_APPLICABLE_OBJECTIVE
from decision.registry import default
from decision.snapshot import (
    SnapshotBuildError,
    audit_build,
    collect_repo,
    load_built_snapshot,
    load_premier,
)
from decision.templates import load_catalogue
from decision.vocabulary import build_vocabulary
from pipeline.build import use_case_image_date
from scripts.fill_loop.build import Built
from scripts.fill_loop.config import load as load_fill_loop_config
from scripts.fill_loop.worklist import work_items
from scripts import not_applicable_ratchet as ratchet
from tests.snapshot_records import (
    loaded_inputs,
    not_applicable_inputs,
    registry_with_not_applicable,
)

ROOT = Path(__file__).resolve().parents[1]
PREMIER = ROOT / "premier/slice-1.yaml"

SENTENCE = "this kind of model returns vectors or scores, not generated text"
FACTS = ("model.max_output_tokens", "feature.streaming", "feature.structured_output",
         "feature.tool_calling", "feature.effort_controls")
CLASSES = ("vectoriser", "orderer")
SELF_HOST = "model.weights_openness = open_weights unknown(fail)"
COST = {"weights": {"-offering.cost_per_task": 1.0}}
TOOLS_SUFFIX = elimination_suffix("Tool calling", SENTENCE)
OUTPUT_SUFFIX = elimination_suffix("Maximum output tokens", SENTENCE)


def _build(registry):
    audit = audit_build(collect_repo(ROOT), registry=registry, premier=load_premier(PREMIER),
                        as_of=use_case_image_date(ROOT), guard=excluded_sources())
    return audit, load_built_snapshot(audit.snapshot, include_archive=True)


@pytest.fixture(scope="module")
def image():
    """The public image built with the shipped registry, and loaded."""
    return _build(default())


@pytest.fixture(scope="module")
def empty_image(tmp_path_factory):
    """The public image built with a table that names no pair."""
    return _build(registry_with_not_applicable(tmp_path_factory.mktemp("empty"), {}))


def _eight(snap):
    return {c for c in snap.candidates() if rule_class_of(snap, c) in CLASSES}


def _spec(**request):
    request = {"spec_version": 1, "optimize": COST, "explain": "full", "limit": 100} | request
    return parse_spec(request, facets=default().facet)


def _decide(snap, **request):
    return decide(_spec(**request), snap, facets=default().facet)


def _bounded(snap, **request):
    """The complete answer, and the bounded answer made from it."""
    spec = _spec(**request)
    decision = decide(spec, snap, facets=default().facet)
    return decision, project(decision, ResponseOptions(fields=["model"]), spec=spec,
                             not_applied=[])


def _kept(decision):
    return ({row.offering.model for row in decision.results}
            | {row.model for row in decision.may_qualify})


def _conditions(decision, models):
    return Counter(row.condition for row in decision.eliminated.models if row.model in models)


def test_the_table_names_exactly_the_ten_pairs():
    table = {(f.id, c): s for f in default().facets() for c, s in f.not_applicable_to.items()}
    assert table == {(f, c): SENTENCE for f in FACTS for c in CLASSES}


def test_the_public_image_builds_and_the_table_displaces_forty_rows(image, empty_image):
    audit, snap = image
    assert audit.not_applicable_overrode == {f: 8 for f in FACTS}
    assert audit.class_signals_disagree == 0
    eight = [c for c in snap.candidates() if rule_class_of(snap, c) in CLASSES]
    assert Counter(rule_class_of(snap, c) for c in eight) == {"vectoriser": 6, "orderer": 2}
    _, before = empty_image
    assert {before.fact(c, f).state for c in eight for f in FACTS} == {"not_disclosed"}
    assert {snap.fact(c, f).state for c in eight for f in FACTS} == {"not_applicable"}


def test_tool_calling_removes_every_embedding_model_and_reranker(image):
    _, snap = image
    eight = _eight(snap)
    decision = _decide(snap, where=["feature.tool_calling = true"])
    assert not _kept(decision) & eight
    assert _conditions(decision, eight) == {"feature.tool_calling = true" + TOOLS_SUFFIX: 6,
                                            SELF_HOST: 2}
    assert all(row.not_applicable == ["feature.tool_calling"]
               for row in decision.eliminated.models
               if row.model in eight and row.condition != SELF_HOST)


def test_the_class_scoped_form_keeps_the_embedding_models(image):
    _, snap = image
    eight = _eight(snap)
    vectorisers = {c for c in eight if rule_class_of(snap, c) == "vectoriser"}
    condition = "any(model.class = vectoriser; feature.tool_calling = true)"
    decision = _decide(snap, where=[condition])
    assert len({row.model for row in decision.may_qualify} & vectorisers) == 4
    assert _conditions(decision, vectorisers) == {SELF_HOST: 2}
    assert _conditions(decision, eight - vectorisers) == {condition + TOOLS_SUFFIX: 2}


@pytest.mark.parametrize(("condition", "suffix"), [
    ("feature.tool_calling != false", TOOLS_SUFFIX),
    ("not(feature.tool_calling = true)", TOOLS_SUFFIX),
    ("model.max_output_tokens >= 1000 unknown(pass)", OUTPUT_SUFFIX),
])
def test_every_form_of_the_condition_eliminates_with_the_sentence(image, condition, suffix):
    _, snap = image
    eight = _eight(snap)
    decision = _decide(snap, where=["model.class = vectoriser", condition])
    assert _conditions(decision, eight)[condition + suffix] == 4
    assert not {row.model for row in decision.may_qualify} & eight


def test_an_objective_on_such_a_fact_removes_the_rows(image):
    _, snap = image
    eight = _eight(snap)
    decision = _decide(snap, optimize={"max": "model.max_output_tokens"})
    assert _conditions(decision, eight)["max model.max_output_tokens" + OUTPUT_SUFFIX] == 6
    scoped = _decide(snap, where=["model.class = vectoriser"],
                     optimize={"max": "model.max_output_tokens"})
    assert scoped.relax == [NO_APPLICABLE_OBJECTIVE]
    assert "data_not_collected" not in scoped.warnings


REACH_SPEC = {"access": "own_hardware",
              "where": ["model.class = vectoriser", "model.context_window >= 100000000"],
              "optimize": {"max": "model.max_output_tokens"}}


def test_the_reach_path_does_not_name_a_condition_that_admits_only_unrankable_rows(image):
    _, snap = image
    decision = _decide(snap, **REACH_SPEC)
    assert decision.status == "no_feasible"
    assert decision.relax == ["the objective applies to none of the remaining models"]


def test_with_an_empty_table_the_reach_path_is_unchanged(empty_image, tmp_path, monkeypatch):
    _, snap = empty_image
    registry = registry_with_not_applicable(tmp_path, {})
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    request = {"spec_version": 1, "explain": "full", "limit": 100} | REACH_SPEC
    decision = decide(parse_spec(request, facets=registry.facet), snap, facets=registry.facet)
    assert decision.status == "no_feasible"
    assert decision.relax == ["model.context_window >= 100000000"]


def test_the_reach_path_names_a_condition_whose_removal_admits_nothing(image, empty_image):
    floors = ["model.context_window >= 100000000", "model.context_window >= 200000000"]
    for _, snap in (image, empty_image):
        decision = _decide(snap, access="own_hardware", where=floors,
                           optimize={"max": "model.max_output_tokens"})
        assert decision.status == "no_feasible"
        assert decision.relax == floors[:1]


CAP = "model.context_window <= 130000"
FLOOR = "model.parameters_total >= 30000000000"
OUTPUT = {"max": "model.max_output_tokens"}


@pytest.mark.parametrize(("cap", "optimize"), [
    (CAP, OUTPUT),
    (CAP + " unknown(fail)", OUTPUT),
    (CAP, {"lexicographic": [OUTPUT, {"max": "model.context_window"}]}),
])
def test_the_reach_path_names_the_condition_when_dropping_another_admits_a_rankable_row(
        image, cap, optimize):
    # Dropping the floor admits only embedding models and rerankers; dropping the cap
    # admits text generators.
    decision, body = _bounded(image[1], access="own_hardware", where=[cap, FLOOR],
                              optimize=optimize)
    assert decision.status == "no_feasible"
    assert decision.relax == [FLOOR]
    assert [gate.condition for gate in decision.relax_single.gates] == [cap]
    assert body["next_move"]["kind"] == "ask_user"
    (option,) = body["next_move"]["options"]
    assert option.startswith(f"Drop {cap}: ")


def test_the_reach_path_names_the_condition_when_only_every_removal_together_admits_one(image):
    where = [CAP + " unknown(fail)", FLOOR, "model.parameters_total <= 20000000000"]
    decision, body = _bounded(image[1], access="own_hardware", where=where, optimize=OUTPUT)
    assert decision.status == "no_feasible"
    assert decision.relax == [FLOOR]
    assert not decision.may_qualify
    single = decision.relax_single
    assert (single.status, single.gates) == ("none", [])
    assert single.together_admits > 0
    assert body["next_move"]["kind"] == "ask_user"


def test_the_reach_path_names_the_condition_while_a_rankable_row_is_left_listed(image):
    _, snap = image
    # The first condition holds a class, so no relaxation drops it. It keeps the embedding
    # models, and the text generators whose fit on the hardware is not established.
    where = ["any(model.class = vectoriser; model.parameters_total >= 1000000000000)",
             "model.context_window >= 200000"]
    decision, body = _bounded(snap, access="own_hardware", where=where, optimize=OUTPUT)
    assert decision.status == "no_feasible"
    assert decision.relax == where[1:]
    listed = {row.model for row in decision.may_qualify}
    assert listed and not listed & _eight(snap)
    single = decision.relax_single
    assert (single.status, single.gates, single.together_admits) == ("none", [], 0)
    assert body["next_move"]["kind"] == "ask_user"


def test_the_vocabulary_leaves_them_out_of_of(image):
    facets = {r["id"]: r for r in build_vocabulary(image[1])["facets"]}
    assert {f: facets[f]["of"] for f in FACTS} == {f: 36 for f in FACTS}
    assert facets["model.context_window"]["of"] == 44


def test_no_shipped_template_ranks_on_a_single_fact():
    for t in load_catalogue(registry=default())["templates"]:
        spec = parse_spec(t["spec"], facets=default().facet)
        assert ranking_fact(spec.optimize) is None, (
            f"{t['id']}: word decision/vocabulary.py _unavailable_reason for "
            "NO_APPLICABLE_OBJECTIVE first")


def test_the_work_list_holds_none_of_the_forty_pairs(image):
    audit, snap = image
    eight = _eight(snap)
    built = Built(audit=audit, registry=default(), sources={}, premier=load_premier(PREMIER),
                  names={}, classified=frozenset())
    items = work_items(built, load_fill_loop_config(ROOT, default()))
    assert items
    assert [item for item in items if item.model in eight and item.facet in FACTS] == []


def test_an_offering_of_an_embedding_model_is_eliminated_with_the_sentence(tmp_path, monkeypatch):
    registry = registry_with_not_applicable(
        tmp_path, {f: {c: SENTENCE for c in CLASSES} for f in FACTS})
    index = loaded_inputs(not_applicable_inputs(), registry=registry)
    monkeypatch.setattr(registry_module, "default", lambda: registry)

    def embed_row(decision):
        (row,) = [row for row in decision.eliminated.models if row.model == "lab/embed"]
        assert row.offering is not None
        return row

    gated = _decide(index, where=["feature.tool_calling = true"])
    assert embed_row(gated).condition == "feature.tool_calling = true" + TOOLS_SUFFIX
    ranked = _decide(index, optimize={"max": "model.max_output_tokens"})
    assert embed_row(ranked).condition == "max model.max_output_tokens" + OUTPUT_SUFFIX


def test_the_verdict_has_three_exits(tmp_path):
    counts = ratchet.Counts({f: 8 for f in FACTS}, 0)
    limits = tmp_path / "limits.json"
    assert ratchet.verdict(counts, limits) == 0  # absent
    for text, exit_code in (
        ('{"max_overridden_rows": 40}', 0),
        ('{"max_overridden_rows": 39}', 1),
        ('"x"', 2),
        ("{}", 2),
        ('{"max_overridden_rows": -1}', 2),
        ("not json", 2),
    ):
        limits.write_text(text)
        assert ratchet.verdict(counts, limits) == exit_code, text


def test_the_public_image_counts_forty():
    counts = ratchet.count(ROOT, as_of=use_case_image_date(ROOT), private=False)
    assert counts == ratchet.Counts({f: 8 for f in FACTS}, 0)
    assert counts.overridden_rows == 40


def test_main_prints_one_line_and_exits_on_the_verdict(tmp_path, monkeypatch, capsys):
    seen = []

    def stub(data_dir, *, as_of, private):
        seen.append((data_dir, as_of, private))
        return ratchet.Counts({f: 8 for f in FACTS}, 0)

    monkeypatch.setattr(ratchet, "count", stub)
    limits = tmp_path / "limits.json"
    limits.write_text('{"max_overridden_rows": 39}')
    argv = ["--data-dir", str(tmp_path), "--date", "2026-12-10", "--limits", str(limits)]
    assert ratchet.main(argv) == 1
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1
    line = json.loads(out)
    assert line == {"overridden_rows": 40, "by_facet": {f: 8 for f in FACTS},
                    "class_signals_disagree": 0, "max_overridden_rows": 39}
    assert seen == [(tmp_path, date(2026, 12, 10), False)]


def test_a_refused_build_exits_2_and_names_no_model(tmp_path, monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise SnapshotBuildError("lab/x: feature.tool_calling holds a verified value")

    monkeypatch.setattr(ratchet, "count", refuse)
    assert ratchet.main(["--data-dir", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "build refused: SnapshotBuildError\n"
