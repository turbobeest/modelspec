"""Canonical MIT/Apache-2.0 licence text extractor."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

from pydantic import JsonValue

from decision.licence_rules import LICENCE_CONDITION_RULE, LICENCE_READING_RULES
from decision.model import DETERMINISTIC, VerificationActor
from .licence_binding import _licence_subject
from .licence_canonical_texts import (
    _APACHE_APPENDIX_COPYRIGHT,
    _APACHE_APPENDIX_TEXT,
    _APACHE_CANONICAL_TEXT,
    _LICENCE_QUOTE_CHARS,
    _MIT_CANONICAL_TEXT,
)
from ..models import Claim, ExtractorError, Reading, VERIFY_AGENT

class CanonicalClause(NamedTuple):
    """A canonical licence facet: the value, a verbatim clause, and the rule key."""

    value: JsonValue
    clause: str
    rule: str


def _canonical_form(text: str) -> str:
    """The licence collapsed to one spacing, and one way of writing the warranty.

    Retained MIT files write the warranty as ``"AS IS"``, with curly quotes, or
    as ``*AS IS*`` (Phi-4). Signatures and the canonical body are compared
    after those three are the same sentence.
    """
    straight = text.translate(_LICENCE_QUOTE_CHARS).replace("*AS IS*", '"AS IS"')
    return re.sub(r"\s+", " ", straight).strip()


#: Verbatim operative sentences. Every phrase has to appear. The MIT warranty
#: is matched on :func:`_canonical_form`, so curly quotes and ``*AS IS*`` count.
CANONICAL_LICENCE_SIGNATURES: dict[str, tuple[str, ...]] = {
    "mit": (
        "Permission is hereby granted, free of charge",
        'THE SOFTWARE IS PROVIDED "AS IS"',
    ),
    "apache-2.0": (
        "Apache License",
        "Version 2.0, January 2004",
        "2. Grant of Copyright License. Subject to the terms and conditions of "
        "this License, each Contributor hereby grants to You a perpetual, "
        "worldwide, non-exclusive, no-charge, royalty-free, irrevocable "
        "copyright license to reproduce, prepare Derivative Works of",
    ),
}

#: A phrase that means the text adds terms the canonical licence does not have.
#: Extra guard beside :data:`CANONICAL_LICENCE_RESIDUALS`. A short restriction
#: can avoid every phrase here and still miss the residual list.
CANONICAL_LICENCE_RED_FLAGS: tuple[str, ...] = (
    "separate agreement",
    "monthly active users",
    "not intended for use",
    "prohibited use",
    "acceptable use",
)

#: Collapsed characters allowed outside the canonical body. The longest retained
#: residual is 1,092 characters on apache.org ``LICENSE-2.0.txt`` (the space
#: after the terms, then the appendix). 1,200 leaves a margin.
CANONICAL_LICENCE_OUTSIDE_LIMIT = 1200


CANONICAL_LICENCE_BODIES: dict[str, str] = {
    "mit": _canonical_form(_MIT_CANONICAL_TEXT),
    "apache-2.0": _canonical_form(_APACHE_CANONICAL_TEXT),
}

_APACHE_APPENDIX = _canonical_form(_APACHE_APPENDIX_TEXT)
if _APACHE_APPENDIX.count(_APACHE_APPENDIX_COPYRIGHT) != 1:
    raise RuntimeError("apache appendix copyright line is not verbatim once")
_APPENDIX_HEAD, _APPENDIX_TAIL = _APACHE_APPENDIX.split(_APACHE_APPENDIX_COPYRIGHT, 1)
if not _APPENDIX_HEAD.startswith("APPENDIX: How to apply the Apache License to your work."):
    raise RuntimeError("apache appendix does not start at the how-to heading")
if not _APPENDIX_TAIL.endswith("limitations under the License."):
    raise RuntimeError("apache appendix does not end at the boilerplate notice")
if _APPENDIX_HEAD in CANONICAL_LICENCE_BODIES["apache-2.0"]:
    raise RuntimeError("apache appendix heading is inside the canonical body")


#: Exact ``(before, after)`` text around a canonical body, after
#: :func:`_canonical_form` and whitespace stripping. For Apache-2.0, ``after``
#: is what remains once the canonical appendix is removed, so it is the
#: copyright line between the how-to and the boilerplate, or empty for complete
#: operative terms without that optional appendix.
#:
#: DeepSeek-V4-Pro, DeepSeek-V4.1-Flash, and ``model-143-deepseek-v4-license``
#: are the same retained bytes as DeepSeek-V3.1, so they share that pair.
#: A copyright line that is not listed here is not read by this extractor
#: until the residual is reviewed and added in code.
CANONICAL_LICENCE_RESIDUALS: dict[str, frozenset[tuple[str, str]]] = {
    "mit": frozenset({
        (
            "Popular / Strong Community The MIT License Version N/A "
            "SPDX short identifier: MIT Copyright <YEAR> <COPYRIGHT HOLDER>",
            "",
        ),
        ("Microsoft. Copyright (c) Microsoft Corporation. MIT License", ""),
        ("MIT License Copyright (c) 2023 DeepSeek", ""),
        ("MIT License Copyright (c) 2026 Zhipu AI", ""),
    }),
    "apache-2.0": frozenset({
        ("", ""),  # Complete operative terms; the application appendix is optional.
        ("", "Copyright [yyyy] [name of copyright owner]"),
        ("", "Copyright 2024 Alibaba Cloud"),
    }),
}
if set(CANONICAL_LICENCE_RESIDUALS) != set(CANONICAL_LICENCE_BODIES):
    raise RuntimeError("residual table does not match the canonical bodies")


def _canonical_clause(value: JsonValue, clause: str, rule: str) -> CanonicalClause:
    if rule not in LICENCE_READING_RULES:
        raise RuntimeError(f"no licence reading rule for {rule}")
    return CanonicalClause(value, clause, rule)


#: Facet values for a canonical text. ``rule`` is the ``LICENCE_READING_RULES``
#: key. ``None`` is ``not_disclosed``. Notice retention is not a condition
#: (``LICENCE_CONDITION_RULE``), so commercial use and fine-tuning are
#: ``permitted``.
CANONICAL_LICENCE_READINGS: dict[str, dict[str, CanonicalClause]] = {
    "mit": {
        "licence.commercial_use": _canonical_clause(
            "permitted", "sell copies of the Software", "licence.commercial_use",
        ),
        "licence.user_cap": _canonical_clause(
            "unbounded",
            "The above copyright notice and this permission notice shall be included "
            "in all copies or substantial portions of the Software.",
            "licence.user_cap",
        ),
        "licence.output_training": _canonical_clause(
            None,
            "to use, copy, modify, merge, publish, distribute, sublicense, and/or "
            "sell copies of the Software",
            "licence.output_training",
        ),
        "licence.fine_tuning": _canonical_clause(
            "permitted",
            "modify, merge, publish, distribute, sublicense, and/or sell copies "
            "of the Software",
            "licence.fine_tuning",
        ),
    },
    "apache-2.0": {
        "licence.commercial_use": _canonical_clause(
            "permitted",
            "make, have made, use, offer to sell, sell",
            "licence.commercial_use",
        ),
        "licence.user_cap": _canonical_clause(
            "unbounded",
            "copyright license to reproduce, prepare Derivative Works of",
            "licence.user_cap",
        ),
        "licence.output_training": _canonical_clause(
            None, "prepare Derivative Works", "licence.output_training",
        ),
        "licence.fine_tuning": _canonical_clause(
            "permitted", "prepare Derivative Works", "licence.fine_tuning",
        ),
    },
}

for _spdx, _phrases in CANONICAL_LICENCE_SIGNATURES.items():
    _body = CANONICAL_LICENCE_BODIES[_spdx]
    for _phrase in _phrases:
        if _phrase not in _body:
            raise RuntimeError(f"{_spdx} signature is not in the canonical body: {_phrase}")
for _spdx, _rows in CANONICAL_LICENCE_READINGS.items():
    _body = CANONICAL_LICENCE_BODIES[_spdx]
    for _facet, _row in _rows.items():
        if _row.rule != _facet or _row.clause not in _body:
            raise RuntimeError(f"{_spdx} {_facet} clause is not in the canonical body")


def _strip_apache_appendix(residual: str) -> str | None:
    """Remove one verbatim Apache how-to and boilerplate notice.

    The copyright line between them stays, so :data:`CANONICAL_LICENCE_RESIDUALS`
    can require that line exactly. ``None`` when an ``APPENDIX:`` is present
    and the how-to or the boilerplate is not the canonical text.
    """
    start = residual.find(_APPENDIX_HEAD)
    if start < 0:
        if "APPENDIX:" in residual:
            return None
        return residual
    holder_at = start + len(_APPENDIX_HEAD)
    tail_at = residual.find(_APPENDIX_TAIL, holder_at)
    if tail_at < 0 or "APPENDIX:" in residual[tail_at + len(_APPENDIX_TAIL):]:
        return None
    holder = residual[holder_at:tail_at].strip()
    if not holder:
        return None
    end = tail_at + len(_APPENDIX_TAIL)
    left = residual[:start].strip()
    right = residual[end:].strip()
    return " ".join(part for part in (left, holder, right) if part)


def _canonical_licence_id(text: str) -> str | None:
    """``mit`` or ``apache-2.0`` when the signature, body, and residual all match.

    The signature has to match and the canonical body has to be present. The
    text before and after that body, after :func:`_canonical_form` and
    whitespace stripping, has to be a pair in :data:`CANONICAL_LICENCE_RESIDUALS`.
    For Apache-2.0 an optional appendix how-to and boilerplate are removed first,
    and the copyright line that was between them is the ``after`` value.
    The complete operative terms alone have an empty residual pair.

    Returns ``None`` when the notice-retention rule is no longer the one this
    table applies, when a red-flag phrase is present, when the text outside
    the canonical body is longer than :data:`CANONICAL_LICENCE_OUTSIDE_LIMIT`,
    or when the residual pair is not one this code records. A new canonical
    file with a different copyright line is not read here until that residual
    is reviewed and added in code. The licence reader then reads the text.
    """
    if (
        "Keeping a copyright, licence, NOTICE or change notice is not attribution "
        "and not a condition."
        not in LICENCE_CONDITION_RULE
    ):
        return None
    form = _canonical_form(text)
    if any(flag in form.casefold() for flag in CANONICAL_LICENCE_RED_FLAGS):
        return None
    matched = [
        spdx for spdx, phrases in CANONICAL_LICENCE_SIGNATURES.items()
        if all(phrase in form for phrase in phrases)
    ]
    if len(matched) != 1:
        return None
    spdx = matched[0]
    body = CANONICAL_LICENCE_BODIES[spdx]
    start = form.find(body)
    if start < 0:
        return None
    if len(form) - len(body) > CANONICAL_LICENCE_OUTSIDE_LIMIT:
        return None
    before = form[:start].strip()
    after = form[start + len(body):].strip()
    if spdx == "apache-2.0":
        stripped = _strip_apache_appendix(after)
        if stripped is None:
            return None
        after = stripped.strip()
    if (before, after) not in CANONICAL_LICENCE_RESIDUALS[spdx]:
        return None
    return spdx


def _text_around_body(spdx: str, before: str, after: str, *, appendix: bool) -> str:
    body = CANONICAL_LICENCE_BODIES[spdx]
    if appendix:
        after = f"{_APPENDIX_HEAD}{after}{_APPENDIX_TAIL}"
    return " ".join(part for part in (before, body, after) if part)


for _spdx, _pairs in CANONICAL_LICENCE_RESIDUALS.items():
    for _before, _after in _pairs:
        _plain = _text_around_body(_spdx, _before, _after, appendix=False)
        if _canonical_licence_id(_plain) != _spdx:
            raise RuntimeError(f"{_spdx} residual is not recognised around the body")
        if _spdx == "apache-2.0" and _after and _canonical_licence_id(
            _text_around_body(_spdx, _before, _after, appendix=True)
        ) != _spdx:
            raise RuntimeError(f"{_spdx} residual is not recognised with the appendix")


class CanonicalLicenceExtractor:
    """Reads the four ``licence.*`` facets from a canonical MIT or Apache-2.0 text.

    A deterministic extractor, so it counts as an independent second key.
    It accepts a ``licence_text`` region only. The text has to carry that
    licence's signature and its canonical body. The text before and after the
    body, after :func:`_canonical_form` and whitespace stripping, has to be a
    pair in :data:`CANONICAL_LICENCE_RESIDUALS`. For Apache-2.0 the how-to
    appendix and the boilerplate notice are removed first. The copyright line
    that was between them is the ``after`` residual, and it has to match
    exactly. A new canonical file with a different copyright line is not read
    here until that residual is reviewed and added in code. The licence reader
    then reads the region. The red-flag list is a second guard.

    The value for each facet is the one ``LICENCE_READING_RULES`` gives, with
    ``LICENCE_CONDITION_RULE`` applied: a duty to keep a notice is not a
    condition. The table quotes the operative clause and records the rule key.
    The reading's subject is the claim's name only when :func:`licence_is_bound`
    passes. A licence bound to ``claim.base_model`` also names the subject
    when that licence requires derivatives to carry its terms.
    """

    actor = VerificationActor(
        agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="canonical-licence@1",
    )

    def accepts(self, text: str) -> bool:
        return _canonical_licence_id(text) is not None

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        bindings: Sequence[str] = (),
        binding_urls: Sequence[str | None] | None = None,
        licence_url: str | None = None,
        **_extra: object,
    ) -> list[Reading]:
        spdx = _canonical_licence_id(text)
        if spdx is None:
            raise ExtractorError("not a canonical MIT or Apache-2.0 licence")
        row = CANONICAL_LICENCE_READINGS[spdx].get(claim.field)
        if row is None or row.rule != claim.field or claim.field not in LICENCE_READING_RULES:
            raise ExtractorError(f"no canonical reading for {claim.field}")
        if row.clause not in _canonical_form(text):
            raise ExtractorError("operative clause is not in the licence text")
        subject = _licence_subject(claim, bindings, binding_urls, licence_url, text)
        shown: JsonValue = None if row.value is None else str(row.value)
        return [Reading(subject=subject, value=shown)]
