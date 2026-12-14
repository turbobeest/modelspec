"""What class of model a problem needs — the pure taxonomy (MODEL-100).

Keyed on `ModelType`'s string values so it imports nothing outside the standard
library and can be used from `schema`, `decision`, `api`, and the Worker bundle
without pulling in `schema.card` or `api.ranking.engine`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── the vocabularies, published ─────────────────────────────────────────────

CONSUMES: tuple[str, ...] = (
    "text", "image", "audio", "video", "page_image", "structured_state",
    "numeric_series", "model_output", "item_list", "observations",
)

EMITS: tuple[str, ...] = (
    "open_text", "media", "transcript", "vector", "ordering", "label",
    "choice", "preference_score", "action", "series", "world_state",
    "annotation",
)

DECIDES: tuple[str, ...] = (
    "nothing", "what_order", "which_of_a_fixed_set",
    "which_of_a_caller_defined_set", "how_good", "what_to_do_next",
)

REFUSAL_CODES: tuple[str, ...] = (
    "empty_request", "no_term_matched", "unknown_facet_value",
)

EXCLUDED_REASONS: tuple[str, ...] = (
    "emits_wrong_kind", "consumes_unsupported", "decision_shape_mismatch",
    "not_described",
    "not_a_class",
)


@dataclass(frozen=True)
class Adaptation:
    """One published way an input or an output can be made to fit."""

    from_: str
    to: str
    how: str

    def to_json(self) -> dict[str, str]:
        return {"from": self.from_, "to": self.to, "how": self.how}


CONSUMES_ADAPTATIONS: tuple[Adaptation, ...] = (
    Adaptation(
        "structured_state", "text",
        "serialised as JSON — MODEL-99 handed the LLM arms the decision "
        "model's own state and questions verbatim",
    ),
)

EMITS_ADAPTATIONS: tuple[Adaptation, ...] = (
    Adaptation(
        "open_text", "choice",
        "parsed out of generated text; a malformed, truncated or refused "
        "answer is a wrong answer, not a missing one",
    ),
)


@dataclass(frozen=True)
class ModelClass:
    """One class: its facets, the `ModelType` values that derive to it, and why."""

    id: str
    consumes: tuple[str, ...]
    emits: str
    decides: str
    abstains: bool
    because: str
    terms: tuple[str, ...]
    model_types: tuple[str, ...]
    domains: dict[str, str] = field(default_factory=dict)


CLASSES: tuple[ModelClass, ...] = (
    ModelClass(
        id="actor",
        consumes=("text", "image", "observations"),
        emits="action", decides="what_to_do_next", abstains=False,
        because=(
            "it acts. Everything else hands the caller material or a verdict "
            "and stops; this one changes the world, so the caller's code is an "
            "executor rather than a reader"
        ),
        terms=("agent", "agentic", "act", "action", "tool", "tools", "browse",
               "automate", "robot", "robotics", "control", "execute"),
        model_types=("agent-model", "robotics"),
    ),
    ModelClass(
        id="analyser",
        consumes=("text", "image", "video"),
        emits="annotation", decides="which_of_a_fixed_set", abstains=False,
        because=(
            "it labels the *parts* of its input — tokens, spans, regions, "
            "depth — rather than the whole of it, so the caller gets a "
            "structure over the input, not a verdict about it"
        ),
        terms=("detect", "detection", "segment", "segmentation", "bounding box",
               "depth", "named entity", "token classification", "annotate",
               "keypoint", "fill mask"),
        model_types=("vision-encoder", "text-encoder"),
    ),
    ModelClass(
        id="decider",
        consumes=("text", "structured_state"),
        emits="choice", decides="which_of_a_caller_defined_set", abstains=True,
        because=(
            "the answer set is defined by the caller at request time. That is "
            "the sentence `schema/enums.py` already writes for `decision-model`"
            " — a safety classifier has a fixed harm taxonomy, these labels do "
            "not — promoted from a docstring to the axis"
        ),
        terms=("decide", "decision", "classify", "classification", "choose",
               "route", "routing", "triage", "judge", "judgement", "judgment",
               "verdict", "determine", "attribute", "attribution", "calibrated",
               "probability", "abstain"),
        model_types=("decision-model", "router"),
    ),
    ModelClass(
        id="forecaster",
        consumes=("numeric_series",),
        emits="series", decides="nothing", abstains=False,
        because="no tokens go in and none come out; the unit is a number over time",
        terms=("forecast", "forecasting", "time series", "timeseries",
               "seasonality", "demand", "horizon"),
        model_types=("time-series",),
    ),
    ModelClass(
        id="labeller",
        consumes=("text", "image"),
        emits="label", decides="which_of_a_fixed_set", abstains=True,
        because=(
            "the taxonomy belongs to the model, not the caller. You get the "
            "categories it was trained on and no others, which is a different "
            "product from one that answers your questions"
        ),
        terms=("moderate", "moderation", "safety", "toxicity", "toxic",
               "harmful", "abuse", "spam", "guardrail", "classify",
               "classification", "flag"),
        model_types=("safety-classifier",),
    ),
    ModelClass(
        id="media-generator",
        consumes=("text", "image", "audio"),
        emits="media", decides="nothing", abstains=False,
        because="the artefact is pixels or samples, so nothing downstream parses it",
        terms=("image", "picture", "illustration", "render", "photo", "video",
               "speech", "voice", "music", "synthesise", "synthesize", "inpaint"),
        model_types=("image-generation", "image-editing", "video-generation",
                     "audio-tts", "audio-music"),
    ),
    ModelClass(
        id="orderer",
        consumes=("text", "item_list"),
        emits="ordering", decides="what_order", abstains=False,
        because=(
            "it is handed the candidates and returns a permutation of them. It "
            "invents nothing and chooses nothing; it only sorts"
        ),
        terms=("rerank", "reranking", "reorder", "relevance", "shortlist",
               "ordering", "sort"),
        model_types=("reranker",),
    ),
    ModelClass(
        id="scorer",
        consumes=("text", "model_output"),
        emits="preference_score", decides="how_good", abstains=False,
        because=(
            "its subject is another model's output, for training or selection. "
            "It answers 'how good is this answer', never 'what is the answer'"
        ),
        terms=("reward", "preference", "rlhf", "best of n", "rate the output",
               "score the output"),
        model_types=("reward-model",),
    ),
    ModelClass(
        id="simulator",
        consumes=("observations",),
        emits="world_state", decides="nothing", abstains=False,
        because="it predicts what happens next in an environment, not what to say about it",
        terms=("simulate", "simulation", "world model", "dynamics", "rollout",
               "environment"),
        model_types=("world-model",),
    ),
    ModelClass(
        id="text-generator",
        consumes=("text", "image", "audio"),
        emits="open_text", decides="nothing", abstains=False,
        because=(
            "it produces open-ended language and decides nothing: the caller "
            "reads it, or parses it and decides. This is the class every other "
            "catalogue already ranks, and the one MODEL-100 exists to stop "
            "assuming"
        ),
        terms=("write", "writing", "summarise", "summarize", "summary", "draft",
               "explain", "chat", "conversation", "prose", "essay", "reply",
               "translate", "rewrite", "compose", "reason", "code", "coding"),
        model_types=("llm-chat", "llm-reasoning", "llm-code", "llm-base", "vlm",
                     "medical", "legal", "financial", "audio-realtime"),
        domains={"medical": "medical", "legal": "legal", "financial": "financial"},
    ),
    ModelClass(
        id="transcriber",
        consumes=("audio", "page_image"),
        emits="transcript", decides="nothing", abstains=False,
        because=(
            "the output is a faithful rendering of the input in another form. "
            "A generator may add or reorganise; this one may not, and that is "
            "the whole difference to the caller"
        ),
        terms=("transcribe", "transcript", "transcription", "ocr", "dictation",
               "subtitle", "caption", "speech to text"),
        model_types=("audio-asr", "document-ocr"),
    ),
    ModelClass(
        id="vectoriser",
        consumes=("text", "image"),
        emits="vector", decides="nothing", abstains=False,
        because=(
            "the output is a reusable representation the caller stores and "
            "compares, not an answer about any one input"
        ),
        terms=("embed", "embedding", "embeddings", "vector", "similarity",
               "semantic search", "nearest neighbour", "nearest neighbor",
               "retrieval", "index"),
        model_types=("embedding-text", "embedding-multimodal", "embedding-code"),
    ),
)

NON_CLASSES: dict[str, tuple[str, ...]] = {
    "derived": ("adapter", "quantized-variant", "distilled", "merged"),
    "unclassified": ("miscellaneous",),
}

NON_CLASS_RESOLUTION: dict[str, str] = {
    "derived": (
        "this value records a lineage relation, not a capability. Follow "
        "`lineage.base_model` on the card and take that model's class."
    ),
    "unclassified": (
        "`miscellaneous` is the catalogue's own admission that no type "
        "describes the model honestly. There is nothing to derive from it."
    ),
}


def _build_class_by_pair() -> dict[tuple[str, str], str]:
    """`(emits, decides) -> class id`, and prove it is a function."""
    table: dict[tuple[str, str], str] = {}
    for model_class in CLASSES:
        key = (model_class.emits, model_class.decides)
        if key in table:
            raise ValueError(
                f"{model_class.id} and {table[key]} share the pair {key}: the "
                "class derivation would stop being a function"
            )
        table[key] = model_class.id
    return table


CLASS_BY_PAIR: dict[tuple[str, str], str] = _build_class_by_pair()

CLASS_BY_ID: dict[str, ModelClass] = {c.id: c for c in CLASSES}


def _build_placement() -> dict[str, str]:
    placed: dict[str, str] = {}
    for model_class in CLASSES:
        for value in model_class.model_types:
            placed[value] = model_class.id
    for non_class, values in NON_CLASSES.items():
        for value in values:
            placed[value] = non_class
    return placed


MODEL_TYPE_PLACEMENT: dict[str, str] = _build_placement()


def class_for_model_type(value: str | None) -> str | None:
    """The class id for a `model_type`, or None when it names no class."""
    placed = MODEL_TYPE_PLACEMENT.get(value or "")
    return placed if placed in CLASS_BY_ID else None


def non_class_for_model_type(value: str | None) -> str | None:
    """`derived`, `unclassified`, or None when the value does name a class."""
    placed = MODEL_TYPE_PLACEMENT.get(value or "")
    return placed if placed in NON_CLASSES else None


@dataclass(frozen=True)
class DistinguishingQuestion:
    between: tuple[str, str]
    ask: str

    def to_json(self) -> dict[str, Any]:
        return {"between": list(self.between), "ask": self.ask}


DISTINGUISHING_QUESTIONS: tuple[DistinguishingQuestion, ...] = (
    DistinguishingQuestion(
        ("choice", "open_text"),
        "Does your code branch on the answer, or does a person read it? A "
        "value your code switches on wants a decider; prose a person reads "
        "wants a text-generator. If you would parse the prose into a value, "
        "you want a decider and are considering paying an LLM to be one.",
    ),
    DistinguishingQuestion(
        ("choice", "label"),
        "Is the set of answers fixed by the model, or defined by you per "
        "request? A fixed taxonomy — harm categories, sentiment — is a "
        "labeller. Your own options, changing per call, need a decider.",
    ),
    DistinguishingQuestion(
        ("ordering", "vector"),
        "Do you need a reusable representation you store and compare later, "
        "or one ordering of items you already hold? Storing it is a "
        "vectoriser; ordering it now is an orderer. Retrieval usually wants "
        "both, in that order.",
    ),
    DistinguishingQuestion(
        ("action", "open_text"),
        "Does the model hand your code text to act on, or take the action "
        "itself? If your code owns the loop you want a text-generator and a "
        "harness, not an actor.",
    ),
    DistinguishingQuestion(
        ("open_text", "transcript"),
        "Must the output be a faithful rendering of the input, or may it add, "
        "omit and reorganise? A transcriber may not; a generator may, and "
        "will.",
    ),
    DistinguishingQuestion(
        ("annotation", "label"),
        "Do you need one answer about the whole input, or a structure over "
        "its parts? Whole-input is a labeller; spans, boxes and masks are an "
        "analyser.",
    ),
)

QUESTION_BY_PAIR: dict[frozenset[str], DistinguishingQuestion] = {
    frozenset(q.between): q for q in DISTINGUISHING_QUESTIONS
}

COMPOSITION_RULE = (
    "When a candidate class has an 'I cannot tell' output state (`abstains`) "
    "and another candidate decides the same shape from the same inputs, the "
    "pair is named as a sequence — the abstaining class first, the other on "
    "its abstentions. This is not an ordering: neither class is better, and "
    "no number is attached to either."
)

COMPOSITION_EVIDENCE = "one measured task"
COMPOSITION_SEE = (
    "https://github.com/turbobeest/modelspec/blob/main/"
    "docs/research/cost-to-correct-attribution.md"
)

CANNOT: tuple[str, ...] = (
    "paraphrase: a task described in other words than the published terms is refused",
    "negation: 'it must not write anything' matches the writing terms",
    "any language other than English",
    "constraints of volume, latency or budget, which are not in the words",
    "choosing a model — that is ranking, and it runs within one class",
)


def vocabulary() -> dict[str, list[str]]:
    """The three facet vocabularies, published with every answer."""
    return {"consumes": list(CONSUMES), "emits": list(EMITS), "decides": list(DECIDES)}
