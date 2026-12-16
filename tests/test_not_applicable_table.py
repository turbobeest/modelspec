"""The shipped not-applicable table (MODEL-640): its ten pairs, and what they do on the
repository's frozen public image."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import pytest
import yaml

from decision import registry as registry_module
from decision import retention
from decision.bounded import project
from decision.contract import ResponseOptions, parse_spec
from decision.engine import decide
from decision.excluded import excluded_sources
from decision.not_applicable import elimination_suffix, ranking_fact, rule_class_of
from decision.optimise import NO_APPLICABLE_OBJECTIVE, OBJECTIVE_GAP_PREFIX
from decision.registry import default
from decision.snapshot import (
    CompletenessError,
    Gap,
    SnapshotBuildError,
    audit_build,
    collect_repo,
    load_built_snapshot,
    load_premier,
)
from decision.templates import load_catalogue
from decision.vocabulary import build_vocabulary
from pipeline.build import use_case_image_date
from pipeline.load import FROZEN_DUPLICATE_PAGES, LoadError
from scripts import not_applicable_ratchet as ratchet
from scripts.fill_loop.build import Built
from scripts.fill_loop.config import load as load_fill_loop_config
from scripts.fill_loop.worklist import work_items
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
    assert not _kept(decision) & eight
    # Two embedding models leave on the implied self-host condition, and the class
    # condition removes the two rerankers.
    assert _conditions(decision, eight) == {condition + suffix: 4, SELF_HOST: 2,
                                            "model.class = vectoriser": 2}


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
    # MODEL-652 item 3: dropping the floor admits only embedding models and rerankers;
    # dropping the cap admits rankable text generators, so relax names the cap.
    decision, body = _bounded(image[1], access="own_hardware", where=[cap, FLOOR],
                              optimize=optimize)
    assert decision.status == "no_feasible"
    assert decision.relax == [cap]
    assert [gate.condition for gate in decision.relax_single.gates] == [cap]
    assert f"Relaxing {FLOOR} would admit a model" not in body["summary_for_user"]
    assert f"Removing only {cap} would let " in body["summary_for_user"]
    assert body["next_move"]["kind"] == "ask_user"
    (option,) = body["next_move"]["options"]
    assert option.startswith(f"Drop {cap}: ")


def test_embedding_only_next_move_advises_changing_objective(image):
    # MODEL-652 item 1: when no relaxable removal admits a rankable model, next_move
    # advises changing the objective rather than deciding by testing.
    from decision.next_move import ASK_USER_OBJECTIVE, CHANGE_OBJECTIVE

    for extra in ({}, {"access": "own_hardware"}):
        decision, body = _bounded(image[1], where=["model.class = vectoriser"],
                                  optimize=OUTPUT, **extra)
        assert decision.status == "no_feasible"
        assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
        assert decision.relax_single is None
        assert body["next_move"] == {
            "kind": "ask_user",
            "say": ASK_USER_OBJECTIVE,
            "options": [CHANGE_OBJECTIVE],
            "steps": [],
            "candidates": [],
            "candidates_total": 0,
        }
        assert body["summary_for_user"].endswith(ASK_USER_OBJECTIVE)


@pytest.mark.parametrize(("extra", "cap"), [
    ({"access": "own_hardware"}, CAP),
    ({}, "model.context_window <= 10000"),
])
@pytest.mark.parametrize("explain", ["full", "none"])
def test_kept_rows_relax_names_condition_that_admits_rankable_models(image, extra, cap, explain):
    # MODEL-652 item 2: hard conditions kept only embedding models, but dropping the
    # context cap admits rankable text generators. Summary states the objective does not
    # apply to the kept rows (never "exclude every model") and offers dropping the cap.
    decision, body = _bounded(image[1], where=[cap], optimize=OUTPUT, explain=explain, **extra)
    assert decision.status == "no_feasible"
    assert decision.relax == [cap]
    assert decision.relax_single is not None
    assert [gate.condition for gate in decision.relax_single.gates] == [cap]
    assert body["next_move"]["kind"] == "ask_user"
    (option,) = body["next_move"]["options"]
    assert option.startswith(f"Drop {cap}: ")
    assert "data_not_collected" not in decision.warnings
    summary = body["summary_for_user"]
    assert "exclude every model" not in summary
    assert ("The objective applies to none of the remaining models (model.max_output_tokens), "
            "so ModelSpec cannot order them.") in summary
    assert f"Removing only {cap} would let " in summary


def test_kept_rows_falls_back_to_objective_when_no_relaxable_removal_helps(image):
    # MODEL-652 item 2 fallback: with vectorisers requested, dropping the cap still
    # admits no rankable model, so relax falls back to NO_APPLICABLE_OBJECTIVE.
    from decision.next_move import ASK_USER_OBJECTIVE

    decision, body = _bounded(
        image[1], access="own_hardware", where=[CAP, "model.class = vectoriser"], optimize=OUTPUT)
    assert decision.status == "no_feasible"
    assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
    assert decision.relax_single is None
    assert body["next_move"]["kind"] == "ask_user"
    assert body["next_move"]["say"] == ASK_USER_OBJECTIVE


@pytest.mark.parametrize(("extra", "emptier"), [
    ({"capabilities": {"software_engineering": "required"}}, "software_engineering >= 0.1"),
    ({}, "model.class = text-generator"),
])
def test_class_or_domain_emptied_reach_path_names_relaxable_single_gate(image, extra, emptier):
    # MODEL-652 item 4: when a requested domain or class emptied the lineup on the reach
    # path, relax names the single relaxable removal that admits rankable models instead
    # of falling back to NO_APPLICABLE_OBJECTIVE.
    cap = CAP + " unknown(fail)"
    decision, body = _bounded(
        image[1], access="own_hardware", where=[cap, emptier], optimize=OUTPUT, **extra)
    assert decision.status == "no_feasible"
    assert decision.relax == [cap]
    assert decision.relax_single is not None
    assert [gate.condition for gate in decision.relax_single.gates] == [cap]
    assert body["next_move"]["kind"] == "ask_user"
    (option,) = body["next_move"]["options"]
    assert option.startswith(f"Drop {cap}: ")


def test_domain_emptied_reach_path_falls_back_when_no_relaxable_removal_helps(image):
    # MODEL-652 item 4 fallback: when a requested domain emptied the lineup and no
    # relaxable condition exists to admit a rankable model, fall back to NO_APPLICABLE_OBJECTIVE.
    from decision.next_move import ASK_USER_OBJECTIVE

    decision, body = _bounded(
        image[1],
        access="own_hardware",
        capabilities={"software_engineering": "required"},
        where=["model.class = vectoriser", "software_engineering >= 0.1"],
        optimize=OUTPUT,
    )
    assert decision.status == "no_feasible"
    assert decision.relax == [NO_APPLICABLE_OBJECTIVE]
    assert body["next_move"]["kind"] == "ask_user"
    assert body["next_move"]["say"] == ASK_USER_OBJECTIVE


def test_the_reach_path_names_the_condition_when_only_every_removal_together_admits_one(image):
    where = [CAP + " unknown(fail)", FLOOR, "model.parameters_total <= 20000000000"]
    decision, body = _bounded(image[1], access="own_hardware", where=where, optimize=OUTPUT)
    assert decision.status == "no_feasible"
    # Dropping FLOOR alone admits only unrankable models; only relaxing all three together
    # admits rankable models (MODEL-652).
    assert decision.relax == where
    assert not decision.may_qualify
    single = decision.relax_single
    assert (single.status, single.gates) == ("none", [])
    assert single.together_admits > 0
    assert body["next_move"]["kind"] == "ask_user"
    summary = body["summary_for_user"]
    assert f"Relaxing {FLOOR} would admit a model" not in summary
    assert "together would admit a model; that is an option, not an answer." in summary
    assert "No single requirement is the blocker" in summary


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


def _unmeasured_sentences(body):
    return [text for text in (*body["must_mention"], body["summary_for_user"])
            if "no leaderboard data" in text or "not measured" in text]


def test_a_fact_that_does_not_apply_is_not_called_missing_leaderboard_data(image):
    _, snap = image
    decision, body = _bounded(
        snap, where=["model.class = vectoriser"],
        optimize={"lexicographic": [{"max": "model.context_window"}, OUTPUT]})
    assert decision.results and {row.offering.model for row in decision.results} <= _eight(snap)
    reasons = [c.not_applicable_reason for row in decision.results for c in row.contributions
               if c.dimension == "model.max_output_tokens"]
    assert reasons and all(reasons)
    assert _unmeasured_sentences(body) == []
    # A text generator's estimated position is still said.
    control, told = _bounded(
        snap, where=["model.class = text-generator"],
        optimize={"lexicographic": [{"max": "software_engineering"}, OUTPUT]})
    top = control.results[0].offering.model
    assert not any(c.not_applicable_reason for row in control.results for c in row.contributions)
    assert [text for text in told["must_mention"]
            if text.startswith(f"{top}'s position on software_engineering is estimated from ")]
    assert _unmeasured_sentences(told) == []


SPLIT = {"weights": {"model.max_output_tokens": 0.5, "-offering.cost_per_task": 0.5}}
NO_SPEED = {"weights": {"model.max_output_tokens": 0.5, "offering.speed.throughput": 0.5}}


def test_the_gap_sentence_names_no_fact_that_applies_to_none_of_the_rows(image):
    _, snap = image
    decision, body = _bounded(snap, where=["model.class = vectoriser"], optimize=SPLIT)
    assert decision.status == "no_feasible"
    listed = decision.may_qualify
    assert listed and {row.model for row in listed} <= _eight(snap)
    assert {facet for row in listed for facet in row.unknown} == {"offering.cost_per_task"}
    assert decision.relax == [OBJECTIVE_GAP_PREFIX + "offering.cost_per_task"]
    say, summary = body["next_move"]["say"], body["summary_for_user"]
    assert say.startswith("Next step: ModelSpec lacks offering.cost_per_task values for every ")
    assert "complete values for the objective (offering.cost_per_task), so" in summary
    assert "model.max_output_tokens" not in say + summary
    claims = body["reading"]["do_not_claim"]
    assert any("offering.cost_per_task" in claim for claim in claims)
    assert not any("model.max_output_tokens" in claim for claim in claims)


@pytest.mark.parametrize("where", [["model.class = text-generator"], []])
def test_the_gap_sentence_names_a_fact_that_applies_to_a_row_as_before(image, where):
    _, snap = image
    decision, body = _bounded(snap, where=where, optimize=NO_SPEED)
    assert decision.status == "no_feasible"
    # With no class asked for, the embedding models are among the rows, and so are
    # text generators with no maximum recorded.
    assert bool({row.model for row in decision.may_qualify} & _eight(snap)) == (not where)
    assert decision.relax == [
        OBJECTIVE_GAP_PREFIX + "model.max_output_tokens, offering.speed.throughput"]
    assert body["next_move"]["say"].startswith(
        "Next step: ModelSpec lacks model.max_output_tokens and offering.speed.throughput "
        "values for every ")
    assert ("complete values for the objective (model.max_output_tokens, "
            "offering.speed.throughput), so") in body["summary_for_user"]


def test_the_same_objective_on_text_generators_is_answered_as_before(image):
    _, snap = image
    decision, body = _bounded(snap, where=["model.class = text-generator"], optimize=SPLIT)
    assert (decision.status, decision.relax) == ("partial", [])
    assert body["next_move"]["say"].startswith(
        "Next step: ModelSpec lacks model.max_output_tokens and offering.cost_per_task "
        "values for some candidates")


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


@pytest.mark.parametrize("error", [
    SnapshotBuildError("lab/x: feature.tool_calling holds a verified value"),
    CompletenessError([Gap("lab/x", "lab/x", "model.class", "unknown")]),
    LoadError("/data/models/lab/x.md: duplicate_yaml_key: line 3, column 1"),
    PermissionError(13, "Permission denied", "/data/models/lab/x.md"),
], ids=lambda error: type(error).__name__)
def test_a_refused_build_exits_2_and_names_no_model(tmp_path, monkeypatch, capsys, error):
    def refuse(*args, **kwargs):
        raise error

    assert "lab/x" in str(error)
    monkeypatch.setattr(ratchet, "count", refuse)
    assert ratchet.main(["--data-dir", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"build refused: {type(error).__name__}\n"
    assert "lab/x" not in captured.err


DAY = use_case_image_date(ROOT).isoformat()


@pytest.fixture
def two_cards(image, tmp_path):
    """A data directory cut from the public image: its two rerankers, the sources, the log
    rows that name them, and one of the pages the loader warns about by path."""
    _, snap = image
    data = tmp_path / "data"
    keep = sorted(c for c in _eight(snap) if rule_class_of(snap, c) == "orderer")
    for mid in keep:
        card = data / "models" / f"{mid}.md"
        card.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "models" / f"{mid}.md", card)
    for name in ("registry", "verification", "premier", "benchmarks"):
        (data / name).mkdir()
    shutil.copy(ROOT / "registry/sources.yaml", data / "registry/sources.yaml")
    with (ROOT / "verification/log.jsonl").open(encoding="utf-8") as log:
        rows = [line for line in log if any(f'"{mid}' in line for mid in keep)]
    (data / "verification/log.jsonl").write_text("".join(rows), encoding="utf-8")
    (data / "premier/slice-1.yaml").write_text(yaml.safe_dump({"models": keep}))
    page = sorted(FROZEN_DUPLICATE_PAGES)[0]
    shutil.copy(ROOT / "benchmarks" / page, data / "benchmarks" / page)
    return data


def test_the_script_prints_the_count_and_nothing_of_the_build_log(two_cards):
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts/not_applicable_ratchet.py"),
         "--data-dir", str(two_cards), "--date", DAY],
        capture_output=True, text=True, check=False)
    assert done.returncode == 0
    assert json.loads(done.stdout)["by_facet"] == {f: 2 for f in sorted(FACTS)}
    # The loader warns about the page by its path, and about a card by its model id.
    assert done.stderr == ""


def test_a_card_that_repeats_a_key_is_a_refused_build(two_cards, capsys):
    card = two_cards / "models/lab/repeats.md"
    card.parent.mkdir()
    card.write_text("---\nmodel_id: lab/repeats\nmodel_id: lab/repeats\n---\n")
    assert ratchet.main(["--data-dir", str(two_cards), "--date", DAY]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "build refused: LoadError\n"


def test_the_count_reads_the_data_directory_whatever_the_environment_names(
        two_cards, tmp_path, monkeypatch, capsys):
    def register(root, host):
        (root / "registry").mkdir(exist_ok=True)
        (root / "registry/source-terms.json").write_text(json.dumps({host: "forbids"}))

    other = tmp_path / "other"
    other.mkdir()
    register(two_cards, "own.example")
    register(other, "other.example")
    build, read = ratchet.count, []

    def count(data_dir, *, as_of, private):
        read.append(retention.forbidding_hosts())
        return build(data_dir, as_of=as_of, private=private)

    monkeypatch.setattr(ratchet, "count", count)
    lines = []
    for named in (None, two_cards, other):
        if named is None:
            monkeypatch.delenv(retention.DATA_DIR_ENV, raising=False)
        else:
            monkeypatch.setenv(retention.DATA_DIR_ENV, str(named))
        assert ratchet.main(["--data-dir", str(two_cards), "--date", DAY]) == 0
        assert os.environ.get(retention.DATA_DIR_ENV) == (None if named is None else str(named))
        lines.append(capsys.readouterr().out)
    assert read == [("own.example",)] * 3
    assert len(set(lines)) == 1
    assert json.loads(lines[0])["overridden_rows"] == 10


def test_an_unusable_limits_file_is_said_on_stderr_and_read_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ratchet, "count",
                        lambda *args, **kwargs: ratchet.Counts({f: 8 for f in FACTS}, 0))
    maximum, read = ratchet._maximum, []
    monkeypatch.setattr(ratchet, "_maximum", lambda path: read.append(path) or maximum(path))
    limits = tmp_path / "held" / "limits.json"
    limits.parent.mkdir()
    limits.write_text("not json")
    assert ratchet.main(["--data-dir", str(tmp_path), "--limits", str(limits)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["max_overridden_rows"] is None
    assert captured.err == "limits file unusable: limits.json\n"
    assert read == [limits]


def test_the_count_script_resolves_a_relative_data_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = os.environ.get(retention.DATA_DIR_ENV)
    seen = []

    def record(data_dir, *, as_of, private):
        seen.append((data_dir, os.environ.get(retention.DATA_DIR_ENV)))
        return ratchet.Counts({}, 0)

    monkeypatch.setattr(ratchet, "count", record)
    assert ratchet.main(["--data-dir", "."]) == 0
    assert seen == [(tmp_path.resolve(), str(tmp_path.resolve()))]
    assert seen[0][0].is_absolute()
    assert os.environ.get(retention.DATA_DIR_ENV) == before


def test_a_limits_file_nested_too_deeply_is_unusable(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ratchet, "count",
                        lambda *args, **kwargs: ratchet.Counts({f: 8 for f in FACTS}, 0))
    limits = tmp_path / "limits.json"
    limits.write_text("[" * 200_000 + "]" * 200_000)
    assert ratchet.main(["--data-dir", str(tmp_path), "--limits", str(limits)]) == 2
    err = capsys.readouterr().err
    assert "limits file unusable: limits.json" in err
    assert "Traceback" not in err
    assert ratchet.verdict(ratchet.Counts({f: 8 for f in FACTS}, 0), limits) == 2


@pytest.mark.parametrize("kind", ["self-link", "absent"])
def test_a_data_directory_that_cannot_be_resolved_is_a_refused_build(
        tmp_path, monkeypatch, capsys, kind):
    def never(*args, **kwargs):
        pytest.fail("the build ran")

    monkeypatch.setattr(ratchet, "count", never)
    bad = tmp_path / ("loop" if kind == "self-link" else "absent")
    if kind == "self-link":
        os.symlink(bad, bad)
    before = os.environ.get(retention.DATA_DIR_ENV)
    assert ratchet.main(["--data-dir", str(bad)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert captured.err.startswith("build refused: ")
    assert "Traceback" not in captured.err
    assert str(tmp_path) not in captured.err
    assert os.environ.get(retention.DATA_DIR_ENV) == before


@pytest.mark.parametrize("case", ["self-link", "dangling-link", "under-self-link", "nothing"])
def test_a_limits_path_that_cannot_be_looked_at_is_unusable_not_absent(
        tmp_path, monkeypatch, capsys, case):
    if case == "self-link":
        path = tmp_path / "limits.json"
        os.symlink(path, path)
    elif case == "dangling-link":
        path = tmp_path / "limits.json"
        os.symlink(tmp_path / "missing.json", path)
    elif case == "under-self-link":
        loop = tmp_path / "loop"
        os.symlink(loop, loop)
        path = loop / "limits.json"
    else:
        path = tmp_path / "limits.json"
    counts = ratchet.Counts({f: 8 for f in FACTS}, 0)
    if case == "nothing":
        assert ratchet._maximum(path) is None
        return
    with pytest.raises(ValueError):
        ratchet._maximum(path)
    assert ratchet.verdict(counts, path) == 2
    if case == "self-link":
        monkeypatch.setattr(ratchet, "count", lambda *args, **kwargs: counts)
        assert ratchet.main(["--data-dir", str(tmp_path), "--limits", str(path)]) == 2
        assert "limits file unusable: " in capsys.readouterr().err


@pytest.mark.parametrize("case", ["leads-nowhere", "leads-to-a-directory", "plain-missing"])
def test_a_limits_path_under_a_link_that_leads_nowhere_is_unusable(tmp_path, case):
    counts = ratchet.Counts({f: 8 for f in FACTS}, 0)
    if case == "plain-missing":
        path = tmp_path / "no-such-dir" / "limits.json"
    else:
        target = tmp_path / "target"
        if case == "leads-to-a-directory":
            target.mkdir()
        os.symlink(target, tmp_path / "parent")
        path = tmp_path / "parent" / "limits.json"
    if case == "leads-nowhere":
        with pytest.raises(ValueError):
            ratchet._maximum(path)
        assert ratchet.verdict(counts, path) == 2
    else:
        assert ratchet._maximum(path) is None
