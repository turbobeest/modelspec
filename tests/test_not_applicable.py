"""Which class's rules apply to a model: two signals that must agree (MODEL-638)."""

from __future__ import annotations

from decision.not_applicable import rule_class, signals_disagree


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
