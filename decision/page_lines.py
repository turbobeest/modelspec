"""MODEL-646: a fetched HTML page as lines (headings, table rows with their cells, plain text).

Standard library only: this file may be copied into a Worker. The title is kept apart from the
lines. ``render`` is the text a reader is shown and the text a quote is checked against.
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
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                       "meta", "source", "track", "wbr"})
#: Tags that start a new line of text; text inside any other tag runs on (``user<em>name``),
#: but a digit after a tag stands apart from a digit before it (G1: ``128000<sup>1</sup>``).
BLOCK_TAGS = frozenset({"address", "article", "aside", "blockquote", "br", "dd", "details", "div",
                        "dl", "dt", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
                        "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
                        "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead",
                        "tr", "ul", "body", "html"})
_HEADINGS = {f"h{n}": n for n in range(1, 7)}


def is_hidden(tag: str, attrs) -> bool:
    """Whether this element's own markup hides it from a reader."""
    found = {k.lower(): (v or "") for k, v in attrs}
    style = re.sub(r"\s+", "", found.get("style", "").lower())
    return tag in SKIP_TAGS or "hidden" in found \
        or found.get("aria-hidden", "").lower() == "true" \
        or "display:none" in style or "visibility:hidden" in style


@dataclass(frozen=True)
class Line:
    text: str  # header and data rows: cells joined by " | "
    kind: str  # "heading" | "header" | "row" | "text"
    level: int | None = None  # heading level 1 to 6
    table: int | None = None  # index of the table on the page
    cells: tuple[str, ...] = ()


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
    cell_tag: str | None = None
    cell: list[str] = field(default_factory=list)


class _Lines(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []  # (tag, hidden from a reader)
        self.lines: list[Line] = []
        self.buf: list[str] = []
        self.heading: int | None = None
        self.tables: list[_Table] = []
        self.table_count = 0
        self.title: list[str] | None = None
        self.title_done = False
        self.title_text = ""
        self.after_tag = False  # a tag stands between the text so far and the text to come
        self.open: dict[str, int] = {}  # by tag: how many elements on the stack

    # -- output ------------------------------------------------------------------------
    def _flush(self) -> None:
        text = _squash("".join(self.buf))
        self.buf = []
        if text:
            if self.heading is not None:
                self.lines.append(Line(text, "heading", level=self.heading))
            else:
                self.lines.append(Line(text, "text"))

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
        row, t.row = t.row, None
        if row and any(text for _, text in row):
            self._flush()  # loose text before this row comes first
            cells = tuple(text for _, text in row)
            header = t.row_in_head or all(tag == "th" for tag, _ in row)
            self.lines.append(Line(" | ".join(cells), "header" if header else "row",
                                   table=t.index, cells=cells))
        if t.implicit:
            self.tables.pop()

    def _in_cell(self) -> bool:
        return bool(self.tables) and self.tables[-1].cell_tag is not None

    # -- parser ------------------------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        self.after_tag = True
        if tag == "title" and not self.title_done and self.title is None \
                and not self.open.get("svg"):  # G6: a drawing's title is not the page's
            self.title = []
        hidden = is_hidden(tag, attrs)
        if tag == "table":
            self._flush()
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
            t.row, t.row_in_head = [], t.in_head > 0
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
            if tag in _HEADINGS and self.heading is None:
                self.heading = _HEADINGS[tag]
        elif tag in BLOCK_TAGS and self._in_cell():
            self._cell_text(" ")
        if tag in VOID_TAGS:
            return
        outer = self.stack[-1][1] if self.stack else False
        self.stack.append((tag, outer or hidden))
        self.open[tag] = self.open.get(tag, 0) + 1

    def handle_endtag(self, tag):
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
        elif tag in BLOCK_TAGS:
            self._cell_text(" ")
        if not self.open.get(tag):
            return  # no open element of this name: nothing to close
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for name, _ in self.stack[i:]:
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
        parts = self.tables[-1].cell if self._in_cell() else self.buf
        if self.after_tag and data[:1].isdigit() \
                and next((part for part in reversed(parts) if part), "")[-1:].isdigit():
            parts.append(" ")  # G1: a digit after a tag is no digit of the number before it
        self.after_tag = False
        parts.append(data)

    def finish(self) -> tuple[Line, ...]:
        while self.tables:
            self._end_row()
            if self.tables:
                self.tables.pop()
        self._flush()
        return tuple(self.lines)


def _text(title: str, lines: tuple[Line, ...]) -> str:
    return "\n".join([f"Title: {title}", *(line.text for line in lines)])


def page_lines(page_bytes: bytes) -> PageLines:
    """The page's shown text as lines, the title apart; never raises on malformed markup."""
    parser = _Lines()
    parser.feed(page_bytes.decode("utf-8", "replace"))
    parser.close()
    lines = parser.finish()
    cut = len(_text(parser.title_text, lines)) > MAX_PAGE_CHARS
    return PageLines(parser.title_text, lines, cut)


def render(page: PageLines) -> str:
    """``Title: <title>``, then one line per ``Line``; cut at ``MAX_PAGE_CHARS``."""
    return _text(page.title, page.lines)[:MAX_PAGE_CHARS]
