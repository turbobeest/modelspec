"""Licence binding checks, SPDX URLs, and derivative terms."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urljoin

from pydantic import JsonValue

from decision.licence_rules import licence_reading_rule
from decision.registry import default as default_registry
from ..catalogue import (
    _catalogue_display_names,
    _catalogue_model_index,
    _front_matter,
    _hf_file,
    _hf_repo,
    _hf_repo_name,
    _licence_url_key,
    _page_declares_base,
)
from ..identity import _published_subject, normalise_name
from ..models import Claim, _CATALOGUE_ROOT

#: Source kinds whose text is a licence or terms document.
LICENCE_SOURCE_KINDS = frozenset({"licence_text", "provider_terms"})

LICENCE_PROMPT = """\
You are reading a licence or terms of use. The document does not name a model.
Answer one question from the source region only. Follow the reading rule.
When the reading rule and another instruction disagree, follow the reading rule.

Facet: {facet_id}
Definition: {definition}
Reading rule: {reading_rule}
Allowed values: {allowed}

Return only a JSON object with:
- "value": the value the reading rule gives. It must be one allowed value.
- "clauses": one or more verbatim quotations from the source region that support the value

Do not infer from the licence's name or from knowledge outside the region.
Every quotation must appear verbatim in the source region.
When the reading rule says the text does not address the facet, set "value" to "not_disclosed" and still quote one verbatim clause from the region.

Source region:
<<<
{text}
>>>
"""

_LICENSE_SPDX = re.compile(
    r"(?im)^[ \t]*license:\s*[\"']?([A-Za-z0-9][A-Za-z0-9_.+-]*)"
)
_LICENSE_LINK = re.compile(
    r"(?im)^[ \t]*license_link:\s*[\"']?(\S+?)[\"']?\s*$"
)


#: A shared text binds only through this table.
SPDX_LICENCE_URLS: dict[str, tuple[str, ...]] = {
    "apache-2.0": (
        "https://www.apache.org/licenses/LICENSE-2.0",
        "https://www.apache.org/licenses/LICENSE-2.0.txt",
    ),
    "mit": ("https://opensource.org/license/mit",),
}
#: Phrases a retained root file must contain before an id in
#: :data:`SPDX_LICENCE_URLS` binds that file. Every phrase has to appear.
#: An id outside the table is not checked.
SPDX_SIGNATURES: dict[str, tuple[str, ...]] = {
    "apache-2.0": ("Apache License", "Version 2.0"),
    "mit": ("Permission is hereby granted, free of charge",),
}


def _licence_allowed(facet) -> list[str]:
    """The values the registry admits for a licence facet, including ``unbounded``."""
    value_type = facet.value_type
    allowed: list[str] = list(value_type.values or ())
    if value_type.kind == "number":
        unit = f" in {facet.unit}" if facet.unit else ""
        allowed.append(f"a number{unit}")
        if value_type.unbounded:
            allowed.append("unbounded")
    return allowed


def _licence_inputs(claim: Claim) -> tuple[str, str, str, str]:
    """Facet id, definition, reading rule and allowed values filled into the prompt."""
    facet = default_registry().facet(claim.field)
    rule = licence_reading_rule(facet.id)
    allowed = ", ".join(_licence_allowed(facet))
    return facet.id, facet.definition, rule, allowed


def _licence_prompt(claim: Claim, text: str) -> tuple[str, str]:
    """The prompt, and the filled inputs the cache key hashes."""
    facet_id, definition, rule, allowed = _licence_inputs(claim)
    prompt = LICENCE_PROMPT.format(
        facet_id=facet_id,
        definition=definition,
        reading_rule=rule,
        allowed=allowed,
        text=text,
    )
    return prompt, f"{rule}\n{definition}\n{allowed}"


def _strip_fence(reply: str) -> str:
    cleaned = reply.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _as_licence_value(raw: Any) -> JsonValue:
    if raw is None or (isinstance(raw, str) and normalise_name(raw) == "not disclosed"):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise ValueError("value is not a licence value")
    return raw


def _text_is_spdx(spdx_id: str, text: str | None) -> bool:
    """The retained text carries every signature phrase for this SPDX id."""
    phrases = SPDX_SIGNATURES.get(spdx_id)
    if not phrases or not text:
        return False
    return all(phrase in text for phrase in phrases)


def _resolve_license_link(link: str, page_url: str | None) -> str:
    """An absolute link unchanged. A relative link resolved in the page's repository."""
    link = link.strip().strip("\"'")
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", link) or not page_url:
        return link
    base = page_url if page_url.endswith("/") else page_url.rsplit("/", 1)[0] + "/"
    return urljoin(base, link)


def _catalogue_ids() -> frozenset[str]:
    return _catalogue_ids_under(_CATALOGUE_ROOT.get())


@cache
def _catalogue_ids_under(root: Path | None) -> frozenset[str]:
    ids: set[str] = set()
    for group in _catalogue_model_index(root)[0].values():
        ids.update(group)
    return frozenset(ids)


def _binding_name_tokens(names: Sequence[str], subject: str | None) -> list[str]:
    """Phrases that name this model: its display name or its repository id.

    A family name such as Gemma, Qwen or DeepSeek does not count. When the
    subject is a catalogue card, only that card's display name and repository
    id count, each as a whole phrase. A subject the catalogue does not hold
    uses the claim's names, still as whole phrases.
    """
    if subject and subject in _catalogue_ids():
        repo = subject.rsplit("/", 1)[-1]
        tokens = [repo] if repo else []
        for label, ids in _catalogue_display_names().items():
            if subject in ids and label:
                tokens.append(label)
        return list(dict.fromkeys(token for token in tokens if token))
    return [name for name in names if name.strip()]


def _name_segments(name: str) -> tuple[str, ...]:
    """Case-folded pieces of one name. ``-``, ``_``, ``.`` and spaces split it."""
    return tuple(part for part in re.split(r"[-_.\s]+", name.casefold()) if part)


def _page_names_subject(page: str, names: Sequence[str], subject: str | None = None,
                        page_url: str | None = None) -> str | None:
    """A complete published heading, declaration, sentence subject or repository."""
    tokens = _binding_name_tokens(names, subject)
    for line in page.splitlines():
        candidate = line.strip().lstrip("#").strip(" *`")
        if declaration := re.fullmatch(r"(?i)(?:model|model name|name)\s*:\s*(.+)", candidate):
            candidate = declaration.group(1).strip(" *`")
        if published := _published_subject(candidate, tokens):
            return published
        statement = re.match(r"(?i)^(.+?)\s+(?:is|are|provides?|supports?|uses?)\b", candidate)
        if statement and (published := _published_subject(statement.group(1), tokens)):
            return published
    repo = _hf_repo_name(page_url) if page_url else None
    if not repo:
        return None
    candidates = list(tokens)
    if subject:
        candidates.append(subject.rsplit("/", 1)[-1])
    return _published_subject(repo, candidates)


def _license_link_matches(page: str, licence_url: str, page_url: str | None) -> bool:
    source_key = _licence_url_key(licence_url)
    for match in _LICENSE_LINK.finditer(page):
        resolved = _resolve_license_link(match.group(1), page_url)
        if _licence_url_key(resolved) == source_key:
            return True
    return False


def _repo_location_binds(page: str, page_url: str | None, licence_url: str,
                         licence_text: str | None = None) -> bool:
    """A root licence file in the page's own repository, named by ``license:``.

    An id in :data:`SPDX_LICENCE_URLS` binds that file only when
    ``licence_text`` carries the signature in :data:`SPDX_SIGNATURES`.
    ``license: other``, and any id outside the table, binds the file by
    location alone.
    """
    match = _LICENSE_SPDX.search(_front_matter(page))
    if not page_url or match is None or not _hf_file(licence_url):
        return False
    page_repo = _hf_repo(page_url)
    if page_repo is None or page_repo != _hf_repo(licence_url):
        return False
    spdx_id = match.group(1).casefold()
    if spdx_id in SPDX_LICENCE_URLS:
        return _text_is_spdx(spdx_id, licence_text)
    return True


def _spdx_binds(page: str, licence_url: str) -> bool:
    source_key = _licence_url_key(licence_url)
    for match in _LICENSE_SPDX.finditer(page):
        canonical = SPDX_LICENCE_URLS.get(match.group(1).casefold(), ())
        if any(_licence_url_key(url) == source_key for url in canonical):
            return True
    return False


def _licence_rule(page: str, page_url: str | None, licence_url: str | None,
                  licence_text: str | None = None) -> str | None:
    """Which metadata rule names this licence: license_link, repo, or SPDX.

    A ``license_link`` in front matter is exclusive. A source that does not
    match it does not bind by repository location or SPDX.
    """
    if not licence_url:
        return None
    matter = _front_matter(page)
    if _LICENSE_LINK.search(matter):
        if _license_link_matches(matter, licence_url, page_url):
            return "license_link"
        return None
    if _repo_location_binds(page, page_url, licence_url, licence_text):
        return "repo-location"
    if _spdx_binds(matter, licence_url):
        return "SPDX"
    return None


def _bound_on_pages(names: Sequence[str], pages: Sequence[str], licence_url: str | None, *,
                    subject: str | None = None,
                    page_urls: Sequence[str | None] | None = None,
                    licence_text: str | None = None) -> str | None:
    """The metadata rule that binds this licence, or ``None``."""
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        page_url = urls[index] if index < len(urls) else None
        if _page_names_subject(page, names, subject, page_url):
            rule = _licence_rule(page, page_url, licence_url, licence_text)
            if rule:
                return rule
    return None


#: One sentence. The subject is the derivatives. They are or remain subject to,
#: or must or shall be distributed under, these or this terms, licence, or
#: agreement. ``derivatives`` opens the sentence or follows whitespace, so a
#: hyphen in ``non-derivatives`` does not count. ``not``, ``no``, ``none`` and
#: ``need not`` anywhere in the match reject the sentence. A grant preamble
#: and a notice-retention sentence do not match.
_DERIVATIVE_TERMS = re.compile(
    r"(?:^|(?<=\s))(?:model\s+)?derivatives?\b"
    r"[^.;!?]{0,220}?"
    r"(?:"
    r"(?:(?:must|shall)\s+)?(?:are|remain)\s+subject\s+to"
    r"|"
    r"(?:must|shall)\s+be\s+distributed\s+under"
    r")"
    r"[^.;!?]{0,80}?"
    r"\b(?:these|this)\b"
    r"[^.;!?]{0,40}?"
    r"\b(?:terms|licen[cs]es?|licences?|agreements?)\b",
    re.IGNORECASE,
)
_NEGATED_DUTY = re.compile(r"\b(?:not|no|none|need\s+not)\b", re.IGNORECASE)
#: The retained Gemma terms split this duty across the next sentence. Either
#: sentence alone is a Llama "copy of this Agreement" or an OpenRAIL
#: use-restriction carry-over, and neither of those matches on its own.
_GEMMA_DERIVATIVE_TERMS = re.compile(
    r"(?:^|(?<=\s))(?:model\s+)?derivatives?\s+are\s+subject\s+to\s+the\s+use\s+restrictions\b"
    r".{0,240}?"
    r"\ba\s+copy\s+of\s+this\s+agreement\b",
    re.IGNORECASE | re.DOTALL,
)


def licence_requires_derivative_terms(text: str | None) -> bool:
    """The licence says a derivative must be distributed under it, or stay subject to it.

    The sentence's subject is the derivatives. It says they are or remain
    subject to, or must or shall be distributed under, these or this terms,
    licence, or agreement. ``derivatives`` opens the sentence or follows
    whitespace. ``Non-derivatives`` does not count. ``not``, ``no``, ``none``
    and ``need not`` anywhere in the match reject it. A grant to prepare
    derivative works is not enough, and neither is a grant preamble that only
    says the grant is subject to the licence.

    The retained Gemma terms match by saying Model Derivatives are subject to
    the use restrictions and, in the next sentence, that recipients of those
    derivatives get a copy of this Agreement. A Llama sentence that only says
    to provide a copy of this Agreement, and an OpenRAIL sentence that only
    carries use restrictions onto derivatives, do not match. MIT and
    Apache-2.0 do not say this. Keeping their notices is not this duty.
    """
    if not text:
        return False
    flat = re.sub(r"\s+", " ", text)
    for match in _DERIVATIVE_TERMS.finditer(flat):
        if _NEGATED_DUTY.search(match.group(0)):
            continue
        return True
    gemma = _GEMMA_DERIVATIVE_TERMS.search(flat)
    return gemma is not None and _NEGATED_DUTY.search(gemma.group(0)) is None


def licence_is_bound(names: Sequence[str], pages: Sequence[str], licence_url: str | None, *,
                     subject: str | None = None,
                     page_urls: Sequence[str | None] | None = None,
                     licence_text: str | None = None,
                     base_model: str | None = None) -> str | None:
    """The rule that binds this licence to the subject, or ``None``.

    Registered provider terms require an exact binding template. Its source
    URL, complete retained region hash, governing URL and canonical model id
    must match. No legacy link, name or base-model rule can be its fallback.

    A page names the subject by its display name or repository id, as a whole
    name, or when the page URL's repository name is that same whole name.
    ``-``, ``_``, ``.`` and spaces separate segments. A prefix of a longer
    hyphen-joined name does not count: ``Querit`` is not ``Querit-4B``.
    A family name does not count.

    ``license:`` and ``license_link:`` are read from YAML front matter when
    the page has it, and from the whole page otherwise.

    The licence rule is the first that holds. A ``license_link`` is exclusive:
    when the front matter has one, only a source that matches it binds.
    A relative link resolves against the page URL's directory. On
    huggingface.co, ``raw``, ``resolve`` and ``blob`` name the same file.

    With no ``license_link``: ``repo-location`` (a root file named
    ``LICENSE*``, ``LICENCE*`` or
    ``COPYING*`` in the page's own repository, and the page has a
    ``license:`` field), or ``SPDX`` (the field names a shared text in
    :data:`SPDX_LICENCE_URLS`). A ``license:`` of ``mit`` or ``apache-2.0``
    binds that root file only when ``licence_text`` contains the signature
    in :data:`SPDX_SIGNATURES`. ``license: other``, and any id outside that
    table, binds the root file by location. ``README.md``, ``config.json``
    and a subdirectory do not. ``license: other`` does not bind a shared
    text. A file in a different repository binds only by ``license_link``.

    When none of those rules name the subject, a licence bound to
    ``base_model`` binds the subject too. The card field is ``base_model``.
    The binding page declares that base in ``base_model`` (a string or a list
    of repository ids, compared case-insensitively). Fenced YAML counts. So
    do the leading ``key: value`` lines of a normalised page, whose fences
    the text normaliser has already dropped, including a list written as
    ``base_model:`` and then ``- id``. A heading, a blank line, or any other
    line ends that block. A prose mention of the base does not count. The
    same license_link, repo-location and SPDX rules have to hold on that page,
    and :func:`licence_requires_derivative_terms` has to be true of the
    licence text. The returned rule is ``base-model``. No ``base_model``, a
    base the front matter does not list, or a licence that only grants
    modification, does not bind. MIT and Apache-2.0 do not require
    derivative terms, so they do not bind by this path. A direct rule still
    wins when the page names the subject itself.
    """
    # Reviewed provider terms never fall back to page-wide name/link inference.
    if licence_url and any(_licence_url_key(template.terms_url) == _licence_url_key(licence_url)
                           for template in LICENCE_BINDING_TEMPLATES):
        return "exact-template" if exact_licence_binding(
            subject, pages, page_urls, licence_url,
        ) else None
    direct = _bound_on_pages(
        names, pages, licence_url, subject=subject, page_urls=page_urls,
        licence_text=licence_text,
    )
    if direct:
        return direct
    base = (base_model or "").strip()
    if not base or (subject and base.casefold() == subject.casefold()):
        return None
    if not licence_requires_derivative_terms(licence_text):
        return None
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        if not _page_declares_base(page, base):
            continue
        page_url = urls[index] if index < len(urls) else None
        if _licence_rule(page, page_url, licence_url, licence_text):
            return "base-model"
    return None


def _licence_subject(claim: Claim, bindings: Sequence[str],
                     binding_urls: Sequence[str | None] | None, licence_url: str | None,
                     text: str) -> str | None:
    rule = licence_is_bound(claim.names, bindings, licence_url, subject=claim.subject,
                            page_urls=binding_urls, licence_text=text,
                            base_model=claim.base_model)
    if rule in {"base-model", "exact-template"}:
        # These bind canonical model IDs by reviewed metadata, not a page name.
        return claim.names[0]
    if rule is None:
        return None
    urls = tuple(binding_urls or ())
    return next((published for i, page in enumerate(bindings)
                 if (published := _page_names_subject(
                     page, claim.names, claim.subject, urls[i] if i < len(urls) else None))), None)


class LicenceBindingTemplate(NamedTuple):
    """One reviewed policy region and the canonical model ids it binds."""

    source_url: str
    region_sha256: str
    terms_url: str
    model_ids: tuple[str, ...]


# Hash the complete StoredRegions text, retaining HTML attributes through the
# source's text-default normalizer. No rendered-name or href inference occurs.
LICENCE_BINDING_TEMPLATES: tuple[LicenceBindingTemplate, ...] = (
    LicenceBindingTemplate(
        source_url="https://dev.meta.ai/legal/geographic-use-policy",
        region_sha256="c52b1e5030e616c5753a228a847dc958cf05c473cabb2e377f7479ae3a114d1c",
        terms_url="https://dev.meta.ai/legal/terms-of-service",
        model_ids=("meta/muse-spark-1-1", "meta/muse-spark-1-3"),
    ),
    LicenceBindingTemplate(
        source_url="https://ai.google.dev/gemini-api/docs/pricing",
        region_sha256="b5a8f056b86b0b8d816c4d1b6f940460961ac2e0be9c80826458ab20bb78abd1",
        terms_url="https://ai.google.dev/gemini-api/terms",
        model_ids=("google/gemini-2-5-flash",),
    ),
    LicenceBindingTemplate(
        source_url="https://help.openai.com/en/articles/12003714-chatgpt-business-models-and-limits",
        region_sha256="c17bfc527d6d8089ef90dd127a6ba1c7eecbeb6327d1efc381e2249eb3391e8e",
        terms_url="https://openai.com/policies/services-agreement/",
        model_ids=("openai/gpt-6-luna",),
    ),
    LicenceBindingTemplate(
        source_url="https://docs.typesafe.ai/llms-full.txt",
        region_sha256="0269039d9ad6da4305d61a245ebfe54e98fd21b341b6cbb9a6efdea9cbe83ba0",
        terms_url="https://typesafe.ai/legal/mca",
        model_ids=("typesafe/jev-1-13",),
    ),
)


def exact_licence_binding(subject: str | None, pages: Sequence[str],
                          page_urls: Sequence[str | None] | None,
                          terms_url: str | None) -> bool:
    """Bind only a registered canonical id at its reviewed source and region."""
    urls = tuple(page_urls or ())
    for index, page in enumerate(pages):
        source_url = urls[index] if index < len(urls) else None
        digest = hashlib.sha256(page.encode("utf-8")).hexdigest()
        if any(template.source_url == source_url and template.region_sha256 == digest
               and template.terms_url == terms_url and subject in template.model_ids
               for template in LICENCE_BINDING_TEMPLATES):
            return True
    return False
