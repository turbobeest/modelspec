"""Check built or deployed ModelSpec copy against its sources of truth (MODEL-255)."""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml

from api.ranking.engine import neutrality_commitment
from decision.excluded import REMOVED_TEXT, excluded_publisher, publisher_excerpt
from pipeline import agent_copy, entity, worker_flags

ROOT = Path(__file__).resolve().parents[1]
CARD = ".well-known/mcp.json"
BUNDLE = "mcp/src/agent-copy.json"
SENTENCE_FILES = (
    "about/index.html",
    "method/index.html",
    "llms.txt",
    "index.md",
    ".well-known/agent-skills/modelspec/SKILL.md",
    "brand/index.html",
)
# No product comparison vocabulary exists in the repository. Model providers
# and model names are deliberately absent: comparing models is the product.
COMPETITORS = ("OpenRouter", "LiteLLM", "Portkey", "Not Diamond", "RouteLLM")
# The schema.org types used by our generators, plus Thing for generic nodes.
# New structured-data kinds must be reviewed and added here, not accepted just
# because an arbitrary string has a schema.org prefix.
SCHEMA_TYPES = frozenset(
    {
        "Thing",
        "Organization",
        "WebSite",
        "Dataset",
        "PropertyValue",
        "WebAPI",
        "SoftwareApplication",
        "SoftwareSourceCode",
        "Offer",
        "BreadcrumbList",
        "ListItem",
        "WebApplication",
        "Article",
        "DefinedTerm",
        "ImageObject",
    }
)
USER_AGENT = "modelspec-surface-lint (+https://github.com/turbobeest/modelspec)"
MAX_LIVE_FILES = 5000
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
Fetch = Callable[[str], tuple[int, dict[str, str], bytes]]


@dataclass(frozen=True)
class Finding:
    surface: str
    check: str
    excerpt: str
    expected: str

    def line(self) -> str:
        return " | ".join(
            (
                self.surface,
                self.check,
                normalize(self.excerpt),
                "expected: " + normalize(self.expected),
            )
        )


def normalize(text: str) -> str:
    return " ".join(html.unescape(text).split())


def _inline_visibility(style: str) -> dict[str, str]:
    """Explicit inline declarations only; no stylesheet or selector evaluation."""
    declarations: dict[str, tuple[bool, str]] = {}
    for declaration in style.split(";"):
        match = re.fullmatch(
            r"\s*(display|visibility)\s*:\s*([a-z-]+)\s*(!\s*important)?\s*",
            declaration, re.I,
        )
        if match:
            prop, value, important = match.groups()
            prop = prop.lower()
            if prop not in declarations or important or not declarations[prop][0]:
                declarations[prop] = (bool(important), value.lower())
    return {prop: value for prop, (_, value) in declarations.items()}


class Page(HTMLParser):
    """Rendered text, metadata and JSON-LD; inline links preserve word spacing."""

    BLOCKS = {
        "p",
        "div",
        "section",
        "main",
        "header",
        "footer",
        "nav",
        "li",
        "br",
        "h1",
        "h2",
        "h3",
        "h4",
        "tr",
        "td",
        "th",
        "pre",
        "summary",
    }
    INVISIBLE = {"head", "title", "script", "style", "template", "svg"}
    VOID = {"meta", "link", "img", "input", "br", "hr", "source", "wbr"}

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.links: list[str] = []
        self.attribute_values: list[str] = []
        self.ld: list[str] = []
        self.visibility: list[tuple[str, bool, bool]] = []
        self.in_title = False
        self.in_ld = False
        self.paragraphs: list[str] = []
        self.paragraph: int | None = None
        self.headings: list[str] = []
        self.heading: int | None = None
        #: ("h1" or "p", index into headings or paragraphs), in document order.
        self.blocks: list[tuple[str, int]] = []
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Record every value from the raw pairs before dict() drops duplicates.
        for _name, value in attrs:
            if value:
                self.attribute_values.append(html.unescape(value))
        attributes = dict(attrs)
        if tag == "meta":
            key = attributes.get("name") or attributes.get("property")
            if key:
                self.meta[key.lower()] = attributes.get("content") or ""
        if attributes.get("href"):
            self.links.append(attributes["href"])
        if tag == "title":
            self.in_title = True
        if tag == "script" and (attributes.get("type") or "").lower() == "application/ld+json":
            self.in_ld = True
            self.ld.append("")
        style = _inline_visibility(attributes.get("style") or "")
        _, excluded, invisible = self.visibility[-1] if self.visibility else ("", False, False)
        excluded = (excluded or tag in self.INVISIBLE or "hidden" in attributes
                    or attributes.get("aria-hidden") == "true" or style.get("display") == "none")
        if style.get("visibility") in {"hidden", "collapse", "visible"}:
            invisible = style["visibility"] != "visible"
        if tag not in self.VOID:
            self.visibility.append((tag, excluded, invisible))
        if not excluded and not invisible and tag in self.BLOCKS:
            self.parts.append(" ")
            if tag == "p":
                self.paragraph = len(self.paragraphs)
                self.blocks.append(("p", self.paragraph))
                self.paragraphs.append("")
            if tag == "h1":
                self.heading = len(self.headings)
                self.blocks.append(("h1", self.heading))
                self.headings.append("")

    @property
    def hidden(self) -> bool:
        return bool(self.visibility and any(self.visibility[-1][1:]))

    def handle_endtag(self, tag: str) -> None:
        if tag == "p":
            self.paragraph = None
        if tag == "h1":
            self.heading = None
        if tag == "title":
            self.in_title = False
        if tag == "script":
            self.in_ld = False
        for at in range(len(self.visibility) - 1, -1, -1):
            if self.visibility[at][0] == tag:
                del self.visibility[at:]
                break
        if tag in self.BLOCKS and not self.hidden:
            self.parts.append(" ")

    def handle_data(self, text: str) -> None:
        if self.in_title:
            self.title_parts.append(text)
        if self.in_ld:
            self.ld[-1] += text
        if not self.hidden:
            self.parts.append(text)
            if self.paragraph is not None:
                self.paragraphs[self.paragraph] += text
            if self.heading is not None:
                self.headings[self.heading] += text

    @property
    def visible(self) -> str:
        return normalize("".join(self.parts))

    @property
    def title(self) -> str:
        return normalize("".join(self.title_parts))

    @property
    def ordered_blocks(self) -> list[tuple[str, str]]:
        """Visible h1 and p text in document order, normalized."""
        return [
            (tag, normalize((self.headings if tag == "h1" else self.paragraphs)[index]))
            for tag, index in self.blocks
        ]

    @property
    def first_paragraph(self) -> str:
        return normalize(self.paragraphs[0]) if self.paragraphs else ""


def objects(value: Any):
    """Walk all JSON objects, including nested breadcrumbs and providers."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)


def decoded_strings(obj: Any) -> Iterator[str]:
    """Every string in a parsed JSON or YAML value, including each dict key.

    A key that is not a string is converted with ``str``. This walks ``obj``.
    It does not build a mapping and it does not rename keys.
    """
    if isinstance(obj, str):
        yield obj
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from decoded_strings(key if isinstance(key, str) else str(key))
            yield from decoded_strings(value)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            yield from decoded_strings(item)


def owned(path: str) -> bool:
    return (
        path.endswith((".html", ".md"))
        or path == "llms.txt"
        or path == "openapi.yaml"
        or path.startswith(".well-known/")
        and path.endswith(".json")
    )


def lexicon_text(path: str, text: str) -> str:
    if path.endswith(".html"):
        page = Page(text)
        return normalize(" ".join([page.visible, page.title, *page.meta.values(), *page.ld]))
    if path.endswith(".json"):
        try:
            return normalize(" ".join(strings(json.loads(text))))
        except ValueError:
            return normalize(text)
    return normalize(text.replace(chr(96), ""))


def _split_front_matter(text: str) -> tuple[str | None, str]:
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return None, text
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[1:index]), "".join(lines[index + 1 :])
    return None, text


def _load_json(text: str) -> Any | None:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _load_yaml(text: str) -> Any | None:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def publisher_subject(path: str, raw: str) -> list[str]:
    """Strings checked for a removed publisher.

    HTML contributes the visible text, the title, every attribute value, each
    JSON-LD blob, and the strings from each successful parse of that blob and
    of the HTML-unescaped blob. Other files contribute the unescaped file
    text. Owned JSON, YAML, and a genuine Markdown front-matter block also
    contribute the strings from a successful parse, including keys. A parse
    error leaves the text checks in place. Nothing here builds a mapping or
    renames a key. Markdown prose is not parsed.
    """
    if path.endswith(".html"):
        page = Page(raw)
        texts = [html.unescape(page.visible), html.unescape(page.title), *page.attribute_values]
        for blob in page.ld:
            texts.append(html.unescape(blob))
            # Parse the original blob and the HTML-unescaped blob separately.
            # Unescaping first turns a character reference inside a key into
            # a different key, and the parser then keeps only one of the two
            # values. The original parse keeps that earlier value. An escape
            # whose backslash is a character reference still parses as JSON,
            # so only the unescaped parse decodes it.
            candidates = [blob]
            unescaped_blob = html.unescape(blob)
            if unescaped_blob != blob:
                candidates.append(unescaped_blob)
            for candidate in candidates:
                parsed = _load_json(candidate)
                if parsed is None:
                    continue
                texts.extend(html.unescape(item) for item in decoded_strings(parsed))
        return texts
    texts = [html.unescape(raw)]
    if path.endswith(".md"):
        front, _body = _split_front_matter(raw)
        if front is not None:
            texts.append(html.unescape(front))
            texts.extend(html.unescape(item) for item in decoded_strings(_load_yaml(front)))
    elif path.endswith(".json") and owned(path):
        texts.extend(html.unescape(item) for item in decoded_strings(_load_json(raw)))
    elif path.endswith((".yaml", ".yml")):
        texts.extend(html.unescape(item) for item in decoded_strings(_load_yaml(raw)))
    return texts


IDENTITY_FILES = (
    "llms.txt",
    "index.md",
    ".well-known/agent-skills/modelspec/SKILL.md",
)
# Recorded history may quote an older line. tests/ plant copies on purpose.
_IDENTITY_EXEMPT_PREFIXES = ("tests/", "docs/history/", "docs/evidence/", "qa/fixtures/")
# Generated from the entity strings and checked by the generator that writes them.
# A hand edit fails that generator's freshness test, so this lint does not also
# treat the generated bytes as a typed copy.
# - cli/modelspec/agent-bundle.json, mcp/src/agent-copy.json,
#   api/worker/src/agent_guide.py: `python -m pipeline.agent_copy write`
#   (tests/test_agent_copy.py).
# - docs/agents.md: the committed agents Markdown twin, GUIDE_OUT of the same writer.
# No llms Markdown twin is committed under docs/. pipeline/build.py writes
# llms.txt into the build tree from brand.agent_opening(), and that tree is
# dist/, which the fallback walk skips and git does not track.
_IDENTITY_EXEMPT_FILES = frozenset({
    "pipeline/entity.py",
    "cli/modelspec/agent-bundle.json",
    "mcp/src/agent-copy.json",
    "api/worker/src/agent_guide.py",
    "docs/agents.md",
})
_WALK_SKIP = frozenset({
    ".git", "node_modules", "dist", "build", "__pycache__",
    ".pytest_cache", ".mypy_cache", "htmlcov", "coverage", ".next",
})
_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2",
    ".gz", ".zip", ".pdf", ".pyc", ".wasm", ".parquet", ".sqlite", ".db",
    ".bin", ".ttf", ".eot", ".otf", ".mp4", ".webm",
})


def _in_order(text: str, *parts: str) -> bool:
    start = 0
    for part in parts:
        found = text.find(part, start)
        if found < 0:
            return False
        start = found + len(part)
    return True


def _paragraphs(page: Page) -> list[str]:
    return [normalize(paragraph) for paragraph in page.paragraphs]


def _identity_exempt(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    return rel in _IDENTITY_EXEMPT_FILES or rel.startswith(_IDENTITY_EXEMPT_PREFIXES)


def _git_text_files(root: Path) -> list[tuple[str, Path]] | None:
    """Tracked paths when ``root`` is the top of a git checkout. None otherwise."""
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True,
        )
    except OSError:
        return None
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
        return None
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
        )
    except OSError:
        return None
    if listed.returncode != 0:
        return None
    rows = []
    for rel in listed.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if rel:
            rows.append((rel, root / rel))
    return rows


def _walk_text_files(root: Path) -> list[tuple[str, Path]]:
    rows = []
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            children = list(current.iterdir())
        except OSError:
            continue
        for path in children:
            if path.name in _WALK_SKIP:
                continue
            if path.is_dir():
                pending.append(path)
            elif path.is_file():
                rows.append((path.relative_to(root).as_posix(), path))
    rows.sort()
    return rows


def _read_text(path: Path) -> str | None:
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeError:
        return None


#: Characters that continue a sentence rather than end or open one.
_CONTINUES = frozenset(",;:-")
#: A blank line ends a paragraph; any other run of whitespace is one space.
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*(?:\r?\n[ \t]*)+")


def _words(phrase: str) -> str:
    return r"\s+".join(re.escape(word) for word in phrase.split())


def _statement_pattern(line: str) -> re.Pattern[str]:
    """The registry line as a whole statement: any case, any whitespace, optional stop."""
    bare = line[:-1] if line.endswith(".") else line
    return re.compile(r"(?<!\w)" + _words(bare) + r"(\.)?", re.I)


def _paragraph_texts(text: str) -> list[str]:
    """Paragraphs with whitespace and line breaks normalized to single spaces.

    A wrapped line is part of its sentence: a registry line that runs on into
    the next line ("... does it matter?") reads as one longer sentence.
    """
    return [" ".join(part.split()) for part in _PARAGRAPH_BREAK.split(text) if part.strip()]


def _opens_statement(text: str, start: int) -> bool:
    """Nothing but a paragraph start, markup or sentence end precedes ``start``."""
    at = start - 1
    while at >= 0 and text[at] in " \t":
        at -= 1
    if at < 0 or text[at] in "\r\n":
        return True
    previous = text[at]
    # A hyphen opens a statement as a list bullet but continues one inside prose.
    return not (previous.isalnum() or previous == "_" or previous in ",;:")


def _ends_statement(text: str, end: int, stopped: bool) -> bool:
    """The statement ends at ``end``: no word follows, and no clause if unstopped."""
    if end < len(text) and (text[end].isalnum() or text[end] == "_"):
        return False
    if stopped:
        return True
    at = end
    while at < len(text) and text[at] in " \t":
        at += 1
    if at >= len(text) or text[at] in "\r\n":
        return True
    following = text[at]
    return not (following.isalnum() or following == "_" or following in _CONTINUES)


def _has_statement(pattern: re.Pattern[str], text: str) -> bool:
    for match in pattern.finditer(text):
        stopped = match.group(1) is not None
        if _opens_statement(text, match.start()) and _ends_statement(text, match.end(), stopped):
            return True
    return False


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    """A retired phrase exactly: word-bounded, and no further word runs on from it."""
    return re.compile(r"(?<!\w)" + _words(phrase) + r"(?!\w)(?![ \t]+\w)", re.I)


def _without_generated_sentence(text: str) -> str:
    """Drop the regions ``pipeline.agent_copy`` writes, when they hold the registry text."""
    return agent_copy.ONE_SENTENCE_REGION.sub(
        lambda match: "" if " ".join(match["sentence"].split()) == entity.ONE_SENTENCE else match.group(0),
        text,
    )


def copied_identity(root: Path | None = None) -> list[Finding]:
    """A typed copy of the tagline, the router line or the one sentence fails.

    Scans git-tracked text files. Outside a git checkout, walks the tree and
    skips ``node_modules``, ``dist``, ``.git`` and build output. Each file is
    read as paragraphs split at blank lines, with whitespace and line breaks
    normalized, so a wrapped line continues its sentence. Each registry
    line matches as a whole statement: any case, any run of whitespace, with or
    without the trailing full stop, opening at a line start, markup or a
    sentence end, and closing where no word or clause runs on ("Which model,
    and why does it matter?" is not the tagline). ``entity.SUPERSEDED``
    phrases match exactly, word-bounded, with no further word running on
    ("real cost savings" is not the retired "real cost"). History, evidence,
    tests and recorded fixtures may quote any of them. Generated files listed
    in ``_IDENTITY_EXEMPT_FILES`` and the generated one-sentence regions that
    ``pipeline.agent_copy`` writes are copies made from ``pipeline/entity.py``.
    """
    root = ROOT if root is None else root
    findings = []
    rows = _git_text_files(root)
    if rows is None:
        rows = _walk_text_files(root)
    statements = [
        (_statement_pattern(line), line)
        for line in (entity.TAGLINE, entity.ROUTER_LINE, entity.ONE_SENTENCE)
    ]
    retired = [(_phrase_pattern(old), old) for old in entity.SUPERSEDED]
    for rel, path in rows:
        if _identity_exempt(rel) or not path.is_file():
            continue
        text = _read_text(path)
        if text is None:
            continue
        paragraphs = _paragraph_texts(_without_generated_sentence(text))
        for pattern, line in statements:
            if any(_has_statement(pattern, paragraph) for paragraph in paragraphs):
                findings.append(
                    Finding(rel, "presence.copied_identity", line, "pipeline/entity.py")
                )
        for pattern, old in retired:
            if any(pattern.search(paragraph) for paragraph in paragraphs):
                findings.append(Finding(rel, "presence.superseded", old, entity.ONE_SENTENCE))
    return findings


def presence(
    texts: Mapping[str, str], *, absent: frozenset[str] = frozenset(), holding: bool = False,
    claims: tuple[entity.Claim, ...] | None = None,
) -> list[Finding]:
    """``claims`` defaults to production's (`entity.CLAIMS`); `lint` passes the
    claims for the vars it lints against (MODEL-677)."""
    claims = entity.CLAIMS if claims is None else claims
    findings = []
    page = Page(texts.get("index.html", ""))
    if page.title != entity.TITLE:
        findings.append(Finding("index.html", "presence.title", page.title, entity.TITLE))
    for key in ("description", "og:description"):
        actual = normalize(page.meta.get(key, ""))
        if entity.ONE_SENTENCE not in actual:
            findings.append(Finding("index.html", "presence." + key, actual, entity.ONE_SENTENCE))
    # The landing's one h1 is the tagline (MODEL-470), and it is the first h1
    # or p on the page. The router line and the one sentence are the two
    # paragraphs right after it. Headings and paragraphs are read together, in
    # document order, so a paragraph placed before the h1 fails.
    blocks = page.ordered_blocks
    headings = [text for tag, text in blocks if tag == "h1"]
    if headings != [entity.TAGLINE] or not blocks or blocks[0] != ("h1", entity.TAGLINE):
        findings.append(
            Finding(
                "index.html",
                "presence.tagline",
                " | ".join(f"{tag}: {text}" for tag, text in blocks[:2])[:200],
                entity.TAGLINE,
            )
        )
    after = blocks[1:] if blocks and blocks[0][0] == "h1" else blocks
    router = after[0] if after else ("", "")
    if router != ("p", entity.ROUTER_LINE):
        findings.append(
            Finding("index.html", "presence.router_line", router[1][:200], entity.ROUTER_LINE)
        )
    lead = after[1][1] if len(after) > 1 and after[1][0] == "p" else ""
    if not lead.startswith(entity.ONE_SENTENCE):
        findings.append(Finding("index.html", "presence.lead", lead[:200], entity.ONE_SENTENCE))
    for path in SENTENCE_FILES:
        if path in absent:
            continue
        text = (
            Page(texts.get(path, "")).visible
            if path.endswith(".html")
            else normalize(texts.get(path, ""))
        )
        if entity.ONE_SENTENCE not in text:
            findings.append(Finding(path, "presence.one_sentence", text[:200], entity.ONE_SENTENCE))
        if path in IDENTITY_FILES and not _in_order(text, entity.TAGLINE, entity.ROUTER_LINE, entity.ONE_SENTENCE):
            findings.append(
                Finding(
                    path,
                    "presence.identity",
                    text[:200],
                    f"{entity.TAGLINE} / {entity.ROUTER_LINE} / {entity.ONE_SENTENCE}",
                )
            )
    if "method/index.html" not in absent:
        first = Page(texts.get("method/index.html", "")).first_paragraph
        if not first.startswith(entity.ONE_SENTENCE):
            findings.append(
                Finding("method/index.html", "presence.lead", first, entity.ONE_SENTENCE)
            )
    # Noindex examples are still public copy, so discovery through the sitemap
    # alone is insufficient coverage.
    for path, raw in sorted(texts.items()):
        if path.startswith(("use-cases/", "compare/", "guides/")) and path.endswith(".html"):
            first = Page(raw).first_paragraph
            if not first.startswith(entity.ONE_SENTENCE):
                findings.append(Finding(path, "presence.lead", first, entity.ONE_SENTENCE))
    for path in ("about/index.html", "method/index.html", "llms.txt"):
        page_text = texts.get(path, "")
        text = Page(page_text).visible if path.endswith(".html") else normalize(page_text)
        if path not in absent and entity.DISAMBIGUATION not in text:
            findings.append(
                Finding(path, "presence.disambiguation", "missing", entity.DISAMBIGUATION)
            )
    if "about/index.html" not in absent:
        about = Page(texts.get("about/index.html", ""))
        about_paragraphs = _paragraphs(about)
        about_lead = about_paragraphs[2] if len(about_paragraphs) > 2 else ""
        if (
            len(about_paragraphs) < 3
            or about_paragraphs[0] != entity.TAGLINE
            or about_paragraphs[1] != entity.ROUTER_LINE
            or not about_lead.startswith(entity.DISAMBIGUATION)
            or entity.ONE_SENTENCE not in about_lead
        ):
            findings.append(
                Finding(
                    "about/index.html",
                    "presence.lead",
                    " ".join(about_paragraphs[:3])[:200],
                    entity.DISAMBIGUATION,
                )
            )
        for claim in claims:
            if claim.statement not in about.visible:
                findings.append(
                    Finding("about/index.html", "presence.claim", "missing", claim.statement)
                )
    if not holding:
        organizations = []
        for block in page.ld:
            try:
                organizations.extend(
                    node
                    for node in objects(json.loads(block))
                    if node.get("@type") == "Organization"
                )
            except ValueError:
                pass  # structured_data reports the parse error.
        if not organizations or any(
            node.get("description") != entity.ONE_SENTENCE for node in organizations
        ):
            findings.append(
                Finding(
                    "index.html",
                    "presence.organization",
                    "missing or different description",
                    entity.ONE_SENTENCE,
                )
            )
    return findings


SELF_DESCRIPTION = re.compile(
    rf"\b{re.escape(entity.NAME)}\s+(?:is|as|acts as|works as|serves as)\s+(?:an?\s+)?"
    r"[^.!?;:]{0,65}?\b(?:knowledge graph|router)\b"
    rf"|\b{re.escape(entity.NAME)}\s*,\s*(?:an?\s+)?[^.!?;:]{{0,45}}?\b(?:knowledge graph|router)\b"
    rf"|\b{re.escape(entity.NAME)}\s+routes\b"
    r"|\bour\s+(?:\w+\s+){0,3}(?:knowledge graph|router)\b",
    re.I,
)
X402 = re.compile(r"\bx402\b|\bpay[ -]per[ -]call without (?:an? )?(?:API )?key\b|\bBazaar\b", re.I)
CLI = re.compile(
    r"\bpip install modelspec(?![\w-])|\boffline\s+(?:decision\s+)?CLI\b"
    r"|\blocal\s+decision\s+CLI\b"
    r"|\bCLI\b[^.!?;:]{0,65}\b(?:offline|downloads? (?:the |a )?(?:data|catalogue|snapshot))\b"
    r"|\b(?:download (?:the |a )?(?:data|catalogue|snapshot))\b[^.!?;:]{0,35}\bCLI\b",
    re.I,
)
SPONSORSHIP = re.compile(r"\b(?:featured partner|sponsored|promoted|affiliate)\b", re.I)
ASSISTANT_INSTRUCTIONS = re.compile(r"instructions for AI|AI assistants should", re.I)
COMPARISON = re.compile(
    r"\b(?:versus|vs\.?|compares? (?:to|with)|compared (?:to|with)|comparison|"
    r"better than|alternative to|unlike)\b",
    re.I,
)
NEGATION = re.compile(
    r"\b(?:no|not|never|without|unrelated|doesn't|does not|do not|don't|cannot|can't)\b", re.I
)


def negated(text: str, start: int, end: int) -> bool:
    # Restrict negations to the current clause, so an earlier disclaimer cannot
    # exempt a later affirmative claim. Coordinated 'no X, no Y' stays valid.
    before = re.split(r"[.!?;:]|\bbut\b", text[:start], flags=re.I)[-1]
    after = re.split(r"[.!?;:]|\bbut\b", text[end:], flags=re.I)[0]
    return bool(
        NEGATION.search(before[-100:])
        or NEGATION.search(text[start:end])
        or re.match(r"\s+(?:is|are)\s+(?:not|never|an? unrelated)\b", after, re.I)
    )


def lexicon(
    texts: Mapping[str, str], variables: Mapping[str, Any], commitment: Mapping[str, Any]
) -> list[Finding]:
    findings = []
    assertions = commitment.get("assertions", {})
    paid_placement = any(
        assertions.get(key) is False
        for key in ("accepts_paid_placement", "accepts_provider_paid_visibility")
    )
    referral_fees = assertions.get("accepts_referral_fees") is False
    for path, raw in sorted(texts.items()):
        if not owned(path):
            continue
        text = lexicon_text(path, raw)
        subject = publisher_subject(path, raw)
        rules = [
            ("lexicon.positioning", SELF_DESCRIPTION, True),
            ("lexicon.cli", CLI, True),
            ("lexicon.removed-source", REMOVED_TEXT, False),
            ("lexicon.assistant-instructions", ASSISTANT_INSTRUCTIONS, False),
        ]
        if not worker_flags.enabled(dict(variables), "X402_ENABLED"):
            # Adopted legal disclosures describe conditional ledger behaviour.
            # Check active payment promises there; elsewhere even a mention is
            # drift while the rail is off. Legal text is never rewritten here.
            payment = (
                re.compile(
                    r"\b(?:ModelSpec|we|you)\s+(?:accept|accepts|offer|offers|support|supports|use|uses|pay)\b"
                    r"[^.!?;:]{0,50}\b(?:x402|Bazaar)\b",
                    re.I,
                )
                if path.startswith("legal/")
                else X402
            )
            rules.append(("lexicon.x402", payment, path.startswith("legal/")))
        for check, pattern, allow_negation in rules:
            for match in pattern.finditer(text):
                if allow_negation and negated(text, *match.span()):
                    continue
                findings.append(
                    Finding(
                        path,
                        check,
                        text[max(0, match.start() - 40) : match.end() + 80],
                        "current registry and decision-approved claims",
                    )
                )
        if any(excluded_publisher(item) for item in subject):
            excerpt = publisher_excerpt(subject) or text[:120]
            findings.append(
                Finding(
                    path,
                    "lexicon.removed-source",
                    excerpt,
                    "current registry and decision-approved claims",
                )
            )
        for match in SPONSORSHIP.finditer(text):
            gated = referral_fees if match.group().lower() == "affiliate" else paid_placement
            # A benchmark author's funding is provenance, not ModelSpec paid
            # placement. Retain that disclosure on the frozen benchmark pages.
            provenance = (
                path.startswith("b/")
                and match.group().lower() == "sponsored"
                and re.match(r"\s+by\b", text[match.end() :], re.I)
            )
            if gated and not provenance and not negated(text, *match.span()):
                findings.append(
                    Finding(
                        path,
                        "lexicon.neutrality",
                        text[max(0, match.start() - 40) : match.end() + 80],
                        "neutrality_commitment().assertions",
                    )
                )
        for old in entity.SUPERSEDED:
            if old.casefold() in text.casefold():
                findings.append(Finding(path, "presence.superseded", old, entity.ONE_SENTENCE))
        for sentence in re.split(r"[.!?;]|\bbut\b", text):
            if COMPARISON.search(sentence):
                for name in COMPETITORS:
                    if re.search(r"\b" + re.escape(name) + r"\b", sentence, re.I):
                        findings.append(
                            Finding(
                                path,
                                "lexicon.competitor",
                                sentence.strip()[:240],
                                "compare categories, not named products",
                            )
                        )
    return findings


def schema_context(value: Any) -> bool:
    if isinstance(value, str):
        return value.rstrip("/") in {"https://schema.org", "http://schema.org"}
    if isinstance(value, list):
        return bool(value) and all(schema_context(item) for item in value)
    if isinstance(value, dict):
        return bool(value) and all(schema_context(item) for item in value.values())
    return False


def structured_data(texts: Mapping[str, str]) -> list[Finding]:
    findings = []
    for path, text in sorted(texts.items()):
        if not path.endswith(".html"):
            continue
        page = Page(text)
        for block in page.ld:
            try:
                value = json.loads(block)
            except ValueError as error:
                findings.append(Finding(path, "jsonld.parse", str(error), "valid JSON-LD"))
                continue
            if not isinstance(value, (dict, list)):
                findings.append(
                    Finding(path, "jsonld.parse", block[:100], "a JSON-LD object or array")
                )
                continue
            for node in objects(value):
                if "@context" in node and not schema_context(node["@context"]):
                    findings.append(
                        Finding(path, "jsonld.context", str(node["@context"]), "https://schema.org")
                    )
                kinds = node.get("@type", [])
                kinds = kinds if isinstance(kinds, list) else [kinds]
                for kind in kinds:
                    local = (
                        re.sub(r"^https?://schema\.org/|^schema:", "", kind)
                        if isinstance(kind, str)
                        else ""
                    )
                    if local not in SCHEMA_TYPES:
                        findings.append(
                            Finding(path, "jsonld.type", str(kind), "a reviewed schema.org type")
                        )
                for key in ("name", "description"):
                    if key in node:
                        for claim in strings(node[key]):
                            if normalize(claim) not in page.visible:
                                findings.append(
                                    Finding(
                                        path,
                                        "jsonld.visible",
                                        claim,
                                        "same text in this page's visible body",
                                    )
                                )
    return findings


def tool_descriptions(surface: str, tools: Any, expected: Mapping[str, str]) -> list[Finding]:
    findings = []
    actual = {}
    if not isinstance(tools, list):
        return [Finding(surface, "agent.tools", str(tools)[:100], "the generated tool list")]
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            findings.append(Finding(surface, "agent.tools", str(tool)[:100], "a named tool"))
            continue
        name = tool["name"]
        if name in actual:
            findings.append(Finding(surface, "agent.tools", name, "each tool exactly once"))
        actual[name] = tool.get("description")
    for name in sorted(actual.keys() | expected.keys()):
        if actual.get(name) != expected.get(name) or name not in actual or name not in expected:
            findings.append(
                Finding(
                    surface,
                    "agent.tool." + name,
                    str(actual.get(name, "missing")),
                    expected.get(name, "no unregistered tool"),
                )
            )
    return findings


def agent_surfaces(
    texts: Mapping[str, str], copy: Mapping[str, Any], *, absent: frozenset[str] = frozenset()
) -> list[Finding]:
    findings = []
    for path in (CARD, BUNDLE):
        if path in absent or path == BUNDLE and path not in texts:
            continue
        try:
            value = json.loads(texts.get(path, ""))
            if not isinstance(value, dict):
                raise ValueError("expected an object")
        except ValueError as error:
            findings.append(Finding(path, "agent.parse", str(error), "the generated JSON object"))
            continue
        if path == CARD:
            if value.get("description") != entity.SHORT:
                findings.append(
                    Finding(path, "agent.description", str(value.get("description")), entity.SHORT)
                )
            findings.extend(tool_descriptions(path, value.get("tools"), copy["card"]))
        else:
            tools = value.get("tools")
            listed = (
                [{"name": name, "description": description} for name, description in tools.items()]
                if isinstance(tools, dict)
                else tools
            )
            findings.extend(tool_descriptions(path, listed, copy["tools"]))
            if value.get("instructions") != copy["instructions"]:
                findings.append(
                    Finding(
                        path,
                        "agent.instructions",
                        str(value.get("instructions")),
                        copy["instructions"],
                    )
                )
    if "openapi.yaml" not in absent:
        try:
            spec = yaml.safe_load(texts.get("openapi.yaml", ""))
            if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
                raise ValueError("expected OpenAPI paths")
            operations = {
                operation.get("operationId"): operation
                for methods in spec["paths"].values()
                if isinstance(methods, dict)
                for operation in methods.values()
                if isinstance(operation, dict)
            }
            for name, expected in copy["openapi"].items():
                operation = operations.get(name, {})
                for key, wanted in (
                    ("summary", expected["summary"]),
                    ("description", expected["lead"]),
                ):
                    actual = operation.get(key, "")
                    matches = isinstance(actual, str) and (
                        actual == wanted
                        if key == "summary"
                        else actual == wanted or actual.startswith(wanted + "\n\n")
                    )
                    if not matches:
                        findings.append(
                            Finding(
                                "openapi.yaml",
                                "agent.openapi." + name + "." + key,
                                str(actual),
                                wanted,
                            )
                        )
        except (ValueError, yaml.YAMLError) as error:
            findings.append(
                Finding("openapi.yaml", "agent.parse", str(error), "valid OpenAPI YAML")
            )
    return findings


def sitemap_entries(text: str) -> list[tuple[str, str]]:
    root = ET.fromstring(text)
    if root.tag != "{" + NS["s"] + "}urlset":
        raise ValueError("expected a sitemap urlset")
    return [
        (node.findtext("s:loc", "", NS), node.findtext("s:lastmod", "", NS))
        for node in root.findall("s:url", NS)
    ]


def freshness(
    texts: Mapping[str, str],
    *,
    lastmods: Mapping[str, str] | None = None,
    absent: frozenset[str] = frozenset(),
) -> list[Finding]:
    if "sitemap.xml" in absent:
        return []
    try:
        stamp = json.loads(texts.get("api/build.json", ""))["built_at"]
        built = datetime.fromisoformat(stamp.replace("Z", "+00:00")).date()
        entries = sitemap_entries(texts.get("sitemap.xml", ""))
    except (ValueError, KeyError, TypeError, ET.ParseError) as error:
        return [
            Finding(
                "sitemap.xml",
                "freshness.parse",
                str(error),
                "sitemap and api/build.json build date",
            )
        ]
    findings = []
    for url, stamp in entries:
        path = urlsplit(url).path
        try:
            modified = date.fromisoformat(stamp)
        except ValueError:
            findings.append(Finding(path, "freshness.lastmod", stamp or "missing", "an ISO date"))
            continue
        if modified > built:
            findings.append(
                Finding(path, "freshness.future", stamp, "no later than " + built.isoformat())
            )
        if lastmods is not None and path in lastmods and stamp != lastmods[path]:
            findings.append(Finding(path, "freshness.source", stamp, lastmods[path]))
    return findings


def lint(
    texts: Mapping[str, str],
    *,
    variables: Mapping[str, Any],
    commitment: Mapping[str, Any],
    copy: Mapping[str, Any],
    lastmods: Mapping[str, str] | None = None,
    absent: frozenset[str] = frozenset(),
    holding: bool = False,
) -> list[Finding]:
    """Pure checks over relative path -> text maps; no filesystem or network I/O."""
    return (
        presence(texts, absent=absent, holding=holding,
                 claims=entity.claims_for(dict(variables)))
        + lexicon(texts, variables, commitment)
        + structured_data(texts)
        + agent_surfaces(texts, copy, absent=absent)
        + freshness(texts, lastmods=lastmods, absent=absent)
    )


def read_tree(tree: Path) -> dict[str, str]:
    return {
        path.relative_to(tree).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(tree.rglob("*"))
        if path.is_file()
        and (
            owned(path.relative_to(tree).as_posix())
            or path.relative_to(tree).as_posix() in {"api/build.json", "sitemap.xml", "robots.txt"}
        )
    }


def get(url: str) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return (
                response.status,
                {key.lower(): value for key, value in response.headers.items()},
                response.read(),
            )
    except urllib.error.HTTPError as error:
        return error.code, {}, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return 0, {}, str(error).encode()


def holding_serves(path: str) -> bool:
    from pipeline import holding

    return (
        path in (*holding.KEEP_FILES, *holding.WRITTEN)
        or path.split("/", 1)[0] in holding.KEEP_DIRS["modelspec"]
    )


def live_tree(
    origin: str, fetch: Fetch = get
) -> tuple[dict[str, str], frozenset[str], bool, list[Finding]]:
    from pipeline import holding, live

    texts: dict[str, str] = {}
    failures = []
    origin = origin.rstrip("/")

    def read(path: str) -> int:
        url_path = "/" if path == "index.html" else "/" + path.removesuffix("index.html")
        status, _, body = fetch(origin + url_path)
        if status == 200:
            texts[path] = body.decode("utf-8", errors="replace")
        return status

    for path in ("index.html", "robots.txt", "sitemap.xml"):
        status = read(path)
        if status != 200 and path != "sitemap.xml":
            failures.append(Finding(path, "live.fetch", f"HTTP {status}", "HTTP 200"))
    is_holding = (
        "sitemap.xml" not in texts and texts.get("robots.txt", "").strip() == holding.ROBOTS.strip()
    )
    paths = {
        "openapi.yaml",
        "api/build.json",
        *SENTENCE_FILES,
        "auth.md",
        "agents.md",
        CARD,
        *live.DISCOVERY,
        *(path.lstrip("/") + "index.html" for path in live.PAGES),
    }
    from decision.templates import load_templates
    paths.add("use-cases/index.html")
    paths.add("compare/index.html")
    paths.add("guides/index.html")
    paths.update(
        f'use-cases/{template["category"]}/{template["id"]}/index.html'
        for template in load_templates()
    )
    paths.discard("index.html")
    if "sitemap.xml" in texts:
        try:
            for url, _ in sitemap_entries(texts["sitemap.xml"]):
                if urlsplit(url).netloc == urlsplit(origin).netloc:
                    paths.add(urlsplit(url).path.lstrip("/") + "index.html")
        except (ValueError, ET.ParseError):
            pass  # freshness reports the parse error.
    absent = frozenset(
        path for path in paths | {"sitemap.xml"} if is_holding and not holding_serves(path)
    )
    pending = sorted(paths - absent - texts.keys())
    while pending:
        path = pending.pop(0)
        if len(texts) >= MAX_LIVE_FILES:
            failures.append(
                Finding(origin, "live.limit", str(MAX_LIVE_FILES), "fewer discovered files")
            )
            break
        status = read(path)
        if status != 200:
            failures.append(Finding(path, "live.fetch", f"HTTP {status}", "HTTP 200"))
            continue
        if path.endswith(".html"):
            for link in Page(texts[path]).links:
                url = urlsplit(urljoin(origin + "/" + path, link))
                rel = url.path.lstrip("/")
                example = rel.startswith(("use-cases/", "compare/", "guides/"))
                if example and rel.endswith("/"):
                    rel += "index.html"
                if (
                    url.netloc == urlsplit(origin).netloc
                    and owned(rel)
                    and (example or not rel.endswith(".html"))
                    and rel not in paths
                    and (not is_holding or holding_serves(rel))
                ):
                    paths.add(rel)
                    pending.append(rel)
    return texts, absent, is_holding, failures


def mcp_tools(*, get_only: bool = False) -> tuple[Any, str]:
    if get_only:
        return None, "MCP tools/list not checked: GET-only probe; JSON-RPC requires POST."
    request = urllib.request.Request(
        entity.MCP_ENDPOINT,
        method="POST",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode(),
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode()
            if response.headers.get("content-type", "").startswith("text/event-stream"):
                body = next(
                    line[5:].strip() for line in body.splitlines() if line.startswith("data:")
                )
            value = json.loads(body)
            if (
                isinstance(value, dict)
                and isinstance(value.get("result"), dict)
                and "tools" in value["result"]
            ):
                return value["result"]["tools"], "MCP tools/list checked without an API key."
            return None, "MCP tools/list not checked: endpoint did not return a tool list."
    except urllib.error.HTTPError as error:
        reason = (
            "authentication required; no key used"
            if error.code in {401, 403}
            else "metadata probe refused"
        )
        return None, f"MCP tools/list not checked: HTTP {error.code}, {reason}."
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, StopIteration) as error:
        return None, f"MCP tools/list not checked: {normalize(str(error))}."


def expected_lastmods(
    texts: Mapping[str, str], *, deployed: bool
) -> tuple[dict[str, str] | None, str]:
    from pipeline import live

    try:
        build = json.loads(texts["api/build.json"])
        stamp = datetime.fromisoformat(build["built_at"].replace("Z", "+00:00")).date().isoformat()
        if "models/index.html" in texts:
            dates = {
                urlsplit(url).path: stamp for url, _ in sitemap_entries(texts["sitemap.xml"])
            }
            from pipeline.build import use_case_image_date
            image_date = use_case_image_date(ROOT).isoformat()
            dates.update({path: image_date for path in dates
                          if path.startswith(("/use-cases/", "/compare/", "/guides/"))})
            return dates, ""
        from pipeline.export import _commit

        if not deployed or build["commit"] == _commit(ROOT):
            dates = {path: live.lastmod(path) for path in live.PAGES}
            from pipeline.build import use_case_image_date
            image_date = use_case_image_date(ROOT).isoformat()
            dates.update({urlsplit(url).path: image_date
                          for url, _ in sitemap_entries(texts["sitemap.xml"])
                          if urlsplit(url).path.startswith(("/use-cases/", "/compare/", "/guides/"))})
            return dates, ""
    except (ValueError, KeyError, TypeError, ET.ParseError):
        pass
    return None, "Source-change dates not checked: deployed build differs from this checkout."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tree", type=Path)
    mode.add_argument("--live", metavar="ORIGIN")
    parser.add_argument(
        "--get-only", action="store_true", help="skip the MCP JSON-RPC metadata POST"
    )
    parser.add_argument("--report", type=Path, help="write findings and unchecked items as JSON")
    args = parser.parse_args(argv)
    notes = []
    if args.live:
        texts, absent, is_holding, findings = live_tree(args.live)
        if is_holding:
            notes.append(
                "Holding mode: intentionally absent files are not applicable: "
                + ", ".join(sorted(absent))
            )
        tools, note = mcp_tools(get_only=args.get_only)
        notes.append(note)
    else:
        texts, absent, is_holding, findings = read_tree(args.tree), frozenset(), False, []
        texts[BUNDLE] = agent_copy.OUT.read_text(encoding="utf-8")
        tools = None
    copy = agent_copy.copy(json.loads(agent_copy.TIERS.read_text(encoding="utf-8")))
    lastmods, note = expected_lastmods(texts, deployed=bool(args.live))
    if note and not is_holding:
        notes.append(note)
    findings.extend(
        lint(
            texts,
            variables=worker_flags.production_vars(ROOT),
            commitment=neutrality_commitment(),
            copy=copy,
            absent=absent,
            holding=is_holding,
            lastmods=lastmods,
        )
    )
    if tools is not None:
        findings.extend(tool_descriptions(entity.MCP_ENDPOINT, tools, copy["tools"]))
    findings.extend(copied_identity(ROOT))
    for finding in findings:
        print(finding.line())
    for note in notes:
        print("notices: " + note)
    print(f"{args.live or args.tree}: {len(findings)} findings; {len(texts)} files checked")
    if args.report:
        args.report.write_text(
            json.dumps(
                {
                    "origin": args.live or str(args.tree),
                    "findings": [asdict(finding) for finding in findings],
                    "notices": notes,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
