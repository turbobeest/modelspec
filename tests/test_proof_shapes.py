"""MODEL-653: fail-closed second-value conflict checks and page-shape hardening tests.

Uses invented models and documentation pages (``Zephyr 9B``, ``Cobalt 4``,
``docs.zephyr.example``) to verify what ``check_answer`` and ``page_lines`` read and refuse.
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
OUTPUT_MOD = "model.output_modalities"

NAMES = ("Zephyr 9B", "zephyr-9b")
OTHERS = ("Zephyr 9B Plus", "zephyr-9b-plus")
OWN = "Zephyr 9B - docs.zephyr.example"
CATALOG = "Catalog - docs.zephyr.example"
PRIMARY = "Context window: 64,000 tokens"
ALT = "Context window: 192,000 tokens"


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
    "Context window: 192,000 tokens (preview)",
    "Context window: 192,000 tokens via opt-in header",
    "Context window: 192,000 tokens*",
    "Context window: 192,000<sup>2</sup> tokens",
    "Context window: up to 192,000 tokens",
    "Context window is it 192,000 tokens",
    "Is the context window 192,000 tokens",
    "192,000 tokens is this context window",
    "Context window: expanded in 2025 to 192K tokens",
    "Context window: 64,000 or 192,000 tokens",
    "Context window: 192,000 tokens. " + ("Refer to the operational handbook. " * 14),
])
def test_conflicting_second_line_refuses(second: str) -> None:
    html = _doc(f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p><p>{second}</p>")
    got = _check(html, PRIMARY)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), second


@pytest.mark.parametrize("heading", ["Extra", "Enterprise", "Extended limits"])
def test_second_value_under_sub_heading_refuses(heading: str) -> None:
    html = _doc(f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p><h2>{heading}</h2><p>{ALT}</p>")
    got = _check(html, PRIMARY)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), heading


@pytest.mark.parametrize("second_heading", [
    "Zephyr 9B tool calling",
    "Zephyr 9B Streaming",
    "Our high-performance Zephyr 9B",
])
def test_second_value_under_broadly_attributed_heading_refuses(second_heading: str) -> None:
    html = _doc(f"<h2>Zephyr 9B</h2><p>{PRIMARY}</p>"
                f"<h2>{second_heading}</h2><p>{ALT}</p>", title=CATALOG)
    got = _check(html, PRIMARY)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), second_heading


def test_second_value_on_hyphen_prefixed_model_line_refuses() -> None:
    html = _doc(
        f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p>"
        "<p>Our high-performance Zephyr 9B context window: 192,000 tokens</p>")
    got = _check(html, PRIMARY)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None)


def test_second_value_in_heading_dl_th_row_thead_and_three_cell_tables_refuses() -> None:
    long_note = "Consult the operator manual for deployment parameters. " * 10
    variants = [
        f"<h2>{ALT}</h2>",
        "<dl><dt>Context window</dt><dd>192,000 tokens</dd></dl>",
        "<table><tr><th>Context window</th><th>192,000</th></tr></table>",
        "<table><thead><tr><td>Context window</td><td>192,000</td></tr></thead></table>",
        _table(["Context window", "192,000", "See manual"], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "192,000", ""], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "192,000", "Footnote 3"], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "192,000", long_note], header=["Spec", "Value", "Notes"]),
        _table(["Context window", "192,000", "Remarks"]),
    ]
    for block in variants:
        html = _doc(f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p>{block}")
        got = _check(html, PRIMARY)
        assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), block


def test_unattributed_conflicting_line_in_same_section_refuses() -> None:
    cases = [
        (CONTEXT,
         f"<html><body><svg><title>Zephyr 9B</title></svg>"
         f"<p>Zephyr 9B context window: 64,000 tokens</p><p>{ALT}</p></body></html>",
         "Zephyr 9B context window: 64,000 tokens"),
        (CONTEXT,
         f"<html><body><svg><title>Zephyr 9B</title></svg>"
         f"<title>{CATALOG}</title>"
         f"<p>Zephyr 9B context window: 64,000 tokens</p><p>{ALT}</p></body></html>",
         "Zephyr 9B context window: 64,000 tokens"),
        (CONTEXT,
         f"<html><body><svg><title>Zephyr 9B</title></svg>"
         f"<p>{ALT}</p><p>Zephyr 9B context window: 64,000 tokens</p></body></html>",
         "Zephyr 9B context window: 64,000 tokens"),
        (RELEASE,
         "<html><body><svg><title>Zephyr 9B</title></svg>"
         "<p>Zephyr 9B was released on April 2, 2026</p><p>Released May 18, 2026</p></body></html>",
         "Zephyr 9B was released on April 2, 2026"),
        (STREAMING,
         "<html><body><svg><title>Zephyr 9B</title></svg>"
         "<p>Zephyr 9B supports streaming.</p><p>Streaming: not supported</p></body></html>",
         "Zephyr 9B supports streaming."),
    ]
    for facet, html, quote in cases:
        got = _check(html.encode(), quote, facet=facet)
        assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), html


def test_set_conflict_refuses_extra_modality_table_subset_and_noted_subset() -> None:
    extra = _doc("<h1>Zephyr 9B</h1><p>Output modalities: audio, image</p>"
                 "<p>Video output: available</p>")
    got = _check(extra, "Output modalities: audio, image", facet=OUTPUT_MOD)
    assert (got.status, got.reason) == ("failed", "cannot_tell")

    tbl_subset = _doc(
        "<h1>Zephyr 9B</h1><p>Output modalities: audio, image</p>"
        + _table(["Zephyr 9B", "Audio"], header=["Model", "Output modalities"]))
    got_tbl = _check(tbl_subset, "Output modalities: audio, image", facet=OUTPUT_MOD)
    assert (got_tbl.status, got_tbl.reason) == ("failed", "cannot_tell")

    noted_subset = _doc("<h1>Zephyr 9B</h1><p>Output: audio, image</p><p>Output: audio (beta)</p>")
    got_note = _check(noted_subset, "Output: audio, image", facet=OUTPUT_MOD)
    assert (got_note.status, got_note.reason) == ("failed", "cannot_tell")

    prose = _doc("<h1>Zephyr 9B</h1><p>Output modalities: audio, image</p>"
                 "<p>Audio output is metered per minute.</p>")
    got_ok = _check(prose, "Output modalities: audio, image", facet=OUTPUT_MOD)
    assert (got_ok.status, got_ok.value) == ("proved", ["audio", "image"])


@pytest.mark.parametrize("marked_label", [
    "Context window<sup>2</sup>",
    "Context window<sup>b</sup>",
    "Context window²",
    "Context window (2)",
    "Context window [2]",
    "Context window (beta)",
])
def test_twin_table_rows_with_footnote_or_note_markers_refuse(marked_label: str) -> None:
    body = _table(["Context window", "64,000"], [marked_label, "192,000"],
                  header=["Spec", "Value"])
    got = _check(_doc(body), "Context window | 64,000", ("Spec | Value",))
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None), marked_label

    bare = _table(["Context window", "64,000"], [marked_label, "192,000"])
    got_bare = _check(_doc(bare), "Context window | 64,000")
    assert (got_bare.status, got_bare.reason, got_bare.value) == ("failed", "cannot_tell", None)


# ── sibling and variant disambiguation ──────────────────────────────────────────────────


@pytest.mark.parametrize("heading", [
    "Zephyr 9B - Realtime",
    "Zephyr 9B, quantized",
    "Zephyr 9B / Dedicated",
    "Zephyr 9B & Cobalt 4",
    "Zephyr 9B Model Realtime",
    "Zephyr 9B model for studios",
    "quantized Zephyr 9B",
    "studio-hub zephyr-9b",
    "Zephyr 9B Batch",
    "Zephyr 9B Streaming",
    "Zephyr 9B and Cobalt 4",
    "Zephyr 9B {Dedicated}",
    "Zephyr 9B &lt;Dedicated&gt;",
    'Zephyr 9B "Dedicated"',
    "Zephyr 9B 'Dedicated'",
    "(Cobalt 4) Zephyr 9B",
    "zephyr-9b::int8",
    "zephyr-9b#int8",
    "zephyr-9b~int8",
    "studio-hub::zephyr-9b",
    "studio-hub#zephyr-9b",
    "studio-hub~zephyr-9b",
])
def test_ambiguous_or_variant_heading_refuses(heading: str) -> None:
    html = _doc(f"<h2>{heading}</h2><p>{PRIMARY}</p>", title=CATALOG)
    got = _check(html, PRIMARY)
    assert got.status == "failed" and got.value is None, heading


# ── context above, beside, and below the quote ──────────────────────────────────────────


def test_narrowing_dt_lead_in_caption_and_group_rows_refuse() -> None:
    got = _check(_doc(f"<dl><dt>Enterprise</dt><dd>{ALT}</dd></dl>"), ALT)
    assert got.status == "failed"

    html = _doc(f"<p>Dedicated:</p><p>Max output: 4,096 tokens</p><p>{ALT}</p>")
    assert _check(html, ALT).status == "failed"

    assert _check(_doc(f"<p>Dedicated —</p><p>{ALT}</p>"), ALT).status == "failed"

    tbl = _table(["Zephyr 9B", "192,000"], header=["Model", "Context window"])
    cap_tbl = _table(["Zephyr 9B", "192,000"], header=["Model", "Context window"],
                     caption="Dedicated")
    assert _check(_doc(cap_tbl, title=CATALOG), "Zephyr 9B | 192,000",
                  ("Model | Context window",)).status == "failed"
    assert _check(_doc(f"<p>For dedicated accounts.</p>{tbl}", title=CATALOG),
                  "Zephyr 9B | 192,000", ("Model | Context window",)).status == "failed"

    grouped = _table(["Dedicated", ""], ["Zephyr 9B", "192,000"],
                     header=["Model", "Context window"])
    assert _check(_doc(grouped, title=CATALOG), "Zephyr 9B | 192,000",
                  ("Model | Context window",)).status == "failed"


@pytest.mark.parametrize("heading", [
    "Batch", "Batch API", "Batch mode", "Streaming", "Tool calling", "Thinking",
    "Max", "Default", "2024",
])
def test_other_fact_or_bare_mode_heading_refuses_context_window(heading: str) -> None:
    direct = _doc(f"<h2>{heading}</h2><p>Zephyr 9B context window: 192,000 tokens</p>",
                  title=CATALOG)
    assert _check(direct, "Zephyr 9B context window: 192,000 tokens").status == "failed", heading

    scoped = _doc(f"<h1>Zephyr 9B</h1><h2>{heading}</h2><p>{ALT}</p>")
    assert _check(scoped, ALT).status == "failed", heading


def test_narrowing_ancestor_heading_and_page_title_refuse() -> None:
    tbl = _table(["Zephyr 9B", "192,000"], header=["Model", "Context window"])
    two_up = _doc(f"<h1>Dedicated</h1><h2>Limits</h2>{tbl}", title=CATALOG)
    assert _check(two_up, "Zephyr 9B | 192,000", ("Model | Context window",)).status == "failed"

    titled = _doc(tbl, title="Dedicated - docs.zephyr.example")
    assert _check(titled, "Zephyr 9B | 192,000", ("Model | Context window",)).status == "failed"


@pytest.mark.parametrize("header, cell", [
    ("Summary", "Enterprise only"),
    ("Category", "Custom fine-tuned"),
    ("Tier label", "Dedicated"),
    ("Route", "Batch"),
])
def test_narrowing_cell_under_unknown_header_refuses(header: str, cell: str) -> None:
    tbl = _table(["Zephyr 9B", "192,000", cell], header=["Model", "Context window", header])
    got = _check(_doc(tbl, title=CATALOG), "Zephyr 9B | 192,000",
                 (f"Model | Context window | {header}",))
    assert got.status == "failed" and got.value is None, (header, cell)


def test_scale_note_two_lines_above_or_in_ancestor_heading_refuses() -> None:
    two_up = _doc("<p>All counts in thousands of tokens</p><p>Current quotas</p>"
                  "<p>Max output: 192</p>")
    assert _check(two_up, "Max output: 192", facet=OUTPUT).status == "failed"

    anc = _doc("<h1>Quotas (in thousands)</h1><h2>Max output</h2><p>Max output: 192</p>")
    assert _check(anc, "Max output: 192", facet=OUTPUT).status == "failed"


def test_narrowing_only_or_backref_line_below_refuses_and_plain_list_item_proves() -> None:
    assert _check(_doc(f"<p>{ALT}</p><p>Dedicated only</p>"), ALT).status == "failed"
    assert _check(_doc(f"<p>{ALT}</p><p>This applies to Zephyr 9B Plus.</p>"),
                  ALT).status == "failed"

    got = _check(_doc(f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p><p>Text only</p>"), PRIMARY)
    assert (got.status, got.value) == ("proved", 64000)


# ── HTML parsing and wording hazards ────────────────────────────────────────────────────


def test_unclosed_heading_refuses_for_prose_and_tables() -> None:
    prose = _doc(f"<h2>Overview<p>Zephyr 9B</p></h2><p>{ALT}</p>", title=CATALOG)
    assert _check(prose, ALT).status == "failed"

    tbl = _table(["Context window", "64,000"], header=["Spec", "Value"])
    unclosed_tbl = _doc(f"<h2>Overview<p>Zephyr 9B</p>{tbl}", title=CATALOG)
    assert _check(unclosed_tbl, "Context window | 64,000", ("Spec | Value",)).status == "failed"


@pytest.mark.parametrize("tag", ["del", "s", "strike"])
def test_struck_out_text_refuses(tag: str) -> None:
    html = _doc(f"<p><{tag}>{PRIMARY}</{tag}></p>")
    assert _check(html, PRIMARY).status == "failed", tag

    tbl = _table(["Context window", f"<{tag}>64,000</{tag}>"], header=["Spec", "Value"])
    assert _check(_doc(tbl), "Context window | 64,000", ("Spec | Value",)).status == "failed"

    heading = _doc(f"<h2><{tag}>Zephyr 9B</{tag}></h2><p>{PRIMARY}</p>", title=CATALOG)
    assert _check(heading, PRIMARY).status == "failed"


def test_turned_question_about_the_model_refuses() -> None:
    html = _doc("<p>Batch API is the model supported</p>")
    assert _check(html, "Batch API is the model supported", facet=BATCH).status == "failed"


@pytest.mark.parametrize("wrapper", [
    "<svg><title>Zephyr 9B</title></svg>",
    "<math><title>Zephyr 9B</title></math>",
    "<symbol><title>Zephyr 9B</title></symbol>",
    "<template><title>Zephyr 9B</title></template>",
    "<noscript><title>Zephyr 9B</title></noscript>",
    "<div hidden><title>Zephyr 9B</title></div>",
    "<div style='display:none'><title>Zephyr 9B</title></div>",
    "<div aria-hidden='true'><title>Zephyr 9B</title></div>",
])
def test_non_document_titles_are_ignored(wrapper: str) -> None:
    raw = f"<html><body>{wrapper}<p>{PRIMARY}</p></body></html>".encode()
    parsed = page_lines(raw)
    assert parsed.title == "", wrapper
    assert _check(raw, PRIMARY).status == "failed", wrapper

    with_real = f"<html><body>{wrapper}<title>Zephyr 9B</title><p>{PRIMARY}</p></body></html>"
    parsed_real = page_lines(with_real.encode())
    assert parsed_real.title == "Zephyr 9B", wrapper
    got = _check(with_real.encode(), PRIMARY)
    assert (got.status, got.value) == ("proved", 64000), wrapper


# ── valid single-value preservation ─────────────────────────────────────────────────────


def test_valid_single_value_pages_still_prove() -> None:
    got_batch = _check(_doc("<h1>Zephyr 9B</h1><h2>Batch API</h2><p>Batch API: supported</p>"),
                       "Batch API: supported", facet=BATCH)
    assert (got_batch.status, got_batch.value) == ("proved", True)

    got_out = _check(_doc("<h1>Zephyr 9B</h1><h2>Max output</h2><p>Max output: 4,096 tokens</p>"),
                     "Max output: 4,096 tokens", facet=OUTPUT)
    assert (got_out.status, got_out.value) == ("proved", 4096)

    got_date = _check(_doc("<h1>Zephyr 9B</h1><h2>2026</h2><p>Released April 2</p>"),
                      "Released April 2", ("2026",), facet=RELEASE)
    assert (got_date.status, got_date.value) == ("proved", "2026-04-02")

    same_sup = _doc(f"<h1>Zephyr 9B</h1><p>{PRIMARY}</p>"
                    "<p>Context window: 64,000<sup>2</sup> tokens</p>")
    got_same = _check(same_sup, PRIMARY)
    assert (got_same.status, got_same.value) == ("proved", 64000)
