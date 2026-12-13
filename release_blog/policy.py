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
    r"router|routing|\broutes?\s+(?:(?:each|every|your|the|a)\s+)?(?:request|prompt|workloads?|calls?|queries|traffic)"
    r"|knowledge[\s\-_]*graph|per[\s\-_]*prompt|(?:each|every)[\s\-]+prompt"
    r"|prompt[\s\-]+by[\s\-]+prompt"
)
_TIE = re.compile(
    r"\bti(?:e|es|ed)\b|\btie[\s\-]?break\w*|(?:cannot|can't|can’t)\s+(?:separate|tell)"
    r"|\bscores?\s+(?:are|is)\s+equal|\bequal(?:ly)?[\s\-]+(?:scored|ranked)|\bequal\s+(?:scores?|ranks?|estimates?)"
)
_CHEAP = re.compile(
    r"cheap\w*|\blow(?:er|est)?[\s\-]+(?:cost|price)\w*|least expensive|affordable|inexpensive"
)

URL = re.compile(r"[a-z][a-z0-9+.\-]*://[^\s<>()\[\]\"']+", re.IGNORECASE)
_BARE_DOMAIN = re.compile(
    r"(?<![\w@.\-])(?:[a-z0-9\-]+\.)+(?:com|dev|ai|io|org|net|app|co)(?![\w\-])", re.IGNORECASE
)
#: Where a link can hide from ``URL``: Markdown (inline and reference), angle
#: brackets, HTML attributes, and schemes written without ``//``.
_LINK_TARGETS = tuple(re.compile(pattern, re.IGNORECASE | re.MULTILINE) for pattern in (
    r"\]\(\s*<?([^)\s>]*)",
    r"^\s{0,3}\[[^\]^]+\]:\s*<?([^\s>]+)",
    r"<([^<>\s]*[:/.@][^<>\s]*)>",
    r"\b(?:href|src)\s*=\s*[\"']?([^\"'\s>]+)",
    # Any other scheme. A label such as "Note:" has nothing hard against its colon.
    r"\b(?!https?:)([a-z][a-z0-9+.\-]{1,15}:(?=[a-z0-9/+?])[^\s<>()\[\]\"']+)",
))
_ALLOWED_URLS = (
    re.compile(r"https://modelspec\.dev/decide/(?:details/)?(?:#s=[A-Za-z0-9+/=]+)?"),
    re.compile(r"https://modelspec\.dev/api/decision/snapshots/snap_[0-9a-f]{16}\.json\.gz"),
)
#: A mixed digit-and-letter hex token anywhere, or any hex token a word
#: introduces as a commit.
_SHA = re.compile(
    r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
    r"|\b(?:commit|revision|rev|hash|sha|fixed\s+in|at)\s+[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)
_MODEL_ID = re.compile(
    r"(?<![\w/.\-])(?!r/)[a-z0-9][a-z0-9._\-]*/[a-z0-9][a-z0-9._\-]*", re.IGNORECASE
)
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
    links = [m.group(0) for m in URL.finditer(text)]
    links += [m.group(1) for pattern in _LINK_TARGETS for m in pattern.finditer(text)]
    found = [("K6", url) for url in dict.fromkeys(link.rstrip(".,;:!?") for link in links)
             if not any(pattern.fullmatch(url) for pattern in _ALLOWED_URLS)]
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
