"""What class of model a problem needs — the taxonomy (MODEL-100).

The pure taxonomy tables and derivations live in ``schema.classes`` so lower
layers (``decision/``) never import ``api``. This module re-exports them and
adds the two ranking-profile-aware helpers (``rank_profiles_for`` and
``class_fit_policy``) that read ``api.ranking.engine``.
"""

from __future__ import annotations

from typing import Any

from api.ranking.engine import USE_CASE_PROFILES, neutrality_commitment
from schema.classes import (
    CANNOT,
    CLASS_BY_ID,
    CLASS_BY_PAIR,
    CLASSES,
    COMPOSITION_EVIDENCE,
    COMPOSITION_RULE,
    COMPOSITION_SEE,
    CONSUMES,
    CONSUMES_ADAPTATIONS,
    DECIDES,
    DISTINGUISHING_QUESTIONS,
    EMITS,
    EMITS_ADAPTATIONS,
    EXCLUDED_REASONS,
    MODEL_TYPE_PLACEMENT,
    NON_CLASS_RESOLUTION,
    NON_CLASSES,
    QUESTION_BY_PAIR,
    REFUSAL_CODES,
    Adaptation,
    DistinguishingQuestion,
    ModelClass,
    _build_class_by_pair,
    _build_placement,
    class_for_model_type,
    non_class_for_model_type,
    vocabulary,
)


def rank_profiles_for(class_id: str) -> list[str]:
    """Ranking profiles that cover a class, **derived** from `preferred_types`.

    Not a hand list, so it cannot drift from the profiles. For `decider` it is
    empty today, which is the true and useful statement that ranking stops at
    that class boundary.
    """
    model_class = CLASS_BY_ID.get(class_id)
    if model_class is None:
        return []
    wanted = set(model_class.model_types)
    return sorted(
        key for key, profile in USE_CASE_PROFILES.items()
        if wanted & set(profile.get("preferred_types") or ())
    )


def class_fit_policy() -> dict[str, Any]:
    """The decision rule, as data a sceptic can read and re-run.

    `ranking_policy()` publishes the floors and `neutrality_commitment()`
    publishes the honest-broker promise, both keyless and both beside the
    answer they shaped. This ships the same way, and carries the commitment by
    calling it rather than copying its strings.
    """
    return {
        "version": "class-fit-v1",
        "basis": "model_type",
        "axis": ["consumes", "emits", "decides"],
        "derivation": "class = CLASS_BY_PAIR[(emits, decides)]",
        "orders_classes": False,
        "cross_class_scores": "never",
        "task_matching": (
            "exact token match over the published terms; no model call, so the "
            "same request always returns the same answer"
        ),
        "request_text": (
            "matched and discarded. Only the matched terms are echoed; the "
            "text is never stored, logged or forwarded"
        ),
        "cannot": list(CANNOT),
        "refuses_when": [
            {"code": "empty_request",
             "meaning": "no task description and no facet was given"},
            {"code": "no_term_matched",
             "meaning": "a task description was given and no published term occurs in it"},
            {"code": "unknown_facet_value",
             "meaning": "a facet value outside the published vocabulary"},
        ],
        "fit_statuses": ["resolved", "partial", "unavailable", "refused"],
        "excluded_reasons": list(EXCLUDED_REASONS),
        "adaptations": {
            "consumes": [a.to_json() for a in CONSUMES_ADAPTATIONS],
            "emits": [a.to_json() for a in EMITS_ADAPTATIONS],
        },
        "strict_facet": (
            "decides — it admits no adaptation, because adapting it means the "
            "caller writes the decision logic themselves, which is a different "
            "architecture rather than a different model"
        ),
        "composition_rule": COMPOSITION_RULE,
        "non_classes": {key: NON_CLASS_RESOLUTION[key] for key in NON_CLASSES},
        "neutrality": neutrality_commitment(),
    }


__all__ = [
    "CANNOT",
    "CLASS_BY_ID",
    "CLASS_BY_PAIR",
    "CLASSES",
    "COMPOSITION_EVIDENCE",
    "COMPOSITION_RULE",
    "COMPOSITION_SEE",
    "CONSUMES",
    "CONSUMES_ADAPTATIONS",
    "DECIDES",
    "DISTINGUISHING_QUESTIONS",
    "EMITS",
    "EMITS_ADAPTATIONS",
    "EXCLUDED_REASONS",
    "MODEL_TYPE_PLACEMENT",
    "NON_CLASS_RESOLUTION",
    "NON_CLASSES",
    "QUESTION_BY_PAIR",
    "REFUSAL_CODES",
    "Adaptation",
    "DistinguishingQuestion",
    "ModelClass",
    "_build_class_by_pair",
    "_build_placement",
    "class_fit_policy",
    "class_for_model_type",
    "non_class_for_model_type",
    "rank_profiles_for",
    "vocabulary",
]
