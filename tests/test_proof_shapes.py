"""MODEL-653: fail-closed second-value conflict checks and page-shape hardening tests.

Uses invented models and documentation pages (``Widget 7B``, ``Gizmo 3``, ``docs.acme.example``)
to assert what ``check_answer`` and ``page_lines`` read and what they refuse.
"""

from __future__ import annotations

from datetime import date

import pytest

from decision.page_lines import page_lines
from decision.proof import Answer, Checked, Context, check_answer

CONTEXT = "model.context_window"
OUTPUT = "model.max_output_tokens"
RELEASE = "model.release_date"
STREAMING = "feature.streaming"
BATCH = "feature.batch"
INPUT = "model.input_modalities"

NAMES = ("Widget 7B", "widget-7b")
OTHERS = ("Widget 7B Pro", "widget-7b-pro")
OWN = "Widget 7B - docs.acme.example"
MODELS = "Models - docs.acme.example"
WINDOW = "Context window: 128,000 tokens"
BIGGER = "Context window: 256,000 tokens"


def _doc(body: str, title: str = OWN) -> bytes:
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>".encode()


def _check(html: bytes, quote: str, support: tuple[str, ...] = (), *,
           facet: str = CONTEXT, names: tuple[str, ...] = NAMES,
           others: tuple[str, ...] = OTHERS) -> Checked:
    ctx = Context(facet=facet, names=names, others=others, lab_source=True,
                  related={}, today=date(2026, 12, 1), keeps_copies=True)
    return check_answer(Answer(quote, support, None), page_lines(html), ctx)


def _table(*rows: list[str], header: list[str] | None = None, caption: str = "") -> str:
    parts = ["<table>"]
    if caption:
        parts.append(f"<caption>{caption}</caption>")
    if header is not None:
        parts.append("<thead><tr>" + "".join(f"<th>{c}</th>" for c in header) + "</tr></thead>")
    parts.append("<tbody>")
    for row in rows:
        parts.append("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


# ── fail-closed second-value conflict checks ────────────────────────────────────────────


@pytest.mark.parametrize("second", [
    "Context window: 256,000 tokens (beta)",
    "Context window: 256,000 tokens with the beta header",
    "Context window: 256,000 tokens*",
    "Context window: 256,000<sup>1</sup> tokens",
    "Context window: up to 256,000 tokens",
    "Context window is it 256,000 tokens",
    "Is the context window 256,000 tokens",
    "256,000 tokens is this context window",
    "Context window: raised in 2024 to 256K tokens",
    "Context window: 128,000 or 256,000 tokens",
    "Context window: 256,000 tokens. " + ("Additional usage details. " * 16),
])
def test_second_value_refuses_even_when_second_line_would_not_independently_prove(
        second: str) -> None:
    html = _doc(f"<h1>Widget 7B</h1><p>{WINDOW}</p><p>{second}</p>")
    got = _check(html, WINDOW)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), second


@pytest.mark.parametrize("heading", ["More", "Enterprise", "Extended context"])
def test_second_value_under_extra_heading_refuses(heading: str) -> None:
    html = _doc(f"<h1>Widget 7B</h1><p>{WINDOW}</p><h2>{heading}</h2><p>{BIGGER}</p>")
    got = _check(html, WINDOW)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), heading


def test_second_value_in_heading_dl_th_row_thead_and_three_cell_tables_refuses() -> None:
    long_note = "See the developer guide for full details. " * 12
    variants = [
        f"<h2>{BIGGER}</h2>",
        f"<dl><dt>Context window</dt><dd>256,000 tokens</dd></dl>",
        "<table><tr><th>Context window</th><th>256,000</th></tr></table>",
        "<table><thead><tr><td>Context window</td><td>256,000</td></tr></thead></table>",
        _table(["Context window", "256,000", "See guide"], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "256,000", ""], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "256,000", "See note 2"], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "256,000", long_note], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "256,000", "Notes"]),
    ]
    for block in variants:
        html = _doc(f"<h1>Widget 7B</h1><p>{WINDOW}</p>{block}")
        got = _check(html, WINDOW)
        assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), block


def test_unattributed_conflicting_line_on_single_model_page_refuses() -> None:
    cases = [
        (CONTEXT,
         f"<html><body><svg><title>Widget 7B</title></svg>"
         f"<p>Widget 7B context window: 128,000 tokens</p><p>{BIGGER}</p></body></html>",
         "Widget 7B context window: 128,000 tokens"),
        (CONTEXT,
         f"<html><body><svg><title>Widget 7B</title></svg>"
         f"<title>{MODELS}</title>"
         f"<p>Widget 7B context window: 128,000 tokens</p><p>{BIGGER}</p></body></html>",
         "Widget 7B context window: 128,000 tokens"),
        (CONTEXT,
         f"<html><body><svg><title>Widget 7B</title></svg>"
         f"<p>{BIGGER}</p><p>Widget 7B context window: 128,000 tokens</p></body></html>",
         "Widget 7B context window: 128,000 tokens"),
        (RELEASE,
         "<html><body><svg><title>Widget 7B</title></svg>"
         "<p>Widget 7B was released on March 5, 2026</p><p>Released April 9, 2026</p></body></html>",
         "Widget 7B was released on March 5, 2026"),
        (STREAMING,
         "<html><body><svg><title>Widget 7B</title></svg>"
         "<p>Widget 7B supports streaming.</p><p>Streaming: not supported</p></body></html>",
         "Widget 7B supports streaming."),
    ]
    for facet, html, quote in cases:
        got = _check(html.encode(), quote, facet=facet)
        assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), html


def test_set_conflict_refuses_extra_modality_and_noted_subset_but_keeps_prose_reference() -> None:
    extra = _doc("<h1>Widget 7B</h1><p>Input modalities: text, image</p>"
                 "<p>Audio input: supported</p>")
    got = _check(extra, "Input modalities: text, image", facet=INPUT)
    assert (got.status, got.reason) == ("failed", "cannot_tell")

    subset_beta = _doc("<h1>Widget 7B</h1><p>Input: Text, image</p><p>Input: Text (beta)</p>")
    got = _check(subset_beta, "Input: Text, image", facet=INPUT)
    assert (got.status, got.reason) == ("failed", "cannot_tell")

    prose = _doc("<h1>Widget 7B</h1><p>Input modalities: text, image</p>"
                 "<p>Text input is billed per million tokens.</p>")
    got = _check(prose, "Input modalities: text, image", facet=INPUT)
    assert (got.status, got.value) == ("proved", ["image", "text"])


@pytest.mark.parametrize("marked_label", [
    "Context window<sup>1</sup>",
    "Context window<sup>a</sup>",
    "Context window¹",
    "Context window (1)",
    "Context window [1]",
    "Context window (beta)",
])
def test_twin_table_rows_with_footnote_or_note_markers_refuse(marked_label: str) -> None:
    body = _table(["Context window", "128,000"], [marked_label, "256,000"],
                  header=["Spec", "Value"])
    got = _check(_doc(body), "Context window | 128,000", ("Spec | Value",))
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), marked_label

    bare = _table(["Context window", "128,000"], [marked_label, "256,000"])
    got_bare = _check(_doc(bare), "Context window | 128,000")
    assert (got_bare.status, got_bare.reason, got_bare.value) == ("failed", "cannot_tell", None)


# ── sibling and variant disambiguation ──────────────────────────────────────────────────


@pytest.mark.parametrize("heading", [
    "Widget 7B - Realtime",
    "Widget 7B, quantized",
    "Widget 7B / Realtime",
    "Widget 7B & Gizmo 3",
    "Widget 7B Model Realtime",
    "Widget 7B model for teams",
    "quantized Widget 7B",
    "tinker-lab widget-7b",
    "Widget 7B Batch",
    "Widget 7B Streaming",
    "Widget 7B and Gizmo 3",
    "Widget 7B {Realtime}",
    "Widget 7B &lt;Realtime&gt;",
    'Widget 7B "Realtime"',
    "Widget 7B 'Realtime'",
    "(Gizmo 3) Widget 7B",
    "widget-7b::q4",
    "widget-7b#q4",
    "widget-7b~q4",
    "tinker-lab::widget-7b",
    "tinker-lab#widget-7b",
    "tinker-lab~widget-7b",
])
def test_ambiguous_or_variant_heading_refuses(heading: str) -> None:
    html = _doc(f"<h2>{heading}</h2><p>{WINDOW}</p>", title=MODELS)
    got = _check(html, WINDOW)
    assert got.status == "failed" and got.value is None, heading


# ── context above, beside, and below the quote ──────────────────────────────────────────


def test_narrowing_dt_lead_in_caption_and_group_rows_refuse() -> None:
    # Definition term above a quote
    got = _check(_doc(f"<dl><dt>Enterprise</dt><dd>{BIGGER}</dd></dl>"), BIGGER)
    assert got.status == "failed"

    # Short lead-in two lines above the quote
    html = _doc(f"<p>Enterprise:</p><p>Max output: 8,192 tokens</p><p>{BIGGER}</p>")
    assert _check(html, BIGGER).status == "failed"

    # Short lead-in ending with a dash
    assert _check(_doc(f"<p>Enterprise —</p><p>{BIGGER}</p>"), BIGGER).status == "failed"

    # Caption or prepositional scoping paragraph above a table
    tbl = _table(["Widget 7B", "256,000"], header=["Model", "Context window"])
    cap_tbl = _table(["Widget 7B", "256,000"], header=["Model", "Context window"],
                     caption="Enterprise")
    assert _check(_doc(cap_tbl, title=MODELS), "Widget 7B | 256,000",
                  ("Model | Context window",)).status == "failed"
    assert _check(_doc(f"<p>For enterprise customers.</p>{tbl}", title=MODELS),
                  "Widget 7B | 256,000", ("Model | Context window",)).status == "failed"

    # Group banner row with an empty trailing cell
    grouped = _table(["Enterprise", ""], ["Widget 7B", "256,000"],
                     header=["Model", "Context window"])
    assert _check(_doc(grouped, title=MODELS), "Widget 7B | 256,000",
                  ("Model | Context window",)).status == "failed"


@pytest.mark.parametrize("heading", [
    "Batch", "Batch API", "Batch mode", "Streaming", "Tool calling", "Thinking",
    "Max", "Default", "2025",
])
def test_other_fact_or_bare_mode_heading_refuses_context_window(heading: str) -> None:
    direct = _doc(f"<h2>{heading}</h2><p>Widget 7B context window: 256,000 tokens</p>",
                  title=MODELS)
    assert _check(direct, "Widget 7B context window: 256,000 tokens").status == "failed", heading

    scoped = _doc(f"<h1>Widget 7B</h1><h2>{heading}</h2><p>{BIGGER}</p>")
    assert _check(scoped, BIGGER).status == "failed", heading


def test_narrowing_ancestor_heading_and_page_title_refuse() -> None:
    tbl = _table(["Widget 7B", "256,000"], header=["Model", "Context window"])
    two_up = _doc(f"<h1>Enterprise</h1><h2>Limits</h2>{tbl}", title=MODELS)
    assert _check(two_up, "Widget 7B | 256,000", ("Model | Context window",)).status == "failed"

    titled = _doc(tbl, title="Enterprise - docs.acme.example")
    assert _check(titled, "Widget 7B | 256,000", ("Model | Context window",)).status == "failed"


@pytest.mark.parametrize("header, cell", [
    ("Description", "Enterprise only"),
    ("Type", "Fine-tuned"),
    ("Offering", "Enterprise"),
    ("Endpoint", "Batch"),
])
def test_narrowing_cell_under_unknown_header_refuses(header: str, cell: str) -> None:
    tbl = _table(["Widget 7B", "256,000", cell], header=["Model", "Context window", header])
    got = _check(_doc(tbl, title=MODELS), "Widget 7B | 256,000",
                 (f"Model | Context window | {header}",))
    assert got.status == "failed" and got.value is None, (header, cell)


def test_scale_note_two_lines_above_or_in_ancestor_heading_refuses() -> None:
    two_up = _doc("<p>All sizes in thousands of tokens</p><p>Updated limits</p>"
                  "<p>Max output: 128</p>")
    assert _check(two_up, "Max output: 128", facet=OUTPUT).status == "failed"

    anc = _doc("<h1>Limits (in thousands)</h1><h2>Max output</h2><p>Max output: 128</p>")
    assert _check(anc, "Max output: 128", facet=OUTPUT).status == "failed"


def test_narrowing_only_or_backref_line_below_refuses_but_plain_list_item_proves() -> None:
    assert _check(_doc(f"<p>{BIGGER}</p><p>Enterprise only</p>"), BIGGER).status == "failed"
    assert _check(_doc(f"<p>{BIGGER}</p><p>This applies to Widget 7B Pro.</p>"),
                  BIGGER).status == "failed"

    got = _check(_doc(f"<h1>Widget 7B</h1><p>{WINDOW}</p><p>Text only</p>"), WINDOW)
    assert (got.status, got.value) == ("proved", 128000)


# ── HTML parsing and wording hazards ────────────────────────────────────────────────────


def test_unclosed_heading_refuses_for_prose_and_tables() -> None:
    prose = _doc(f"<h2>Overview<p>Widget 7B</p></h2><p>{BIGGER}</p>", title=MODELS)
    assert _check(prose, BIGGER).status == "failed"

    tbl = _table(["Context window", "128,000"], header=["Spec", "Value"])
    unclosed_tbl = _doc(f"<h2>Overview<p>Widget 7B</p>{tbl}", title=MODELS)
    assert _check(unclosed_tbl, "Context window | 128,000", ("Spec | Value",)).status == "failed"


@pytest.mark.parametrize("tag", ["del", "s", "strike"])
def test_struck_out_text_refuses(tag: str) -> None:
    html = _doc(f"<p><{tag}>{WINDOW}</{tag}></p>")
    assert _check(html, WINDOW).status == "failed", tag

    tbl = _table(["Context window", f"<{tag}>128,000</{tag}>"], header=["Spec", "Value"])
    assert _check(_doc(tbl), "Context window | 128,000", ("Spec | Value",)).status == "failed"

    heading = _doc(f"<h2><{tag}>Widget 7B</{tag}></h2><p>{WINDOW}</p>", title=MODELS)
    assert _check(heading, WINDOW).status == "failed"


def test_turned_question_with_the_model_refuses() -> None:
    html = _doc("<p>Streaming is the model supported</p>")
    assert _check(html, "Streaming is the model supported", facet=STREAMING).status == "failed"


@pytest.mark.parametrize("wrapper", [
    "<svg><title>Widget 7B</title></svg>",
    "<math><title>Widget 7B</title></math>",
    "<symbol><title>Widget 7B</title></symbol>",
    "<template><title>Widget 7B</title></template>",
    "<noscript><title>Widget 7B</title></noscript>",
    "<div hidden><title>Widget 7B</title></div>",
    "<div style='display:none'><title>Widget 7B</title></div>",
    "<div aria-hidden='true'><title>Widget 7B</title></div>",
])
def test_non_document_titles_are_ignored(wrapper: str) -> None:
    raw = f"<html><body>{wrapper}<p>{WINDOW}</p></body></html>".encode()
    parsed = page_lines(raw)
    assert parsed.title == "", wrapper
    assert _check(raw, WINDOW).status == "failed", wrapper

    # A real document <title> after the non-document title still takes effect.
    with_real = f"<html><body>{wrapper}<title>Widget 7B</title><p>{WINDOW}</p></body></html>"
    parsed_real = page_lines(with_real.encode())
    assert parsed_real.title == "Widget 7B", wrapper
    got = _check(with_real.encode(), WINDOW)
    assert (got.status, got.value) == ("proved", 128000), wrapper


# ── valid single-value preservation ─────────────────────────────────────────────────────


def test_valid_single_value_pages_still_prove() -> None:
    # Own-fact headings still prove for their own facet
    got_batch = _check(_doc("<h1>Widget 7B</h1><h2>Batch API</h2><p>Batch API: supported</p>"),
                       "Batch API: supported", facet=BATCH)
    assert (got_batch.status, got_batch.value) == ("proved", True)

    got_out = _check(_doc("<h1>Widget 7B</h1><h2>Max output</h2><p>Max output: 8,192 tokens</p>"),
                     "Max output: 8,192 tokens", facet=OUTPUT)
    assert (got_out.status, got_out.value) == ("proved", 8192)

    got_date = _check(_doc("<h1>Widget 7B</h1><h2>2026</h2><p>Released March 5</p>"),
                      "Released March 5", ("2026",), facet=RELEASE)
    assert (got_date.status, got_date.value) == ("proved", "2026-03-05")

    # Same value repeated with a footnote superscript does not false-refuse
    same_sup = _doc(f"<h1>Widget 7B</h1><p>{WINDOW}</p>"
                    "<p>Context window: 128,000<sup>1</sup> tokens</p>")
    got_same = _check(same_sup, WINDOW)
    assert (got_same.status, got_same.value) == ("proved", 128000)
