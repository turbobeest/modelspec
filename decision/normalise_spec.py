"""Normaliser rule sets and cited-region locators (pure stdlib, Worker-safe).

Separated from ``decision/normalise.py`` so runtime schema validation
(``decision.model``) can validate ``Source`` normaliser names and ``Locator``
CSS selectors without pulling in the full DOM normaliser or ``decision.pdf_sources``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class RuleSet:
    """A named normalisation recipe. ``content`` says which parser applies."""

    name: str
    content: Literal["html", "text", "json", "pdf"]
    drop_tags: frozenset[str] = frozenset()
    drop_page_chrome: bool = True
    drop_furniture: bool = True
    strip_volatile: bool = True
    strip_tracking: bool = True
    label_icons: bool = False
    header_buttons: bool = False
    data_buttons: bool = False
    drop_footnote_refs: bool = False
    shell_min_chars: int | None = None


_HTML_DROP_TAGS = frozenset(
    {
        "head",
        "script",
        "style",
        "noscript",
        "template",
        "iframe",
        "svg",
        "canvas",
        "nav",
        "aside",
        "form",
        "button",
        "dialog",
        "link",
        "meta",
        "object",
        "embed",
    }
)

NORMALISERS: dict[str, RuleSet] = {
    rules.name: rules
    for rules in (
        RuleSet("html-default", "html", drop_tags=_HTML_DROP_TAGS),
        RuleSet("html-icon-labels", "html", drop_tags=_HTML_DROP_TAGS, label_icons=True,
                drop_footnote_refs=True),
        RuleSet("html-header-buttons", "html", drop_tags=_HTML_DROP_TAGS,
                header_buttons=True, data_buttons=True),
        RuleSet("html-noscript", "html", drop_tags=_HTML_DROP_TAGS - {"noscript"},
                shell_min_chars=2000),
        RuleSet("text-default", "text"),
        RuleSet("json-default", "json", strip_volatile=False, strip_tracking=False),
        RuleSet("pdf-pypdf-6.19.0-v1", "pdf", strip_volatile=False, strip_tracking=False),
    )
}


class UnsupportedContentError(ValueError):
    """The content cannot be read safely with the requested recipe."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"unsupported content: {kind}")
        self.kind = kind


LocatorKind = Literal["page", "css", "heading", "table"]

_ATTRIBUTE = r'''\[([\w-]+)(?:([*^$]?=)("[^"\\]*"|'[^'\\]*'|[^\s\]"'\\=<>]+))?\]'''
_COMPOUND = re.compile(
    rf"^(?P<tag>[a-zA-Z][\w-]*|\*)?(?P<rest>(?:#[\w-]+|\.[\w-]+|{_ATTRIBUTE})*)$"
)
_PART = re.compile(rf"#([\w-]+)|\.([\w-]+)|{_ATTRIBUTE}")


@dataclass(frozen=True)
class _Compound:
    tag: str | None
    id: str | None
    classes: tuple[str, ...]
    attrs: tuple[tuple[str, str | None, str | None], ...]


@dataclass(frozen=True)
class Locator:
    """Where a cited region sits in a page."""

    kind: LocatorKind
    value: str = ""

    def __post_init__(self) -> None:
        if self.kind == "css":
            _parse_selector(self.value)
        elif self.kind == "table":
            if not self.value.isdigit():
                raise ValueError(f"table locator needs a non-negative index, got {self.value!r}")
        elif self.kind == "heading":
            if not self.value.strip():
                raise ValueError("heading locator needs an id or heading text")
        elif self.kind != "page":
            raise ValueError(f"unknown locator kind {self.kind!r}")

    @classmethod
    def page(cls) -> Locator:
        return cls("page")

    @classmethod
    def css(cls, selector: str) -> Locator:
        return cls("css", selector)

    @classmethod
    def heading(cls, anchor: str) -> Locator:
        return cls("heading", anchor)

    @classmethod
    def table(cls, index: int) -> Locator:
        return cls("table", str(index))


def _split_citation(selector: str) -> tuple[str, bool, str | None]:
    """``::own`` drops descendants. ``::excerpt=`` keeps one exact substring."""
    text = selector.strip()
    excerpt = None
    marker = "::excerpt="
    if marker in text:
        base, _, rest = text.partition(marker)
        text = base.strip()
        if not rest:
            raise ValueError("excerpt locator needs the cited text")
        excerpt = rest
    own = text.endswith("::own")
    if own:
        text = text[: -len("::own")].strip()
    return text, own, excerpt


def _split_own(selector: str) -> tuple[str, bool]:
    text, own, _excerpt = _split_citation(selector)
    return text, own


def _cited_text(text: str | None, excerpt: str | None) -> str | None:
    if not text:
        return None
    if excerpt is None:
        return text
    return excerpt if excerpt in text else None


def _selector_tokens(selector: str) -> list[str]:
    """Split combinators only outside attributes; reject CSS escapes explicitly."""
    tokens: list[str] = []
    token: list[str] = []
    quote = None
    attribute = False
    for char in selector:
        if char == "\\":
            raise ValueError(f"CSS selector escapes are unsupported: {selector!r}")
        if quote:
            token.append(char)
            if char == quote:
                quote = None
        elif char in "\"'" and attribute:
            quote = char
            token.append(char)
        elif char == "[":
            if attribute:
                raise ValueError(f"bad CSS selector {selector!r}")
            attribute = True
            token.append(char)
        elif char == "]":
            if not attribute:
                raise ValueError(f"bad CSS selector {selector!r}")
            attribute = False
            token.append(char)
        elif not attribute and (char.isspace() or char == ">"):
            if token:
                tokens.append("".join(token))
                token = []
            if char == ">":
                tokens.append(char)
        else:
            token.append(char)
    if quote or attribute:
        raise ValueError(f"bad CSS selector {selector!r}")
    if token:
        tokens.append("".join(token))
    return tokens


def _parse_selector(selector: str) -> tuple[tuple[str, _Compound], ...]:
    """Parse into ``((combinator, compound), ...)``; combinator is ``" "`` or ``">"``."""
    selector, _own, _excerpt = _split_citation(selector)
    tokens = _selector_tokens(selector)
    steps: list[tuple[str, _Compound]] = []
    combinator = " "
    for token in tokens:
        if token == ">":
            if not steps or combinator == ">":
                raise ValueError(f"bad CSS selector {selector!r}")
            combinator = ">"
            continue
        m = _COMPOUND.match(token)
        if not m or not token:
            raise ValueError(f"unsupported CSS selector {selector!r}")
        tag = m["tag"] if m["tag"] not in (None, "*") else None
        ident, classes, attrs = None, [], []
        for part in _PART.finditer(m["rest"]):
            if part[1]:
                ident = part[1]
            elif part[2]:
                classes.append(part[2])
            else:
                raw = part[5]
                value = raw[1:-1] if raw is not None and raw.startswith(('"', "'")) else raw
                attrs.append((part[3].lower(), part[4], value))
        steps.append(
            (combinator, _Compound(tag and tag.lower(), ident, tuple(classes), tuple(attrs)))
        )
        combinator = " "
    if not steps or combinator == ">":
        raise ValueError(f"bad CSS selector {selector!r}")
    return tuple(steps)
