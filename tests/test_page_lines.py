"""MODEL-646: a fetched page as lines (headings, table rows with cells, plain text)."""

import time

from decision import cited_reader
from decision import page_lines as pl
from decision.page_lines import Line, fold, page_lines, render
from scripts import fresh_cited_read


def _page(body: str, head: str = "<title>Acme Widget</title>") -> bytes:
    return f"<html><head>{head}</head><body>{body}</body></html>".encode()


def test_max_page_chars_equals_the_cited_reader_cut() -> None:
    assert pl.MAX_PAGE_CHARS == cited_reader.MAX_PAGE_CHARS == 90000


def test_headings_keep_their_level() -> None:
    got = page_lines(_page("<h1>Widget 7B</h1><p>Intro text.</p><h3>Limits</h3>"))
    assert got.lines == (
        Line("Widget 7B", "heading", level=1),
        Line("Intro text.", "text"),
        Line("Limits", "heading", level=3),
    )


def test_thead_table_keeps_cells_in_order() -> None:
    got = page_lines(_page(
        "<table><thead><tr><td>Plan</td><td>Price</td></tr></thead>"
        "<tbody><tr><td>Basic</td><td>$1</td></tr><tr><td>Pro</td><td>$2</td></tr></tbody></table>"))
    assert got.lines == (
        Line("Plan | Price", "header", table=0, cells=("Plan", "Price")),
        Line("Basic | $1", "row", table=0, cells=("Basic", "$1")),
        Line("Pro | $2", "row", table=0, cells=("Pro", "$2")),
    )


def test_all_th_first_row_is_a_header_and_tables_are_numbered() -> None:
    got = page_lines(_page(
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
        "<table><tr><th>C</th></tr><tr><td>3</td></tr></table>"))
    assert [(x.kind, x.table) for x in got.lines] == [
        ("header", 0), ("row", 0), ("header", 1), ("row", 1)]


def test_th_in_a_data_row_is_a_cell_of_a_row() -> None:
    got = page_lines(_page("<table><tr><th>Context</th><td>128k</td></tr></table>"))
    assert got.lines == (Line("Context | 128k", "row", table=0, cells=("Context", "128k")),)


def test_tr_outside_a_table_is_a_row_without_a_table() -> None:
    got = page_lines(_page("<tr><td>x</td><td>y</td></tr><p>after</p>"))
    assert got.lines == (Line("x | y", "row", table=None, cells=("x", "y")),
                         Line("after", "text"))


def test_nested_table_gets_its_own_index_and_the_outer_row_survives() -> None:
    got = page_lines(_page(
        "<table><tr><td>outer</td><td><table><tr><td>in1</td><td>in2</td></tr></table>tail</td>"
        "</tr></table>"))
    assert got.lines == (
        Line("in1 | in2", "row", table=1, cells=("in1", "in2")),
        Line("outer | tail", "row", table=0, cells=("outer", "tail")),
    )


def test_hidden_and_script_text_is_absent() -> None:
    got = page_lines(_page(
        "<p>shown</p><script>var secret = 1;</script><style>.x{}</style>"
        "<div hidden>h1</div><div aria-hidden='true'>h2</div>"
        "<div style='display: none'>h3</div><span style='visibility:hidden'>h4</span>"
        "<noscript>h5</noscript><template>h6</template>"))
    assert [x.text for x in got.lines] == ["shown"]


def test_inline_tags_stay_in_their_line() -> None:
    got = page_lines(_page("<p>The user<em>name</em> is <b>required</b>.</p><p>Next</p>"))
    assert [x.text for x in got.lines] == ["The username is required.", "Next"]


def test_whitespace_folds_and_empty_lines_drop() -> None:
    got = page_lines(_page("<p>  a \n\t b </p><p>   </p><div></div><br><p>c</p>"))
    assert [x.text for x in got.lines] == ["a b", "c"]


def test_title_is_kept_apart() -> None:
    got = page_lines(_page("<p>body</p>", head="<title> Acme  Widget\n 7B </title>"))
    assert got.title == "Acme Widget 7B"
    assert [x.text for x in got.lines] == ["body"]
    assert render(got) == "Title: Acme Widget 7B\nbody"


def test_missing_title_is_empty() -> None:
    got = page_lines(b"<p>only</p>")
    assert got.title == "" and render(got) == "Title: \nonly"


def test_a_page_over_the_cut_is_truncated_and_render_is_cut() -> None:
    big = "".join(f"<p>{'word ' * 20}{i}</p>" for i in range(1500))
    got = page_lines(_page(big))
    assert got.truncated is True
    assert len(render(got)) == pl.MAX_PAGE_CHARS
    small = page_lines(_page("<p>short</p>"))
    assert small.truncated is False


def test_bytes_that_are_not_utf8_do_not_raise() -> None:
    got = page_lines(b"<p>caf\xe9 ok</p>")
    assert got.lines[0].kind == "text" and "ok" in got.lines[0].text


def test_unclosed_cells_and_rows_do_not_raise() -> None:
    got = page_lines(_page("<table><tr><td>a<td>b<tr><td>c<td>d</table>"))
    assert [x.cells for x in got.lines] == [("a", "b"), ("c", "d")]


def test_fold_is_the_one_copy_the_script_uses() -> None:
    assert fresh_cited_read.fold is fold
    assert fold("  Don’t —  STOP now ") == "don't - stop now"


def test_a_caption_comes_before_the_first_row() -> None:
    got = page_lines(_page("<table><caption>Cap</caption><tr><td>a</td></tr></table>"))
    assert got.lines == (Line("Cap", "text"), Line("a", "row", table=0, cells=("a",)))


def test_text_between_rows_keeps_its_place() -> None:
    got = page_lines(_page(
        "<table><tr><td>a</td></tr>mid<tr><td>b</td></tr>tail</table><p>after</p>"))
    assert [x.text for x in got.lines] == ["a", "mid", "b", "tail", "after"]


def test_a_digit_after_a_tag_does_not_join_a_digit_before_it() -> None:
    # G1: a mark set after a number is its own number, in a line and in a cell
    for body, text in [
            ("<p>Context window: 128000<sup>1</sup></p>", "Context window: 128000 1"),
            ("<p>Max output tokens: 8192<a href='#fn1'>2</a></p>", "Max output tokens: 8192 2"),
            ("<p>Released March 1<sup>2</sup>, 2026</p>", "Released March 1 2, 2026"),
            ("<p>Context window: 128000<span hidden>x</span>1</p>", "Context window: 128000 1"),
            ("<p>Context window: 128000<sup></sup>1</p>", "Context window: 128000 1")]:
        assert [x.text for x in page_lines(_page(body)).lines] == [text], body
    row = page_lines(_page("<table><tr><td>Max output tokens</td><td>4096<sup>1</sup></td></tr>"
                           "</table>"))
    assert row.lines[0].cells == ("Max output tokens", "4096 1")
    # text that begins with anything else, and a digit after anything else, run on
    for body, text in [("<p><b>128,000</b> tokens</p>", "128,000 tokens"),
                       ("<p>March 1<sup>st</sup>, 2026</p>", "March 1st, 2026"),
                       ("<p>Context window: 128<b>K</b></p>", "Context window: 128K"),
                       ("<p>Context window: <b>128</b>,000</p>", "Context window: 128,000"),
                       ("<p>Released 2026-03-<b>05</b></p>", "Released 2026-03-05"),
                       ("<p>Widget <b>7</b>B</p>", "Widget 7B"),
                       ("<p>H<sub>2</sub>O</p>", "H2O")]:
        assert [x.text for x in page_lines(_page(body)).lines] == [text], body


def test_an_end_tag_that_closes_nothing_costs_no_walk_through_the_open_elements() -> None:
    # 20,000 open elements, then 20,000 end tags that close none of them
    began = time.monotonic()
    got = page_lines(_page("<div>" * 20000 + "</span>" * 20000 + "<p>Context window: 128K</p>"))
    assert time.monotonic() - began < 3
    assert got.lines == (Line("Context window: 128K", "text"),)
    # 20,000 open elements, each with a tag that opens and closes at once
    began = time.monotonic()
    got = page_lines(_page("<div>x<br/>" * 20000))
    assert time.monotonic() - began < 3
    assert got.lines == (Line("x", "text"),) * 20000


def test_an_end_tag_closes_the_nearest_open_element_of_its_name() -> None:
    # what is hidden ends with the element that hides it, however the tags are nested
    for body, lines in [
            ("<div hidden><p>one</div><p>two</p>", ["two"]),
            ("<div hidden><span>one</div>two</span><p>three</p>", ["two", "three"]),
            ("<div><span hidden>one</span></span>two</div>", ["two"]),
            ("<p hidden>one<p>two</p></p></p>three", ["three"]),
            ("<div hidden><div><div>one</div>two</div>three</div>four", ["four"]),
            ("<span hidden>one<b>two</span>three</b>four", ["threefour"]),
            ("<script>one</style>two</script>three", ["three"]),
            ("</div></p><p>one</p></section>", ["one"])]:
        assert [x.text for x in page_lines(_page(body)).lines] == lines, body


def test_the_title_is_never_taken_from_inside_a_drawing() -> None:
    # G6: a drawing's <title> names the drawing, and a reader does not see it
    for doc in ("<html><body><svg><title>Widget 7B</title></svg><p>x</p></body></html>",
                "<html><body><svg><g><title>Widget 7B</title></g></svg><p>x</p></body></html>",
                "<html><body><SVG><TITLE>Widget 7B</TITLE></SVG><p>x</p></body></html>",
                "<html><body><svg><title>Widget 7B</title><p>x</p></body></html>",
                "<html><head><svg><title>Widget 7B</title></svg></head><body><p>x</p></body>"):
        got = page_lines(doc.encode())
        assert got.title == "" and [line.text for line in got.lines] == ["x"], doc
    # the page's own title is taken wherever it stands outside a drawing: with no head
    # element, in the body, before a drawing and after one
    for doc in ("<title>Acme Widget</title><p>x</p>",
                "<html><body><title>Acme Widget</title><p>x</p></body></html>",
                "<html><head><title>Acme Widget</title></head><body><svg><title>Chart</title>"
                "</svg><p>x</p></body></html>",
                "<svg><title>Chart</title></svg><title>Acme Widget</title><p>x</p>",
                "<html><body><svg></svg><title>Acme Widget</title><p>x</p></body></html>",
                "<html><body><svg/><title>Acme Widget</title><p>x</p></body></html>",
                "<svg><title>Chart</title><g></g></svg><svg><title>Map</title></svg>"
                "<title>Acme Widget</title><title>Second</title><p>x</p>"):
        got = page_lines(doc.encode())
        assert got.title == "Acme Widget" and [line.text for line in got.lines] == ["x"], doc


#: Pages the two readers must read alike: inline and block tags, hidden elements, folding,
#: tables (a header, an empty cell, a break in a cell, a caption, a nested table, text between
#: cells, a row outside a table), digits after a tag, a drawing's title, character references
#: and tags left open or closed twice.
SAME_PAGES = (
    "<p>Context <em>win</em>dow: 128,000 tokens</p>",
    "<h2>Widget&nbsp;7B</h2><p>It’s “fast” — <b>VERY</b>   fast</p>",
    "<ul><li>a</li><li>b<br>c</li></ul><div>d<span>e</span></div><p>one</p>two<p>three</p>",
    "<p hidden>x</p><p aria-hidden='true'>y</p><p style='display: none'>z</p>"
    "<p style='visibility:hidden'>w</p><script>s</script><style>t</style>"
    "<template>u</template><noscript>v</noscript><p>shown</p>",
    "<table><thead><tr><th>Model</th><th>Context window</th></tr></thead><tbody>"
    "<tr><td>Widget 7B</td><td>128,000</td></tr><tr><td></td><td>x<br>y</td></tr></tbody></table>",
    "<table><caption>Limits</caption><tr><td>a</td><td>b</td></tr></table>",
    "<table>Note<caption>Cap</caption><tr><td>a</td></tr></table>",
    "<table><tr><td>Outer<table><tr><td>Inner</td></tr></table></td><td>B</td></tr></table>",
    "<table><tr><td>a</td>x<td>b</td></tr></table><table><tr><td>a<p>b</p>c</td></tr></table>",
    "<tr><td>loose</td><td>row</td></tr><td>a<caption>b</caption></td><p>after</p>",
    "<p>128000<sup>1</sup> and 256<b>000</b></p><table><tr><td>4096<sup>1</sup></td></tr></table>",
    "<svg><title>Gizmo</title></svg><p>body</p><p>x<title>T2</title>y</p>",
    "<p>a &amp; b &lt;c&gt; &#8212; d</p><dl><dt>Context</dt><dd>128K</dd></dl>",
    "<div><p>unclosed <b>bold</div> tail</span><h1>A<em>B</em></h1><h3>C</h3>",
)


def test_the_fresh_read_and_page_lines_read_a_page_alike() -> None:
    # MODEL-655: the text a rule-14 quote is looked for in is the proof check's lines, in
    # their order, a row's cells apart by a space: the same words, the same way folded
    for body in SAME_PAGES:
        raw = _page(body)
        lines = [fold(" ".join(x.cells) if x.cells else x.text)
                 for x in page_lines(raw).lines]
        shown = fold(fresh_cited_read.visible_text(raw))
        assert shown == " ".join(lines), body
        assert all(line in shown for line in lines), body


def test_the_fresh_read_takes_a_quote_where_the_proof_check_does_on_a_long_page() -> None:
    # MODEL-655: the read looks for a quote in the proof check's own lines, cut where the
    # reader's text is cut, so a page longer than the cut is read alike
    from decision import proof

    lines = "".join(f"<p>Line {n}: Context window 128,000 tokens.</p>" for n in range(4000))
    raw = _page(lines + "<table><tr><td>Context window</td><td>128,000</td></tr></table>")
    parsed = page_lines(raw)
    assert parsed.truncated
    taken = fresh_cited_read.quote_lines(raw)
    assert taken == proof.shown_lines(parsed) and taken[-1] == ""
    for body in SAME_PAGES:
        assert fresh_cited_read.quote_lines(_page(body)) == proof.shown_lines(
            page_lines(_page(body))), body


def test_markdown_headings_tables_frontmatter_and_fences() -> None:
    md = (
        b"---\n"
        b"license: apache-2.0\n"
        b"# yaml comment not a heading\n"
        b"---\n\n"
        b"# Widget 7B Model Card\n\n"
        b"## **Specs**\n\n"
        b"- Context Length: 32k\n\n"
        b"| **Model** | **Context Length** | **Links** |\n"
        b"| :---: | :---: | :---: |\n"
        b"| Widget 7B | 128K | [Hub](https://docs.acme.example/w7)"
        b" \\| [Docs](https://docs.acme.example/d) |\n\n"
        b"```python\n"
        b"# code comment not a heading\n"
        b"| not | a | table |\n"
        b"```\n"
    )
    got = page_lines(md)
    assert got.title == ""
    assert Line("Widget 7B Model Card", "heading", level=1) in got.lines
    assert Line("Specs", "heading", level=2) in got.lines
    assert Line("Context Length: 32k", "text") in got.lines
    assert Line("Model | Context Length | Links", "header", table=0,
                cells=("Model", "Context Length", "Links")) in got.lines
    assert Line("Widget 7B | 128K | Hub | Docs", "row", table=0,
                cells=("Widget 7B", "128K", "Hub | Docs")) in got.lines
    # YAML front matter is metadata only and never appears in visible body lines.
    all_text = "\n".join(ln.text for ln in got.lines)
    assert "apache-2.0" not in all_text
    assert "yaml comment" not in all_text
    # Comments inside fenced code blocks are plain text, never headings.
    headings = [ln.text for ln in got.lines if ln.kind == "heading"]
    assert headings == ["Widget 7B Model Card", "Specs"]


def test_markdown_excludes_front_matter_comments_and_multiline_hidden_html() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    md = (
        b"---\n"
        b"title: Fake Frontmatter Title\n"
        b"context_window: 128K\n"
        b"notes: Context window: 128K\n"
        b"---\n\n"
        b"# Widget 7B\n\n"
        b"<!--\nContext window: 128K\n-->\n"
        b"<script>\nconst limit = 'Context window: 128K';\n</script>\n"
        b"<style>\n/* Context window: 128K */\n</style>\n"
        b"<template>\nContext window: 128K\n</template>\n"
        b"<noscript>\nContext window: 128K\n</noscript>\n"
        b"<div hidden>\n| Model | Context window |\n|---|---|\n| Widget 7B | 128K |\n</div>\n"
        b"<div aria-hidden=\"true\">\nContext window: 128K\n</div>\n"
        b"<div style=\"display: none\">\nContext window: 128K\n</div>\n"
        b"<section style=\"visibility: hidden\">\nContext window: 128K\n</section>\n"
        b"Visible line mentioning `<script>` tag and <!-- inline hidden 128K --> ok.\n"
    )
    got = page_lines(md)
    assert got.title == ""
    shown = "\n".join(ln.text for ln in got.lines)
    assert "128K" not in shown
    assert "Fake Frontmatter" not in shown
    assert "Visible line mentioning <script> tag and ok." in shown
    assert [ln.text for ln in got.lines if ln.kind == "heading"] == ["Widget 7B"]

    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=(), lab_source=True, related={},
                  today=date(2026, 12, 14), keeps_copies=True)
    res = check_answer(Answer("Context window: 128K", (), 128000), got, ctx)
    assert res.status == "failed" and res.check == "on_page"


def test_markdown_excludes_multiline_split_html_start_tags() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    md = (
        b"# Widget 7B\n\n"
        b"<script\n"
        b"  type=\"application/ld+json\">\n"
        b"Context window: 128K\n"
        b"</script\n"
        b">\n"
        b"<div\n"
        b"  hidden>\n"
        b"Max output tokens: 64K\n"
        b"</div>\n"
        b"<div\n"
        b"  aria-hidden=\"true\"\n"
        b"  data-gt=\"a>b\">\n"
        b"Context window: 256K\n"
        b"</div>\n"
        b"```html\n"
        b"<script\n"
        b"  type=\"text/plain\">\n"
        b"literal code sample\n"
        b"</script>\n"
        b"```\n"
        b"Visible after split tags.\n"
    )
    got = page_lines(md)
    shown = "\n".join(ln.text for ln in got.lines)
    assert "128K" not in shown
    assert "64K" not in shown
    assert "256K" not in shown
    assert "literal code sample" in shown
    assert "Visible after split tags." in shown

    ctx_cw = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                     others=(), lab_source=True, related={},
                     today=date(2026, 12, 14), keeps_copies=True)
    res_cw = check_answer(Answer("Context window: 128K", (), 128000), got, ctx_cw)
    assert res_cw.status == "failed" and res_cw.check == "on_page"

    ctx_out = Context(facet="model.max_output_tokens", names=("Widget 7B", "widget-7b"),
                      others=(), lab_source=True, related={},
                      today=date(2026, 12, 14), keeps_copies=True)
    res_out = check_answer(Answer("Max output tokens: 64K", (), 64000), got, ctx_out)
    assert res_out.status == "failed" and res_out.check == "on_page"


def test_markdown_excludes_unterminated_raw_and_hidden_tags_without_gt_before_eof() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=(), lab_source=True, related={},
                  today=date(2026, 12, 14), keeps_copies=True)

    for md in (
        b"# Widget 7B\n\n<ScRiPt\nContext window: 128K\n",
        b"# Widget 7B\n\n<DiV\nhidden\nContext window: 128K\n",
        b"# Widget 7B\n\n<div hidden\nContext window: 128K\n",
        b"# Widget 7B\n\n<style\nContext window: 128K\n",
        b"# Widget 7B\n\n<template\nContext window: 128K\n",
        b"# Widget 7B\n\n<noscript\nContext window: 128K\n",
        b"# Widget 7B\n\n<section aria-hidden=\"true\"\nContext window: 128K\n",
        b"# Widget 7B\n\n<section\naria-hidden=\"true\"\nContext window: 128K\n",
    ):
        got = page_lines(md)
        shown = "\n".join(ln.text for ln in got.lines)
        assert "128K" not in shown, md
        res = check_answer(Answer("Context window: 128K", (), 128000), got, ctx)
        assert res.status == "failed" and res.check == "on_page", (md, res)


def test_markdown_preserves_non_html_angle_prose_and_benign_unterminated_tags() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=(), lab_source=True, related={},
                  today=date(2026, 12, 14), keeps_copies=True)

    md_non_html = (
        b"# Widget 7B\n\n"
        b"Math/text: alpha <word beta stays visible\n"
        b"Math/text: alpha <word ... > bar\n"
        b"Context window: 128K\n"
    )
    got_non_html = page_lines(md_non_html)
    texts = [ln.text for ln in got_non_html.lines]
    assert "Math/text: alpha <word beta stays visible" in texts
    assert "Math/text: alpha <word ... > bar" in texts
    assert "Context window: 128K" in texts
    res = check_answer(Answer("Context window: 128K", (), 128000), got_non_html, ctx)
    assert (res.status, res.value) == ("proved", 128000)

    md_benign_tag = (
        b"# Widget 7B\n\n"
        b"Prefix <span text\n\n"
        b"Context window: 128K\n"
    )
    got_benign = page_lines(md_benign_tag)
    benign_texts = [ln.text for ln in got_benign.lines]
    assert "Prefix <span text" in benign_texts
    assert "Context window: 128K" in benign_texts
    res_benign = check_answer(Answer("Context window: 128K", (), 128000), got_benign, ctx)
    assert (res_benign.status, res_benign.value) == ("proved", 128000)


def test_markdown_empty_header_row_becomes_headerless_table_and_inline_html_keeps_g1() -> None:
    md = (
        b"# Widget 7B\n\n"
        b"|   |   |\n"
        b"|---|---|\n"
        b"| **Release date** | December 12, 2024 |\n"
        b"| **Context length** | 128000<sup>1</sup> |\n"
        b"| **Old limit** | ~~64K~~ |\n"
    )
    got = page_lines(md)
    assert not any(ln.kind == "header" for ln in got.lines)
    rows = [ln for ln in got.lines if ln.kind == "row"]
    assert rows[0] == Line("Release date | December 12, 2024", "row", table=0,
                           cells=("Release date", "December 12, 2024"))
    assert rows[1] == Line("Context length | 128000 1", "row", table=0,
                           cells=("Context length", "128000 1"))
    assert rows[2].struck is True and rows[2].cells == ("Old limit", "64K")


def test_markdown_proves_token_count_and_release_date_through_check_answer() -> None:
    from datetime import date

    from decision import proof
    from decision.proof import Answer, Context, check_answer

    md = (
        b"---\n"
        b"license: mit\n"
        b"---\n"
        b"# Widget 7B\n\n"
        b"## Overview\n\n"
        b"- Context Length: 32k\n"
    )
    parsed = page_lines(md)
    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=("Widget 7B Pro",), lab_source=True, related={},
                  today=date(2026, 12, 14), keeps_copies=True)
    res = check_answer(Answer("Context Length: 32k", ("Overview",), 32000), parsed, ctx)
    assert (res.status, res.value) == ("proved", 32000)

    # Raw Markdown table with header and escaped pipe
    md_tbl = (
        b"# Widget 7B\n\n"
        b"| **Model** | **Context Length** | **Download** |\n"
        b"| :--: | :--: | :--: |\n"
        b"| Widget 7B | 128K | [Hub](https://docs.acme.example/a)"
        b" \\| [Mirror](https://docs.acme.example/b) |\n"
    )
    parsed_tbl = page_lines(md_tbl)
    res_tbl = check_answer(
        Answer("128K", ("Model | Context Length | Download",), 128000), parsed_tbl, ctx
    )
    assert (res_tbl.status, res_tbl.value) == ("proved", 128000)

    # Fresh cited read stays aligned with page_lines on Markdown too
    assert fresh_cited_read.quote_lines(md) == proof.shown_lines(parsed)
    lines = [fold(" ".join(x.cells) if x.cells else x.text) for x in parsed.lines]
    assert fold(fresh_cited_read.visible_text(md)) == " ".join(lines)


def test_markdown_yaml_frontmatter_title_extraction_and_edge_cases() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    for front, expected in [
        (b"title: Widget 5.5\n", "Widget 5.5"),
        (b'title: "Widget \\"Pro\\" 5.5"  # doc title\n', 'Widget "Pro" 5.5'),
        (b"title: 'Acme''s Widget 5.5' # comment\n", "Acme's Widget 5.5"),
        (b"title: Widget 5.5 # trailing comment\n", "Widget 5.5"),
        (b"title: C# Guide\n", "C# Guide"),
        (b"title:   Widget   5.5  \n", "Widget 5.5"),
        # Negative cases: missing, indented, empty, non-string scalars, malformed quote
        (b"license: apache-2.0\n", ""),
        (b"meta:\n  title: Nested Title\n", ""),
        (b"title:\n", ""),
        (b'title: ""\n', ""),
        (b"title: ''\n", ""),
        (b"title: null\n", ""),
        (b"title: ~\n", ""),
        (b"title: false\n", ""),
        (b"title: |\n  Multiline\n", ""),
        (b"title: >\n  Folded\n", ""),
        (b"title: [Widget, 5.5]\n", ""),
        (b'title: "unclosed\n', ""),
    ]:
        md = b"---\n" + front + b"---\n\n## Specifications\n\nContext window: 128,000 tokens\n"
        got = page_lines(md)
        assert got.title == expected, front
        assert render(got).startswith(f"Title: {expected}\n"), front
        assert all("title:" not in ln.text.lower() for ln in got.lines), front

    # Single-model Markdown doc named only via YAML front matter title proves cleanly
    md_doc = (
        b"---\n"
        b"title: Widget 5.5\n"
        b"description: Model card\n"
        b"---\n\n"
        b"## Specifications\n\n"
        b"Context window: 1,000,000 tokens\n"
    )
    parsed = page_lines(md_doc)
    assert parsed.title == "Widget 5.5"
    ctx = Context(facet="model.context_window", names=("Widget 5.5", "widget-5-5"),
                  others=("Widget 5.5 Pro",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)
    res = check_answer(
        Answer("Context window: 1,000,000 tokens", ("Specifications",), 1000000), parsed, ctx
    )
    assert (res.status, res.value) == ("proved", 1000000)


def test_markdown_block_html_headings_and_negative_cases() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    md = (
        b"---\n"
        b"license: mit\n"
        b"---\n\n"
        b'<div align="center"><h1 align="center">Widget 5.1</h1></div>\n\n'
        b'<h2 id="specs" data-expr="a>b">Specifications</h2>\n\n'
        b"<h3\n"
        b'  class="sub">\n'
        b"  Details\n"
        b"</h3>\n\n"
        b"<h4><del>Deprecated Limits</del></h4>\n\n"
        b'<h1 align="center">Widget 5.1<span>Legacy</span></h1>\n\n'
        b"```html\n"
        b"<h1>Fenced Backtick Heading</h1>\n"
        b"```\n\n"
        b"~~~html\n"
        b"<h2>Fenced Tilde Heading</h2>\n"
        b"~~~\n\n"
        b"`<h1>Inline Code Heading</h1>`\n\n"
        b"Use `<h2>` for subsections.\n\n"
        b"<h1 hidden>Hidden Heading</h1>\n"
        b"<!-- <h1>Comment Heading</h1> -->\n"
        b"<h1>Unclosed heading\n\n"
        b"## Real ATX Heading\n"
    )
    got = page_lines(md)
    headings = [(ln.level, ln.text, ln.struck) for ln in got.lines if ln.kind == "heading"]
    assert headings == [
        (1, "Widget 5.1", False),
        (2, "Specifications", False),
        (3, "Details", False),
        (4, "Deprecated Limits", True),
        (1, "Widget 5.1 Legacy", False),
        (2, "Real ATX Heading", False),
    ]
    texts = [ln.text for ln in got.lines if ln.kind == "text"]
    assert "<h1>Fenced Backtick Heading</h1>" in texts
    assert "<h2>Fenced Tilde Heading</h2>" in texts
    assert "<h1>Inline Code Heading</h1>" in texts
    assert "Use <h2> for subsections." in texts
    assert all("Hidden Heading" not in ln.text for ln in got.lines)
    assert all("Comment Heading" not in ln.text for ln in got.lines)

    # End-to-end proof check with HTML <h1> naming the model inside a Markdown card
    md_card = (
        b"---\n"
        b"license: apache-2.0\n"
        b"---\n"
        b'<h1 align="center">Widget 5.1</h1>\n\n'
        b"## Specifications\n\n"
        b"- Context length: 32K\n"
    )
    parsed = page_lines(md_card)
    ctx = Context(facet="model.context_window", names=("Widget 5.1", "widget-5-1"),
                  others=("Widget 5.1 Pro",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)
    res = check_answer(Answer("Context length: 32K", ("Specifications",), 32000), parsed, ctx)
    assert (res.status, res.value) == ("proved", 32000)


def test_inline_html_tag_boundary_spacing_before_badges_and_negatives() -> None:
    # Positive cases: adjacent inline elements before capitalised badge/word text stay apart
    for body, expected in [
        ("<h1>Widget 5.1<span>Legacy</span></h1>", "Widget 5.1 Legacy"),
        ("<p><span>Widget 5.1</span><span>Legacy</span></p>", "Widget 5.1 Legacy"),
        ('<p><a>Widget 5.1</a><span class="badge">Legacy</span></p>', "Widget 5.1 Legacy"),
        ("<p><code>widget-5-1</code><span>Migrate to widget-5-2</span></p>",
         "widget-5-1 Migrate to widget-5-2"),
        ('<p><span>Widget Pro</span><span class="pill">DEPRECATED</span></p>',
         "Widget Pro DEPRECATED"),
        ("<p><span>Widget 5.1</span><span>V2</span></p>", "Widget 5.1 V2"),
    ]:
        got = page_lines(_page(body))
        assert [ln.text for ln in got.lines] == [expected], body
        assert fold(fresh_cited_read.visible_text(_page(body))) == fold(expected), body

    row = page_lines(_page(
        "<table><tr><td>Widget 5.1<span>Legacy</span></td><td>128K</td></tr></table>"
    ))
    assert row.lines[0].cells == ("Widget 5.1 Legacy", "128K")

    # Negative cases: mid-word markup, single-letter unit suffixes, and punctuation stay joined
    for body, expected in [
        ("<p><em>un</em>known</p>", "unknown"),
        ("<p><span>128</span>,000</p>", "128,000"),
        ("<p><span>$1.50</span>/MTok</p>", "$1.50/MTok"),
        ("<p>Context window: 128<b>K</b></p>", "Context window: 128K"),
        ("<p><b>128</b>K tokens</p>", "128K tokens"),
        ("<p>Widget <b>7</b>B</p>", "Widget 7B"),
        ("<p>H<sub>2</sub>O</p>", "H2O"),
        ("<p>(<span>Legacy</span>)</p>", "(Legacy)"),
        ("<p>Widget-<span>Pro</span></p>", "Widget-Pro"),
        ("<p>acme/<span>Widget</span></p>", "acme/Widget"),
    ]:
        assert [ln.text for ln in page_lines(_page(body)).lines] == [expected], body


def test_nav_and_aside_sidebar_headings_isolated_from_main_headings() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    html = _page(
        "<header><nav><h3>Top Menu</h3></nav><h1>Widget 7B</h1></header>"
        "<aside><div><h3>Specialized models</h3><a href='/x'>Other</a></div></aside>"
        '<div role="navigation"><h3>Breadcrumbs</h3></div>'
        '<div role="complementary"><h3>Related Guides</h3></div>'
        "<main><h4>Specifications</h4><p>Context window: 128,000 tokens</p></main>",
        head="<title>Docs</title>",
    )
    got = page_lines(html)
    headings = [(ln.level, ln.text) for ln in got.lines if ln.kind == "heading"]
    assert headings == [(1, "Widget 7B"), (4, "Specifications")]
    texts = [ln.text for ln in got.lines if ln.kind == "text"]
    assert "Top Menu" in texts
    assert "Specialized models" in texts
    assert "Breadcrumbs" in texts
    assert "Related Guides" in texts
    by_text = {ln.text: ln for ln in got.lines}
    for side_label in ("Top Menu", "Specialized models", "Other", "Breadcrumbs", "Related Guides"):
        assert by_text[side_label].sidebar is True, side_label
    assert by_text["Context window: 128,000 tokens"].sidebar is False

    # Unclosed heading inside <nav> does not corrupt following main heading
    unclosed = page_lines(_page("<nav><h3>Side</nav><h1>Widget 7B</h1>"))
    assert unclosed.lines == (Line("Side", "text", sidebar=True),
                              Line("Widget 7B", "heading", level=1))

    # End-to-end proof check: sidebar <h3> no longer triggers false D22(b) refusal
    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=("Widget 7B Pro",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)
    res = check_answer(
        Answer("Context window: 128,000 tokens", ("Specifications",), 128000), got, ctx
    )
    assert (res.status, res.value) == ("proved", 128000)

    # Zero false-positive regression: caveat text inside <aside> stays visible and still refuses
    caveat_html = _page(
        "<main><h1>Widget 7B</h1><p>Context window: 128,000 tokens</p>"
        "<aside><p>Note: Enterprise plan only.</p></aside></main>"
    )
    caveat_res = check_answer(
        Answer("Context window: 128,000 tokens", ("Widget 7B",), 128000),
        page_lines(caveat_html),
        ctx,
    )
    assert caveat_res.status == "failed" and caveat_res.check == "about_model"

    # Zero false-positive regression (HTML): <aside><h2>Widget 7B</h2> inside Gizmo 3's section
    # must stay plain text and never hijack Gizmo 3's heading scope
    hijack_html = _page(
        "<main><h2>Gizmo 3</h2>"
        "<aside><h2>Widget 7B</h2><p>Related model.</p></aside>"
        "<p>Context window: 256,000 tokens</p></main>",
        head="<title>Docs</title>",
    )
    hijack_ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                         others=("Gizmo 3",), lab_source=True, related={},
                         today=date(2026, 12, 16), keeps_copies=True)
    hijack_res = check_answer(
        Answer("Context window: 256,000 tokens", (), 256000),
        page_lines(hijack_html),
        hijack_ctx,
    )
    assert hijack_res.status == "failed" and hijack_res.check == "about_model"


def test_markdown_sidebar_containers_never_promote_headings_or_cause_false_proof() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=("Gizmo 3",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)

    for sidebar in (
        b"<aside>\n<h2>Widget 7B</h2>\n<p>See related card.</p>\n</aside>\n",
        b"<nav>\n<h2>Widget 7B</h2>\n<p>See related card.</p>\n</nav>\n",
        b'<div role="navigation">\n<h2>Widget 7B</h2>\n<p>See related card.</p>\n</div>\n',
        b'<div role="complementary">\n<h2>Widget 7B</h2>\n<p>See related card.</p>\n</div>\n',
        b'<div role="navigation"><h2>Widget 7B</h2></div>\n',
        b"<aside>\n\n## Widget 7B\n\n</aside>\n",
    ):
        md = (
            b"## Gizmo 3\n\n"
            + sidebar
            + b"\nContext window: 256,000 tokens\n"
        )
        got = page_lines(md)
        headings = [ln.text for ln in got.lines if ln.kind == "heading"]
        assert headings == ["Gizmo 3"], (sidebar, headings)
        res = check_answer(
            Answer("Context window: 256,000 tokens", (), 256000), got, ctx
        )
        assert res.status == "failed" and res.check == "about_model", (sidebar, res)

    # Adjacent headings inside one role="navigation" wrapper stay plain text while trailing
    # headings outside the closed wrapper still promote cleanly
    mixed = page_lines(
        b"# Docs\n\n"
        b'<div role="navigation"><h2>Side One</h2><h3>Side Two</h3></div><h2>Main Spec</h2>\n'
    )
    assert [(ln.level, ln.text) for ln in mixed.lines if ln.kind == "heading"] == [
        (1, "Docs"),
        (2, "Main Spec"),
    ]


def test_markdown_yaml_wrapped_plain_title_and_alias_rejection() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    # Wrapped plain scalar must keep continuation tokens so sibling suffixes are never truncated
    wrapped_md = (
        b"---\n"
        b"title: Widget 7B\n"
        b"  Pro\n"
        b"---\n\n"
        b"## Specifications\n\n"
        b"Context window: 256,000 tokens\n"
    )
    got = page_lines(wrapped_md)
    assert got.title == "Widget 7B Pro"
    ctx = Context(facet="model.context_window", names=("Widget 7B", "widget-7b"),
                  others=("Widget 7B Pro",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)
    res = check_answer(
        Answer("Context window: 256,000 tokens", ("Specifications",), 256000), got, ctx
    )
    assert res.status == "failed" and res.check == "about_model"

    # Folded chomped scalar also keeps all tokens
    folded_md = b"---\ntitle: >-\n  Widget 7B\n  Pro\n---\n\n## Specifications\n"
    assert page_lines(folded_md).title == "Widget 7B Pro"

    # YAML aliases fail closed to ""
    alias_md = (
        b"---\n"
        b"a: &a [one, two]\n"
        b"b: [*a, *a]\n"
        b"title: Widget 7B\n"
        b"---\n\n"
        b"# Body\n"
    )
    assert page_lines(alias_md).title == ""

    # Malformed YAML front matter that triggers non-YAMLError exceptions in PyYAML SafeLoader
    # (ValueError, AttributeError, RecursionError) must never raise and must fail closed to ""
    for malformed in (
        b"title: Widget 7B\ndate: 2024-02-30\n",
        b"title: Widget 7B\nreleased: 2024-13-45\n",
        b"title: !!int abc\n",
        b"title: !!timestamp foo\n",
        b"title: Widget 7B\nx: " + b"[" * 600 + b"]" * 600 + b"\n",
    ):
        got_bad = page_lines(b"---\n" + malformed + b"---\n\n# Body\n")
        assert got_bad.title == "", malformed
        assert [ln.text for ln in got_bad.lines if ln.kind == "heading"] == ["Body"]


def test_markdown_html_heading_matcher_is_linear_on_long_whitespace() -> None:
    for payload in (
        b"# Title\n\n<h1" + b" " * 20000 + b"\n",
        b"# Title\n\n<div" + b" " * 20000 + b"\n",
        b"# Title\n\n" + b"<div>" * 2000 + b"<h1" + b" " * 20000 + b"\n",
    ):
        began = time.monotonic()
        got = page_lines(payload)
        elapsed = time.monotonic() - began
        assert elapsed < 0.25, (len(payload), elapsed)
        assert [ln.text for ln in got.lines if ln.kind == "heading"] == ["Title"]


def test_wbr_does_not_insert_spaces_and_camelcase_split_causes_no_false_proof() -> None:
    from datetime import date

    from decision.proof import Answer, Context, check_answer

    # <wbr> is a soft line-break hint and must not break words or numbers
    for body, expected in [
        ("<p>Deep<wbr>Seek</p>", "DeepSeek"),
        ("<p>Deep<wbr/>Seek</p>", "DeepSeek"),
        ("<p>128<wbr>000</p>", "128000"),
        ("<p>Widget 5.1<wbr><span>Legacy</span></p>", "Widget 5.1 Legacy"),
    ]:
        assert [ln.text for ln in page_lines(_page(body)).lines] == [expected], body

    # Pinned CamelCase boundary behavior across inline tags: splits "Camel Case" without causing
    # any false proof in check_answer
    camel = page_lines(_page("<p><span>Camel</span><span>Case</span></p>"))
    assert [ln.text for ln in camel.lines] == ["Camel Case"]
    camel_sibling = page_lines(_page(
        "<h1><span>Widget</span><span>Pro</span></h1><p>Context window: 256,000 tokens</p>",
        head="<title>Docs</title>",
    ))
    assert camel_sibling.lines[0] == Line("Widget Pro", "heading", level=1)
    ctx = Context(facet="model.context_window", names=("Widget", "widget"),
                  others=("Widget Pro",), lab_source=True, related={},
                  today=date(2026, 12, 16), keeps_copies=True)
    res = check_answer(
        Answer("Context window: 256,000 tokens", ("Widget Pro",), 256000), camel_sibling, ctx
    )
    assert res.status == "failed" and res.check == "about_model"
