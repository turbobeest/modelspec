"""Standing publishing rules as code, for drafts a person will post (MODEL-700).

Each rule fails closed: a draft that trips one is refused, and a person
rewrites it. The rule ids are the ones a violation reports.

* ``K4``: no router product is named, in any framing.
* ``K5``: ModelSpec is never called a router or a knowledge graph, and it
  never decides "per prompt". The first word is refused outright.
* ``K6``: the only links are a public blog snapshot and ``/decide/``.
* ``K7``: ties are never said to return the cheapest model. A tie word and a
  cheapness word in one post are refused, a denial included.
* ``P4``: no commit SHA and no bulk catalogue dump.
"""

from __future__ import annotations

import re
import unicodedata

_SEPARATOR = r"[\s\-_.]*"
#: ``Unify`` and other ordinary English words are left out on purpose.
_PRODUCTS = re.compile(
    r"(?<![a-z])(?:"
    + "|".join(_SEPARATOR.join(parts) for parts in (
        ("open", "router"), ("lite", "llm"), ("martian",), ("port", "key"), ("requesty",),
        ("not", "diamond"), ("route", "llm"),
    ))
    + r")(?![a-z])"
)
_FRAMING = re.compile(
    r"router|knowledge[\s\-_]*graph|per[\s\-_]*prompt|(?:each|every)[\s\-]+prompt"
    r"|prompt[\s\-]+by[\s\-]+prompt"
)
_TIE = re.compile(
    r"\bti(?:e|es|ed)\b|\btie[\s\-]?break\w*|(?:cannot|can't|can’t)\s+(?:separate|tell)"
)
_CHEAP = re.compile(r"cheap\w*|\blow(?:er|est)?[\s\-]+(?:cost|price)\w*|least expensive")

URL = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s<>()\[\]\"']+", re.IGNORECASE)
_BARE_DOMAIN = re.compile(
    r"(?<![\w@.\-])(?:[a-z0-9\-]+\.)+(?:com|dev|ai|io|org|net|app|co)(?![\w\-])", re.IGNORECASE
)
_ALLOWED_URLS = (
    re.compile(r"https://modelspec\.dev/decide/(?:details/)?(?:#s=[A-Za-z0-9+/=]+)?"),
    re.compile(r"https://modelspec\.dev/api/decision/snapshots/snap_[0-9a-f]{16}\.json\.gz"),
)
_SHA = re.compile(
    r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b|\bcommit\s+[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)
_MODEL_ID = re.compile(r"(?<![\w/.\-])(?!r/)[a-z0-9][a-z0-9._\-]*/[a-z0-9][a-z0-9._\-]*")
_PRICE = re.compile(r"\$\s?\d")
_DATA = re.compile(r"[{}]|\"\w+\"\s*:")
MAX_MODEL_IDS = 3
MAX_PRICES = 3


def _fold(text: str) -> str:
    """Compatibility characters folded and invisible format characters dropped."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text if unicodedata.category(c) != "Cf").casefold()


def framing_violations(text: str) -> list[tuple[str, str]]:
    """``(rule, what matched)`` for the naming and claim rules, K4, K5 and K7."""
    folded = _fold(text)
    found = [("K4", m.group(0)) for m in _PRODUCTS.finditer(folded)]
    found += [("K5", m.group(0)) for m in _FRAMING.finditer(folded)]
    tie, cheap = _TIE.search(folded), _CHEAP.search(folded)
    if tie and cheap:
        found.append(("K7", f"{tie.group(0)} ... {cheap.group(0)}"))
    return found


def _disclosure_violations(text: str) -> list[tuple[str, str]]:
    found = []
    for match in URL.finditer(text):
        url = match.group(0).rstrip(".,;:!?")
        if not any(pattern.fullmatch(url) for pattern in _ALLOWED_URLS):
            found.append(("K6", url))
    prose = URL.sub(" ", text)
    found += [("K6", m.group(0)) for m in _BARE_DOMAIN.finditer(prose)]
    found += [("P4", m.group(0)) for m in _SHA.finditer(prose)]
    ids = set(_MODEL_ID.findall(prose))
    if len(ids) > MAX_MODEL_IDS:
        found.append(("P4", f"{len(ids)} model IDs"))
    if len(_PRICE.findall(prose)) > MAX_PRICES:
        found.append(("P4", "a price list"))
    if _DATA.search(prose):
        found.append(("P4", "structured data"))
    return found


def text_violations(text: str) -> list[tuple[str, str]]:
    """Every rule one post or comment breaks."""
    return framing_violations(text) + _disclosure_violations(text)


_FOOTNOTE_DEFINITION = re.compile(r"^\[\^[\w\-]+\]:.*$", re.MULTILINE)
_CODE = re.compile(r"`[^`]*`")
_LINK_TARGET = re.compile(r"\]\([^)]*\)|<https?://[^>]*>")


def prose_violations(markdown: str) -> list[tuple[str, str]]:
    """K4, K5 and K7 over a long draft's own words, line by line.

    Footnote definitions, code spans (IDs) and link targets are citations, not
    wording, so a source hosted by a router product is not a mention of it.
    """
    text = _CODE.sub("", _FOOTNOTE_DEFINITION.sub("", markdown))
    text = _LINK_TARGET.sub("]", text)
    return [hit for line in text.splitlines() for hit in framing_violations(line)]
