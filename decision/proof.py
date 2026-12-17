"""MODEL-646: the code check of a cited reader's answer (docs/design/proof-of-a-value.md, 9.4).

A reader quotes words from the page. Code checks, in order, that the words are on the page as
the reader was shown it, in whole tokens; bound to their table header or heading; about the
fact; about the model; then the fact's rule reads the value, and code checks it is sane. The
first failure decides. The reader's own ``value`` never decides.

The quote proves the value by its own words. The text around it may only refuse: the model
test reads whole places (the row, the line, the nearest heading, the title), and the value is
read once more from the quote's whole line or cell, where another value or a unit refuses it.
So a trimmed quote cannot hide a sibling's name, a heading, the rest of a number or a unit.
D1 to D25 read more of the page the same way, only to refuse: the row's first
cell and the first cell of its header, the lines above and below, a caption, the cells beside
the value, the other rows of its table, the word before and after this model's name in a place
above, and every word of a heading or a short lead-in between the naming place and the quote.
Last, each other line of text and table row that may be quoted and may state the fact is
checked as an answer of its own, where it stands: one that is proved with another value
refuses the first, and so does a row beside which another row gives its model another value
(D25).

``check_answer`` is pure: it writes and logs nothing. It raises ``ValueError`` for a caller's
error (a fact with no proof block, a context or a page of the wrong shape) and never on a
reader's answer or the words of a page. No field of a ``Checked`` holds a span's words (9.8):
a span keeps its role, line number and length, and its ``sha256`` only when the page's host
lets us keep copies.

Nothing in ``decision/`` or ``pipeline/`` imports this module at module scope.
"""

from __future__ import annotations

import bisect
import dataclasses
import functools
import hashlib
import itertools
import math
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, NamedTuple

from pydantic import JsonValue

from decision import registry as _registry
from decision.page_lines import MAX_PAGE_CHARS, Line, PageLines, fold
from decision.registry import PROOF_TYPE_RULES, ProofSpec, Registry

MAX_QUOTE_CHARS = 300
MAX_SUPPORT = 2
#: G3: how many other lines and rows of a page are checked in full for one answer (D25).
MAX_OTHER_LINES = 400
#: G3: how many rows of their tables are read beside the rows checked that way (D21).
MAX_OTHER_ROWS = 2000
STATUSES = ("proved", "silent", "failed")
#: An attempt's outcome from its two readers' results (9.5), as ``outcome_of`` gives it.
OUTCOMES = ("filed", "conflict", "found_by_one", "silence", "not_found")
REASONS = ("no_proof", "cannot_tell", "sanity")
CHECKS = ("answer", "on_page", "bound", "about_fact", "about_model", "read", "range", "future",
          "relation")
#: Words that, right after a model's name, make it the name of another model (A11).
VARIANT_WORDS = ("mini", "pro", "max", "plus", "lite", "turbo", "nano", "micro", "small", "medium",
                 "large", "xl", "ultra", "flash", "fast", "instruct", "chat", "vision", "preview",
                 "embed", "embedding", "code", "coder", "thinking", "reasoning", "base", "air",
                 "distilled", "exp", "experimental", "beta", "alpha", "next", "edge")
#: Words that, within the three words before this model's name, set it against another (A11).
CONTRAST_WORDS = ("unlike", "than", "versus", "vs", "compared to", "compared with",
                  "in contrast to", "instead of", "successor to", "replaces")
#: Words near which a sibling's marker, in any case, names the sibling (A19, D6).
MODEL_NOUNS = ("version", "versions", "model", "models", "variant", "variants", "edition", "tier",
               "series", "one")
#: Words that point at another model without naming it; a place that holds one cannot tell (A19).
_A19_REFERENCES = ("successor", "predecessor", "replacement", "replaced by", "superseded",
                   "supersedes", "sibling", "siblings", "counterpart", "next generation",
                   "previous generation", "next version", "previous version", "earlier version",
                   "older version", "newer version", "larger model", "smaller model",
                   "bigger model", "other model", "other models", "another model")
#: D5: more of them. Like every reading from D1 on in step 4 they are asked only of an answer
#: that A11 to A23 pass (C2), so a line that nothing above makes this model's stays ``no_proof``.
_D5_REFERENCES = ("flagship", "big brother", "bigger brother", "little brother", "follow-up",
                  "follow up", "newer model", "older model")
REFERENCE_WORDS = _A19_REFERENCES + _D5_REFERENCES
#: D1: a header's first cell that holds one of these says the rows' first cells are subjects.
SUBJECT_WORDS = ("model", "models", "name", "variant", "version", "tier", "plan", "edition")
#: D2: capitalised words that begin no model's name before a number.
NOT_A_NAME = ("Step", "Table", "Figure", "Section", "Page", "Note", "Item", "Part", "Chapter",
              "Appendix", "Option", "Type", "Level", "Phase", "Line", "Row", "Column", "Day",
              "Week", "Top", "Over", "Under", "About", "Around", "Only", "Just", "Since", "Until",
              "Before", "After", "With", "From")
#: D7: nouns that a word before them makes another offer of the model, unless it is ``NEUTRAL``.
QUALIFIED_NOUNS = ("version", "versions", "variant", "variants", "edition", "editions", "tier",
                   "tiers", "plan", "plans")
NEUTRAL = ("the", "this", "that", "a", "an", "our", "its", "each", "every", "any", "all", "same",
           "current", "latest", "model", "base", "standard", "default")
#: D19: the words that may follow this model's name in a naming heading or title (``above.naming``)
#: and leave it this model's; ``NEUTRAL`` and the words of every fact's labels may too. No
#: preposition is here: "for teams", "on Cloud Nine", "with vision", "in preview" and "at Acme
#: Cloud" each narrow the name ("at a glance" passes as one, F3). Any other word joined on makes
#: it another model's name. A word is here only when no vendor would name a sibling, an edition or
#: a setup by it: "developer", "deep", "versions", "examples", "runs" and their like stay out on
#: purpose. Prose-sentence ``text`` lead lines (``above.lead``, ``above.far``) add only the
#: closed fail-closed allowlists ``_LEAD_PROSE_AFTER_NAME``, ``_LEAD_MODEL_NOUNS`` (after
#: "model"), and ``"for"`` with a clean task tail (``_prose_after_allowed``).
AFTER_NAME = ("overview", "model", "card", "specifications", "specification", "specs", "spec",
              "details", "features", "capabilities", "limits", "pricing", "api", "reference",
              "documentation", "docs", "summary", "information", "info", "family", "parameters",
              "properties", "release", "quickstart", "guide", "faq", "is", "has", "supports",
              "offers", "provides", "includes", "can", "does", "accepts", "uses", "was", "will",
              "comes", "handles", "returns", "lets", "also", "now", "and", "or",
              # F3: section words
              "technical", "tech", "key", "rate", "highlights", "usage", "benchmarks",
              "performance", "introduction", "description", "limitations", "basics", "launch",
              "announcement", "availability", "datasheet", "faqs", "notes", "facts", "profile",
              "prices", "costs", "billing", "quotas", "modalities", "safety", "evaluation",
              "results", "status", "support", "license", "terms", "general", "quick", "changelog",
              "updates",
              # F3: verbs
              "ships", "gives", "brings", "delivers", "excels", "understands", "reads", "balances",
              "sets", "gets", "powers", "answers", "became", "takes", "generates", "produces",
              "processes", "outputs", "scores", "achieves", "combines",
              # added under C2, each for a page that was proved before D19 (named in the tests)
              "turns")
#: D19: the capitalised words that may stand before it there; ``NEUTRAL`` may too, and so may a
#: sentence's ordinary word, which begins with a lower-case letter. "run", "deploy", "build",
#: "start" and "learn" stay out on purpose: each can head a setup's page.
BEFORE_NAME = ("the", "about", "introducing", "meet", "using", "with", "for", "of", "to", "in",
               "on", "our", "new", "what", "is", "why", "and", "from", "by", "use", "try", "get",
               "see", "announcing", "inside", "understanding", "exploring", "explore", "discover",
               "hello")
#: D22 (a): a header cell that is, whole, one of these heads a column that says which plan,
#: build or place of a model the row is about.
NARROWING_HEADERS = QUALIFIED_NOUNS + ("subscription", "access", "mode", "option", "provider",
                                       "platform", "host", "region", "deployment", "quantization")
#: D22 (a), added under C2: "Access" is a status header too (E2), and under it a cell that says
#: "yes" narrows nothing. "Access | Yes" beside a value was proved before D22 (named in the
#: tests). Under every other narrowing header only ``NEUTRAL`` words and marks pass.
ACCESS_FREE = ("yes",)


@dataclass(frozen=True)
class Answer:
    """A reader's answer: ``quote`` copied from one line or ``None``, at most two ``support``
    lines (the quote's table header, the nearest heading above it), and the reader's own
    ``value``, which is logged and compared and never decides."""
    quote: str | None
    support: tuple[str, ...]
    value: JsonValue


@dataclass(frozen=True)
class Span:
    role: str            # "quote" | "header" | "heading" | "label"
    line: int            # 1-based index of its line in page.lines (the title is not a line)
    length: int          # len(fold(text)) of the quote, or of the whole support line
    sha256: str | None   # of fold(text); None unless ctx.keeps_copies


@dataclass(frozen=True)
class Context:
    facet: str
    names: tuple[str, ...]           # the model's names: display name, last part of its id
    others: tuple[str, ...]          # other models' names that may stand near this one's
    lab_source: bool                 # the page's publisher is the model's lab
    related: Mapping[str, JsonValue]  # filed values of the model's related facts, by facet id
    today: date                      # the only clock
    keeps_copies: bool               # True only when the host lets us keep copies of its text
    #: The text of the heading line bound by the answer's support, for a rule to read (date@1
    #: takes a day's year from it). ``check_answer`` sets it, to that text or ``None``; a
    #: caller's value is ignored.
    heading: str | None = None
    #: True where a rule reads a line or a row that is not the quote's own, for a second value
    #: (D21, D25): G5 and the two forms of B18, 3 that are about the model are asked of the
    #: quote alone. ``check_answer`` sets it; a caller's value is ignored.
    other: bool = False


@dataclass(frozen=True)
class Checked:
    status: str              # one of STATUSES
    reason: str | None       # one of REASONS when failed
    check: str | None        # one of CHECKS when failed: the check that failed
    rule: str | None         # the fact's rule, once it has run (step 3 on)
    value: JsonValue         # code's reading; None unless proved
    spans: tuple[Span, ...]


@dataclass(frozen=True)
class Rule:
    """How a fact's value is proved from a quote. ``about(quote, header_cell, spec)`` says the
    quote's own words, or the bound header cell, are about the fact. ``read(line, text,
    header_cell, spec, ctx)`` returns ``("value", v)``, ``("cannot_tell", None)`` or
    ``("no_proof", None)``. It is called twice: on the quote's own words (under a bound header,
    those in the value's cell), then on the wider text (the whole value cell under a bound
    header; else the whole line, or the whole cells the quote touches), which may only refuse.
    ``header_cell`` is the bound header's cell over the value's column, or ``None``.
    ``refuses(text, spec)``, when the rule has one, says that this text, standing beside the
    value in its row, takes the plain reading away (A18). ``scale(text, spec)``, when the rule
    has one, is the narrower question for the places D10 added (E3): a note of scale only.
    ``read_other``, when given, is the fail-closed conflict reader for second-value scans."""
    about: Callable[[str, str | None, ProofSpec], bool]
    read: Callable[[Line, str, str | None, ProofSpec, Context], tuple[str, JsonValue]]
    refuses: Callable[[str, ProofSpec], bool] | None = None
    scale: Callable[[str, ProofSpec], bool] | None = None
    read_other: Callable[[Line, str, str | None, ProofSpec, Context],
                         tuple[str, JsonValue]] | None = None


# ── patterns a rule or a place reads, compiled once ─────────────────────────────────────

_WORDS = re.compile(r"[^\W_]+")  # a word: letters and digits
_WORD_RUN = re.compile(r"\w+")  # letters, digits and underscores
_SPACES = re.compile(r"\s+")
_GLANCE = re.compile(r"at a glance(?![\w-])")
_SPACE_WORD = re.compile(r"\s+\w")
_WORD_CHAR = re.compile(r"\w")
_DIGIT = re.compile(r"\d")  # any decimal digit
_A_DIGIT = re.compile(r"[0-9]")  # an ASCII digit
_DIGIT_THEN_MARK_END = re.compile(r"\d[.,]$")
_MARK_THEN_DIGIT = re.compile(r"[.,]\d")
_DIGIT_NEXT = re.compile(r"\s*[0-9]")
#: A name's parts are parted by these (``_segments``).
_JOINERS = re.compile(r"[-_.\s]+")
#: A word character and a joiner (``:``, ``@``, ``::``, ``#``, ``~``) before this model's name (D24).
_TAGGED = re.compile(r"[^\W_](?::[:@]?|[@#~])$")
_RUNS_RIGHT = re.compile(r"[\w-]|\.\w")
_JOINS_LEFT = re.compile(r"[\w./-]")
#: A11, D4, D24: what runs on after a match of this model's name (``_runs_on``).
_NEXT_WORD = re.compile(r"[-_.\s]+([^\W_]+)")
_JOINED_ON = re.compile(r"\+|/\w|(?:[:@#~]|::)[^\W_]")
_BRACKET_OPEN = re.compile(r"\s*[(\[{]\s*")
#: Variant or build modifiers that narrow a model name even when lower-case or after a separator.
_VARIANT_MODIFIERS = frozenset(VARIANT_WORDS) | frozenset({
    "quantized", "fine-tuned", "finetuned", "pruned", "gguf", "awq", "gptq", "fp8", "fp4",
    "int8", "int4", "realtime", "rerank", "reranker", "hosted", "custom", "dedicated", "batch",
    "enterprise", "provisioned", "long-context", "extended"})
#: Tier, plan, mode or build words that narrow a heading, title, caption, cell or note.
_NARROWING_WORDS = frozenset({
    "enterprise", "realtime", "quantized", "fine-tuned", "fine-tuning", "finetuned",
    "provisioned", "dedicated", "batch", "long-context", "extended", "paid", "free",
    "team", "teams"})
#: Closed fail-closed prose-lead allowlists (MODEL-707, C2): permitted ONLY on prose-sentence
#: ``text`` lead lines (``above.lead`` / ``above.far``) whose prefix, continuation, casing,
#: and sentence tail all pass the closed whole-sentence allowlist (``_prose_after_allowed``).
_PROSE_PREFIXES = frozenset({
    (),
    ("use",), ("try",), ("choose",), ("see",), ("about",), ("our",), ("the",),
    ("learn", "about"), ("read", "about"), ("read", "our"), ("see", "our"),
    ("see", "the"), ("use", "the"),
})
#: Closed documentation-link prefixes permitted ONLY before "<Model> model <doc_noun>"
#: (``after_bridge=True`` and ``word in _LEAD_MODEL_NOUNS``) in a prose lead sentence.
_PROSE_DOC_PREFIXES = frozenset({
    ("learn", "more", "in", "our"), ("learn", "more", "in", "the"),
    ("read", "more", "in", "our"), ("read", "more", "in", "the"),
    ("see", "more", "in", "our"), ("see", "more", "in", "the"),
})
_LEAD_PROSE_AFTER_NAME = frozenset({
    "are", "were", "have", "may", "should", "works", "remains", "makes", "enables",
    "helps", "adds", "improves", "extends", "targets", "performs"})
#: Documentation nouns that may follow "<Model> model" in a prose-sentence ``text`` lead line.
_LEAD_MODEL_NOUNS = frozenset({
    "guidance", "documentation", "overview", "reference", "card", "family"})
#: Closed task/developer vocabulary allowed after "for" in a prose-sentence ``text`` lead line.
_PROSE_FOR_WORDS = frozenset({
    "coding", "code", "generation", "reasoning", "agentic", "tasks", "task",
    "developers", "development", "general", "complex", "multi", "step",
    "analysis", "writing", "math", "workflows", "workflow", "building",
    "everyday", "fast", "high", "volume", "most", "your", "all", "work",
    "computer", "use", "professional",
    "and", "or", "the", "a", "an", "of", "to"})
#: Closed vocabulary allowed anywhere in a rescued prose tail before "for" (or with no "for").
_PROSE_TAIL_WORDS = _PROSE_FOR_WORDS | frozenset({
    "for", "well", "best", "our", "model", "models", "fastest", "latest", "new",
    "powerful", "capable", "efficient", "versatile", "built", "designed", "optimized"})
#: Model-referring nouns refused in rescued prose tails (hit sentences, sibling sentences,
#: and self-flagship sentences) across all allowlisted paths (``model <doc_noun>``,
#: ``model for``, ``model <verb>``, ``for``, ``_LEAD_PROSE_AFTER_NAME``, and self-flagship).
_PROSE_MODEL_TAIL_WORDS = frozenset({"model", "models"})
#: Coordinating conjunctions excluded from ``after`` on ``text`` lead lines
#: (``above.lead`` / ``above.far``) when proving a quote (``strict=True``) so
#: ``<Model> and ...`` / ``<Model> or ...`` cannot bypass the closed prose-lead
#: allowlist with an unvalidated multi-model tail, while ``strict=False``
#: second-value conflict checks still attribute those lines to this model.
_PROSE_EXCLUDED_AFTER = frozenset({"and", "or"})
#: Punctuation separator run after a model name on a prose ``text`` lead line.
_PROSE_SEP_AFTER_NAME = re.compile(r"\s*(?:[,;:\-|/&+×]\s*)+")
#: Closed appositive/relative clause openers allowed after a benign punctuation separator on a
#: strict prose ``text`` lead line (refuses comma lists, ``, &``, ``, nor``, ``, as well as``,
#: ``, along with``, ``: and``, ``|``, ``×``, etc.).
_PROSE_SEP_OPENERS = frozenset({
    "which", "that", "who", "whose", "our", "the", "a", "an", "its",
})
#: Words forbidden inside the adjective run of ``_COPULA_SELF_MODEL``.
_COPULA_ADJ_FORBIDDEN = (
    r"and|or|but|not|no|with|without|for|to|of|in|on|at|by|from|as|than|like|via|"
    r"through|into|over|under|between|among|alongside|against|except|unless|unlike|other|"
    r"another|different|separate|previous|prior|former|older|newer|earlier|later|next|"
    r"companion|paired|shared|a|an|the|our|its|their|this|that|these|those|my|your|model|models"
)
_COPULA_ADJ_WORD = rf"(?!(?:{_COPULA_ADJ_FORBIDDEN})\b)[a-z0-9]+(?:-[a-z0-9]+)*"
#: Self-predicating copula ``is <det> [<adj>[, / and] ...] model`` allowed to carry one singular
#: ``model`` in an unvalidated prose ``text`` lead sentence when ``strict=True`` (including
#: possessive determiners such as ``Acme's`` and comma/``and``-joined adjectives up to 4);
#: refuses determiners, prepositions, negation, and cross-model adjectives inside the run.
_COPULA_SELF_MODEL = re.compile(
    r"\s+(?:a|an|the|our|its|[a-z0-9]+(?:'s|’s))\s+"
    rf"(?:{_COPULA_ADJ_WORD}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s+){_COPULA_ADJ_WORD}){{0,3}}\s+)?"
    r"(model)(?![\w-])"
)
#: Channel, host, and location prepositions forbidden anywhere in a rescued prose tail.
_PROSE_FORBIDDEN_PREPS = frozenset({
    "on", "in", "at", "via", "through", "by", "from", "inside", "within",
    "across", "under", "with", "using"})
#: Audience, tier, stage, and surface words forbidden anywhere in a rescued prose tail.
_PROSE_NARROWING_WORDS = _NARROWING_WORDS | frozenset({
    "business", "education", "government", "pro", "plus", "subscribers", "subscriber",
    "users", "user", "customers", "customer", "clients", "client",
    "preview", "beta", "alpha", "exp", "experimental", "limited", "early",
    "internal", "private", "api", "web", "app", "mobile", "desktop", "cloud"})
#: Self-predicating "<Model> is a/our/the (new/latest) flagship [model]" patterns for prose
#: ``above.lead`` / ``above.far`` lines (MODEL-707, C2); anaphoric "our flagship" still refuses.
_SELF_FLAGSHIP_PREFIXES = frozenset({(), ("the",), ("our",)})
_SELF_FLAGSHIP_BEFORE = re.compile(
    r"^\s+is\s+(?:a|our|the)\s+(?:(?:new|latest)\s+)?flagship$")
_SELF_FLAGSHIP_AFTER_IS = re.compile(
    r"^\s+(?:a|our|the)\s+(?:(?:new|latest)\s+)?flagship(?:\s+model)?(?![\w-])")
_SELF_FLAGSHIP_MODEL = re.compile(r"^\s+model(?![\w-])")
#: Closed effort-parameter level sentence allowed beside this model's sentence in a
#: multi-sentence prose lead paragraph (MODEL-707, C2).
_EFFORT_SENTENCE = re.compile(
    r"^([a-z]+(?:[._-][a-z]+)*)\s+(?:supports|accepts)\s*:?\s+([a-z(),\s]+?)[.!?]?$")
_PROSE_EFFORT_PARAM_PARTS = frozenset({"reasoning", "thinking", "effort", "level", "levels",
                                       "mode"})
_PROSE_EFFORT_EXTRA = frozenset({"none", "default", "and", "or"})
#: Neutral or model words that may bridge a model name and a following qualifier word.
_MODEL_BRIDGE = frozenset({"model", "base", "standard", "default", "latest", "current"})
_SEP_AFTER_NAME = re.compile(r"\s*(?:[,-]|/|&)\s*")
#: B2: ``_`` or ``-`` between word characters (``_joined``).
_JOINING = re.compile(r"(?<=\w)[_-](?=\w)")


@functools.lru_cache(maxsize=256)
def _alone(word: str) -> re.Pattern[str]:
    """``word`` standing whole, in any case."""
    return re.compile(rf"(?<!\w){re.escape(word)}(?!\w)", re.I)


@functools.lru_cache(maxsize=4096)
def _whole(words: tuple[str, ...], edge: str = r"\w") -> re.Pattern[str]:
    """``words`` in order, apart by white space, with no ``edge`` character on either side."""
    return re.compile(rf"(?<!{edge})" + r"\s+".join(map(re.escape, words)) + rf"(?!{edge})")


@functools.lru_cache(maxsize=4096)
def _phrase(phrase: str, edge: str = r"\w") -> re.Pattern[str] | None:
    """``_whole`` of the words of ``phrase`` folded; ``None`` when it has none."""
    words = tuple(fold(phrase).split())
    return _whole(words, edge) if words else None


@functools.lru_cache(maxsize=1024)
def _label_re(label: str) -> re.Pattern[str]:
    """``label`` folded, standing whole as it is written (``has_label``)."""
    return re.compile(rf"(?<!\w){re.escape(fold(label))}(?!\w)")


# ── where a quote stands ────────────────────────────────────────────────────────────────


def _cell_bounds(line: Line) -> list[tuple[int, int]] | None:
    """Each cell's ``[start, end)`` in ``fold(line.text)``; ``None`` when they cannot be placed
    (no cells, or an empty cell that folding squashes away)."""
    cells = [fold(cell) for cell in line.cells]
    if not cells or " | ".join(cells) != fold(line.text):
        return None
    bounds, at = [], 0
    for cell in cells:
        bounds.append((at, at + len(cell)))
        at += len(cell) + len(" | ")
    return bounds


def _cuts_a_token(text: str, start: int, end: int) -> bool:
    """The quote ``text[start:end]`` starts or ends inside a word or a number (A4, A13)."""
    first, last = text[start], text[end - 1]

    def digit(at: int) -> bool:
        return 0 <= at < len(text) and bool(_DIGIT.match(text[at]))

    return bool(
        (_WORD_CHAR.match(first) and start > 0 and _WORD_CHAR.match(text[start - 1]))
        or (_WORD_CHAR.match(last) and end < len(text) and _WORD_CHAR.match(text[end]))
        or (_DIGIT.match(first) and _DIGIT_THEN_MARK_END.search(text[max(0, start - 2):start]))
        or (_DIGIT.match(last) and _MARK_THEN_DIGIT.match(text[end:end + 2]))
        or (first in ".," and digit(start - 1) and digit(start + 1))
        or (last in ".," and digit(end - 2) and digit(end)))


# ── naming a model (A11) ────────────────────────────────────────────────────────────────


def _segments(name: str) -> list[str]:
    return [part for part in _JOINERS.split(fold(name)) if part]


def _markers(ctx: Context) -> set[str]:
    """The token that follows this model's name in another's: "pro" of "Widget 7B Pro"."""
    out = set()
    for other in ctx.others:
        tail = _segments(other)
        for name in ctx.names:
            head = _segments(name)
            if head and len(tail) > len(head) and tail[:len(head)] == head:
                out.add(tail[len(head)])
    return out


def _hits(folded: str, ctx: Context) -> list[tuple[int, int, str]]:
    """Where a model is named in ``folded``, each with its kind: "own" (this model), "other"
    (another model), "copy" (this model's name after an owner that is not listed, D18) or
    "joined" (this model's name after a letter or a digit and ``:`` or ``@``, D24:
    "tinker-lab:widget-7b"; another model's, but ``_named_before`` still knows it).

    Whole matches of ``ctx.names`` and ``ctx.others`` come first, longer names first, each
    match's text excluded from shorter ones. Then (A17, D3) a match of any listed name that
    ``name_matches`` refuses to end (a word character, ``-``, ``_``, or ``.`` and a word
    character follow it), or that is joined to something on its left (a word character, ``-``,
    ``_``, ``.`` or ``/``), names another model, unless it lies inside a whole match. So
    "Gizmo 3-Mini", "Super-Gizmo 3" and "acme/gizmo-3" name another model (D3). One of this
    model's own names, whole on its right and directly after ``/``, is a "copy" (D18):
    "acme/widget-7b" is this model's only when the whole of it is one of ``ctx.names``.
    Another model's name is not found inside a longer word (F2): "Widget 7B Pro" is not in
    "Widget 7B provides", though it is in "Widget 7B Pro2" and "Widget 7B Pro-X"."""
    from decision.verify import name_matches

    ranked = sorted([(n, True) for n in ctx.names] + [(n, False) for n in ctx.others],
                    key=lambda pair: (-len(pair[0]), not pair[1]))
    hits: list[tuple[int, int, str]] = []
    whole = _Disjoint()  # the whole matches so far, none of which overlaps another
    for name, is_own in ranked:
        for match in name_matches(folded, name):
            start, end = match.span()
            if not whole.overlaps(start, end):
                tagged = is_own and start >= 2 \
                    and _TAGGED.search(folded[max(0, start - 3):start]) is not None
                hits.append((start, end, "joined" if tagged else "own" if is_own else "other"))
                whole.add(start, end)
    outer = _Outer(hits)  # every match so far, for whether a span lies inside one
    for name, is_own in ranked:
        pattern = _name_pattern(name)
        if pattern is None:
            continue
        for match in pattern.finditer(folded):
            start, end = match.span()
            if outer.contains(start, end):
                continue  # inside a whole match
            if not is_own and folded[end - 1:end].isalpha() and folded[end:end + 1].isalpha():
                continue  # F2: the last part runs on into a longer word ("pro" in "provides")
            whole_right = _RUNS_RIGHT.match(folded, end) is None
            before = folded[start - 1:start]
            if whole_right and _JOINS_LEFT.match(before) is None:
                continue  # whole on both sides: name_matches holds it, or a longer match does
            copy = is_own and whole_right and before == "/"
            hits.append((start, end, "copy" if copy else "other"))
            outer.add(start, end)
    return hits


@functools.lru_cache(maxsize=256)
def _name_pattern(name: str) -> re.Pattern[str] | None:
    """A name's segments joined by any run of ``-``, ``_``, ``.`` or white space, case folded;
    ``None`` for a name with no segment."""
    pattern = r"[-_.\s]+".join(re.escape(part) for part in _segments(name))
    return re.compile(pattern, re.I) if pattern else None


class _Disjoint:
    """Spans none of which overlaps another, in order; whether a span overlaps one of them."""

    def __init__(self) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []

    def overlaps(self, start: int, end: int) -> bool:
        i = bisect.bisect_left(self.starts, end)  # the spans that start before ``end``
        return i > 0 and self.ends[i - 1] > start  # the last of them ends last

    def add(self, start: int, end: int) -> None:
        i = bisect.bisect_left(self.starts, start)
        self.starts.insert(i, start)
        self.ends.insert(i, end)


class _Outer:
    """Of the spans given, those that lie inside no other, in order (so their ends are in order
    too); whether a span lies inside one of the spans given."""

    def __init__(self, spans: Sequence[tuple[int, int, str]] = ()) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []
        for start, end, _ in spans:
            self.add(start, end)

    def contains(self, start: int, end: int) -> bool:
        i = bisect.bisect_right(self.starts, start) - 1  # the last span to start at or before
        return i >= 0 and self.ends[i] >= end

    def add(self, start: int, end: int) -> None:
        if self.contains(start, end):
            return
        i = bisect.bisect_left(self.starts, start)
        stop = i
        while stop < len(self.starts) and self.ends[stop] <= end:
            stop += 1  # spans inside the new one
        self.starts[i:stop] = [start]
        self.ends[i:stop] = [end]


class _Overlap:
    """Spans given once, which may overlap; whether one of them overlaps a span."""

    def __init__(self, spans: Sequence[tuple[int, int, Any]]) -> None:
        ordered = sorted((start, end) for start, end, *_ in spans)
        self.starts = [start for start, _ in ordered]
        self.reach = list(itertools.accumulate((end for _, end in ordered), max))

    def any(self, start: int, end: int) -> bool:
        i = bisect.bisect_left(self.starts, end)  # the spans that start before ``end``
        return i > 0 and self.reach[i - 1] > start


def _name_hits(folded: str, ctx: Context) -> list[tuple[int, int, bool]]:
    """``_hits`` as (start, end, names this model): a "copy" is another model's (D18)."""
    return [(left, right, kind == "own") for left, right, kind in _hits(folded, ctx)]


_VERSION = re.compile(r"[-_.\s]+(?:v?\d+(?:\.\d+)*|ii|iii|iv|vi|vii|viii|ix)(?!\w|[.,]\d)")


def _runs_on(after: str, markers: set[str], joined: bool = True) -> bool:
    """The text after a match of this model's name runs on into a longer name: a sibling's
    marker, a word of ``VARIANT_WORDS`` or a version token (A11); or, with ``joined`` (D4), a
    ``+``, a ``/`` and a word character, or a bracket that opens with one of those three
    ("Widget 7B+", "widget-7b/mini", "Widget 7B (Preview)"; not "Widget 7B (128K context)");
    or (D24) a ``:`` or an ``@`` and, with no space, a letter or a digit ("widget-7b:q4",
    "widget-7b@tinker-lab"; not "widget-7b: overview")."""
    word = _NEXT_WORD.match(after)
    if word is not None and (word[1] in markers or word[1] in VARIANT_WORDS):
        return True
    if _VERSION.match(after) is not None:
        return True
    if not joined:
        return False
    if _JOINED_ON.match(after) is not None:
        return True
    bracket = _BRACKET_OPEN.match(after)
    if bracket is None:
        return False
    inside = after[bracket.end():]
    word = _WORDS.match(inside)
    return (word is not None and (word[0] in markers or word[0] in VARIANT_WORDS)) \
        or _VERSION.match(" " + inside) is not None


def _contrasted(words: Sequence[str]) -> bool:
    """A contrast word lies within the three words before a name. ``words`` are the words
    before it (``\\w+`` runs), or at least the last five of them."""
    for phrase in CONTRAST_WORDS:
        parts = phrase.split()
        for i in range(max(0, len(words) - 3 - len(parts) + 1), len(words) - len(parts) + 1):
            if words[i:i + len(parts)] == parts and i + len(parts) > len(words) - 3:
                return True
    return False


_NOUN_NEXT = re.compile(r"\s+(?:" + "|".join(MODEL_NOUNS) + r")(?!\w)", re.I)


def _noun_follows(text: str, at: int = 0) -> bool:
    """In ``text`` from ``at`` on, one of ``MODEL_NOUNS`` is the next word (A19); or (D6) it is
    among the next three words of the clause, or is joined on by a hyphen: "pro version", "pro
    and mini versions", "pro-tier". A cell's edge ends the clause, so a row names what one of
    its cells names."""
    if _NOUN_NEXT.match(text, at) is not None:
        return True
    near = text[at:at + 120]  # room for three words
    cuts = (CLAUSE.search(near), _SENTENCE_END.search(near), _CELL_EDGE.search(near))
    ends = [m.start() for m in cuts if m]
    words = _WORDS.findall(near[:min(ends, default=len(near))])[:3]
    return any(word.casefold() in MODEL_NOUNS for word in words)


_BEFORE_NAME = frozenset(BEFORE_NAME + NEUTRAL)


def _in_word(char: str) -> bool:
    """A letter, a digit, an underscore or a combining mark: what a word is made of (D19)."""
    return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")


def _no_mark(char: str) -> bool:
    """A space, a sign that hangs on a name ("Widget 7B™") or a character a reader does not
    see (a zero-width space, a soft hyphen): D19 looks through it for the word beyond."""
    return char.isspace() or char in "™®℠©" or unicodedata.category(char) == "Cf"


def _word_after(text: str, begin: int = 0) -> tuple[int, str]:
    """D19: the word that stands in ``text`` from ``begin`` on, after spaces only, with the
    hyphens and apostrophes inside it ("fine-tuning" is one word), and where it begins; empty
    when ``text`` ends or a mark comes first."""
    while begin < len(text) and _no_mark(text[begin]):
        begin += 1
    end = begin
    while end < len(text) and (_in_word(text[end]) or (
            text[end] in "-'" and begin < end < len(text) - 1 and _in_word(text[end + 1]))):
        end += 1
    return begin, text[begin:end]


def _count_words(folded: str) -> int:
    """How many words ``folded`` holds, a word read as D19 reads one (``_word_after``): letters
    and digits with the hyphens and apostrophes inside it, so "long-context" is one word. A
    word with no letter and no digit in it is not counted."""
    count = at = 0
    while at < len(folded):
        if not _in_word(folded[at]):
            at += 1
            continue
        begin, word = _word_after(folded, at)
        count += any(char.isalnum() for char in word)
        at = begin + max(len(word), 1)
    return count


def _word_before(text: str, end: int | None = None) -> tuple[int, str, int]:
    """D19: the word that stands in ``text`` up to ``end``, before spaces only; where it
    begins, the word, and where it ends. Empty when nothing stands there or a mark stands
    last."""
    end = len(text) if end is None else end
    while end > 0 and _no_mark(text[end - 1]):
        end -= 1
    start = end
    while start > 0 and (_in_word(text[start - 1]) or (
            text[start - 1] in "-'" and 1 < start < end and _in_word(text[start - 2]))):
        start -= 1
    return start, text[start:end], end


def _begins_lower(text: str, folded: str, at: int) -> bool:
    """The character of ``text`` that ``fold`` turned into ``folded[at]`` is a lower-case
    letter. ``fold`` joins white space, trims, and folds case one character at a time (a
    character may fold to more than one), so the place is found by counting."""
    starts = _lower_starts(text, folded)
    return starts is not None and at in starts


@functools.lru_cache(maxsize=16)  # asked for each match of a name in one text
def _lower_starts(text: str, folded: str) -> frozenset[int] | None:
    """Where in ``folded`` each lower-case letter of ``text`` begins; ``None`` when the count
    does not come out (``_begins_lower``)."""
    cased = _SPACES.sub(" ", text).strip()
    widths = [len(char.casefold()) for char in cased]
    if sum(widths) != len(folded):
        return None
    out, at = set(), 0
    for char, width in zip(cased, widths):
        if char.islower():
            out.add(at)
        at += width
    return frozenset(out)


_OPEN_DELIMS = {"(": ")", "[": "]", "{": "}", "<": ">", '"': '"', "'": "'"}
_CLOSE_DELIMS = {v: k for k, v in _OPEN_DELIMS.items()}


def _is_prose_sentence(folded: str) -> bool:
    """Whether a ``kind == "text"`` lead line has prose-sentence shape (not a short label or
    colon/dash lead-in): does not end with ``:``/``：``/``-`` and holds at least five words."""
    trimmed = folded
    while trimmed and _no_mark(trimmed[-1]):
        trimmed = trimmed[:-1]
    if not trimmed or trimmed.endswith((":", "\uff1a", "-")):
        return False
    return _count_words(trimmed) >= 5


def _prose_sentences(folded: str) -> list[tuple[int, int]]:
    """Split ``folded`` into non-empty trimmed ``(start, end)`` sentence spans on
    ``_SENTENCE_END`` (``.``, ``!``, ``?`` followed by whitespace or end of string)."""
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _SENTENCE_END.finditer(folded):
        end = m.end()
        s = start
        while s < end and folded[s].isspace():
            s += 1
        e = end
        while e > s and folded[e - 1].isspace():
            e -= 1
        if s < e:
            spans.append((s, e))
        start = end
    if start < len(folded):
        s = start
        while s < len(folded) and folded[s].isspace():
            s += 1
        e = len(folded)
        while e > s and folded[e - 1].isspace():
            e -= 1
        if s < e:
            spans.append((s, e))
    return spans


def _prose_prefix_ok(folded: str, left: int, *, doc_link: bool = False) -> bool:
    """Closed prefix check (MODEL-707): text before the model name in a rescued prose lead
    sentence must be empty or one of the intro prefixes in ``_PROSE_PREFIXES`` (or
    ``_PROSE_DOC_PREFIXES`` when ``doc_link`` is true for ``<Model> model <doc_noun>``)."""
    prefix = folded[:left].strip()
    if not prefix:
        return True
    parts = prefix.split()
    allowed = _PROSE_PREFIXES | (_PROSE_DOC_PREFIXES if doc_link else frozenset())
    return all(part.isalpha() for part in parts) and tuple(parts) in allowed


def _prose_casing_ok(text: str, folded: str, own: frozenset[tuple[int, int]],
                     sent_starts: frozenset[int] = frozenset({0})) -> bool:
    """Casing check (MODEL-707): no character outside sentence-initial positions
    (``sent_starts``) and this model's own name spans may be uppercase."""
    cased = _SPACES.sub(" ", text).strip()
    widths = [len(char.casefold()) for char in cased]
    if sum(widths) != len(folded):
        return False
    own_spans = _Overlap(tuple((left, right, None) for left, right in own))
    at = 0
    for char, width in zip(cased, widths):
        if char.isupper() and at not in sent_starts and not own_spans.any(at, at + width):
            return False
        at += width
    return True


def _is_effort_levels_sentence(sent_folded: str) -> bool:
    """Closed sibling-sentence allowlist (MODEL-707, C2): a plain effort-parameter level
    listing such as ``reasoning.effort supports: none (default), low, medium, high and xhigh.``
    with only known effort parameter parts, ``supports``/``accepts``, and effort level words."""
    match = _EFFORT_SENTENCE.fullmatch(sent_folded)
    if match is None:
        return False
    param_parts = re.split(r"[._-]", match.group(1))
    if not (1 <= len(param_parts) <= 3) or "effort" not in param_parts \
            or not all(part in _PROSE_EFFORT_PARAM_PARTS for part in param_parts):
        return False
    words = _WORDS.findall(match.group(2))
    if not words:
        return False
    level_words = frozenset(EFFORT_LEVEL_WORDS)
    allowed = level_words | _PROSE_EFFORT_EXTRA
    if any(w not in allowed for w in words):
        return False
    return len({w for w in words if w in level_words or w == "none"}) >= 2


def _is_clean_own_prose_sentence(folded: str, s_start: int, s_end: int,
                                 own: frozenset[tuple[int, int]]) -> bool:
    """Closed sibling-sentence allowlist (MODEL-707, C2): another single-model prose sentence
    about this model gated strictly to ``_LEAD_PROSE_AFTER_NAME``, ``for``,
    ``model <doc_noun>`` (with ``_PROSE_DOC_PREFIXES``), ``model for``,
    ``model <verb>`` (``_LEAD_PROSE_AFTER_NAME``), or ``is`` strictly when
    ``_SELF_FLAGSHIP_AFTER_IS`` matches, refusing ``model``/``models`` in the remaining tail."""
    sent = folded[s_start:s_end]
    if not _is_prose_sentence(sent):
        return False
    sent_own = sorted((lo, hi) for lo, hi in own if s_start <= lo and hi <= s_end)
    if len(sent_own) != 1:
        return False
    left, right = sent_own[0]
    sent_own_rel = frozenset({(left - s_start, right - s_start)})
    begin, word = _word_after(folded, right)
    if not word or begin + len(word) > s_end:
        return False
    if word == "model":
        next_begin, next_word = _word_after(folded, begin + len(word))
        if not next_word or next_begin + len(next_word) > s_end:
            return False
        if next_word in _LEAD_MODEL_NOUNS:
            return _prose_prefix_ok(sent, left - s_start, doc_link=True) and _prose_tail_clean(
                sent, next_begin + len(next_word) - s_start, sent_own_rel,
                for_object=False, allow_model_words=False)
        if next_word == "for":
            return _prose_prefix_ok(sent, left - s_start) and _prose_tail_clean(
                sent, next_begin + len(next_word) - s_start, sent_own_rel,
                for_object=True, allow_model_words=False)
        if next_word in _LEAD_PROSE_AFTER_NAME:
            return _prose_prefix_ok(sent, left - s_start) and _prose_tail_clean(
                sent, next_begin + len(next_word) - s_start, sent_own_rel,
                for_object=False, allow_model_words=False)
        return False
    if word == "for":
        return _prose_prefix_ok(sent, left - s_start) and _prose_tail_clean(
            sent, begin + len(word) - s_start, sent_own_rel,
            for_object=True, allow_model_words=False)
    if word in _LEAD_PROSE_AFTER_NAME:
        return _prose_prefix_ok(sent, left - s_start) and _prose_tail_clean(
            sent, begin + len(word) - s_start, sent_own_rel,
            for_object=False, allow_model_words=False)
    if word == "is":
        if tuple(sent[:left - s_start].strip().split()) not in _SELF_FLAGSHIP_PREFIXES:
            return False
        tail_at = begin + len(word)
        match = _SELF_FLAGSHIP_AFTER_IS.match(folded[tail_at:s_end])
        if match is None:
            return False
        return _prose_tail_clean(
            sent, tail_at + match.end() - s_start, sent_own_rel,
            for_object=False, allow_model_words=False)
    return False


def _prose_sibling_sentence_ok(folded: str, s_start: int, s_end: int,
                               own: frozenset[tuple[int, int]]) -> bool:
    """Every sibling sentence in a rescued multi-sentence prose lead paragraph must itself pass
    either the closed single-model prose sentence allowlist or the closed effort-parameter level
    sentence allowlist."""
    if any(s_start < hi and lo < s_end for lo, hi in own):
        return _is_clean_own_prose_sentence(folded, s_start, s_end, own)
    return _is_effort_levels_sentence(folded[s_start:s_end])


def _prose_tail_clean(folded: str, start: int, own: frozenset[tuple[int, int]],
                      for_object: bool, *, allow_model_words: bool = False) -> bool:
    """Tail check (MODEL-707): every word in the rest of a rescued prose lead sentence (split
    on ``-``) must belong to the closed ``_PROSE_TAIL_WORDS`` set (with no forbidden
    channel/host/location preposition or narrowing word, and without ``model``/``models`` when
    ``allow_model_words`` is false), and every word after ``for`` must belong to the narrower
    closed ``_PROSE_FOR_WORDS`` set."""
    own_spans = _Overlap(tuple((left, right, None) for left, right in own))
    words: list[str] = []
    at = start
    while at < len(folded):
        if not _in_word(folded[at]):
            at += 1
            continue
        begin, word = _word_after(folded, at)
        end = begin + len(word)
        if not own_spans.any(begin, end):
            words.append(word)
        at = max(end, at + 1)
    tail_words = _PROSE_TAIL_WORDS if allow_model_words \
        else (_PROSE_TAIL_WORDS - _PROSE_MODEL_TAIL_WORDS)
    in_for = for_object
    for_count = 0
    for word in words:
        parts = [p for p in word.split("-") if p]
        if not parts or any(p in _PROSE_FORBIDDEN_PREPS or p in _PROSE_NARROWING_WORDS
                            for p in parts) or word in _PROSE_NARROWING_WORDS:
            return False
        if in_for:
            if any(p not in _PROSE_FOR_WORDS for p in parts):
                return False
            for_count += 1
        elif word == "for":
            in_for = True
        elif any(p not in tail_words for p in parts):
            return False
    return not in_for or for_count > 0


def _prose_after_allowed(text: str, folded: str, left: int, begin: int, word: str,
                         own: frozenset[tuple[int, int]], *,
                         after_bridge: bool, model_words: bool = False) -> bool:
    """Whole-sentence closed fail-closed allowlist (MODEL-707, C2) for a lower-case word
    outside ``after`` directly after this model's name (or after ``model``) in a ``text``
    lead line (``above.lead`` or ``above.far``). In a multi-sentence paragraph, the hit's
    own sentence and every sibling sentence must each pass the closed allowlist.
    ``model_words`` is false when proving a quote (``strict=True``) and true only during
    non-strict second-value conflict attribution (``strict=False``)."""
    sentences = _prose_sentences(folded)
    hit_sent = next(((s, e) for s, e in sentences
                     if s <= left and begin + len(word) <= e), None)
    if hit_sent is None:
        return False
    h_start, h_end = hit_sent
    sent_starts = frozenset(s for s, _ in sentences)
    sent = folded[h_start:h_end]
    doc_link = after_bridge and word in _LEAD_MODEL_NOUNS
    if not _is_prose_sentence(sent) \
            or not _prose_prefix_ok(sent, left - h_start, doc_link=doc_link) \
            or not _prose_casing_ok(text, folded, own, sent_starts) \
            or not _begins_lower(text, folded, begin):
        return False
    allowed = _LEAD_PROSE_AFTER_NAME | (_LEAD_MODEL_NOUNS if after_bridge else frozenset())
    sent_own_rel = frozenset((lo - h_start, hi - h_start)
                             for lo, hi in own if h_start <= lo and hi <= h_end)
    if word == "for":
        if not _prose_tail_clean(sent, begin + len(word) - h_start, sent_own_rel,
                                 for_object=True, allow_model_words=model_words):
            return False
    elif word in allowed:
        if not _prose_tail_clean(sent, begin + len(word) - h_start, sent_own_rel,
                                 for_object=False, allow_model_words=model_words):
            return False
    else:
        return False
    return all(_prose_sibling_sentence_ok(folded, s, e, own)
               for s, e in sentences if (s, e) != hit_sent)


def _sep_refuses(folded: str, at: int, *, prose: bool) -> bool:
    """Strict D19 separator check: refuse a variant/build modifier after a separator, and on a
    prose ``text`` lead line also refuse any separator run containing ``&``, ``/``, ``+``,
    ``|``, or ``×``, or followed by a word outside the closed appositive opener set
    ``_PROSE_SEP_OPENERS``."""
    sep = (_PROSE_SEP_AFTER_NAME if prose else _SEP_AFTER_NAME).match(folded, at)
    if sep is None:
        return False
    mark = sep.group(0)
    _, after_sep = _word_after(folded, sep.end())
    if after_sep in _VARIANT_MODIFIERS:
        return True
    if not prose:
        return False
    if any(ch in mark for ch in ("&", "/", "+", "|", "×")):
        return True
    return bool(after_sep) and after_sep not in _PROSE_SEP_OPENERS


def _prose_unvalidated_has_model_words(folded: str, left: int, begin: int, word: str,
                                       own: frozenset[tuple[int, int]]) -> bool:
    """When proving a quote (``strict=True``) on a prose ``text`` lead line that passed via
    ``allowed_after`` or punctuation rather than ``_prose_after_allowed``, refuse plural
    ``models`` anywhere in the hit's sentence or any sibling sentence without an own hit, and
    refuse singular ``model`` except for the immediate ``<Model> model`` bridge token and/or one
    direct self-predicating ``<Model> [model] is <det> [<adj> ...] model`` predicate."""
    sentences = _prose_sentences(folded)
    hit_sent = next(((s, e) for s, e in sentences if s <= left < e), (0, len(folded)))
    h_start, h_end = hit_sent
    allowed_model_spans: set[tuple[int, int]] = set()
    if word == "model":
        allowed_model_spans.add((begin, begin + len(word)))
        nb, nw = _word_after(folded, begin + len(word))
        if nw == "is":
            m = _COPULA_SELF_MODEL.match(folded, nb + len(nw), h_end)
            if m is not None:
                allowed_model_spans.add((m.start(1), m.end(1)))
    elif word == "is":
        m = _COPULA_SELF_MODEL.match(folded, begin + len(word), h_end)
        if m is not None:
            allowed_model_spans.add((m.start(1), m.end(1)))
    own_spans = _Overlap(tuple((lo, hi, None) for lo, hi in own))
    check_spans = [hit_sent] + [
        (s, e) for s, e in sentences
        if (s, e) != hit_sent and not any(s < hi and lo < e for lo, hi in own)
    ]
    for s_start, s_end in check_spans:
        at = s_start
        while at < s_end:
            if not _in_word(folded[at]):
                at += 1
                continue
            w_start, w_text = _word_after(folded, at)
            w_end = min(w_start + len(w_text), s_end)
            w_text = folded[w_start:w_end]
            if not own_spans.any(w_start, w_end):
                parts = [p for p in w_text.split("-") if p]
                if "models" in parts:
                    return True
                if "model" in parts and not (
                        w_text == "model" and (w_start, w_end) in allowed_model_spans):
                    return True
            at = max(w_end, at + 1)
    return False


#: Non-model sentence-initial words permitted before this model's name when attributing an
#: unclear prose lead during non-strict second-value conflict scans (``beside is not None``).
_LOOSE_BEFORE_PROSE = frozenset({p[0] for p in _PROSE_PREFIXES if p} | {
    "select", "configure", "enable", "run", "deploy", "build", "start",
    "when", "while", "although", "note",
})


def _loose_prose_lead_names_own(text: str, ctx: Context, after: frozenset[str]) -> bool:
    """Fail-closed second-value conflict attribution (``beside is not None``): whether a
    prose ``text`` lead line names this model (without contrast and without an attached
    variant or capitalised unknown modifier), even when extra prose words prevented strict or
    closed-allowlist attribution."""
    folded = fold(text)
    markers = _markers(ctx)
    hits = _name_hits(folded, ctx)
    if not hits:
        return False
    ours = frozenset((left, right) for left, right, is_own in hits if is_own)
    words = [m.span() for m in _WORD_RUN.finditer(folded)]
    starts = [start for start, _ in words]
    matched_own = False
    for left, right, is_own in hits:
        if not is_own or _runs_on(folded[right:], markers):
            continue
        last = bisect.bisect_left(starts, left)
        before = [folded[start:min(end, left)] for start, end in words[max(0, last - 5):last]]
        if _contrasted(before) or (before and before[-1] == "not"):
            continue
        begin, word = _word_after(folded, right)
        if word:
            if word in _VARIANT_MODIFIERS or (
                    word not in after and not _begins_lower(text, folded, begin)):
                continue
            if word in _MODEL_BRIDGE:
                nb, nw = _word_after(folded, begin + len(word))
                if nw and (nw in _VARIANT_MODIFIERS or (
                        nw not in after and not _begins_lower(text, folded, nb))):
                    continue
        else:
            opener = folded[begin:begin + 1]
            if opener in {"(", "["}:
                closer = ")" if opener == "(" else "]"
                probe = begin + 1
                while (probe < len(folded) and not _in_word(folded[probe])
                       and folded[probe] != closer):
                    probe += 1
                bb, bw = _word_after(folded, probe)
                if bw and not any(s == bb for s, _ in ours) and not bw[:1].isdigit():
                    if bw in _VARIANT_MODIFIERS or (
                            bw not in after and not _begins_lower(text, folded, bb)):
                        continue
            else:
                sep = _SEP_AFTER_NAME.match(folded, begin)
                if sep is not None:
                    _, after_sep = _word_after(folded, sep.end())
                    if after_sep in _VARIANT_MODIFIERS:
                        continue
        p_start, p_word, _ = _word_before(folded, left)
        if p_word and (p_word in _VARIANT_MODIFIERS or (
                p_word not in _BEFORE_NAME and p_word not in _LOOSE_BEFORE_PROSE
                and not _begins_lower(text, folded, p_start))):
            continue
        matched_own = True
    return matched_own


def _stands_free(text: str, folded: str, left: int, right: int, after: frozenset[str],
                 own: frozenset[tuple[int, int]], strict: bool = True,
                 prose: bool = False) -> bool:
    """D19: the match of this model's name at ``folded[left:right]`` is joined to no word the
    check does not know. In a heading, title, or non-prose line (``prose=False``), the word
    directly after it, with only spaces between, is absent (the text ends or a mark follows) or
    one of ``after``; "at a glance" passes as one (F3). On a ``text`` lead line
    (``prose=True``, ``above.lead`` or ``above.far``), when proving a quote (``strict=True``)
    coordinating conjunctions in ``_PROSE_EXCLUDED_AFTER`` (``and``, ``or``), separator runs
    holding ``&``/``/``/``+``/``|``/``×`` or opening a word outside ``_PROSE_SEP_OPENERS``, and
    unvalidated ``model``/``models`` tails (outside the immediate ``<Model> model`` bridge and/or
    a single direct ``<Model> [model] is <det> [<adj> ...] model`` predicate) are refused, and
    only the
    closed whole-sentence allowlist in ``_prose_after_allowed`` may additionally pass; when
    checking for a conflicting second value (``strict=False``), those tightenings are relaxed
    so conflicting lines still attribute to this model and refuse. The word directly before it
    is absent, is one of ``BEFORE_NAME`` or ``NEUTRAL``, or begins with a lower-case letter in
    ``text``.
    A bracket directly beside the name is looked into (D20). With ``strict``, also refuses an
    unknown word after a neutral/model bridge word, a variant/build modifier after a separator,
    an unknown word in curly/angle brackets or quotes, and a lower-case variant modifier or
    hyphenated prefix before the name."""
    allowed_after = after - _PROSE_EXCLUDED_AFTER if (prose and strict) else after
    begin, word = _word_after(folded, right)
    from_bracket = False
    prose_matched = False
    if strict and word and word in _MODEL_BRIDGE:
        next_begin, next_word = _word_after(folded, begin + len(word))
        if next_word and next_word not in allowed_after and not (
                next_word == "at" and _GLANCE.match(folded, next_begin) is not None):
            if prose and word == "model" and _prose_after_allowed(
                    text, folded, left, next_begin, next_word, own,
                    after_bridge=True, model_words=False):
                prose_matched = True
            else:
                return False
        elif not next_word and _sep_refuses(folded, next_begin, prose=prose):
            return False
    if not word:
        opener = folded[begin:begin + 1]
        possessive = opener == "'" and folded[begin:begin + 2] == "'s" \
            and (begin + 2 == len(folded) or not _in_word(folded[begin + 2]))
        openers = _OPEN_DELIMS if strict else {"(": ")", "[": "]"}
        if opener in openers and not possessive:
            closer = openers[opener]
            probe = begin + 1
            while probe < len(folded) and not _in_word(folded[probe]) and folded[probe] != closer:
                probe += 1
            begin, word = _word_after(folded, probe)
            if any(start == begin for start, _ in own) or word[:1].isdigit():
                word = ""
            elif word:
                from_bracket = True
        elif strict and _sep_refuses(folded, begin, prose=prose):
            return False
    if word and word not in allowed_after and not (
            word == "at" and _GLANCE.match(folded, begin) is not None):
        if not from_bracket and prose and _prose_after_allowed(
                text, folded, left, begin, word, own,
                after_bridge=False, model_words=not strict):
            prose_matched = True
        else:
            return False
    if prose_matched:
        return True
    if prose and strict and _prose_unvalidated_has_model_words(
            folded, left, begin, word, own):
        return False
    start, word, end = _word_before(folded, left)
    closers = _CLOSE_DELIMS if strict else {")": "(", "]": "["}
    if not word and end > 0 and folded[end - 1] in closers:
        opener = closers[folded[end - 1]]
        probe = end - 1
        while probe > 0 and not _in_word(folded[probe - 1]) and folded[probe - 1] != opener:
            probe -= 1
        start, word, end = _word_before(folded, probe)
        if any(stop == end for _, stop in own) or word[:1].isdigit():
            word = ""
    if not word or word in _BEFORE_NAME:
        return True
    if strict and (word in _VARIANT_MODIFIERS or "-" in word):
        return False
    return _begins_lower(text, folded, start)


def _naming(text: str | None, ctx: Context,
            after: frozenset[str] | None = None,
            strict: bool = True, prose: bool = False) -> tuple[bool, bool, bool]:
    """(names this model, names another, sets this model's name against another). With
    ``after`` (the words that may follow the name), the text is a place above the quote's line
    and a match of this model's name joined to an unknown word is another model's (D19). With
    ``prose``, the text is a prose lead line (``above.lead`` or ``above.far``) rather than a
    heading or title."""
    text = text or ""
    folded = fold(text)
    markers = _markers(ctx)
    own = other = contrast = False
    hits = _name_hits(folded, ctx)
    ours = frozenset((left, right) for left, right, is_own in hits if is_own)
    words = [m.span() for m in _WORD_RUN.finditer(folded)] if hits else []
    starts = [start for start, _ in words]
    for left, right, is_own in hits:
        if not is_own or _runs_on(folded[right:], markers):
            other = True
            continue
        last = bisect.bisect_left(starts, left)  # the words that begin before the name
        before = [folded[start:min(end, left)] for start, end in words[max(0, last - 5):last]]
        if _contrasted(before):
            contrast = True  # set against: the place is refused whatever is joined to the name
        elif after is not None and not _stands_free(
                text, folded, left, right, after, ours, strict=strict, prose=prose):
            other = True
            continue
        own = True
    for marker in markers:  # a marker standing alone: capitalised, or near a model noun
        for m in _alone(marker).finditer(text):
            if m[0][:1].isupper() or _noun_follows(text, m.end()):
                other = True
    return own, other, contrast


def _named_before(text: str | None, ctx: Context) -> bool:
    """``text`` holds this model's name as A11 and A17 took it: whole, or after an owner's
    ``/``, and not running on into a marker, a variant word or a version. D4 and D18 make some
    of these another model's; a header cell that held one is still a column that may be ours
    (so no column is chosen that was not chosen before: C1)."""
    folded = fold(text or "")
    markers = _markers(ctx)
    return any(kind != "other" and not _runs_on(folded[right:], markers, joined=False)
               for _, right, kind in _hits(folded, ctx))


def _copied(text: str | None, ctx: Context) -> bool:
    """D18: ``text`` holds one of this model's names directly after an owner and ``/``, and the
    whole "owner/name" is not one of ``ctx.names``: another owner's copy, which is another
    build. A name that also runs on ("acme/widget-7b pro") is plainly another model's (A11)."""
    folded = fold(text or "")
    markers = _markers(ctx)
    return any(kind == "copy" and not _runs_on(folded[right:], markers)
               for _, right, kind in _hits(folded, ctx))


def _referenced(text: str | None, words: tuple[str, ...] = REFERENCE_WORDS) -> bool:
    """One of ``words`` (A19, D5) stands whole in ``text``."""
    folded = fold(text or "")
    return any(_whole(tuple(phrase.split())).search(folded) for phrase in words)


def _is_self_flagship_text(text: str, ctx: Context) -> bool:
    """Closed self-predication check (MODEL-707, C2): every occurrence of ``flagship`` in a
    prose ``text`` lead line predicates this model directly (``<Model> is a/our/the
    [new/latest] flagship [model] ...``), with clean casing and every sentence in the paragraph
    passing the closed prose-lead allowlist. Anaphoric ``our flagship``, negated/contrasted
    uses, narrowing tails, and non-allowlisted sibling sentences all return ``False``."""
    folded = fold(text)
    own, other, contrast = _naming(text, ctx)
    if not own or other or contrast:
        return False
    hits = _name_hits(folded, ctx)
    if not hits or any(not is_own for _, _, is_own in hits):
        return False
    ours = frozenset((left, right) for left, right, is_own in hits if is_own)
    sentences = _prose_sentences(folded)
    if not sentences:
        return False
    sent_starts = frozenset(s for s, _ in sentences)
    if not _prose_casing_ok(text, folded, ours, sent_starts):
        return False
    matches = list(_whole(("flagship",)).finditer(folded))
    if not matches:
        return False
    for match in matches:
        hit_sent = next(((s, e) for s, e in sentences
                         if s <= match.start() and match.end() <= e), None)
        if hit_sent is None:
            return False
        s_start, s_end = hit_sent
        sent = folded[s_start:s_end]
        if not _is_prose_sentence(sent):
            return False
        sent_own = sorted((lo, hi) for lo, hi in ours if s_start <= lo and hi <= s_end)
        if len(sent_own) != 1:
            return False
        left, right = sent_own[0]
        if right > match.start():
            return False
        if tuple(sent[:left - s_start].strip().split()) not in _SELF_FLAGSHIP_PREFIXES:
            return False
        if _SELF_FLAGSHIP_BEFORE.fullmatch(folded[right:match.end()]) is None:
            return False
        tail_at = match.end()
        model_after = _SELF_FLAGSHIP_MODEL.match(folded[tail_at:s_end])
        if model_after is not None:
            tail_at += model_after.end()
        sent_own_rel = frozenset({(left - s_start, right - s_start)})
        if not _prose_tail_clean(sent, tail_at - s_start, sent_own_rel,
                                 for_object=False, allow_model_words=False):
            return False
    return all(_prose_sibling_sentence_ok(folded, s, e, ours) for s, e in sentences)


def _referenced_above(text: str | None, ctx: Context, words: tuple[str, ...], *,
                      prose_lead: bool = False) -> bool:
    """``_referenced`` for a place above: on a prose ``text`` lead line (``prose_lead=True``),
    a clean self-predicating ``<Model> is a/our/the flagship [model]`` does not trigger D5."""
    if not text:
        return False
    if not prose_lead or "flagship" not in words:
        return _referenced(text, words)
    other_words = tuple(w for w in words if w != "flagship")
    if other_words and _referenced(text, other_words):
        return True
    if not _referenced(text, ("flagship",)):
        return False
    return not _is_self_flagship_text(text, ctx)


_QUALIFIED = re.compile(r"(?<!\w)([^\W_]+)(?=(?:\s+|-)(?:" + "|".join(QUALIFIED_NOUNS)
                        + r")(?!\w))")


def _qualifier(text: str | None) -> bool:
    """D7: one of ``QUALIFIED_NOUNS`` with a word directly before it that is not one of
    ``NEUTRAL``: "the enterprise plan", "Larger variant", "free-tier"."""
    return any(m[1] not in NEUTRAL for m in _QUALIFIED.finditer(fold(text or "")))


#: D2: a capitalised word of three letters or more, one space or hyphen, a short version token.
_NAME_LIKE = re.compile(r"(?<![^\W_])([^\W\d_]{3,})[ -][^\W\d_]?\d{1,2}(?:\.\d{1,2})?"
                        r"[^\W\d_]{0,2}(?!\d|[,.]\d)")
_PURE_NUMBER = re.compile(r"\d{1,2}(?:\.\d{1,2})?")
_PERCENT_AFTER = re.compile(r"\s*%")
_NO_NAMES = frozenset(word.casefold() for word in NOT_A_NAME)
_DASHES = str.maketrans({"–": "-", "—": "-", "\u00a0": " "})


def _unlisted_name(text: str | None, ctx: Context) -> bool:
    """D2: ``text`` holds a name-like run ("Gizmo 3", "Widget 9X") outside every match of a
    listed name. Its word is capitalised, no month and none of ``NOT_A_NAME``; "Output 8,192",
    "Context 128K" and percentage figures ("Batch API 50%") are no such run, and neither is a
    word before the day of a date ("Released 5 March 2026": C2, the earlier tests prove it)."""
    raw = (text or "").translate(_DASHES)
    hits = _Overlap(_hits(raw, ctx))
    for m in _NAME_LIKE.finditer(raw):
        word = m[1]
        token = raw[m.end(1) + 1:m.end()]
        if not word[0].isupper() or word.casefold() in _NO_NAMES \
                or _A_MONTH.fullmatch(word) is not None \
                or _MONTH_AFTER.match(raw, m.end()) is not None \
                or (_PURE_NUMBER.fullmatch(token) is not None
                    and _PERCENT_AFTER.match(raw, m.end()) is not None):
            continue
        if not hits.any(m.start(), m.end()):
            return True
    return False


def _verdict(texts: tuple[str | None, ...], ctx: Context,
             after: frozenset[str] | None = None,
             strict: bool = True) -> str | None:
    """One place's verdict under A11 and A19: "pass", "no_proof" or "cannot_tell"; ``None``
    when the place names no model and holds no reference word. ``after`` is given for a place
    above the quote's line (D19, see ``_naming``)."""
    if any(_referenced(text, _A19_REFERENCES) for text in texts):
        return "cannot_tell"  # A22: it outranks a sibling's name in the same place
    found = [_naming(text, ctx, after, strict=strict) for text in texts if text]
    own, other = any(f[0] for f in found), any(f[1] for f in found)
    if any(f[2] for f in found) or (own and other):
        return "cannot_tell"
    if other:
        return "no_proof"
    return "pass" if own else None


def _above_verdict(lead: str | None, naming: str, ctx: Context,
                   after: frozenset[str], strict: bool = True,
                   lead_prose: bool = False) -> str | None:
    """Step 4 verdict for a place above (A20, D19): ``naming`` (the naming heading or title)
    gets D19's strict ``after`` allowlist, while ``lead`` (``above.lead`` or ``above.far``)
    enables the closed prose-sentence allowlist only when ``lead_prose`` is true
    (``line.kind == "text"``)."""
    texts = tuple(t for t in (lead, naming) if t)
    if any(_referenced(text, _A19_REFERENCES) for text in texts):
        return "cannot_tell"  # A22: it outranks a sibling's name in the same place
    found: list[tuple[bool, bool, bool]] = []
    if lead:
        found.append(_naming(lead, ctx, after, strict=strict, prose=lead_prose))
    if naming:
        found.append(_naming(naming, ctx, after, strict=strict))
    own, other = any(f[0] for f in found), any(f[1] for f in found)
    if any(f[2] for f in found) or (own and other):
        return "cannot_tell"
    if other:
        return "no_proof"
    return "pass" if own else None


def _names_a_model(text: str, ctx: Context) -> bool:
    own, other, _ = _naming(text, ctx)
    return own or other


class _Above(NamedTuple):
    """What stands above a line that names no model."""
    lead: str | None        # A20: the nearest line that names a model, in the line's own section
    naming: str             # A20: the nearest ancestor heading that names a model, else the title
    near: str | None        # D8 (a): the line just above, when no heading stands between
    headings: tuple[str, ...]  # D8 (b): the ancestor headings below `naming`
    far: str | None         # D8 (c): the lead line, when it stands in a section above
    side: str | None = None  # G4: the nearest heading below `naming` that names a model
    hazard: bool = False    # an unclosed or struck-out ancestor heading stands above
    lead_text: bool = False  # True only when `lead` came from a `kind == "text"` line
    far_text: bool = False   # True only when `far` came from a `kind == "text"` line
    near_is_lead: bool = False  # True only when `near` is the exact same line as `lead`

    @property
    def read(self) -> tuple[str, ...]:
        """What D8 (a) and (b) read, only to refuse."""
        return (() if self.near is None else (self.near,)) + self.headings


def _place_above(page: PageLines, at: int, skip_table: int | None, ctx: Context,
                 memo: dict[str, bool] | None = None) -> _Above:
    """The lead line and the naming heading (or the title) above line ``at`` (A20), and what
    D8 reads besides them, only to refuse:

    (a) the nearest line above ``at``, or above its table, when no heading stands between;
    (b) every ancestor heading below the naming place;
    (c) when the line's own section holds no lead line, the nearest line that names a model in
        the opening text of an ancestor section (the text between an ancestor heading and the
        first heading under it), or in the page's text before its first heading;
    (d) the nearest heading above ``at`` that is no ancestor of it and names a model (G4): the
        heading of a section beside the line's own.

    ``memo`` keeps, by a line's text, whether it names a model, for the checks of one page
    for one model (D25 checks many lines of a page; each walks up through the same lines)."""
    table = page.lines[at].table if page.lines[at].kind == "row" else None
    lead = far = near = side = None
    lead_text = far_text = near_is_lead = False
    lowest: int | None = None
    headings: list[str] = []
    opening: list[tuple[str, bool]] = []  # (text, is_text) met since last heading, nearest first
    hazard = False

    def names(text: str) -> bool:
        if memo is None:
            return _names_a_model(text, ctx)
        if text not in memo:
            memo[text] = _names_a_model(text, ctx)
        return memo[text]

    def far_lead() -> tuple[str | None, bool]:
        if lead is not None or far is not None or lowest is None:
            return far, far_text
        return next(((text, is_text) for text, is_text in opening if names(text)), (None, False))

    for i in range(at - 1, -1, -1):
        line = page.lines[i]
        if skip_table is not None and line.table == skip_table:
            continue
        if line.kind == "heading":
            level = line.level if line.level is not None else 7
            if lowest is None or level < lowest:  # an ancestor
                far, far_text = far_lead()
                if line.continued or line.struck:
                    hazard = True
                    if line.continued:
                        opening = []
                        continue  # an unclosed heading continuation never scopes as a heading
                lowest = level
                if names(line.text):
                    return _Above(lead, line.text, near, tuple(headings), far, side, hazard,
                                  lead_text, far_text, near_is_lead)
                headings.append(line.text)
            elif side is None and names(line.text):
                side = line.text
            opening = []
            continue
        if lowest is None:
            if near is None and (table is None or line.table != table):
                near = line.text
                near_is_lead = lead is None and names(line.text)
            if lead is None and names(line.text):
                lead = line.text
                lead_text = line.kind == "text"
        else:
            opening.append((line.text, line.kind == "text"))
    far, far_text = far_lead()
    return _Above(lead, page.title, near, tuple(headings), far, side, hazard,
                  lead_text, far_text, near_is_lead)


class _Tables(NamedTuple):
    """Where things stand on one page, found once for all the checks of one answer: by table
    (``None`` for the lines in no table), the indices of its lines in order; and for each line,
    the index of the nearest heading above it, or ``None``."""
    lines: Mapping[int | None, tuple[int, ...]]
    heading_above: tuple[int | None, ...]


def _tables(page: PageLines) -> _Tables:
    lines: dict[int | None, list[int]] = {}
    above: list[int | None] = []
    heading = None
    for i, line in enumerate(page.lines):
        lines.setdefault(line.table, []).append(i)
        above.append(heading)
        if line.kind == "heading":
            heading = i
    return _Tables(MappingProxyType({k: tuple(v) for k, v in lines.items()}), tuple(above))


def _line_below(page: PageLines, at: int, tables: _Tables) -> str | None:
    """D9: the line directly below line ``at``, or below its table."""
    line, last = page.lines[at], at
    if line.kind == "row" and line.table is not None:
        last = tables.lines[line.table][-1]
    return page.lines[last + 1].text if last + 1 < len(page.lines) else None


def _rows_below(page: PageLines, at: int, tables: _Tables) -> list[str]:
    """D10 (d): each one-cell row of the table of row ``at`` that stands below it."""
    line = page.lines[at]
    if line.kind != "row" or line.table is None:
        return []
    own = tables.lines[line.table]
    return [page.lines[i].text for i in own[bisect.bisect_right(own, at):]
            if page.lines[i].kind == "row" and len(page.lines[i].cells) == 1]


#: D9: how a note about the line above begins: a bracket, a footnote mark, a superscript digit,
#: or one of these words ("Applies only to", "Footnote:", "This applies to", "Above ...").
_NOTE = re.compile(r"[(\[{*†‡⁰¹²³⁴-⁹]|(?:note|applies|footnotes?|only|this|the\s+above|above)(?!\w)")
_ONLY = re.compile(r"(?<!\w)only(?!\w)")
#: D9: in a note below, the word "only" may stand directly after this model's name ("* Widget
#: 7B only"; C2, named in the tests). Nowhere else is it a word that may follow the name.
_NOTE_AFTER = frozenset({"only"})


def _note_refuses(below: str | None, ctx: Context, after: frozenset[str],
                  spec: ProofSpec | None = None) -> bool:
    """D9: the line below is a note that points at another model, or that holds the word
    "only" and does not name this model ("Footnote: Enterprise plan only."). A short
    narrowing line ending with "only" ("Enterprise only", "Paid plans only", "Widget 7B Pro
    only") also refuses when it does not name this model. It names this model only where step
    4 would take the name as this model's (D19 and D20, with ``after`` the words that may
    follow the name): "* Widget 7B (Realtime) only" names another."""
    if below is None:
        return False
    folded = fold(below)
    after = after | _NOTE_AFTER
    if _NOTE.match(folded) is not None:
        return _points_away(below, ctx, own_too=False, after=after) \
            or (_ONLY.search(folded) is not None and not _naming(below, ctx, after)[0])
    if _ONLY.search(folded) is not None and _count_words(folded) <= 5 \
            and not _naming(below, ctx, after)[0]:
        own_labels = _label_words(spec) if spec is not None else frozenset()
        narrow = _NARROWING_WORDS - own_labels
        return _points_away(below, ctx, own_too=False, after=after) \
            or bool(_spans(_without_names(folded, ctx), narrow))
    return False


def _points_away(text: str | None, ctx: Context, own_too: bool = True,
                 after: frozenset[str] | None = None, *,
                 prose_lead: bool = False) -> bool:
    """D8, D9: a place read only to refuse points at another model: a reference word (A19, D5),
    a qualifier (D7), or another model's name (a marker with its noun is one: A19, D6).
    ``own_too`` False: another model's name counts only where this model's is not (D9).
    ``after``: this model's name is read as step 4 reads it in a place above (D19, D20)."""
    own, other, _ = _naming(text, ctx, after)
    referenced = _referenced_above(text, ctx, REFERENCE_WORDS, prose_lead=prose_lead)
    return referenced or _qualifier(text) or (other and (own_too or not own))


def _without_names(folded: str, ctx: Context) -> str:
    """``folded`` with every model name blanked, so the 7 of "Widget 7B" is never a number."""
    return _blank(folded, _name_hits(folded, ctx))


# ── the rules ───────────────────────────────────────────────────────────────────────────
#
# A rule is given text (the quote's own words, then the wider text, which may only refuse),
# the bound header cell over the value's column, the fact's proof block and the context. It
# reads folded text with every model name blanked, and returns ``("value", v)``,
# ``("cannot_tell", None)`` or ``("no_proof", None)``. A rule is pure and never raises (B5).


def has_label(text: str | None, labels: tuple[str, ...]) -> bool:
    """One of ``labels`` stands whole in the folded ``text``."""
    if not text:
        return False
    folded = fold(text)
    return any(_label_re(label).search(folded) for label in labels)


#: Where a clause ends. A sentence end (``.``, ``!`` or ``?`` before white
#: space or the end) ends one too, and so does a cell's edge (`` | ``) unless a rule reads a row.
CLAUSE = re.compile(r";|,\s|\bbut\b|\bwhile\b|\bwhereas\b", re.I)
#: Phrases that name a thinking switch. Under R3 they name ``feature.effort_controls`` only in a
#: sentence that also holds a request parameter (B2).
THINKING_SWITCH = ("enable thinking", "disable thinking", "thinking mode", "thinking on",
                   "thinking off", "toggle thinking", "turn thinking", "extended thinking")
#: The registry's convention ids and the rule each carries. A rule is given its proof block,
#: not the registry, so this is held here; a test keeps it equal to ``registry/facets.yaml``.
CONVENTION_RULES: Mapping[str, str] = MappingProxyType({
    "R1": "decimal_abbreviation@1", "R2": "no_needs_denial@1", "R3": "thinking_switch@1",
    "R4": "lab_release_date@1"})
CONVENTIONS_BUILT: frozenset[str] = frozenset(CONVENTION_RULES.values())
#: Every label of a token fact (a test holds the registry's to it) and a few more words for a
#: size limit. A clause that holds one that is not this fact's own label is another fact's (B1).
CONTEXT_LABELS = ("context window", "context length", "context size", "token context",
                  "input token limit", "max input tokens", "maximum input tokens", "input context")
OUTPUT_LABELS = ("max output tokens", "maximum output tokens", "output token limit", "max output",
                 "maximum output", "output tokens", "max completion tokens")
SIZE_LABELS = CONTEXT_LABELS + OUTPUT_LABELS + (
    "completion tokens", "max tokens", "maximum tokens", "token limit", "output limit")
#: The words that say input, then the words that say output (a test holds the registry's
#: ``io`` words to them). A set fact's own direction is the one its ``io`` words fall in.
INPUT_WORDS = ("input", "inputs", "accepts", "accept", "takes", "ingests", "understands")
OUTPUT_WORDS = ("output", "outputs", "generates", "generate", "returns", "return", "produces",
                "produce", "emits", "emit")
IO_WORDS = INPUT_WORDS + OUTPUT_WORDS
_IO_DIRECTIONS = (frozenset(INPUT_WORDS), frozenset(OUTPUT_WORDS))

_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
_CELL_EDGE = re.compile(r"\s\|\s")
#: Words that deny: ``verify._NEGATION`` read on folded text, with the forms it misses.
_DENY = re.compile(r"(?<!\w)(?:not|no|never|without|non|cannot|neither|nor|lacks?|lacking"
                   r"|missing|unavailable|unsupported|except|excluding|unlike|rather\s+than"
                   r"|instead\s+of|other\s+than)(?!\w)|n't(?!\w)")
#: Wording about the future (B2, B3, B4).
_FUTURE = re.compile(r"(?<!\w)(?:coming\s+soon|soon|planned|roadmap|not\s+yet|will\s+be|upcoming"
                     r"|in\s+development|waitlist|will\s+(?:support|add|offer|have)"
                     r"|in\s+the\s+future|later\s+this)(?!\w)")
#: A plan or a delay beside the release wording (B4).
_PLAN = re.compile(_FUTURE.pattern + r"|(?<!\w)(?:scheduled|expected|delayed|postponed)(?!\w)")


def _convention(spec: ProofSpec, rule: str) -> bool:
    """The proof block names a convention that carries ``rule``."""
    return any(CONVENTION_RULES.get(c) == rule for c in spec.conventions)


def _joined(text: str) -> str:
    """``text`` with ``_`` and ``-`` between word characters read as spaces, at the same length,
    so "reasoning_effort" holds the label "reasoning effort" (B2)."""
    return _JOINING.sub(" ", text)


def _spans(text: str, phrases, hyphen_binds: bool = False) -> list[tuple[int, int, str]]:
    """Each whole occurrence of one of ``phrases`` in folded ``text``. With ``hyphen_binds``, a
    hyphen joins words, so "long-context" does not hold "context" (B3)."""
    edge = r"[\w-]" if hyphen_binds else r"\w"
    out = []
    for phrase in phrases:
        pattern = _phrase(phrase, edge)
        if pattern is not None:
            out += [(m.start(), m.end(), phrase) for m in pattern.finditer(text)]
    return out


def _blank(text: str, spans, mark: str = " ") -> str:
    """``text`` with each ``(start, end, ...)`` span turned to ``mark``, at the same length."""
    chars = list(text)
    for start, end, *_ in spans:
        chars[start:end] = mark * (end - start)
    return "".join(chars)


def _cuts(text: str, *, commas: str = "all", cells: bool = True) -> list[tuple[int, int]]:
    """The clauses of ``text`` as ``[start, end)``: cut by ``CLAUSE`` and sentence ends, and by
    cell edges when ``cells``. ``commas``: "all" cuts at every ", "; "digits" not where a digit
    follows (a list of numbers, a day and its year); "none" never (a list of value words)."""
    marks = []
    for m in CLAUSE.finditer(text):
        if m.group().startswith(","):
            if commas == "none" or (commas == "digits" and _DIGIT_NEXT.match(text, m.end())):
                continue
        marks.append(m.span())
    marks += [m.span() for m in _SENTENCE_END.finditer(text)]
    if cells:
        marks += [m.span() for m in _CELL_EDGE.finditer(text)]
    out, at = [], 0
    for start, end in sorted(marks):
        if start >= at:
            out.append((at, start))
        at = max(at, end)
    out.append((at, len(text)))
    return [(start, end) for start, end in out if text[start:end].strip()]


def _sentences(text: str) -> list[tuple[int, int]]:
    """The sentences of ``text`` as ``[start, end)``."""
    out, at = [], 0
    for m in _SENTENCE_END.finditer(text):
        out.append((at, m.start()))
        at = m.end()
    out.append((at, len(text)))
    return [(start, end) for start, end in out if text[start:end].strip()]


def _first_cell(line: Line, ctx: Context) -> str:
    """The row's first cell, folded, names blanked; "" off a row."""
    if line.kind != "row" or not line.cells:
        return ""
    return _without_names(fold(line.cells[0]), ctx)


# ── the gate (B10 to B12): a value only for text the rule knows whole ──────────────────────
#
# A rule's reading (B1 to B4) refuses what it knows to be wrong. The gate comes last and may
# only refuse: before a rule returns a value it takes the parts it knows out of the text it was
# given and out of the row's cells that stand for the value (the header cell over it, the
# row's first cell). If anything but white space and a mark is left: ``cannot_tell``.

#: What may be left once the known parts are out (B10); a hyphen or a dash with white space on
#: both sides is a mark too. Nothing else is.
MARKS = frozenset(":,.;()|\"'`")
#: Words a header cell may hold beside the fact's label, for all four rules (B11).
HEADER_WORDS = ("value", "status", "support", "supports", "supported", "availability",
                "specification", "specifications", "details")
#: Words beside a value that take the plain reading away (B12): the future, a retired value, a
#: kind of number. A bare denial is not one.
QUALIFIERS = (
    "planned", "plan", "plans", "coming soon", "soon", "upcoming", "roadmap", "not yet", "future",
    "expected", "scheduled", "tentative", "proposed", "tbd", "tba", "tbc",
    "deprecated", "retired", "removed", "discontinued", "sunset", "legacy", "no longer",
    "previously", "formerly",
    "estimate", "estimated", "approximate", "approximately", "approx", "about", "around",
    "roughly", "minimum", "min", "at least", "average", "avg", "typical", "typically", "default",
    "recommended", "effective",
    "dropped", "broken", "withdrawn", "suspended", "paused", "end of life", "eol")
#: A sentence that opens with one of these states nothing (B15, 1): "Is streaming supported".
_LEAD_VERB = re.compile(r"(?:^|[.!?](?=\s))[^\w]*(?:is|are|was|has|have)(?!\w)")
#: B18, 3: a verb directly before "it" or "this" is a question turned round ("Streaming is it
#: supported"); both words are left over. So is a verb directly before "the model", or before
#: one of this model's names with or without "the", when a word follows that ("Streaming is
#: the model supported", "Streaming is Widget 7B supported"; not "The model is Widget 7B.").
#: These two forms about the model are asked of the quote: a line or a row that is read for a
#: second value (``Context.other``) is read without them, so "256,000 tokens is the Widget 7B
#: context window." on another line is a second value.
_TURNED = re.compile(r"(?<![\w-])(?:is|are|was|has|have)\s+(?:it|this)(?![\w-])")
_TURNED_MODEL = re.compile(r"(?<![\w-])(?:is|are|was|has|have)\s+the\s+model\s+(?=\w)")
_VERB_BEFORE = re.compile(r"(?<![\w-])(?:is|are|was|has|have)\s+(?:the\s+)?$")
_TAKEN = "\x00"


class _Known:
    """Folded text, and the parts a rule has taken out of it as known (B10). A part is taken
    once: its characters become ``_TAKEN``, which no pattern matches as a word or a space."""

    def __init__(self, text: str, ctx: Context | None = None) -> None:
        self.text = text.replace(_TAKEN, " ")
        self.work = self.text
        quoted = ctx is None or not ctx.other  # B18, 3 about the model: of the quote alone
        self.lead_verb = _LEAD_VERB.search(self.text) is not None \
            or _TURNED.search(self.text) is not None \
            or (quoted and _TURNED_MODEL.search(self.text) is not None)
        if ctx is not None:  # this model's names; an id after an owner only when listed (D18)
            own = [(start, end) for start, end, is_own in _name_hits(self.text, ctx) if is_own]
            self.work = _blank(self.work, own, _TAKEN)
            for start, end in own:
                before = self.text[max(0, start - 12):start]
                if quoted and _VERB_BEFORE.search(before) is not None \
                        and _SPACE_WORD.match(self.text, end, end + 8) is not None:
                    self.lead_verb = True  # B18, 3: turned round about the model by name

    def take(self, start: int, end: int) -> None:
        self.work = self.work[:start] + _TAKEN * (end - start) + self.work[end:]

    def take_all(self, pattern: re.Pattern[str], text: str | None = None) -> list:
        """Take every match of ``pattern`` in the text left (or in ``text``, the same length)."""
        found = list(pattern.finditer(self.work if text is None else text))
        for m in found:
            self.take(*m.span())
        return found

    def take_words(self, phrases, text: str | None = None) -> int:
        """Take every whole occurrence of ``phrases``, longest first; how many were taken."""
        taken = 0
        for pattern in _longest_first(tuple(phrases)):
            taken += len(self.take_all(pattern, text))
        return taken

    def joined(self) -> str:
        """The text left with ``_`` and ``-`` between word characters read as a space (B2)."""
        return _joined(self.work)

    def whole(self) -> bool:
        """Nothing is left but white space and marks, and no sentence opens with its verb."""
        if self.lead_verb:
            return False
        text = self.text
        for i, ch in enumerate(self.work):
            if ch == _TAKEN or ch.isspace() or ch in MARKS:
                continue
            if ch == "-" and 0 < i < len(text) - 1 and text[i - 1].isspace() \
                    and text[i + 1].isspace():
                continue
            return False
        return True


@functools.lru_cache(maxsize=256)
def _longest_first(phrases: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """``_Known.take_words``'s patterns: each phrase folded, once, longest first, whole."""
    return tuple(_whole(tuple(phrase.split()))
                 for phrase in sorted({fold(p) for p in phrases}, key=len, reverse=True)
                 if phrase.split())


def _qualified(text: str, spec: ProofSpec) -> bool:
    """``refuses`` for every rule (B12): the text holds one of ``QUALIFIERS``."""
    return bool(_spans(fold(text or ""), QUALIFIERS))


_ONLY_MARKS = re.compile(r"[\s:,.;()|\"'`]*")


@functools.lru_cache(maxsize=64)
def _label_pattern(labels: tuple[str, ...]) -> str:
    """One pattern for any of ``labels``, longest first, as whole words."""
    return r"(?<![\w-])(?:" + "|".join(
        r"\s+".join(map(re.escape, fold(label).split()))
        for label in sorted(labels, key=len, reverse=True)) + r")"


@functools.lru_cache(maxsize=64)
def _label_cell(labels: tuple[str, ...]) -> re.Pattern[str]:
    """A cell that is one of ``labels`` and marks (``_whole_cell``)."""
    return re.compile(r"[\s:,.;()|\"'`]*" + _label_pattern(labels) + r"[\s:,.;()|\"'`]*")


def _whole_cell(line: Line, text: str, header_cell: str | None, labels) -> bool:
    """``text`` (folded, its value taken out) is a whole cell of a row whose header cell over
    it holds a label of this fact, or whose first cell is one (B15, 4 and 7)."""
    return line.kind == "row" and _ONLY_MARKS.fullmatch(text) is not None and (
        bool(_spans(fold(header_cell or ""), labels))
        or bool(line.cells) and _label_cell(tuple(labels)).fullmatch(
            fold(line.cells[0])) is not None)


def _row_cells(line: Line, header_cell: str | None) -> list[tuple[str, str]]:
    """The cells the gate reads beside the text, by role: the header cell over the value, and
    the row's first cell (the label or the model it stands for)."""
    out = [] if header_cell is None else [("header", fold(header_cell))]
    if line.kind == "row" and line.cells:
        out.append(("first", fold(line.cells[0])))
    return out


def _is_kv_value_header(cell: str | None) -> bool:
    """Header col 1 of a 2-column key-value table is a generic value header."""
    if not cell:
        return False
    folded = fold(cell)
    if not _WORDS.findall(folded):
        return False
    known = _Known(folded)
    known.take_words(HEADER_WORDS)
    return known.whole()


def _is_bare_context_header(header_cell: str | None, spec: ProofSpec) -> bool:
    """An exact bare "Context" table column header cell for ``model.context_window``."""
    if not header_cell or spec.rule != "tokens@1" or "context window" not in spec.labels:
        return False
    folded = fold(header_cell)
    return _WORDS.findall(folded) == ["context"] \
        and _ONLY_MARKS.fullmatch(_alone("context").sub("", folded)) is not None


def _header_has_label(cell: str | None, spec: ProofSpec) -> bool:
    """A table header cell holds a label of ``spec``, or is a bare "Context" column header."""
    if spec.rule == "set@1" and _spans(fold(cell or ""), SIZE_LABELS):
        return False
    return has_label(cell, spec.labels) or _is_bare_context_header(cell, spec)


# ── tokens@1 (R1) ───────────────────────────────────────────────────────────────────────

_TOKEN_WORDS = frozenset({"token", "tokens"})
#: Words that may follow a size and leave it a size: joining and range words, and words that
#: lead on to a label (B1). Any other word after a number is another unit.
_AFTER_A_SIZE = frozenset({"or", "and", "to", "in", "of", "on", "for", "with", "is", "are", "be",
                           "the", "a", "an", "by", "at", "as", "via", "max", "maximum", "total",
                           "combined", "long", "limit", "context", "window", "length", "size",
                           "input", "output"})
_MONTH = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
          r"|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_A_MONTH = re.compile(_MONTH, re.I)
#: D2: a month after a word, so that word stands before a day ("Released 5 March 2026").
_MONTH_AFTER = re.compile(rf"\s+(?:{_MONTH})\.?(?![^\W\d_])", re.I)
#: A number as printed: digits with thousands commas or none, and a fraction.
_SIZE = re.compile(r"(?<![\w.,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(\.[0-9]+)?")
_BOUND_BEFORE = re.compile(
    r"(?:(?<!\w)(?:over|above|exceeds?|exceeding|beyond|more\s+than|greater\s+than|at\s+least"
    r"|upwards\s+of|in\s+excess\s+of|minimum(?:\s+of)?|min\.?|under|below|less\s+than"
    r"|fewer\s+than|about|around|approximately|approx\.?|roughly|nearly|almost|circa|ca\."
    r"|close\s+to|some|estimated)|[>≥<≤~≈]=?)\s*$")
_BOUND_AFTER = re.compile(r"\s*(?:tokens?(?!\w))?\s*(?:\+|or\s+(?:more|above|greater|higher"
                          r"|larger)(?!\w)|plus(?!\w))")
_YEAR_BEFORE = re.compile(rf"(?:(?<!\w)(?:in|since|from|during|as\s+of|by|copyright|{_MONTH})"
                          r"|©)\s*$")
_RETIRED = re.compile(r"(?<!\w)(?:no\s+longer|previously|formerly|used\s+to|up\s+from"
                      r"|instead\s+of)(?!\w)")
#: A rate or a price: a size per time or per request is not a size (B1, B8).
_RATE = re.compile(r"(?<!\w)(?:per\s+(?:second|sec|minute|min|hour|hr|day|request|call|user"
                   r"|1\s*[km]|1,000(?:,000)?|thousand|million|one\s+million|a\s+million)"
                   r"|tpm|tps|rpm|rps|qps)(?!\w)"
                   r"|/\s*(?:s|sec|second|min|minute|h|hr|hour|day|req|request)(?!\w)"
                   r"|[$€£¥]|(?<!\w)usd(?!\w)")
#: A scale word or letter as a whole token (B8): joined to digits it is not matched at all.
_SCALE_TOKEN = re.compile(r"(?<!\w)(?:k|m|b|thousands?|millions?|billions?)(?!\w)")
#: Another unit, standing alone in a cell beside the value (A18).
_OTHER_UNIT = re.compile(r"(?<!\w)(?:characters?|chars|words|bytes|kb|mb|gb|tb|pages|lines"
                         r"|requests|seconds|minutes|hours|ms|parameters|params|dimensions"
                         r"|images|frames|users|percent)(?!\w)|%")


#: B8: a multiplier ("x1000", "× 1,000"); a number and one space at the end of a text.
_MULTIPLIER = re.compile(r"(?<![a-z])[x×]\s*[0-9]")
_NUMBER_THEN_SPACE = re.compile(r"(?<![0-9.,])[0-9]+(?:\.[0-9]+)? $")
#: B1: a label that is part of a rate or a price (``_own_labels``).
_RATE_AFTER_LABEL = re.compile(r"\s*(?:per(?!\w)|/\s*[a-z]|tpm(?!\w)|tps(?!\w))")
_PER_SCALE_BEFORE = re.compile(r"(?:(?<!\w)per\s+|/\s*)(?:1\s*[km]|1,000(?:,000)?|one\s+million"
                               r"|a\s+million|million|thousand)\s*$")
_PER_BEFORE = re.compile(r"(?<!\w)per\s*$")
#: B1: what may follow a number and what stands before it (``_size``).
_DIGITS_RUN_ON = re.compile(r"[0-9]|[.,][0-9]")
_PRICE_BEFORE = re.compile(r"(?:[$€£¥]|(?<!\w)usd)\s*$")
_LETTERS = re.compile(r"[a-z]+")
_SCALE_WORD_AFTER = re.compile(r" (thousand|million|billion)(?![a-z])")
_FOLLOWING = re.compile(r"\s*-?\s*([a-z]+|%|/\s*[a-z]+)")
_RATE_NEXT = re.compile(r"\s*(?:per(?!\w)|/|tpm(?!\w)|tps(?!\w))")
#: A legend (D10): a scale joined to a number, then what it stands for: "1K = 1,000 tokens".
_LEGEND = re.compile(r"(?<![\w.,])[0-9]+(?:\.[0-9]+)?\s?(?:k|m|b|thousand|million|billion)"
                     r"\s*(?:=|(?:equals|means)(?!\w))")


def _scale_note(text: str) -> bool:
    """``text`` holds a note of scale or a multiplier that stands apart from a number (B8):
    "(K)", "in thousands", "tokens K", "1,000. Thousand", "x1000", "× 1,000". "128 thousand"
    is that number's own abbreviation, not a note; "128K" is not matched at all."""
    if _MULTIPLIER.search(text):
        return True
    for m in _SCALE_TOKEN.finditer(text):
        before = text[max(0, m.start() - 24):m.start()]
        if m.group() in ("thousand", "million", "billion") and _NUMBER_THEN_SPACE.search(before):
            continue
        return True
    return False


def _own_labels(text: str, spec: ProofSpec) -> list[tuple[int, int, str]]:
    """This fact's labels in folded ``text``, leaving out a label that is part of a rate or a
    price ("output tokens per minute", "per 1M output tokens"; B1)."""
    joined = _joined(text)
    out = []
    for start, end, label in _spans(joined, spec.labels):
        after, before = joined[end:end + 24], joined[max(0, start - 24):start]
        if _RATE_AFTER_LABEL.match(after) or _PER_SCALE_BEFORE.search(before) \
                or _PER_BEFORE.search(before):
            continue
        out.append((start, end, label))
    return out


def _other_size_label(text: str, spec: ProofSpec) -> bool:
    """``text`` holds a size label that is not one of this fact's, once its own are blanked."""
    joined = _joined(text)
    own = _spans(joined, spec.labels)
    others = [label for label in SIZE_LABELS if label not in spec.labels]
    return bool(_spans(_blank(joined, own), others))


def _size(text: str, m: re.Match[str], end: int, spec: ProofSpec) -> tuple[str, int | None, bool]:
    """One number's reading, within a clause that ends at ``end``: ("value", n, abbreviated),
    ("cannot_tell" | "no_proof", None, False) when it is set aside, or ("year", None, False)."""
    from decimal import Decimal

    from decision.units import UNITS
    from decision.verify import parse_quantity

    set_aside = ("no_proof", None, False)
    whole, fraction = m.group(1), m.group(2) or ""
    if len(whole) + len(fraction) > 24:
        return ("cannot_tell", None, False)  # far past any size, and past int()'s digit limit
    after, before = text[m.end():end], text[max(0, m.start() - 32):m.start()]
    if _DIGITS_RUN_ON.match(after):
        return ("cannot_tell", None, False)  # digits run on past the number as printed
    if not fraction and len(whole) == 4 and 1900 <= int(whole) <= 2100 \
            and _YEAR_BEFORE.search(before):
        return ("year", None, False)
    if _PRICE_BEFORE.search(before):
        return set_aside  # a price
    scale, rest = None, after
    joined = _LETTERS.match(after)
    if joined is not None:
        if joined.group() in ("k", "m", "b"):
            scale, rest = joined.group(), after[1:]
        elif joined.group() not in _TOKEN_WORDS:
            return set_aside  # "16gb", "30fps": another unit
    else:
        word = _SCALE_WORD_AFTER.match(after)
        if word is not None:
            scale, rest = word.group(1), after[word.end():]
    bound = _BOUND_BEFORE.search(before) is not None or _BOUND_AFTER.match(rest) is not None
    following = _FOLLOWING.match(rest)
    if following is not None:
        word = following.group(1)
        if word == "%" or word.startswith("/") or word in ("per", "tpm", "tps", "rpm", "rps"):
            return set_aside  # a share or a rate
        if word in _TOKEN_WORDS:
            if _RATE_NEXT.match(rest, following.end()):
                return set_aside  # "tokens per second"
        elif word not in _AFTER_A_SIZE and word not in _label_words(spec):
            return set_aside  # characters, words, parameters, images, video, ...
    if scale is None:
        if fraction:
            return ("cannot_tell", None, False)  # a size in full is a whole number
        value = int(whole.replace(",", ""))
    else:
        if "," in whole or not _convention(spec, "decimal_abbreviation@1"):
            return ("cannot_tell", None, False)
        quantity = parse_quantity(f"{whole}{fraction} {scale}", "tokens")
        unit = UNITS.get(quantity.unit or "") if quantity is not None else None
        if unit is None or unit[0] != "tokens":
            return ("cannot_tell", None, False)
        exact = Decimal(whole + fraction) * Decimal(int(unit[1]))
        if exact != exact.to_integral_value():
            return ("cannot_tell", None, False)
        value = int(exact)
    if bound:
        return ("cannot_tell", None, False)
    return ("value", value, scale is not None)


def _label_words(spec: ProofSpec) -> frozenset[str]:
    return frozenset(word for label in spec.labels for word in fold(label).split())


def _tokens_about(quote: str, header_cell: str | None, spec: ProofSpec) -> bool:
    return bool(_own_labels(fold(quote or ""), spec)
                or _own_labels(fold(header_cell or ""), spec)
                or _is_bare_context_header(header_cell, spec))


def _tokens_refuses(text: str, spec: ProofSpec) -> bool:
    """A note of scale, a multiplier, another unit or a rate (A18, B8), a legend (D10), or a
    qualifier (B12). A neighbour's plain value ("256,000", "256K", "8,192 tokens") is none: a
    scale letter joined to a number is that number's own."""
    folded = fold(text or "")
    return _scale_note(folded) or _LEGEND.search(folded) is not None \
        or _OTHER_UNIT.search(folded) is not None or _RATE.search(folded) is not None \
        or _qualified(folded, spec)


#: F1: a scale word or letter directly after "per" or "/" is the unit of a rate, not a note of
#: scale: "$3.00 per million tokens", "$3 / M tokens".
_RATE_UNIT = re.compile(r"(?:(?<!\w)per|/)\s*(?:k|m|b|thousands?|millions?|billions?)(?!\w)")


def _tokens_scale(text: str, spec: ProofSpec) -> bool:
    """E3: a note of scale, a multiplier or a legend, and nothing else of ``_tokens_refuses``.
    Another unit, a rate, a price or a qualifier in another column's cell, in the header's
    first cell, or above or below the table is that place's own matter; so is the unit of a
    rate (F1)."""
    folded = _RATE_UNIT.sub(" ", fold(text or ""))
    return _scale_note(folded) or _LEGEND.search(folded) is not None


def _tokens_candidates(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                       ctx: Context) -> tuple[set[int], set[int], set[str]] | None:
    """Shared clause scan for ``tokens@1``: returns ``(full, short, marks)``, or ``None`` when
    a note of scale or conflicting label cell refuses the whole line/row."""
    folded = _without_names(fold(text or ""), ctx)
    head = _without_names(fold(header_cell or ""), ctx)
    first = _first_cell(line, ctx)
    if _scale_note(folded) or _scale_note(head) or _scale_note(first):
        return None
    # On a row, the label may stand over the value's column or in the row's first cell.
    context = False
    if line.kind == "row":
        if _own_labels(head, spec) or _is_bare_context_header(header_cell, spec):
            if _other_size_label(head, spec) or _other_size_label(first, spec):
                return None
            context = True
        elif _own_labels(first, spec) and not _A_DIGIT.search(first) \
                and not _other_size_label(first, spec):
            for cell in line.cells[1:]:
                cell = _without_names(fold(cell), ctx)
                if not _A_DIGIT.search(cell) \
                        and (_own_labels(cell, spec) or _other_size_label(cell, spec)):
                    return None  # two label cells: which value is whose
            context = True
    full: set[int] = set()
    short: set[int] = set()
    marks: set[str] = set()
    for start, end in _cuts(folded, commas="digits"):
        clause = folded[start:end]
        if not context and not _own_labels(clause, spec):
            continue  # a clause with no whole label of this fact says nothing of it (B14)
        if _other_size_label(clause, spec) or _RATE.search(clause):
            marks.add("no_proof")
            continue  # another fact's clause, or a rate or a price
        retired = _DENY.search(clause) is not None or _RETIRED.search(clause) is not None \
            or _FUTURE.search(clause) is not None
        for m in _SIZE.finditer(folded, start, end):
            kind, value, abbreviated = _size(folded, m, end, spec)
            if kind == "year":
                continue
            if kind != "value" or retired:
                marks.add("cannot_tell" if retired else kind)
                continue
            assert value is not None
            (short if abbreviated else full).add(value)
    return full, short, marks


def _tokens_reading(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                    ctx: Context) -> tuple[str, JsonValue]:
    """R1. Candidates are the numbers in a clause that holds a label of this fact, or, on a row,
    in the value's cell when the header cell above it or the row's first cell holds the label.
    A note of scale anywhere refuses (B8); each number is then read or set aside (B1). One
    distinct full number left wins when every abbreviation agrees with it within 5%; else one
    distinct abbreviated value; else ``cannot_tell``; none, ``no_proof``."""
    scanned = _tokens_candidates(line, text, header_cell, spec, ctx)
    if scanned is None:
        return ("cannot_tell", None)
    full, short, marks = scanned
    if len(full) > 1 or len(short) > 1 and not full:
        return ("cannot_tell", None)
    if full:
        value = next(iter(full))
        if any(abs(value - a) > 0.05 * a for a in short):
            return ("cannot_tell", None)
        return ("value", value)
    if short:
        return ("value", next(iter(short)))
    return ("cannot_tell" if "cannot_tell" in marks else "no_proof", None)


#: B11: the words a size text may hold besides labels, names and its one value.
TOKENS_NEUTRAL = ("the", "a", "an", "is", "are", "has", "have", "of", "with", "and", "this", "it",
                  "its", "model", "supports", "support", "limit", "size", "length", "token",
                  "tokens")
_SIZE_FORM = (r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+(?:\.[0-9]+)?)"
              r"(?:[km](?![\w])|\s(?:thousand|million)(?![\w]))?")
_TOKEN_WORD = r"(?:\s*-?\s*tokens?(?![\w]))?"
_NO_SIGN = r"(?<![\w.,\-−])"
#: One value as R1 reads it, with its token word, after "up to", "maximum", "max" or "at most".
_ONE_SIZE = re.compile(rf"(?:(?<![\w])(?:up\s+to|maximum|max|at\s+most)\s+)?{_NO_SIGN}"
                       rf"({_SIZE_FORM}){_TOKEN_WORD}(?![\w]|[.,][0-9])")
#: The one double form: an abbreviation and a full number, the second in brackets (B11).
_TWO_SIZES = re.compile(rf"(?:(?<![\w])(?:up\s+to|maximum|max|at\s+most)\s+)?{_NO_SIGN}"
                        rf"({_SIZE_FORM}){_TOKEN_WORD}\s*\(\s*({_SIZE_FORM}){_TOKEN_WORD}\s*\)")


_SIZE_PRINTED = re.compile(r"([0-9,]+(?:\.[0-9]+)?)\s?(k|m|thousand|million)?")


def _size_value(form: str) -> tuple[int, bool] | None:
    """A value as printed, read as R1 reads it: (tokens, abbreviated), or ``None``."""
    from decimal import Decimal

    m = _SIZE_PRINTED.fullmatch(form)
    if m is None:
        return None
    number, scale = m.group(1), m.group(2)
    if len(number) > 24:
        return None  # far past any size, and past int()'s digit limit
    if scale is None:
        return (int(number.replace(",", "")), False) if "." not in number else None
    if "," in number:
        return None
    exact = Decimal(number) * {"k": 1000, "thousand": 1000, "m": 10**6, "million": 10**6}[scale]
    return (int(exact), True) if exact == exact.to_integral_value() else None


def _other_labels(spec: ProofSpec) -> tuple[str, ...]:
    """The other size fact's labels (B11, 4)."""
    return tuple(label for label in CONTEXT_LABELS + OUTPUT_LABELS if label not in spec.labels)


@functools.lru_cache(maxsize=16)
def _other_size(others: tuple[str, ...]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """B11, 4: a size beside the other size fact's label, the label first and then after it."""
    label = r"(?<![\w])(?:" + "|".join(r"\s+".join(map(re.escape, o.split()))
                                       for o in sorted(others, key=len, reverse=True)) \
        + r")(?![\w])"
    size = _ONE_SIZE.pattern
    return (re.compile(rf"{label}(?:\s*:\s*|\s+(?:of|is)\s+|\s+){size}"),
            re.compile(rf"{size}\s+{label}"))


def _tokens_known(text: str, value: int, spec: ProofSpec, ctx: Context, where: str) -> bool:
    """B10, B11 for ``tokens@1``. ``where`` is "text" (exactly one value of this fact, the one
    read), "first" (at most one, the one read) or "header" (none; header words are known)."""
    if len(text) > 4 * MAX_QUOTE_CHARS:
        return False
    k = _Known(text, ctx)
    before, after = _other_size(_other_labels(spec))
    k.take_all(before)  # "max output 64K"
    k.take_all(after)   # "64K max output"
    seen = []
    for m in k.take_all(_TWO_SIZES):
        a, b = _size_value(m.group(1)), _size_value(m.group(2))
        if a is None or b is None or a[1] == b[1]:
            return False
        full, short = (a, b) if b[1] else (b, a)
        if abs(full[0] - short[0]) > 0.05 * short[0]:
            return False
        seen.append(full[0])
    for m in k.take_all(_ONE_SIZE):
        read = _size_value(m.group(1))
        seen.append(None if read is None else read[0])
    wanted = {"text": 1, "first": len(seen) and 1, "header": 0}[where]
    if len(seen) != wanted or any(v != value for v in seen):
        return False  # any other digit, a second copy, or a value that is not the one read
    k.take_words(spec.labels)  # the fact's own labels; a parameter name joined by "_" is not one
    if where == "header" and _is_bare_context_header(text, spec):
        k.take_words(("context",))
    k.take_words(TOKENS_NEUTRAL + (HEADER_WORDS if where == "header" else ()))
    return k.whole()


def _tokens_read(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                 ctx: Context) -> tuple[str, JsonValue]:
    """R1 (``_tokens_reading``), then the gate: the value stands only when the text, the header
    cell over it and the row's first cell hold nothing the rule does not know (B10, B11)."""
    result, value = _tokens_reading(line, text, header_cell, spec, ctx)
    if result != "value":
        return (result, value)
    if line.kind == "heading":
        return ("no_proof", None)  # B15, 3: a heading states no value
    if not _tokens_known(fold(text or ""), value, spec, ctx, "text"):
        return ("cannot_tell", None)
    if any(not _tokens_known(cell, value, spec, ctx, where)
           for where, cell in _row_cells(line, header_cell)):
        return ("cannot_tell", None)
    if not _year_placed(line, fold(text or ""), value, header_cell, spec):
        return ("cannot_tell", None)
    return (result, value)


@functools.lru_cache(maxsize=64)
def _year_patterns(labels: tuple[str, ...], value: int) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """``_year_placed``'s patterns: the number standing bare, and the number after a label with
    a ":" or a cell edge between them."""
    # B18, 1: a "," is a thousands comma only before three digits; B18, 2: "2048-token" too
    after = r"(?!\w|,[0-9]{3}(?![0-9])|\.[0-9])"
    bare = re.compile(rf"(?<![\w,.]){value}{after}(?![\s-]*tokens?(?!\w))")
    # B18, 2: a ":" or a cell edge stands between the label and the number; known parts (the
    # gate has read them) may stand between them too: "Max output tokens: up to 2048"
    placed = re.compile(rf"{_label_pattern(labels)}[^0-9:|]*[:|][^0-9]*(?<![\w,.]){value}{after}")
    return bare, placed


def _year_placed(line: Line, text: str, value: int, header_cell: str | None,
                 spec: ProofSpec) -> bool:
    """B15, 7 and B18: a number from 1900 to 2100 with no thousands comma (three digits after
    the ","), no scale and no token word after it ("2048 tokens", "2048-token") may be a year.
    It is read only when a ":" or a cell edge stands between a label and it, or as the whole
    value cell under the fact's header cell; "Context window 2026" and "Context window 2026,"
    are not."""
    if not 1900 <= value <= 2100:
        return True
    bare_value, after_label = _year_patterns(spec.labels, value)
    bare = bare_value.search(text)
    if bare is None:
        return True
    if after_label.search(text):
        return True
    rest = text[:bare.start()] + text[bare.end():]
    if _whole_cell(line, rest, header_cell, spec.labels):
        return True
    return line.kind == "row" and _ONLY_MARKS.fullmatch(rest) is not None \
        and _is_bare_context_header(header_cell, spec)


# ── yes_no@1 (R2, R3) ───────────────────────────────────────────────────────────────────

_YES = frozenset({"yes", "y", "true", "supported", "available", "enabled", "✓", "✔", "✅", "☑",
                  "full", "full support", "fully supported", "native", "generally available",
                  "included"})
_NO = frozenset({"no", "none", "false", "not supported", "unsupported", "not available",
                 "unavailable", "not offered", "no support", "not included", "✕", "×", "✗",
                 "✘", "❌"})
#: Cell values that tell nothing: a dash may mean "no data" (B2).
_UNKNOWN = frozenset({"", "-", "n/a", "na", "n.a", "tbd", "tba", "?", "unknown", "x",
                      "not applicable", "varies", "depends"})
_NO_EFFECT = re.compile(r"(?<!\w)(?:ignored|ha(?:s|ve)\s+no\s+effect|no\s+effect|not\s+used"
                        r"|unused)(?!\w)")
#: Denials that are about something else: "not only", "cannot be disabled", "no extra setup".
_HARMLESS = re.compile(r"(?<!\w)(?:not\s+only|(?:cannot|can't|can\s+not)\s+be\s+(?:disabled"
                       r"|turned\s+off|switched\s+off)|(?:no|without)\s+(?:extra|additional"
                       r"|special|separate)\s+\w+)(?!\w)")
#: R3: a thinking or reasoning that cannot be switched, or a switch that is not the caller's.
_NO_CONTROL = re.compile(r"(?<!\w)(?:always\s+(?:on|active|enabled)|permanently\s+(?:on|active"
                         r"|enabled)|(?:cannot|can't|can\s+not)\s+be\s+(?:turned\s+off|disabled"
                         r"|switched\s+off)|chat\s+app|in\s+the\s+app|web\s+search"
                         r"|switch(?:es|ing)?\s+to|model\s+decides|automatically)(?!\w)")
#: "json schema" and "response schema" in a tool or function setting are tool calling's (B2).
_SCHEMA_LABELS = ("json schema", "response schema")
_TOOL_SETTING = re.compile(r"(?<!\w)(?:tool|function)s?\s+(?:arguments?|parameters?|inputs?"
                           r"|definitions?|schemas?|calls?|calling|use)(?!\w)")
_NOT_A_PARAMETER = frozenset({"e", "g", "i", "com", "org", "net", "io", "ai", "dev", "example",
                              "www", "html", "md", "json", "yaml", "py", "js"})


_PARAMETER_WORD = re.compile(r"(?<!\w)(?:parameters?|params?)(?!\w)")
#: A request parameter's name: ``_`` or ``.`` inside it (B2, B15, 5), and its parts.
_DOTTED_NAME = re.compile(r"(?<![\w.])[a-z][a-z0-9]*(?:[_.][a-z0-9]+)+(?![\w])")
_NAME_PARTS = re.compile(r"[_.]")


@functools.lru_cache(maxsize=64)  # asked once per clause of the same sentence
def _has_parameter(sentence: str) -> bool:
    """A request parameter: a name with ``_`` or ``.`` inside it, or the word "parameter"."""
    if _PARAMETER_WORD.search(sentence):
        return True
    return any(not set(_NAME_PARTS.split(m.group())) & _NOT_A_PARAMETER
               for m in _DOTTED_NAME.finditer(sentence))


def _feature_hits(clause: str, sentence: str, spec: ProofSpec) -> list[tuple[int, int, str]]:
    """Where ``clause`` (folded, ``_`` and ``-`` read as spaces) names the feature."""
    hits = _spans(clause, spec.labels)
    if _TOOL_SETTING.search(clause):
        hits = [h for h in hits if h[2] not in _SCHEMA_LABELS]
    if _convention(spec, "thinking_switch@1") and _has_parameter(sentence):
        hits += _spans(clause, THINKING_SWITCH)
    return hits


def _names_feature(text: str, spec: ProofSpec) -> bool:
    folded = fold(text or "")
    return any(_feature_hits(_joined(folded[s:e]), folded[s:e], spec)
               for s, e in _sentences(folded))


_TRAILING_NOTE = re.compile(r"\s*\([^)]*\)\s*$")
_LEVEL_PARTS = re.compile(r"[\s,/]+|(?<!\w)(?:or|and)(?!\w)")


def _cell_value(value: str, spec: ProofSpec) -> str | bool:
    """A value cell, or the words right after the feature's name: True, False or
    "cannot_tell"."""
    from decision.verify import EFFORT_LEVELS, _feature_cell

    plain = value.replace("**", "").replace("`", "").strip()
    if _FUTURE.search(plain) or _NO_EFFECT.search(plain):
        return "cannot_tell"
    unnoted = _TRAILING_NOTE.sub("", plain).strip()  # "Yes (beta)" is a yes
    plain = (unnoted or plain).rstrip(".").strip()
    if plain in _UNKNOWN:
        return "cannot_tell"
    if plain in _NO:
        return False
    if _feature_cell(plain) != "supported":
        return "cannot_tell"  # partial, or a word the helper reads as no that is not a denial
    if plain in _YES:
        return True
    words = [w for w in _LEVEL_PARTS.split(plain) if w]
    if _convention(spec, "thinking_switch@1") and words \
            and all(w in EFFORT_LEVELS for w in words):
        return True  # "Effort level: low": the levels of an effort control
    return "cannot_tell"


#: The words right after the feature's name, after a ":", a "=" or a dash.
_TAIL = re.compile(r"\s*(?::|=|\s-\s)\s*(.*)$")


def _clause_says(clause: str, sentence: str, spec: ProofSpec) -> str | bool:
    """What one clause that names the feature says of it (B2): True, False, "cannot_tell", or
    "no_proof" for a thinking that no caller switches."""
    from decision.verify import _clause_state

    if _convention(spec, "thinking_switch@1") and _NO_CONTROL.search(sentence):
        return "no_proof"
    if _FUTURE.search(clause) or _NO_EFFECT.search(clause):
        return "cannot_tell"
    denials = len(_DENY.findall(_blank(clause, [m.span() for m in _HARMLESS.finditer(clause)])))
    if denials > 1:
        return "cannot_tell"  # "does not not support"
    joined = _joined(clause)
    hits = _feature_hits(joined, sentence, spec)
    start, end, label = min(hits, key=lambda h: (h[0], h[0] - h[1]))  # earliest, then longest
    tail = _TAIL.match(clause, end)
    if tail is not None:
        return _cell_value(tail.group(1), spec)
    # verify's helper takes the first place a label stands: earlier stretches are blanked.
    state = _clause_state(joined[:start].replace(label, " " * len(label)) + joined[start:],
                          [label], [label])
    if state == "not supported":
        return False
    if state != "supported" or denials:
        return "cannot_tell"  # partial, or a denial the helper did not bind to the feature
    return True


def _combine(states: list) -> tuple[str, JsonValue]:
    if not states:
        return ("no_proof", None)
    if all(s is True for s in states):
        return ("value", True)
    if all(s is False for s in states):
        return ("value", False)
    if all(s == "no_proof" for s in states):
        return ("no_proof", None)
    return ("cannot_tell", None)


_BRACKETED = re.compile(r"\([^)]*\)")
_ONLY_BRACKETS = re.compile(r"[\s.()\[\]]*")


def _yes_no_prose(text: str, spec: ProofSpec) -> tuple[str, JsonValue]:
    states: list = []
    for s0, e0 in _sentences(text):
        sentence = text[s0:e0]
        for start, end in _cuts(sentence):
            clause = sentence[start:end]
            hits = _feature_hits(_joined(clause), sentence, spec)
            rest = _BRACKETED.sub(" ", _blank(clause, hits))
            if hits and not _ONLY_BRACKETS.fullmatch(rest):
                states.append(_clause_says(clause, sentence, spec))  # a name alone says nothing
    return _combine(states)


def _yes_no_about(quote: str, header_cell: str | None, spec: ProofSpec) -> bool:
    return _names_feature(quote, spec) or _names_feature(header_cell or "", spec)


_COLON_EQUALS = re.compile(r"[:=]")


def _yes_no_reading(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                    ctx: Context) -> tuple[str, JsonValue]:
    """R2 (and R3 for a block that names it). A row is read as a row: the feature named by the
    header cell over the value or by the row's first cell, the value in the value's cell. Prose
    is read clause by clause; a clause that does not name the feature says nothing."""
    folded = _without_names(fold(text or ""), ctx)
    if line.kind == "row" and not _names_feature(folded, spec):
        if header_cell is not None:
            if _names_feature(header_cell, spec) or _names_feature(_first_cell(line, ctx), spec):
                return _combine([_cell_value(folded, spec)])
            return ("no_proof", None)
    if line.kind == "row" and (header_cell is None or " | " in folded):
        parts = folded.split(" | ")
        named = [i for i, part in enumerate(parts) if _names_feature(part, spec)]
        if len(named) == 1:
            label_cell = parts[named[0]]
            values = [p for p in parts[named[0] + 1:] if p.strip()]
            if values:
                own = _yes_no_prose(label_cell, spec) if _COLON_EQUALS.search(label_cell) \
                    else None
                states = [_cell_value(v, spec) for v in values]
                if own is not None:
                    states.append(own[1] if own[0] == "value" else own[0])
                return _combine(states)
        elif len(named) > 1:
            return ("cannot_tell", None)
    return _yes_no_prose(folded, spec)


#: B11: the value words. Naming a feature is not one, so it is never a yes.
YES_WORDS = ("yes", "supported", "supports", "available", "enabled", "✓", "✔", "✅", "☑")
NO_WORDS = ("✕", "×", "✗", "✘", "no", "none", "not supported", "unsupported", "not available",
            "does not support", "doesn't support", "do not support", "is not supported",
            "isn't supported", "are not supported")
YES_NO_NEUTRAL = ("the", "a", "an", "is", "are", "this", "it", "model", "also")
#: R3: the levels of an effort control, and the words of a switch (B11, 6).
EFFORT_LEVEL_WORDS = ("low", "medium", "high", "minimal", "xhigh", "max", "auto", "on", "off")
SWITCH_WORDS = ("set", "to", "true", "false", "enable", "enabled", "disable", "disabled", "turn",
                "turns", "on", "off", "thinking", "reasoning", "parameter", "use", "or", "and",
                "controls", "control")
_LEVEL = r"(?:" + "|".join(EFFORT_LEVEL_WORDS) + r")"
_LEVELS = re.compile(rf"(?<![\w]){_LEVEL}(?:(?:\s*[,/]\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+)"
                     rf"{_LEVEL})+(?![\w])")


#: The parts a request parameter of a thinking switch is made of (B15, 5).
PARAMETER_PARTS = ("enable", "enabled", "disable", "thinking", "think", "reasoning", "effort",
                   "budget", "tokens", "max", "type", "mode", "level", "extended", "config")


def _switch_parameters(text: str) -> list[tuple[int, int]]:
    """Request parameters of a thinking switch (B15, 5): a name with ``_`` or ``.`` inside it,
    every part of which is one of ``PARAMETER_PARTS``, one of them thinking, think, reasoning or
    effort, and whose part "tokens" stands only beside budget or max."""
    out = []
    for m in _DOTTED_NAME.finditer(text):
        parts = _NAME_PARTS.split(m.group())
        if not set(parts) & {"thinking", "think", "reasoning", "effort"} \
                or not set(parts) <= set(PARAMETER_PARTS):
            continue
        if any(p == "tokens" and not {parts[i - 1] if i else "", parts[i + 1]
                                      if i + 1 < len(parts) else ""} & {"budget", "max"}
               for i, p in enumerate(parts)):
            continue
        out.append(m.span())
    return out


def _yes_no_known(text: str, spec: ProofSpec, ctx: Context, where: str,
                  cell_names: bool = False) -> tuple[bool, set[str]]:
    """B10, B11 for ``yes_no@1``: whether the text is known whole, and the kinds of value it
    states ("yes", "no"). ``cell_names``: a cell of the row names the feature, so levels may
    stand alone in this text."""
    if len(text) > 4 * MAX_QUOTE_CHARS:
        return (False, set())
    k = _Known(text, ctx)
    kinds: set[str] = set()
    effort = _convention(spec, "thinking_switch@1")
    switch = False
    if effort:
        params = _switch_parameters(k.work)
        named = [(s, e) for s, e, _ in _spans(k.joined(), spec.labels + THINKING_SWITCH)
                 if not any(s < pe and ps < e for ps, pe in params)]
        switch = bool(params and named)
        if switch:
            for start, end in params:
                k.take(start, end)
            kinds.add("yes")
    labels = _spans(k.joined(), spec.labels + (THINKING_SWITCH if switch else ()))
    for start, end, _ in sorted(labels, key=lambda h: (h[0] - h[1], h[0])):
        if _TAKEN not in k.work[start:end]:
            k.take(start, end)
    if effort:
        for m in _LEVELS.finditer(k.work):
            before = k.work[:m.start()].rstrip(" \t:-|")
            if (before.endswith(_TAKEN) and any(e == len(before) for _, e, _ in labels)) \
                    or (where == "text" and cell_names and not before.strip(_TAKEN + " |")):
                k.take(*m.span())
                kinds.add("yes")
        if switch:
            k.take_words(SWITCH_WORDS)
    if where != "header":
        if k.take_words(NO_WORDS):
            kinds.add("no")
        if k.take_words(YES_WORDS):
            kinds.add("yes")
    k.take_words(YES_NO_NEUTRAL + (HEADER_WORDS if where == "header" else ()))
    return (k.whole(), kinds)


_NONE = re.compile(r"(?<!\w)none(?!\w)")


def _yes_no_read(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                 ctx: Context) -> tuple[str, JsonValue]:
    """R2, R3 (``_yes_no_reading``), then the gate (B10, B11): the text and the row's cells known
    whole, and at least one value word of the kind read. None: ``no_proof``. For a fact whose
    block names R3, a no read from a text that holds the word "none" is ``cannot_tell`` (G5):
    "none" may be a level of the control. G5 is asked of the quote: on a line or a row that
    is read for a second value (``ctx.other``), "none" is read as a no."""
    result, value = _yes_no_reading(line, text, header_cell, spec, ctx)
    if result != "value":
        return (result, value)
    if line.kind == "heading":
        return ("no_proof", None)  # B15, 3: a heading states no value
    kind = "yes" if value else "no"
    cells = _row_cells(line, header_cell)
    cell_names = any(_names_feature(cell, spec) for _, cell in cells)
    whole, kinds = _yes_no_known(fold(text or ""), spec, ctx, "text", cell_names)
    if not whole:
        return ("cannot_tell", None)
    if not kinds:
        return ("no_proof", None)  # the text only names the feature
    if kinds != {kind}:
        return ("cannot_tell", None)
    for where, cell in cells:
        whole, kinds = _yes_no_known(cell, spec, ctx, where)
        if not whole or kinds - {kind}:
            return ("cannot_tell", None)
    if value is False and not ctx.other and _convention(spec, "thinking_switch@1") \
            and _NONE.search(fold(text or "")) is not None:
        return ("cannot_tell", None)  # G5: asked of the quote
    return (result, value)


# ── date@1 (R4) ─────────────────────────────────────────────────────────────────────────

_ISO_DAY = re.compile(r"(?<![\w.-])([0-9]{4})([-/])([0-9]{2})\2([0-9]{2})(?![\w/-]|\.[0-9])")
#: Numeric days whose order cannot be told ("03/05/2026", "05.03.2026").
_AMBIGUOUS_DAY = re.compile(r"(?<![\w./-])[0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4}"
                            r"(?![\w/-]|\.[0-9])")
_MONTH_DAY = re.compile(rf"(?<![\w-])({_MONTH})\.?\s+([0-9]{{1,2}})(?:st|nd|rd|th)?"
                        r"(?![0-9]|\.[0-9]|[a-z])(?:,?\s+([0-9]{4})(?![0-9]))?")
_DAY_MONTH = re.compile(rf"(?<![\w.-])([0-9]{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\.?(?![a-z])"
                        r"(?:,?\s+([0-9]{4})(?![0-9]))?")
_YEAR = re.compile(r"(?<![0-9])[0-9]{4}(?![0-9])")
#: A negation or a plan beside the release wording (B4).
_NOT_RELEASED = re.compile(_DENY.pattern + "|" + _PLAN.pattern)


def _heading_year(heading: str | None) -> int | None:
    """The one year from 2015 to 2100 that the heading holds, when the heading holds nothing
    else but ``HEADING_YEAR_WORDS`` (B11): "2026 plans" and "Widget 2026 edition" give none."""
    folded = fold(heading or "")
    if len(folded) > 4 * MAX_QUOTE_CHARS:
        return None  # refused whole, never cut (B16)
    k = _Known(folded)
    years = [int(m.group()) for m in k.take_all(_YEAR)]
    k.take_words(HEADING_YEAR_WORDS)
    if len(years) != 1 or not 2015 <= years[0] <= 2100 or not k.whole():
        return None
    return years[0]


def _days(text: str, year: int | None) -> tuple[list[tuple[int, str]], bool, bool]:
    """The days in ``text`` as (position, ISO day); whether a day could not be read (an order
    that cannot be told, a date that does not parse); whether a day had no year to take."""
    from decision.verify import _parse_date

    found, unreadable, yearless = [], False, False
    for m in _ISO_DAY.finditer(text):
        day = _parse_date(f"{m[1]}-{m[3]}-{m[4]}")
        unreadable = unreadable or day is None
        found += [(m.start(), day.isoformat())] if day else []
    text = _blank(text, [m.span() for m in _ISO_DAY.finditer(text)])
    if _AMBIGUOUS_DAY.search(text):
        unreadable = True
    for pattern, month_at, day_at in ((_MONTH_DAY, 1, 2), (_DAY_MONTH, 2, 1)):
        for m in pattern.finditer(text):
            given = int(m[3]) if m[3] else year
            if given is None:
                yearless = True
                continue
            day = _parse_date(f"{m[month_at][:3]} {int(m[day_at])}, {given}")
            unreadable = unreadable or day is None
            found += [(m.start(), day.isoformat())] if day else []
        text = _blank(text, [m.span() for m in pattern.finditer(text)])
    return found, unreadable, yearless


def _date_about(quote: str, header_cell: str | None, spec: ProofSpec) -> bool:
    if _convention(spec, "lab_release_date@1"):
        return has_label(quote, spec.labels)  # R4: release wording in the quote itself
    return has_label(quote, spec.labels) or has_label(header_cell, spec.labels)


def _date_reading(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                  ctx: Context) -> tuple[str, JsonValue]:
    """R4 (for a block that names it): only on the lab's own page. Exactly one distinct full
    day, in a sentence that holds the fact's wording and no negation or plan; a month and day
    take the one year of the bound heading (``ctx.heading``). On a table row whose first cell
    holds the fact's wording (and no date, negation or plan), the value cell may hold the day
    alone. Two days, or a day that cannot be read: ``cannot_tell``. None, or a month with no
    day: ``no_proof``."""
    if _convention(spec, "lab_release_date@1") and ctx.lab_source is not True:
        return ("no_proof", None)
    year = _heading_year(ctx.heading)
    folded = _without_names(fold(text or ""), ctx)
    found, unreadable, yearless = _days(folded, year)
    days = {day for _, day in found}
    if unreadable or len(days) > 1 or (days and yearless):
        return ("cannot_tell", None)
    if not days:
        return ("no_proof", None)
    worded = False
    for start, end in _sentences(folded):
        sentence = folded[start:end]
        if not has_label(sentence, spec.labels):
            continue
        if _NOT_RELEASED.search(sentence):
            return ("cannot_tell", None)
        worded = worded or any(start <= at < end for at, _ in found)
    if not worded and line.kind == "row":
        first = _first_cell(line, ctx)
        if has_label(first, spec.labels):
            first_found, first_unreadable, first_yearless = _days(first, year)
            if first_found or first_unreadable or first_yearless \
                    or _NOT_RELEASED.search(first) or _NOT_RELEASED.search(folded):
                return ("cannot_tell", None)
            worded = True
    return ("value", days.pop()) if worded else ("no_proof", None)


#: B11: the words a release text may hold besides its wording, names and its one date.
DATE_NEUTRAL = ("the", "a", "was", "is", "on", "we", "to", "this", "it", "model", "date")
#: B11: the words a heading may hold beside the year it gives a day.
HEADING_YEAR_WORDS = ("updates", "changelog", "releases", "release notes", "news", "archive")


def _date_known(text: str, value: str, spec: ProofSpec, ctx: Context, where: str) -> bool:
    """B10, B11 for ``date@1``: exactly one date in the text (at most one in a cell), the one
    read; the fact's wording, this model's names and the neutral words; nothing else."""
    from decision.verify import _parse_date

    if len(text) > 4 * MAX_QUOTE_CHARS:
        return False
    k = _Known(text, ctx)
    year = _heading_year(ctx.heading)
    seen = []
    for m in k.take_all(_ISO_DAY):
        day = _parse_date(f"{m[1]}-{m[3]}-{m[4]}")
        seen.append(day.isoformat() if day else None)
    for pattern, month_at, day_at in ((_MONTH_DAY, 1, 2), (_DAY_MONTH, 2, 1)):
        for m in k.take_all(pattern):
            given = int(m[3]) if m[3] else year
            day = None if given is None else _parse_date(
                f"{m[month_at][:3]} {int(m[day_at])}, {given}")
            seen.append(day.isoformat() if day else None)
    wanted = {"text": 1, "first": len(seen) and 1, "header": 0}[where]
    if len(seen) != wanted or any(v != value for v in seen):
        return False
    k.take_words(spec.labels)
    k.take_words(("to the api",))  # B15, 6: "api" is known only here
    k.take_words(DATE_NEUTRAL + (HEADER_WORDS if where == "header" else ()))
    return k.whole()


def _date_read(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
               ctx: Context) -> tuple[str, JsonValue]:
    """R4 (``_date_reading``), then the gate (B10, B11)."""
    result, value = _date_reading(line, text, header_cell, spec, ctx)
    if result != "value":
        return (result, value)
    if line.kind == "heading":
        return ("no_proof", None)  # B15, 3: a heading states no value
    if not _date_known(fold(text or ""), value, spec, ctx, "text") or any(
            not _date_known(cell, value, spec, ctx, where)
            for where, cell in _row_cells(line, header_cell)):
        return ("cannot_tell", None)
    return (result, value)


# ── set@1 ───────────────────────────────────────────────────────────────────────────────

_ARROW = re.compile(r"\s*(?:→|(?<![<-])->(?!>))\s*")
_ARROW_INPUT_LABEL = ("input", "inputs")
_ARROW_OUTPUT_LABEL = ("output", "outputs")
_MODALITY_LABEL = ("modality", "modalities")
_ARROW_LABEL_WORDS = (
    _ARROW_INPUT_LABEL + _ARROW_OUTPUT_LABEL + _MODALITY_LABEL
    + ("and", "the", "a", "an", "this", "it", "model", "types", "type",
       "supported", "supports", "support"))
_ARROW_LABEL_JOIN = re.compile(r"\s*[/&]\s*")
#: Known value words for the opposite side of an arrow modality pair (kept equal to
#: ``registry/facets.yaml`` by ``tests/test_proof_rules.py``).
_ARROW_INPUT_VALUES = ("text", "image", "images", "vision", "audio", "speech", "video",
                       "pdf", "pdfs", "document", "documents", "structured data", "tabular data")
_ARROW_OUTPUT_VALUES = ("text", "image", "images", "audio", "speech", "video",
                        "embedding", "embeddings", "vector", "vectors",
                        "score", "scores", "relevance score",
                        "label", "labels", "class label",
                        "action", "actions", "computer use")


def _set_direction(spec: ProofSpec) -> str | None:
    """Whether ``spec`` is the input or output direction of ``set@1``, or ``None``."""
    mine = set(spec.io)
    is_in = bool(mine & set(INPUT_WORDS))
    is_out = bool(mine & set(OUTPUT_WORDS))
    if is_in and not is_out:
        return "input"
    if is_out and not is_in:
        return "output"
    return None


def _arrow_label_direction_ok(folded: str) -> bool:
    """``folded`` is an unambiguous combined modality label (either "input" before "output",
    including "input → output", or bare "modality"/"modalities" with neither direction)."""
    arrows = list(_ARROW.finditer(folded))
    if arrows:
        if len(arrows) != 1:
            return False
        left, right = folded[:arrows[0].start()], folded[arrows[0].end():]
        return bool(_spans(left, _ARROW_INPUT_LABEL)) \
            and not _spans(left, _ARROW_OUTPUT_LABEL) \
            and bool(_spans(right, _ARROW_OUTPUT_LABEL)) \
            and not _spans(right, _ARROW_INPUT_LABEL)
    ins = _spans(folded, _ARROW_INPUT_LABEL)
    outs = _spans(folded, _ARROW_OUTPUT_LABEL)
    mods = _spans(folded, _MODALITY_LABEL)
    if ins and outs:
        return max(e for _, e, _ in ins) <= min(s for s, _, _ in outs)
    return bool(mods) and not ins and not outs


def _arrow_label_ok(text: str | None, ctx: Context | None, *, is_header: bool = False) -> bool:
    """A combined input→output modality label with nothing unknown beside it."""
    if not text:
        return False
    folded = fold(text)
    if len(folded) > 4 * MAX_QUOTE_CHARS or not _arrow_label_direction_ok(folded):
        return False
    cleaned = _ARROW.sub(" ", folded)
    if _spans(cleaned, _ARROW_INPUT_LABEL) and _spans(cleaned, _ARROW_OUTPUT_LABEL):
        cleaned = _ARROW_LABEL_JOIN.sub(" ", cleaned)
    k = _Known(cleaned, ctx)
    k.take_words(_ARROW_LABEL_WORDS + (HEADER_WORDS if is_header else ()))
    return k.whole()


def _arrow_other_side_ok(text: str, words: tuple[str, ...]) -> bool:
    """The opposite side of an arrow modality pair holds only known modality words, separators
    and marks."""
    hits: list[tuple[int, int]] = []
    for phrase in words:
        pattern = _whole(tuple(fold(phrase).split()), r"[\w-]")
        hits += [(m.start(), m.end()) for m in pattern.finditer(text)]
    chosen: list[tuple[int, int]] = []
    for start, end in sorted(hits, key=lambda h: (h[0] - h[1], h[0])):
        if not any(start < e and s < end for s, e in chosen):
            chosen.append((start, end))
    chosen.sort()
    if not chosen or _ONLY_MARKS.fullmatch(text[:chosen[0][0]]) is None \
            or _ONLY_MARKS.fullmatch(text[chosen[-1][1]:]) is None:
        return False
    return all(_PARTED.fullmatch(text, a_end, b_start) is not None
               for (_, a_end), (b_start, _) in zip(chosen, chosen[1:]))


def _has_arrow_modality(quote: str | None, header_cell: str | None) -> bool:
    """``quote`` states arrow-delimited modalities under an explicit combined modality label."""
    folded = fold(quote or "")
    if not _ARROW.search(folded):
        return False
    if header_cell and _arrow_label_direction_ok(fold(header_cell)):
        return True
    parting = _PARTING_MARK.search(folded) or _PARTING_VERB.search(folded)
    if parting is not None:
        return _ARROW.search(folded[parting.end():]) is not None \
            and _arrow_label_direction_ok(folded[:parting.start()])
    return False


def _arrow_set_reading(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                       ctx: Context) -> tuple[str, JsonValue] | None:
    """Read an unambiguous ``<inputs> → <outputs>`` (or ``->``) modality statement, returning
    ``None`` when ``text`` holds no arrow in its value part."""
    import json

    folded = fold(text or "")
    if len(folded) > 4 * MAX_QUOTE_CHARS:
        return None
    parting = _PARTING_MARK.search(folded) or _PARTING_VERB.search(folded)
    if parting is not None:
        label_text = folded[:parting.start()]
        value_text = folded[parting.end():]
        label_is_header = False
    else:
        value_text = folded
        head = fold(header_cell or "")
        if line.kind == "row" and _arrow_label_ok(head, ctx, is_header=True):
            label_text = head
            label_is_header = True
        elif line.kind == "row" and line.cells and (
                not head or _is_kv_value_header(head) or _Known(head, ctx).whole()):
            label_text = fold(line.cells[0])
            label_is_header = False
        else:
            label_text = ""
            label_is_header = False
    arrows = list(_ARROW.finditer(value_text))
    if not arrows:
        return None
    if len(arrows) != 1 or not _arrow_label_ok(label_text, ctx, is_header=label_is_header):
        return ("cannot_tell", None)
    lhs = value_text[:arrows[0].start()].strip()
    rhs = value_text[arrows[0].end():].strip()
    if not lhs or not rhs:
        return ("cannot_tell", None)
    direction = _set_direction(spec)
    if direction is None:
        return ("cannot_tell", None)
    for side in (lhs, rhs):
        if _DENY.search(side) or _FUTURE.search(side) \
                or _spans(side, spec.kind_labels, hyphen_binds=True):
            return ("cannot_tell", None)
    own_side, other_side = (lhs, rhs) if direction == "input" else (rhs, lhs)
    other_words = _ARROW_OUTPUT_VALUES if direction == "input" else _ARROW_INPUT_VALUES
    if not _set_right(own_side, spec) or not _arrow_other_side_ok(other_side, other_words):
        return ("cannot_tell", None)
    found = {v for _, _, v in _set_hits(own_side, spec)}
    if not found:
        return ("no_proof", None)
    return ("value", sorted(found, key=lambda v: json.dumps(v, sort_keys=True)))


def _arrow_cell_ok(cell: str, where: str, ctx: Context) -> bool:
    """Gate check for a row's header or first cell beside an arrow-delimited modality value."""
    if where == "header":
        return _arrow_label_ok(cell, ctx, is_header=True) \
            or _is_kv_value_header(cell) or _Known(cell, ctx).whole()
    return _arrow_label_ok(cell, ctx) or _Known(cell, ctx).whole()


def _set_about(quote: str, header_cell: str | None, spec: ProofSpec) -> bool:
    return bool(_spans(fold(quote or ""), spec.io) or _spans(fold(header_cell or ""), spec.io)
                or _has_arrow_modality(quote, header_cell))


def _set_reading(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                 ctx: Context) -> tuple[str, JsonValue]:
    """Value words, as whole words, in the clauses that hold an ``io`` word of this fact's
    direction, or in the value's cell when the header cell over it or the row's first cell
    holds one (B3), or in an unambiguous ``<inputs> → <outputs>`` statement under a combined
    modality label. The other direction's words anywhere, a value word in a clause with a
    negation or about the future, a value word inside a ``kind_labels`` phrase, or a value word
    in a clause that holds no such ``io`` word: ``cannot_tell``. A list of value words is one
    clause."""
    import json

    arrow = _arrow_set_reading(line, text, header_cell, spec, ctx)
    if arrow is not None and arrow[0] == "value":
        return arrow
    folded = _without_names(fold(text or ""), ctx)
    mine = set(spec.io)
    other = {w for d in _IO_DIRECTIONS if not d & mine for w in d} - mine
    head, first = fold(header_cell or ""), _first_cell(line, ctx)
    if _spans(folded, other):
        return ("cannot_tell", None)
    context = line.kind == "row" and (
        bool(_spans(head, mine)) and not _spans(head, other)
        or bool(_spans(first, mine)) and not _spans(first, other) and not _spans(head, other))
    found, unread, read_any = set(), False, context
    for start, end in _cuts(folded, commas="none", cells=not context):
        clause = folded[start:end]
        kinds = _spans(clause, spec.kind_labels, hyphen_binds=True)
        values = {value for value, words in spec.values
                  if _spans(_blank(clause, kinds), words, hyphen_binds=True)}
        if any(_spans(clause[s:e], words, hyphen_binds=True)
               for s, e, _ in kinds for _, words in spec.values):
            return ("cannot_tell", None)  # a model-type phrase alone tells nothing
        here = context or bool(_spans(clause, mine))
        read_any = read_any or here
        if not values:
            continue
        if _DENY.search(clause) or _FUTURE.search(clause):
            return ("cannot_tell", None)  # a denial or the future beside a value word
        if here:
            found |= values
        else:
            unread = True
    if not read_any:
        return ("no_proof", None)
    if unread:
        return ("cannot_tell", None)
    if not found:
        return ("no_proof", None)
    return ("value", sorted(found, key=lambda v: json.dumps(v, sort_keys=True)))


#: B11: the words a modality text may hold besides io words, labels, names and value words.
SET_NEUTRAL = ("the", "a", "an", "is", "are", "this", "it", "model", "modalities", "modality",
               "types", "type", "supported", "supports", "support")
#: What parts one value word from the next (B11): ",", "and", "&", "/", "+" or "or".
_PARTED = re.compile(r"\s*(?:,\s*(?:(?:and|or)\s+)?|(?:and|or)\s+|[&/+]\s*)")


def _set_hits(text: str, spec: ProofSpec) -> list[tuple[int, int, object]]:
    """The value words in ``text``, longest first where they overlap, in order."""
    hits = []
    for found, words in spec.values:
        for phrase in words:
            pattern = _whole(tuple(fold(phrase).split()), r"[\w-]")
            hits += [(m.start(), m.end(), found) for m in pattern.finditer(text)]
    chosen: list[tuple[int, int, object]] = []
    for start, end, found in sorted(hits, key=lambda h: (h[0] - h[1], h[0])):
        if not any(start < e and s < end for s, e, _ in chosen):
            chosen.append((start, end, found))
    return sorted(chosen)


_PARTING_MARK = re.compile(r"[:|]")
_PARTING_VERB = re.compile(r"(?<![\w-])(?:is|are)(?![\w-])")


def _set_stated(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                ctx: Context) -> bool:
    """B15, 4 as B17 words it: the list is read only from a statement of the list. (a) The
    first ":" or cell edge in the text, or failing those the first "is" or "are", parts it in
    two: left of it a label of this fact with only labels, ``SET_NEUTRAL`` words, this model's
    names and marks; right of it only value words, what parts them, and marks. (b) Without a
    parting, the value words are the whole value cell of a row whose header cell over it holds
    a label of this fact, or whose first cell is such a left side ("Input modalities").
    "Accepts text and image input" and "Image input modalities" state no list."""
    parting = _PARTING_MARK.search(text) or _PARTING_VERB.search(text)
    if parting is not None:
        if _ARROW.search(text[parting.end():]):
            arrow = _arrow_set_reading(line, text, header_cell, spec, ctx)
            return arrow is not None and arrow[0] == "value"
        return _set_left(text[:parting.start()], spec, ctx) \
            and _set_right(text[parting.end():], spec)
    if _ARROW.search(text):
        arrow = _arrow_set_reading(line, text, header_cell, spec, ctx)
        return arrow is not None and arrow[0] == "value"
    return _set_right(text, spec) and line.kind == "row" and (
        bool(_spans(fold(header_cell or ""), spec.labels))
        or bool(line.cells) and _set_left(fold(line.cells[0]), spec, ctx))


def _set_left(text: str, spec: ProofSpec, ctx: Context) -> bool:
    """B17: a label of this fact is there, and nothing but labels, neutral words, this model's
    names and marks."""
    if not _spans(text, spec.labels):
        return False
    k = _Known(text, ctx)
    k.take_words(spec.io + spec.labels)
    k.take_words(SET_NEUTRAL)
    return k.whole()


def _set_right(text: str, spec: ProofSpec) -> bool:
    """B17: value words, what parts them, and marks; nothing else."""
    chosen = _set_hits(text, spec)
    if not chosen or _ONLY_MARKS.fullmatch(text[:chosen[0][0]]) is None \
            or _ONLY_MARKS.fullmatch(text[chosen[-1][1]:]) is None:
        return False
    return all(_PARTED.fullmatch(text, a_end, b_start) is not None
               for (_, a_end, _), (b_start, _, _) in zip(chosen, chosen[1:]))


def _set_known(text: str, value: list, spec: ProofSpec, ctx: Context, where: str) -> bool:
    """B10, B11 for ``set@1``: value words parted from each other, all of them values read; io
    words of this fact's direction, its labels, names and the neutral words; nothing else."""
    if len(text) > 4 * MAX_QUOTE_CHARS:
        return False
    k = _Known(text, ctx)
    chosen = _set_hits(k.work, spec)
    for (_, end, _), (start, _, _) in zip(chosen, chosen[1:]):
        parted = _PARTED.fullmatch(k.work, end, start)
        if parted is None:
            return False  # "image embeddings": the first word describes the second
        k.take(end, start)
    for start, end, _ in chosen:
        k.take(start, end)
    seen = [found for _, _, found in chosen]
    if where == "header" and seen:
        return False
    if any(v not in value for v in seen) or (where == "text" and set(map(str, seen))
                                            != set(map(str, value))):
        return False
    k.take_words(spec.io + spec.labels)
    k.take_words(SET_NEUTRAL + (HEADER_WORDS if where == "header" else ()))
    return k.whole()


def _set_read(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
              ctx: Context) -> tuple[str, JsonValue]:
    """B3 (``_set_reading``), then the gate (B10, B11)."""
    arrow = _arrow_set_reading(line, text, header_cell, spec, ctx)
    if arrow is not None:
        result, value = arrow
        if result != "value":
            return (result, value)
        if line.kind == "heading":
            return ("no_proof", None)  # B15, 3: a heading states no value
        if any(not _arrow_cell_ok(cell, where, ctx)
               for where, cell in _row_cells(line, header_cell)):
            return ("cannot_tell", None)
        return (result, value)
    result, value = _set_reading(line, text, header_cell, spec, ctx)
    if result != "value":
        return (result, value)
    if line.kind == "heading":
        return ("no_proof", None)  # B15, 3: a heading states no value
    if not _set_known(fold(text or ""), value, spec, ctx, "text") or any(
            not _set_known(cell, value, spec, ctx, where)
            for where, cell in _row_cells(line, header_cell)):
        return ("cannot_tell", None)
    if not _set_stated(line, fold(text or ""), header_cell, spec, ctx):
        return ("cannot_tell", None)
    return (result, value)


_TRAILING_FOOTNOTE = re.compile(r"(?:\s*[*†‡§#⁰¹²³⁴⁵⁶⁷⁸⁹]+|\s*[\(\[]\s*(?:\d+|[a-z]|[*†‡§#]+)\s*[\)\]])+\s*$")


def _read_other_via(reader: Callable[[Line, str, str | None, ProofSpec, Context],
                                     tuple[str, JsonValue]],
                    line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                    ctx: Context) -> tuple[str, JsonValue]:
    """Conflict reader for second-value scans: reads a line or row with the rule's value
    reader, and on a multi-cell row without a bound value column also reads the first two
    cells as a label/value pair."""
    row_line = dataclasses.replace(line, kind="row") if line.kind == "header" else line
    res, val = reader(row_line, text, header_cell, spec, ctx)
    if res == "value":
        return (res, val)
    if row_line.kind == "row" and header_cell is None and len(row_line.cells) > 2:
        two_cells = row_line.cells[:2]
        two = Line(" | ".join(two_cells), "row", table=row_line.table, cells=two_cells)
        res2, val2 = reader(two, two.text, None, spec, ctx)
        if res2 == "value":
            return (res2, val2)
    return (res, val)


def _tokens_read_other(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                       ctx: Context) -> tuple[str, JsonValue]:
    res, val = _read_other_via(_tokens_reading, line, text, header_cell, spec, ctx)
    if res == "value":
        return (res, val)
    row_line = dataclasses.replace(line, kind="row") if line.kind == "header" else line
    scanned = _tokens_candidates(row_line, text, header_cell, spec, ctx)
    if scanned is not None:
        full, short, _ = scanned
        in_range = sorted(
            v for v in (full | short)
            if (spec.minimum is None or v >= spec.minimum)
            and (spec.maximum is None or v <= spec.maximum))
        if len(in_range) == 1:
            return ("value", in_range[0])
        if len(in_range) > 1:
            return ("values", in_range)
    return (res, val)


def _yes_no_read_other(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                       ctx: Context) -> tuple[str, JsonValue]:
    res, val = _read_other_via(_yes_no_reading, line, text, header_cell, spec, ctx)
    if res == "value":
        return (res, val)
    cleaned = _TRAILING_FOOTNOTE.sub("", text or "").strip()
    if cleaned and cleaned != (text or "").strip():
        return _read_other_via(_yes_no_reading, line, cleaned, header_cell, spec, ctx)
    return (res, val)


def _date_read_other(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                     ctx: Context) -> tuple[str, JsonValue]:
    return _read_other_via(_date_reading, line, text, header_cell, spec, ctx)


def _set_read_other(line: Line, text: str, header_cell: str | None, spec: ProofSpec,
                    ctx: Context) -> tuple[str, JsonValue]:
    return _read_other_via(_set_reading, line, text, header_cell, spec, ctx)


RULES: Mapping[str, Rule] = MappingProxyType({
    "tokens@1": Rule(about=_tokens_about, read=_tokens_read, refuses=_tokens_refuses,
                     scale=_tokens_scale, read_other=_tokens_read_other),
    "yes_no@1": Rule(about=_yes_no_about, read=_yes_no_read, refuses=_qualified,
                     read_other=_yes_no_read_other),
    "date@1": Rule(about=_date_about, read=_date_read, refuses=_qualified,
                   read_other=_date_read_other),
    "set@1": Rule(about=_set_about, read=_set_read, refuses=_qualified,
                  read_other=_set_read_other),
})


# ── the check ───────────────────────────────────────────────────────────────────────────

#: The deepest nesting of a reader's value that is still an answer (A9).
MAX_VALUE_DEPTH = 32


def _is_json(value: object, depth: int = 0) -> bool:
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if depth >= MAX_VALUE_DEPTH:
        return False
    if isinstance(value, list):
        return all(_is_json(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json(v, depth + 1) for k, v in value.items())
    return False


def _well_formed(answer: object) -> bool:
    return isinstance(answer, Answer) \
        and (answer.quote is None or isinstance(answer.quote, str)) \
        and isinstance(answer.support, tuple) \
        and all(isinstance(s, str) for s in answer.support) \
        and _is_json(answer.value)


def shown_lines(page: PageLines) -> list[str]:
    """Each line's folded text as the reader was shown it: ``render`` cuts the page at
    ``MAX_PAGE_CHARS``, so a line past the cut is empty and the line at the cut is partial.
    A quote is on the page only within one of these (step 1); the fresh cited read
    (``scripts/fresh_cited_read.py``) takes a quote only there too."""
    out, at = [], len(f"Title: {page.title}")
    for line in page.lines:
        at += 1  # the newline before the line
        out.append(fold(line.text[:max(0, MAX_PAGE_CHARS - at)]))
        at += len(line.text)
    return out


_shown = shown_lines


def _span_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _span(role: str, index: int, folded: str, ctx: Context) -> Span:
    keep = ctx.keeps_copies is True  # A21: no other value, truthy or not, keeps a hash
    return Span(role, index + 1, len(folded), _span_hash(folded) if keep else None)


def _table_header(page: PageLines, at: int, tables: _Tables) -> int | None:
    """The nearest header line above line ``at`` in the same table."""
    table = page.lines[at].table
    if table is None:
        return None
    own = tables.lines[table]
    return next((i for i in reversed(own[:bisect.bisect_left(own, at)])
                 if page.lines[i].kind == "header"), None)


def _first_row_header(page: PageLines, at: int, ctx: Context, tables: _Tables) -> int | None:
    """In a table with no header line, its first row, when that is not line ``at`` and names a
    model: it is read as the table's header for a comparison table (A20)."""
    table = page.lines[at].table
    if page.lines[at].kind != "row" or table is None:
        return None
    own = tables.lines[table]
    if any(page.lines[i].kind == "header" for i in own):
        return None
    first = own[0]
    return first if first != at and _names_a_model(page.lines[first].text, ctx) else None


def _beside(line: Line, header_cell: str | None, column: int | None, wide_cells: set[int],
            ctx: Context) -> tuple[list[str], list[str]]:
    """The text beside a value in its row that may refuse it, model names blanked, in two
    lists. Asked in full (A18, A24): the header cell above the value's
    column; the row's first cell, when it is not the value's; every other cell outside the
    wider text that holds no digit; and, on a row with no value's column (no header stands
    over it), every cell that holds no digit, also one the quote touches. Asked for a note of
    scale only (D10 a, E3): every other cell outside the wider text, which holds a digit."""
    full = [] if header_cell is None else [_without_names(fold(header_cell), ctx)]
    scale = []
    for i, cell in enumerate(line.cells):
        text = _without_names(fold(cell), ctx)
        outside = i not in wide_cells
        if (i == 0 and outside) or ((outside or column is None)
                                    and not _DIGIT.search(text)):
            full.append(text)
        elif outside:
            scale.append(text)
    return full, scale


def _is_group_row(line: Line) -> bool:
    """A table row with a single non-empty cell (a section/group banner row inside a table)."""
    return line.kind == "row" and bool(line.cells) and bool(line.cells[0].strip()) \
        and all(not cell.strip() for cell in line.cells[1:])


def _safe_ancestor_headings(page: PageLines, heading_at: int | None, tables: _Tables,
                            shown: list[str], ctx: Context, after: frozenset[str],
                            spec: ProofSpec) -> set[str]:
    """Folded text of safe strict ancestor headings above ``heading_at``.

    Walks the enclosing heading chain strictly above ``heading_at`` (strictly decreasing heading
    level). Stops immediately on any hazardous, copied, unlisted-model, other-model,
    narrowing, status-word, or pointing-away heading (including ``heading_at`` itself), so an
    ancestor heading that names another model or sits above a different-model heading is never
    ignored."""
    if heading_at is None:
        return set()
    narrow = _NARROWING_WORDS - _label_words(spec)

    def unsafe(h_line: Line) -> bool:
        if h_line.continued or h_line.struck:
            return True
        if _copied(h_line.text, ctx) or _unlisted_name(h_line.text, ctx):
            return True
        if _points_away(h_line.text, ctx, after=after):
            return True
        folded = _without_names(fold(h_line.text), ctx)
        return bool(_spans(folded, STATUS_WORDS) or _spans(folded, narrow))

    nearest = page.lines[heading_at]
    if unsafe(nearest):
        return set()
    lowest = nearest.level if nearest.level is not None else 7
    out: set[str] = set()
    h = tables.heading_above[heading_at]
    while h is not None and lowest > 1:
        h_line = page.lines[h]
        level = h_line.level if h_line.level is not None else 7
        if level < lowest:
            if unsafe(h_line):
                break
            if shown[h]:
                out.add(shown[h])
            lowest = level
        h = tables.heading_above[h]
    return out


def _ancestor_headings(page: PageLines, heading_at: int | None, tables: _Tables) -> list[Line]:
    """The nearest heading above a line and every higher ancestor heading above it, nearest first."""
    out: list[Line] = []
    lowest: int | None = None
    h = heading_at
    while h is not None:
        line = page.lines[h]
        level = line.level if line.level is not None else 7
        if lowest is None or level < lowest:
            out.append(line)
            if not line.continued:
                lowest = level
                if level <= 1:
                    break
        h = tables.heading_above[h]
    return out


def _around(page: PageLines, at: int, header: Line | None, column: int | None,
            heading_at: int | None, tables: _Tables) -> tuple[list[str], list[str], list[str]]:
    """D10 (b), (c): more places that may hold a note about the value, in three lists. First
    (b): the first cell of the header over the row, when it does not stand above the value's
    column. Second (c): the caption of the quote's table (the text line just above the table: a
    caption is no line of its own kind); each one-cell or single-non-empty-cell group row of
    that table above the quote's row; and, for every kind of line, the nearest heading above.
    Third: wider scale-only places (higher ancestor headings, the page title, and up to two
    text lines directly above the line or its table in the same section). All three are asked
    for a note of scale; the places of (c) also for a status word (E3)."""
    line = page.lines[at]
    first_cell = []
    if header is not None and header.cells and column != 0:
        first_cell.append(header.cells[0])
    above = []
    scale_only = []
    first = at
    if line.kind == "row":
        first = at if line.table is None else tables.lines[line.table][0]
        if first > 0 and page.lines[first - 1].kind == "text":
            above.append(page.lines[first - 1].text)
        above += [page.lines[i].text for i in range(first, at) if _is_group_row(page.lines[i])]
    for step in (1, 2):
        idx = first - step
        if idx < 0:
            break
        prev = page.lines[idx]
        if prev.kind != "text" or prev.table is not None:
            break
        if step > 1 or line.kind != "row":
            scale_only.append(prev.text)
    ancestors = _ancestor_headings(page, heading_at, tables)
    if ancestors:
        above.append(ancestors[0].text)
        scale_only += [h.text for h in ancestors[1:]]
    if page.title:
        scale_only.append(page.title)
    return first_cell, above, scale_only


#: D12: a cell that holds one of these, as a whole word, denies.
_DENIES = re.compile(r"(?<!\w)(?:no|not|none|n/a|unavailable|unsupported|disabled|never)(?!\w)")
#: D14: the words the first cell of a header row may be made of, besides this model's names
#: ("id", "api" and "family" by F4). "size" is there for ``tokens@1`` only, "parameter" and
#: "parameters" for ``yes_no@1`` only.
FIRST_HEADER_WORDS = SUBJECT_WORDS + ("spec", "specs", "specification", "feature", "features",
                                      "property", "capability", "capabilities", "limit", "limits",
                                      "the", "a", "of", "id", "ids", "api", "family", "families")
#: D15: a header cell that is, whole, one of these heads a column that is there to qualify.
NOTE_HEADERS = ("notes", "note", "status", "availability", "comments", "comment", "remarks",
                "caveats", "limitations", "restrictions")
#: D15: the words a cell of such a column may be made of.
NOTE_WORDS = ("preview", "beta", "ga", "stable", "generally available", "available", "active",
              "current", "latest", "new", "yes")
#: E2: a header cell made only of these (or empty) asks whether; a "No" under it denies (D12).
STATUS_HEADERS = NOTE_HEADERS + ("supported", "available", "enabled", "included", "access", "ga",
                                 "public")
#: E3: the future and the past words of ``QUALIFIERS``. A caption, a one-cell row above or the
#: nearest heading that holds one refuses, for every rule. Not "plan" or "plans", and not the
#: words of approximation: above a table those are the page's own matter.
STATUS_WORDS = ("planned", "coming soon", "soon", "upcoming", "roadmap", "not yet", "future",
                "expected", "scheduled", "tentative", "proposed", "tbd", "tba", "tbc",
                "deprecated", "retired", "removed", "discontinued", "sunset", "legacy", "no longer",
                "previously", "formerly", "dropped", "broken", "withdrawn", "suspended", "paused",
                "end of life", "eol")


#: D14: in the first cell of the header row, and nowhere else, a slash between two words is a
#: mark ("Model / version"). It makes no word known ("Model / region").
_SLASH_BETWEEN = re.compile(r"(?<=\w)\s*/\s*(?=\w)")


def _first_header_known(cell: str, spec: ProofSpec, ctx: Context) -> bool:
    """D14: the first cell of the header row is made only of ``FIRST_HEADER_WORDS``, this
    model's names and marks, a slash between two words among them. An empty cell is."""
    known = _Known(fold(cell), ctx)
    known.take_words(FIRST_HEADER_WORDS
                     + (("parameter", "parameters") if spec.rule == "yes_no@1" else ())
                     + (("size",) if spec.rule == "tokens@1" else ()))
    known.take_all(_SLASH_BETWEEN, known.text)
    return known.whole()


def _notes_refuse(line: Line, header: Line, column: int | None) -> bool:
    """D15: a cell beside the value, under a header cell of ``NOTE_HEADERS``, holds anything but
    ``NOTE_WORDS`` and marks."""
    for i, (head, cell) in enumerate(zip(header.cells, line.cells)):
        if i != column and " ".join(_WORDS.findall(fold(head))) in NOTE_HEADERS:
            known = _Known(fold(cell))
            known.take_words(NOTE_WORDS)
            if not known.whole():
                return True
    return False


class _Words(NamedTuple):
    """The word sets one registry gives the check, built once (``_words``)."""
    labels: tuple[str, ...]   # every fact's labels
    after: frozenset[str]     # D19: what may follow this model's name in a place above
    known: frozenset[str]     # D22: what a heading or a short lead-in between may be made of


@functools.lru_cache(maxsize=8)
def _words(reg: Registry) -> _Words:
    """``after`` is ``AFTER_NAME``, ``NEUTRAL`` and the words of every fact's labels; ``known``
    is that, ``BEFORE_NAME`` and "models"."""
    labels = tuple(label for facet in reg.facets() if facet.proof is not None
                   for label in facet.proof.labels)
    after = frozenset(AFTER_NAME + NEUTRAL) | {word for label in labels
                                               for word in fold(label).split()}
    return _Words(labels, after, after | frozenset(BEFORE_NAME + ("models",)))


def _denied(line: Line, header: Line | None, column: int | None, reg: Registry,
            ctx: Context) -> bool:
    """D12: a cell beside the value denies. Asked only of a cell that is not another column's
    own value. On a row with no header: the cells after the label's and the value's (D17).
    Under a header (E2): a cell whose header cell is empty or made only of marks and
    ``STATUS_HEADERS``; never the value's own cell, a cell under a header cell that names a
    model or holds a label of a fact in the registry, or the rows' subject (D1)."""
    if header is None:
        return any(_DENIES.search(fold(cell)) is not None for cell in line.cells[2:])
    labels = _words(reg).labels
    for i, (head, cell) in enumerate(zip(header.cells, line.cells)):
        if i == column or has_label(head, labels) \
                or (i == 0 and has_label(head, SUBJECT_WORDS)) \
                or not all(word in STATUS_HEADERS for word in _WORDS.findall(fold(head))) \
                or _names_a_model(head, ctx):
            continue
        if _DENIES.search(fold(cell)) is not None:
            return True
    return False


@functools.lru_cache(maxsize=64)
def _spec_words(spec: ProofSpec) -> tuple[frozenset[str], frozenset[str]]:
    """Facet-scoped word sets for a place above the quote: ``after`` (what may follow this
    model's name) and ``known`` (what a heading, lead-in or group row may be made of). Only
    this fact's own label words are included, so another fact's label ("Batch", "Streaming")
    cannot pass as a neutral heading; bare "max" stays out of ``known``."""
    own = {word for label in spec.labels for word in fold(label).split()}
    after = frozenset(AFTER_NAME + NEUTRAL) | own
    known = (after | frozenset(BEFORE_NAME + ("models", "available"))) - {"max"}
    return after, known


def _narrowed(line: Line, header: Line, column: int | None, reg: Registry | None = None,
              spec: ProofSpec | None = None, ctx: Context | None = None) -> bool:
    """D22 (a): a cell of the row, outside its first cell and the value's, stands under a
    header cell that is, whole, one of ``NARROWING_HEADERS`` and holds more than marks and
    ``NEUTRAL`` words: "Enterprise" under "Plan". Under an unknown header (not a model name,
    not a registered fact label and not one of ``NOTE_HEADERS``), a cell holding a narrowing
    word or "only" (without naming this model) also refuses."""
    all_labels = _words(reg).labels if reg is not None else ()
    own_labels = _label_words(spec) if spec is not None else frozenset()
    narrow = _NARROWING_WORDS - own_labels
    for i, (head, cell) in enumerate(zip(header.cells, line.cells)):
        name = " ".join(_WORDS.findall(fold(head)))
        if i in (0, column):
            continue
        if name in NARROWING_HEADERS:
            free = NEUTRAL + (ACCESS_FREE if name == "access" else ())
            if not all(word in free for word in _WORDS.findall(fold(cell))):
                return True
            continue
        if name in NOTE_HEADERS or has_label(head, all_labels) \
                or (ctx is not None and _names_a_model(head, ctx)):
            continue
        folded = fold(cell)
        if _ONLY.search(folded) is not None \
                and (ctx is None or not _naming(cell, ctx)[0]):
            return True
        plain = _without_names(folded, ctx) if ctx is not None else folded
        if _spans(plain, narrow):
            return True
    return False


#: D22 (b), (c): "at a glance" is known as one, under F3's condition: no letter, digit or
#: hyphen directly after it. Neither "at" nor "glance" is a known word.
_AT_A_GLANCE = re.compile(r"(?<![\w-])at a glance(?![\w-])")


def _unknown_word(text: str, ctx: Context, known: frozenset[str], every: bool = False,
                  spec: ProofSpec | None = None) -> bool:
    """D22: ``text`` holds a word that is not in ``known``. Numbers, marks, this fact's whole
    labels and this model's own names count as known; with ``every`` (G2), every model's name
    does. So does a qualified noun directly after a ``NEUTRAL`` word, the pair D7 reads and
    lets through ("The current version"; C2, named in the tests), and so do the three words
    "at a glance" together. For non-date facts, a heading made solely of digits refuses."""
    folded = _AT_A_GLANCE.sub(" ", fold(text))
    folded = _blank(folded, [hit for hit in _name_hits(folded, ctx) if hit[2] or every])
    if spec is not None:
        folded = _blank(folded, _spans(folded, spec.labels))
    words = _WORDS.findall(folded)
    if spec is not None and words:
        if words == ["default"]:
            return True
        if spec.rule != "date@1" and all(w.isdigit() for w in words):
            return True
    return any(word not in known and not word.isdigit()
               and not (word in QUALIFIED_NOUNS and i > 0 and words[i - 1] in NEUTRAL)
               for i, word in enumerate(words))


def _another_models_heading(text: str | None, ctx: Context, known: frozenset[str]) -> bool:
    """G4: a heading that names a model, does not name this one, and holds besides the names
    no word the check does not know: the heading of another model's section ("Widget 7B Pro",
    "The Gizmo 3"), not a pointer to it ("Compare with Widget 7B Pro"). A sibling's marker
    and a word of ``VARIANT_WORDS`` are part of a name."""
    if text is None or _naming(text, ctx)[0]:
        return False
    names = known | frozenset(VARIANT_WORDS) | frozenset(_markers(ctx))
    return not _unknown_word(text, ctx, names, every=True)


def _short_lead_in(text: str | None, ctx: Context) -> bool:
    """D22 (c): a line that ends with a colon or dash, has at most four words and names no
    model. A word is counted as D19 reads one ("With the long-context option:" is four words).
    A character a reader does not see after the mark is looked through."""
    if text is None:
        return False
    folded = fold(text)
    while folded and _no_mark(folded[-1]):
        folded = folded[:-1]
    if not folded.endswith((":", "\uff1a", "-")) or _names_a_model(text, ctx):
        return False
    return _count_words(folded) <= 4


def _ends_as_lead_in(text: str, ctx: Context) -> bool:
    """G2: a line that ends with a colon or dash and has at most four words besides model
    names. A word is counted as D19 reads one, and a character a reader does not see after the
    mark is looked through (D22 c)."""
    folded = fold(text)
    while folded and _no_mark(folded[-1]):
        folded = folded[:-1]
    return folded.endswith((":", "\uff1a", "-")) \
        and _count_words(_without_names(folded, ctx)) <= 4


_SCOPING_PREP = re.compile(r"^(?:for|with|on|in|under|via|using|only)(?!\w)")
_TITLE_SEP = re.compile(r"\s+(?:-|[\|])\s+")
_SENTENCE_VERB = frozenset({"is", "are", "was", "were", "has", "have", "get", "gets", "give",
                            "gives", "supports", "support", "offers", "offer", "provides",
                            "provide", "includes", "include", "uses", "use", "can", "will"})


def _scoping_caption(text: str | None, ctx: Context, spec: ProofSpec) -> bool:
    """A short caption, definition term, or prepositional scoping line directly above a quote
    or table that narrows it."""
    if not text:
        return False
    folded = _without_names(fold(text), ctx)
    folded = _blank(folded, _spans(folded, spec.labels))
    own_labels = _label_words(spec)
    narrow = _NARROWING_WORDS - own_labels
    if not (_spans(folded, narrow) or _qualifier(text)):
        return False
    words = _WORDS.findall(folded)
    if not words:
        return False
    if _SCOPING_PREP.match(folded) is not None and len(words) <= 6 \
            and not (set(words) & _SENTENCE_VERB):
        return True
    return len(words) <= 3 and not (set(words) & _SENTENCE_VERB)


def _narrowing_title(title: str, ctx: Context, spec: ProofSpec) -> bool:
    """The page title's own segment (before a site separator) holds a narrowing plan, tier,
    mode, or status word."""
    if not title:
        return False
    seg = _TITLE_SEP.split(fold(title), maxsplit=1)[0]
    seg = _blank(seg, [hit for hit in _name_hits(seg, ctx) if hit[2]])
    seg = _blank(seg, _spans(seg, spec.labels))
    own_labels = _label_words(spec)
    narrow = _NARROWING_WORDS - own_labels
    return bool(_spans(seg, narrow) or _spans(seg, STATUS_WORDS) or _qualifier(seg))


#: MODEL-706: bounded separate-line label/value pairing for model-card features and modalities.
_MAX_ADJACENT_LABEL_CHARS = 60
_MAX_ADJACENT_VALUE_CHARS = 80
_SET_LABEL_NOUNS = frozenset({"modality", "modalities", "type", "types"})
_SET_INPUT_LABEL_WORDS = frozenset({"input", "inputs"})
_SET_OUTPUT_LABEL_WORDS = frozenset({"output", "outputs"})
_ARROW_ADJACENT_WORDS = frozenset({
    "input", "inputs", "output", "outputs", "modality", "modalities", "type", "types", "and"})
_ADJACENT_VALUE_FORBIDDEN = re.compile(r"[:|;?!]")


def _strip_label_colon(text: str) -> str:
    """Strip an optional trailing ASCII or full-width colon from a bare label line."""
    return text.rstrip().rstrip(":\uff1a").rstrip()


def _is_exact_arrow_adjacent_label(stem: str) -> bool:
    """Exact combined modality label (e.g. ``Modalities``, ``Input / Output``,
    ``Input → Output``) with no prose verbs or unknown words."""
    folded = fold(stem)
    if not _arrow_label_direction_ok(folded):
        return False
    cleaned = _ARROW.sub(" ", folded)
    if _spans(cleaned, _ARROW_INPUT_LABEL) and _spans(cleaned, _ARROW_OUTPUT_LABEL):
        cleaned = _ARROW_LABEL_JOIN.sub(" ", cleaned)
    k = _Known(cleaned)
    k.take_words(_ARROW_ADJACENT_WORDS)
    return k.whole()


def _is_exact_adjacent_label(line: Line, value_line: Line, spec: ProofSpec,
                             ctx: Context) -> bool:
    """MODEL-706: ``line`` is a short, exact, clean bare fact-label ``text`` line for
    ``yes_no@1`` or ``set@1`` (no model name, no negation/qualifier/status/narrowing word,
    no value of its own, not struck, not inside a sidebar/nav/aside)."""
    if spec.rule not in ("yes_no@1", "set@1"):
        return False
    if line.kind != "text" or line.table is not None or line.struck or line.sidebar:
        return False
    raw = line.text.strip()
    if not raw or len(raw) > _MAX_ADJACENT_LABEL_CHARS or "?" in raw or "!" in raw or "|" in raw:
        return False
    stem = _strip_label_colon(raw)
    if not stem or ":" in stem or "\uff1a" in stem or ";" in stem:
        return False
    folded = fold(stem)
    if _count_words(folded) > 4:
        return False
    own, other, contrast = _naming(raw, ctx)
    if own or other or contrast or _copied(raw, ctx) or _unlisted_name(raw, ctx) \
            or _referenced(raw) or _qualifier(raw):
        return False
    if _DENY.search(folded) or _FUTURE.search(folded) \
            or _spans(folded, STATUS_WORDS) or _spans(folded, QUALIFIERS) \
            or _spans(folded, _NARROWING_WORDS - _label_words(spec)):
        return False
    if spec.rule == "yes_no@1":
        joined = _joined(folded)
        return joined in {fold(label) for label in spec.labels}
    direction = _set_direction(spec)
    if direction is None:
        return False
    dir_words = _SET_INPUT_LABEL_WORDS if direction == "input" else _SET_OUTPUT_LABEL_WORDS
    active_dir = {w for w in dir_words if w in spec.io}
    words = folded.split()
    if len(words) == 1 and words[0] in active_dir:
        return True
    if len(words) == 2 and words[0] in active_dir and words[1] in _SET_LABEL_NOUNS:
        return True
    if _ARROW.search(fold(value_line.text)) is not None:
        return _is_exact_arrow_adjacent_label(stem)
    return False


def _is_adjacent_value_line(line: Line, spec: ProofSpec, ctx: Context) -> bool:
    """MODEL-706: ``line`` is a short, clean bare value ``text`` line directly below an exact
    fact-label line (not struck, not inside a sidebar/nav/aside, no colon/pipe/sentence
    punctuation, no model name, no own fact label or IO word)."""
    if line.kind != "text" or line.table is not None or line.struck or line.sidebar:
        return False
    raw = line.text.strip()
    if not raw or len(raw) > _MAX_ADJACENT_VALUE_CHARS \
            or _ADJACENT_VALUE_FORBIDDEN.search(raw) is not None:
        return False
    own, other, contrast = _naming(raw, ctx)
    if own or other or contrast or _copied(raw, ctx) or _unlisted_name(raw, ctx) \
            or _referenced(raw) or _qualifier(raw):
        return False
    if spec.rule == "yes_no@1":
        return not _names_feature(raw, spec)
    if spec.rule == "set@1":
        return not _spans(fold(raw), IO_WORDS)
    return False


def _is_exact_sibling_label(line: Line, value_line: Line, spec: ProofSpec,
                            ctx: Context) -> bool:
    """Clean exact bare label for any registered proof rule (``yes_no@1``, ``set@1``,
    ``tokens@1``, ``date@1``), used ONLY to recognize complete adjacent sibling pairs at
    pair boundaries (never for primary pairing of ``tokens@1`` or ``date@1``)."""
    if spec.rule in ("yes_no@1", "set@1"):
        return _is_exact_adjacent_label(line, value_line, spec, ctx)
    if spec.rule not in ("tokens@1", "date@1"):
        return False
    if line.kind != "text" or line.table is not None or line.struck or line.sidebar:
        return False
    raw = line.text.strip()
    if not raw or len(raw) > _MAX_ADJACENT_LABEL_CHARS or "?" in raw or "!" in raw or "|" in raw:
        return False
    stem = _strip_label_colon(raw)
    if not stem or ":" in stem or "\uff1a" in stem or ";" in stem:
        return False
    folded = fold(stem)
    if _count_words(folded) > 4:
        return False
    own, other, contrast = _naming(raw, ctx)
    if own or other or contrast or _copied(raw, ctx) or _unlisted_name(raw, ctx) \
            or _referenced(raw) or _qualifier(raw):
        return False
    if _DENY.search(folded) or _FUTURE.search(folded) \
            or _spans(folded, STATUS_WORDS) or _spans(folded, QUALIFIERS) \
            or _spans(folded, _NARROWING_WORDS - _label_words(spec)):
        return False
    return _joined(folded) in {fold(label) for label in spec.labels}


def _is_sibling_value_line(line: Line, spec: ProofSpec, ctx: Context) -> bool:
    """Short, clean bare value ``text`` line for any registered proof rule."""
    if spec.rule in ("yes_no@1", "set@1"):
        return _is_adjacent_value_line(line, spec, ctx)
    if spec.rule not in ("tokens@1", "date@1"):
        return False
    if line.kind != "text" or line.table is not None or line.struck or line.sidebar:
        return False
    raw = line.text.strip()
    if not raw or len(raw) > _MAX_ADJACENT_VALUE_CHARS \
            or _ADJACENT_VALUE_FORBIDDEN.search(raw) is not None:
        return False
    own, other, contrast = _naming(raw, ctx)
    if own or other or contrast or _copied(raw, ctx) or _unlisted_name(raw, ctx) \
            or _referenced(raw) or _qualifier(raw):
        return False
    if spec.rule == "tokens@1":
        return not _own_labels(fold(raw), spec)
    return not has_label(raw, spec.labels)


def _is_complete_sibling_pair(page: PageLines, label_at: int, reg: Registry,
                              ctx: Context, shown: list[str]) -> bool:
    """True when ``(label_at, label_at + 1)`` is a complete adjacent exact-label / short-value
    ``text`` pair for any registered proof fact (``yes_no@1``, ``set@1``, ``tokens@1``,
    ``date@1``) whose paired text reads cleanly as a value."""
    value_at = label_at + 1
    if label_at < 0 or value_at >= len(page.lines):
        return False
    label_line, value_line = page.lines[label_at], page.lines[value_at]
    if not shown[label_at] or shown[label_at] != fold(label_line.text) \
            or not shown[value_at] or shown[value_at] != fold(value_line.text):
        return False
    stem = _strip_label_colon(label_line.text)
    paired_text = f"{stem}: {value_line.text}"
    for facet in reg.facets():
        other_spec = facet.proof
        if other_spec is None:
            continue
        if not (_is_exact_sibling_label(label_line, value_line, other_spec, ctx)
                and _is_sibling_value_line(value_line, other_spec, ctx)):
            continue
        other_rule = RULES.get(other_spec.rule)
        if other_rule is None:
            continue
        other_ctx = dataclasses.replace(
            ctx, facet=facet.id, lab_source=True, heading=None, other=False)
        res, _ = other_rule.read(value_line, paired_text, None, other_spec, other_ctx)
        if res == "value":
            return True
    return False


_PRICE_CARD_LABELS = frozenset({"price", "pricing", "cost", "api price", "api pricing"})
_PRICE_CURRENCY = re.compile(r"[$€£]\s*\d")
_PRICE_SUBLABEL_WORDS = frozenset({
    "input", "inputs", "output", "outputs", "cached", "cache", "per",
    "1m", "m", "k", "tokens", "token", "million", "standard", "batch",
    "usd", "in", "out",
})
_UI_ACTION_BAR_PHRASES = frozenset({
    "compare",
    "try in playground",
    "open in playground",
    "open in studio",
    "open in console",
    "open docs",
    "api docs",
    "compare try in playground",
    "compare open in playground",
    "compare open in studio",
    "compare open in console",
    "compare open docs",
    "compare api docs",
})
_MODALITY_MATRIX_INPUT_YES = frozenset({
    "input only", "inputs only",
    "input and output", "inputs and outputs", "input & output", "inputs & outputs",
})
_MODALITY_MATRIX_OUTPUT_YES = frozenset({
    "output only", "outputs only",
    "input and output", "inputs and outputs", "input & output", "inputs & outputs",
})
_MODALITY_MATRIX_NO = frozenset({
    "not supported", "unsupported", "no", "none", "unavailable",
})
_MODALITY_MATRIX_SECTION_TITLES = frozenset({
    "modalities", "modality", "supported modalities", "input and output modalities",
})
_MODALITY_DIRECTION_STATUS = _MODALITY_MATRIX_INPUT_YES | _MODALITY_MATRIX_OUTPUT_YES
_MODALITY_MATRIX_ALL_STATUS = _MODALITY_DIRECTION_STATUS | _MODALITY_MATRIX_NO


def _single_modality_value(text: str, spec: ProofSpec) -> str | None:
    """Return the canonical modality value when ``text`` holds a single bare modality word."""
    folded = fold(text)
    chosen = _set_hits(folded, spec)
    if len(chosen) != 1 or _ONLY_MARKS.fullmatch(folded[:chosen[0][0]]) is None \
            or _ONLY_MARKS.fullmatch(folded[chosen[0][1]:]) is None:
        return None
    return chosen[0][2]


def _modality_matrix_conflict(page: PageLines, status_idx: int, spec: ProofSpec,
                              shown: list[str], got_value: object,
                              ctx: Context) -> tuple[bool, bool]:
    """Recognize a contiguous modality-status matrix (at least 2 consecutive
    ``(single modality, direction/support status)`` text rows) containing ``status_idx``.

    Returns ``(in_matrix, conflicts)``:
    - ``(False, False)`` when ``status_idx`` is not part of a >= 2-row modality-status matrix.
    - ``(True, True)`` when the matrix's implied set for ``spec``'s direction disagrees with
      ``got_value`` (a genuine D25 conflict).
    - ``(True, False)`` when the matrix's implied set agrees with ``got_value`` (safe to skip
      the broken reversed ``status_line: next_modality_line`` synthetic pairing).
    """
    def _matrix_row(mod_at: int) -> tuple[str, str] | None:
        st_at = mod_at + 1
        if mod_at < 0 or st_at >= len(page.lines):
            return None
        ml, sl = page.lines[mod_at], page.lines[st_at]
        if ml.kind != "text" or sl.kind != "text" \
                or ml.table is not None or sl.table is not None \
                or ml.struck or sl.struck or ml.sidebar or sl.sidebar:
            return None
        if not shown[mod_at] or shown[mod_at] != fold(ml.text) \
                or not shown[st_at] or shown[st_at] != fold(sl.text):
            return None
        if _naming(ml.text, ctx)[1] or _naming(sl.text, ctx)[1]:
            return None
        val = _single_modality_value(ml.text, spec)
        if val is None:
            return None
        st = _joined(fold(_strip_label_colon(sl.text)))
        if st not in _MODALITY_MATRIX_ALL_STATUS:
            return None
        return val, st

    row_here = _matrix_row(status_idx - 1)
    if row_here is None:
        return False, False
    start = status_idx - 1
    while start >= 2 and _matrix_row(start - 2) is not None:
        start -= 2
    end = status_idx + 1
    while end + 1 < len(page.lines) and _matrix_row(end) is not None:
        end += 2
    row_count = (end - start) // 2
    if row_count < 2:
        return False, False
    # Fail-closed top boundary allowlist: admit a matrix only when start == 0 or start - 1 is
    # a heading, table line, full prose sentence, or exact modality section title (rejects
    # status-first layouts even when the leading status is unrecognized, e.g. "Preview").
    if start > 0:
        prev = page.lines[start - 1]
        prev_allowed = (
            prev.kind == "heading"
            or prev.table is not None
            or (prev.kind == "text" and (
                _is_prose_sentence(fold(prev.text))
                or _joined(fold(_strip_label_colon(prev.text))) in _MODALITY_MATRIX_SECTION_TITLES
            ))
        )
        if not prev_allowed:
            return False, False
    # Fail-closed bottom boundary allowlist matching the top edge: admit a matrix only when
    # end == len(page.lines) or page.lines[end] is a heading or table line (rejects tagged,
    # compound, or unrecognized-status trailing rows such as "Audio (preview)" or "Audio and video").
    if end < len(page.lines):
        nxt = page.lines[end]
        if nxt.kind != "heading" and nxt.table is None:
            return True, True
    rows = [_matrix_row(k) for k in range(start, end, 2)]
    if any(row is None for row in rows):
        return True, True
    seen_modalities = [row[0] for row in rows if row is not None]
    if len(seen_modalities) != len(set(seen_modalities)):
        return True, True
    is_input = any(fold(w) in _SET_INPUT_LABEL_WORDS for w in spec.io)
    yes_statuses = _MODALITY_MATRIX_INPUT_YES if is_input else _MODALITY_MATRIX_OUTPUT_YES
    implied = sorted({
        row[0]
        for row in rows
        if row is not None and row[1] in yes_statuses
    })
    expected = sorted(got_value) if isinstance(got_value, list) else None
    if expected is None or implied != expected:
        return True, True
    # Only skip the reversed synthetic pairing when status_idx + 1 lies inside this matrix.
    return (status_idx + 1 < end), False


def _is_clean_price_card_line(line: Line, shown_text: str, ctx: Context) -> bool:
    if line.kind != "text" or line.table is not None or line.struck or line.sidebar:
        return False
    if not shown_text or shown_text != fold(line.text):
        return False
    raw = line.text.strip()
    if not raw or len(raw) > _MAX_ADJACENT_LABEL_CHARS \
            or any(ch in raw for ch in ("?", "!", "|", "(", ")", "[", "]")):
        return False
    own, other, contrast = _naming(raw, ctx)
    if own or other or contrast or _copied(raw, ctx) or _unlisted_name(raw, ctx) \
            or _referenced(raw) or _qualifier(raw):
        return False
    folded = fold(raw)
    return not (_DENY.search(folded) or _FUTURE.search(folded)
                or _spans(folded, STATUS_WORDS) or _spans(folded, QUALIFIERS)
                or _spans(folded, _NARROWING_WORDS))


def _is_price_summary_card_above(page: PageLines, top: int, shown: list[str],
                                 ctx: Context) -> int | None:
    """Return the starting line index of a self-contained 2-line ``(Price, $...)`` or 3-line
    ``(Price, $..., Input•Output)`` currency price summary card directly above ``top``, else
    ``None``. Used to recognize sibling price cards on model header strips without admitting
    bare status/value words, qualified prices, or column headers."""
    def _is_price_label(idx: int) -> bool:
        ln = page.lines[idx]
        if not _is_clean_price_card_line(ln, shown[idx], ctx):
            return False
        return _joined(fold(_strip_label_colon(ln.text))) in _PRICE_CARD_LABELS

    def _is_price_value(idx: int) -> bool:
        ln = page.lines[idx]
        if not _is_clean_price_card_line(ln, shown[idx], ctx):
            return False
        if _PRICE_CURRENCY.search(ln.text) is None:
            return False
        # Only currency amounts, digits, separators, and compact price unit words are allowed.
        words = re.findall(r"[a-z]+", fold(ln.text))
        return all(w in _PRICE_SUBLABEL_WORDS for w in words)

    def _is_price_sublabel(idx: int) -> bool:
        ln = page.lines[idx]
        if not _is_clean_price_card_line(ln, shown[idx], ctx) or len(ln.text.strip()) > 40:
            return False
        tokens = [w for w in re.split(r"[\s•·/&,]+", fold(ln.text)) if w]
        return len(tokens) >= 2 and all(w in _PRICE_SUBLABEL_WORDS for w in tokens)

    if top >= 3 and _is_price_label(top - 3) and _is_price_value(top - 2) \
            and _is_price_sublabel(top - 1):
        return top - 3
    if top >= 2 and _is_price_label(top - 2) and _is_price_value(top - 1):
        return top - 2
    return None


def _is_ui_action_bar_line(line: Line, shown_text: str, ctx: Context) -> bool:
    """Narrow fail-closed match for an exact header UI CTA strip (e.g. ``Compare Try in Playground``)
    between a model description and its summary cards. Rejects scope-narrowing lines such as
    ``In API``, ``In Playground``, ``In Studio``, or ``API Console``."""
    if not _is_clean_price_card_line(line, shown_text, ctx) or ":" in line.text:
        return False
    return _joined(fold(line.text)) in _UI_ACTION_BAR_PHRASES


def _adjacent_block_top(page: PageLines, label_at: int, reg: Registry,
                        ctx: Context, shown: list[str]) -> int:
    """Walk backward from ``label_at`` over contiguous complete sibling pairs ``(k - 2, k - 1)``,
    any directly preceding self-contained currency price summary card, and at most one header
    UI action strip directly above such a card, so both boundary and row-aware D22/G2 checks
    anchor on the exact same line directly above the card block."""
    top = label_at
    ended_on_price_card = False
    while top > 0:
        if top >= 2 and _is_complete_sibling_pair(page, top - 2, reg, ctx, shown):
            top -= 2
            ended_on_price_card = False
            continue
        card_top = _is_price_summary_card_above(page, top, shown, ctx)
        if card_top is not None:
            top = card_top
            ended_on_price_card = True
            continue
        break
    if ended_on_price_card and top > 0 and _is_ui_action_bar_line(
            page.lines[top - 1], shown[top - 1], ctx):
        top -= 1
    return top


def _is_bare_modality_list(text: str, reg: Registry) -> bool:
    """True when ``text`` holds solely a modality value list for a registered ``set@1`` fact."""
    folded = fold(text)
    return any(
        facet.proof is not None and facet.proof.rule == "set@1"
        and _set_right(folded, facet.proof)
        for facet in reg.facets()
    )


def _is_allowed_above_pair_line(prev: Line, spec: ProofSpec, reg: Registry,
                                ctx: Context) -> bool:
    """Fail-closed above-boundary check for ``page.lines[top - 1]`` directly above a contiguous
    block of adjacent label/value pairs: accepts headings, table lines, full prose sentences
    (not bare modality lists), single-line ``Label: Value`` statements, and D22/D8 lead-ins or
    scoping lines (which Step 4/5 evaluates and refuses when narrowing/unknown). Bare status,
    value, or short column-header words (e.g. ``Not supported``, ``Unavailable``, ``Sync``,
    ``Async``) refuse."""
    if prev.kind == "heading" or prev.table is not None:
        return True
    if prev.kind != "text":
        return False
    raw = prev.text.strip()
    folded = fold(raw)
    stem = fold(_strip_label_colon(raw)).rstrip(".").strip()
    if stem in (_YES | _NO | _UNKNOWN) or _is_bare_modality_list(stem, reg):
        return False
    if _short_lead_in(raw, ctx) or _scoping_caption(raw, ctx, spec) or _points_away(raw, ctx):
        return True
    if _is_prose_sentence(folded):
        return True
    if ":" in raw and not raw.rstrip().endswith((":", "\uff1a")):
        left, _, right = raw.partition(":")
        if left.strip() and right.strip():
            return True
    return False


def _is_adjacent_label_pair(page: PageLines, label_at: int, value_at: int,
                            spec: ProofSpec, ctx: Context, shown: list[str],
                            reg: Registry) -> bool:
    """MODEL-706: ``page.lines[label_at]`` and ``page.lines[value_at]`` form a tightly-bounded
    adjacent exact-label / short-value ``text`` pair for ``yes_no@1`` or ``set@1`` with
    fail-closed after-value and above-label boundary allowlists."""
    if value_at != label_at + 1 or label_at < 0 or value_at >= len(page.lines):
        return False
    label_line, value_line = page.lines[label_at], page.lines[value_at]
    if not shown[label_at] or shown[label_at] != fold(label_line.text) \
            or not shown[value_at] or shown[value_at] != fold(value_line.text):
        return False
    if not (_is_exact_adjacent_label(label_line, value_line, spec, ctx)
            and _is_adjacent_value_line(value_line, spec, ctx)):
        return False
    # After-value allowlist: end of page, heading, table line, or complete sibling pair.
    next_at = value_at + 1
    if next_at < len(page.lines):
        nxt = page.lines[next_at]
        if nxt.kind != "heading" and nxt.table is None \
                and not _is_complete_sibling_pair(page, next_at, reg, ctx, shown):
            return False
    # Above-label boundary: reuse _adjacent_block_top so bound and D22/G2 anchor at the exact
    # same top line and always enforce _is_allowed_above_pair_line above the whole card block.
    top = _adjacent_block_top(page, label_at, reg, ctx, shown)
    if top > 0 and not _is_allowed_above_pair_line(page.lines[top - 1], spec, reg, ctx):
        return False
    return True


def _disambiguate_adjacent_hits(page: PageLines, hits: list[int], quote: str,
                                support: list[str], spec: ProofSpec, ctx: Context,
                                shown: list[str], reg: Registry) -> list[int]:
    """When a bare value line (e.g. ``Supported`` or ``Text``) appears on multiple lines, narrow
    ``hits`` to whole-line matches whose immediate preceding line is an exact adjacent label line
    present in ``support``."""
    if not support or spec.rule not in ("yes_no@1", "set@1"):
        return []
    wanted = set(support)
    return [i for i in hits
            if i > 0 and shown[i] == quote and shown[i - 1] in wanted
            and _is_adjacent_label_pair(page, i - 1, i, spec, ctx, shown, reg)]


def _unknown_above(page: PageLines, at: int, named_here: bool, heading_at: int | None,
                   ctx: Context, known: frozenset[str], tables: _Tables,
                   spec: ProofSpec | None = None) -> bool:
    """G2: a place above the value holds a word the check does not know (D22's question, with
    every model's name blanked). The places: the nearest group row (one-cell or single
    non-empty cell) above the quote's row in its table; the page title when it narrows; and,
    when the quote's own line or the header cell over the value names the model
    (``named_here``), every ancestor heading above the line, a scoping caption/phrase directly
    above it or its table, and a short lead-in up to two text lines above."""
    line = page.lines[at]
    first = at
    if line.kind == "row" and line.table is not None:
        first = tables.lines[line.table][0]
        row = next((page.lines[i] for i in range(at - 1, first - 1, -1)
                    if page.lines[i].table == line.table and _is_group_row(page.lines[i])),
                   None)
        if row is not None and _unknown_word(row.text, ctx, known, every=True, spec=spec):
            return True
    if spec is not None and _narrowing_title(page.title, ctx, spec):
        return True
    if not named_here:
        lead2 = page.lines[first - 2] if first >= 2 else None
        if lead2 is not None and page.lines[first - 1].kind == "text" \
                and lead2.kind == "text" and lead2.table is None \
                and _short_lead_in(lead2.text, ctx) \
                and _unknown_word(lead2.text, ctx, known, spec=spec):
            return True
        return False
    for heading in _ancestor_headings(page, heading_at, tables):
        if heading.continued or heading.struck \
                or _unknown_word(heading.text, ctx, known, every=True, spec=spec):
            return True
    lead = page.lines[first - 1] if first > 0 else None
    if lead is not None and lead.kind != "heading":
        if _ends_as_lead_in(lead.text, ctx) \
                and _unknown_word(lead.text, ctx, known, every=True, spec=spec):
            return True
        if spec is not None and lead.kind == "text" and _scoping_caption(lead.text, ctx, spec):
            return True
    lead2 = page.lines[first - 2] if first >= 2 else None
    if lead2 is not None and lead is not None and lead.kind == "text" \
            and lead2.kind == "text" and lead2.table is None \
            and _ends_as_lead_in(lead2.text, ctx) \
            and _unknown_word(lead2.text, ctx, known, every=True, spec=spec):
        return True
    return False


#: G1: a space between two digits, as ``page_lines`` sets one where a tag parts them.
_DIGITS_APART = re.compile(r"(?<=[0-9]) (?=[0-9])")


def _as_joined(line: Line) -> tuple[Line, ...]:
    """G1: ``line``, and once more with every space between two digits taken out when it holds
    one. A number that a tag parts (``256<b>000</b>``) or that is written with spaces between
    its digits (``256 000``) is refused where it is quoted; where another row or line is read
    for a second value (D21, D25) it is read both ways, so that it counts as one."""
    if _DIGITS_APART.search(line.text) is None:
        return (line,)
    cells = tuple(_DIGITS_APART.sub("", cell) for cell in line.cells)
    return (line, dataclasses.replace(line, text=_DIGITS_APART.sub("", line.text), cells=cells))


_SUPER_TAIL = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+$")
_TWIN_NOTE_MODEL = re.compile(r"(?:\s*[\(\[]\s*(?:\d+|[a-z]|[*†‡§#]+|beta)\s*[\)\]]|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)+\s*$")
_TWIN_NOTE_LABEL = re.compile(r"(?:\s*[\(\[][^\)\]]*[\)\]]|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)+\s*$")
_TWIN_SINGLE_MARK = re.compile(r"[0-9a-z]$")


def _twin_first_cell(base: str, other: str, is_label: bool) -> bool:
    """Two rows' first cells differ only by case, spacing, punctuation, superscript digits,
    parenthetical/bracketed footnote or note markers, or (for a fact-label cell) a single
    glued footnote digit/letter from an inline tag."""
    base_words = _reads_as(base)
    if not base_words:
        return False
    if _reads_as(other) == base_words:
        return True
    stripper = _TWIN_NOTE_LABEL if is_label else _TWIN_NOTE_MODEL
    clean_base = _reads_as(stripper.sub("", fold(base)))
    clean_other = _reads_as(stripper.sub("", fold(other)))
    if clean_base and clean_other == clean_base:
        return True
    if is_label:
        folded_base = _SUPER_TAIL.sub("", fold(base)).rstrip(" :.*†‡§#")
        folded_other = _SUPER_TAIL.sub("", fold(other)).rstrip(" :.*†‡§#")
        if folded_base and folded_other.startswith(folded_base):
            tail = folded_other[len(folded_base):].strip()
            if _TWIN_SINGLE_MARK.fullmatch(tail) is not None:
                return True
    return False


def _resolve_other(result: str, told: JsonValue, got_value: JsonValue) -> tuple[str, JsonValue]:
    """Unpack a multi-candidate conflict result (``"values"``) into a single value, picking one
    that differs from ``got_value`` when present."""
    if result == "values" and isinstance(told, list) and told:
        other = next((v for v in told if v != got_value), told[0])
        return ("value", other)
    return (result, told)


def _values_conflict(rule_name: str, got_value: JsonValue, other_line: Line, other_text: str,
                     header_cell: str | None, other_value: JsonValue, spec: ProofSpec,
                     ctx: Context) -> bool:
    """Whether ``other_value`` conflicts with ``got_value`` for the second-value check."""
    if other_value == got_value:
        return False
    if rule_name != "set@1" or not isinstance(got_value, list) or not isinstance(other_value, list):
        return True
    if any(item not in got_value for item in other_value):
        return True  # another line grants an extra modality not in the proved set
    # A strict subset conflicts when the other line/cell states a list (including with a note).
    if other_line.kind in ("row", "header") and (
            header_cell is not None or (other_line.cells and _set_left(fold(other_line.cells[0]), spec, ctx))):
        return True
    folded = fold(other_text)
    if _set_stated(other_line, folded, header_cell, spec, ctx):
        return True
    unnoted = _TRAILING_NOTE.sub("", folded).strip()
    return bool(unnoted) and _set_stated(other_line, unnoted, header_cell, spec, ctx)


def _told_twice(page: PageLines, at: int, header: Line | None, column: int,
                header_cell: str | None, value: JsonValue, rule: Rule, spec: ProofSpec,
                rctx: Context, tables: _Tables) -> bool:
    """D21: another row of the quote's table is about the same model (its first cell names
    this model and no other, or matches the first cell of the quote's row up to a small mark)
    and the rule reads another value from its cell in the value's column. Uses the fail-closed
    conflict reader so a footnote or qualifier on the twin row hides no second value."""
    line = page.lines[at]
    if not line.cells:
        return False
    is_label = rule.about(line.cells[0], None, spec) or (
        spec.rule == "set@1" and _arrow_label_ok(line.cells[0], rctx))
    read_fn = rule.read_other or rule.read
    rctx = dataclasses.replace(rctx, other=True)  # the rows read here are not the quote's
    for i in tables.lines[line.table]:
        other = page.lines[i]
        if i == at or other is header or other.kind != "row" or len(other.cells) <= column:
            continue
        same = _twin_first_cell(line.cells[0], other.cells[0], is_label)
        if not same and _verdict((other.cells[0],), rctx) != "pass":
            continue
        rows = [other]
        if same and column != 0 and other.cells[0] != line.cells[0]:
            cells = (line.cells[0],) + other.cells[1:]
            rows.append(Line(" | ".join(cells), "row", table=other.table, cells=cells))
        for row in [read for each in rows for read in _as_joined(each)]:
            result, told = _resolve_other(
                *read_fn(row, row.cells[column], header_cell, spec, rctx), value)
            if result == "value" and _values_conflict(
                    spec.rule, value, row, row.cells[column], header_cell, told, spec, rctx):
                return True
    return False


def _reads_as(cell: str) -> tuple[str, ...]:
    """D21 (b): a cell as it reads, case, spacing and marks apart: its words."""
    return tuple(_WORDS.findall(fold(cell)))


def _told_twice_bare(page: PageLines, at: int, value: JsonValue, rule: Rule, spec: ProofSpec,
                     rctx: Context, tables: _Tables) -> bool:
    """D21 (b): in a table with no header row, another row's first cell matches the first cell
    of the quote's row (up to a small mark) and the rule reads another value from its cell in
    the value's position. Uses the fail-closed conflict reader so a mark or note on the twin
    row hides no second value."""
    line = page.lines[at]
    if len(line.cells) < 2:
        return False
    read_fn = rule.read_other or rule.read

    def told(row: Line, place: int | None, label: str | None = None,
             ctx: Context = rctx, conflict: bool = False) -> tuple[str, JsonValue]:
        cells = row.cells if place is None else (row.cells[0], row.cells[place])
        if label is not None:
            cells = (label,) + cells[1:]
        two = Line(" | ".join(cells), "row", table=row.table, cells=cells)
        fn = read_fn if conflict else rule.read
        return fn(two, two.text, None, spec, ctx)

    is_label = rule.about(line.cells[0], None, spec)
    places: list[int | None] = [i for i in range(1, len(line.cells))
                                if told(line, i) == ("value", value)]
    another = dataclasses.replace(rctx, other=True)  # the rows read below are not the quote's
    for i in tables.lines[line.table]:
        other = page.lines[i]
        if i == at or other.kind != "row" or not other.cells \
                or not _twin_first_cell(line.cells[0], other.cells[0], is_label):
            continue
        labels = [None] if other.cells[0] == line.cells[0] else [None, line.cells[0]]
        for place in places or [None]:
            if place is not None and place >= len(other.cells):
                continue
            for label in labels:
                for row in _as_joined(other):
                    result, again = _resolve_other(
                        *told(row, place, label, another, conflict=True), value)
                    if result == "value" and _values_conflict(
                            spec.rule, value, row, row.text, None, again, spec, another):
                        return True
    return False


def _whole_number(value: JsonValue) -> int | None:
    """D11: a filed value as a whole number: an int, or a float with a whole value. A bool is
    neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    return None


_ISO_FORM = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_day(value: JsonValue) -> date | None:
    if not isinstance(value, str) or not _ISO_FORM.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _sanity(value: JsonValue, spec: ProofSpec, ctx: Context, reg: Registry) -> str | None:
    """The sanity check that fails, or ``None``."""
    kind = PROOF_TYPE_RULES.get(spec.rule)
    if kind == "number":
        if not isinstance(value, int) or isinstance(value, bool):
            return "range"
        if (spec.minimum is not None and value < spec.minimum) \
                or (spec.maximum is not None and value > spec.maximum):
            return "range"
        for relation in reg.relations():
            if relation.op != "<=":
                continue
            if ctx.facet == relation.left:
                filed = ctx.related.get(relation.right)
            elif ctx.facet == relation.right:
                filed = ctx.related.get(relation.left)
            else:
                continue
            if filed is None:
                continue  # nothing filed: nothing to hold the value against
            other = _whole_number(filed)
            if other is None:
                return "relation"  # D11: a filed value that is no whole number
            low, high = (value, other) if ctx.facet == relation.left else (other, value)
            if not low <= high:
                return "relation"
    elif kind == "date":
        day = _iso_day(value)
        if day is None:
            return "range"
        if day > ctx.today:
            return "future"
        if spec.not_before is not None and day < spec.not_before:
            return "range"
    return None


_LINE_KINDS = frozenset({"heading", "header", "row", "text"})
#: A code point that UTF-8 cannot encode on its own.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _is_line(line: object) -> bool:
    return isinstance(line, Line) and isinstance(line.text, str) and line.kind in _LINE_KINDS \
        and (line.level is None or isinstance(line.level, int)) \
        and (line.table is None or isinstance(line.table, int)) \
        and isinstance(line.cells, tuple) and all(isinstance(c, str) for c in line.cells)


def _callers_error(page: object, ctx: object) -> str | None:
    """What is wrong with the shape of the context or the page, or ``None``."""
    if not isinstance(ctx, Context):
        return "ctx is not a Context"
    if not isinstance(ctx.facet, str):
        return "ctx.facet is not a string"
    for field in ("names", "others"):
        names = getattr(ctx, field)
        if not isinstance(names, (tuple, list)) \
                or not all(isinstance(name, str) and _segments(name) for name in names):
            return f"ctx.{field} is not a tuple or a list of names, each with more than " \
                "white space and joining marks"
    if not isinstance(ctx.related, Mapping):
        return "ctx.related is not a mapping"
    if not isinstance(ctx.today, date) or isinstance(ctx.today, datetime):
        return "ctx.today is not a date"
    if not isinstance(page, PageLines) or not isinstance(page.title, str) \
            or not isinstance(page.lines, tuple) or not all(_is_line(x) for x in page.lines) \
            or not isinstance(page.truncated, bool):
        return "page is not what page_lines returns"
    if ctx.keeps_copies is True \
            and any(_SURROGATE.search(line.text) is not None for line in page.lines):
        # a span's hash is taken of its UTF-8 bytes (A21); page_lines never makes such text
        return "page holds a lone surrogate, of which no hash can be taken"
    return None


def check_answer(answer: Answer, page: PageLines, ctx: Context,
                 registry: Registry | None = None) -> Checked:
    """Check one reader's answer against the page, in order; the first failure decides.

    Raises ``ValueError`` for a caller's error, and for nothing else: a context or a page of
    the wrong shape (``ctx.related`` no mapping, ``ctx.today`` no ``date`` or a ``datetime``,
    ``ctx.names`` or ``ctx.others`` no tuple or list of names, each with more than white space
    and joining marks; a page that ``page_lines`` did not make, its ``truncated`` no bool, or
    with a lone surrogate in a line's text when ``ctx.keeps_copies`` is true), a ``registry``
    that is no ``Registry``, and a ``ctx.facet`` that is not a registered fact with a proof
    block. Whether the block is open is the caller's to ask (``Registry.proof_open``)."""
    wrong = _callers_error(page, ctx)
    if wrong is not None:
        raise ValueError(wrong)
    if registry is not None and not isinstance(registry, Registry):
        raise ValueError("registry is not a Registry")
    reg = registry if registry is not None else _registry.default()
    spec = reg.facet(ctx.facet).proof
    if spec is None:
        raise ValueError(f"{ctx.facet} has no proof block")
    shown = _shown(page)
    memo: dict[str, bool] = {}  # by a line's text: it names a model (``_place_above``)
    tables = _tables(page)
    got = _check(answer, page, ctx, reg, spec, shown, memo, None, None, tables)
    if got.status == "proved" \
            and _told_elsewhere(got, page, ctx, reg, spec, shown, memo, tables):
        return Checked("failed", "cannot_tell", "about_model", got.rule, None, got.spans)  # D25
    return got


@dataclass
class _Beside:
    """D25, G3: what the second look keeps from one line or row it checks to the next: the
    number of rows in each table (``sizes``), how many rows may still be read beside the rows
    it checks (``left``), the quote's own line index and proved value, and whether a row it
    checked stands beside another row that gives its model another value, or the bound on
    those rows was reached (``second``)."""
    sizes: Mapping[int | None, int]
    left: int
    second: bool = False
    quote_at: int = -1
    quote_value: JsonValue = None


def _told_elsewhere(got: Checked, page: PageLines, ctx: Context, reg: Registry,
                    spec: ProofSpec, shown: list[str], memo: dict[str, bool],
                    tables: _Tables) -> bool:
    """D25: fail-closed second-value scan across the page as shown to the reader. Reads other
    lines of text, headings, table rows, value-bearing header rows, and adjacent label/value
    pairs (such as definition lists) for this model (or unattributed lines in this model's
    section), and refuses with ``cannot_tell`` whenever another sane value conflicts with the
    quoted value.

    G3: at most ``MAX_OTHER_LINES`` candidate lines or rows are checked for one answer, and
    D21 reads at most ``MAX_OTHER_ROWS`` rows of their tables beside the rows among them.
    When either bound is reached the answer is refused as "cannot tell"."""
    rule = RULES[spec.rule]
    read_fn = rule.read_other or rule.read
    at = got.spans[0].line - 1  # the quote's line: its span is the first
    headers: dict[int, Line] = {}  # by table: the nearest header line above the row in hand
    checked = 0
    sizes: dict[int | None, int] = {}
    for other in page.lines:
        if other.kind == "row":
            sizes[other.table] = sizes.get(other.table, 0) + 1
    beside = _Beside(sizes, MAX_OTHER_ROWS, quote_at=at, quote_value=got.value)
    for i, other in enumerate(page.lines):
        prev_header = headers.get(other.table) if other.table is not None else None
        is_header_value = False
        if i == at or not shown[i] or shown[i] != fold(other.text):
            if other.kind == "header" and other.table is not None:
                headers[other.table] = other
            continue
        heading_i = tables.heading_above[i]
        line_heading = page.lines[heading_i].text if heading_i is not None else None
        plain = dataclasses.replace(ctx, heading=line_heading, other=True)
        for n, read in enumerate(_as_joined(other)):
            support: tuple[str, ...] = ()
            synthetic: Line | None = None
            if read.kind in ("text", "heading"):
                if read.kind == "text" and n == 0 and spec.rule == "set@1":
                    in_matrix, matrix_conflicts = _modality_matrix_conflict(
                        page, i, spec, shown, got.value, ctx)
                    if in_matrix:
                        if matrix_conflicts:
                            return True
                        continue
                arrow_pair = (
                    read.kind == "text"
                    and n == 0
                    and spec.rule == "set@1"
                    and len(read.text) <= 80
                    and not _naming(read.text, ctx)[1]
                    and i + 1 < len(page.lines)
                    and i + 1 != at
                    and page.lines[i + 1].kind == "text"
                    and shown[i + 1]
                    and not _naming(page.lines[i + 1].text, ctx)[1]
                    and _arrow_label_ok(_strip_label_colon(read.text), ctx)
                    and _ARROW.search(fold(page.lines[i + 1].text)) is not None
                )
                about_here = rule.about(read.text, None, spec)
                if not about_here and not arrow_pair:
                    continue
                result, told = ("no_proof", None) if not about_here else _resolve_other(
                    *read_fn(read, read.text, None, spec, plain), got.value)
                if result == "value":
                    if not _values_conflict(spec.rule, got.value, read, read.text, None, told,
                                            spec, plain) or _naming(read.text, ctx)[1]:
                        continue
                elif read.kind == "text" and n == 0 and (
                        result == "no_proof"
                        or arrow_pair
                        or (result == "cannot_tell"
                            and read.text.rstrip().endswith((":", "\uff1a")))
                ) \
                        and len(read.text) <= 80 and not _naming(read.text, ctx)[1] \
                        and i + 1 < len(page.lines) and i + 1 != at \
                        and page.lines[i + 1].kind == "text" and shown[i + 1] \
                        and not _naming(page.lines[i + 1].text, ctx)[1]:
                    paired_text = f"{_strip_label_colon(read.text)}: {page.lines[i + 1].text}"
                    paired_line = Line(paired_text, "text")
                    res2, told2 = _resolve_other(
                        *read_fn(paired_line, paired_text, None, spec, plain), got.value)
                    if res2 != "value" or not _values_conflict(
                            spec.rule, got.value, paired_line, paired_text, None, told2,
                            spec, plain):
                        continue
                    synthetic = paired_line
                else:
                    continue
            elif read.kind == "header":
                if len(read.cells) < 2:
                    continue
                own, another, _ = _naming(read.text, ctx)
                if another:
                    continue
                under = prev_header is not None and (
                    any(rule.about("", cell, spec) for cell in prev_header.cells)
                    or (len(prev_header.cells) == len(read.cells)
                        and any(rule.about(rc, hc, spec)
                                for rc, hc in zip(read.cells, prev_header.cells))))
                if not under and not rule.about(read.text, None, spec):
                    continue
                if not (own or rule.about(read.text, None, spec)):
                    continue
                header_cell_probe = None
                probe_text = read.text
                if prev_header is not None and len(prev_header.cells) == len(read.cells):
                    labelled = [k for k, c in enumerate(prev_header.cells)
                                if _header_has_label(c, spec)]
                    if not labelled and spec.rule == "set@1":
                        labelled = [k for k, c in enumerate(prev_header.cells)
                                    if _arrow_label_ok(c, ctx, is_header=True)
                                    and _ARROW.search(fold(read.cells[k])) is not None]
                    if len(labelled) == 1:
                        header_cell_probe = prev_header.cells[labelled[0]]
                        probe_text = read.cells[labelled[0]]
                res_h, told_h = _resolve_other(
                    *read_fn(read, probe_text, header_cell_probe, spec, plain), got.value)
                if res_h != "value" or not _values_conflict(
                        spec.rule, got.value, read, probe_text, header_cell_probe, told_h,
                        spec, plain):
                    continue
                is_header_value = True
                support = () if prev_header is None else (prev_header.text,)
            else:
                header = prev_header
                under = header is not None and (
                    any(rule.about("", cell, spec) for cell in header.cells)
                    or (len(header.cells) == len(read.cells)
                        and any(rule.about(rc, hc, spec)
                                for rc, hc in zip(read.cells, header.cells))))
                if not under and not rule.about(read.text, None, spec):
                    continue
                own, another, _ = _naming(read.text, ctx)
                if another or not (own or rule.about(read.text, None, spec)):
                    continue
                support = () if header is None else (header.text,)
            if checked == MAX_OTHER_LINES:
                return True  # G3
            checked += 1
            active = synthetic if synthetic is not None else read
            where, seen = page, shown
            if n or synthetic is not None:  # G1 or paired definition line in its own place
                where = dataclasses.replace(
                    page, lines=page.lines[:i] + (active,) + page.lines[i + 1:])
                seen = shown[:i] + [fold(active.text)] + shown[i + 1:]
            _check(Answer(active.text, support, None), where, ctx, reg, spec, seen, memo,
                   i, beside, tables)
            if beside.second:
                return True
        if other.kind == "header" and other.table is not None and not is_header_value:
            headers[other.table] = other
    return False


def _check(answer: Answer, page: PageLines, ctx: Context, reg: Registry, spec: ProofSpec,
           shown: list[str], memo: dict[str, bool], at: int | None = None,
           beside: _Beside | None = None, tables: _Tables | None = None) -> Checked:
    """Read and check one answer against the page in order; the first failure decides.
    ``shown`` is ``_shown(page)``; ``memo`` is ``_place_above``'s; ``tables`` is
    ``_tables(page)``. With ``at`` (D25), the quote is checked at line index ``at``. With
    ``beside`` (D25), the check runs in fail-closed second-value conflict mode: it reads
    candidate lines and rows with the rule's conflict reader and broad model attribution,
    marks ``beside.second`` on any conflicting sane value or D21 conflict, and enforces the
    D21 row budget (G3)."""
    spans: list[Span] = []
    tables = _tables(page) if tables is None else tables

    def failed(reason: str, check: str, rule: str | None = None) -> Checked:
        return Checked("failed", reason, check, rule, None, tuple(spans))

    # 0. The answer.
    if not _well_formed(answer):
        return failed("no_proof", "answer")
    if answer.quote is None:
        if answer.value is None and not answer.support:
            return Checked("silent", None, None, None, None, ())
        return failed("no_proof", "answer")
    quote = fold(answer.quote)
    if not quote or (beside is None and len(answer.quote) > MAX_QUOTE_CHARS) \
            or len(answer.support) > MAX_SUPPORT:
        return failed("no_proof", "answer")

    # 1. On the page, as the reader was shown it, in whole tokens (A4, A13).
    support = [fold(s) for s in answer.support]
    if at is None:
        hits = [i for i, text in enumerate(shown) if quote in text]
        if not hits:
            return failed("no_proof", "on_page")
        if len(hits) > 1:
            paired_hits = _disambiguate_adjacent_hits(
                page, hits, quote, support, spec, ctx, shown, reg) if beside is None else []
            if len(paired_hits) != 1:
                return failed("cannot_tell", "on_page")
            at = paired_hits[0]
        else:
            at = hits[0]
    line = page.lines[at]
    spans.append(_span("quote", at, quote, ctx))
    text = fold(line.text)
    starts: list[int] = []  # every place the quote stands in its line, overlapping or not
    found = text.find(quote)
    while found != -1:
        if found + len(quote) <= len(shown[at]):
            starts.append(found)
        found = text.find(quote, found + 1)
    if any(_cuts_a_token(text, s, s + len(quote)) for s in starts):
        return failed("no_proof", "on_page")
    # The cells the quote touches, on a row or header line whose cells can be placed.
    bounds = _cell_bounds(line) if line.kind in ("row", "header") else None
    touched: tuple[int, ...] | None = None
    if bounds is not None:
        placed = {tuple(i for i, (left, right) in enumerate(bounds)
                        if left < s + len(quote) and s < right) for s in starts}
        if len(placed) > 1:  # the quote stands in its line in more than one place
            return failed("cannot_tell", "on_page")
        touched = placed.pop()
    if support:
        whole_lines = {t for t in shown if t}
        if any(s not in whole_lines for s in support):
            return failed("no_proof", "on_page")

    # 2. Bound: the header line of the quote's table, the nearest heading above it, or (MODEL-706)
    # an immediate adjacent exact fact-label line directly above a short yes_no@1/set@1 value line.
    header_at = _table_header(page, at, tables) \
        if line.kind == "row" or (beside is not None and line.kind == "header") else None
    heading_at = tables.heading_above[at]
    label_at = (
        at - 1
        if beside is None and at > 0
        and _is_adjacent_label_pair(page, at - 1, at, spec, ctx, shown, reg)
        else None
    )
    bound: dict[str, int] = {}  # role -> line index, in support order; at most one of each
    unbound = False
    extras: list[str] = []
    for s in support:
        if header_at is not None and s == shown[header_at]:
            if "header" in bound:
                unbound = True
                continue
            role, i = "header", header_at
        elif label_at is not None and s == shown[label_at] and "label" not in bound:
            role, i = "label", label_at
        elif heading_at is not None and s == shown[heading_at]:
            if "heading" in bound:
                unbound = True
                continue
            role, i = "heading", heading_at
        elif label_at is not None and s == shown[label_at]:
            unbound = True
            continue
        else:  # another line (checked below for genuinely redundant quote echo / ancestor heading)
            extras.append(s)
            continue
        bound[role] = i
        spans.append(_span(role, i, shown[i], ctx))
    spec_after, spec_known = _spec_words(spec)
    if not unbound and extras:
        redundant_ancestor_ok = (
            "heading" in bound
            or "header" in bound
            or "label" in bound
            or (heading_at is not None
                and _verdict((page.lines[heading_at].text,), ctx, spec_after) == "pass")
            or _verdict((line.text,), ctx) == "pass"
        )
        safe_ancestors = _safe_ancestor_headings(
            page, heading_at, tables, shown, ctx, spec_after, spec) \
            if redundant_ancestor_ok else set()
        seen_quote = False
        seen_ancestors: set[str] = set()
        for s in extras:
            if not seen_quote and s == shown[at]:
                seen_quote = True
            elif s in safe_ancestors and s not in seen_ancestors:
                seen_ancestors.add(s)
            else:
                unbound = True
                break
    if unbound or (beside is None and line.kind == "header") \
            or (header_at is not None and "header" not in bound):
        return failed("cannot_tell", "bound")
    # The header over the quote's row: the bound header line or, in a table with no header line,
    # its first row when that names a model (A20, read for A7 and A15 only; no span, no support).
    header_idx = header_at if "header" in bound else _first_row_header(page, at, ctx, tables)
    # The value's column under that header. In a comparison table (a header cell names a model),
    # the one column whose header names this model and no other (A7, A15). Else, under a bound
    # header (A12): the one header cell holding a label of this fact; or the one cell the quote
    # touches besides the row's first; or the one cell the quote lies in.
    paired_label = _strip_label_colon(page.lines[bound["label"]].text) if "label" in bound else None
    place_at = (
        _adjacent_block_top(page, bound["label"], reg, ctx, shown)
        if "label" in bound else at
    )
    own_text = f"{paired_label}: {answer.quote}" if paired_label is not None else answer.quote
    wide_text = f"{paired_label}: {line.text}" if paired_label is not None else line.text
    if line.kind == "row" and touched:
        wide_text = " | ".join(line.cells[i] for i in touched)
    wide_cells = set(touched) if line.kind == "row" and touched else set(range(len(line.cells)))
    header: Line | None = None
    header_cell = column = None
    no_column = None  # the about_model failure when a comparison table has no column of ours
    comparison = False
    kv_table = False
    if header_idx is not None:
        header = page.lines[header_idx]
        if (not touched or len(header.cells) != len(line.cells)) and beside is None:
            return failed("cannot_tell", "bound")
        named = [_naming(cell, ctx) for cell in header.cells]
        comparison = any(own or other for own, other, _ in named)
        labelled: list[int] = []
        if comparison:
            ours = [i for i, (own, other, _) in enumerate(named) if own and not other]
            # a cell that names this model joined to more (D4) or after an owner (D18), or
            # beside another: not ours, and with a column of ours nothing says which is meant
            loose = [i for i, cell in enumerate(header.cells)
                     if i not in ours and _named_before(cell, ctx)]
            if len(ours) == 1 and not loose and ours[0] < len(line.cells) \
                    and (beside is not None or (touched is not None and ours[0] in touched)):
                column = ours[0]
            no_column = "cannot_tell" if len(ours) + len(loose) > 1 else "no_proof"
        elif header_idx == header_at:
            labelled = [i for i, cell in enumerate(header.cells) if _header_has_label(cell, spec)]
            if not labelled and spec.rule == "set@1":
                labelled = [i for i, cell in enumerate(header.cells)
                            if i < len(line.cells)
                            and _arrow_label_ok(cell, ctx, is_header=True)
                            and _ARROW.search(fold(line.cells[i])) is not None]
            beyond_first = [i for i in (touched or ()) if i != 0]
            if len(labelled) > 1:  # D16: two columns for one fact; nothing says which is meant
                if beside is None:
                    return failed("cannot_tell", "bound")
            elif len(labelled) == 1 and labelled[0] < len(line.cells):
                column = labelled[0]
            elif len(beyond_first) == 1:
                column = beyond_first[0]
            elif touched is not None and len(touched) == 1:
                column = touched[0]
            elif beside is None:
                return failed("cannot_tell", "bound")
        if column is not None:
            header_cell = header.cells[column]
            if bounds is not None and column < len(bounds) and starts:
                left, right = bounds[column]
                s = starts[0]
                own_text = text[max(s, left):min(s + len(quote), right)]
            else:
                own_text = line.cells[column]
            wide_text = line.cells[column]
            wide_cells = {column}
            kv_table = (
                header_idx == header_at
                and not comparison
                and not labelled
                and len(header.cells) == 2
                and len(line.cells) == 2
                and column == 1
                and not has_label(header.cells[0], SUBJECT_WORDS)
                and _is_kv_value_header(header.cells[1])
            )

    # 3. About the fact: the quote's own words, or the header cell of the value's column.
    rule = RULES.get(spec.rule)
    if rule is None:  # not built yet: nothing can prove this fact
        return failed("no_proof", "about_fact")
    if kv_table and not (touched is not None and 0 in touched):
        about_text = f"{line.cells[0]} | {own_text}"
    elif paired_label is not None:
        about_text = own_text
    else:
        about_text = answer.quote
    if comparison and spec.rule == "set@1" and column is not None and line.cells \
            and _arrow_label_ok(line.cells[0], ctx) and _ARROW.search(fold(own_text)):
        about_text = f"{line.cells[0]} | {own_text}"
    if not rule.about(about_text, header_cell, spec):
        return failed("no_proof", "about_fact", spec.rule)

    # 4. About the model (A11, A19, A20, A23): the quote's own line, read with the header cell of
    # the value's column; when it names no model, the place above decides. The lead line and the
    # naming place (the naming heading, else the title) are read together to refuse; only the
    # naming place by itself names this model, for a line above is a neighbour, not a container.
    # Another model's heading over the section beside the quote's own refuses (G4).
    # An id of this model after an owner that is not listed is another owner's copy (D18).
    if _copied(line.text, ctx) or (header is not None and _copied(header.text, ctx)):
        return failed("cannot_tell", "bound", spec.rule)
    if no_column is not None and header_cell is None:
        return failed(no_column, "about_model", spec.rule)
    here = (line.text, header_cell)
    verdict = _verdict(here, ctx)
    above = None
    after = None  # D19: the words that may follow this model's name in a place above
    if verdict is None:
        skip = line.table if comparison else None
        above = _place_above(page, place_at, skip, ctx, memo)
        if _copied(above.naming, ctx):
            return failed("cannot_tell", "bound", spec.rule)
        strict_attr = beside is None
        after = spec_after if strict_attr else _words(reg).after
        verdict = _above_verdict(above.lead, above.naming, ctx, after,
                                 strict=strict_attr,
                                 lead_prose=above.lead_text) or "no_proof"
        if beside is None:
            if verdict == "pass" and _verdict((above.naming,), ctx, after) != "pass":
                verdict = "no_proof"  # this model is named by the lead line only
        elif verdict == "no_proof" and above.lead is None \
                and _verdict((above.naming,), ctx, after, strict=False) is None:
            # Fail-closed second-value attribution: an unattributed line in this model's
            # section (or under an opening lead line naming this model) still belongs to it.
            if (above.far is not None
                    and (_above_verdict(above.far, "", ctx, after, strict=False,
                                        lead_prose=above.far_text) == "pass"
                         or (above.far_text
                             and _loose_prose_lead_names_own(above.far, ctx, after)))) \
                    or (beside.quote_at >= 0
                        and tables.heading_above[at] == tables.heading_above[beside.quote_at]):
                verdict = "pass"
        elif verdict in ("cannot_tell", "no_proof") and above.lead is not None \
                and above.lead_text \
                and _verdict((above.naming,), ctx, after, strict=False) in ("pass", None) \
                and _loose_prose_lead_names_own(above.lead, ctx, after):
            # Fail-closed second-value attribution: a prose lead naming this model beside
            # unclear or extra words still counts as a potential conflict when the enclosing
            # heading/title does not name another model.
            verdict = "pass"
    # D19 is part of the verdict above: in a place above, this model's name joined to a word
    # the check does not know counts as another model's, with what follows from that (A11).
    # The readings from D1 on are asked only of what passes so far, so each may only refuse
    # and none changes the reason of a refusal above (C2). Another model named where this one
    # is not named on the quote's own line is ``no_proof``; beside this model's name it is
    # ``cannot_tell``.
    if verdict == "pass":
        alone = "cannot_tell" if any(_naming(t, ctx)[0] for t in here) else "no_proof"
        if header is not None and column not in (None, 0) \
                and has_label(header.cells[0], SUBJECT_WORDS) \
                and not _naming(line.cells[0], ctx)[0] \
                and not (_naming(header_cell, ctx)[0] and has_label(line.cells[0], spec.labels)):
            # D1: the row's subject is in no list. Not where the header cell over the value
            # names this model and the row's first cell is the fact's label (E1): the corner
            # cell then says what the columns are.
            verdict = alone
        elif _unlisted_name(
                line.cells[0] if beside is not None and line.kind == "row"
                and line.cells and rule.about(line.cells[0], None, spec)
                else line.text, ctx):
            verdict = alone  # D2
        elif beside is None:
            if any(_referenced(t, _D5_REFERENCES) or _qualifier(t) for t in here):
                verdict = "cannot_tell"  # D5, D7
            elif header is not None and _narrowed(line, header, column, reg, spec, ctx):
                verdict = "cannot_tell"  # D22 (a): a column that narrows the row
            elif above is not None and (
                    above.hazard
                    or _unlisted_name(above.naming, ctx)
                    or _unlisted_name(above.lead, ctx)
                    or _referenced_above(above.lead, ctx, _D5_REFERENCES,
                                         prose_lead=above.lead_text)
                    or _referenced(above.naming, _D5_REFERENCES)
                    or _referenced_above(above.far, ctx, _D5_REFERENCES,
                                         prose_lead=above.far_text)
                    or any(_qualifier(t) for t in (above.lead, above.naming, above.far))
                    or (above.near is not None and _points_away(
                        above.near, ctx,
                        prose_lead=(above.near_is_lead and above.lead_text)))
                    or any(_points_away(t, ctx) for t in above.headings)
                    or (above.far is not None
                        and _above_verdict(above.far, above.naming, ctx, after,
                                           lead_prose=above.far_text) != "pass")):
                verdict = "cannot_tell"  # D5, D7 in the place above; D8 (a) to (c)
            elif above is not None and (
                    any(_unknown_word(t, ctx, spec_known, spec=spec) for t in above.headings)
                    or (_short_lead_in(above.near, ctx)
                        and _unknown_word(above.near or "", ctx, spec_known, spec=spec))
                    or _scoping_caption(above.near, ctx, spec)):
                verdict = "cannot_tell"  # D22 (b), (c): a word the check does not know, between
            elif _note_refuses(_line_below(page, at, tables), ctx, spec_after, spec):
                verdict = "cannot_tell"  # D9
            elif above is not None \
                    and _another_models_heading(above.side, ctx, spec_known):
                verdict = "cannot_tell"  # G4, asked of the quote: the section beside is another's
    if verdict != "pass":
        return failed(verdict, "about_model", spec.rule)

    # 5. Read: from the quote's own words, then once more from the wider text, which may only
    # refuse (A10); then the text beside, above and directly below the value may refuse (A18, A24,
    # D10, E3); then a one-cell row, a heading or a lead-in above the value that holds a word the
    # check does not know refuses (G2); then another row for the same model with another value
    # refuses, and where no header row stands over the table, another row with the same first
    # cell (D21). The rule is given the bound heading's text in ``ctx.heading`` and nothing
    # else of the page above. A row with no header over it is one statement (D13): the rule
    # reads the whole row too, and when its first cell holds the label, the value stands in
    # the second (D17).
    if beside is not None:
        heading = page.lines[heading_at].text if heading_at is not None else None
        rctx = dataclasses.replace(ctx, heading=heading, other=True)
        read_fn = rule.read_other or rule.read
        row_line = dataclasses.replace(line, kind="row") if line.kind == "header" else line
        result, value = _resolve_other(
            *read_fn(row_line, own_text, header_cell, spec, rctx), beside.quote_value)
        if result != "value":
            return failed("cannot_tell" if result == "cannot_tell" else "no_proof", "read",
                          spec.rule)
        if _values_conflict(spec.rule, beside.quote_value, row_line, own_text, header_cell,
                            value, spec, rctx):
            check = _sanity(value, spec, ctx, reg)
            if check is not None:
                return failed("sanity", check, spec.rule)
            beside.second = True
            return Checked("proved", None, None, spec.rule, value, tuple(spans))
        headerless = line.kind == "row" and header is None
        twice = False
        if line.kind == "row" and (column is not None or headerless):
            beside.left -= beside.sizes.get(line.table, 0)
            twice = beside.left < 0  # G3: more rows than D21 may read beside the rows checked
        if not twice and line.kind == "row" and column is not None:
            twice = _told_twice(page, at, header, column, header_cell, value, rule, spec, rctx,
                                tables)  # D21
        if not twice and headerless:
            twice = _told_twice_bare(page, at, value, rule, spec, rctx, tables)  # D21 (b)
        if twice:
            beside.second = True
            return failed("cannot_tell", "about_model", spec.rule)
        return Checked("proved", None, None, spec.rule, value, tuple(spans))

    if line.struck:
        return failed("cannot_tell", "read", spec.rule)
    heading = page.lines[bound["heading"]].text if "heading" in bound else None
    rctx = dataclasses.replace(ctx, heading=heading, other=False)
    headerless = line.kind == "row" and header is None
    result, value = rule.read(line, own_text, header_cell, spec, rctx)
    wider = [wide_text] + ([line.text] if headerless and line.text != wide_text else [])
    if headerless and len(line.cells) > 2 and rule.about(line.cells[0], None, spec):
        wider.append(None)  # D17: the label and the second cell alone, as a row of two cells
    for text in wider:
        if result != "value":
            break
        if text is None:
            two = Line(" | ".join(line.cells[:2]), "row", table=line.table, cells=line.cells[:2])
            wide, wide_value = rule.read(two, two.text, None, spec, rctx)
            if wide != "value" or wide_value != value:
                result = "cannot_tell"
            continue
        wide, wide_value = rule.read(line, text, header_cell, spec, rctx)
        if wide == "value" and wide_value != value:
            result = "cannot_tell"
        elif wide != "value":
            result = wide
    if result == "value":
        full, scale = _beside(line, header_cell, column, wide_cells, ctx) \
            if line.kind == "row" else ([], [])
        first_cell, around, scale_only = _around(page, place_at, header, column, heading_at,
                                                 tables)  # D10 (b), (c)
        around = [_without_names(fold(t), ctx) for t in around]
        scale += [_without_names(fold(t), ctx) for t in first_cell + scale_only] + around
        scale += [_without_names(fold(t), ctx)  # D10 (d): the scale question and no more
                  for t in [_line_below(page, at, tables), *_rows_below(page, at, tables)]
                  if t is not None]
        if (rule.refuses is not None and any(rule.refuses(t, spec) for t in full)) \
                or (rule.scale is not None and any(rule.scale(t, spec) for t in scale)) \
                or any(_spans(t, STATUS_WORDS) for t in around):  # E3
            result = "cannot_tell"
    if result == "value" and line.kind == "row":
        if header is not None and column != 0 \
                and not _first_header_known(header.cells[0], spec, rctx):
            result = "cannot_tell"  # D14
        elif header is not None and _notes_refuse(line, header, column):
            result = "cannot_tell"  # D15
        elif _denied(line, header, column, reg, ctx):
            result = "cannot_tell"  # D12
    if result == "cannot_tell":
        return failed("cannot_tell", "read", spec.rule)
    if result != "value":
        return failed("no_proof", "read", spec.rule)
    if _unknown_above(page, place_at, above is None, heading_at, ctx, spec_known, tables, spec):
        return failed("cannot_tell", "about_model", spec.rule)  # G2: asked of the quote
    twice = False
    if line.kind == "row" and column is not None:
        twice = _told_twice(page, at, header, column, header_cell, value, rule, spec, rctx,
                            tables)  # D21
    if not twice and headerless:
        twice = _told_twice_bare(page, at, value, rule, spec, rctx, tables)  # D21 (b)
    if twice:
        return failed("cannot_tell", "about_model", spec.rule)

    # 6. Sane.
    check = _sanity(value, spec, ctx, reg)
    if check is not None:
        return failed("sanity", check, spec.rule)
    return Checked("proved", None, None, spec.rule, value, tuple(spans))


def value_key(value: JsonValue, facet_id: str) -> str:
    """A template @2 value in one exact spelling, the key every comparison of two @2 values
    reads: its JSON spelling, so its type and every member alike (``128000``, ``128000.0`` and
    ``"128000"`` are three values), with no rounding; a set fact's list of members as the
    unordered set of their exact spellings. The checks that bind an @1 block to its logged
    agreement read it after folding a whole-number float into its integer (MODEL-656,
    ``quarantine_clearing._canonical``); ``cited_reader.canonical`` stays the spelling of an @2
    value re-read against a value filed under @1."""
    import json

    def spelled(item: object) -> str:
        return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    try:
        kind = _registry.default().facet(facet_id).value_type.kind
    except KeyError:
        kind = None
    if isinstance(value, list) and kind in {"set", "string_set"}:
        return "set:" + spelled(sorted({spelled(member) for member in value}))
    return spelled(value)


def outcome_of(checked: Sequence[Checked], facet_id: str) -> str:
    """The outcome of one attempt from its two readers' results (9.5): both proved the same
    value, ``filed``; both proved, values that differ, ``conflict``; one proved and the other
    silent or failed, ``found_by_one``; both silent, ``silence``; any other pair, ``not_found``.
    Two values are the same when their ``value_key`` is one.
    Raises ``ValueError`` unless it is given exactly two ``Checked`` of a known status."""
    results = tuple(checked) if isinstance(checked, Sequence) else ()
    if len(results) != 2 or not all(isinstance(c, Checked) and c.status in STATUSES
                                    for c in results):
        raise ValueError("an outcome is read from exactly two checked answers")
    one, other = results
    if one.status == other.status == "proved":
        same = value_key(one.value, facet_id) == value_key(other.value, facet_id)
        return "filed" if same else "conflict"
    if "proved" in (one.status, other.status):
        return "found_by_one"
    if one.status == other.status == "silent":
        return "silence"
    return "not_found"


# ── what blocks: only a conflict (9.6) ─────────────────────────────────────────────────────

#: The ``kind`` of the line the gate writes, under template @2, when a line of a conflict is no
#: longer on the page (9.10): ``stale`` lists the ``quarantine_clearing.line_hash`` of each
#: attempt line it names.
STALE_KIND = "stale"
_LINE_HASH = re.compile(r"sha256:[0-9a-f]{64}")


def is_v2(entry: Mapping[str, Any]) -> bool:
    """Whether an attempt line was written under ``cited_reader.TEMPLATE_V2``: a read, or a stale
    line. A confirmation line names ``CONFIRM_TEMPLATE`` and is not one."""
    from decision.cited_reader import TEMPLATE_V2

    return isinstance(entry, Mapping) and entry.get("template") == TEMPLATE_V2


def _counted(entry: Mapping[str, Any]) -> bool:
    """A template @2 read that counts toward a conflict: complete, with an outcome of
    ``OUTCOMES``, written by the harness, by two readers of two distinct known families (the
    @1 gate's ``cited_change._check_identities``). A stale line, an incomplete line and a
    confirmation line do not count."""
    from types import SimpleNamespace

    from decision.cited_change import _check_identities

    if not (is_v2(entry) and entry.get("kind") != STALE_KIND and entry.get("complete") is True
            and entry.get("harness") is True and entry.get("outcome") in OUTCOMES):
        return False
    readers = entry.get("readers")
    if not isinstance(readers, list) or len(readers) != 2 \
            or not all(isinstance(r, Mapping) for r in readers):
        return False
    return _check_identities([SimpleNamespace(**{k: r.get(k) for k in
                                                 ("reader_id", "family", "version")})
                              for r in readers]) is None


def proved_values(entry: Mapping[str, Any], facet_id: str, *, exact: bool = False
                  ) -> tuple[str, ...]:
    """The values code proved on a template @2 read, one per reader whose ``proof`` is
    ``proved``, each spelled by ``cited_reader.canonical``, or with ``exact`` by ``value_key``
    (to be compared with another @2 value). ``()`` for a line that does not count toward a
    conflict (``_counted``). The checks that bind an @1 block to its logged agreement read
    ``quarantine_clearing.proved_spellings`` instead (MODEL-656)."""
    from decision.cited_reader import canonical

    if not _counted(entry):
        return ()
    spell = value_key if exact else canonical
    return tuple(spell(reader.get("value"), facet_id) for reader in entry["readers"]
                 if reader.get("proof") == "proved")


def stale_lines(entries: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """The line hashes the stale lines among ``entries`` name: each a template @2 line written by
    the harness from the gate's own fetch (``own_fetch`` true), of ``kind`` ``STALE_KIND``, whose
    ``stale`` lists hashes of the form ``sha256:`` and 64 lowercase hex digits. Any other entry,
    and any other item of ``stale``, names nothing: bytes a caller supplies, or reads through its
    own transport, never take a read out."""
    out: set[str] = set()
    for entry in entries:
        if not (is_v2(entry) and entry.get("kind") == STALE_KIND
                and entry.get("harness") is True and entry.get("own_fetch") is True):
            continue
        named = entry.get("stale")
        if isinstance(named, list):
            out.update(h for h in named if isinstance(h, str) and _LINE_HASH.fullmatch(h))
    return frozenset(out)


def conflict(entries: Sequence[Mapping[str, Any]], facet_id: str, *,
             raws: Sequence[str]) -> tuple[str, ...] | None:
    """The line hashes (``quarantine_clearing.line_hash``, in log order, each once) of the
    template @2 reads among ``entries`` that prove a value, when they prove more than one value
    between them, in one line or across lines and pages, by ``value_key``; ``None`` when they
    prove at most one. Only a read that counts (``_counted``) and that no stale line among
    ``entries`` names (``stale_lines``) proves a value here. ``raws[i]`` is the exact log line
    of ``entries[i]``, both from one ``quarantine_clearing.AttemptLog``; ``ValueError`` when
    they are not of one length or a line does not read as its entry."""
    import json

    from decision.quarantine_clearing import line_hash

    if isinstance(raws, (str, bytes)) or len(raws) != len(entries):
        raise ValueError("raws are the exact log lines of entries, one for each")
    stale = stale_lines(entries)
    values: set[str] = set()
    named: list[str] = []
    for entry, raw in zip(entries, raws, strict=True):
        if not is_v2(entry):
            continue
        if not isinstance(raw, str) or json.loads(raw) != entry:
            raise ValueError("a raw line does not read as its entry")
        digest = line_hash(raw)
        proved = proved_values(entry, facet_id, exact=True) if digest not in stale else ()
        if proved:
            values.update(proved)
            if digest not in named:
                named.append(digest)
    return tuple(named) if len(values) > 1 else None
