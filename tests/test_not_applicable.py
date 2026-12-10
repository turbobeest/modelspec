"""Which class's rules apply to a model (MODEL-638), and the words that report it (MODEL-639)."""

from __future__ import annotations

from datetime import date

import pytest

from decision import registry as registry_module
from decision.filter import strip_unverified_condition
from decision.not_applicable import (
    NO_REASON_RECORDED,
    comparison_heading,
    comparison_text,
    elimination_suffix,
    objective_cannot_rank,
    preference_text,
    reason_for,
    rule_class,
    rule_class_of,
    signals_disagree,
    why_not_objective_text,
    why_not_text,
)
from decision.snapshot import FactValue, SnapshotInputs, build_snapshot, load_snapshot_bytes
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    fact,
    loaded_inputs,
    model,
    not_applicable_inputs,
    not_applicable_registry,
    offering,
    registry_with_not_applicable,
)


def test_the_class_needs_both_signals():
    assert rule_class("known", "vectoriser", "embedding-text") == "vectoriser"
    assert rule_class("known", "vectoriser", "llm-chat") is None
    assert rule_class("not_disclosed", None, "embedding-text") is None
    assert rule_class("known", "vectoriser", None) is None


def test_a_class_fact_that_names_no_class_gives_no_class():
    assert rule_class("known", "no-such-class", "embedding-text") is None
    assert rule_class("known", ["vectoriser"], "embedding-text") is None
    assert rule_class("unknown", "vectoriser", "embedding-text") is None


def test_disagreement_is_two_classes_that_differ():
    assert signals_disagree("known", "vectoriser", "llm-chat")
    assert not signals_disagree("not_disclosed", None, "embedding-text")
    assert not signals_disagree("known", "vectoriser", "embedding-text")
    assert not signals_disagree("known", "vectoriser", None)
    assert not signals_disagree("known", "vectoriser", "no-such-type")


# ── the words (MODEL-639) ─────────────────────────────────────────────────────

LABEL = "Tool calling"
SENTENCE = "this kind of model returns vectors or scores, not generated text"
TOOLS = "feature.tool_calling"
EMBED = "lab/embed"
EMBED_OFFERING = f"sambanova/{EMBED}/global/standard"


def test_the_three_texts_are_exact():
    assert elimination_suffix(LABEL, SENTENCE) == (
        "; Tool calling does not apply to this model: "
        "this kind of model returns vectors or scores, not generated text.")
    assert preference_text(LABEL) == (
        "Tool calling does not apply to this model, so it earned no credit for that preference.")
    assert comparison_text(SENTENCE) == (
        "Not applicable: this kind of model returns vectors or scores, not generated text.")
    assert comparison_heading("lab/embed") == "Facts that do not apply to lab/embed"


def test_stripping_returns_the_bare_condition():
    bare = "feature.tool_calling = true"
    unverified = ": eliminated: Lab jurisdiction not verified; unknown(list)"
    suffix = elimination_suffix(LABEL, SENTENCE)
    assert strip_unverified_condition(bare + suffix) == bare
    assert strip_unverified_condition(f"all({bare}; model.context_window >= 8000){suffix}") == (
        f"all({bare}; model.context_window >= 8000)")
    assert strip_unverified_condition(bare + unverified + suffix) == bare
    assert strip_unverified_condition(bare + suffix + unverified) == bare
    assert strip_unverified_condition(bare + unverified) == bare
    assert strip_unverified_condition(bare) == bare


@pytest.fixture(scope="module")
def na_index(tmp_path_factory):
    """A built snapshot in which tool calling does not apply to the vectoriser ``EMBED``."""
    registry = registry_with_not_applicable(tmp_path_factory.mktemp("na"),
                                            {TOOLS: {"vectoriser": SENTENCE}})
    built = build_snapshot(SnapshotInputs(
        models=[model("lab/alpha", facts=[*model("lab/alpha")["facts"],
                                          fact("model", "lab/alpha", TOOLS, True)]),
                embedding_model(EMBED)],
        offerings=[offering("lab/alpha"), offering(EMBED)], subscriptions=[], evidence=[],
        sources=SOURCES, benchmark_domains={},
    ), registry=registry, as_of=date(2026, 9, 24))
    return registry, load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})


@pytest.fixture
def fixture_registry(na_index, monkeypatch):
    registry, index = na_index
    monkeypatch.setattr(registry_module, "default", lambda: registry)
    return index


@pytest.mark.parametrize("cid", [EMBED, EMBED_OFFERING])
def test_the_reason_is_the_registry_sentence_for_a_model_and_its_offering(fixture_registry, cid):
    assert reason_for(fixture_registry, cid, TOOLS) == SENTENCE


@pytest.mark.parametrize(("cid", "facet_id"), [
    (EMBED, "model.context_window"),
    ("lab/alpha", TOOLS),
    ("sambanova/lab/alpha/global/standard", TOOLS),
])
def test_no_reason_for_a_fact_that_is_not_in_the_state(fixture_registry, cid, facet_id):
    assert reason_for(fixture_registry, cid, facet_id) is None


@pytest.fixture
def registry_without_the_pair(na_index, tmp_path, monkeypatch):
    """The registry at decision time names a pair, but not tool calling for the vectoriser."""
    _, index = na_index
    other = registry_with_not_applicable(tmp_path, {TOOLS: {"transcriber": SENTENCE}})
    monkeypatch.setattr(registry_module, "default", lambda: other)
    return index


def test_the_fixed_sentence_when_the_registry_names_no_pair_for_the_class(
        registry_without_the_pair):
    assert reason_for(registry_without_the_pair, EMBED, TOOLS) == NO_REASON_RECORDED
    assert NO_REASON_RECORDED == "no reason is recorded for this kind of model"


class _ClasslessIndex:
    """A snapshot whose model holds the state while its ``model.class`` fact names no class."""

    def __init__(self, index, class_fact):
        self._index, self._class_fact = index, class_fact

    def fact(self, cid, facet_id):
        return self._class_fact if facet_id == "model.class" else self._index.fact(cid, facet_id)

    def model_of(self, cid):
        return self._index.model_of(cid)


@pytest.mark.parametrize("class_fact", [
    FactValue(state="unknown"),
    FactValue(state="known", value="no-such-class"),
])
def test_the_fixed_sentence_when_the_models_class_is_not_known(fixture_registry, class_fact):
    index = _ClasslessIndex(fixture_registry, class_fact)
    assert reason_for(index, EMBED, TOOLS) == NO_REASON_RECORDED
    assert reason_for(index, EMBED_OFFERING, TOOLS) == NO_REASON_RECORDED
    assert reason_for(index, EMBED, "model.context_window") is None


# ── advice (MODEL-639) ──────────────────────────────────────────────────────


def test_the_why_not_text_scopes_the_condition_only_with_a_class():
    condition = "feature.tool_calling = true"
    assert why_not_text(LABEL, EMBED, SENTENCE, "vectoriser", condition) == (
        "Tool calling does not apply to lab/embed: this kind of model returns vectors or "
        "scores, not generated text. Drop the condition, or scope it with "
        "any(model.class = vectoriser; feature.tool_calling = true).")
    assert why_not_text(LABEL, EMBED, SENTENCE, None, condition) == (
        "Tool calling does not apply to lab/embed: this kind of model returns vectors or "
        "scores, not generated text. Drop the condition.")


def test_the_why_not_text_for_an_objective_names_it_and_advises_no_research():
    text = why_not_objective_text("Maximum output tokens", EMBED, SENTENCE,
                                  "max model.max_output_tokens")
    assert text == (
        "Maximum output tokens does not apply to lab/embed: this kind of model returns vectors "
        "or scores, not generated text. The objective max model.max_output_tokens cannot rank it.")
    assert not any(word in text for word in ("verif", "unknown(", "wait", "research"))


def test_the_rule_class_is_the_one_the_build_used(fixture_registry):
    assert rule_class_of(fixture_registry, EMBED) == "vectoriser"
    assert rule_class_of(fixture_registry, EMBED_OFFERING) == "vectoriser"
    assert rule_class_of(fixture_registry, "lab/alpha") is None
    assert rule_class_of(_ClasslessIndex(fixture_registry, FactValue(state="unknown")),
                         EMBED) is None


@pytest.fixture(scope="module")
def lineup(tmp_path_factory):
    """Two text models and the embedding model, with and without the fixture rules."""
    registry = not_applicable_registry(tmp_path_factory.mktemp("lineup"))
    return (loaded_inputs(not_applicable_inputs(), registry=registry),
            loaded_inputs(not_applicable_inputs()))


@pytest.mark.parametrize(("objective", "removes"), [
    ({"max": "model.max_output_tokens"}, True),
    ({"min": "model.max_output_tokens"}, True),
    ({"lexicographic": [{"min": "model.max_output_tokens"}, {"max": "model.context_window"}]},
     True),
    ({"lexicographic": [{"max": "model.context_window"}, {"max": "model.max_output_tokens"}]},
     False),
    ({"max": "model.context_window"}, False),
    ({"weights": {"model.max_output_tokens": 0.5, "-offering.price.input": 0.5}}, False),
    ({"pareto": ["model.max_output_tokens", "-offering.price.input"]}, False),
], ids=["max", "min", "lexicographic-first", "lexicographic-later", "applies", "weights",
        "pareto"])
def test_the_rows_the_objective_cannot_rank_are_the_ones_the_optimiser_removes(
        lineup, objective, removes):
    from decision.contract import Objective
    from decision.optimise import optimise

    index, _ = lineup
    parsed = Objective.model_validate(objective)
    removed = {cid for cid, _ in optimise(index, index.candidates(), parsed).not_applicable}
    assert removed == ({EMBED, EMBED_OFFERING} if removes else set())
    assert objective_cannot_rank(index, parsed) == removed


def test_with_no_fact_in_the_state_no_row_is_read(lineup, monkeypatch):
    from decision.contract import Objective

    _, shipped = lineup

    def refuse(cid, facet_id):
        raise AssertionError("a row was read")

    monkeypatch.setattr(shipped, "fact", refuse)
    assert objective_cannot_rank(shipped, Objective(max="model.max_output_tokens")) == frozenset()


def test_a_condition_carries_the_suffix_only_when_its_fact_does_not_apply():
    from decision.not_applicable import has_elimination_suffix

    bare = "feature.tool_calling = true"
    assert has_elimination_suffix(bare + elimination_suffix(LABEL, SENTENCE))
    assert not has_elimination_suffix(bare)
    unverified = ": eliminated: Lab jurisdiction not verified; unknown(list)"
    assert not has_elimination_suffix(bare + unverified)
