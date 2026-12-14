"""LLM licence extractor and operative-sentence template extractor."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import field
from decimal import Decimal
from functools import cache
from html.parser import HTMLParser
from typing import NamedTuple

from pydantic import JsonValue

from decision.model import DETERMINISTIC, VerificationActor
from decision.registry import default as default_registry
from .licence_binding import (
    LICENCE_PROMPT,
    _as_licence_value,
    _licence_prompt,
    _licence_subject,
    _strip_fence,
    exact_licence_binding,
)
from .licence_canonical_texts import _LICENCE_QUOTE_CHARS
from .llm import LLMCache, _load_reply
from ..identity import normalise_name
from ..models import Claim, ExtractorError, Reading, VERIFY_AGENT, parse_quantity

class LicenceExtractor:
    """Reads one ``licence.*`` value from a licence or terms document.

    It uses the same injected ``complete(prompt)``, cache and call budget as
    ``LLMExtractor``. The prompt gives the facet's definition, the reading
    rule for that facet, and the allowed values. It never shows the collector's
    value. A missing or non-verbatim
    clause is unparseable, so it is not evidence. A licence does not name the
    model: the reading's subject is the claim's name only when a binding page
    passes :func:`licence_is_bound`. A licence bound to ``claim.base_model``
    also names the subject when the page's YAML front matter lists that base
    and the licence requires derivatives to carry its terms.
    """

    def __init__(self, complete: Callable[[str], str], *, agent: str, model: str,
                 model_family: str, cache: LLMCache | None = None) -> None:
        self.complete = complete
        self.cache = cache
        self.actor = VerificationActor(
            agent=agent, model_family=model_family, method=f"licence-extract:{model}",
        )

    def accepts(self, text: str) -> bool:
        # Selected only for a licence claim cited to a licence or terms source.
        return False

    def extract(self, claim: Claim, text: str, *,
                cache_key: tuple[str, ...] | None = None,
                bindings: Sequence[str] = (),
                binding_urls: Sequence[str | None] | None = None,
                licence_url: str | None = None) -> list[Reading]:
        prompt, bound = _licence_prompt(claim, text)
        reply, store_key = _load_reply(
            self.complete, self.cache, LICENCE_PROMPT, prompt, cache_key, bound=bound,
        )
        try:
            data = json.loads(_strip_fence(reply))
            if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
                data = data[0]
            if not isinstance(data, dict):
                raise ValueError("not an object")
            clauses = data.get("clauses")
            if not isinstance(clauses, list) or not clauses:
                raise ValueError("clauses are missing")
            normal_text = normalise_name(text)
            for clause in clauses:
                if not isinstance(clause, str) or not clause.strip() \
                        or normalise_name(clause) not in normal_text:
                    raise ValueError("quoted clause is missing or is not verbatim source text")
            value = _as_licence_value(data.get("value"))
        except (ValueError, TypeError) as exc:
            raise ExtractorError(f"unparseable reply from {self.actor.method}: {exc}") from exc
        if self.cache is not None and store_key:
            self.cache.put(store_key, reply)
        subject = _licence_subject(claim, bindings, binding_urls, licence_url, text)
        shown: JsonValue = None if value is None else str(value)
        unit = None
        if shown is not None and parse_quantity(shown) is not None:
            unit = default_registry().facet(claim.field).unit
        return [Reading(subject=subject, value=shown, unit=unit)]


class LicenceSentenceTemplate(NamedTuple):
    """One curated sentence in a reviewed source region; no retained legal text."""

    source_family: str
    source_url: str
    region_sha256: str
    sentence_sha256: str
    facet: str
    value: str
    label: str


class _LicenceProseParser(HTMLParser):
    """Remove markup once, preserving element text and literal angle brackets."""

    _blocks = frozenset({"p", "li", "br", "div", "td", "th", "h1", "h2", "h3",
                         "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._blocks:
            self.parts.append("\n")

    def handle_comment(self, data: str) -> None:
        # HTML comments are not rendered. Their words cannot alter the visible
        # operative sentence, even when they contain tags, bans or negation.
        pass


def _licence_prose(text: str) -> str:
    parser = _LicenceProseParser()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def _fold_licence_prose(prose: str) -> str:
    return re.sub(r"\s+", " ", prose.translate(_LICENCE_QUOTE_CHARS)).strip().casefold()


def normalise_licence_sentence(text: str) -> str:
    """Fold visible text, whitespace, quote forms and case, retaining punctuation."""
    return _fold_licence_prose(_licence_prose(text))


def licence_sentences(text: str) -> tuple[str, ...]:
    """Normalised plain sentences; decoded visible text is never parsed again."""
    prose = _licence_prose(text)
    return tuple(_fold_licence_prose(part)
                 for part in re.split(r"(?<=[.!?])\s+|\n+", prose) if part.strip())


def licence_sentence_hash(text: str) -> str:
    return hashlib.sha256(normalise_licence_sentence(text).encode("utf-8")).hexdigest()


# Seeded offline from data PR #80's retained regions. Sentence and context hashes
# are exact; labels paraphrase the rights read. No private source text is stored.
LICENCE_SENTENCE_TEMPLATES: tuple[LicenceSentenceTemplate, ...] = (
    LicenceSentenceTemplate(
        source_family="gemini-api-terms",
        source_url="https://ai.google.dev/gemini-api/terms",
        region_sha256="6c0e3166eca75ffdae0b11e7e6d35ffd2b49f643e7282f2bfb629a736a2734a5",
        sentence_sha256="5fd684fb3615098c9385a5f7fb6c021a205c9633a7841d72dd5c8ffc144097bc",
        facet="licence.output_training",
        value="restricted",
        label="Grounded-search output training restriction",
    ),
    LicenceSentenceTemplate(
        source_family="openai-services-agreement",
        source_url="https://openai.com/policies/services-agreement/",
        region_sha256="8a06c8a88c1e26e848092604bdd6fcb3f534aec80dd96e4f5462aedff9ac6c7f",
        sentence_sha256="3407fbe7a3601cb59daa07eb28a6fc746e868179c54be5318ae63e425ddc979f",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Customer access under agreement",
    ),
    LicenceSentenceTemplate(
        source_family="openai-services-agreement",
        source_url="https://openai.com/policies/services-agreement/",
        region_sha256="8a06c8a88c1e26e848092604bdd6fcb3f534aec80dd96e4f5462aedff9ac6c7f",
        sentence_sha256="fb9af22e755b31e4e967593a89796a263bdb0ba2408dfd0bcf8e2494456af9a1",
        facet="licence.output_training",
        value="restricted",
        label="Competing-model output limits with exceptions",
    ),
    LicenceSentenceTemplate(
        source_family="typesafe-mca",
        source_url="https://typesafe.ai/legal/mca",
        region_sha256="04680bf41c2aa2a4393a6856e228dd7800613118c638fc53a7200404a201e423",
        sentence_sha256="1276aa3df0476534ea590a4d7d0aaf94aea70be305982114333f2a73c5179da0",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Conditional customer/API licence",
    ),
    LicenceSentenceTemplate(
        source_family="typesafe-mca",
        source_url="https://typesafe.ai/legal/mca",
        region_sha256="04680bf41c2aa2a4393a6856e228dd7800613118c638fc53a7200404a201e423",
        sentence_sha256="86a6044662850300e9c71196059b4749c5f58e4e7157fcf711495e7edc7e54f9",
        facet="licence.output_training",
        value="restricted",
        label="Customer output distillation and imitation limits",
    ),
    LicenceSentenceTemplate(
        source_family="meta-api-terms",
        source_url="https://dev.meta.ai/legal/terms-of-service",
        region_sha256="d2c86ed7725d564d163114111fb629b28bd4e5989eeb893137aff91bbdfc70d4",
        sentence_sha256="748e8183fa0d3d264be2749157edd784eb57beb7ff5a2d9d6a6b6bee7b015af8",
        facet="licence.commercial_use",
        value="permitted_with_conditions",
        label="Conditional integrated-product grant",
    ),
    LicenceSentenceTemplate(
        source_family="meta-api-terms",
        source_url="https://dev.meta.ai/legal/terms-of-service",
        region_sha256="d2c86ed7725d564d163114111fb629b28bd4e5989eeb893137aff91bbdfc70d4",
        sentence_sha256="cce2c816c4a0e5ea24e80f446806a927ae1909dcf244add087230fb4da86928c",
        facet="licence.output_training",
        value="restricted",
        label="Competing-model output training limits with authorization exception",
    ),
)


class LicenceTermsExtractor:
    """Read registered operative sentences within their reviewed source context.

    A changed sentence or region requires another review. Unknown clauses do not
    imply rights, prohibitions or an absent cap. Source-kind checks still apply.
    Binding requires an exact reviewed policy region and an explicit canonical
    model id. A numeric MAU agreement clause can also stand alone.
    """

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="licence-terms@3",
    )

    def __init__(self, *, templates: Sequence[LicenceSentenceTemplate] | None = None) -> None:
        self.templates = tuple(LICENCE_SENTENCE_TEMPLATES if templates is None else templates)

    def accepts(self, text: str) -> bool:
        return False  # Licence claims dispatch by source kind, URL and registered reading.

    def values(self, field: str, text: str, *, licence_url: str | None = None) -> set[str]:
        region_hash = licence_sentence_hash(text)
        hashes = {hashlib.sha256(sentence.encode("utf-8")).hexdigest()
                  for sentence in licence_sentences(text)}
        values = {
            template.value for template in self.templates
            if template.source_url == licence_url and template.facet == field
            and template.region_sha256 == region_hash and template.sentence_sha256 in hashes
        }
        if field == "licence.user_cap":
            # The entire cited region must be this one statement, with no other
            # context that could make the threshold illustrative or nonoperative.
            sentence = normalise_licence_sentence(text)
            match = re.fullmatch(
                r"if (?:you|the licensee) (?:exceed|serve more than) "
                r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?: (?:million|billion))?) "
                r"monthly active users, (?:you must obtain a separate (?:agreement|licen[cs]e)"
                r"|a separate (?:agreement|licen[cs]e) is required)\.",
                sentence,
            )
            if match:
                number, _, magnitude = match.group(1).partition(" ")
                scale = {"": 1, "million": 1_000_000, "billion": 1_000_000_000}[magnitude]
                values.add(str(Decimal(number.replace(",", "")) * scale))
        return values

    def extract(self, claim: Claim, text: str, *, bindings: Sequence[str] = (),
                binding_urls: Sequence[str | None] | None = None,
                licence_url: str | None = None, **_extra: object) -> list[Reading]:
        values = self.values(claim.field, text, licence_url=licence_url)
        if len(values) != 1:
            raise ExtractorError(f"no unambiguous registered sentence for {claim.field}")
        subject = claim.names[0] if exact_licence_binding(
            claim.subject, bindings, binding_urls, licence_url,
        ) else None
        unit = "monthly_active_users" if claim.field == "licence.user_cap" else None
        return [Reading(subject, values.pop(), unit)]
