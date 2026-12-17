"""Key-value and governance prose extractors."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import replace
from urllib.parse import urlsplit

from decision.model import DETERMINISTIC, VerificationActor
from decision.regions import PROVIDER_REGIONS
from ..catalogue import _KEY_LINE, _LIST_ITEM, _hf_bound_subject
from .licence_binding import _catalogue_ids
from .metric_price import _OTHER_TIER, _SECTION_WORDS
from ..identity import _published_subject, normalise_name
from ..models import Claim, Reading, VERIFY_AGENT, _label, parse_quantity

_KEY_VALUE = re.compile(r"^([^:|]{1,60}?)\s*:\s+(.+)$")
_SUBJECT_KEYS = frozenset({"model", "model name", "name"})
_DATE_KEYS = frozenset({"date", "as of", "evaluated", "updated", "last updated"})


def _model_title(title: str, names: Sequence[str]) -> str:
    if _published_subject(title, names):
        return title
    title = re.sub(r"(?i)^Model Card for\s+", "", title)
    title = re.sub(r"(?i)\s+Model Card$", "", title)
    if _published_subject(title, names):
        return title
    return re.split(r":\s+", title, maxsplit=1)[0].strip()


def _metadata_prefix_length(lines: Sequence[str]) -> int:
    """Recognise normalised YAML front matter, including folded text and lists."""
    if not lines or not _KEY_LINE.match(lines[0]):
        return 0
    continuation = False
    for i, line in enumerate(lines):
        if re.match(r"#{1,6}\s", line):
            return i
        key = _KEY_LINE.match(line)
        if key:
            continuation = key.group("value") in {None, "|", "|-", ">", ">-"}
        elif _LIST_ITEM.match(line):
            continue
        elif not continuation:
            return i
    return len(lines)


def _subject_sections(claim: Claim, text: str, *, page_url: str | None = None
                      ) -> list[tuple[str | None, list[str]]]:
    """Keep label/value blocks under their own published model title.

    Explicit titles close the preceding block, including titles of other models.
    A plain title immediately above a label does too, as on HTML pages whose
    normalised text no longer carries heading markup.
    """
    lines: list[str] = []
    fence: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fence = None if fence == line[:3] else line[:3]
            continue
        if line and fence is None:
            lines.append(line)
    labels = {_label(claim), "input", "output", "cached input", "cached tokens",
              "context", "context window", "max output", "max output tokens",
              "function calling", "tool calling", "structured outputs", "streaming",
              "reasoning effort", "thinking", "batch api", "batch api price",
              "standard", "batch", "flex", "priority"}
    metadata_end = _metadata_prefix_length(lines)
    initial_subject = None
    if page_url and urlsplit(page_url).path.endswith("/README.md"):
        repository_claim = claim
        if claim.subject in claim.names and claim.subject in _catalogue_ids():
            aliases = tuple(name for name in claim.names if name != claim.subject)
            if aliases:
                repository_claim = replace(claim, names=aliases)
        initial_subject = _hf_bound_subject(repository_claim, text, page_url)
    generic_words = (_SECTION_WORDS | {"features", "capabilities", "specifications", "specs",
                                      "modalities", "introduction", "description", "tokenizer",
                                      "chat", "template", "encoding", "core"})
    sections: list[tuple[str | None, list[str]]] = []
    heading_owners: list[tuple[int, str | None]] = []
    subject = initial_subject
    block: list[str] = []
    for i, line in enumerate(lines):
        title = line
        heading = re.fullmatch(r"#{1,6}\s+(.+)", line)
        declaration = re.fullmatch(r"(?i)(?:model|model name|name)\s*[:|]\s*(.+)", line)
        named_feature = re.match(r"(?i)^([^:]+):\s*(?:supports?|offers?|provides?|includes?)\b", line)
        feature_list = re.fullmatch(
            r"(?i)(.+?)\s+(?:includes|offers|provides|has)\s+the following\s+"
            r"(?:capabilities|features|architectural choices)\s*:", line)
        if heading:
            title = _model_title(heading.group(1), claim.names)
        elif declaration:
            title = declaration.group(1)
        elif named_feature:
            title = named_feature.group(1)
        elif feature_list:
            title = feature_list.group(1)
        published = _published_subject(title, claim.names)
        next_line = lines[i + 1] if i + 1 < len(lines) else ""
        inverse_label = any(normalise_name(next_line).endswith(" " + label)
                            and parse_quantity(" ".join(next_line.split()[:-len(label.split())]))
                            is not None for label in labels)
        plain_title = (i >= metadata_end and "|" not in line and ":" not in line
                       and not line.startswith(("<", "- ", "* "))
                       and not next_line.startswith("<")
                       and re.search(r"[.!?](?:\s|$)", line) is None
                       and (normalise_name(next_line) in labels or _KEY_VALUE.match(next_line)
                            or inverse_label)
                       and normalise_name(line) not in labels
                       and re.search(r"[A-Za-z]", line) is not None
                       and parse_quantity(line) is None)
        price_tier = (claim.field.startswith("offering.price.")
                      and re.fullmatch(r"(?i)priority|flex|fine[- ]tuning|training|fast", title))
        if published or heading or declaration or named_feature or feature_list or plain_title or price_tier:
            generic_label = normalise_name(title)
            generic = not (declaration or named_feature or feature_list) and (
                set(generic_label.split()) <= generic_words
                or generic_label in {"chat completions", "built in tools"}
                or (not claim.field.startswith("offering.price.")
                    and generic_label in {"sale price", "m tokens"})
                or re.fullmatch(r"(?:(?:cached|batch) )?(?:input|output)(?: price| m tokens)?",
                                generic_label) is not None)
            if claim.field.startswith("offering.price.") and _OTHER_TIER.search(title):
                generic = False
            if heading:
                depth = len(line) - len(line.lstrip("#"))
                while heading_owners and heading_owners[-1][0] >= depth:
                    heading_owners.pop()
                inherited = heading_owners[-1][1] if heading_owners else initial_subject
                owner = published or (inherited if generic else None)
                heading_owners.append((depth, owner))
                if generic and subject != owner:
                    if block:
                        sections.append((subject, block))
                    subject, block = owner, []
            if published or not generic:
                owns_metadata = (published and heading and not sections and subject is None
                                 and metadata_end == i and i > 0
                                 and not any(key in _SUBJECT_KEYS
                                             for key in KeyValueExtractor._pairs("\n".join(block))))
                if block and not owns_metadata:
                    sections.append((subject, block))
                subject, block = published, block if owns_metadata else []
        block.append(line)
    if block:
        sections.append((subject, block))
    return sections


class KeyValueExtractor:
    """``Key: value`` lists about one subject, which the region names under a ``Model``
    (or ``Name``) key.

    It abstains (returns no reading) unless a section names the claim's model (MODEL-603): "the
    model's name was not found" is not a mismatch. For a claimed value, a named section that
    does not state the key is no reading either: an absent label is no evidence against a
    value. An absence claim keeps the named, scoped reading that the absence rules decide
    (``_absence_block``, unchanged); the rule-15 gate counts it as no reading
    (``cited_change._engine_reads``), so it never stands in for two readers."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="key-value-match@1")

    @staticmethod
    def _pairs(text: str) -> dict[str, str]:
        pairs: dict[str, str] = {}
        for line in text.splitlines():
            if m := _KEY_VALUE.match(line.strip()):
                key = normalise_name(m.group(1))
                if key in _SUBJECT_KEYS and line.lstrip().startswith(("- ", "* ")):
                    continue  # A nested model-index entry does not rename the page.
                pairs.setdefault(key, m.group(2).strip())
        return pairs

    def accepts(self, text: str) -> bool:
        return len(self._pairs(text)) >= 2

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        readings = []
        for subject, lines in _subject_sections(claim, text, page_url=page_url):
            pairs = self._pairs("\n".join(lines))
            stated = next((v for k, v in pairs.items() if k in _SUBJECT_KEYS), None)
            if stated is not None:
                subject = _published_subject(stated, claim.names)
            date_ = next((v for k, v in pairs.items() if k in _DATE_KEYS), None)
            readings.append(Reading(subject=subject, value=pairs.get(_label(claim)),
                                    unit=pairs.get("unit"),
                                    conditions={"effort": pairs.get("effort"),
                                                "harness": pairs.get("harness"), "date": date_}))
        # MODEL-603: a section the reader cannot name is no reading, so "the model's name was
        # not found" never becomes a mismatch. For a claimed value, a named section that does not
        # state the key is no reading either: an absent label is no evidence against a value.
        # An absence claim keeps the named, scoped reading the absence rules decide
        # (``_absence_block``); the rule-15 gate counts it as no reading (``_engine_reads``).
        # A named section that states a value outranks one that does not, as before.
        named = [r for r in readings if r.subject]
        if claim.value is not None or any(r.value is not None for r in named):
            return [r for r in named if r.value is not None]
        return named


#: Gap stops at a sentence or block break, so a heading cannot take the next block's count.
_RETENTION_DAYS = re.compile(
    r"(?is)(?:retained|stored)(?:(?![.!?](?:\s+|$)|\n).){0,100}?\b(\d+)\s*days?"
)
#: A clause conditioned on a model set or a mode head, not a later mention of "mode".
_RETENTION_SCOPE_BEGIN = re.compile(
    r"(?is)^for models requiring\b|^for the\b[^:.]+?\bmode\b\s*:"
)
#: A dot between digits is a version (5.1), not the end of the model list.
_RETENTION_CURRENTLY = re.compile(
    r"\b(?i:currently)\s+[A-Z](?:[^.:;)]|\.(?=\d))*"
)
#: Block-level tags whose edges are clause breaks. Other tags drop; their text stays.
_HTML_BLOCK = re.compile(
    r"(?i)</?p(?:\s[^>]*)?>|</?li(?:\s[^>]*)?>|<br(?:\s[^>]*)?/?>"
    r"|</?h[1-6](?:\s[^>]*)?>|</div(?:\s[^>]*)?>|</?t[dh](?:\s[^>]*)?>"
)
_HTML_TAG = re.compile(r"<[^>]+>")
_CLAUSE_BREAK = re.compile(r"[.!?](?:\s+|$)|\n+")
#: Sentence/block break allowing closing quotes/brackets after punctuation (e.g. ``'DataZone.' ``).
_PROSE_SENTENCE_BREAK = re.compile(r"""[.!?]['"”’)\]]*(?:\s+|$)|\n+""")
#: Strip trailing non-question sentence terminator (keeping ``)`` before ``.`` intact).
_SENTENCE_END_NON_QUESTION = re.compile(r"""[.!]['"”’)\]]*$""")
#: Registered global offering regions that guarantee no country (MODEL-635).
_GLOBAL_UNBOUNDED_REGIONS: frozenset[str] = frozenset(
    name for name, countries in PROVIDER_REGIONS.items()
    if countries is None and (name == "global" or name.startswith("global-"))
)
_GLOBAL_DEPLOYMENT_CUE = re.compile(
    r"""(?i)(?:\bdeployment(?:\s+type)?s?\s+labeled\s+['"‘“]?global(?![\w-])['"’”,]*"""
    r"""|(?<![\w-])global\s+(?:deployment(?:\s+type)?s?|endpoints?|standard|batch|inference|routing|tier)\b)"""
)
#: Closed prefix allowlist before the Global deployment cue so unrelated subjects (logs,
#: telemetry, billing, metadata) or question/conditional lead-ins abstain.
_GLOBAL_PREFIX = re.compile(
    r"(?i)^(?:\s*"
    r"|(?:for|with|in|on|under|using)\s+(?:(?:any|all|a|the)\s+)?"
    r"|(?:(?:your|customer|user|api|all|the|model)\s+)?"
    r"(?:prompts?|requests?|inputs?|customer\s+data|data|inference|processing|data\s+processing)"
    r"(?:\s+and\s+(?:responses?|outputs?|completions?))?"
    r"\s+(?:for|in|on|from|of|using|with)\s+(?:(?:any|all|a|the)\s+)?"
    r")$"
)
#: Closed bridge allowlist between the Global deployment cue and the processing verb so only
#: direct processing of the Global deployment/endpoint or explicit data/prompt/request/inference
#: subjects pass (never logs, telemetry, billing, metadata, or a different deployment subject).
_GLOBAL_DATA_BRIDGE = re.compile(
    r"""(?i)^(?:\s*|\s*(?:,|['’]s?)?\s*"""
    r"""(?:(?:your|customer|user|api|all|the|model)\s+)?"""
    r"""(?:prompts?|requests?|inputs?|customer\s+data|data|inference|processing|data\s+processing)"""
    r"""(?:\s+and\s+(?:responses?|outputs?|completions?))?"""
    r"""\s*)$"""
)
#: Single provider-name word inside ``sold by <provider>`` (1-3 words, no scoping prepositions).
_PROVIDER_WORD = (
    r"(?!(?:in|for|from|at|within|across|of|to|on|under|by|via)\b)"
    r"[a-z0-9]+(?:-[a-z0-9]+)*"
)
#: Fail-closed allowlist for an unbounded global-processing sentence ending: after ``in any ...``,
#: accept only end-of-sentence or ``where the [relevant] model [sold by <1-3 words>] is
#: deployed/available`` (with optional benign region-availability link note). Any other trailing
#: modifier, parenthesis, comma, colon, dash, or bound abstains.
_UNBOUNDED_ANY_REGION = re.compile(
    r"(?i)\b(?:(?P<verb>(?:may|can|will)\s+(?:be\s+processed|occur)|are\s+processed)"
    r"|(?:may|can|will)\s+process\s+(?:prompts|requests|inputs|customer\s+data|data)"
    r"(?:\s+and\s+(?:responses|outputs|completions))?)"
    r"\s+in\s+any\s+(?:(?:available|supported|commercial|cloud|global|provider)\s+)?"
    r"(?:geograph(?:y|ies)|regions?|countr(?:y|ies)|locations?|data\s*centers?)"
    r"(?:\s+where\s+the\s+(?:relevant\s+)?model"
    rf"(?:\s+sold\s+by\s+{_PROVIDER_WORD}(?:\s+{_PROVIDER_WORD}){{0,2}})?"
    r"\s+is\s+(?:deployed|available)"
    r"(?:\s*\(\s*learn\s+more\s+about\s+region\s+availability"
    r"(?:\s+of\s+models)?\s*\))?)?"
    r"\s*$"
)
#: Subject word required before ``occur`` so "Global deployments may occur in any region" abstains.
_OCCUR_SUBJECT = re.compile(r"(?i)\b(?:inference|processing|prompts?|requests?|inputs?|data)\b")
#: Refuse any negation, restriction, contrast, conditional, non-inference artifact (logs,
#: telemetry, billing, metadata), or EU/EEA/zone mention in the sentence.
_GLOBAL_EU_RESIDENT_REFUSE = re.compile(
    r"(?i)\b(?:not|no|never|cannot|can['’]t|won['’]t|don['’]t|doesn['’]t|isn['’]t|aren['’]t|"
    r"only|exclusively|except|unless|but|however|although|though|"
    r"data\s*zone|unlike|while|whereas|contrast|compared|if|when|neither|nor|"
    r"eu|eea|europe(?:an)?|residen\w*|boundary|outside|within|inside|"
    r"logs?|logging|telemetry|billing|metadata|metrics|analytics|audit\w*|diagnostic\w*)\b"
)


def _prose_sentences(prose: str) -> list[str]:
    """Split prose into sentences while preserving terminating punctuation (e.g. ``?``)."""
    sentences: list[str] = []
    start = 0
    for match in _PROSE_SENTENCE_BREAK.finditer(prose):
        piece = prose[start:match.end()].strip()
        if piece:
            sentences.append(piece)
        start = match.end()
    if start < len(prose):
        piece = prose[start:].strip()
        if piece:
            sentences.append(piece)
    return sentences


def _offering_region(subject: str) -> str | None:
    """The region segment of a five-part offering id, else ``None``."""
    parts = subject.split("/")
    if len(parts) != 5 or parts[1] == "subscription":
        return None
    return parts[3]


def _has_global_unbounded_processing(text: str) -> bool:
    """True when a single declarative prose sentence explicitly states Global deployments/endpoints
    process prompts/requests/data in any geography/region with no bound, contrast, conditional,
    question, semicolon split, non-inference artifact subject, or EU/residency qualification."""
    prose = _region_prose(text)
    for sentence in _prose_sentences(prose):
        raw = " ".join(sentence.split())
        if not raw or "?" in raw or ";" in raw:
            continue
        body = _SENTENCE_END_NON_QUESTION.sub("", raw).strip()
        if not body or _GLOBAL_EU_RESIDENT_REFUSE.search(body):
            continue
        cue = _GLOBAL_DEPLOYMENT_CUE.search(body)
        processed = _UNBOUNDED_ANY_REGION.search(body)
        if cue is None or processed is None or cue.end() > processed.start():
            continue
        if not _GLOBAL_PREFIX.match(body[:cue.start()]):
            continue
        if not _GLOBAL_DATA_BRIDGE.match(body[cue.end():processed.start()]):
            continue
        verb = processed.group("verb")
        if verb and verb.casefold().endswith("occur") and not _OCCUR_SUBJECT.search(
            body[:processed.start()]
        ):
            continue
        return True
    return False


def _global_non_eu_resident(claim: Claim, text: str) -> Reading | None:
    """Read ``offering.eu_resident = false`` only for a registered unbounded global-region
    offering when a single prose sentence explicitly states unbounded global processing."""
    region = _offering_region(claim.subject)
    if region not in _GLOBAL_UNBOUNDED_REGIONS:
        return None
    if _has_global_unbounded_processing(text):
        return Reading(claim.names[0], "false")
    return None


def _region_prose(text: str) -> str:
    """HTML region text as prose. Plain text, with no tag and no entity, is unchanged."""
    if "<" not in text and "&" not in text:
        return text
    broken = _HTML_BLOCK.sub("\n", text)
    return html.unescape(_HTML_TAG.sub("", broken))


def _clause_around(text: str, start: int, end: int) -> str:
    """The sentence or block containing ``text[start:end]``. Newlines are breaks too."""
    begin = 0
    for mark in _CLAUSE_BREAK.finditer(text[:start]):
        begin = mark.end()
    tail = _CLAUSE_BREAK.search(text[end:])
    stop = len(text) if tail is None else end + tail.end()
    return text[begin:stop]


def _retention_scope(clause: str) -> str | None:
    """The conditioning phrase, or ``None`` when the clause states a period outright."""
    body = clause.strip()
    parts: list[str] = []
    if _RETENTION_SCOPE_BEGIN.match(body):
        head, sep, _rest = body.partition(":")
        parts.append(head if sep else body)
    currently = _RETENTION_CURRENTLY.search(body)
    if currently:
        parts.append(currently.group(0))
    return " ".join(parts) or None


def _scope_subject(scope: str, names: tuple[str, ...]) -> str | None:
    listed = _RETENTION_CURRENTLY.search(scope)
    if listed is None:
        return None
    candidates = re.split(r"(?i),|\band\b", re.sub(r"(?i)^currently\s+", "", listed.group(0)))
    return next((subject for candidate in candidates
                 if (subject := _published_subject(candidate, names))), None)


def _retention_days(claim: Claim, text: str) -> Reading | None:
    """The first day count whose own clause is unscoped or names this subject.

    A count after "For models requiring …", "For the … mode:", or "currently
    <models>" applies only when that condition names one of ``claim.names``.
    The clause is the one around the count, not the one around an earlier
    "retained" or "stored".
    """
    text = _region_prose(text)
    for match in _RETENTION_DAYS.finditer(text):
        scope = _retention_scope(_clause_around(text, match.start(1), match.end(1)))
        subject = claim.names[0] if scope is None else _scope_subject(scope, claim.names)
        if subject is not None:
            return Reading(subject, match.group(1), "days")
    return None


class GovernanceProseExtractor:
    """Read explicit provider-wide governance statements with fixed phrase rules."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="governance-prose@1")

    def accepts(self, text: str) -> bool:
        corpus = text.casefold()
        if any(term in corpus for term in ("train", "retention", "retained", "stored",
                                           "soc 2", "business associate agreement", "baa")):
            return True
        return _has_global_unbounded_processing(text)

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        corpus = text.casefold()
        subject = claim.names[0]
        if claim.field == "offering.data.trains_on_customer_data":
            phrases = ("does not use your prompts", "never trains on your api",
                       "not used to train", "not fine-tuned or lora-adapted with customer data")
            if any(phrase in corpus for phrase in phrases):
                return [Reading(subject, "false")]
        elif claim.field == "offering.data.zero_retention":
            if "guaranteed zero data retention" in corpus and "use vertex ai" in corpus:
                return [Reading(subject, "false")]
            if "never persisted to disk" in corpus or "no storage of prompts" in corpus:
                return [Reading(subject, "true")]
        elif claim.field == "offering.data.retention":
            reading = _retention_days(claim, text)
            if reading is not None:
                return [reading]
        elif claim.field == "offering.eu_resident":
            reading = _global_non_eu_resident(claim, text)
            if reading is not None:
                return [reading]
        elif claim.field == "offering.attestation.soc2":
            if re.search(r"(?i)SOC\s*2\s*Type\s*(?:2|II)", text):
                return [Reading(subject, "SOC 2 Type 2")]
        elif claim.field == "offering.attestation.baa":
            if "business associate agreement" in corpus and any(
                phrase in corpus
                for phrase in ("review and accept", "enter into an agreement")
            ):
                return [Reading(subject, "BAA available")]
        return []
