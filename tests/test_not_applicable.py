"""Which class's rules apply to a model (MODEL-638), and the words that report it (MODEL-639)."""

from __future__ import annotations

from datetime import date

import pytest

from decision import registry as registry_module
from decision.filter import strip_unverified_condition
from decision.not_applicable import (
    comparison_text,
    elimination_suffix,
    preference_text,
    reason_for,
    rule_class,
    signals_disagree,
)
from decision.snapshot import SnapshotInputs, build_snapshot, load_snapshot_bytes
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    fact,
    model,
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


def test_no_reason_when_the_registry_names_no_pair_for_the_class(na_index):
    _, index = na_index
    assert reason_for(index, EMBED, TOOLS) is None
