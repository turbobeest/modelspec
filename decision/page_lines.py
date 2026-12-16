"""MODEL-646: a fetched HTML page as lines (headings, table rows with their cells, plain text).

Standard library plus PyYAML: this file may be copied into a Worker. The title is kept apart from
the lines. ``render`` is the text a reader is shown and the text a quote is checked against.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

#: The same cut as ``decision.cited_reader.MAX_PAGE_CHARS`` (a test holds them equal).
MAX_PAGE_CHARS = 90000

_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                              "–": "-", "—": "-", "\u00a0": " "})


def fold(text: str) -> str:
    """Case, whitespace and typographic quotes and dashes folded, for a span match."""
    return re.sub(r"\s+", " ", text.translate(_TYPOGRAPHIC)).strip().casefold()


#: Tags whose content a reader does not see (``head`` and ``title`` are read apart).
SKIP_TAGS = frozenset({"script", "style", "template", "noscript", "head", "title"})
#: Only document ``<title>`` elements in visible document structure populate ``title`` (G6).
_TITLE_SKIP = frozenset({"svg", "math", "symbol", "template", "noscript", "script", "style"})
#: Inline elements that mark text as struck out / withdrawn.
_STRUCK_TAGS = frozenset({"del", "s", "strike"})
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                       "meta", "source", "track", "wbr"})
#: Tags that start a new line of text; text inside any other tag runs on (``user<em>name``),
#: except a digit after a digit across a tag (G1: ``128000<sup>1</sup>``) or a capitalised
#: badge/word after an alphanumeric character across a tag (``5.1<span>Legacy</span>``).
BLOCK_TAGS = frozenset({"address", "article", "aside", "blockquote", "br", "dd", "details", "div",
                        "dl", "dt", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
                        "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
                        "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead",
                        "tr", "ul", "body", "html"})
_HEADINGS = {f"h{n}": n for n in range(1, 7)}
#: Navigation/sidebar containers whose headings must not scope main-body content.
_NON_HEADING_TAGS = frozenset({"nav", "aside"})
_NON_HEADING_ROLES = frozenset({"navigation", "complementary"})


def _is_non_heading_container(tag: str, attrs) -> bool:
    """Whether this element is a navigation/sidebar container whose headings stay plain text."""
    if tag in _NON_HEADING_TAGS:
        return True
    for k, v in attrs:
        if k.lower() == "role" and v:
            if any(tok in _NON_HEADING_ROLES for tok in v.lower().split()):
                return True
    return False


def _attr_hidden(attrs) -> bool:
    """Whether an element's attributes hide it from a reader."""
    found = {k.lower(): (v or "") for k, v in attrs}
    style = re.sub(r"\s+", "", found.get("style", "").lower())
    return "hidden" in found or found.get("aria-hidden", "").lower() == "true" \
        or "display:none" in style or "visibility:hidden" in style


def is_hidden(tag: str, attrs) -> bool:
    """Whether this element's own markup hides it from a reader."""
    return tag in SKIP_TAGS or _attr_hidden(attrs)


@dataclass(frozen=True)
class Line:
    text: str  # header and data rows: cells joined by " | "
    kind: str  # "heading" | "header" | "row" | "text"
    level: int | None = None  # heading level 1 to 6
    table: int | None = None  # index of the table on the page
    cells: tuple[str, ...] = ()
    continued: bool = False  # heading line emitted after a block break inside an unclosed heading
    struck: bool = False  # line contains non-whitespace text from a struck-out element
    sidebar: bool = False  # line came from a nav/aside/complementary container


@dataclass(frozen=True)
class PageLines:
    title: str
    lines: tuple[Line, ...]
    truncated: bool


def _squash(text: str) -> str:
    return " ".join(text.split())


@dataclass
class _Table:
    index: int | None  # None for a row outside any table
    implicit: bool = False
    in_head: int = 0
    row: list[tuple[str, str]] | None = None  # (tag, text) per finished cell
    row_in_head: bool = False
    row_struck: bool = False
    cell_tag: str | None = None
    cell: list[str] = field(default_factory=list)


class _Lines(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # (tag, hidden from body text, outside visible document title structure, inside nav/aside);
        # only document <title> elements in visible document structure populate title.
        self.stack: list[tuple[str, bool, bool, bool]] = []
        self.lines: list[Line] = []
        self.buf: list[str] = []
        self.buf_struck = False
        self.buf_sidebar = False
        self.heading: int | None = None
        self.heading_flushed = False
        self.tables: list[_Table] = []
        self.table_count = 0
        self.title: list[str] | None = None
        self.title_done = False
        self.title_text = ""
        self.after_tag = False  # a tag stands between the text so far and the text to come
        self.open: dict[str, int] = {}  # by tag: how many elements on the stack

    def _in_struck(self) -> bool:
        return any(self.open.get(tag) for tag in _STRUCK_TAGS)

    # -- output ------------------------------------------------------------------------
    def _flush(self) -> None:
        text = _squash("".join(self.buf))
        struck = self.buf_struck
        sidebar = self.buf_sidebar or bool(self.stack and self.stack[-1][3])
        self.buf, self.buf_struck, self.buf_sidebar = [], False, False
        if text:
            if self.heading is not None and not sidebar:
                self.lines.append(Line(text, "heading", level=self.heading,
                                       continued=self.heading_flushed, struck=struck))
            else:
                self.lines.append(Line(text, "text", struck=struck, sidebar=sidebar))

    def _end_cell(self) -> None:
        t = self.tables[-1]
        if t.cell_tag is not None and t.row is not None:
            t.row.append((t.cell_tag, _squash("".join(t.cell))))
        t.cell_tag, t.cell = None, []

    def _end_row(self) -> None:
        if not self.tables:
            return
        self._end_cell()
        t = self.tables[-1]
        row, t.row, struck, t.row_struck = t.row, None, t.row_struck, False
        if row and any(text for _, text in row):
            self._flush()  # loose text before this row comes first
            cells = tuple(text for _, text in row)
            header = t.row_in_head or all(tag == "th" for tag, _ in row)
            self.lines.append(Line(" | ".join(cells), "header" if header else "row",
                                   table=t.index, cells=cells, struck=struck))
        if t.implicit:
            self.tables.pop()

    def _in_cell(self) -> bool:
        return bool(self.tables) and self.tables[-1].cell_tag is not None

    # -- parser ------------------------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        if tag != "wbr":
            self.after_tag = True
        outer_body = self.stack[-1][1] if self.stack else False
        outer_title = self.stack[-1][2] if self.stack else False
        outer_no_heading = self.stack[-1][3] if self.stack else False
        attr_hidden = _attr_hidden(attrs)
        if tag == "title" and not self.title_done and self.title is None \
                and not outer_title and not attr_hidden:  # G6: document title in visible structure
            self.title = []
        hidden = tag in SKIP_TAGS or attr_hidden
        title_hidden = tag in _TITLE_SKIP or attr_hidden
        no_heading = outer_no_heading or _is_non_heading_container(tag, attrs)
        if tag == "table":
            self._flush()
            if self.heading is not None:
                self.heading_flushed = True
            self.tables.append(_Table(self.table_count))
            self.table_count += 1
        elif tag == "tr":
            if self.tables and self.tables[-1].row is not None:
                self._end_row()
            if not self.tables:
                self._flush()
                self.tables.append(_Table(None, implicit=True))
            self._flush()
            t = self.tables[-1]
            t.row, t.row_in_head, t.row_struck = [], t.in_head > 0, False
        elif tag in ("td", "th"):
            if self.tables and self.tables[-1].row is not None:
                self._end_cell()
                self.tables[-1].cell_tag = tag
        elif tag == "thead" and self.tables:
            self.tables[-1].in_head += 1
        elif tag == "caption" and not self._in_cell():
            self._flush()
        elif tag in BLOCK_TAGS and not self._in_cell():
            self._flush()
            if tag in _HEADINGS and not no_heading:
                self.heading = _HEADINGS[tag]
                self.heading_flushed = False
            elif self.heading is not None:
                self.heading_flushed = True
        elif tag in BLOCK_TAGS and self._in_cell():
            self._cell_text(" ")
        if tag in VOID_TAGS:
            return
        self.stack.append((tag, outer_body or hidden, outer_title or title_hidden, no_heading))
        self.open[tag] = self.open.get(tag, 0) + 1

    def handle_endtag(self, tag):
        if tag != "wbr":
            self.after_tag = True
        if tag == "title" and self.title is not None:
            self.title_text = _squash("".join(self.title))
            self.title, self.title_done = None, True
        if tag == "table" and self.tables:
            while self.tables and self.tables[-1].implicit:
                self._end_row()  # a bare row left open inside this table
            if self.tables:
                self._end_row()
                self.tables.pop()
        elif tag == "tr" and self.tables and self.tables[-1].row is not None:
            self._end_row()
        elif tag in ("td", "th") and self.tables and self.tables[-1].row is not None:
            self._end_cell()
        elif tag == "thead" and self.tables:
            self.tables[-1].in_head = max(0, self.tables[-1].in_head - 1)
        elif tag == "caption" and not self._in_cell():
            self._flush()
        elif tag in BLOCK_TAGS and not self._in_cell():
            self._flush()
            if tag in _HEADINGS:
                self.heading = None
                self.heading_flushed = False
            elif self.heading is not None:
                self.heading_flushed = True
        elif tag in BLOCK_TAGS:
            self._cell_text(" ")
        if not self.open.get(tag):
            return  # no open element of this name: nothing to close
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for name, _, _, _ in self.stack[i:]:
                    self.open[name] -= 1
                del self.stack[i:]
                return

    def _cell_text(self, data: str) -> None:
        self.tables[-1].cell.append(data)

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)
            return
        if self.stack and self.stack[-1][1]:
            return
        in_cell = self._in_cell()
        parts = self.tables[-1].cell if in_cell else self.buf
        if self.after_tag and data:
            prev = next((part for part in reversed(parts) if part), "")
            if prev and (
                (prev[-1].isdigit() and data[0].isdigit())  # G1: digit after digit across a tag
                or (prev[-1].isalnum() and data[0].isupper() and data[1:2].isalnum())
            ):
                parts.append(" ")
        self.after_tag = False
        parts.append(data)
        if data.strip():
            if self._in_struck():
                if in_cell:
                    self.tables[-1].row_struck = True
                else:
                    self.buf_struck = True
            if not in_cell and self.stack and self.stack[-1][3]:
                self.buf_sidebar = True

    def finish(self) -> tuple[Line, ...]:
        while self.tables:
            self._end_row()
            if self.tables:
                self.tables.pop()
        self._flush()
        return tuple(self.lines)


_HTML_DOC = re.compile(r"(?i)<!doctype\s+html|<html\b|<head\b|<body\b")
_MD_FRONT = re.compile(r"\A---[ \t]*\r?\n")
_MD_ATX = re.compile(r"(?m)^#{1,6}[ \t]+\S")
_MD_TABLE_SEP = re.compile(
    r"^[ \t]*\|?(?:[ \t]*:?-{2,}:?[ \t]*\|)+[ \t]*:?-{2,}:?[ \t]*\|?[ \t]*$"
)
_MD_TABLE_SEP_MULTI = re.compile(
    r"(?m)^[ \t]*\|?(?:[ \t]*:?-{2,}:?[ \t]*\|)+[ \t]*:?-{2,}:?[ \t]*\|?[ \t]*$"
)
_MD_HEADING_LINE = re.compile(r"^[ \t]*(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MD_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_MD_HR = re.compile(r"^[ \t]*(?:[-*_][ \t]*){3,}$")
_MD_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+(.+)$")
_MD_QUOTE = re.compile(r"^[ \t]*>[ \t]*(.*)$")
_MD_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)\n]+\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)\n]+\)")
_MD_STRIKE = re.compile(r"~~([^~\n]+?)~~")
_MD_CODE = re.compile(r"`([^`\n]+?)`")
_MD_BOLD_STAR = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_BOLD_UNDER = re.compile(r"(?<!\w)__([^_\n]+?)__(?!\w)")
_MD_ITALIC_STAR = re.compile(r"(?<!\*)\*([^*\s][^*\n]*?[^*\s]|[^*\s])\*(?!\*)")
_MD_HTML_INLINE_AND_OTHER_TAGS = frozenset({
    "a", "abbr", "audio", "b", "bdi", "bdo", "big", "button", "canvas", "caption",
    "center", "cite", "code", "colgroup", "data", "datalist", "dfn", "dialog", "em",
    "fieldset", "font", "hgroup", "i", "iframe", "ins", "kbd", "label", "legend",
    "map", "mark", "math", "menu", "meter", "object", "optgroup", "option", "output",
    "param", "picture", "progress", "q", "rp", "rt", "ruby", "samp", "search",
    "select", "slot", "small", "span", "strong", "sub", "sup", "svg", "textarea",
    "time", "tt", "u", "var", "video",
})
#: Exact HTML tag allowlist (R27) so non-HTML prose like ``alpha <word beta`` is never treated as
#: an HTML start tag in Markdown.
_MD_HTML_TAGS = (
    SKIP_TAGS | BLOCK_TAGS | VOID_TAGS | _STRUCK_TAGS | _MD_HTML_INLINE_AND_OTHER_TAGS
)
_MD_HTML_ANY_TAG = re.compile(r"<(/?)([a-zA-Z][^\s/>]*)")
_MD_HTML_TABLE_OPEN = re.compile(r"(?i)<table\b")
_MD_HTML_TABLE_CLOSE = re.compile(r"(?i)</table\s*>")
_MD_HTML_ATTRS_PART = r"(?:\s(?:[^\"'>]|\"[^\"]*\"|'[^']*')*)?"
_MD_HTML_WRAPPER_OPEN = re.compile(
    rf"[ \t]*<(?P<tag>div|center|header)(?P<attrs>{_MD_HTML_ATTRS_PART})>",
    re.I,
)
_MD_HTML_HEADING_TAG = re.compile(
    rf"[ \t]*<h(?P<level>[1-6])(?P<attrs>{_MD_HTML_ATTRS_PART})>",
    re.I,
)
_MD_HTML_WRAPPER_CLOSE_ONE = re.compile(r"[ \t]*</(?P<tag>div|center|header)\s*>", re.I)
#: Cap YAML front matter size parsed for ``title:`` so pathological input stays bounded.
_MAX_YAML_FRONT_CHARS = 16384
_MD_HTML_TOKEN_START = re.compile(
    r"<!--|`[^`\n]+`|<(?P<close>/?)(?P<tag>[a-zA-Z][a-zA-Z0-9-]*)(?=[\s/>]|$)"
)
_MD_HTML_TAG_FULL = re.compile(
    r"\A<(?P<close>/?)(?P<tag>[a-zA-Z][a-zA-Z0-9-]*)"
    r"(?P<attrs>(?:\s+(?:[^\"'>]|\"[^\"]*\"|'[^']*')*)?)\s*(?P<self>/?)>\Z",
    re.S,
)
_MD_HTML_ATTR = re.compile(
    r"([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>`]+)))?"
)


def _parse_attrs(raw: str) -> list[tuple[str, str]]:
    attrs: list[tuple[str, str]] = []
    for match in _MD_HTML_ATTR.finditer(raw):
        val = next((g for g in match.groups()[1:] if g is not None), "")
        attrs.append((match.group(1).lower(), val))
    return attrs


def _find_tag_end(line: str, pos: int, quote: str | None) -> tuple[int | None, str | None]:
    """Scan ``line[pos:]`` for an unquoted ``>``, tracking ``"``/``'`` attribute quotes."""
    for idx in range(pos, len(line)):
        ch = line[idx]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ">":
            return idx, None
    return None, quote


def _strip_md_nonvisible(raw_lines: list[str], *, _allow_first_fence: bool = True) -> list[str]:
    """Strip multiline HTML comments (``<!-- ... -->``), raw text elements
    (``<script>``, ``<style>``), and hidden HTML blocks (``SKIP_TAGS`` or
    ``hidden`` / ``aria-hidden="true"`` / ``display:none`` / ``visibility:hidden``)
    across Markdown lines—including start and end tags split across lines—while
    preserving visible inline HTML, non-HTML ``<word`` prose, inline code spans
    and fenced code."""
    out: list[str] = []
    in_fence: str | None = None
    in_comment = False
    raw_tag: str | None = None
    pending_raw_close = False
    pending_tag: list[str] | None = None
    pending_quote: str | None = None
    pending_out_idx: int | None = None
    pending_hidden_ctx = False
    stack: list[tuple[str, bool]] = []

    def _apply_tag(full_tok: str, parts: list[str]) -> None:
        nonlocal raw_tag
        parsed = _MD_HTML_TAG_FULL.match(full_tok)
        is_hidden_ctx = bool(stack and stack[-1][1])
        if parsed is None:
            if not is_hidden_ctx:
                parts.append(full_tok)
            return
        tag = parsed.group("tag").lower()
        is_close = bool(parsed.group("close"))
        is_self = bool(parsed.group("self"))
        if is_close:
            was_hidden = is_hidden_ctx
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tag:
                    del stack[idx:]
                    break
            if not was_hidden and tag not in SKIP_TAGS:
                parts.append(full_tok)
            return
        attrs = _parse_attrs(parsed.group("attrs") or "")
        tag_hidden = is_hidden_ctx or is_hidden(tag, attrs)
        if tag in ("script", "style") and not is_self:
            raw_tag = tag
            return
        if not is_self and tag not in VOID_TAGS:
            stack.append((tag, tag_hidden))
        if not tag_hidden:
            parts.append(full_tok)

    for line_idx, line in enumerate(raw_lines):
        hidden_now = bool(stack and stack[-1][1])
        if not in_comment and raw_tag is None and pending_tag is None:
            fence = _MD_FENCE.match(line) if (line_idx > 0 or _allow_first_fence) else None
            if fence:
                marker = fence.group(1)[0]
                if in_fence is None:
                    in_fence = marker
                elif in_fence == marker:
                    in_fence = None
                out.append("" if hidden_now else line)
                continue
            if in_fence is not None:
                out.append("" if hidden_now else line)
                continue

        parts: list[str] = []
        pos = 0
        length = len(line)
        while pos < length:
            if in_comment:
                end = line.find("-->", pos)
                if end == -1:
                    pos = length
                else:
                    in_comment = False
                    pos = end + 3
                continue
            if raw_tag is not None:
                if pending_raw_close:
                    gt = line.find(">", pos)
                    if gt == -1:
                        pos = length
                    else:
                        pending_raw_close = False
                        raw_tag = None
                        pos = gt + 1
                    continue
                close_m = re.search(rf"(?i)</{re.escape(raw_tag)}(?=[\s>]|$)", line[pos:])
                if close_m is None:
                    pos = length
                else:
                    gt = line.find(">", pos + close_m.end())
                    if gt == -1:
                        pending_raw_close = True
                        pos = length
                    else:
                        raw_tag = None
                        pos = gt + 1
                continue
            if pending_tag is not None:
                gt, pending_quote = _find_tag_end(line, pos, pending_quote)
                if gt is None:
                    pending_tag.append(line[pos:])
                    pos = length
                else:
                    pending_tag.append(line[pos:gt + 1])
                    full_tok = " ".join(pending_tag)
                    pending_tag = None
                    pending_quote = None
                    pending_out_idx = None
                    pending_hidden_ctx = False
                    pos = gt + 1
                    _apply_tag(full_tok, parts)
                continue

            match = _MD_HTML_TOKEN_START.search(line, pos)
            is_hidden_ctx = bool(stack and stack[-1][1])
            if match is None:
                if not is_hidden_ctx:
                    parts.append(line[pos:])
                break
            if not is_hidden_ctx and match.start() > pos:
                parts.append(line[pos:match.start()])
            tok = match.group(0)

            if tok == "<!--":
                in_comment = True
                pos = match.end()
                continue
            if tok.startswith("`"):
                if not is_hidden_ctx:
                    parts.append(tok)
                pos = match.end()
                continue

            if match.group("tag").lower() not in _MD_HTML_TAGS:
                if not is_hidden_ctx:
                    parts.append(tok)
                pos = match.end()
                continue

            gt, quote_state = _find_tag_end(line, match.end(), None)
            if gt is not None:
                full_tok = line[match.start():gt + 1]
                pos = gt + 1
                _apply_tag(full_tok, parts)
            else:
                pending_tag = [line[match.start():]]
                pending_quote = quote_state
                pending_out_idx = len(out)
                pending_hidden_ctx = is_hidden_ctx
                pos = length

        out.append("".join(parts))

    if pending_tag is not None and pending_out_idx is not None:
        head = _MD_HTML_TOKEN_START.match(pending_tag[0])
        is_close = bool(head and head.group("close"))
        tag = head.group("tag").lower() if head and head.group("tag") else ""
        joined = " ".join(pending_tag)
        attrs_raw = joined[head.end():] if head else ""
        if pending_quote is not None:
            attrs_raw += pending_quote
        drop_pending = pending_hidden_ctx or (
            not is_close and is_hidden(tag, _parse_attrs(attrs_raw))
        )
        if not drop_pending and head is not None:
            first_tok = pending_tag[0][:head.end()]
            rest_of_line = pending_tag[0][head.end():]
            rest = _strip_md_nonvisible(
                [rest_of_line, *raw_lines[pending_out_idx + 1:]],
                _allow_first_fence=False,
            )
            out[pending_out_idx] += first_tok + rest[0]
            if pending_out_idx + 1 < len(raw_lines):
                out[pending_out_idx + 1:] = rest[1:]

    return out


def _is_markdown(text: str) -> bool:
    """True for raw Markdown documents (e.g. HF model card READMEs and lab ``.md`` docs) that
    lack HTML document structure and carry YAML front matter, ATX headings or GFM pipe tables."""
    if _HTML_DOC.search(text):
        return False
    return bool(_MD_FRONT.search(text) or _MD_ATX.search(text) or _MD_TABLE_SEP_MULTI.search(text))


def _md_inline(raw: str) -> tuple[str, bool, bool]:
    """Clean one Markdown line or table cell to plain visible text, keeping inline HTML semantics
    (G1 digit separation, hidden tags, struck tags, nav/aside containers) via ``_Lines`` while
    keeping inline code spans literal."""
    struck = False
    sidebar = False
    text = raw
    if "~~" in text:
        def _strike(match: re.Match[str]) -> str:
            nonlocal struck
            if match.group(1).strip():
                struck = True
            return match.group(1)
        text = _MD_STRIKE.sub(_strike, text)
    if "<" in text and ">" in text:
        # Protect inline code spans so literal tags like `<script>` stay visible text.
        code_spans: list[str] = []
        if "`" in text:
            def _save_code(match: re.Match[str]) -> str:
                code_spans.append(match.group(1))
                return f"\x00CODE{len(code_spans) - 1}\x00"
            text = _MD_CODE.sub(_save_code, text)
        if "<" in text and ">" in text:
            def _escape_non_html(match: re.Match[str]) -> str:
                if match.group(2).lower() in _MD_HTML_TAGS:
                    return match.group(0)
                return f"&lt;{match.group(1)}{match.group(2)}"
            parser = _Lines()
            parser.feed(_MD_HTML_ANY_TAG.sub(_escape_non_html, text))
            parser.close()
            parsed = parser.finish()
            if any(line.struck for line in parsed):
                struck = True
            if any(line.sidebar for line in parsed):
                sidebar = True
            text = " ".join(line.text for line in parsed)
        for idx, code in enumerate(code_spans):
            text = text.replace(f"\x00CODE{idx}\x00", code)
    text = _MD_IMAGE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_CODE.sub(r"\1", text)
    text = _MD_BOLD_STAR.sub(r"\1", text)
    text = _MD_BOLD_UNDER.sub(r"\1", text)
    text = _MD_ITALIC_STAR.sub(r"\1", text)
    text = text.replace(r"\|", "|").replace(r"\*", "*").replace(r"\_", "_")
    return _squash(text), struck, sidebar


def _split_md_row(raw: str) -> list[str]:
    stripped = raw.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    return _MD_UNESCAPED_PIPE.split(stripped)


def _extract_yaml_title(front_lines: list[str]) -> str:
    """Extract a top-level single-line scalar ``title:`` string from YAML front matter, or ``""``.

    Uses PyYAML's ``SafeLoader`` with aliases disabled so wrapped plain scalars (e.g.
    ``title: Widget 7B\\n  Pro``) keep all continuation lines, while block scalars containing
    newlines, non-string scalars, invalid YAML and alias bombs fail closed to ``""``.
    """
    front_text = "\n".join(front_lines) + "\n"
    if not front_text.strip() or len(front_text) > _MAX_YAML_FRONT_CHARS:
        return ""
    import yaml

    class _NoAliasSafeLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise yaml.YAMLError("aliases disallowed")
            return super().compose_node(parent, index)

    try:
        data = yaml.load(front_text, Loader=_NoAliasSafeLoader)
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    val = data.get("title")
    if type(val) is not str or "\n" in val or "\r" in val:
        return ""
    return _squash(val)


def _match_md_html_heading_open(
    text: str,
) -> tuple[int, int, list[tuple[str, bool]], bool] | None:
    """If ``text`` starts with optional wrapper tags (``<div>``/``<center>``/``<header>``)
    followed by ``<h1>``-``<h6>``, return ``(level, inner_start, wrappers, head_sidebar)``."""
    pos = 0
    wrappers: list[tuple[str, bool]] = []
    while True:
        wrap_m = _MD_HTML_WRAPPER_OPEN.match(text, pos)
        if wrap_m is None:
            break
        wtag = wrap_m.group("tag").lower()
        wsidebar = _is_non_heading_container(wtag, _parse_attrs(wrap_m.group("attrs") or ""))
        wrappers.append((wtag, wsidebar))
        pos = wrap_m.end()
    head_m = _MD_HTML_HEADING_TAG.match(text, pos)
    if head_m is None:
        return None
    lvl = int(head_m.group("level"))
    head_sidebar = _is_non_heading_container(f"h{lvl}", _parse_attrs(head_m.group("attrs") or ""))
    return lvl, head_m.end(), wrappers, head_sidebar


def _update_md_sidebar_stack(line: str, stack: list[tuple[str, bool]]) -> None:
    """Track open HTML container tags across Markdown lines so headings inside ``<nav>``,
    ``<aside>``, or ``role="navigation"|"complementary"`` containers stay plain text."""
    pos = 0
    length = len(line)
    while pos < length:
        match = _MD_HTML_TOKEN_START.search(line, pos)
        if match is None:
            break
        tok = match.group(0)
        if tok == "<!--":
            end = line.find("-->", match.end())
            if end == -1:
                break
            pos = end + 3
            continue
        if tok.startswith("`"):
            pos = match.end()
            continue
        tag = match.group("tag").lower()
        if tag not in _MD_HTML_TAGS:
            pos = match.end()
            continue
        gt, _ = _find_tag_end(line, match.end(), None)
        if gt is None:
            break
        full_tok = line[match.start():gt + 1]
        pos = gt + 1
        parsed = _MD_HTML_TAG_FULL.match(full_tok)
        if parsed is None:
            continue
        is_close = bool(parsed.group("close"))
        is_self = bool(parsed.group("self"))
        if is_close:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tag:
                    del stack[idx:]
                    break
            continue
        if not is_self and tag not in VOID_TAGS:
            outer = stack[-1][1] if stack else False
            attrs = _parse_attrs(parsed.group("attrs") or "")
            stack.append((tag, outer or _is_non_heading_container(tag, attrs)))


def _extract_md_html_headings(
    raw_lines: list[str], start: int, *, in_sidebar: bool = False
) -> tuple[list[Line], int] | None:
    """Parse one or more standalone block HTML ``<h1>``-``<h6>`` headings starting at
    ``raw_lines[start]`` (single-line or closed within a short multiline span). Returns
    ``(emitted_lines, next_index)``, or ``None`` if no matching closing tag is found."""
    raw = raw_lines[start]
    first_open = _match_md_html_heading_open(raw)
    if first_open is None:
        return None
    first_level, first_inner_start, _, _ = first_open
    first_close_re = re.compile(rf"</h{first_level}\s*>", re.I)
    if first_close_re.search(raw, first_inner_start):
        end_idx = start
        combined = raw
    else:
        end_idx = -1
        limit = min(len(raw_lines), start + 12)
        for j in range(start + 1, limit):
            cand = raw_lines[j]
            if not cand.strip() or _MD_FENCE.match(cand) or _MD_HEADING_LINE.match(cand) \
                    or _MD_HTML_TABLE_OPEN.search(cand):
                break
            if first_close_re.search(cand):
                end_idx = j
                break
        if end_idx == -1:
            return None
        combined = " ".join(raw_lines[start:end_idx + 1])

    emitted: list[Line] = []
    open_wrappers: list[tuple[str, bool]] = []
    open_sidebar_wrappers = 0
    remaining = combined
    while remaining:
        open_hit = _match_md_html_heading_open(remaining)
        if open_hit is None:
            break
        lvl, inner_start, new_wrappers, head_sidebar = open_hit
        for wtag, wsidebar in new_wrappers:
            open_wrappers.append((wtag, wsidebar))
            if wsidebar:
                open_sidebar_wrappers += 1
        close_m = re.search(rf"</h{lvl}\s*>", remaining[inner_start:], re.I)
        if close_m is None:
            break
        inner = remaining[inner_start:inner_start + close_m.start()]
        cleaned, struck, inner_sidebar = _md_inline(inner)
        if cleaned:
            if in_sidebar or head_sidebar or open_sidebar_wrappers > 0 or inner_sidebar:
                emitted.append(Line(cleaned, "text", struck=struck, sidebar=True))
            else:
                emitted.append(Line(cleaned, "heading", level=lvl, struck=struck))
        remaining = remaining[inner_start + close_m.end():]
        while True:
            wrap_close = _MD_HTML_WRAPPER_CLOSE_ONE.match(remaining)
            if wrap_close is None:
                break
            close_tag = wrap_close.group("tag").lower()
            for idx in range(len(open_wrappers) - 1, -1, -1):
                if open_wrappers[idx][0] == close_tag:
                    open_sidebar_wrappers -= sum(1 for _, flag in open_wrappers[idx:] if flag)
                    del open_wrappers[idx:]
                    break
            remaining = remaining[wrap_close.end():]
    if remaining.strip():
        cleaned, struck, rem_sidebar = _md_inline(remaining)
        if cleaned:
            emitted.append(Line(cleaned, "text", struck=struck,
                                sidebar=in_sidebar or open_sidebar_wrappers > 0 or rem_sidebar))
    return emitted, end_idx + 1


def _parse_markdown(text: str) -> PageLines:
    """Parse a raw Markdown document into ``PageLines`` with ATX and block HTML headings, GFM pipe
    tables, embedded HTML tables and newline-delimited text lines. YAML front matter is excluded
    from visible body lines while a scalar ``title:`` populates ``PageLines.title``; HTML comments
    and multiline non-visible HTML blocks are excluded."""
    raw_lines = text.splitlines()
    start = 0
    title = ""
    # Optional YAML front matter at top of file: metadata only, never visible body lines.
    if len(raw_lines) >= 2 and raw_lines[0].strip() == "---":
        close = next((j for j in range(1, len(raw_lines)) if raw_lines[j].strip() == "---"), None)
        if close is not None:
            title = _extract_yaml_title(raw_lines[1:close])
            start = close + 1

    raw_lines = _strip_md_nonvisible(raw_lines[start:])
    lines: list[Line] = []
    sidebar_stack: list[tuple[str, bool]] = []
    table_count = 0
    i = 0
    n = len(raw_lines)

    in_fence: str | None = None
    while i < n:
        raw = raw_lines[i]
        fence = _MD_FENCE.match(raw)
        if fence:
            marker = fence.group(1)[0]
            if in_fence is None:
                in_fence = marker
            elif in_fence == marker:
                in_fence = None
            i += 1
            continue
        if in_fence is not None:
            cleaned = _squash(raw)
            if cleaned:
                lines.append(Line(cleaned, "text"))
            i += 1
            continue

        in_sidebar = bool(sidebar_stack and sidebar_stack[-1][1])

        # Embedded HTML <table>...</table> block.
        if _MD_HTML_TABLE_OPEN.search(raw):
            buf = [raw]
            j = i + 1
            while j < n and not _MD_HTML_TABLE_CLOSE.search(buf[-1]):
                buf.append(raw_lines[j])
                j += 1
            parser = _Lines()
            if in_sidebar:
                parser.stack.append(("aside", False, False, True))
            parser.table_count = table_count
            parser.feed("\n".join(buf))
            parser.close()
            lines.extend(parser.finish())
            table_count = parser.table_count
            for k in range(i, j):
                _update_md_sidebar_stack(raw_lines[k], sidebar_stack)
            i = j
            continue

        # GFM pipe table: header row followed by separator row.
        if i + 1 < n and _MD_UNESCAPED_PIPE.search(raw) and _MD_TABLE_SEP.match(raw_lines[i + 1]):
            tid = table_count
            table_count += 1
            hdr_parts = [_md_inline(c) for c in _split_md_row(raw)]
            hdr_cells = tuple(c for c, _, _ in hdr_parts)
            hdr_struck = any(s for _, s, _ in hdr_parts)
            if any(hdr_cells):
                lines.append(Line(" | ".join(hdr_cells), "header", table=tid, cells=hdr_cells,
                                  struck=hdr_struck))
            _update_md_sidebar_stack(raw, sidebar_stack)
            i += 2
            while i < n:
                row_raw = raw_lines[i]
                if not row_raw.strip() or _MD_FENCE.match(row_raw) \
                        or _MD_HEADING_LINE.match(row_raw) \
                        or _match_md_html_heading_open(row_raw) is not None \
                        or not _MD_UNESCAPED_PIPE.search(row_raw):
                    break
                if _MD_TABLE_SEP.match(row_raw):
                    i += 1
                    continue
                row_parts = [_md_inline(c) for c in _split_md_row(row_raw)]
                row_cells = tuple(c for c, _, _ in row_parts)
                row_struck = any(s for _, s, _ in row_parts)
                if any(row_cells):
                    lines.append(Line(" | ".join(row_cells), "row", table=tid, cells=row_cells,
                                      struck=row_struck))
                _update_md_sidebar_stack(row_raw, sidebar_stack)
                i += 1
            continue

        # ATX heading.
        heading = _MD_HEADING_LINE.match(raw)
        if heading:
            cleaned, struck, line_sidebar = _md_inline(heading.group(2))
            if cleaned:
                if in_sidebar or line_sidebar:
                    lines.append(Line(cleaned, "text", struck=struck, sidebar=True))
                else:
                    lines.append(Line(cleaned, "heading", level=len(heading.group(1)),
                                      struck=struck))
            _update_md_sidebar_stack(raw, sidebar_stack)
            i += 1
            continue

        # Block HTML <h1>-<h6> heading inside Markdown.
        if _match_md_html_heading_open(raw) is not None:
            html_heading = _extract_md_html_headings(raw_lines, i, in_sidebar=in_sidebar)
            if html_heading is not None:
                emitted, next_i = html_heading
                lines.extend(emitted)
                for k in range(i, next_i):
                    _update_md_sidebar_stack(raw_lines[k], sidebar_stack)
                i = next_i
                continue

        if not raw.strip() or _MD_HR.match(raw):
            i += 1
            continue

        body = raw
        quote_m = _MD_QUOTE.match(body)
        if quote_m:
            body = quote_m.group(1)
        bullet_m = _MD_BULLET.match(body)
        if bullet_m:
            body = bullet_m.group(1)
        cleaned, struck, line_sidebar = _md_inline(body)
        if cleaned:
            lines.append(Line(cleaned, "text", struck=struck,
                              sidebar=in_sidebar or line_sidebar))
        _update_md_sidebar_stack(raw, sidebar_stack)
        i += 1

    out = tuple(lines)
    cut = len(_text(title, out)) > MAX_PAGE_CHARS
    return PageLines(title, out, cut)


def _text(title: str, lines: tuple[Line, ...]) -> str:
    return "\n".join([f"Title: {title}", *(line.text for line in lines)])


def page_lines(page_bytes: bytes) -> PageLines:
    """The page's shown text as lines, the title apart; never raises on malformed markup."""
    text = page_bytes.decode("utf-8", "replace")
    if _is_markdown(text):
        return _parse_markdown(text)
    parser = _Lines()
    parser.feed(text)
    parser.close()
    lines = parser.finish()
    cut = len(_text(parser.title_text, lines)) > MAX_PAGE_CHARS
    return PageLines(parser.title_text, lines, cut)


def render(page: PageLines) -> str:
    """``Title: <title>``, then one line per ``Line``; cut at ``MAX_PAGE_CHARS``."""
    return _text(page.title, page.lines)[:MAX_PAGE_CHARS]
