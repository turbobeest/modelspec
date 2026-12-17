"""MODEL-646: the code check of a cited reader's answer (docs/design/proof-of-a-value.md, 9.4).

Every page here is invented: the model ``acme/widget-7b`` ("Widget 7B"), its sibling
"Widget 7B Pro" and the host ``docs.acme.example``. Nothing calls a model or the network.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import socket
import time
from datetime import date, datetime
from types import MappingProxyType
from typing import Any

import pytest

from decision import proof
from decision.page_lines import Line, PageLines, fold, page_lines
from decision.proof import Answer, Checked, Context, Rule, Span, check_answer
from decision.registry import PROOF_TYPE_RULES, default

CONTEXT = "model.context_window"
OUTPUT = "model.max_output_tokens"
RELEASE = "model.release_date"
NAMES = ("Widget 7B", "widget-7b")
OTHERS = ("Widget 7B Pro",)
TODAY = date(2026, 12, 9)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


def ctx(facet: str = CONTEXT, *, names=NAMES, others=OTHERS, related=None,
        keeps_copies: bool = True) -> Context:
    return Context(facet=facet, names=names, others=others, lab_source=True,
                   related=related or {}, today=TODAY, keeps_copies=keeps_copies)


def page(body: str, title: str = "Widget 7B - docs.acme.example"):
    return page_lines(f"<html><head><title>{title}</title></head><body>{body}</body></html>"
                      .encode())


def ans(quote, *support, value=None) -> Answer:
    return Answer(quote, tuple(support), value)


def outcome(got: Checked) -> tuple:
    return got.status, got.reason, got.check


SPEC_TABLE = ("<h2>Widget 7B</h2><h3>Limits</h3>"
              "<table><tr><th>Model</th><th>Context window</th><th>Max output</th></tr>"
              "<tr><td>Widget 7B</td><td>128,000</td><td>8,192</td></tr></table>")


# ── the listed tests ────────────────────────────────────────────────────────────────────


def test_a_value_with_no_quote_is_failed_not_silent() -> None:
    p = page("<p>Context window: 128,000 tokens</p>")
    got = check_answer(ans(None, value=128000), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "answer")
    assert got.value is None and got.spans == ()
    silent = check_answer(ans(None), p, ctx())
    assert silent == Checked("silent", None, None, None, None, ())


def test_a_quote_not_on_the_page_is_no_proof() -> None:
    p = page("<p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 256,000 tokens", value=256000), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "on_page")
    assert got.spans == ()  # no line to number
    # words only in the title are not on a line either
    assert outcome(check_answer(ans("docs.acme.example"), p, ctx())) == \
        ("failed", "no_proof", "on_page")


def test_a_quote_on_two_lines_cannot_tell() -> None:
    p = page("<p>Context window: 128,000 tokens</p><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("context window: 128,000 tokens", value=128000), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "on_page")
    assert got.spans == ()


def test_a_header_from_another_table_cannot_tell() -> None:
    p = page("<table><tr><th>Model</th><th>Context window</th></tr>"
             "<tr><td>Widget 7B</td><td>128,000</td></tr></table>"
             "<table><tr><th>Model</th><th>Max output</th></tr>"
             "<tr><td>Widget 7B</td><td>8,192</td></tr></table>")
    got = check_answer(ans("Widget 7B | 8,192", "Model | Context window", value=8192),
                       p, ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    # the same quote with its own table's header is proved
    own = check_answer(ans("Widget 7B | 8,192", "Model | Max output", value=8192),
                       p, ctx(OUTPUT))
    assert outcome(own) == ("proved", None, None) and own.value == 8192


def test_a_heading_that_is_not_the_nearest_cannot_tell() -> None:
    p = page("<h2>Widget 7B</h2><h3>Limits</h3><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000 tokens", "Widget 7B"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    near = check_answer(ans("Context window: 128,000 tokens", "Limits"), p, ctx())
    assert outcome(near) == ("proved", None, None)
    assert [(s.role, s.line) for s in near.spans] == [("quote", 3), ("heading", 2)]


def test_a_quote_naming_the_sibling_only_is_no_proof() -> None:
    p = page("<p>Widget 7B Pro: 64K context window</p>", title="docs.acme.example")
    got = check_answer(ans("Widget 7B Pro: 64K context window", value=64000), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    # a title naming the model does not rescue a quote that names the sibling
    titled = page("<p>Widget 7B Pro: 64K context window</p>", title="Widget 7B")
    assert outcome(check_answer(ans("Widget 7B Pro: 64K context window"), titled, ctx())) == \
        ("failed", "no_proof", "about_model")


def test_the_other_direction_a_shorter_sibling_inside_the_name_is_excluded() -> None:
    # The model is "Widget 7B Pro"; "Widget 7B" is its sibling. The longer name is matched
    # first, so the sibling's name inside it does not count as naming the sibling.
    p = page("<p>Widget 7B Pro: context window of 64,000 tokens</p>"
             "<p>Widget 7B: context window of 32,000 tokens</p>", title="docs.acme.example")
    pro = ctx(names=("Widget 7B Pro", "widget-7b-pro"), others=("Widget 7B",))
    got = check_answer(ans("Widget 7B Pro: context window of 64,000 tokens"), p, pro)
    assert outcome(got) == ("proved", None, None) and got.value == 64000
    sibling = check_answer(ans("Widget 7B: context window of 32,000 tokens"), p, pro)
    assert outcome(sibling) == ("failed", "no_proof", "about_model")


def test_the_title_names_the_model_when_the_quote_does_not() -> None:
    body = "<p>Context window: 128,000 tokens</p>"
    got = check_answer(ans("Context window: 128,000 tokens", value=999), page(body), ctx())
    assert outcome(got) == ("proved", None, None)
    assert got.value == 128000  # code's reading stands, not the reader's
    assert got.rule == "tokens@1"
    untitled = check_answer(ans("Context window: 128,000 tokens"),
                            page(body, title="docs.acme.example"), ctx())
    assert outcome(untitled) == ("failed", "no_proof", "about_model")


def test_a_value_out_of_range_is_sanity_and_carries_its_check() -> None:
    low = check_answer(ans("Context window: 500 tokens"),
                       page("<p>Context window: 500 tokens</p>"), ctx())
    assert outcome(low) == ("failed", "sanity", "range")
    assert low.value is None and low.rule == "tokens@1"
    high = check_answer(ans("Context window: 200000000 tokens"),
                        page("<p>Context window: 200000000 tokens</p>"), ctx())
    assert outcome(high) == ("failed", "sanity", "range")
    edge = check_answer(ans("Context window: 1,000 tokens"),
                        page("<p>Context window: 1,000 tokens</p>"), ctx())
    assert outcome(edge) == ("proved", None, None) and edge.value == 1000


def test_output_above_the_filed_context_window_is_a_relation_failure() -> None:
    p = page("<p>Maximum output tokens: 200,000</p><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Maximum output tokens: 200,000"), p,
                       ctx(OUTPUT, related={CONTEXT: 128000}))
    assert outcome(got) == ("failed", "sanity", "relation")
    fits = check_answer(ans("Maximum output tokens: 200,000"), p,
                        ctx(OUTPUT, related={CONTEXT: 256000}))
    assert outcome(fits) == ("proved", None, None) and fits.value == 200000
    # the relation is checked from its other side too
    window = check_answer(ans("Context window: 128,000 tokens"), p,
                          ctx(CONTEXT, related={OUTPUT: 200000}))
    assert outcome(window) == ("failed", "sanity", "relation")


def _read_iso_day(line, quote, header_cell, spec, context):
    days = re.findall(r"\d{4}-\d{2}-\d{2}", quote)
    return ("value", days[0]) if len(days) == 1 else ("no_proof", None)


def test_a_date_after_today_is_sanity_future(monkeypatch) -> None:
    # a stand-in rule reads one ISO day, so the sanity step is tested apart from date@1.
    stand_in = Rule(about=lambda quote, header_cell, spec: "released" in fold(quote),
                    read=_read_iso_day)
    monkeypatch.setattr(proof, "RULES", {**proof.RULES, "date@1": stand_in})
    p = page("<p>Widget 7B released 2027-01-15</p><p>Widget 7B released 2014-05-01</p>"
             "<p>Widget 7B released 2026-11-01</p>")
    future = check_answer(ans("Widget 7B released 2027-01-15"), p, ctx(RELEASE))
    assert outcome(future) == ("failed", "sanity", "future") and future.value is None
    early = check_answer(ans("Widget 7B released 2014-05-01"), p, ctx(RELEASE))
    assert outcome(early) == ("failed", "sanity", "range")
    good = check_answer(ans("Widget 7B released 2026-11-01"), p, ctx(RELEASE))
    assert outcome(good) == ("proved", None, None) and good.value == "2026-11-01"


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (tuple, list)):
        return [s for v in value for s in _strings(v)]
    if dataclasses.is_dataclass(value):
        return [s for f in dataclasses.fields(value) for s in _strings(getattr(value, f.name))]
    return []


@pytest.mark.parametrize("keeps_copies", [True, False])
def test_spans_hold_line_numbers_and_lengths_never_words(keeps_copies: bool) -> None:
    p = page(SPEC_TABLE)
    quote = "Widget 7B | 128,000"
    results = [
        check_answer(ans(quote, "Model | Context window | Max output", "Limits"), p,
                     ctx(keeps_copies=keeps_copies)),                       # proved
        check_answer(ans(quote, "Model | Context window | Max output"), p,
                     ctx(OUTPUT, keeps_copies=keeps_copies)),               # failed: about_fact
        check_answer(ans(quote, "Widget 7B"), p, ctx(keeps_copies=keeps_copies)),  # bound
    ]
    assert [r.status for r in results] == ["proved", "failed", "failed"]
    words = {quote, fold(quote), "Model | Context window | Max output", "Limits", "Widget 7B"}
    for got in results:
        held = _strings(got)
        assert not any(w in s or fold(w) in s for w in words for s in held), held
        assert all(isinstance(s, Span) for s in got.spans)
    assert [(s.role, s.line, s.length) for s in results[0].spans] == [
        ("quote", 4, len(fold(quote))),
        ("header", 3, len("model | context window | max output")),
        ("heading", 2, len("limits")),
    ]
    assert results[1].value is None and results[2].value is None


def test_a_page_we_may_not_copy_gives_spans_with_no_hash(monkeypatch) -> None:
    p = page(SPEC_TABLE)
    a = ans("Widget 7B | 128,000", "Model | Context window | Max output", "Limits")
    kept = check_answer(a, p, ctx(keeps_copies=True))
    texts = ["Widget 7B | 128,000", "Model | Context window | Max output", "Limits"]
    assert [s.sha256 for s in kept.spans] == [
        hashlib.sha256(fold(t).encode()).hexdigest() for t in texts]

    def no_hash(text: str) -> str:
        raise AssertionError("a span of a cite-only page was hashed")

    monkeypatch.setattr(proof, "_span_hash", no_hash)
    cite_only = check_answer(a, p, ctx(keeps_copies=False))
    assert outcome(cite_only) == ("proved", None, None)
    assert [s.sha256 for s in cite_only.spans] == [None, None, None]
    assert [(s.role, s.line, s.length) for s in cite_only.spans] == \
        [(s.role, s.line, s.length) for s in kept.spans]


# ── the rest of each step ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [
    Answer(128000, (), None),                         # quote not a string
    Answer("Context window: 128,000 tokens", ["Limits"], None),   # support not a tuple
    Answer("Context window: 128,000 tokens", (3,), None),          # support not strings
    Answer("Context window: 128,000 tokens", (), {1, 2}),          # value not JSON
    Answer("Context window: 128,000 tokens", (), float("nan")),    # value not JSON
    Answer("", (), None),                             # empty quote
    Answer("   ", (), None),                          # a quote of nothing but space
    Answer("x" * 301, (), None),                      # over 300 characters
    Answer("Context window: 128,000 tokens", ("Limits", "Widget 7B", "Limits"), None),
    Answer(None, ("Limits",), None),                  # support with no quote is not silence
    {"quote": "Context window: 128,000 tokens", "support": [], "value": None},
    None,
])
def test_a_malformed_answer_is_no_proof_answer(answer) -> None:
    p = page("<h3>Limits</h3><p>Context window: 128,000 tokens</p>")
    got = check_answer(answer, p, ctx())
    assert got == Checked("failed", "no_proof", "answer", None, None, ())


def test_a_quote_of_exactly_300_characters_is_an_answer() -> None:
    quote = "Context window: 128,000 tokens. " + "the " * 66 + "its."  # words the gate knows
    assert len(quote) == 300
    got = check_answer(ans(quote), page(f"<p>{quote}</p>"), ctx())
    assert outcome(got) == ("proved", None, None)


def test_a_support_line_not_on_the_page_is_no_proof() -> None:
    p = page("<h3>Limits</h3><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000 tokens", "Specifications"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "on_page")
    assert [(s.role, s.line) for s in got.spans] == [("quote", 2)]
    # a support line must be a whole line, not part of one
    part = check_answer(ans("Context window: 128,000 tokens", "Limit"), p, ctx())
    assert outcome(part) == ("failed", "no_proof", "on_page")


def test_a_quote_beyond_what_the_reader_was_shown_is_no_proof(monkeypatch) -> None:
    monkeypatch.setattr(proof, "MAX_PAGE_CHARS", 60)
    p = page("<p>Some words that fill the shown page.</p><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000 tokens"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "on_page")


def test_a_quote_on_a_header_line_cannot_tell() -> None:
    # Chosen: a header row labels columns and never carries a value, even when the quote
    # is the whole header line.
    p = page("<table><tr><th>Context window</th><th>128,000 tokens</th></tr></table>")
    assert p.lines[0].kind == "header"
    got = check_answer(ans("Context window | 128,000 tokens"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    assert [(s.role, s.line) for s in got.spans] == [("quote", 1)]


def test_a_row_quote_without_its_tables_header_cannot_tell() -> None:
    # Chosen: when the quote's table has a header row, the header must be given in support.
    p = page(SPEC_TABLE)
    got = check_answer(ans("Widget 7B | 128,000"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    # a table with no header row has no header to give
    bare = page("<table><tr><td>Context window</td><td>128,000 tokens</td></tr></table>")
    assert outcome(check_answer(ans("Context window | 128,000 tokens"), bare, ctx())) == \
        ("proved", None, None)


def test_a_support_line_given_twice_cannot_tell() -> None:
    p = page(SPEC_TABLE)
    header = "Model | Context window | Max output"
    got = check_answer(ans("Widget 7B | 128,000", header, header), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    heading = page("<h3>Limits</h3><p>Context window: 128,000 tokens</p>")
    twice = check_answer(ans("Context window: 128,000 tokens", "Limits", "Limits"), heading, ctx())
    assert outcome(twice) == ("failed", "cannot_tell", "bound")
    assert [(s.role, s.line) for s in twice.spans] == [("quote", 2), ("heading", 1)]


def test_the_header_cell_of_the_values_column_decides_the_fact() -> None:
    p = page(SPEC_TABLE)
    header = "Model | Context window | Max output"
    window = check_answer(ans("Widget 7B | 128,000", header), p, ctx())
    assert outcome(window) == ("proved", None, None) and window.value == 128000
    # the maximum output's column is the one whose header holds its label (A12); this quote
    # has no words in it, so nothing is read
    output = check_answer(ans("Widget 7B | 128,000", header), p, ctx(OUTPUT))
    assert outcome(output) == ("failed", "no_proof", "read")
    assert output.rule == "tokens@1"
    # the value is read from the cell under the bound header, not from the whole quote
    last = check_answer(ans("128,000 | 8,192", header), p, ctx(OUTPUT))
    assert outcome(last) == ("proved", None, None) and last.value == 8192


def test_a_header_whose_cells_do_not_line_up_cannot_tell() -> None:
    p = page("<table><tr><th>Context window</th></tr>"
             "<tr><td>Widget 7B</td><td>128,000</td></tr></table>")
    got = check_answer(ans("Widget 7B | 128,000", "Context window"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")


def test_a_heading_naming_the_sibling_is_no_proof() -> None:
    p = page("<h2>Widget 7B Pro</h2><p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000 tokens", "Widget 7B Pro"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_bound_heading_names_the_model() -> None:
    p = page("<h2>Widget 7B</h2><p>Context window: 128,000 tokens</p>", title="docs.acme.example")
    got = check_answer(ans("Context window: 128,000 tokens", "Widget 7B"), p, ctx())
    assert outcome(got) == ("proved", None, None)


def test_words_without_the_facts_label_are_no_proof() -> None:
    p = page("<p>Widget 7B handles 128,000 tokens</p>")
    got = check_answer(ans("Widget 7B handles 128,000 tokens"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_fact")


def test_two_readings_cannot_tell_and_none_is_no_proof() -> None:
    p = page("<p>Context window: 128,000 or 256,000 tokens</p><p>Context window: very large</p>")
    two = check_answer(ans("Context window: 128,000 or 256,000 tokens"), p, ctx())
    assert outcome(two) == ("failed", "cannot_tell", "read")
    none = check_answer(ans("Context window: very large"), p, ctx())
    assert outcome(none) == ("failed", "no_proof", "read")
    # the digits of a model name are not a number of tokens
    named = page("<p>Widget 7B context window: 128,000 tokens</p>")
    got = check_answer(ans("Widget 7B context window: 128,000 tokens"), named, ctx())
    assert outcome(got) == ("proved", None, None) and got.value == 128000


def test_a_facet_whose_rule_is_not_built_yet_does_not_raise(monkeypatch) -> None:
    # every rule is built; the branch is kept for a rule named before its code exists.
    assert "yes_no@1" in proof.RULES  # so the patch below is what takes it away
    monkeypatch.setattr(proof, "RULES", {k: v for k, v in proof.RULES.items() if k != "yes_no@1"})
    p = page("<p>Widget 7B supports streaming.</p>")
    got = check_answer(ans("Widget 7B supports streaming.", value=True), p,
                       ctx("feature.streaming"))
    assert got == Checked("failed", "no_proof", "about_fact", None, None, got.spans)
    assert [(s.role, s.line) for s in got.spans] == [("quote", 1)]
    # steps 0 to 2 still decide first
    assert outcome(check_answer(ans("absent words", value=True), p,
                                ctx("feature.streaming"))) == ("failed", "no_proof", "on_page")


def test_the_registry_is_read_from_the_argument(monkeypatch) -> None:
    from decision import registry as reg
    used = reg.default()

    def refuse():
        raise AssertionError("the default registry was read")

    monkeypatch.setattr(reg, "default", refuse)
    got = check_answer(ans("Context window: 128,000 tokens"),
                       page("<p>Context window: 128,000 tokens</p>"), ctx(), registry=used)
    assert outcome(got) == ("proved", None, None)


def test_the_vocabulary_of_results() -> None:
    assert proof.MAX_QUOTE_CHARS == 300 and proof.MAX_SUPPORT == 2
    assert proof.STATUSES == ("proved", "silent", "failed")
    assert proof.REASONS == ("no_proof", "cannot_tell", "sanity")
    assert proof.CHECKS == ("answer", "on_page", "bound", "about_fact", "about_model", "read",
                            "range", "future", "relation")
    assert set(proof.RULES) == set(PROOF_TYPE_RULES)  # the four rules
    assert proof.VARIANT_WORDS == (
        "mini", "pro", "max", "plus", "lite", "turbo", "nano", "micro", "small", "medium", "large",
        "xl", "ultra", "flash", "fast", "instruct", "chat", "vision", "preview", "embed",
        "embedding", "code", "coder", "thinking", "reasoning", "base", "air", "distilled", "exp",
        "experimental", "beta", "alpha", "next", "edge")


# ── A4 to A9 ────────────────────────────────────────────────────────────────────────────

CUT_TABLE = ("<table><tr><th>Model</th><th>Context window</th></tr>"
             "<tr><td>Widget 7B</td><td>1,128,000</td></tr></table>")


@pytest.mark.parametrize("quote, support, body", [
    ("Context window: 1,000", (), "<p>Context window: 1,000,000 tokens</p>"),
    ("Context window: 3276", (), "<p>Context window: 32768 tokens</p>"),
    ("128,000", ("Model | Context window",), CUT_TABLE),
    ("Widget 7B | 1,128", ("Model | Context window",), CUT_TABLE),
    ("Context window: 128,000", (), "<p>Context window: 128,000x2 tokens</p>"),
    ("ontext window: 128,000 tokens", (), "<p>Context window: 128,000 tokens</p>"),
])
def test_a_quote_that_cuts_a_number_is_no_proof(quote, support, body) -> None:
    got = check_answer(ans(quote, *support), page(body), ctx())
    assert outcome(got) == ("failed", "no_proof", "on_page")
    assert got.value is None


@pytest.mark.parametrize("line", ["Context window: 2,000 K tokens",
                                  "Context window: 1,000 thousand tokens"])
def test_a_scale_word_after_the_number_is_never_read_as_plain(line: str) -> None:
    got = check_answer(ans(line), page(f"<p>{line}</p>"), ctx())
    assert outcome(got) == ("failed", "cannot_tell", "read")
    # an abbreviation joined to its number is read decimal under R1, never as plain
    joined = check_answer(ans("Context window: 128K tokens"),
                          page("<p>Context window: 128K tokens</p>"), ctx())
    assert outcome(joined) == ("proved", None, None) and joined.value == 128000


def test_a_trimmed_quote_cannot_stand_without_its_label() -> None:
    sibling = page("<p>Widget 7B Pro context window: 256,000 tokens</p>")  # title names Widget 7B
    got = check_answer(ans("context window: 256,000 tokens"), sibling, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    own = page("<p>Widget 7B context window: 128,000 tokens</p>", title="docs.acme.example")
    got = check_answer(ans("128,000 tokens"), own, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_fact")  # no label of its own
    # the span describes the quote itself
    assert [(s.role, s.line, s.length) for s in got.spans] == [("quote", 1, len("128,000 tokens"))]


def test_the_nearest_heading_decides_even_when_the_reader_leaves_it_out() -> None:
    p = page("<h2>Widget 7B</h2><p>Context window: 128,000 tokens</p>"
             "<h2>Widget 7B Pro</h2><p>Context window: 256,000 tokens</p>",
             title="Widget 7B family")
    got = check_answer(ans("Context window: 256,000 tokens"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    own = check_answer(ans("Context window: 128,000 tokens"), p, ctx())
    assert outcome(own) == ("proved", None, None) and own.value == 128000


def test_a_comparison_table_reads_this_models_column() -> None:
    cmp = page("<table><tr><th>Spec</th><th>Widget 7B</th><th>Widget 7B Pro</th></tr>"
               "<tr><td>Context window</td><td>128,000</td><td>256,000</td></tr></table>",
               title="docs.acme.example")
    header = "Spec | Widget 7B | Widget 7B Pro"
    got = check_answer(ans("Context window | 128,000 | 256,000", header), cmp, ctx())
    assert outcome(got) == ("proved", None, None) and got.value == 128000
    # a quote that leaves out this model's column does not reach its value
    swapped = page("<table><tr><th>Spec</th><th>Widget 7B Pro</th><th>Widget 7B</th></tr>"
                   "<tr><td>Context window</td><td>256,000</td><td>128,000</td></tr></table>",
                   title="docs.acme.example")
    theirs = check_answer(ans("Context window | 256,000", "Spec | Widget 7B Pro | Widget 7B"),
                          swapped, ctx())
    assert outcome(theirs) == ("failed", "no_proof", "about_model")
    none_ours = page("<table><tr><th>Spec</th><th>Widget 7B Pro</th></tr>"
                     "<tr><td>Context window</td><td>256,000</td></tr></table>")
    got = check_answer(ans("Context window | 256,000", "Spec | Widget 7B Pro"), none_ours, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_value_in_the_siblings_row_is_no_proof() -> None:
    rows = page("<table><tr><th>Model</th><th>Context window</th></tr>"
                "<tr><td>Widget 7B</td><td>128,000</td></tr>"
                "<tr><td>Widget 7B Pro</td><td>256,000</td></tr></table>")
    header = "Model | Context window"
    got = check_answer(ans("256,000", header), rows, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    own = check_answer(ans("128,000", header), rows, ctx())
    assert outcome(own) == ("proved", None, None) and own.value == 128000


def test_one_sentence_naming_both_models_cannot_tell() -> None:
    line = "Unlike Widget 7B, Widget 7B Pro has a 64,000 token context window."
    got = check_answer(ans("Widget 7B Pro has a 64,000 token context window"),
                       page(f"<p>{line}</p>"), ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")


def test_a_line_that_names_two_models_cannot_tell() -> None:
    p = page("<p>Widget 7B has a 200,000 token context window. "
             "Widget 7B Pro has a 400,000 token context window.</p>")
    first = check_answer(ans("Widget 7B has a 200,000 token context window."), p, ctx())
    assert outcome(first) == ("failed", "cannot_tell", "about_model")
    second = check_answer(ans("Widget 7B Pro has a 400,000 token context window."), p, ctx())
    assert outcome(second) == ("failed", "cannot_tell", "about_model")


def test_a_sentence_that_names_no_model_takes_the_rest_of_its_line() -> None:
    p = page("<p>Widget 7B Pro is new. Its context window is 400,000 tokens.</p>")
    got = check_answer(ans("Its context window is 400,000 tokens."), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def _nested(levels: int) -> list:
    value: list = []
    inner = value
    for _ in range(levels - 1):
        inner.append([])
        inner = inner[0]
    return value


def test_a_deeply_nested_value_does_not_raise() -> None:
    p = page("<p>Context window: 128,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000 tokens", value=_nested(5000)), p, ctx())
    assert got == Checked("failed", "no_proof", "answer", None, None, ())
    assert outcome(check_answer(ans("Context window: 128,000 tokens", value=_nested(33)), p,
                                ctx())) == ("failed", "no_proof", "answer")
    assert outcome(check_answer(ans("Context window: 128,000 tokens", value=_nested(32)), p,
                                ctx())) == ("proved", None, None)


def test_a_quote_standing_twice_in_its_line_in_different_places_cannot_tell() -> None:
    p = page("<table><tr><th>Model</th><th>Context window</th><th>Max output</th></tr>"
             "<tr><td>Widget 7B</td><td>128,000</td><td>128,000</td></tr></table>")
    got = check_answer(ans("128,000", "Model | Context window | Max output"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "on_page")


# ── A10 to A15 ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("line, quote", [
    ("Widget 7B Pro (cf. Widget 7B) has a 256,000 token context window.",
     "256,000 token context window"),
    ("Widget 7B Pro (incl. Widget 7B tools) has a 256,000 token context window.",
     "256,000 token context window"),
    ("Widget 7B Pro, per Smith et al. Widget 7B notes, has 256,000 tokens context window.",
     "256,000 tokens context window"),
])
def test_a_bracket_or_an_abbreviation_never_hides_the_sibling(line: str, quote: str) -> None:
    got = check_answer(ans(quote), page(f"<p>{line}</p>"), ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")
    headed = page(f"<h2>Widget 7B Pro</h2><p>{line}</p>")
    assert outcome(check_answer(ans(quote), headed, ctx())) == \
        ("failed", "cannot_tell", "about_model")


@pytest.mark.parametrize("facet, line", [
    (OUTPUT, "Max output: 128 (K) tokens"),
    (OUTPUT, "Max output: 128 (thousand) tokens"),
    (OUTPUT, "Max output tokens: 128-thousand"),
    (OUTPUT, "Max output: 128/K tokens"),
    (CONTEXT, "Context window: 1,000 (thousand) tokens"),
    (CONTEXT, "Context window: 2,000-thousand tokens"),
    (CONTEXT, "Context window: a 2-million-token window"),
])
def test_a_scale_after_a_bracket_hyphen_or_slash_is_never_plain(facet: str, line: str) -> None:
    got = check_answer(ans(line), page(f"<p>{line}</p>"), ctx(facet))
    assert outcome(got) == ("failed", "cannot_tell", "read")


def test_a_name_that_runs_on_is_another_model() -> None:
    run_on = page("<p>Widget 7B Pro.Its context window is 256,000 tokens.</p>")
    got = check_answer(ans("Its context window is 256,000 tokens."), run_on, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    mini = "Widget 7B Mini context window: 64,000 tokens"  # Mini is in no list
    got = check_answer(ans(mini), page(f"<p>{mini}</p>"), ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    version = "Widget 7B 2.5 context window: 64,000 tokens"
    got = check_answer(ans(version), page(f"<p>{version}</p>"), ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_marker_alone_names_the_sibling() -> None:
    p = page("<p>Widget 7B is our small model. "
             "The Pro version has a 400,000 token context window.</p>")
    got = check_answer(ans("The Pro version has a 400,000 token context window."), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")
    # a lower-case marker standing alone is a plain word: step 4 passes, and the read's gate
    # (B10) refuses the words it does not know ("pro users get")
    plain = page("<p>Widget 7B: pro users get a context window of 128,000 tokens.</p>")
    got = check_answer(ans("context window of 128,000 tokens."), plain, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "read")
    # right after the name, the marker runs on into the sibling's name, whatever its case
    tip = page("<p>Widget 7B pro tip: the context window is 128,000 tokens.</p>")
    got = check_answer(ans("the context window is 128,000 tokens."), tip, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_contrast_word_before_the_name_cannot_tell() -> None:
    line = "Unlike Widget 7B, it has a 256,000 token context window."
    got = check_answer(ans(line), page(f"<p>{line}</p>"), ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")
    for line in ["It has a larger context window of 256,000 tokens than Widget 7B.",
                 "In contrast to Widget 7B it has a context window of 256,000 tokens."]:
        got = check_answer(ans(line), page(f"<p>{line}</p>"), ctx())
        assert outcome(got) == ("failed", "cannot_tell", "about_model"), line


def test_the_rows_first_cell_and_the_header_cell_are_read_together() -> None:
    p = page("<table><tr><th>Spec</th><th>Widget 7B</th></tr>"
             "<tr><td>Widget 7B Pro context window</td><td>256,000</td></tr></table>")
    got = check_answer(ans("Widget 7B Pro context window | 256,000", "Spec | Widget 7B"), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")


def test_a_whole_row_with_two_value_cells_cannot_tell() -> None:
    p = page("<table><tr><th>Feature</th><th>Value</th><th>Output limit</th></tr>"
             "<tr><td>Context window</td><td>128,000</td><td>8,192</td></tr></table>")
    header = "Feature | Value | Output limit"
    got = check_answer(ans("Context window | 128,000 | 8,192", header), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    two = check_answer(ans("Context window | 128,000", header), p, ctx())
    assert outcome(two) == ("proved", None, None) and two.value == 128000


def test_the_text_around_a_quote_only_refuses() -> None:
    more = page("<p>Context window: 128,000 or 200,000 tokens</p>")
    got = check_answer(ans("Context window: 128,000"), more, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "read")
    p = page("<p>Widget 7B context window: 128,000 tokens</p>")
    assert outcome(check_answer(ans(":"), p, ctx())) == ("failed", "no_proof", "about_fact")
    assert outcome(check_answer(ans(",000 tokens"), p, ctx())) == ("failed", "no_proof", "on_page")
    # the quote alone reads the value; the whole line agrees, so it stands
    agreed = check_answer(ans("context window: 128,000"), p, ctx())
    assert outcome(agreed) == ("proved", None, None) and agreed.value == 128000
    # a unit in the line that the quote leaves out refuses it
    scaled = page("<p>Widget 7B context window: 128,000 K tokens</p>")
    assert outcome(check_answer(ans("context window: 128,000"), scaled, ctx())) == \
        ("failed", "cannot_tell", "read")


# ── A17 to A21 ──────────────────────────────────────────────────────────────────────────

FAMILY = "Widget 7B family - docs.acme.example"


def table(*rows, header=None) -> str:
    head = "" if header is None else "<tr>" + "".join(f"<th>{c}</th>" for c in header) + "</tr>"
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table>{head}{body}</table>"


@pytest.mark.parametrize("heading", ["Widget 7B-Mini", "Widget 7B_mini", "Widget 7B.2",
                                     "Widget 7B-2.5", "Widget 7B-Instruct", "widget-7b-mini",
                                     "Widget 7BPro", "Super-Widget 7B"])
def test_a_name_joined_to_more_is_another_model(heading: str) -> None:
    p = page(f"<h2>{heading}</h2><p>Context window: 64,000 tokens</p>", title=FAMILY)
    got = check_answer(ans("Context window: 64,000 tokens"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_name_joined_to_more_in_a_table_or_an_id() -> None:
    rows = page(table(["Widget 7B-Mini", "64,000"], header=["Model", "Context window"]),
                title=FAMILY)
    got = check_answer(ans("Widget 7B-Mini | 64,000", "Model | Context window"), rows, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    cmp = page(table(["Context window", "64,000"], header=["Spec", "Widget 7B-Mini"]),
               title=FAMILY)
    got = check_answer(ans("Context window | 64,000", "Spec | Widget 7B-Mini"), cmp, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    spark = "Widget Spark-Mini context window: 64,000 tokens"
    got = check_answer(ans(spark), page(f"<p>{spark}</p>", title="Widget Spark docs"),
                       ctx(names=("Widget Spark",), others=("Widget Spark Pro",)))
    assert outcome(got) == ("failed", "no_proof", "about_model")
    # an id after its owner is this model's only when the whole id is listed (D18)
    own = "acme/widget-7b context window: 128,000 tokens"
    got = check_answer(ans(own), page(f"<p>{own}</p>", title=FAMILY), ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")
    got = check_answer(ans(own), page(f"<p>{own}</p>", title=FAMILY),
                       ctx(names=NAMES + ("acme/widget-7b",)))
    assert outcome(got) == ("proved", None, None) and got.value == 128000
    pro = "acme/widget-7b-pro context window: 256,000 tokens"
    got = check_answer(ans(pro), page(f"<p>{pro}</p>", title=FAMILY), ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")


def test_a_unit_in_another_cell_refuses() -> None:
    unit = page(table(["Widget 7B", "128", "K tokens"], header=["Model", "Max output", "Unit"]),
                title=FAMILY)
    for quote in ["Widget 7B | 128 | K tokens", "Widget 7B | 128"]:
        got = check_answer(ans(quote, "Model | Max output | Unit"), unit, ctx(OUTPUT))
        assert outcome(got) == ("failed", "cannot_tell", "read"), quote
    in_header = page(table(["Widget 7B", "128"], header=["Model", "Max output (K tokens)"]),
                     title=FAMILY)
    got = check_answer(ans("Widget 7B | 128", "Model | Max output (K tokens)"), in_header,
                       ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "read")
    in_label = page(table(["Max output (K tokens)", "128"], header=["Feature", "Value"]),
                    title=FAMILY)
    got = check_answer(ans("Max output (K tokens) | 128", "Feature | Value"), in_label,
                       ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "read")
    notes = page(table(["Widget 7B", "8,192", "Preview"], header=["Model", "Max output", "Notes"]),
                 title=FAMILY)
    got = check_answer(ans("Widget 7B | 8,192 | Preview", "Model | Max output | Notes"), notes,
                       ctx(OUTPUT))
    assert outcome(got) == ("proved", None, None) and got.value == 8192


def test_a_lower_case_marker_before_a_model_noun_names_the_sibling() -> None:
    p = page("<p>Widget 7B is our small model. "
             "The pro version has a 400,000 token context window.</p>", title=FAMILY)
    got = check_answer(ans("The pro version has a 400,000 token context window."), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "about_model")


def test_a_word_that_points_at_another_model_cannot_tell() -> None:
    quote = "Its successor has a context window of 400,000 tokens."
    same = page(f"<p>Widget 7B is retiring. {quote}</p>", title=FAMILY)
    assert outcome(check_answer(ans(quote), same, ctx())) == \
        ("failed", "cannot_tell", "about_model")
    alone = page(f"<p>Widget 7B is retiring.</p><p>{quote}</p>", title=FAMILY)
    assert outcome(check_answer(ans(quote), alone, ctx())) == \
        ("failed", "cannot_tell", "about_model")
    whole = "Widget 7B's successor has a 400,000 token context window."
    assert outcome(check_answer(ans(whole), page(f"<p>{whole}</p>", title=FAMILY), ctx())) == \
        ("failed", "cannot_tell", "about_model")
    # in one place, a word that points at another model outranks a sibling's name (A22)
    larger = page("<p>Widget 7B Pro is the larger model. "
                  "Its context window is 400,000 tokens.</p>")
    assert outcome(check_answer(ans("Its context window is 400,000 tokens."), larger, ctx())) == \
        ("failed", "cannot_tell", "about_model")


@pytest.mark.parametrize("body, quote, support, expected", [
    ("<h2>Models</h2><p><b>Widget 7B Pro</b></p><ul><li>Context window: 256,000 tokens</li></ul>",
     "Context window: 256,000 tokens", (), ("failed", "cannot_tell", "about_model")),
    ("<h2>Widget 7B</h2><p>Widget 7B Pro</p><p>Context window: 256,000 tokens</p>",
     "Context window: 256,000 tokens", (), ("failed", "cannot_tell", "about_model")),
    ("<h2>Widget 7B Pro</h2><h3>Limits</h3><p>Context window: 256,000 tokens</p>",
     "Context window: 256,000 tokens", (), ("failed", "no_proof", "about_model")),
    ("<h1>Widget 7B</h1><h2>Compare with Widget 7B Pro</h2><p>Faster.</p><h2>Limits</h2>"
     "<p>Context window: 128,000 tokens</p>",
     "Context window: 128,000 tokens", (), ("proved", None, None)),
    ("<h2>Models</h2><p><b>Widget 7B</b></p><ul><li>Context window: 128,000 tokens</li></ul>",
     "Context window: 128,000 tokens", (), ("proved", None, None)),
    (table(["Widget 7B Pro"], ["Context window", "256,000"], header=["Spec", "Value"]),
     "Context window | 256,000", ("Spec | Value",), ("failed", "cannot_tell", "about_model")),
    ("<table><caption>Widget 7B Pro</caption><tr><th>Spec</th><th>Value</th></tr>"
     "<tr><td>Context window</td><td>256,000</td></tr></table>",
     "Context window | 256,000", ("Spec | Value",), ("failed", "cannot_tell", "about_model")),
    (table(["Released", "2026", "2026"], ["Context window", "128,000", "256,000"],
           header=["Spec", "Widget 7B", "Widget 7B Pro"]),
     "Context window | 128,000 | 256,000", ("Spec | Widget 7B | Widget 7B Pro",),
     ("proved", None, None)),
])
def test_the_place_above_is_the_lead_line_and_the_naming_heading(body, quote, support,
                                                                  expected) -> None:
    got = check_answer(ans(quote, *support), page(body, title=FAMILY), ctx())
    assert outcome(got) == expected
    if expected[0] == "proved":
        assert got.value == 128000


def test_a_table_without_a_header_row_is_read_by_its_first_row() -> None:
    p = page(table(["Spec", "Widget 7B Pro", "Widget 7B"],
                   ["Context window", "256,000", "128,000"]), title=FAMILY)
    got = check_answer(ans("Context window | 256,000"), p, ctx())
    assert outcome(got) == ("failed", "no_proof", "about_model")
    whole = check_answer(ans("Context window | 256,000 | 128,000"), p, ctx())
    assert outcome(whole) == ("proved", None, None) and whole.value == 128000


@pytest.mark.parametrize("keeps", ["no", 1, "yes", [True]])
def test_the_hash_needs_keeps_copies_to_be_true(keeps) -> None:
    p = page(SPEC_TABLE)
    a = ans("Widget 7B | 128,000", "Model | Context window | Max output", "Limits")
    got = check_answer(a, p, ctx(keeps_copies=keeps))
    assert len(got.spans) == 3 and all(s.sha256 is None for s in got.spans)


# ── A23 and A24 ─────────────────────────────────────────────────────────────────────────

MODELS = "Models - docs.acme.example"  # a title that names no model


@pytest.mark.parametrize("body, quote, support, expected", [
    # the row above is another model's row: a neighbour, not a container
    (table(["Widget 7B", "128,000"], ["Gizmo 3", "256,000"], header=["Model", "Context window"]),
     "Gizmo 3 | 256,000", ("Model | Context window",), ("failed", "no_proof", "about_model")),
    (table(["Widget 7B", "128,000"], ["Enterprise", "256,000"],
           header=["Model", "Context window"]),
     "Enterprise | 256,000", ("Model | Context window",), ("failed", "no_proof", "about_model")),
    ("<p>Widget 7B is our small model.</p>"
     "<p>Our flagship has a context window of 256,000 tokens.</p>",
     "Our flagship has a context window of 256,000 tokens.", (),
     ("failed", "no_proof", "about_model")),
    ("<p>Widget 7B costs less.</p><p>For the enterprise plan:</p>"
     "<p>Context window: 256,000 tokens</p>",
     "Context window: 256,000 tokens", (), ("failed", "no_proof", "about_model")),
    # a true value, refused by design: nothing but a neighbour names the model
    ("<h2>Models</h2><p><b>Widget 7B</b></p><ul><li>Context window: 128,000 tokens</li></ul>",
     "Context window: 128,000 tokens", (), ("failed", "no_proof", "about_model")),
    # the quote's own row names the model
    (table(["Widget 7B Pro", "256,000"], ["Widget 7B", "128,000"],
           header=["Model", "Context window"]),
     "Widget 7B | 128,000", ("Model | Context window",), ("proved", None, None)),
])
def test_a_line_above_may_refuse_but_never_names_this_model(body, quote, support,
                                                            expected) -> None:
    got = check_answer(ans(quote, *support), page(body, title=MODELS), ctx())
    assert outcome(got) == expected
    if expected[0] == "proved":
        assert got.value == 128000


def test_a_row_with_no_value_column_asks_its_cells_without_a_digit() -> None:
    scaled = table(["Max output (K tokens)", "128"])
    got = check_answer(ans("Max output (K tokens) | 128"), page(scaled, title=FAMILY),
                       ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "read")
    headed = page("<h2>Widget 7B</h2>" + scaled, title=MODELS)
    got = check_answer(ans("Max output (K tokens) | 128"), headed, ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "read")
    plain = page(table(["Max output", "8,192 tokens"]), title=FAMILY)
    got = check_answer(ans("Max output | 8,192 tokens"), plain, ctx(OUTPUT))
    assert outcome(got) == ("proved", None, None) and got.value == 8192
    unit = page(table(["Max output", "128", "K tokens"]), title=FAMILY)
    got = check_answer(ans("Max output | 128"), unit, ctx(OUTPUT))
    assert outcome(got) == ("failed", "cannot_tell", "read")


# ── what stands beside or above the value (D1 to D18) ────────────────────────────────────
#
# Each rule here may only refuse. Each test gives inputs the rule refuses and, beside them,
# true inputs that prove.

STREAMING = "feature.streaming"
BATCH = "feature.batch"
EFFORT = "feature.effort_controls"
INPUT = "model.input_modalities"
ABOUT_OTHER = ("failed", "no_proof", "about_model")
ABOUT_BOTH = ("failed", "cannot_tell", "about_model")
READ = ("failed", "cannot_tell", "read")
WINDOW = "Context window: 128,000 tokens"
BIGGER = "Context window: 256,000 tokens"


def checked(body: str, quote: str, *support: str, facet: str = CONTEXT, title: str = FAMILY,
            **kw) -> Checked:
    return check_answer(ans(quote, *support), page(body, title=title), ctx(facet, **kw))


def proves(got: Checked, value) -> bool:
    return outcome(got) == ("proved", None, None) and got.value == value


def test_d1_the_first_cell_under_a_subject_word_is_the_rows_subject() -> None:
    head = ["Model", "Context window"]
    for first in ("Gizmo 3", "Enterprise", "Extended"):
        body = table(["Widget 7B", "128,000"], [first, "256,000"], header=head)
        for quote in (f"{first} | 256,000", "256,000"):
            assert outcome(checked(body, quote, "Model | Context window")) == ABOUT_OTHER, quote
    body = table(["Widget 7B", "128,000"], ["Enterprise", "256,000"], header=head)
    assert proves(checked(body, "Widget 7B | 128,000", "Model | Context window"), 128000)
    assert proves(checked(body, "128,000", "Model | Context window"), 128000)
    for word in ("Name", "Variant", "Version", "Tier", "Plan", "Edition", "Models"):
        tiers = table(["Free", "8,000"], header=[word, "Context window"])
        assert outcome(checked(tiers, "Free | 8,000", f"{word} | Context window")) == \
            ABOUT_OTHER, word
    # a first cell that is the fact's label, under a header that names no subject
    spec = table(["Context window", "128,000"], header=["Spec", "Value"])
    assert proves(checked(spec, "Context window | 128,000", "Spec | Value"), 128000)


def test_d2_a_name_in_no_list_is_another_model() -> None:
    for quote, facet in [("Gizmo 3 has a context window of 256,000 tokens.", CONTEXT),
                         ("Widget 9X context window: 256,000 tokens", CONTEXT),
                         ("Gizmo-3 context window: 256,000 tokens", CONTEXT),
                         ("Gizmo 3 was launched on March 3, 2025.", RELEASE),
                         ("Gizmo 3 released June 5, 2025", RELEASE)]:
        got = checked(f"<h1>Widget 7B</h1><p>Widget 7B is small.</p><p>{quote}</p>", quote,
                      facet=facet)
        assert outcome(got) == ABOUT_OTHER, quote
    both = "Widget 7B and Gizmo 3 have a context window of 128,000 tokens."
    assert outcome(checked(f"<p>{both}</p>", both)) == ABOUT_BOTH
    row = table(["Gizmo 3", "Context window", "256,000"])
    assert outcome(checked(row, "Context window | 256,000")) == ABOUT_OTHER
    # a label and its number, a month and a word that never begins a name are no names
    assert proves(checked("<p>Max Output 8,192 tokens</p>", "Max Output 8,192 tokens",
                          facet=OUTPUT), 8192)
    assert proves(checked("<p>Input Context 128K</p>", "Input Context 128K"), 128000)
    assert proves(checked("<p>Released March 5, 2026</p>", "Released March 5, 2026",
                          facet=RELEASE), "2026-03-05")
    assert proof._unlisted_name("See Table 2, Step 3 and Section 4.1 of Part 2", ctx()) is False
    assert proof._unlisted_name("Sep 17: Widget 7B released", ctx()) is False
    assert proof._unlisted_name("Compare it with Gizmo 3.", ctx()) is True
    assert proof._unlisted_name("Compare it with Gizmo 3.", ctx(others=("Gizmo 3",))) is False
    # an unlisted name in a heading between the naming place and the value: D22 (b) refuses
    # the heading for its unknown words, as it does "For Gizmo 3:"
    under = f"<h2>Widget 7B</h2><h3>Next to Gizmo 3</h3><p>{WINDOW}</p>"
    assert outcome(checked(under, WINDOW)) == ABOUT_BOTH


def test_d3_another_models_name_joined_to_more_or_as_an_id() -> None:
    for heading in ("Gizmo 3-Mini", "Super-Gizmo 3", "Gizmo 3.5", "acme/gizmo-3"):
        got = checked(f"<h2>{heading}</h2><p>Context window: 64,000 tokens</p>",
                      "Context window: 64,000 tokens", others=("Gizmo 3",))
        assert outcome(got) == ABOUT_OTHER, heading
    for line in ("acme/gizmo-spark context window: 64,000 tokens",
                 "gizmo-spark context window: 64,000 tokens",
                 "Gizmo Spark-Mini context window: 64,000 tokens"):
        got = checked(f"<p>{line}</p>", line, others=("Gizmo Spark",))
        assert outcome(got) == ABOUT_OTHER, line
    under = "<h2>Widget 7B</h2><p>Context window: 64,000 tokens</p>"
    assert proves(checked(under, "Context window: 64,000 tokens", others=("Gizmo 3",)), 64000)


def test_d4_more_ways_a_name_is_joined_to_more() -> None:
    for heading in ("Widget 7B+", "widget-7b/mini", "Widget 7B (mini)", "Widget 7B (base)",
                    "Widget 7B (Preview)", "Widget 7B [Pro]", "Widget 7B (v2)"):
        got = checked(f"<h2>{heading}</h2><p>Context window: 64,000 tokens</p>",
                      "Context window: 64,000 tokens")
        assert outcome(got) == ABOUT_OTHER, heading
    line = "Widget 7B+ context window: 64,000 tokens"
    assert outcome(checked(f"<p>{line}</p>", line)) == ABOUT_OTHER
    # a bracket that opens with anything else joins nothing
    plain = f"<h2>Widget 7B (128K context)</h2><p>{WINDOW}</p>"
    assert proves(checked(plain, WINDOW), 128000)


@pytest.mark.parametrize("quote", [
    "Our flagship has a context window of 256,000 tokens.",
    "Its big brother has a context window of 256,000 tokens.",
    "Its bigger brother has a context window of 256,000 tokens.",
    "Its little brother has a context window of 256,000 tokens.",
    "The follow-up has a context window of 256,000 tokens.",
    "The follow up has a context window of 256,000 tokens.",
    "The newer model has a context window of 256,000 tokens.",
    "The older model has a context window of 256,000 tokens.",
])
def test_d5_more_words_that_point_at_another_model(quote: str) -> None:
    body = f"<p>Widget 7B is our small model.</p><p>{quote}</p>"
    assert outcome(checked(body, quote)) == ABOUT_BOTH
    # where nothing but a neighbour names this model, the result stays no proof (A23)
    assert outcome(checked(body, quote, title=MODELS)) == ABOUT_OTHER
    same = "It has a context window of 128,000 tokens."
    assert proves(checked(f"<p>Widget 7B is our small model.</p><p>{same}</p>", same), 128000)


def test_d6_a_siblings_marker_near_a_model_noun() -> None:
    quote = "The pro and mini versions have a 400,000 token context window."
    one = f"<p>Widget 7B is our small model. {quote}</p>"
    assert outcome(checked(one, quote)) == ABOUT_BOTH
    apart = f"<p>Widget 7B is our small model.</p><p>{quote}</p>"
    assert outcome(checked(apart, quote)) == ABOUT_OTHER
    tier = "The pro-tier context window is 400,000 tokens."
    assert outcome(checked(f"<p>{tier}</p>", tier)) == ABOUT_OTHER
    for text, other in [("the pro and mini versions", True), ("the pro-tier limits", True),
                        ("our pro or max models", True), ("a pro of the newest model", False),
                        ("the pro, and every model", False), ("a pro at long documents", False),
                        ("a pro. The model is small", False), ("pro | every model", False)]:
        assert proof._naming(text, ctx())[1] is other, text
    # a row names a model exactly when one of its cells does: the first row of a table with no
    # header line is read as a header only then
    first = table(["plan", "pro", "edition"], ["Context window", "128,000", ""])
    assert proves(checked(first, "Context window | 128,000"), 128000)


def test_d7_a_qualifier_before_a_qualified_noun() -> None:
    plan = f"<p>Widget 7B costs less.</p><p>For the enterprise plan:</p><p>{BIGGER}</p>"
    assert outcome(checked(plan, BIGGER)) == ABOUT_BOTH
    assert outcome(checked(plan, BIGGER, title=MODELS)) == ABOUT_OTHER  # as before (A23)
    for above in ("<p>Larger variant</p>", "<h3>Enterprise edition</h3>", "<h3>Free tier</h3>",
                  "<p>Long-context version</p>"):
        assert outcome(checked(f"<h2>Widget 7B</h2>{above}<p>{BIGGER}</p>", BIGGER)) == \
            ABOUT_BOTH, above
    line = "Widget 7B enterprise tier context window: 256,000 tokens"
    assert outcome(checked(f"<p>{line}</p>", line)) == ABOUT_BOTH
    # in a heading the name joined to "enterprise" is another model's name (D19)
    assert outcome(checked(f"<h2>Widget 7B enterprise edition</h2><p>{BIGGER}</p>", BIGGER,
                           title=MODELS)) == ABOUT_OTHER
    # a neutral word before the noun, and "model", which is no qualified noun
    for above in ("<h3>The current version</h3>", "<p>Our small model.</p>",
                  "<p>The same limits on every plan.</p>"):
        assert proves(checked(f"<h2>Widget 7B</h2>{above}<p>{WINDOW}</p>", WINDOW), 128000), above


def test_d8_what_is_read_above_the_quote_only_to_refuse() -> None:
    # (a) the nearest line above, whether or not it names a model
    line = f"<h2>Widget 7B</h2><p>Its successor:</p><p>{BIGGER}</p>"
    assert outcome(checked(line, BIGGER)) == ABOUT_BOTH
    over = "<h2>Widget 7B</h2><p>Its successor:</p>" + \
        table(["Context window", "256,000"], header=["Spec", "Value"])
    assert outcome(checked(over, "Context window | 256,000", "Spec | Value")) == ABOUT_BOTH
    # (b) a heading between the quote and the naming heading
    heading = f"<h1>Widget 7B</h1><h2>The successor</h2><p>{BIGGER}</p>"
    assert outcome(checked(heading, BIGGER)) == ABOUT_BOTH
    # (c) a line that names a model in the opening text of a section above
    opening = f"<h2>Widget 7B</h2><p>Widget 7B Pro</p><h3>Limits</h3><p>{BIGGER}</p>"
    assert outcome(checked(opening, BIGGER)) == ABOUT_BOTH
    top = f"<p>Widget 7B Pro</p><h3>Limits</h3><p>{BIGGER}</p>"
    assert outcome(checked(top, BIGGER)) == ABOUT_BOTH
    # a section that compares the model with a sibling ends at the next heading of its level
    sibling = ("<h1>Widget 7B</h1><h2>Compare with Widget 7B Pro</h2><p>Faster.</p>"
               f"<h2>Limits</h2><p>{WINDOW}</p>")
    assert proves(checked(sibling, WINDOW), 128000)
    plain = ("<h1>Widget 7B</h1><p>A small model.</p><h2>Limits</h2><p>See below.</p>"
             f"<p>{WINDOW}</p>")
    assert proves(checked(plain, WINDOW), 128000)


def test_d9_the_line_below_may_refuse() -> None:
    for below in ("(applies to Widget 7B Pro only)", "* Widget 7B Pro only",
                  "† for the successor", "Note: Widget 7B Pro.", "Applies to Widget 7B Pro.",
                  "Only on Widget 7B Pro.", "[Widget 7B Pro]", "Only on the enterprise plan."):
        body = f"<h2>Widget 7B</h2><p>{BIGGER}</p><p>{below}</p>"
        assert outcome(checked(body, BIGGER)) == ABOUT_BOTH, below
    under = "<h2>Widget 7B</h2>" + table(["Context window", "256,000"], header=["Spec", "Value"]) \
        + "<p>(applies to Widget 7B Pro only)</p>"
    assert outcome(checked(under, "Context window | 256,000", "Spec | Value")) == ABOUT_BOTH
    named = "Widget 7B context window: 256,000 tokens"
    body = f"<p>{named}</p><p>(applies to Widget 7B Pro only)</p>"
    assert outcome(checked(body, named)) == ABOUT_BOTH
    # a note about this model, and a line that is no note
    for below in ("(applies to Widget 7B only)", "Widget 7B Pro has more.", "(in tokens)"):
        body = f"<h2>Widget 7B</h2><p>{WINDOW}</p><p>{below}</p>"
        assert proves(checked(body, WINDOW), 128000), below


def test_d10_more_places_are_asked_for_a_note_of_scale() -> None:
    refuses = proof.RULES["tokens@1"].refuses
    spec = proof._registry.default().facet(OUTPUT).proof
    for plain in ("256,000", "256K", "8,192 tokens", "1.5M", "128 thousand"):
        assert refuses(plain, spec) is False, plain
    for note in ("x1000", "×1000 tokens", "1K = 1,000 tokens", "1M = 1,000,000 tokens"):
        assert refuses(note, spec) is True, note
    # (a) a cell outside the value's, also one that holds a digit
    for scale, head in [("x1000", "Scale"), ("×1000 tokens", "Scale"),
                        ("1K = 1,000 tokens", "Unit")]:
        body = table(["Widget 7B", "128", scale], header=["Model", "Max output", head])
        got = checked(body, "Widget 7B | 128", f"Model | Max output | {head}", facet=OUTPUT)
        assert outcome(got) == READ, scale
    assert outcome(checked(table(["Max output", "128", "x1000"]), "Max output | 128",
                           facet=OUTPUT)) == READ
    sizes = table(["Widget 7B", "256K", "8,192 tokens"],
                  header=["Model", "Context window", "Max output"])
    support = "Model | Context window | Max output"
    assert proves(checked(sizes, "256K", support), 256000)
    assert proves(checked(sizes, "8,192 tokens", support, facet=OUTPUT), 8192)
    # (b) the first cell of the header over the row
    compared = table(["Max output", "128", "256"],
                     header=["Limits (K tokens)", "Widget 7B", "Widget 7B Pro"])
    got = checked(compared, "Max output | 128", "Limits (K tokens) | Widget 7B | Widget 7B Pro",
                  facet=OUTPUT)
    assert outcome(got) == READ
    labelled = table(["Max output", "128"], header=["Feature (K tokens)", "Value"])
    assert outcome(checked(labelled, "Max output | 128", "Feature (K tokens) | Value",
                           facet=OUTPUT)) == READ
    first_row = table(["Spec (K tokens)", "Widget 7B"], ["Max output", "128"])
    assert outcome(checked(first_row, "Max output | 128", facet=OUTPUT, title=MODELS)) == READ
    # (c) the caption, a one-cell row above, the nearest heading above
    rows = "<tr><th>Model</th><th>Max output</th></tr><tr><td>Widget 7B</td><td>128</td></tr>"
    for caption, expected in [("Limits (K tokens)", READ), ("Limits", None)]:
        got = checked(f"<table><caption>{caption}</caption>{rows}</table>", "Widget 7B | 128",
                      "Model | Max output", facet=OUTPUT)
        assert (outcome(got) == expected) if expected else proves(got, 128), caption
    one_cell = table(["Unit: K tokens"], ["Max output", "128"])
    assert outcome(checked(one_cell, "Max output | 128", facet=OUTPUT)) == READ
    for heading, expected in [("Limits, in thousands of tokens", READ), ("Limits", None)]:
        got = checked(f"<h2>{heading}</h2><table>{rows}</table>", "Widget 7B | 128",
                      "Model | Max output", facet=OUTPUT)
        assert (outcome(got) == expected) if expected else proves(got, 128), heading
        # where the quote's line names no model the heading is read a step earlier, and its
        # word "thousands" is no known word (D22 b): refused there, with the same reason
        got = checked(f"<h2>{heading}</h2><p>Max output tokens: 128</p>",
                      "Max output tokens: 128", facet=OUTPUT)
        assert (outcome(got) == ABOUT_BOTH) if expected else proves(got, 128), heading


def test_d11_the_relation_needs_a_whole_number() -> None:
    body, quote = "<p>Max output tokens: 8,192</p>", "Max output tokens: 8,192"
    for filed in (4096.0, "4096", "200000", 200000.5, True, [200000], {"value": 200000}):
        got = checked(body, quote, facet=OUTPUT, related={CONTEXT: filed})
        assert outcome(got) == ("failed", "sanity", "relation"), filed
    for filed in (200000, 200000.0, 8192.0, None):
        got = checked(body, quote, facet=OUTPUT, related={CONTEXT: filed})
        assert proves(got, 8192), filed
    window = checked("<p>Context window: 4,096 tokens</p>", "Context window: 4,096 tokens",
                     related={OUTPUT: 8192.0})
    assert outcome(window) == ("failed", "sanity", "relation")


def test_d12_a_denial_beside_the_value() -> None:
    head = ["Model", "Context window", "Max output tokens", "Notes"]
    body = table(["Widget 7B", "128,000", "8,192", "Not available"], header=head)
    for quote in ("Widget 7B | 128,000 | 8,192 | Not available", "Widget 7B | 128,000"):
        assert outcome(checked(body, quote, " | ".join(head))) == READ, quote
    # under a header that asks whether (E2); another column's "No" is that column's own value
    for word in ("No", "Not here", "None", "N/A", "Unavailable", "Unsupported", "Disabled",
                 "Never"):
        body = table(["Widget 7B", "128,000", word],
                     header=["Model", "Context window", "Supported"])
        got = checked(body, "Widget 7B | 128,000", "Model | Context window | Supported")
        assert outcome(got) == READ, word
    # a cell under a fact's label is that fact's value, not a denial of this one
    both = table(["Widget 7B", "Yes", "No"], header=["Model", "Streaming", "Batch API"])
    support = "Model | Streaming | Batch API"
    assert proves(checked(both, "Widget 7B | Yes | No", support, facet=STREAMING), True)
    assert proves(checked(both, "Widget 7B | Yes | No", support, facet=BATCH), False)
    plain = table(["Widget 7B", "128,000", "Small"], header=["Model", "Context window", "Extra"])
    assert proves(checked(plain, "Widget 7B | 128,000", "Model | Context window | Extra"), 128000)


def test_d13_a_row_with_no_header_is_one_statement() -> None:
    not_ours = table(["Streaming", "Yes", "Not for Widget 7B"])
    assert outcome(checked(not_ours, "Streaming | Yes", facet=STREAMING)) == READ
    soon = table(["Input", "Text, image", "Coming soon"])
    assert outcome(checked(soon, "Input | Text, image", facet=INPUT)) == READ
    odd = table(["Max output", "8,192", "florb"])
    assert outcome(checked(odd, "Max output | 8,192", facet=OUTPUT)) == READ
    empty = table(["Max output", "128", ""])
    assert proves(checked(empty, "Max output | 128", facet=OUTPUT), 128)
    assert proves(checked(table(["Streaming", "Yes"]), "Streaming | Yes", facet=STREAMING), True)
    # the label is still read only from the row's first cell
    second = table(["Widget 7B", "Max output", "8,192"])
    got = checked(second, "Widget 7B | Max output | 8,192", facet=OUTPUT)
    assert got.status == "failed" and got.check == "read"


def test_d14_the_first_cell_of_the_header_row_is_read_whole() -> None:
    def under(first: str, facet: str = CONTEXT) -> Checked:
        body = table(["Widget 7B", "1,000,000"], header=[first, "Context window"])
        return checked(body, "Widget 7B | 1,000,000", f"{first} | Context window", facet=facet)

    for first in ("Upcoming models", "Deprecated models", "Model (preview)", "Request",
                  "Example request", "Average per request", "Model 2", "Parameter", "Field",
                  "Argument"):
        assert outcome(under(first)) == READ, first
    for first in ("Model", "Models", "Name of the model", "Model name"):
        assert proves(under(first), 1000000), first
    blank = table(["Widget 7B", "1,000,000"], header=["", "Context window"])
    assert proves(checked(blank, "Widget 7B | 1,000,000", "| Context window"), 1000000)
    for first in ("Spec", "Specs", "Specification", "Feature", "Features", "Property",
                  "Capability", "Capabilities", "Limit", "Limits"):
        body = table(["Context window", "128,000"], header=[first, "Value"])
        assert proves(checked(body, "Context window | 128,000", f"{first} | Value"), 128000), first
    # "parameter" is known only where the fact is a yes or a no
    listed = table(["input", "text"], header=["Parameter", "Type"])
    assert outcome(checked(listed, "input | text", "Parameter | Type", facet=INPUT)) == READ
    effort = table(["reasoning_effort", "✕"], header=["Parameter", "Widget 7B"])
    assert proves(checked(effort, "reasoning_effort | ✕", "Parameter | Widget 7B", facet=EFFORT,
                          title="docs.acme.example"), False)
    for first in ("Field", "Fields", "Argument", "Arguments"):
        body = table(["Streaming", "Yes"], header=[first, "Value"])
        got = checked(body, "Streaming | Yes", f"{first} | Value", facet=STREAMING)
        assert outcome(got) == READ, first
    # a first cell that stands above the value is the value's own header cell: the rule reads
    # that one whole (B10), with the fact's label known
    for first, expected in [("Context window", None), ("Upcoming context window", READ),
                            ("Context window (preview)", READ)]:
        body = "<h2>Widget 7B</h2>" + table(["128,000", "8,192"], header=[first, "Max output"])
        got = checked(body, "128,000", f"{first} | Max output")
        assert (outcome(got) == expected) if expected else proves(got, 128000), first


def test_d15_a_column_that_is_there_to_qualify() -> None:
    def beside(cell: str, quote: str, head: str = "Notes") -> Checked:
        body = table(["Widget 7B", "8,192", cell], header=["Model", "Max output", head])
        return checked(body, quote, f"Model | Max output | {head}", facet=OUTPUT)

    for cell in ("Broken", "Image input removed in v2", "1M in beta", "Not available", "2",
                 "Fine-tuned", "See below"):
        for quote in ("Widget 7B | 8,192", f"Widget 7B | 8,192 | {cell}"):
            assert outcome(beside(cell, quote)) == READ, quote
    for head in ("Note", "Status", "Availability", "Comments", "Comment", "Remarks", "Caveats",
                 "Limitations", "Restrictions"):
        assert outcome(beside("See below", "Widget 7B | 8,192", head)) == READ, head
    for cell in ("Preview", "Beta", "GA", "Stable", "Generally available", "Available",
                 "Active", "Current", "Latest", "New", "Yes", "(Preview)"):
        assert proves(beside(cell, "Widget 7B | 8,192"), 8192), cell
    assert proves(beside("Preview", "Widget 7B | 8,192 | Preview"), 8192)
    # a column under any other header that is no fact's label is asked D10's and D12's questions
    assert proves(beside("See below", "Widget 7B | 8,192", "Description"), 8192)
    # but a "Tier" column narrows (D22 a), whether or not the quote covers its cell
    assert outcome(beside("Max", "Widget 7B | 8,192", "Tier")) == ABOUT_BOTH


def test_d16_two_columns_for_one_fact_cannot_tell() -> None:
    twice = table(["Widget 7B", "Text", "Text, image"], header=["Model", "Input", "Input"])
    for quote in ("Text, image", "Widget 7B | Text", "Widget 7B | Text | Text, image"):
        got = checked(twice, quote, "Model | Input | Input", facet=INPUT)
        assert outcome(got) == ("failed", "cannot_tell", "bound"), quote
    compared = table(["Input", "Text", "Text, image"],
                     header=["Spec", "Widget 7B", "Widget 7B Pro"])
    got = checked(compared, "Input | Text", "Spec | Widget 7B | Widget 7B Pro", facet=INPUT)
    assert proves(got, ["text"])
    once = table(["Widget 7B", "Text, image", "Text"], header=["Model", "Input", "Output"])
    assert proves(checked(once, "Text, image", "Model | Input | Output", facet=INPUT),
                  ["image", "text"])


def test_d17_on_a_row_with_no_header_the_value_stands_in_the_second_cell() -> None:
    for cells in (["Context window", "-", "256,000"], ["Context window", "", "256,000"],
                  ["Context window", "Model", "2026"], ["Context window", "Model", "256,000"]):
        quote = re.sub(r"\s+", " ", " | ".join(cells))
        assert outcome(checked(table(cells), quote)) == READ, quote
    assert proves(checked(table(["Max output", "8,192"]), "Max output | 8,192", facet=OUTPUT),
                  8192)
    assert proves(checked(table(["Max output", "128", ""]), "Max output | 128", facet=OUTPUT), 128)
    # a comparison table whose columns the check can name is unchanged
    compared = table(["Spec", "Widget 7B Pro", "Widget 7B"],
                     ["Context window", "256,000", "128,000"])
    assert proves(checked(compared, "Context window | 256,000 | 128,000"), 128000)


LISTED = NAMES + ("acme/widget-7b",)
BOUND = ("failed", "cannot_tell", "bound")


def test_d18_an_id_with_an_owner_is_this_models_only_when_listed() -> None:
    own = "acme/widget-7b context window: 32K tokens"
    assert outcome(checked(f"<p>{own}</p>", own)) == BOUND
    assert proves(checked(f"<p>{own}</p>", own, names=LISTED), 32000)
    small = "Context window: 8K tokens"
    assert outcome(checked(f"<h2>acme/widget-7b</h2><p>{small}</p>", small)) == BOUND
    assert proves(checked(f"<h2>acme/widget-7b</h2><p>{small}</p>", small, names=LISTED), 8000)
    for owner in ("tinker-lab", "community", "quantized", "end-of-life"):
        line = f"{owner}/widget-7b context window: 8K tokens"
        for names in (NAMES, LISTED):
            assert outcome(checked(f"<p>{line}</p>", line, names=names)) == BOUND, line
            got = checked(f"<h2>{owner}/widget-7b</h2><p>{small}</p>", small, names=names)
            assert outcome(got) == BOUND, owner
    # in the title, and in the header of a comparison table
    assert outcome(checked(f"<p>{small}</p>", small,
                           title="tinker-lab/widget-7b - docs.acme.example")) == BOUND
    compared = table(["Context window", "8K"], header=["Spec", "tinker-lab/widget-7b"])
    assert outcome(checked(compared, "Context window | 8K", "Spec | tinker-lab/widget-7b",
                           title=MODELS)) == BOUND
    # no list of owner words is left
    assert not hasattr(proof, "NOT_OWNER_PARTS") and not hasattr(proof, "NOT_OWNERS")
    assert not hasattr(proof, "_owner_known")


# ── three readings refuse less (E1 to E3); a name joined to a word the check does not know
# is another model's (D19) ────────────────────────────────────────────────────────────────


def test_e1_d1_leaves_a_comparison_table_alone() -> None:
    head = ["Model", "Widget 7B", "Widget 7B Pro"]
    body = table(["Context window", "128,000", "256,000"], ["Max output", "8,192", "16,384"],
                 header=head)
    assert proves(checked(body, "Context window | 128,000", " | ".join(head)), 128000)
    assert proves(checked(body, "Max output | 8,192", " | ".join(head), facet=OUTPUT), 8192)
    # the corner says what the columns are only where the row's first cell is the fact's label
    tiers = ["Model", "Widget 7B context window", "Widget 7B Pro context window"]
    body = table(["Enterprise", "256,000", "512,000"], header=tiers)
    assert outcome(checked(body, "Enterprise | 256,000", " | ".join(tiers))) == ABOUT_BOTH
    # and D1 is as it was where no header cell names a model
    body = table(["Widget 7B", "128,000"], ["Gizmo 3", "256,000"],
                 header=["Model", "Context window"])
    assert outcome(checked(body, "Gizmo 3 | 256,000", "Model | Context window")) == ABOUT_OTHER
    assert proves(checked(body, "Widget 7B | 128,000", "Model | Context window"), 128000)


def test_e2_d12_asks_only_a_cell_under_a_header_that_asks_whether() -> None:
    def beside(head: str, cell: str = "No") -> Checked:
        body = table(["Widget 7B", "128,000", cell], header=["Model", "Context window", head])
        return checked(body, "Widget 7B | 128,000", f"Model | Context window | {head}".strip())

    assert proof.STATUS_HEADERS == proof.NOTE_HEADERS + (
        "supported", "available", "enabled", "included", "access", "ga", "public")
    # another column's cell is that column's own value
    for head in ("Fine-tuning", "Vision", "Extra", "Batch API", "Is available"):
        assert proves(beside(head), 128000), head
    vision = table(["Widget 7B", "Yes", "Not supported"], header=["Model", "Streaming", "Vision"])
    assert proves(checked(vision, "Widget 7B | Yes", "Model | Streaming | Vision",
                          facet=STREAMING), True)
    compared = table(["Streaming", "Yes", "No"], header=["Feature", "Widget 7B", "Widget 7B Pro"])
    assert proves(checked(compared, "Streaming | Yes", "Feature | Widget 7B | Widget 7B Pro",
                          facet=STREAMING), True)
    # a header cell that asks whether, with marks or with nothing in it
    for head in ("Supported", "Available", "Enabled", "Included", "GA", "Public",
                 "Supported?", "Status", "Notes", "Availability", ""):
        assert outcome(beside(head)) == READ, head
        assert outcome(beside(head, "Not available")) == READ, head
    # "Access" is a header that narrows as well (D22 a), which is asked first
    assert outcome(beside("Access")) == ABOUT_BOTH
    assert outcome(beside("Access", "Not available")) == ABOUT_BOTH
    for head in ("Supported", "Available", "Enabled", "Included", "Access", "Public", ""):
        assert proves(beside(head, "Yes"), 128000), head
    head = ["Model", "Context window", "Max output tokens", "Notes"]
    body = table(["Widget 7B", "128,000", "8,192", "Not available"], header=head)
    assert outcome(checked(body, "Widget 7B | 128,000", " | ".join(head))) == READ
    # on a row with no header D12 is as it was
    assert outcome(checked(table(["Context window", "128,000", "No"]),
                           "Context window | 128,000")) == READ


def test_e3_the_places_d10_added_are_asked_a_narrower_question() -> None:
    def beside(head: str, cell: str) -> Checked:
        body = table(["Widget 7B", "128,000", cell], header=["Model", "Context window", head])
        return checked(body, "Widget 7B | 128,000", f"Model | Context window | {head}")

    # (a) a cell with a digit is asked for a note of scale and no more
    for head, cell in [("Input price", "$3.00 / 1M tokens"), ("Speed", "85 tokens/sec"),
                       ("Rate limit", "500 requests"), ("Max output", "200,000 (beta)"),
                       ("Input price", "$3.00")]:
        assert proves(beside(head, cell), 128000), cell
    for head, cell in [("Scale", "x1000"), ("Scale", "×1000 tokens"),
                       ("Unit", "1K = 1,000 tokens")]:
        assert outcome(beside(head, cell)) == READ, cell
    # a cell with no digit is asked in full, as before (A18)
    for cell in ("characters", "K tokens", "planned", "deprecated"):
        assert outcome(beside("Extra", cell)) == READ, cell
    # (b) the header's first cell
    compared = table(["Max output", "128", "256"],
                     header=["Limits (K tokens)", "Widget 7B", "Widget 7B Pro"])
    assert outcome(checked(compared, "Max output | 128",
                           "Limits (K tokens) | Widget 7B | Widget 7B Pro", facet=OUTPUT)) == READ
    # (c) the line above the table and the nearest heading: scale, and a status word
    head = ["Model", "Context window", "Max output tokens"]
    rows = table(["Widget 7B", "128,000", "8,192"], header=head)
    for above in ("<p>Prices are per 1M tokens.</p>", "<h2>Pricing</h2>",
                  "<h2>About the models</h2>", "<h2>Default limits</h2>",
                  "<h2>Model parameters</h2>", "<p>All sizes are approximate.</p>"):
        assert proves(checked(above + rows, "Widget 7B | 128,000", " | ".join(head)), 128000), above
    # a heading with a word the check does not know is refused once the value is read (G2)
    got = checked("<h2>Plans and limits</h2>" + rows, "Widget 7B | 128,000", " | ".join(head))
    assert outcome(got) == ABOUT_BOTH
    for above in ("<h2>Upcoming changes</h2>", "<h2>Deprecated features</h2>",
                  "<h2>Limits, in thousands of tokens</h2>", "<p>Coming soon:</p>",
                  "<h2>Legacy models</h2>", "<p>No longer offered.</p>"):
        got = checked(above + rows, "Widget 7B | 128,000", " | ".join(head))
        assert outcome(got) == READ, above
    priced = table(["Widget 7B", "128,000", "$3.00"],
                   header=["Model", "Context window", "Input price"])
    assert proves(checked("<h2>Pricing</h2>" + priced, "Widget 7B | 128,000",
                          "Model | Context window | Input price"), 128000)
    one_cell = table(["Retired models"], ["Context window", "128,000"])
    assert outcome(checked(one_cell, "Context window | 128,000")) == READ
    # the status word is asked for every rule, the note of scale only where a size is read
    line = "Widget 7B supports streaming."
    for heading, expected in [("Deprecated features", READ), ("Upcoming changes", READ),
                              ("About the models", None), ("Limits ×1000", None),
                              # a word the check does not know, asked once the value is read (G2)
                              ("Limits (K tokens)", ABOUT_BOTH)]:
        got = checked(f"<h2>{heading}</h2><p>{line}</p>", line, facet=STREAMING)
        assert (outcome(got) == expected) if expected else proves(got, True), heading
    assert set(proof.STATUS_WORDS) < set(proof.QUALIFIERS)
    assert proof.STATUS_WORDS == (
        "planned", "coming soon", "soon", "upcoming", "roadmap", "not yet", "future", "expected",
        "scheduled", "tentative", "proposed", "tbd", "tba", "tbc",
        "deprecated", "retired", "removed", "discontinued", "sunset", "legacy", "no longer",
        "previously", "formerly", "dropped", "broken", "withdrawn", "suspended", "paused",
        "end of life", "eol")


def test_d19_a_name_joined_to_an_unknown_word_is_another_models() -> None:
    def under(heading: str) -> Checked:
        return checked(f"<h2>{heading}</h2><p>{WINDOW}</p>", WINDOW, title=MODELS)

    for heading in ("Widget 7B Realtime", "Widget 7B realtime", "Widget 7B for teams",
                    "Widget 7B on Cloud Nine", "Quantized Widget 7B", "Fine-tuning Widget 7B",
                    "Widget 7B 128K", "Widget 7B Realtime API", "WIDGET 7B REALTIME",
                    # a sign on the name and a character a reader does not see are looked through
                    "Widget 7B™ Realtime", "Widget 7B\u200bRealtime", "Widget 7B \u00adRealtime",
                    # so is any capitalised word before it, a lab's name too: the check has no
                    # list that tells "Acme" from "Quantized". The next four are true pages
                    # REFUSED BY DESIGN until phase 4 passes the lab's name in ``ctx.names``;
                    # when it does, these assertions flip.
                    "Acme Widget 7B", "Acme® Widget 7B", "İstanbul Widget 7B",
                    "Re\u0301sume\u0301 Widget 7B"):
        assert outcome(under(heading)) == ABOUT_OTHER, heading
    for heading in ("Widget 7B and Widget 7B Realtime", "Widget 7B Realtime and Widget 7B"):
        assert outcome(under(heading)) == ABOUT_BOTH, heading
    for heading in ("Widget 7B overview", "Widget 7B Model Card", "About Widget 7B",
                    "Introducing Widget 7B", "The Widget 7B model", "Widget 7B family",
                    "Widget 7B: our fastest model", "Widget 7B", "Widget 7B (128K context)",
                    "Widget 7B context window", "Widget 7B - limits", "the new Widget 7B",
                    "fine-tuned for Widget 7B", "Widget 7B™", "Widget 7B® overview",
                    "Widget 7B's limits", "Models: Widget 7B", "die straße Widget 7B"):
        assert proves(under(heading), 128000), heading
    # the title's own segment
    got = checked(f"<p>{WINDOW}</p>", WINDOW, title="Widget 7B Realtime - docs.acme.example")
    assert outcome(got) == ABOUT_OTHER
    got = checked(f"<p>{WINDOW}</p>", WINDOW, title="Widget 7B Model Card | Acme Docs")
    assert proves(got, 128000)
    # a lead line: with the heading that names this model, nothing says which is meant
    item = f"<ul><li>{WINDOW}</li></ul>"
    for lead in ("Widget 7B Realtime", "Widget 7B Realtime has these limits:",
                 "Widget 7B for teams:"):
        got = checked(f"<h2>Widget 7B</h2><p>{lead}</p>{item}", WINDOW)
        assert outcome(got) == ABOUT_BOTH, lead
    for lead in ("Widget 7B has these limits:", "Widget 7B Limits"):
        got = checked(f"<h2>Widget 7B</h2><p>{lead}</p>{item}", WINDOW)
        assert proves(got, 128000), lead
    # the lead line of a section above (D8 c) is a lead line too
    for opening, expected in [("Widget 7B Realtime is our speech model.", ABOUT_BOTH),
                              ("Widget 7B is our fastest model.", None)]:
        got = checked(f"<p>{opening}</p><h2>Limits</h2><p>{WINDOW}</p>", WINDOW)
        assert (outcome(got) == expected) if expected else proves(got, 128000), opening
    # the quote's own line is not D19's: the rule reads it whole
    own = "Widget 7B Realtime context window: 128,000 tokens"
    assert outcome(checked(f"<p>{own}</p>", own)) == READ
    # a name that the line sets against another is refused as before, whatever joins it (A23)
    got = checked(f"<p>Unlike Widget 7B:</p><p>{BIGGER}</p>", BIGGER, title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    # the two lists are pinned word for word in the F3 test
    # "turns": the corpus case denial-for-an-embedding-model, a true case that was proved
    # before D19 and is proved with it
    embed = ("<h1>Widget 7B Embed</h1><p>Widget 7B Embed turns text into vectors.</p>"
             "<p>Streaming: not supported</p>")
    got = check_answer(ans("Streaming: not supported"),
                       page(embed, "Widget 7B Embed | Acme docs"),
                       ctx(STREAMING, names=("Widget 7B Embed", "widget-7b-embed"),
                           others=("Widget 7B Pro", "widget-7b-pro")))
    assert proves(got, False)


def test_d19_scoped_to_headings_allows_prose_lead_sentences_and_refuses_variants() -> None:
    # MODEL-707: prose-sentence text lead lines (above.lead and above.far) under a clean
    # single-model heading prove via the closed fail-closed allowlist.
    item = f"<ul><li>{WINDOW}</li></ul>"
    for lead in (
        "Use Widget 7B for coding and agentic tasks.",
        "Use Widget 7B for coding tasks.",
        "Choose Widget 7B for code generation.",
        "Widget 7B model guidance for developers.",
        "Read our Widget 7B model guidance for developers.",
        "Learn about Widget 7B model guidance for developers.",
        "Widget 7B works well for complex multi-step reasoning.",
        "Widget 7B is our fastest model for coding and reasoning.",
        "Use the Widget 7B model, which supports long reasoning.",
    ):
        got = checked(f"<h1>Widget 7B</h1><p>{lead}</p>{item}", WINDOW)
        assert proves(got, 128000), lead
        got_far = checked(f"<h1>Widget 7B</h1><p>{lead}</p><h2>Limits</h2><p>{WINDOW}</p>", WINDOW)
        assert proves(got_far, 128000), lead

    # Headings and titles (above.naming) keep strict D19.
    for heading in (
        "Widget 7B Pro",
        "Widget 7B Reranker",
        "Widget 7B Preview",
        "Widget 7B for coding",
        "Widget 7B model guidance",
    ):
        got = checked(f"<h1>{heading}</h1><p>{WINDOW}</p>", WINDOW, title=MODELS)
        assert outcome(got) == ABOUT_OTHER, heading
    for title in (
        "Widget 7B for coding - docs.acme.example",
        "Widget 7B Reranker - docs.acme.example",
        "Widget 7B Preview - docs.acme.example",
    ):
        got = checked(f"<p>{WINDOW}</p>", WINDOW, title=title)
        assert outcome(got) == ABOUT_OTHER, title

    # Fail-closed adversarial probes: unknown lower-case variants, host/platform/surface
    # prepositions, narrowed "for" audiences/tiers/stages, brackets, short colon lead-ins,
    # contrast and references must all refuse on both above.lead and above.far.
    for bad_lead in (
        # Known & unknown variants (capitalised and lower-case)
        "Use Widget 7B Pro for coding tasks.",
        "Widget 7B Preview adds faster reasoning.",
        "Use Widget 7B Mini for fast tasks.",
        "Use Widget 7B Flash for fast tasks.",
        "Use Widget 7B Turbo for fast tasks.",
        "Use Widget 7B Lite for fast tasks.",
        "Use Widget 7B Nano for edge tasks.",
        "Use Widget 7B Max for hard tasks.",
        "Use Widget 7B Ultra for hard tasks.",
        "Use Widget 7B Realtime for voice apps.",
        "Use Widget 7B realtime for voice apps.",
        "Widget 7B Reranker ranks search results.",
        "Widget 7B reranker ranks search results.",
        "Widget 7B Studio helps write software.",
        "Use Widget 7B-Reranker for search.",
        "Widget 7B audio handles speech.",
        "Use Widget 7B audio for voice apps.",
        "Widget 7B coderx writes software.",
        "Widget 7B omni handles multimodal tasks.",
        "Widget 7B deep research analyzes papers.",
        "Widget 7B q4 runs on laptops.",
        "Widget 7B fp16 runs on servers.",
        "Widget 7B model audio handles speech.",
        "Widget 7B model Realtime handles speech.",
        "Widget 7B model quantized runs locally.",
        "Use quantized Widget 7B for local inference.",
        "Widget 7B (Realtime) handles voice.",
        "Widget 7B - Realtime handles voice.",
        "Use Widget 7B for coding, or try Widget 7B Pro for hard tasks.",
        # Host / platform / surface / mode prepositions after name
        "Use Widget 7B on nimbus.",
        "Use Widget 7B in Acme AI Foundry.",
        "Use Widget 7B via CloudRock.",
        "Use Widget 7B through Nimbus AI.",
        "Use Widget 7B with Nimbus.",
        "Use Widget 7B in ChatApp.",
        "Use Widget 7B in the app.",
        "Use Widget 7B with vision.",
        "Use Widget 7B in limited preview.",
        "Use Widget 7B in early access.",
        # Narrowed "for" objects and narrowing sentence tails
        "Widget 7B for teams:",
        "Widget 7B for startups:",
        "Use Widget 7B for Government.",
        "Use Widget 7B for Business.",
        "Use Widget 7B for Education.",
        "Use Widget 7B for business users.",
        "Use Widget 7B for large enterprise customers.",
        "Use Widget 7B for pro users.",
        "Use Widget 7B for Plus subscribers.",
        "Use Widget 7B for enterprise teams.",
        "Widget 7B model for teams.",
        "Widget 7B model guidance for business users.",
        "Widget 7B works well for enterprise customers.",
        "Use Widget 7B for coding via CloudRock.",
        "Use Widget 7B for coding in Acme AI Foundry.",
        "Use Widget 7B for coding in limited preview.",
        "Use Widget 7B for coding in the app.",
        "Use Widget 7B for coding on nimbus.",
        "Use Widget 7B for coding on-device.",
        "Widget 7B works well on nimbus.",
        "In limited preview, Widget 7B works well for coding tasks.",
        "For enterprise teams, Widget 7B works well for coding tasks.",
        "In ChatApp, Widget 7B works well for coding tasks.",
        "Government agencies use Widget 7B for coding tasks.",
        "Use Widget 7B for enterprises.",
        "Use Widget 7B for startups.",
        "Use Widget 7B for organizations.",
        "Use Widget 7B for students.",
        "Use Widget 7B for members.",
        "Use Widget 7B for federal agencies.",
        "Widget 7B works well hosted by Globex.",
        "Widget 7B works well hosted by globex.",
        "Widget 7B works well from CloudRock.",
        "Widget 7B works well inside ChatApp.",
        "Widget 7B works well within Acme AI Foundry.",
        "Widget 7B works well using Nimbus AI.",
        "Widget 7B works well across CloudRock and Globex.",
        "Widget 7B remains exclusive to members.",
        "Widget 7B targets federal agencies.",
        "Widget 7B may require a premium license.",
        "Widget 7B helps startups ship faster.",
        "Widget 7B on Cloud Nine is available.",
        "Widget 7B at Acme Cloud is available.",
        "Widget 7B in preview supports extended context.",
        "Widget 7B enterprise plan limits apply.",
        "Unlike Widget 7B, this model is larger.",
        "Widget 7B is the successor to earlier models.",
    ):
        got = checked(f"<h1>Widget 7B</h1><p>{bad_lead}</p>{item}", WINDOW)
        assert outcome(got) == ABOUT_BOTH, bad_lead
        got_far = checked(f"<h1>Widget 7B</h1><p>{bad_lead}</p><h2>Limits</h2><p>{WINDOW}</p>",
                          WINDOW)
        assert outcome(got_far) == ABOUT_BOTH, bad_lead

    # Short bold labels, list items, and table rows never pass via the prose allowlist.
    for block in (
        "<p><b>Widget 7B audio</b></p>",
        "<ul><li>Widget 7B audio</li></ul>",
        "<p><b>Widget 7B for coding</b></p>",
        "<ul><li>Widget 7B for coding</li></ul>",
        "<table><tr><td>Use Widget 7B for coding and agentic tasks.</td></tr></table>",
    ):
        got = checked(f"<h1>Widget 7B</h1>{block}<p>{WINDOW}</p>", WINDOW)
        assert outcome(got) == ABOUT_BOTH, block

    # A23: a prose lead sentence alone still never names the model without a naming heading/title.
    got = checked(f"<p>Use Widget 7B for coding and agentic tasks.</p><p>{WINDOW}</p>",
                  WINDOW, title=MODELS)
    assert outcome(got) == ABOUT_OTHER

    # D25: single-value page with prose lead proves on its own, and refuses only when a
    # conflicting second value is added.
    single = (f"<h1>Widget 7B</h1><p>Use Widget 7B for coding and agentic tasks.</p>"
              f"<p>{WINDOW}</p>")
    assert proves(checked(single, WINDOW), 128000)
    conflict = f"{single}<p>{BIGGER}</p>"
    assert outcome(checked(conflict, WINDOW)) == ABOUT_BOTH


def test_d19_c2_prose_lead_multi_sentence_and_self_flagship() -> None:
    # MODEL-707 C2 follow-up: bounded task words ("computer", "use", "professional"),
    # doc-link prefixes before "<Model> model <doc_noun>", closed multi-sentence lead
    # paragraphs (including closed effort-parameter level sentences), and self-predicating
    # "<Model> is a/our/the flagship [model]" on prose lead lines prove on both direct
    # above.near == above.lead, above.lead with intervening line, and above.far.
    for lead in (
        "Use Widget 7B for coding tasks.",
        "Use Widget 7B for complex coding, computer use, and professional work.",
        "Use Widget 7B for computer-use workflows and professional tasks.",
        "Learn more in our Widget 7B model guide.",
        "Learn more in our Widget 7B model guidance.",
        "Read more in the Widget 7B model documentation for developers.",
        "Widget 7B is a flagship model for complex professional work.",
        "Widget 7B is our flagship model for coding, computer use, and professional work.",
        "Widget 7B is our latest flagship model for coding and reasoning.",
        "Widget 7B is our flagship.",
        "Widget 7B is a small, fast model.",
        "Widget 7B is a fast and cheap model.",
        "Widget 7B is Acme's fastest model.",
        "The Widget 7B model is our fastest model.",
        "Use the Widget 7B model, which supports long reasoning.",
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports: none (default), low, medium, high and xhigh."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports low, medium (default), high, xhigh, and max."),
    ):
        # Direct above.near == above.lead
        got_direct = checked(f"<h1>Widget 7B</h1><p>{lead}</p><p>{WINDOW}</p>", WINDOW)
        assert proves(got_direct, 128000), lead
        # Intervening line (above.lead != above.near)
        got_gap = checked(
            f"<h1>Widget 7B</h1><p>{lead}</p><p>Max output: 16,384 tokens</p><p>{WINDOW}</p>",
            WINDOW,
        )
        assert proves(got_gap, 128000), lead
        # Ancestor section opening text (above.far)
        got_far = checked(f"<h1>Widget 7B</h1><p>{lead}</p><h2>Limits</h2><p>{WINDOW}</p>", WINDOW)
        assert proves(got_far, 128000), lead

    # Adversarial negatives: every narrowing/host/audience/anaphoric/non-allowlisted sibling
    # sentence or misuse of doc prefixes / self-flagship / effort sentence must fail closed.
    for bad_lead in (
        # Narrowed uses of new task words
        "Use Widget 7B for professional teams.",
        "Use Widget 7B for professional users.",
        "Use Widget 7B for professional plans.",
        "Use Widget 7B for professional subscribers.",
        "Use Widget 7B for professionals.",
        "Use Widget 7B for pro work.",
        "Use Widget 7B for enterprise use.",
        "Use Widget 7B for business use.",
        "Use Widget 7B for government use.",
        "Use Widget 7B for desktop use.",
        "Use Widget 7B for local use.",
        "Use Widget 7B for internal use.",
        "Use Widget 7B for computer use on nimbus.",
        "Use Widget 7B for computer use in ChatApp.",
        "Use Widget 7B computer for coding tasks.",
        "Use Widget 7B professional for coding tasks.",
        # Doc-link prefixes strictly gated to "<Model> model <doc_noun>"
        "Learn more in our Widget 7B for coding tasks.",
        "Learn more in our Widget 7B model works well.",
        "Learn more in our Widget 7B model audio.",
        "Learn more in our Widget 7B model guidance for enterprise teams.",
        "Learn more in our Widget 7B model guidance on CloudRock.",
        "Learn more in ChatApp Widget 7B model guidance.",
        # Non-self-predicating / negated / contrasted / narrowed "flagship"
        "Widget 7B is not a flagship model for complex professional work.",
        "Widget 7B is smaller than our flagship model.",
        "Unlike our flagship, Widget 7B is compact and fast.",
        "Widget 7B is a sibling of our flagship model.",
        "Widget 7B is a flagship model for enterprise teams.",
        "Widget 7B is a flagship model for business users.",
        "Widget 7B is a flagship model on CloudRock.",
        "Widget 7B is a flagship model in limited preview.",
        "Widget 7B is a flagship model:",
        "Widget 7B Pro is a flagship model for complex professional work.",
        "Widget 7B is a flagship model for coding. Our flagship has a 256,000 context window.",
        "Widget 7B is our small model. Our flagship has a context window of 256,000 tokens.",
        # Multi-sentence paragraphs with non-allowlisted or narrowing sibling sentences
        ("Use Widget 7B for coding tasks. Available on CloudRock."),
        ("In limited preview. Use Widget 7B for coding tasks."),
        ("For enterprise customers. Use Widget 7B for coding tasks."),
        ("Use Widget 7B for coding tasks. Targets federal agencies."),
        ("Use Widget 7B for coding tasks. Remains exclusive to members."),
        ("Use Widget 7B for coding tasks. May require a premium license."),
        ("Use Widget 7B for coding tasks. Helps startups ship faster."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. Available on CloudRock."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Available on nimbus. Learn more in our Widget 7B model guidance."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports: low, high on CloudRock."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports: low, high for enterprise users."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports: low, high (beta)."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Reasoning.effort supports: low, low."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Learn more in our Widget 7B model guidance. "
         "Widget 7B Pro is available for hard tasks."),
        ("Widget 7B is a flagship model for complex professional work. "
         "Widget 7B is available on nimbus. "
         "Learn more in our Widget 7B model guidance."),
        # Multi-model / multi-version sibling sentences & extra model/models in tails
        ("Widget 7B is our flagship model for coding. "
         "Widget 7B and our fast models for everyday tasks."),
        ("Widget 7B is our flagship model for coding. "
         "Widget 7B or our latest model for coding."),
        ("Widget 7B is our flagship model for coding. "
         "Widget 7B was our latest model for coding."),
        ("Widget 7B is our flagship model for coding. "
         "Widget 7B extends our new models for coding."),
        ("Use Widget 7B for coding tasks. "
         "Widget 7B and our new model for coding."),
        "Widget 7B is our flagship model and our new model for coding.",
        # Single-sentence hit-sentence model/models tails and coordinating "and"/"or" leads
        "Widget 7B extends our new models for coding.",
        "Widget 7B or our latest model for coding.",
        ("Widget 7B extends our new models for coding. "
         "Reasoning.effort supports: low, medium, high."),
        ("Widget 7B or our latest model for coding. "
         "Reasoning.effort supports: low, medium, high."),
        "Widget 7B and our fast models for everyday tasks.",
        ("Widget 7B and our fast models for everyday tasks. "
         "Reasoning.effort supports: low, medium, high."),
        "Widget 7B model and our fast models for everyday tasks.",
        "Widget 7B model or our latest model for coding.",
        "Widget 7B model extends our new models for coding.",
        "Learn more in our Widget 7B model guidance and our new model.",
        "Widget 7B works well and our new model for coding.",
        # Punctuation before coordinating "and"/"or", "&", "/", "+", ";" on prose leads
        "Widget 7B, and our fast models for everyday tasks.",
        "Widget 7B, or our fast models for everyday tasks.",
        "Widget 7B & our fast models for everyday tasks.",
        "Widget 7B / our fast models for everyday tasks.",
        "Widget 7B + our fast models for everyday tasks.",
        "Widget 7B - and our fast models for everyday tasks.",
        "Widget 7B – and our fast models for everyday tasks.",
        "Widget 7B — and our fast models for everyday tasks.",
        "Widget 7B; and our fast models for everyday tasks.",
        "Widget 7B, and our fast tools for everyday tasks.",
        "Widget 7B & our fast tools for everyday tasks.",
        "Widget 7B / our fast tools for everyday tasks.",
        "Widget 7B - and our fast tools for everyday tasks.",
        "Widget 7B model, and our fast models for everyday tasks.",
        "Widget 7B model & our fast models for everyday tasks.",
        "Widget 7B model / our fast models for everyday tasks.",
        "Widget 7B model - and our fast tools for everyday tasks.",
        # Unvalidated AFTER_NAME prose leads with multi-model / extra "model"/"models" tails
        "Widget 7B also powers our new models for coding.",
        "Widget 7B also powers our new model for coding.",
        "Widget 7B now powers our new models for coding.",
        "Widget 7B has our new models for coding.",
        "Widget 7B will power our new models for coding.",
        "Widget 7B lets our new models run faster.",
        "Widget 7B powers our new models for coding.",
        "Widget 7B supports our new models for coding.",
        "Widget 7B is paired with our new model for coding.",
        "Widget 7B is our fastest model and our new model for coding.",
        "Widget 7B is our fastest model. Our new models share these limits.",
        "Widget 7B is our fastest model. Our new model shares these limits.",
        "Learn more in our Widget 7B model guide and our new model.",
        "Widget 7B, which powers our new models for coding.",
        "Widget 7B, & our new tools for everyday tasks.",
        "Widget 7B, Gizmo, and Doohickey share these limits today.",
        "Widget 7B, nor our other tools share these limits.",
        "Widget 7B, as well as our other tools share these limits.",
        "Widget 7B, along with our other tools share these limits.",
        "Widget 7B, together with our other tools share these limits.",
        "Widget 7B: and our other tools share these limits.",
        "Widget 7B | Gizmo limits.",
        "Widget 7B × Gizmo limits.",
        "Widget 7B is a fast model and our new model for coding.",
        "Widget 7B is a fast, and our new model for coding.",
    ):
        got = checked(f"<h1>Widget 7B</h1><p>{bad_lead}</p><p>{WINDOW}</p>", WINDOW)
        assert outcome(got) == ABOUT_BOTH, bad_lead
        got_far = checked(f"<h1>Widget 7B</h1><p>{bad_lead}</p><h2>Limits</h2><p>{WINDOW}</p>",
                          WINDOW)
        assert outcome(got_far) == ABOUT_BOTH, bad_lead

    # Self-predicating flagship never bypasses D5 on headings, table rows, or without A23 naming.
    got_heading = checked(f"<h1>Widget 7B is a flagship model</h1><p>{WINDOW}</p>",
                          WINDOW, title=MODELS)
    assert outcome(got_heading) == ABOUT_BOTH
    got_row = checked(
        "<h1>Widget 7B</h1>"
        "<table><tr><td>Widget 7B is a flagship model for complex professional work.</td></tr>"
        f"</table><p>{WINDOW}</p>",
        WINDOW,
    )
    assert outcome(got_row) == ABOUT_BOTH
    got_no_naming = checked(
        "<p>Widget 7B is a flagship model for complex professional work.</p>"
        f"<p>{WINDOW}</p>",
        WINDOW, title=MODELS,
    )
    assert outcome(got_no_naming) == ABOUT_OTHER
    # D25 still refuses when a conflicting second value is present.
    single = (
        "<h1>Widget 7B</h1>"
        "<p>Widget 7B is a flagship model for complex professional work. "
        "Learn more in our Widget 7B model guidance. "
        "Reasoning.effort supports: none (default), low, medium, high and xhigh.</p>"
        f"<p>{WINDOW}</p>"
    )
    assert proves(checked(single, WINDOW), 128000)
    assert outcome(checked(f"{single}<p>{BIGGER}</p>", WINDOW)) == ABOUT_BOTH
    # Second-value conflict detection (strict=False) still attributes "and"/"or", punctuation
    # coordinating leads, multi-model AFTER_NAME leads, and unclear prose leads naming this
    # model under another section (including cannot_tell leads) to this model, so a conflicting
    # second value is still refused as cannot_tell.
    for conflict_lead in (
        "Widget 7B and its tools share these limits today.",
        "Widget 7B or its tools keep these limits today.",
        "Widget 7B extends our new models for coding.",
        "Widget 7B, and our fast models for everyday tasks.",
        "Widget 7B & our fast models for everyday tasks.",
        "Widget 7B / our fast models for everyday tasks.",
        "Widget 7B - and our fast models for everyday tasks.",
        "Widget 7B also powers our new models for coding.",
        "Widget 7B works well for our new models and coding.",
        "Choose Widget 7B for our new models and coding.",
        "Use Widget 7B for coding tasks. Widget 7B and its tools share these limits.",
        "Unlike Widget 7B, Gizmo is slower. Widget 7B has these limits today.",
    ):
        conflict_page = (
            f"<h1>Widget 7B</h1><p>{WINDOW}</p>"
            f"<h2>Limits</h2><p>{conflict_lead}</p><p>{BIGGER}</p>"
        )
        assert outcome(checked(conflict_page, WINDOW)) == ABOUT_BOTH, conflict_lead

    # Non-strict second-value fallback must NOT falsely refuse when the other section's lead
    # names only another model, a variant modifier, or contrasts against this model.
    for other_model_lead in (
        "Widget 7B Pro has these limits for coding tasks.",
        "Widget 7B Realtime has these limits for voice apps.",
        "Widget 7B (Realtime) has these limits for voice apps.",
        "Unlike Widget 7B, Widget 7B Pro has these limits.",
        "Widget 7B Pro, not Widget 7B, has these limits today.",
        "Widget 7B Pro (not Widget 7B) has these limits today.",
    ):
        other_page = (
            f"<h1>Widget 7B</h1><p>{WINDOW}</p>"
            f"<h2>Comparison</h2><p>{other_model_lead}</p><p>{BIGGER}</p>"
        )
        assert proves(checked(other_page, WINDOW), 128000), other_model_lead


# ── four readings refuse less (F1 to F4); six refuse more (D20 to D24, and more of D9 and
# D10) ──────────────────────────────────────────────────────────────────────────────────────

PRICED = ["Model", "Context window", "Input price"]


def test_f1_a_rates_unit_is_no_note_of_scale() -> None:
    def beside(cell: str, head: str = "Input price") -> Checked:
        body = table(["Widget 7B", "128,000", cell], header=["Model", "Context window", head])
        return checked(body, "Widget 7B | 128,000", f"Model | Context window | {head}")

    for cell in ("$3.00 per million tokens", "$3 / M tokens", "$3.00 / million tokens",
                 "$0.003 per thousand tokens", "$3.00/M tokens", "$0.50 per K tokens"):
        assert proves(beside(cell), 128000), cell
    rows = table(["Widget 7B", "128,000", "$3.00"], header=PRICED)
    for note in ("Prices are per million tokens.", "Prices per thousand tokens.",
                 "Prices in $ per M tokens"):
        got = checked(f"<p>{note}</p>" + rows, "Widget 7B | 128,000", " | ".join(PRICED))
        assert proves(got, 128000), note
        # as a heading its words are asked once the value is read: "per" is no known word (G2)
        got = checked(f"<h2>{note}</h2>" + rows, "Widget 7B | 128,000", " | ".join(PRICED))
        assert outcome(got) == ABOUT_BOTH, note
        captioned = rows.replace("<table>", f"<table><caption>{note}</caption>")
        assert proves(checked(captioned, "Widget 7B | 128,000", " | ".join(PRICED)), 128000), note
    # a note of scale refuses as before
    for note in ("All sizes in thousands of tokens.", "Limits (K tokens)", "Unit: K tokens"):
        for above in (f"<p>{note}</p>", f"<h2>{note}</h2>"):
            got = checked(above + rows, "Widget 7B | 128,000", " | ".join(PRICED))
            assert outcome(got) == READ, above
    assert outcome(beside("K tokens", "Unit")) == READ
    assert outcome(beside("in thousands (1 = 1,000)", "Unit")) == READ
    # the narrower question only: the full one still takes a rate's unit for a note of scale
    spec = proof._registry.default().facet(CONTEXT).proof
    for text in ("per million tokens", "$3 / M tokens"):
        assert proof._tokens_refuses(text, spec) and not proof._tokens_scale(text, spec), text
    assert proof._tokens_scale("in millions, per request", spec)


def test_f2_another_models_name_is_not_found_inside_a_longer_word() -> None:
    line = "Widget 7B maximum output tokens: 8,192"
    got = checked(f"<h2>Widget 7B</h2><p>{line}</p>", line, facet=OUTPUT,
                  title="Widget 7B - docs.acme.example", others=("Widget 7B Max",))
    assert proves(got, 8192)
    item = f"<ul><li>{WINDOW}</li></ul>"
    for lead in ("Widget 7B provides these limits:", "Widget 7B produces text.",
                 "Widget 7B processes text and images."):
        got = checked(f"<h2>Widget 7B</h2><p>{lead}</p>{item}", WINDOW)
        assert proves(got, 128000), lead
    got = checked(f"<h2>Widget 7B</h2><p>Widget 7B Pro provides these limits:</p>{item}", WINDOW)
    assert outcome(got) == ABOUT_BOTH
    assert proof._naming("Widget 7B provides:", ctx()) == (True, False, False)
    with_max = ctx(others=("Widget 7B Max",))
    assert proof._naming("Widget 7B maximum", with_max) == (True, False, False)
    # a digit or a mark after it is a match as before
    for text in ("Widget 7B Pro2", "Widget 7B Pro-X", "Widget 7B Pro.", "Widget 7B Pro"):
        assert proof._naming(text, ctx())[1] is True, text
        got = checked(f"<h2>Widget 7B</h2><p>{text} has these limits:</p>{item}", WINDOW)
        assert outcome(got) == ABOUT_BOTH, text
    # the loop over this model's own names is as before: joined to a letter, it is another's
    assert proof._naming("Widget 7Bs", ctx())[:2] == (False, True)


def test_f3_d19s_lists_grow_and_one_word_leaves() -> None:
    def under(heading: str) -> Checked:
        return checked(f"<h2>{heading}</h2><p>{WINDOW}</p>", WINDOW, title=MODELS)

    for heading in ("Widget 7B Technical Specifications", "Widget 7B Rate Limits",
                    "Widget 7B Key Features", "Widget 7B Usage", "Announcing Widget 7B",
                    "Widget 7B at a glance", "Widget 7B At A Glance", "Widget 7B Changelog",
                    "Inside Widget 7B", "Hello Widget 7B"):
        assert proves(under(heading), 128000), heading
    got = checked(f"<p>{WINDOW}</p>", WINDOW, title="Widget 7B Highlights | Acme Docs")
    assert proves(got, 128000)
    item = f"<ul><li>{WINDOW}</li></ul>"
    for lead in ("Widget 7B ships with these limits:", "Widget 7B delivers these limits:"):
        assert proves(checked(f"<h2>Widget 7B</h2><p>{lead}</p>{item}", WINDOW), 128000), lead
    # "at" left the list: a host's copy is another model's name
    for heading in ("Widget 7B at Acme Cloud", "Widget 7B at a host", "Widget 7B at scale",
                    "Widget 7B at a glances"):
        assert outcome(under(heading)) == ABOUT_OTHER, heading
    # three of the words that stay out on purpose
    for heading in ("Widget 7B Developer", "Widget 7B Deep Research", "Run Widget 7B locally"):
        assert outcome(under(heading)) == ABOUT_OTHER, heading
    # the lists, word for word; after them each word added because a proved page needs it
    assert proof.AFTER_NAME == (
        "overview", "model", "card", "specifications", "specification", "specs", "spec",
        "details", "features", "capabilities", "limits", "pricing", "api", "reference",
        "documentation", "docs", "summary", "information", "info", "family", "parameters",
        "properties", "release", "quickstart", "guide", "faq", "is", "has", "supports",
        "offers", "provides", "includes", "can", "does", "accepts", "uses", "was", "will",
        "comes", "handles", "returns", "lets", "also", "now", "and", "or",
        "technical", "tech", "key", "rate", "highlights", "usage", "benchmarks", "performance",
        "introduction", "description", "limitations", "basics", "launch", "announcement",
        "availability", "datasheet", "faqs", "notes", "facts", "profile", "prices", "costs",
        "billing", "quotas", "modalities", "safety", "evaluation", "results", "status",
        "support", "license", "terms", "general", "quick", "changelog", "updates",
        "ships", "gives", "brings", "delivers", "excels", "understands", "reads", "balances",
        "sets", "gets", "powers", "answers", "became", "takes", "generates", "produces",
        "processes", "outputs", "scores", "achieves", "combines") + ADDED_AFTER_NAME
    assert proof.BEFORE_NAME == (
        "the", "about", "introducing", "meet", "using", "with", "for", "of", "to", "in", "on",
        "our", "new", "what", "is", "why", "and", "from", "by", "use", "try", "get", "see",
        "announcing", "inside", "understanding", "exploring", "explore", "discover", "hello")


#: The words D19's first list gained under C2, each named with the page that needs it:
#: "turns" for the corpus case denial-for-an-embedding-model (see the D19 test).
ADDED_AFTER_NAME = ("turns",)


def test_f4_more_first_header_cells() -> None:
    for first in ("Model ID", "Model IDs", "API model name", "Model family", "Model families"):
        body = table(["widget-7b", "128,000"], ["widget-7b-pro", "256,000"],
                     header=[first, "Context window"])
        got = checked(body, "widget-7b | 128,000", f"{first} | Context window")
        assert proves(got, 128000), first
    # D15: a free-text note beside the value refuses
    body = table(["Widget 7B", "128,000", "Fastest model"],
                 header=["Model", "Context window", "Notes"])
    assert outcome(checked(body, "Widget 7B | 128,000", "Model | Context window | Notes")) == READ


def test_d20_a_bracket_directly_beside_the_name_is_looked_into() -> None:
    def under(heading: str) -> Checked:
        return checked(f"<h2>{heading}</h2><p>{WINDOW}</p>", WINDOW, title=MODELS)

    for heading in ("Widget 7B (Realtime)", "Widget 7B [Quantized]", "Widget 7B (fine-tuned)",
                    "(Quantized) Widget 7B", "[Quantized] Widget 7B", "Widget 7B(Realtime)",
                    # marks inside the bracket are looked through for its first or last word
                    "Widget 7B (*Realtime*)", "Widget 7B ((Realtime))", "(Realtime!) Widget 7B",
                    # the price: "new" is no word that may follow the name
                    "Widget 7B (new)"):
        assert outcome(under(heading)) == ABOUT_OTHER, heading
    for heading in ("Widget 7B (128K context)", "Widget 7B (widget-7b)", "Widget 7B (latest)",
                    "Widget 7B overview (updated June 2026)",
                    "Widget 7B: a fast model for everyday work", "(The new) Widget 7B",
                    "Widget 7B (overview)", "(widget-7b) Widget 7B", "Widget 7B (~128K context)",
                    "Widget 7B ()"):
        assert proves(under(heading), 128000), heading
    for title, expected in [("Widget 7B (Realtime) - docs.acme.example", ABOUT_OTHER),
                            ("Widget 7B - Acme Docs", None), ("Widget 7B (latest) | Acme", None)]:
        got = checked(f"<p>{WINDOW}</p>", WINDOW, title=title)
        assert (outcome(got) == expected) if expected else proves(got, 128000), title
    lead = "<h2>Widget 7B</h2><p><strong>Widget 7B (Realtime)</strong></p>"
    got = checked(f"{lead}<ul><li>{WINDOW}</li></ul>", WINDOW,
                  title="Widget 7B - docs.acme.example")
    assert outcome(got) == ABOUT_BOTH


def test_d21_one_model_two_values_in_one_table() -> None:
    def rows(head: str, *pairs: tuple[str, str]) -> str:
        return table(*(["Widget 7B", cell, value] for cell, value in pairs),
                     header=["Model", head, "Context window"])

    two = rows("Setting", ("Default", "128,000"), ("With the beta header", "1,000,000"))
    support = "Model | Setting | Context window"
    got = checked(two, "Widget 7B | With the beta header | 1,000,000", support)
    assert outcome(got) == ABOUT_BOTH
    assert checked(two, "Widget 7B | Default | 128,000", support).status == "failed"
    # a row for each plan: both rows are refused
    plans = rows("Plan", ("Free", "8,000"), ("Enterprise", "256,000"))
    for quote in ("Widget 7B | Free | 8,000", "Widget 7B | Enterprise | 256,000"):
        assert outcome(checked(plans, quote, "Model | Plan | Context window")) == ABOUT_BOTH, quote
    # a second row that gives this model no second value: the same value, words in place of
    # a value, another model's row
    same = rows("Endpoint", ("chat", "128,000"), ("completions", "128,000"))
    support = "Model | Endpoint | Context window"
    assert proves(checked(same, "Widget 7B | chat | 128,000", support), 128000)
    words = rows("Endpoint", ("chat", "128,000"), ("completions", "see the docs"))
    assert proves(checked(words, "Widget 7B | chat | 128,000", support), 128000)
    other = table(["Widget 7B", "June 2026", "128,000"], ["Widget 7B Pro", "June 2026", "256,000"],
                  header=["Model", "Released", "Context window"])
    got = checked(other, "Widget 7B | June 2026 | 128,000", "Model | Released | Context window")
    assert proves(got, 128000)
    # a first cell equal to the quote's row's, where the columns are the models
    head = ["Spec", "Widget 7B", "Widget 7B Pro"]
    twice = table(["Context window", "128,000", "256,000"],
                  ["Context window", "200,000", "512,000"],
                  ["Max output", "8,192", "16,384"], header=head)
    assert outcome(checked(twice, "Context window | 128,000", " | ".join(head))) == ABOUT_BOTH
    once = table(["Context window", "128,000", "256,000"], ["Max output", "8,192", "16,384"],
                 header=head)
    assert proves(checked(once, "Context window | 128,000", " | ".join(head)), 128000)
    # the same for a yes or a no
    feature = table(["Widget 7B", "chat", "Yes"], ["Widget 7B", "batch", "No"],
                    header=["Model", "Endpoint", "Streaming"])
    got = checked(feature, "Widget 7B | chat | Yes", "Model | Endpoint | Streaming",
                  facet=STREAMING)
    assert outcome(got) == ABOUT_BOTH


def test_d22a_a_column_that_narrows() -> None:
    def beside(cell: str, head: str = "Plan") -> Checked:
        body = table(["Widget 7B", cell, "256,000"], ["Widget 7B Pro", cell, "512,000"],
                     header=["Model", head, "Context window"])
        return checked(body, f"Widget 7B | {cell} | 256,000", f"Model | {head} | Context window")

    assert proof.NARROWING_HEADERS == proof.QUALIFIED_NOUNS + (
        "subscription", "access", "mode", "option", "provider", "platform", "host", "region",
        "deployment", "quantization")
    assert outcome(beside("Enterprise")) == ABOUT_BOTH
    assert outcome(beside("Extended", "Tier")) == ABOUT_BOTH
    standard = table(["Widget 7B", "Standard", "128,000"],
                     header=["Model", "Plan", "Context window"])
    got = checked(standard, "Widget 7B | Standard | 128,000", "Model | Plan | Context window")
    assert proves(got, 128000)
    for head in proof.NARROWING_HEADERS:
        assert outcome(beside("Enterprise", head.title())) == ABOUT_BOTH, head
    # whether or not the quote covers the cell
    def last(cell: str) -> Checked:
        body = table(["Widget 7B", "256,000", cell], header=["Model", "Context window", "Plan"])
        return checked(body, "Widget 7B | 256,000", "Model | Context window | Plan")

    assert outcome(last("Enterprise")) == ABOUT_BOTH
    # a dash, or neutral words and marks
    for cell in ("Standard", "All", "(any)", "-", "—", "The standard", "–"):
        assert proves(last(cell), 256000), cell
    # a row with an empty cell binds to no header, as before: the rule's "empty" is not reached
    assert outcome(last("")) == BOUND
    assert proves(beside("Standard"), 256000)
    # C2: "yes" under "Access", which is a status header too. The E2 test's "Access | Yes"
    # beside a value proved before D22; under any other narrowing header "yes" does not pass
    assert proof.ACCESS_FREE == ("yes",)
    assert proves(beside("Yes", "Access"), 256000)
    for head in ("Plan", "Quantization", "Subscription"):
        assert outcome(beside("Yes", head)) == ABOUT_BOTH, head


def test_d22b_a_heading_between_must_be_made_of_known_words() -> None:
    def under(sub_heading: str) -> Checked:
        body = f"<h2>Widget 7B</h2><h3>{sub_heading}</h3><p>{BIGGER}</p>"
        return checked(body, BIGGER, title=MODELS)

    for heading in ("Enterprise", "Extended context", "Free", "Realtime", "Long context",
                    "128K", "Team"):
        assert outcome(under(heading)) == ABOUT_BOTH, heading
    for heading in ("Limits", "Technical details", "Model card", "Changelog", "2026 updates",
                    "About the models", "Context window", "Widget 7B limits", "Standard",
                    # C2: the pair D7 lets through, for the D7 test's "The current version"
                    "The current version", "The standard tier"):
        assert proves(under(heading), 256000), heading
    # a qualified noun with no neutral word before it is no known word
    for heading in ("Version 2", "Plans", "Tier"):
        assert outcome(under(heading)) == ABOUT_BOTH, heading
    # when only the title names the model, every ancestor heading is read
    title = "Widget 7B - docs.acme.example"
    got = checked(f"<h2>Enterprise</h2><p>{BIGGER}</p>", BIGGER, title=title)
    assert outcome(got) == ABOUT_BOTH
    got = checked(f"<h1>Enterprise</h1><h2>Limits</h2><p>{BIGGER}</p>", BIGGER, title=title)
    assert outcome(got) == ABOUT_BOTH
    got = checked(f"<h1>Model card</h1><h2>Limits</h2><p>{WINDOW}</p>", WINDOW, title=title)
    assert proves(got, 128000)
    # a tier's section ends at the next heading of its level: the limits are the model's own
    body = f"<h2>Widget 7B</h2><h3>Enterprise</h3><p>x</p><h3>Limits</h3><p>{WINDOW}</p>"
    assert proves(checked(body, WINDOW, title=MODELS), 128000)


def test_d22c_a_short_lead_in_must_be_made_of_known_words() -> None:
    def after(lead: str) -> Checked:
        body = f"<h2>Widget 7B</h2><p>{lead}</p><ul><li>{WINDOW}</li></ul>"
        return checked(body, WINDOW, title="Widget 7B - docs.acme.example")

    for lead in ("For Gizmo 3:", "Enterprise customers:", "Long context:", "Via the Batch API:",
                 "Enterprise\uff1a", "Enterprise:\u200b"):
        assert outcome(after(lead)) == ABOUT_BOTH, lead
    for lead in ("Key limits:", "Limits:", "The model has the following limits:",
                 "For Widget 7B:", "Enterprise customers get more.",
                 "Long context is one of the five things to know:"):
        assert proves(after(lead), 128000), lead


def test_d9_more_notes_below_and_the_word_only() -> None:
    def below(note: str, line: str = BIGGER) -> Checked:
        body = f"<h2>Widget 7B</h2><p>{line}</p><p>{note}</p>"
        return checked(body, line, title="Widget 7B - docs.acme.example")

    for note in ("Applies only to Widget 7B Pro.", "Footnote: Enterprise plan only.",
                 "(Enterprise only)", "¹ Enterprise plan only.", "Footnotes: enterprise only",
                 "* Enterprise only", "Note: paid plans only."):
        assert outcome(below(note)) == ABOUT_BOTH, note
    for note in ("* See the pricing page for current prices.", "See the pricing page for costs.",
                 "Widget 7B also supports streaming.", "(applies to Widget 7B only)",
                 "Note: Widget 7B only.", "¹ See the pricing page."):
        assert proves(below(note, WINDOW), 128000), note


def test_d10d_a_note_of_scale_directly_below() -> None:
    head = ["Model", "Max output"]
    rows = table(["Widget 7B", "128"], ["Widget 7B Pro", "256"], header=head)
    got = checked(rows + "<p>* in thousands of tokens</p>", "Widget 7B | 128", " | ".join(head),
                  facet=OUTPUT)
    assert outcome(got) == READ
    last = table(["Widget 7B", "128"], ["Values in K tokens"], header=head)
    assert outcome(checked(last, "Widget 7B | 128", " | ".join(head), facet=OUTPUT)) == READ
    line = "Max output: 128"
    got = checked(f"<h2>Widget 7B</h2><p>{line}</p><p>(in thousands of tokens)</p>", line,
                  facet=OUTPUT)
    assert outcome(got) == READ
    # the scale question and no more
    priced = table(["Widget 7B", "128,000", "$3.00"], header=PRICED)
    for note in ("Prices are per million tokens.", "All prices are approximate.",
                 "Planned changes are listed in the changelog."):
        got = checked(priced + f"<p>{note}</p>", "Widget 7B | 128,000", " | ".join(PRICED))
        assert proves(got, 128000), note
    small = table(["Widget 7B", "512"], header=head)
    got = checked(small + "<p>See the pricing page for costs.</p>", "Widget 7B | 512",
                  " | ".join(head), facet=OUTPUT)
    assert proves(got, 512)
    # a one-cell row above the quote's row is E3's, one below it is this rule's; neither a rate
    rate = table(["Widget 7B", "128,000", "$3.00"], ["Prices per thousand tokens"], header=PRICED)
    assert proves(checked(rate, "Widget 7B | 128,000", " | ".join(PRICED)), 128000)


def test_d24_an_id_joined_to_more_by_a_colon_or_an_at_sign() -> None:
    def under(heading: str, names: tuple[str, ...] = NAMES) -> Checked:
        return checked(f"<h2>{heading}</h2><p>{WINDOW}</p>", WINDOW, title=MODELS,
                       names=names)

    for heading in ("widget-7b:q4", "widget-7b@tinker-lab", "tinker-lab:widget-7b",
                    "tinker-lab@widget-7b", "Widget 7B:q4"):
        assert outcome(under(heading)) == ABOUT_OTHER, heading
    for heading in ("widget-7b: overview", "Widget 7B:", "widget-7b", "Overview: widget-7b",
                    "widget-7b @ Acme"):
        assert proves(under(heading), 128000), heading
    # the whole joined form is this model's when it is one of its names
    for joined in ("widget-7b:q4", "tinker-lab:widget-7b", "widget-7b@tinker-lab"):
        assert proves(under(joined, names=NAMES + (joined,)), 128000), joined
    # on the quote's own line too (it extends D4)
    line = "widget-7b:q4 context window: 128,000 tokens"
    assert outcome(checked(f"<p>{line}</p>", line, title=MODELS)) == ABOUT_OTHER
    # a header cell so joined is no column of ours, and it chooses no other column either (C1)
    head = ["Spec", "widget-7b:q4", "widget-7b"]
    body = table(["Context window", "32,000", "128,000"], header=head)
    got = checked(body, "Context window | 32,000 | 128,000", " | ".join(head))
    assert got.status == "failed"


def test_d21b_one_label_two_values_in_a_table_with_no_header_row() -> None:
    def bare(*rows: tuple[str, ...]) -> str:
        return "<h2>Widget 7B</h2>" + table(*rows)

    twice = bare(("Context window", "128,000"), ("Context window", "256,000"))
    for quote in ("Context window | 128,000", "Context window | 256,000"):
        assert outcome(checked(twice, quote, title=MODELS)) == ABOUT_BOTH, quote
    named = table(("Widget 7B context window", "128,000"),
                  ("Widget 7B context window", "256,000"))
    got = checked(named, "Widget 7B context window | 128,000", title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    # "reads the same": case, spacing and marks apart
    for first in ("CONTEXT WINDOW", "Context  window", "Context window:", "Context window."):
        marked = bare(("Context window", "128,000"), (first, "256,000"))
        got = checked(marked, "Context window | 128,000", title=MODELS)
        assert outcome(got) == ABOUT_BOTH, first
    # a second row that gives no second value: the same value written another way, words in
    # place of a value, another label
    for first, cell in (("Context window", "128K"), ("Context window", "see the docs"),
                        ("Max output", "8,192")):
        other = bare(("Context window", "128,000"), (first, cell))
        assert proves(checked(other, "Context window | 128,000", title=MODELS), 128000), cell
    facts = table(("Widget 7B context window", "128,000"), ("Widget 7B max output", "8,192"))
    assert proves(checked(facts, "Widget 7B context window | 128,000", title=MODELS), 128000)
    # the value's position: the cell the value was read from, whatever the quote covers
    wide = bare(("Context window", "128,000", "tokens"), ("Context window", "256,000", "tokens"))
    for quote in ("Context window | 128,000 | tokens", "Context window | 128,000"):
        assert outcome(checked(wide, quote, title=MODELS)) == ABOUT_BOTH, quote
    # the same for a yes or a no
    feature = bare(("Streaming", "Yes"), ("Streaming", "No"))
    got = checked(feature, "Streaming | Yes", facet=STREAMING, title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    feature = bare(("Streaming", "Yes"), ("Batch API", "No"))
    assert proves(checked(feature, "Streaming | Yes", facet=STREAMING, title=MODELS), True)


def test_d9_a_note_names_this_model_only_where_step_4_would() -> None:
    def below(note: str, line: str = BIGGER) -> Checked:
        body = f"<h2>Widget 7B</h2><p>{line}</p><p>{note}</p>"
        return checked(body, line, title="Widget 7B - docs.acme.example")

    # D19 and D20: the name joined to an unknown word, or with one in a bracket beside it
    for note in ("* Widget 7B (Realtime) only", "* Widget 7B Realtime only",
                 "* Widget 7B [Quantized] only", "Note: (Quantized) Widget 7B only."):
        assert outcome(below(note)) == ABOUT_BOTH, note
    for note in ("* Widget 7B only", "* Applies to Widget 7B.", "(applies to Widget 7B only)",
                 "Note: Widget 7B only.", "* Widget 7B (128K context) only"):
        assert proves(below(note, WINDOW), 128000), note


def test_d22_at_a_glance_is_known_in_a_heading_and_a_lead_in() -> None:
    def under(sub_heading: str) -> Checked:
        body = f"<h2>Widget 7B</h2><h3>{sub_heading}</h3><p>{WINDOW}</p>"
        return checked(body, WINDOW, title=MODELS)

    def after(lead: str) -> Checked:
        body = f"<h2>Widget 7B</h2><p>{lead}</p><ul><li>{WINDOW}</li></ul>"
        return checked(body, WINDOW, title="Widget 7B - docs.acme.example")

    for heading in ("At a glance", "AT A GLANCE", "Limits at a glance"):
        assert proves(under(heading), 128000), heading
    for lead in ("At a glance:", "Limits at a glance:"):
        assert proves(after(lead), 128000), lead
    # as after a name (F3): not when a letter, a digit or a hyphen follows, and no other "at"
    for heading in ("At a glancer", "At a glance2", "At a glance-view", "At scale", "A glance"):
        assert outcome(under(heading)) == ABOUT_BOTH, heading
    for lead in ("At a glance-view:", "At scale:"):
        assert outcome(after(lead)) == ABOUT_BOTH, lead


def test_d22c_counts_a_word_as_d19_does() -> None:
    def after(lead: str) -> Checked:
        body = f"<h2>Widget 7B</h2><p>{lead}</p><p>{BIGGER}</p>"
        return checked(body, BIGGER, title="Widget 7B - docs.acme.example")

    # letters and digits joined by hyphens are one word, so each of these is four words or
    # fewer and is asked
    for lead in ("With the long-context option:", "The model's long-context limits:",
                 "For fine-tuned open-weight builds:", "With opt-in long-context access:",
                 "With prompt-caching turned on:"):
        assert outcome(after(lead)) == ABOUT_BOTH, lead
    # a lead-in of known words, and a whole sentence above the value, are the model's own
    for lead in ("Key limits:", "Limits:", "The model has the following limits:",
                 "Here are the up-to-date limits:"):
        assert proves(after(lead), 256000), lead
    for text, count in (("with the long-context option:", 4), ("fine-tuning", 1),
                        ("what's new", 2), ("pay-as-you-go", 1), ("a - b", 2), ("- _ :", 0),
                        ("long- context", 2), ("128k-token window", 2), ("", 0)):
        assert proof._count_words(text) == count, text


def test_d14_a_slash_between_words_in_the_first_header_cell_is_a_mark() -> None:
    def under(first: str) -> Checked:
        body = "<h2>Widget 7B</h2>" + table(["Widget 7B", "128,000"],
                                            header=[first, "Context window"])
        return checked(body, "Widget 7B | 128,000", f"{first} | Context window")

    for first in ("Model / version", "Model/version", "Model / ID", "Model family / tier",
                  "Model /version"):
        assert proves(under(first), 128000), first
    # a slash does not make an unknown word known, and it is a mark only between two words
    for first in ("Model / region", "Model/region", "Region / model", "Model / 2", "/ Model",
                  "Model /", "Model // version"):
        assert outcome(under(first)) == READ, first
    # and nowhere else: a cell beside the value under a note's header is read as before
    head = ["Model", "Context window", "Status"]
    body = table(["Widget 7B", "128,000", "Preview/beta"], header=head)
    assert outcome(checked(body, "Widget 7B | 128,000", " | ".join(head))) == READ


def test_d25_one_model_two_values_outside_a_table(monkeypatch: pytest.MonkeyPatch) -> None:
    own = "Widget 7B - docs.acme.example"
    top = "<h2>Widget 7B</h2>"
    output = "Max output: 8,192 tokens"
    # two lines give this model two values: refused from either line
    for title, body in (
            (own, f"{top}<p>{WINDOW}</p><p>{BIGGER}</p>"),
            (own, f"{top}<h3>Standard</h3><p>{WINDOW}</p><h3>Batch</h3><p>{BIGGER}</p>"),
            (own, f"{top}<ul><li>{WINDOW}</li><li>{output}</li><li>{BIGGER}</li></ul>"),
            (own, f"<h2>Standard</h2><p>{WINDOW}</p><h2>Batch</h2><p>{BIGGER}</p>"),
            (MODELS, f"{top}<p>{WINDOW}</p><p>Some text.</p><p>{BIGGER}</p>")):
        for quote in (WINDOW, BIGGER):
            assert outcome(checked(body, quote, title=title)) == ABOUT_BOTH, (body, quote)
    first = "Widget 7B has a context window of 128,000 tokens."
    second = "Widget 7B has a context window of 256,000 tokens."
    body = f"<p>{first}</p><h2>Notes</h2><p>{second}</p>"
    for quote in (first, second):
        assert outcome(checked(body, quote, title=MODELS)) == ABOUT_BOTH, quote
    # whatever line the quote is on: a row of a table, and the other value on a text line
    head = ["Spec", "Value"]
    body = top + table(["Context window", "128,000"], header=head) + f"<p>{BIGGER}</p>"
    assert outcome(checked(body, "Context window | 128,000", "Spec | Value")) == ABOUT_BOTH
    # the same for a yes or a no
    body = f"{top}<p>Supports streaming.</p><p>Streaming: No</p>"
    assert outcome(checked(body, "Supports streaming.", facet=STREAMING)) == ABOUT_BOTH
    # the same value written another way, and another fact's line, are no second value
    for other in ("Context window: 128K tokens", output, "Some text with 256,000 in it."):
        body = f"{top}<p>{WINDOW}</p><p>{other}</p>"
        assert proves(checked(body, WINDOW, title=own), 128000), other
    # a value that is not this model's is no second value of it: under another model's
    # heading, in a section that names no model, beside another model's name, or planned
    small = "Context window: 32,000 tokens"
    others = OTHERS + ("Gizmo 3",)
    body = f"{top}<p>{WINDOW}</p><h2>Gizmo 3</h2><p>{small}</p>"
    assert proves(checked(body, WINDOW, title=MODELS, others=others), 128000)
    body = f"<p>{WINDOW}</p><h2>Gizmo 3</h2><p>{small}</p>"
    assert proves(checked(body, WINDOW, title=own, others=others), 128000)
    body = f"{top}<p>{WINDOW}</p><h2>Changelog</h2><p>{small}</p>"
    assert proves(checked(body, WINDOW, title=MODELS), 128000)
    for other in ("Widget 7B Pro context window: 256,000 tokens",
                  "Context window: 256,000 tokens (planned)"):
        body = f"{top}<p>{WINDOW}</p><p>{other}</p>"
        assert proves(checked(body, WINDOW, title=own), 128000), other
    # the result keeps the quote's span and the rule, and no value
    got = checked(f"{top}<p>{WINDOW}</p><p>{BIGGER}</p>", BIGGER, title=own)
    assert (got.rule, got.value, [s.role for s in got.spans]) == ("tokens@1", None, ["quote"])
    # the cost: only a line from which the rule reads another value is checked in full. Of
    # 5,000 lines, half of them with a number, none is.
    calls: list[Answer] = []
    inner = proof._check

    def counted(*args: Any) -> Checked:
        calls.append(args[0])
        return inner(*args)

    monkeypatch.setattr(proof, "_check", counted)
    filler = "".join(f"<p>Up to {n} a minute.</p><p>Some text.</p>" for n in range(2500))
    twice = "<p>Context window: 128K tokens</p>"
    body = f"{top}<p>{WINDOW}</p>{filler}{twice}"
    shown = page(body, own)
    assert len(shown.lines) > 5000 and not shown.truncated
    assert proves(checked(body, WINDOW, title=own), 128000)
    assert len(calls) == 1
    calls.clear()
    assert outcome(checked(f"{top}<p>{WINDOW}</p>{filler}<p>{BIGGER}</p>", WINDOW,
                           title=own)) == ABOUT_BOTH
    assert len(calls) == 2
    # the second look reads the page as the reader was shown it, up to the cut of a long page
    calls.clear()
    past = "".join(f"<p>Up to {n} requests in every minute.</p><p>Some more text.</p>"
                   for n in range(2500))
    cut = f"{top}<p>{WINDOW}</p>{past}<p>{BIGGER}</p>"
    assert page(cut, own).truncated
    assert proves(checked(cut, WINDOW, title=own), 128000)
    assert len(calls) == 1
    # however many lines are checked, a line above them is asked once whether it names a model
    calls.clear()
    asked: list[str] = []
    names = proof._names_a_model

    def counting(text: str, model: Context) -> bool:
        asked.append(text)
        return names(text, model)

    monkeypatch.setattr(proof, "_names_a_model", counting)
    many = "".join(f"<p>Context size: {n + 1}K</p><p>Some text.</p>" for n in range(200))
    body = f"{top}<p>{WINDOW}</p><h2>Gizmo 3</h2>{many}"
    assert proves(checked(body, WINDOW, title=own, others=others), 128000)
    assert len(calls) == 200  # the quote, and each of the 200 lines but "Context size: 128K"
    assert len(asked) <= 2 * len(page(body, own).lines)


# ── the page as the check is given it, and what stands around a value ───────────────────


@pytest.mark.parametrize("facet, body, quotes, support", [
    (CONTEXT, "<p>Context window: 128000<sup>1</sup></p>",
     ("Context window: 1280001", "Context window: 128000 1", "Context window: 128000"), ()),
    (OUTPUT, table(["Max output tokens", "4096<sup>1</sup>"], header=["Spec", "Value"]),
     ("Max output tokens | 40961", "Max output tokens | 4096 1", "Max output tokens | 4096"),
     ("Spec | Value",)),
    (OUTPUT, "<p>Max output tokens: 8192<a href='#fn1'>2</a></p>",
     ("Max output tokens: 81922", "Max output tokens: 8192 2", "Max output tokens: 8192"), ()),
    (RELEASE, "<p>Released March 1<sup>2</sup>, 2026</p>",
     ("Released March 12, 2026", "Released March 1 2, 2026", "Released March 1"), ()),
])
def test_g1_a_mark_after_a_number_is_never_part_of_it(facet, body, quotes, support) -> None:
    for quote in quotes:
        got = checked(body, quote, *support, facet=facet, title="Widget 7B - docs.acme.example")
        assert got.status == "failed" and got.value is None, quote
    # the words as a tag joined them are on no line
    got = checked(body, quotes[0], *support, facet=facet, title="Widget 7B - docs.acme.example")
    assert outcome(got) == ("failed", "no_proof", "on_page")


def test_g1_a_tag_around_a_number_or_before_a_letter_changes_nothing() -> None:
    own = "Widget 7B - docs.acme.example"
    bold = "<p>Context window: <b>128,000</b> tokens</p>"
    assert proves(checked(bold, "Context window: 128,000 tokens", title=own), 128000)
    first = "<p><b>128,000</b> tokens context window</p>"
    assert proves(checked(first, "128,000 tokens context window", title=own), 128000)
    day = "<p>Released March 1<sup>st</sup>, 2026</p>"
    assert proves(checked(day, "Released March 1st, 2026", facet=RELEASE, title=own),
                  "2026-03-01")


ROWS_OF_MODELS = table(["Widget 7B", "256,000"], ["Gizmo 3", "64,000"],
                       header=["Model", "Context window"])
NAMED = "Widget 7B has a context window of 256,000 tokens."


def test_g2_the_nearest_heading_above_a_line_that_names_the_model() -> None:
    def under(heading: str) -> Checked:
        return checked(f"<h1>Models</h1><h2>{heading}</h2>" + ROWS_OF_MODELS,
                       "Widget 7B | 256,000", "Model | Context window", title=MODELS,
                       others=OTHERS + ("Gizmo 3",))

    for heading in ("Enterprise", "Realtime", "Fine-tuning", "Long-context beta",
                    "Provisioned throughput", "Widget 7B Enterprise", "Plans and limits",
                    "Prices are per million tokens."):
        assert outcome(under(heading)) == ABOUT_BOTH, heading
    # a heading made of words the check knows, model names among them
    for heading in ("Models", "Available models", "Model overview", "Rate limits", "Pricing",
                    "Token limits", "Technical specifications", "Widget 7B and Gizmo 3",
                    "Widget 7B", "Limits at a glance"):
        assert proves(under(heading), 256000), heading
    # in prose, and over a table whose columns are the models
    own = "Widget 7B - docs.acme.example"
    body = f"<h1>Widget 7B</h1><h2>Enterprise</h2><p>{NAMED}</p>"
    assert outcome(checked(body, NAMED, title=own)) == ABOUT_BOTH
    assert proves(checked(f"<h1>Widget 7B</h1><h2>Limits</h2><p>{NAMED}</p>", NAMED, title=own),
                  256000)
    head = ["Spec", "Widget 7B", "Widget 7B Pro"]
    compared = table(["Context window", "256,000", "512,000"], header=head)
    got = checked("<h2>Enterprise</h2>" + compared, "Context window | 256,000", " | ".join(head),
                  title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    got = checked("<h2>Limits</h2>" + compared, "Context window | 256,000", " | ".join(head),
                  title=MODELS)
    assert proves(got, 256000)
    # an earlier refusal keeps its reason: the rule is asked only once the value is read
    got = checked(f"<h1>Widget 7B</h1><h2>Enterprise</h2><p>{NAMED} Roughly.</p>",
                  f"{NAMED} Roughly.", title=own)
    assert outcome(got) == READ


def test_g2_a_short_lead_in_above_a_line_that_names_the_model() -> None:
    def after(lead: str, tail: str = ROWS_OF_MODELS) -> Checked:
        quote, support = ("Widget 7B | 256,000", ("Model | Context window",)) \
            if tail is ROWS_OF_MODELS else (NAMED, ())
        return checked(f"<h1>Models</h1><p>{lead}</p>" + tail, quote, *support, title=MODELS,
                       others=OTHERS + ("Gizmo 3",))

    for lead in ("With the long-context beta:", "Enterprise customers:",
                 "For fine-tuned models:", "Widget 7B Enterprise:",
                 "With the Widget 7B long-context beta:"):
        assert outcome(after(lead)) == ABOUT_BOTH, lead
        assert outcome(after(lead, f"<p>{NAMED}</p>")) == ABOUT_BOTH, lead
    # known words, a line that ends with no colon, and a line of more than four words
    for lead in ("Key limits:", "The models:", "Widget 7B and Gizmo 3:",
                 "Enterprise customers get more.",
                 "Long context is one of the five things to know:"):
        assert proves(after(lead), 256000), lead
        assert proves(after(lead, f"<p>{NAMED}</p>"), 256000), lead


def test_g2_the_nearest_one_cell_row_above_the_quotes_row() -> None:
    head = ["Model", "Context window"]
    others = OTHERS + ("Gizmo 3",)

    def models(*one_cell: str) -> Checked:
        rows = [[cell] for cell in one_cell] + [["Widget 7B", "256,000"], ["Gizmo 3", "64,000"]]
        return checked(table(*rows, header=head), "Widget 7B | 256,000", " | ".join(head),
                       title=MODELS, others=others)

    def spec(*one_cell: str, header: list[str] | None = None) -> Checked:
        rows = [[cell] for cell in one_cell] + [["Context window", "32,000"]]
        support = () if header is None else (" | ".join(header),)
        return checked("<h2>Widget 7B</h2>" + table(*rows, header=header),
                       "Context window | 32,000", *support, title=MODELS)

    # a line that names the model, and a line that names none
    for cell in ("Enterprise", "Realtime", "Long-context beta"):
        assert outcome(models(cell)) == ABOUT_BOTH, cell
        assert outcome(spec(cell, header=["Spec", "Value"])) == ABOUT_BOTH, cell
        assert outcome(spec(cell)) == ABOUT_BOTH, cell
    for cell in ("Limits", "Model details", "Widget 7B"):
        assert proves(models(cell), 256000), cell
        assert proves(spec(cell, header=["Spec", "Value"]), 32000), cell
    # the nearest one decides
    assert outcome(models("Limits", "Enterprise")) == ABOUT_BOTH
    assert proves(models("Enterprise", "Limits"), 256000)


SPEC = ["Spec", "Value"]


def test_d25_a_second_value_in_a_table() -> None:
    own = "Widget 7B - docs.acme.example"
    top = "<h1>Widget 7B</h1>"
    small = table(["Context window", "128,000"], header=SPEC)
    big = table(["Context window", "256,000"], header=SPEC)
    others = OTHERS + ("Gizmo 3",)
    # a line of text and a row of a table: refused from either
    body = f"{top}<p>{WINDOW}</p>{big}"
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    assert outcome(checked(body, "Context window | 256,000", "Spec | Value", title=own)) \
        == ABOUT_BOTH
    # two tables, each with a row for the fact
    for between in ("<p>More.</p>", "<h2>Details</h2>"):
        body = f"{top}{small}{between}{big}"
        for quote in ("Context window | 128,000", "Context window | 256,000"):
            assert outcome(checked(body, quote, "Spec | Value", title=own)) == ABOUT_BOTH, quote
    # two labels of the fact in one table
    body = top + table(["Context window", "128,000"], ["Max input tokens", "200,000"], header=SPEC)
    for quote in ("Context window | 128,000", "Max input tokens | 200,000"):
        assert outcome(checked(body, quote, "Spec | Value", title=own)) == ABOUT_BOTH, quote
    # two tables of models, each with a row for this model
    head = ["Model", "Context window"]
    body = table(["Widget 7B", "128,000"], ["Gizmo 3", "64,000"], header=head) + "<p>More.</p>" \
        + table(["Widget 7B", "256,000"], header=head)
    for quote in ("Widget 7B | 128,000", "Widget 7B | 256,000"):
        got = checked(body, quote, "Model | Context window", title=MODELS, others=others)
        assert outcome(got) == ABOUT_BOTH, quote
    # a line of text, and a row that names the model under the fact's header cell
    body = f"{top}<p>{WINDOW}</p>" + table(["Widget 7B", "256,000"], header=head)
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    # a row with no header row over it, and a table whose columns are the models
    body = f"{top}<p>{WINDOW}</p>" + table(["Context window", "256,000"])
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    compared = ["Spec", "Widget 7B", "Widget 7B Pro"]
    body = table(["Context window", "128,000", "512,000"], header=compared) + "<p>More.</p>" \
        + table(["Context window", "256,000", "512,000"], header=compared)
    got = checked(body, "Context window | 128,000", " | ".join(compared), title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    # the result keeps the quote's spans, the rule, and no value
    got = checked(f"{top}{small}<p>More.</p>{big}", "Context window | 128,000", "Spec | Value",
                  title=own)
    assert (got.rule, got.value, [s.role for s in got.spans]) \
        == ("tokens@1", None, ["quote", "header"])
    # the same value in a table, another model's row, a row under another model's heading and
    # another fact's row change nothing
    same = table(["Context window", "128K"], header=SPEC)
    assert proves(checked(f"{top}<p>{WINDOW}</p>{same}", WINDOW, title=own), 128000)
    named = table(["Widget 7B", "128,000"], ["Gizmo 3", "64,000"], header=head)
    assert proves(checked(f"{top}<p>{WINDOW}</p>{named}", WINDOW, title=own, others=others),
                  128000)
    got = checked(f"{top}<p>{WINDOW}</p>{named}", "Widget 7B | 128,000", "Model | Context window",
                  title=own, others=others)
    assert proves(got, 128000)
    body = f"<h2>Widget 7B</h2><p>{WINDOW}</p><h2>Gizmo 3</h2>{big}"
    assert proves(checked(body, WINDOW, title=MODELS, others=others), 128000)
    output = table(["Max output tokens", "8,192"], header=SPEC)
    assert proves(checked(f"{top}<p>{WINDOW}</p>{output}", WINDOW, title=own), 128000)


def test_d25_each_line_is_checked_where_it_stands() -> None:
    own = "Widget 7B - docs.acme.example"
    top = "<h1>Widget 7B</h1>"
    # the other value on two equal lines
    body = f"{top}<p>{WINDOW}</p><h2>Summary</h2><p>{BIGGER}</p><h2>Details</h2><p>{BIGGER}</p>"
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    body = f"{top}<p>{WINDOW}</p><p>{BIGGER}</p><p>{BIGGER}</p>"
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    # the other value on a line whose words are part of the quote's line
    for first, second in (("Input: Text", "Input: Text, image"),
                          ("Input: Text, image", "Input: Text")):
        body = f"{top}<p>{first}</p><p>{second}</p>"
        got = checked(body, "Input: Text, image", facet=INPUT, title=own)
        assert outcome(got) == ABOUT_BOTH, first
    # the same value on two equal lines changes nothing
    body = f"{top}<p>{WINDOW}</p><p>Context size: 128K</p><p>Context size: 128K</p>"
    assert proves(checked(body, WINDOW, title=own), 128000)


def test_d21_two_rows_whose_first_cells_differ_by_a_mark() -> None:
    own = "Widget 7B - docs.acme.example"
    head = ["Model", "Context window"]
    for mark in ("*", "†", " ‡", "**", " (*)", ":"):
        # under a header row, whichever row comes first
        for rows in ((["Context window", "128,000"], [f"Context window{mark}", "256,000"]),
                     ([f"Context window{mark}", "256,000"], ["Context window", "128,000"])):
            body = table(*rows, header=SPEC)
            got = checked(body, "Context window | 128,000", "Spec | Value", title=own)
            assert outcome(got) == ABOUT_BOTH, mark
            got = checked(body, f"Context window{mark} | 256,000", "Spec | Value", title=own)
            assert got.status == "failed" and got.value is None, mark
            # and with no header row
            got = checked(table(*rows), "Context window | 128,000", title=own)
            assert outcome(got) == ABOUT_BOTH, mark
        # the same in a table of models
        for rows in ((["Widget 7B", "128,000"], [f"Widget 7B{mark}", "256,000"]),
                     ([f"Widget 7B{mark}", "256,000"], ["Widget 7B", "128,000"])):
            body = table(*rows, header=head)
            got = checked(body, "Widget 7B | 128,000", "Model | Context window", title=MODELS)
            assert outcome(got) == ABOUT_BOTH, mark
            got = checked(body, f"Widget 7B{mark} | 256,000", "Model | Context window",
                          title=MODELS)
            assert got.status == "failed" and got.value is None, mark
    # the same value beside a mark changes nothing
    body = table(["Context window", "128,000"], ["Context window*", "128K"], header=SPEC)
    assert proves(checked(body, "Context window | 128,000", "Spec | Value", title=own), 128000)
    body = table(["Widget 7B", "128,000"], ["Widget 7B†", "128K"], header=head)
    got = checked(body, "Widget 7B | 128,000", "Model | Context window", title=MODELS)
    assert proves(got, 128000)


def test_g3_the_second_look_checks_a_bounded_number_of_lines(
        monkeypatch: pytest.MonkeyPatch) -> None:
    assert proof.MAX_OTHER_LINES == 400
    own = "Widget 7B - docs.acme.example"
    top = "<h2>Widget 7B</h2>"
    others = OTHERS + ("Gizmo 3",)
    calls: list[Answer] = []
    inner = proof._check

    def counted(*args: Any) -> Checked:
        calls.append(args[0])
        return inner(*args)

    monkeypatch.setattr(proof, "_check", counted)

    def body(count: int, last: str = "") -> str:
        # each line gives another model another size: the check refuses it at its heading
        many = "".join(f"<p>Context size: {n + 1}K</p>" for n in range(count))
        return f"{top}<p>{WINDOW}</p><h2>Gizmo 3</h2>{many}{last}"

    # as many lines as the bound: each is checked, and the quote is proved
    assert proves(checked(body(400), WINDOW, title=own, others=others), 128000)
    assert len(calls) == 400  # the quote, and each of the 400 lines but "Context size: 128K"
    calls.clear()
    assert proves(checked(body(401), WINDOW, title=own, others=others), 128000)
    assert len(calls) == 401
    # one more: the quote is refused, and no line past the bound is checked
    calls.clear()
    assert outcome(checked(body(402), WINDOW, title=own, others=others)) == ABOUT_BOTH
    assert len(calls) == 401
    calls.clear()
    got = checked(body(5000), WINDOW, title=own, others=others)
    assert outcome(got) == ABOUT_BOTH and got.value is None
    assert (got.rule, [s.role for s in got.spans]) == ("tokens@1", ["quote"])
    assert len(calls) == 401
    # rows count as lines do
    calls.clear()
    rows = table(*(["Context size", f"{n + 1}K"] for n in range(500)), header=SPEC)
    got = checked(f"{top}<p>{WINDOW}</p><h2>Gizmo 3</h2>{rows}", WINDOW, title=own, others=others)
    assert outcome(got) == ABOUT_BOTH and len(calls) == 401
    # a second value among the lines checked decides before the bound does
    calls.clear()
    got = checked(body(5000).replace(f"<p>{WINDOW}</p>", f"<p>{WINDOW}</p><p>{BIGGER}</p>"),
                  WINDOW, title=own, others=others)
    assert outcome(got) == ABOUT_BOTH and len(calls) == 2
    # a line or a row that names another model needs no check, however many there are
    calls.clear()
    named = "".join(f"<p>Gizmo 3 has a context size of {n + 1}K.</p>" for n in range(1000))
    assert proves(checked(f"{top}<p>{WINDOW}</p>{named}", WINDOW, title=own, others=others),
                  128000)
    assert len(calls) == 1
    calls.clear()
    listed = table(["Widget 7B", "128,000"], *(["Gizmo 3", f"{n + 1},000"] for n in range(1000)),
                   header=["Model", "Context window"])
    got = checked(listed, "Widget 7B | 128,000", "Model | Context window", title=MODELS,
                  others=others)
    assert proves(got, 128000) and len(calls) == 1


def test_g3_many_lines_that_only_the_last_step_refuses_are_bounded() -> None:
    labels = ("Context size", "Token context", "Input context", "Context length", "Context window")
    lines = "".join(f"<p>{label}: {n}</p>" for label in labels for n in range(1, 881))
    body = f"<h1>Widget 7B</h1><p>{WINDOW}</p>{lines}"
    shown = page(body)
    assert len(shown.lines) == 4402 and not shown.truncated
    began = time.monotonic()
    got = check_answer(ans(WINDOW), shown, ctx())
    assert time.monotonic() - began < 10
    assert outcome(got) == ABOUT_BOTH


def test_d25_rows_that_give_two_more_values_are_a_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    top = "<h1>Widget 7B</h1>"
    head = ["Model", "Context window"]
    others = OTHERS + ("Gizmo 3",)
    more = (["Context window", "256,000"], ["Context window", "512,000"])
    # a line of text, and a table whose rows give two more values
    for rows in (table(*more, header=SPEC), table(*more)):
        for body in (f"{top}<p>{WINDOW}</p>{rows}", f"{top}{rows}<p>{WINDOW}</p>"):
            assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
    # a line of text, and a table that gives its value and one more, under a mark too
    for label in ("Context window", "Context window*"):
        for rows in (table(["Context window", "128,000"], [label, "256,000"], header=SPEC),
                     table([label, "256,000"], ["Context window", "128,000"], header=SPEC),
                     table(["Context window", "128,000"], [label, "256,000"])):
            body = f"{top}<p>{WINDOW}</p>{rows}"
            assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
    # a row, and another table whose rows give two more values
    body = top + table(["Context window", "128,000"], header=SPEC) + "<h2>Limits</h2>" \
        + table(*more, header=SPEC)
    assert outcome(checked(body, "Context window | 128,000", "Spec | Value", title=own)) \
        == ABOUT_BOTH
    # the same in tables of models
    line = "Widget 7B has a context window of 128,000 tokens."
    twice = table(["Widget 7B", "256,000"], ["Widget 7B", "512,000"], ["Gizmo 3", "64,000"],
                  header=head)
    got = checked(f"<p>{line}</p>{twice}", line, title=MODELS, others=others)
    assert outcome(got) == ABOUT_BOTH
    both = table(["Widget 7B", "128,000"], ["Widget 7B", "256,000"], header=head)
    got = checked(f"<p>{line}</p>{both}", line, title=MODELS, others=others)
    assert outcome(got) == ABOUT_BOTH
    body = table(["Widget 7B", "128,000"], header=head) + "<h2>Details</h2>" \
        + table(["Widget 7B", "256,000"], ["Widget 7B", "512,000"], header=head)
    got = checked(body, "Widget 7B | 128,000", "Model | Context window", title=MODELS,
                  others=others)
    assert outcome(got) == ABOUT_BOTH
    # rows that give the quote's value, however they write it, are no second value
    same = table(["Context window", "128,000"], ["Context window", "128K"],
                 ["Context window*", "128,000 tokens"], header=SPEC)
    assert proves(checked(f"{top}<p>{WINDOW}</p>{same}", WINDOW, title=own), 128000)
    # and rows under another model's heading give this model nothing
    body = f"<h2>Widget 7B</h2><p>{WINDOW}</p><h2>Gizmo 3</h2>" + table(*more, header=SPEC)
    assert proves(checked(body, WINDOW, title=MODELS, others=others), 128000)


def test_g2_a_word_above_another_statement_hides_no_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    top = "<h1>Widget 7B</h1>"
    named = "Widget 7B has a context window of 256,000 tokens."
    head = ["Model", "Context window"]
    for word in ("More", "Enterprise", "Long-context beta"):
        # another line that names the model, under a heading and under a short lead-in
        for above in (f"<h2>{word}</h2>", f"<p>{word}:</p>"):
            body = f"{top}<p>{WINDOW}</p>{above}<p>{named}</p>"
            assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
            assert outcome(checked(body, named, title=own)) == ABOUT_BOTH, body
        # another row that names the model, under such a heading
        body = table(["Widget 7B", "128,000"], header=head) + f"<h2>{word}</h2>" \
            + table(["Widget 7B", "256,000"], header=head)
        for quote in ("Widget 7B | 128,000", "Widget 7B | 256,000"):
            got = checked(body, quote, "Model | Context window", title=MODELS)
            assert outcome(got) == ABOUT_BOTH, body
        # another row, under a one-cell row of its table
        body = f"{top}<p>{WINDOW}</p>" + table([word], ["Context window", "256,000"], header=SPEC)
        assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
    # the same value there is no second value
    again = "Widget 7B has a context window of 128,000 tokens."
    body = f"{top}<p>{WINDOW}</p><h2>More</h2><p>{again}</p>"
    assert proves(checked(body, WINDOW, title=own), 128000)
    body = f"{top}<p>{WINDOW}</p>" + table(["More"], ["Context window", "128K"], header=SPEC)
    assert proves(checked(body, WINDOW, title=own), 128000)


def test_g3_the_rows_read_beside_the_rows_checked_are_bounded() -> None:
    assert proof.MAX_OTHER_ROWS == 2000
    own = "Widget 7B - docs.acme.example"
    # ten tables of 200 rows, one of them for the fact: beside each such row, its table's 200
    one = table(["Context window", "128,000"],
                *(["Requests per minute", str(n)] for n in range(199)), header=SPEC)
    last = table(["Context window", "128,000"], header=SPEC)
    full = f"<h1>Widget 7B</h1><p>{WINDOW}</p>" + one * 10
    shown = page(full + last, title=own)
    assert len(shown.lines) == 2014 and not shown.truncated
    assert proof._shown(shown)[-1] == fold("Context window | 128,000")  # shown to the reader
    assert proves(checked(full, WINDOW, title=own), 128000)
    # one row more, in a table of its own: the answer is refused
    assert outcome(checked(full + last, WINDOW, title=own)) == ABOUT_BOTH


def test_g3_a_table_of_many_rows_for_the_fact_is_read_within_the_bound() -> None:
    own = "Widget 7B - docs.acme.example"
    rows = table(*(["Context window", "128,000"] for _ in range(300)), header=SPEC)
    # beside a line of text
    began = time.monotonic()
    got = checked(f"<h1>Widget 7B</h1><p>{WINDOW}</p>{rows}", WINDOW, title=own)
    assert time.monotonic() - began < 10
    assert outcome(got) == ABOUT_BOTH
    # and beside a row of the same table
    quoted = table(["Context window", "128,000 tokens"],
                   *(["Context window", "128,000"] for _ in range(300)), header=SPEC)
    began = time.monotonic()
    got = checked(f"<h1>Widget 7B</h1>{quoted}", "Context window | 128,000 tokens",
                  "Spec | Value", title=own)
    assert time.monotonic() - began < 10
    assert outcome(got) == ABOUT_BOTH
    # a table of few such rows is read whole
    few = table(*(["Context window", "128,000"] for _ in range(20)), header=SPEC)
    assert proves(checked(f"<h1>Widget 7B</h1><p>{WINDOW}</p>{few}", WINDOW, title=own), 128000)


def test_g4_another_models_heading_over_the_section_beside() -> None:
    own = "Widget 7B - docs.acme.example"
    others = OTHERS + ("Gizmo 3",)
    big = table(["Context window", "256,000"], header=SPEC)
    for sibling in ("Widget 7B Pro", "Gizmo 3", "The Widget 7B Pro", "Widget 7B Pro and Gizmo 3",
                    "Widget 7B Mini", "Widget 7B Pro:"):
        for body, quote, support in (
                (f"<h4>{sibling}</h4><h3>Limits</h3><p>{BIGGER}</p>", BIGGER, ()),
                (f"<h3>{sibling}</h3><h3>Specifications</h3><p>{BIGGER}</p>", BIGGER, ()),
                (f"<h2>{sibling}</h2><p>Our largest.</p><h2>Specifications</h2>{big}",
                 "Context window | 256,000", ("Spec | Value",)),
                (f"<h1>Widget 7B</h1><h2>{sibling}</h2><p>Faster.</p><h2>Limits</h2>"
                 f"<p>{BIGGER}</p>", BIGGER, ()),
                (f"<h2>{sibling}</h2><h2>Pricing</h2><p>Per token.</p><h2>Limits</h2>"
                 f"<p>{BIGGER}</p>", BIGGER, ())):
            got = checked(body, quote, *support, title=own, others=others)
            assert outcome(got) == ABOUT_BOTH, body
    # a heading that names this model too, or holds a word the check does not know, is no
    # other model's section: the value under the next heading is this model's
    for pointer in ("Compare with Widget 7B Pro", "Widget 7B and Widget 7B Pro",
                    "Migrating from Gizmo 3", "Widget 7B", "Widget 7B Pro pricing changes"):
        body = f"<h1>Widget 7B</h1><h2>{pointer}</h2><p>Faster.</p><h2>Limits</h2><p>{WINDOW}</p>"
        assert proves(checked(body, WINDOW, title=own, others=others), 128000), pointer
    # the nearest such heading decides, and one above an ancestor that names this model is
    # no heading of the value's section
    body = f"<h2>Widget 7B Pro</h2><h2>Widget 7B</h2><h2>Limits</h2><p>{WINDOW}</p>"
    assert proves(checked(body, WINDOW, title=own), 128000)
    body = f"<h2>Widget 7B Pro</h2><p>Faster.</p><h2>Widget 7B</h2><h3>Limits</h3><p>{WINDOW}</p>"
    assert proves(checked(body, WINDOW, title=MODELS), 128000)
    # a line that names the model itself is its own statement
    named = "Widget 7B has a context window of 128,000 tokens."
    body = f"<h2>Widget 7B Pro</h2><h2>Notes</h2><p>{named}</p>"
    assert proves(checked(body, named, title=MODELS), 128000)
    # an earlier refusal keeps its reason
    body = f"<h3>Widget 7B Pro</h3><h3>Specifications</h3><p>{BIGGER}</p>"
    assert outcome(checked(body, BIGGER, title=MODELS)) == ABOUT_OTHER
    # G4 is asked of the quote: the line under the other model's heading is read for a second
    # value as any other line is (D25), and the page refuses whichever line is quoted
    body = (f"<h2>Widget 7B Pro</h2><h2>Specs</h2><p>Context size: 256K</p>"
            f"<h2>Widget 7B</h2><h2>Specs</h2><p>{WINDOW}</p>")
    assert outcome(checked(body, WINDOW, title=FAMILY)) == ABOUT_BOTH
    assert outcome(checked(body, "Context size: 256K", title=FAMILY)) == ABOUT_BOTH


def test_g4_a_value_after_another_models_section_is_still_a_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    others = OTHERS + ("Gizmo 3",)
    # "Limits" closes "Related models": the line under it is this model's, and it is read
    # for a second value whatever heading stands over the section beside it (D25)
    body = (f"<h1>Widget 7B</h1><p>{WINDOW}</p><h2>Related models</h2><h3>Gizmo 3</h3>"
            f"<p>Faster.</p><h2>Limits</h2><p>{BIGGER}</p>")
    assert outcome(checked(body, WINDOW, title=own, others=others)) == ABOUT_BOTH
    # so is a row under it
    row = body.replace(f"<p>{BIGGER}</p>", table(["Context window", "256,000"], header=SPEC))
    assert outcome(checked(row, WINDOW, title=own, others=others)) == ABOUT_BOTH
    # the same page without the other model's heading
    plain = body.replace("<h3>Gizmo 3</h3>", "")
    assert outcome(checked(plain, WINDOW, title=own, others=others)) == ABOUT_BOTH
    # quoted, the line after the other model's section is refused (G4)
    assert outcome(checked(body, BIGGER, title=own, others=others)) == ABOUT_BOTH


def test_b18_a_verb_before_the_model_on_another_line_hides_no_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    h1 = "<h1>Widget 7B</h1>"
    # a verb before this model's name or "the model" is asked of the quote: another line is
    # read without that for a second value (D25), in either order of the two lines
    told = "256,000 tokens is the Widget 7B context window."
    for body in (f"{h1}<p>{WINDOW}</p><p>{told}</p>", f"{h1}<p>{told}</p><p>{WINDOW}</p>"):
        assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
        assert outcome(checked(body, told, title=own)) == READ, body  # quoted
    body = f"{h1}<p>{WINDOW}</p><p>Context window: 256,000 tokens is the model limit</p>"
    assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH
    body = f"{h1}<p>Streaming: not supported</p><p>Streaming is Widget 7B supported</p>"
    got = checked(body, "Streaming: not supported", facet=STREAMING, title=own)
    assert outcome(got) == ABOUT_BOTH
    got = checked(body, "Streaming is Widget 7B supported", facet=STREAMING, title=own)
    assert outcome(got) == READ
    # so is a row beside the quote's row, also one too long to be quoted (D21)
    long = " ".join(["See the guide for details."] * 14)
    for cell in ("256,000 tokens is the model limit", "256,000 tokens is the Widget 7B limit"):
        rows = (["Context window", "128,000", "Guide"], ["Context window", cell, long])
        under = table(*rows, header=[*SPEC, "Details"])
        for body, support in ((under, ("Spec | Value | Details",)),
                              (table(rows[0][:2], rows[1]), ())):
            got = checked(h1 + body, "Context window | 128,000", *support, title=own)
            assert outcome(got) == ABOUT_BOTH, (cell, support)


def test_g5_none_on_another_line_or_row_is_read_as_a_no() -> None:
    own = "Widget 7B - docs.acme.example"
    h1 = "<h1>Widget 7B</h1>"
    # G5 is asked of the quote: on another row or line, "none" is read as a no, and a yes
    # that is quoted beside it is refused (D21, D25)
    rows = h1 + table(["Reasoning effort", "Supported"], ["Reasoning effort", "none"], header=SPEC)
    got = checked(rows, "Reasoning effort | Supported", "Spec | Value", facet=EFFORT, title=own)
    assert outcome(got) == ABOUT_BOTH
    lines = f"{h1}<p>Reasoning effort: low, medium, high</p><p>Reasoning effort: none</p>"
    got = checked(lines, "Reasoning effort: low, medium, high", facet=EFFORT, title=own)
    assert outcome(got) == ABOUT_BOTH
    mixed = h1 + "<p>Reasoning effort: supported</p>" \
        + table(["Reasoning effort", "none"], header=SPEC)
    got = checked(mixed, "Reasoning effort: supported", facet=EFFORT, title=own)
    assert outcome(got) == ABOUT_BOTH
    # a row too long to be quoted, beside the quote's row, with a header row and with none
    long = " ".join(["See the guide for details."] * 14)
    pair = (["Reasoning effort", "Supported", "Guide"], ["Reasoning effort", "none", long])
    under = table(*pair, header=[*SPEC, "Details"])
    for body, support in ((under, ("Spec | Value | Details",)),
                          (table(pair[0][:2], pair[1]), ())):
        got = checked(h1 + body, "Reasoning effort | Supported", *support, facet=EFFORT,
                      title=own)
        assert outcome(got) == ABOUT_BOTH, support
    # quoted, "none" is refused
    assert outcome(checked(lines, "Reasoning effort: none", facet=EFFORT, title=own)) == READ
    got = checked(rows, "Reasoning effort | none", "Spec | Value", facet=EFFORT, title=own)
    assert outcome(got) == READ
    # whatever the caller's context says of the line: the check sets that itself
    marked = dataclasses.replace(ctx(EFFORT), other=True)
    got = check_answer(ans("Reasoning effort: none"), page(lines, title=own), marked)
    assert outcome(got) == READ


def test_a_quote_that_stands_in_its_line_many_times_is_placed_in_bounded_time() -> None:
    for quote, count in (("7", 44000), ("1.1", 20000)):
        shown = page("<p>" + f"{quote} " * count + "</p>")
        assert len(shown.lines) == 1 and not shown.truncated
        began = time.monotonic()
        got = check_answer(ans(quote), shown, ctx())
        assert time.monotonic() - began < 3, quote
        assert outcome(got) == ("failed", "no_proof", "about_fact"), quote


def test_where_a_quote_cuts_a_word_or_a_number() -> None:
    def cuts(text: str, start: int, end: int) -> bool:
        # A4, A13, written out over the whole text on each side of the quote
        first, last = text[start], text[end - 1]

        def digit(at: int) -> bool:
            return 0 <= at < len(text) and text[at].isdigit()

        return bool(
            (re.match(r"\w", first) and start > 0 and re.match(r"\w", text[start - 1]))
            or (re.match(r"\w", last) and end < len(text) and re.match(r"\w", text[end]))
            or (re.match(r"\d", first) and re.search(r"\d[.,]$", text[:start]))
            or (re.match(r"\d", last) and re.match(r"[.,]\d", text[end:]))
            or (first in ".," and digit(start - 1) and digit(start + 1))
            or (last in ".," and digit(end - 2) and digit(end)))

    for text in ("context window: 128,000 tokens", "1.1 1.1 1.1", "up to 1,048,576 tokens.",
                 "v2.5 and 2.5.1, then 3,5", "7 7 7", "a,b.c 1,a 2.b ,3 .4", "128k, 256k; 1m.",
                 "٣,٤ and ３.５"):
        for start in range(len(text)):
            for end in range(start + 1, len(text) + 1):
                assert proof._cuts_a_token(text, start, end) == cuts(text, start, end), \
                    (text, start, end)
    assert proof._cuts_a_token("context window: 128,000 tokens", 16, 19)       # "128" of 128,000
    assert not proof._cuts_a_token("context window: 128,000 tokens", 16, 23)   # "128,000"


# ── the caller's errors ─────────────────────────────────────────────────────────────────


def _malformed_contexts(good: Context) -> list:
    out: list = [None, "model.context_window", {"facet": CONTEXT},
                 dataclasses.replace(good, facet=None), dataclasses.replace(good, facet=7),
                 dataclasses.replace(good, facet=["model.context_window"]),
                 dataclasses.replace(good, related=None),
                 dataclasses.replace(good, related=[("model.max_output_tokens", 8192)]),
                 dataclasses.replace(good, related="model.max_output_tokens"),
                 dataclasses.replace(good, today=None),
                 dataclasses.replace(good, today=datetime(2026, 12, 9, 12, 0)),
                 dataclasses.replace(good, today="2026-12-09"),
                 dataclasses.replace(good, today=20261209)]
    for names in (None, "Widget 7B", (None,), ("Widget 7B", ""), ("Widget 7B", 7), {"Widget 7B"},
                  (b"Widget 7B",), {"Widget 7B": 1}, 7):
        out.append(dataclasses.replace(good, names=names))
        out.append(dataclasses.replace(good, others=names))
    return out


@pytest.mark.parametrize("facet", [CONTEXT, RELEASE, STREAMING, INPUT])
def test_a_context_of_the_wrong_shape_is_a_value_error(facet: str) -> None:
    line = {CONTEXT: WINDOW, RELEASE: "Released March 5, 2026", STREAMING: "Streaming: Yes",
            INPUT: "Input: Text"}[facet]
    shown = page(f"<p>{line}</p>")
    good = ctx(facet)
    assert check_answer(ans(line), shown, good).status == "proved"
    for bad in _malformed_contexts(good):
        with pytest.raises(ValueError):
            check_answer(ans(line), shown, bad)
        with pytest.raises(ValueError):  # whatever the answer is
            check_answer(None, shown, bad)
    # a list of names is as good as a tuple, and a mapping of any kind is one
    lists = dataclasses.replace(good, names=list(NAMES), others=list(OTHERS),
                                related=MappingProxyType({}))
    assert check_answer(ans(line), shown, lists) == check_answer(ans(line), shown, good)
    assert check_answer(ans(line), shown, dataclasses.replace(good, others=())).status == "proved"


def test_a_page_that_page_lines_did_not_make_is_a_value_error() -> None:
    shown = page(f"<p>{WINDOW}</p>")
    text = Line(WINDOW, "text")
    for bad in (None, WINDOW, f"<p>{WINDOW}</p>".encode(), object(), [text], (text,),
                PageLines("Widget 7B", [text], False), PageLines("Widget 7B", (WINDOW,), False),
                PageLines(None, (text,), False), PageLines("Widget 7B", None, False),
                PageLines("Widget 7B", (Line(None, "text"),), False),
                PageLines("Widget 7B", (Line(WINDOW, "paragraph"),), False),
                PageLines("Widget 7B", (Line(WINDOW, "row", table=0, cells=[WINDOW]),), False),
                PageLines("Widget 7B", (Line(WINDOW, "row", table=0, cells=(7,)),), False),
                PageLines("Widget 7B", (Line(WINDOW, "row", table="0", cells=(WINDOW,)),), False),
                PageLines("Widget 7B", (Line(WINDOW, "heading", level="2"),), False)):
        with pytest.raises(ValueError):
            check_answer(ans(WINDOW), bad, ctx())
    # a page made by hand of the same parts is a page
    made = PageLines(shown.title, (text,), False)
    assert made == shown and proves(check_answer(ans(WINDOW), made, ctx()), 128000)


def test_a_fact_with_no_proof_block_is_a_value_error_and_no_answer_is() -> None:
    shown = page(f"<p>{WINDOW}</p>")
    with pytest.raises(ValueError):
        check_answer(ans(WINDOW), shown, ctx("model.no_such_fact"))
    unproved = next(f.id for f in default().facets() if f.proof is None)
    with pytest.raises(ValueError):
        check_answer(ans(WINDOW), shown, ctx(unproved))
    for answer in (None, WINDOW, Answer(7, (), None), Answer(WINDOW, None, None),
                   Answer(WINDOW, [WINDOW], None), Answer(WINDOW, (None,), None),
                   Answer(WINDOW, (), object()), Answer(WINDOW, (WINDOW,) * 3, None)):
        assert outcome(check_answer(answer, shown, ctx())) == ("failed", "no_proof", "answer")


def test_g6_a_title_inside_a_drawing_scopes_no_value() -> None:
    def got(doc: str) -> Checked:
        return check_answer(ans(WINDOW), page_lines(doc.encode()), ctx())

    line = f"<p>{WINDOW}</p>"
    for drawing in ("<svg><title>Widget 7B</title></svg>",
                    "<svg><g><title>Widget 7B</title></g></svg>",
                    "<SVG><TITLE>Widget 7B</TITLE></SVG>", "<svg><title>Widget 7B</title>"):
        assert outcome(got(f"<html><body>{drawing}{line}</body></html>")) == ABOUT_OTHER, drawing
        # under the page's own title that names no model
        doc = f"<html><head><title>{MODELS}</title></head><body>{drawing}{line}</body></html>"
        assert outcome(got(doc)) == ABOUT_OTHER, drawing
    # the page's own title scopes the value, whatever a drawing is called
    for doc in (f"<title>Widget 7B</title>{line}",
                f"<html><body><title>Widget 7B</title>{line}</body></html>",
                f"<svg><title>Gizmo 3</title></svg><title>Widget 7B</title>{line}",
                f"<title>Widget 7B</title><svg><title>Gizmo 3</title></svg>{line}"):
        assert proves(got(doc), 128000), doc


@pytest.mark.parametrize("cell", ["256<b>000</b>", "256000<sup>1</sup>", "256<span>000</span>",
                                  "256000<a href='#f1'>2</a>"])
def test_g1_a_number_that_a_tag_parts_is_still_a_second_value(cell: str) -> None:
    own = "Widget 7B - docs.acme.example"
    # in another row for the same model, under a header and with none (D21)
    models = table(["Widget 7B", "128,000"], ["Widget 7B", cell],
                   header=["Model", "Context window"])
    got = checked(models, "Widget 7B | 128,000", "Model | Context window", title=MODELS)
    assert outcome(got) == ABOUT_BOTH
    spec = table(["Context window", "128,000"], ["Context window", cell], header=SPEC)
    assert outcome(checked(spec, "Context window | 128,000", "Spec | Value", title=own)) \
        == ABOUT_BOTH
    bare = table(["Context window", "128,000"], ["Context window", cell])
    assert outcome(checked(bare, "Context window | 128,000", title=own)) == ABOUT_BOTH
    # in another line of text and in a row of another table (D25)
    for other in (f"<p>Context window: {cell} tokens</p>", f"<p>Context window: {cell}</p>",
                  table(["Context window", cell], header=SPEC)):
        for body in (f"<p>{WINDOW}</p>{other}", f"{other}<p>{WINDOW}</p>"):
            assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body


def test_g1_a_number_written_with_spaces_between_its_digits_is_a_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    for other in ("Context window: 256 000 tokens", "Context window: 256 000",
                  "Context window: 2 5 6 0 0 0 tokens"):
        for body in (f"<p>{WINDOW}</p><p>{other}</p>", f"<p>{other}</p><p>{WINDOW}</p>"):
            assert outcome(checked(body, WINDOW, title=own)) == ABOUT_BOTH, body
            assert checked(body, other, title=own).status == "failed", body
    spec = table(["Context window", "128,000"], ["Context window", "256 000"], header=SPEC)
    assert outcome(checked(spec, "Context window | 128,000", "Spec | Value", title=own)) \
        == ABOUT_BOTH
    same = f"<p>{WINDOW}</p><p>Context window: 128 000 tokens</p>"
    assert proves(checked(same, WINDOW, title=own), 128000)


def test_g1_a_day_that_a_tag_parts_is_still_a_second_day() -> None:
    own = "Widget 7B - docs.acme.example"
    first = "Released March 5, 2026"
    for other in ("Released June 1<sup>2</sup>, 2026", "Released 2026-06-0<b>9</b>"):
        body = f"<p>{first}</p><p>{other}</p>"
        assert outcome(checked(body, first, facet=RELEASE, title=own)) == ABOUT_BOTH, other


def test_g1_the_same_number_parted_by_a_tag_is_no_second_value() -> None:
    own = "Widget 7B - docs.acme.example"
    body = f"<p>{WINDOW}</p><p>Context window: 128<b>000</b> tokens</p>"
    assert proves(checked(body, WINDOW, title=own), 128000)
    same = table(["Context window", "128,000"], ["Context window", "128<b>000</b>"], header=SPEC)
    assert proves(checked(same, "Context window | 128,000", "Spec | Value", title=own), 128000)
    # the line itself is refused as it reads, and as the tag joined it
    for quote in ("Context window: 128 000 tokens", "Context window: 128000 tokens",
                  "Context window: 128"):
        assert checked(body, quote, title=own).status == "failed", quote


# ── MODEL-655: a caller's mistakes, and a cost that grows with the page ─────────────────


def _a_callers_error(call: Any) -> None:
    """``call`` raises ``ValueError`` itself: no subclass of it, such as a ``UnicodeError``."""
    with pytest.raises(ValueError) as raised:
        call()
    assert type(raised.value) is ValueError, repr(raised.value)


def test_more_caller_mistakes_are_value_errors() -> None:
    shown = page(f"<p>{WINDOW}</p>")
    good = ctx()
    assert proves(check_answer(ans(WINDOW), shown, good), 128000)
    # a page made by hand whose text no hash can be taken of, where copies are kept
    lone = "Context window: 128,000 tokens \ud800"
    made = PageLines(shown.title, (Line(lone, "text"),), False)
    _a_callers_error(lambda: check_answer(ans(WINDOW), made, good))
    _a_callers_error(lambda: check_answer(ans(lone), made, good))  # whatever the answer is
    kept_none = check_answer(ans(WINDOW), made, ctx(keeps_copies=False))
    assert kept_none.status == "failed" and all(s.sha256 is None for s in kept_none.spans)
    # a registry of the wrong kind
    for registry in ("registry", object(), {}, default):
        _a_callers_error(lambda: check_answer(ans(WINDOW), shown, good, registry=registry))
    assert proves(check_answer(ans(WINDOW), shown, good, registry=default()), 128000)
    # a name made only of white space or joining marks, and a page cut of the wrong type
    for names in ((" ",), ("Widget 7B", " "), ("\t\n",), ("-",), ("Widget 7B", "._-")):
        for field in ("names", "others"):
            wrong = dataclasses.replace(good, **{field: names})
            _a_callers_error(lambda: check_answer(ans(WINDOW), shown, wrong))
    for truncated in (None, 0, 1, "no", "False"):
        cut = dataclasses.replace(shown, truncated=truncated)
        _a_callers_error(lambda: check_answer(ans(WINDOW), cut, good))
    assert check_answer(ans(WINDOW), dataclasses.replace(shown, truncated=True), good).status \
        == "proved"


def _timed(answer: Answer, shown: PageLines, model: Context) -> tuple[float, Checked]:
    check_answer(ans(WINDOW), page(f"<p>{WINDOW}</p>"), model)  # the registry, read once
    began = time.perf_counter()
    got = check_answer(answer, shown, model)
    return time.perf_counter() - began, got


@pytest.mark.perf
def test_a_line_beside_many_one_row_tables_is_checked_in_bounded_time() -> None:
    own = "Widget 7B - docs.acme.example"
    for row, expected in ((["Notes"], ("proved", None, None)),
                          (["Context window", "128,000"], ABOUT_BOTH)):
        tables = table(row) * 20000
        shown = page(f"<h1>Widget 7B</h1><p>{WINDOW}</p>{tables}", title=own)
        assert len(shown.lines) == 20002
        took, got = _timed(ans(WINDOW), shown, ctx())
        assert took < 1, (row, took)
        assert outcome(got) == expected, row


@pytest.mark.perf
def test_a_row_quoted_in_a_table_of_many_rows_is_checked_in_bounded_time() -> None:
    rows = table(["Widget 7B", "128,000"], *([f"Gizmo {n}", f"{n + 1},000"] for n in range(8000)),
                 header=["Model", "Context window"])
    shown = page(rows, title=MODELS)
    took, got = _timed(ans("Widget 7B | 128,000", "Model | Context window"), shown, ctx())
    assert took < 1, took
    assert proves(got, 128000)


@pytest.mark.perf
def test_a_line_that_names_the_model_many_times_is_checked_in_bounded_time() -> None:
    many = "Widget 7B " * 2000
    for body, quote, expected in (
            (f"<h1>Widget 7B</h1><p>{many}context window: 128,000 tokens</p>",
             "context window: 128,000 tokens", READ),
            (f"<p>{WINDOW} {'Widget 7B, ' * 2000}</p>", WINDOW, READ),
            (f"<h1>{many}</h1><p>{WINDOW}</p>", WINDOW, ABOUT_OTHER)):
        took, got = _timed(ans(quote), page(body), ctx())
        assert took < 1, (quote, took)
        assert outcome(got) == expected, quote


# The readings as they were written before MODEL-655 made them linear, word for word: the
# check must place every name, and read every place, as they did.


def _hits_before(folded: str, model: Context) -> list[tuple[int, int, str]]:
    from decision.verify import name_matches

    ranked = sorted([(n, True) for n in model.names] + [(n, False) for n in model.others],
                    key=lambda pair: (-len(pair[0]), not pair[1]))
    hits: list[tuple[int, int, str]] = []
    for name, is_own in ranked:
        for match in name_matches(folded, name):
            if not any(left < match.end() and match.start() < right for left, right, _ in hits):
                tagged = is_own and re.search(r"[^\W_][:@]$", folded[:match.start()]) is not None
                hits.append((match.start(), match.end(),
                             "joined" if tagged else "own" if is_own else "other"))
    for name, is_own in ranked:
        pattern = r"[-_.\s]+".join(re.escape(part) for part in proof._segments(name))
        if not pattern:
            continue
        for match in re.finditer(pattern, folded, re.I):
            start, end = match.span()
            if any(left <= start and end <= right for left, right, _ in hits):
                continue
            if not is_own and folded[end - 1:end].isalpha() and folded[end:end + 1].isalpha():
                continue
            whole_right = re.match(r"[\w-]|\.\w", folded[end:]) is None
            before = folded[start - 1:start]
            if whole_right and re.match(r"[\w./-]", before) is None:
                continue
            copy = is_own and whole_right and before == "/"
            hits.append((start, end, "copy" if copy else "other"))
    return hits


def _unlisted_before(text: str, model: Context) -> bool:
    raw = text.translate(proof._DASHES)
    hits = _hits_before(raw, model)
    for m in proof._NAME_LIKE.finditer(raw):
        word = m[1]
        if not word[0].isupper() or word.casefold() in proof._NO_NAMES \
                or re.fullmatch(proof._MONTH, word, re.I) is not None \
                or re.match(rf"\s+(?:{proof._MONTH})\.?(?![^\W\d_])", raw[m.end():], re.I):
            continue
        if not any(left < m.end() and m.start() < right for left, right, _ in hits):
            return True
    return False


def _contrasted_before(before: str) -> bool:
    words = re.findall(r"\w+", before)
    for phrase in proof.CONTRAST_WORDS:
        parts = phrase.split()
        for i in range(max(0, len(words) - 3 - len(parts) + 1), len(words) - len(parts) + 1):
            if words[i:i + len(parts)] == parts and i + len(parts) > len(words) - 3:
                return True
    return False


def _begins_lower_before(text: str, folded: str, at: int) -> bool:
    cased = re.sub(r"\s+", " ", text).strip()
    widths = [len(char.casefold()) for char in cased]
    if sum(widths) != len(folded):
        return False
    for char, width in zip(cased, widths):
        if at < width:
            return at == 0 and char.islower()
        at -= width
    return False


def _naming_before(text: str, model: Context, after) -> tuple[bool, bool, bool]:
    folded = fold(text)
    markers = proof._markers(model)
    own = other = contrast = False
    hits = [(left, right, kind == "own") for left, right, kind in _hits_before(folded, model)]
    ours = frozenset((left, right) for left, right, is_own in hits if is_own)
    for left, right, is_own in hits:
        if not is_own or proof._runs_on(folded[right:], markers):
            other = True
            continue
        if _contrasted_before(folded[:left]):
            contrast = True
        elif after is not None and not proof._stands_free(text, folded, left, right, after, ours):
            other = True
            continue
        own = True
    for marker in markers:
        for m in re.finditer(rf"(?<!\w){re.escape(marker)}(?!\w)", text, re.I):
            if m[0][:1].isupper() or proof._noun_follows(text[m.end():]):
                other = True
    return own, other, contrast


#: Names that overlap one another, and lines that repeat them, join them and run them on.
_OVERLAPPING = (
    (("Widget 7B", "widget-7b", "acme/widget-7b"), ("Widget 7B Pro", "Widget 7B Pro Max",
                                                    "7B Pro", "Pro Max", "Gizmo 3")),
    (("Widget 7B", "Widget", "7B"), ("Widget 7B Pro", "Widget 7", "B Pro")),
    (("Widget 7B",), ()),
)
_REPEATED = (
    "Widget 7B Widget 7B widget-7b Widget 7B Pro Widget 7B Pro Max widget 7b pro max",
    "acme/widget-7b, tinker:widget-7b, widget-7b@lab, xwidget-7b, widget-7b-mini, widget-7bx",
    "Unlike Widget 7B Pro, Widget 7B is fast; compared to the Widget 7B, Gizmo 3 is not.",
    "Widget 7B Pro Max Pro Max 7B Pro 7B Pro Widget 7 B Pro Widget 7B.2 Widget 7B_mini",
    "Gizmo 3 and Gizmo 3-Mini and Super-Gizmo 3 and acme/gizmo-3 and Gizmo 3 Pro2",
    "In contrast to the newer Widget 7B, instead of Widget 7B: Widget 7B (Preview) Widget 7B+",
    "Released 5 March 2026: Widget 7B, Gizmo 3, Table 4, Model 9X, Widget 7B Widget 7B",
    "ß Widget 7B İstanbul widget-7b ﬁne Widget 7B​ Widget 7B™ Widget 7B",
)


@pytest.mark.parametrize("names, others", _OVERLAPPING)
def test_names_are_placed_as_they_were_before_the_linear_rewrite(names, others) -> None:
    model = ctx(names=names, others=others)
    for line in _REPEATED:
        for text in (line, line * 3, fold(line), fold(line) * 5):
            assert proof._hits(text, model) == _hits_before(text, model), text
            assert proof._unlisted_name(text, model) == _unlisted_before(text, model), text
            for after in (None, frozenset(proof.AFTER_NAME)):
                assert proof._naming(text, model, after) == _naming_before(text, model, after)
            folded = fold(text)
            for left in range(len(folded) + 1):
                tail = re.findall(r"\w+", folded[:left])[-5:]
                assert proof._contrasted(tail) == _contrasted_before(folded[:left]), (text, left)
                assert proof._begins_lower(text, folded, left) == \
                    _begins_lower_before(text, folded, left), (text, left)


# ── MODEL-705: redundant support handling in bound ─────────────────────────────────────────


def test_redundant_ancestor_heading_in_support_proves_when_nearest_binds() -> None:
    # Ancestor h1 included when nearest heading already binds the model -> proves cleanly.
    p = page("<h1>Widget 7B</h1><h2>Widget 7B specifications</h2>"
             "<p>Context window: 128,000 tokens</p>", title="Models - docs.acme.example")
    got = check_answer(ans("Context window: 128,000 tokens", "Widget 7B"), p, ctx())
    assert outcome(got) == ("proved", None, None) and got.value == 128000
    assert [(s.role, s.line) for s in got.spans] == [("quote", 3)]

    # Ancestor h1 alongside nearest heading (in either order) -> proves, binds nearest only.
    nested = page("<h1>Widget 7B</h1><h2>Limits</h2><p>Context window: 128,000 tokens</p>",
                  title="Models - docs.acme.example")
    for support in (("Widget 7B", "Limits"), ("Limits", "Widget 7B")):
        both = check_answer(ans("Context window: 128,000 tokens", *support), nested, ctx())
        assert outcome(both) == ("proved", None, None) and both.value == 128000, support
        assert [(s.role, s.line) for s in both.spans] == [("quote", 3), ("heading", 2)]

    # Ancestor h1 alongside bound table header -> proves, binds header only.
    tbl = page("<h1>Widget 7B</h1><h2>Limits</h2>"
               "<table><tr><th>Model</th><th>Context window</th></tr>"
               "<tr><td>Widget 7B</td><td>128,000</td></tr></table>",
               title="Models - docs.acme.example")
    for support in (("Model | Context window", "Widget 7B"),
                    ("Widget 7B", "Model | Context window")):
        row = check_answer(ans("Widget 7B | 128,000", *support), tbl, ctx())
        assert outcome(row) == ("proved", None, None) and row.value == 128000, support
        assert [(s.role, s.line) for s in row.spans] == [("quote", 4), ("header", 3)]

    # Ancestor h1 when quote line itself already binds the model -> proves cleanly.
    direct = page("<h1>Widget 7B</h1><h2>Limits</h2>"
                  "<p>Widget 7B context window: 128,000 tokens</p>",
                  title="Models - docs.acme.example")
    got_direct = check_answer(ans("Widget 7B context window: 128,000 tokens", "Widget 7B"),
                              direct, ctx())
    assert outcome(got_direct) == ("proved", None, None) and got_direct.value == 128000
    assert [(s.role, s.line) for s in got_direct.spans] == [("quote", 3)]


def test_echoed_quote_line_in_support_proves_safely() -> None:
    # Prose line echoed in support -> proves cleanly with only the quote span.
    p = page("<h1>Widget 7B</h1><p>Widget 7B supports batch API.</p>")
    line = "Widget 7B supports batch API."
    got = check_answer(ans(line, line), p, ctx("feature.batch"))
    assert outcome(got) == ("proved", None, None) and got.value is True
    assert [(s.role, s.line) for s in got.spans] == [("quote", 2)]

    # Substring quote echoing its own full line in support -> proves cleanly.
    sub = page("<h1>Widget 7B</h1><p>Widget 7B context window: 128,000 tokens</p>")
    got_sub = check_answer(ans("context window: 128,000 tokens",
                               "Widget 7B context window: 128,000 tokens"), sub, ctx())
    assert outcome(got_sub) == ("proved", None, None) and got_sub.value == 128000
    assert [(s.role, s.line) for s in got_sub.spans] == [("quote", 2)]

    # Table row echoed in support alongside its table header -> proves cleanly.
    tbl = page("<h1>Widget 7B</h1>"
               "<table><tr><th>Model</th><th>Context window</th></tr>"
               "<tr><td>Widget 7B</td><td>128,000</td></tr></table>")
    got_tbl = check_answer(ans("Widget 7B | 128,000", "Model | Context window",
                               "Widget 7B | 128,000"), tbl, ctx())
    assert outcome(got_tbl) == ("proved", None, None) and got_tbl.value == 128000
    assert [(s.role, s.line) for s in got_tbl.spans] == [("quote", 3), ("header", 2)]

    # Table row echoed in support WITHOUT its table header -> still refuses bound!
    no_hdr = check_answer(ans("Widget 7B | 128,000", "Widget 7B | 128,000"), tbl, ctx())
    assert outcome(no_hdr) == ("failed", "cannot_tell", "bound")

    # Echoed quote line repeated twice in support -> still refuses bound!
    dup = check_answer(ans(line, line, line), p, ctx("feature.batch"))
    assert outcome(dup) == ("failed", "cannot_tell", "bound")

    # Wrong-fact quote echoed in support -> still refuses in about_fact!
    wrong_fact = page("<h1>Widget 7B</h1><p>Input modalities: text, image</p>")
    bad = check_answer(ans("Input modalities: text, image", "Input modalities: text, image"),
                       wrong_fact, ctx("model.output_modalities"))
    assert outcome(bad) == ("failed", "no_proof", "about_fact")


def test_non_ancestor_and_sibling_headings_in_support_still_refuse() -> None:
    # Sibling heading of another model in support -> still refuses bound.
    sib = page("<h1>Models</h1><h2>Widget 7B Pro</h2><p>Context window: 64,000 tokens</p>"
               "<h2>Widget 7B</h2><p>Context window: 128,000 tokens</p>",
               title="Models - docs.acme.example")
    assert outcome(check_answer(
        ans("Context window: 128,000 tokens", "Widget 7B Pro"), sib, ctx())) \
        == ("failed", "cannot_tell", "bound")
    assert outcome(check_answer(
        ans("Context window: 128,000 tokens", "Widget 7B", "Widget 7B Pro"), sib, ctx())) \
        == ("failed", "cannot_tell", "bound")

    # Deeper heading of another model before the quote's section -> still refuses bound.
    deeper = page("<h1>Widget 7B</h1><h2>Comparison</h2><h3>Widget 7B Pro</h3>"
                  "<p>Context window: 64,000 tokens</p>"
                  "<h2>Specifications</h2><p>Widget 7B context window: 128,000 tokens</p>",
                  title="Models - docs.acme.example")
    assert outcome(check_answer(
        ans("Widget 7B context window: 128,000 tokens", "Widget 7B Pro"), deeper, ctx())) \
        == ("failed", "cannot_tell", "bound")

    # Non-ancestor text line or sibling table row in support -> still refuses bound.
    text_sib = page("<h1>Widget 7B</h1><p>Max output: 8,192 tokens</p>"
                    "<p>Widget 7B context window: 128,000 tokens</p>")
    assert outcome(check_answer(
        ans("Widget 7B context window: 128,000 tokens", "Max output: 8,192 tokens"),
        text_sib, ctx())) == ("failed", "cannot_tell", "bound")

    row_sib = page("<h1>Widget 7B</h1>"
                   "<table><tr><th>Feature</th><th>Value</th></tr>"
                   "<tr><td>Context window</td><td>128,000</td></tr>"
                   "<tr><td>Max output</td><td>8,192</td></tr></table>")
    assert outcome(check_answer(
        ans("Context window | 128,000", "Feature | Value", "Max output | 8,192"),
        row_sib, ctx())) == ("failed", "cannot_tell", "bound")

    # Ancestor heading given twice in support -> still refuses bound.
    twice = page("<h1>Widget 7B</h1><h2>Widget 7B specifications</h2>"
                 "<p>Context window: 128,000 tokens</p>", title="Models - docs.acme.example")
    assert outcome(check_answer(
        ans("Context window: 128,000 tokens", "Widget 7B", "Widget 7B"), twice, ctx())) \
        == ("failed", "cannot_tell", "bound")


@pytest.mark.parametrize("ancestor", [
    "Widget 7B Pro",
    "Widget 7B and Widget 7B Pro",
    "Gizmo 3",
    "Widget 7B Realtime",
    "tinker-lab/widget-7b",
    "Enterprise",
    "Deprecated",
    "Next generation",
])
def test_unsafe_ancestor_heading_in_support_still_refuses(ancestor: str) -> None:
    p = page(f"<h1>{ancestor}</h1><h2>Limits</h2>"
             "<p>Widget 7B context window: 128,000 tokens</p>",
             title="Models - docs.acme.example")
    got = check_answer(ans("Widget 7B context window: 128,000 tokens", ancestor), p, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound"), ancestor


def test_ancestor_above_different_model_ancestor_and_wrong_year_still_refuse() -> None:
    # Intervening different-model ancestor breaks the safe chain -> h1 above it is refused.
    intervening = page("<h1>Widget 7B</h1><h2>Widget 7B Pro</h2><h3>Limits</h3>"
                       "<p>Widget 7B context window: 128,000 tokens</p>",
                       title="Models - docs.acme.example")
    got = check_answer(ans("Widget 7B context window: 128,000 tokens", "Widget 7B"),
                       intervening, ctx())
    assert outcome(got) == ("failed", "cannot_tell", "bound")

    # Wrong-year ancestor heading never supplies a year to date@1.
    wrong_year = page("<h1>2025</h1><h2>2026</h2>"
                      "<p>Widget 7B released September 17</p>",
                      title="Changelog - docs.acme.example")
    got_date = check_answer(ans("Widget 7B released September 17", "2025"),
                            wrong_year, ctx(RELEASE))
    assert outcome(got_date) == ("failed", "no_proof", "read") and got_date.value is None

    # With the nearest year heading also bound, the nearest heading supplies 2026 (not 2025).
    near_only = check_answer(ans("Widget 7B released September 17", "2026"),
                             wrong_year, ctx(RELEASE))
    both_years = check_answer(ans("Widget 7B released September 17", "2026", "2025"),
                              wrong_year, ctx(RELEASE))
    assert outcome(near_only) == ("proved", None, None) and near_only.value == "2026-09-17"
    assert outcome(both_years) == ("proved", None, None) and both_years.value == "2026-09-17"
    assert both_years.spans == near_only.spans


# ── MODEL-708: KV table label preservation, D2 percentage guard, narrow vocab gaps ───────


@pytest.mark.parametrize("header", [
    ["Feature", "Value"],
    ["Spec", "Value"],
    ["Feature", "Specification"],
    ["Spec", "Details"],
    ["Capability", "Support"],
])
@pytest.mark.parametrize("quote_col1_only", [False, True])
def test_kv_two_column_table_preserves_col0_label_across_rules(
        header: list[str], quote_col1_only: bool) -> None:
    header_line = " | ".join(header)
    cases = [
        (RELEASE, ["Release date", "2026-03-01"], "2026-03-01"),
        ("model.input_modalities", ["Input modalities", "Text, image"], ["image", "text"]),
        ("model.output_modalities", ["Output modalities", "Text"], ["text"]),
        (CONTEXT, ["Context window", "128,000 tokens"], 128000),
        ("feature.tool_calling", ["Tool calling", "Yes"], True),
        ("feature.effort_controls", ["Reasoning effort", "low, medium, high"], True),
    ]
    for facet, row_cells, expected in cases:
        body = f"<h1>Widget 7B</h1>{table(row_cells, header=header)}"
        quote = row_cells[1] if quote_col1_only else " | ".join(row_cells)
        got = check_answer(ans(quote, header_line), page(body), ctx(facet))
        assert outcome(got) == ("proved", None, None) and got.value == expected, (
            header, facet, quote, got)


def test_kv_two_column_table_adversarial_negatives() -> None:
    # Reseller page still refused for release_date under R4.
    kv_date = page("<h1>Widget 7B</h1>"
                   + table(["Release date", "2026-03-01"], header=["Feature", "Value"]))
    reseller_ctx = Context(facet=RELEASE, names=NAMES, others=OTHERS, lab_source=False,
                           related={}, today=TODAY, keeps_copies=True)
    reseller = check_answer(ans("Release date | 2026-03-01", "Feature | Value"),
                            kv_date, reseller_ctx)
    assert outcome(reseller) == ("failed", "no_proof", "read")

    # Wrong-label row in KV table refused even when quoting col 1 alone.
    wrong_row = page("<h1>Widget 7B</h1>"
                     + table(["Knowledge cutoff", "2026-03-01"], header=["Feature", "Value"]))
    got_wrong = check_answer(ans("2026-03-01", "Feature | Value"), wrong_row, ctx(RELEASE))
    assert outcome(got_wrong) == ("failed", "no_proof", "about_fact")

    # Partial col-1 quote cannot hide a qualifier in col 1.
    qualified = page("<h1>Widget 7B</h1>"
                     + table(["Release date", "2026-03-01 (expected)"],
                             header=["Feature", "Value"]))
    got_qual = check_answer(ans("2026-03-01", "Feature | Value"), qualified, ctx(RELEASE))
    assert outcome(got_qual) == ("failed", "cannot_tell", "read")

    # D21 twin conflicting row in KV table still refused.
    twin = page("<h1>Widget 7B</h1>" + table(
        ["Release date", "2026-03-01"], ["Release date", "2026-04-01"],
        header=["Feature", "Value"]))
    got_twin = check_answer(ans("Release date | 2026-03-01", "Feature | Value"), twin, ctx(RELEASE))
    assert outcome(got_twin) == ("failed", "cannot_tell", "about_model")

    # D25 conflicting KV table row elsewhere on page refuses prose release date.
    elsewhere = page(
        "<h1>Widget 7B</h1><p>Widget 7B was released on 2026-04-01.</p>"
        + table(["Release date", "2026-03-01"], header=["Feature", "Value"]))
    got_else = check_answer(ans("Widget 7B was released on 2026-04-01."), elsewhere, ctx(RELEASE))
    assert outcome(got_else) == ("failed", "cannot_tell", "about_model")

    # Multi-column comparison table never lets wrong model's column bleed.
    cmp = page(table(["Context window", "256,000", "128,000"],
                     header=["Spec", "Widget 7B Pro", "Widget 7B"]),
               title="Models - docs.acme.example")
    got_pro = check_answer(ans("Context window | 256,000", "Spec | Widget 7B Pro | Widget 7B"),
                           cmp, ctx())
    assert outcome(got_pro) == ("failed", "no_proof", "about_model")
    got_own = check_answer(ans("Context window | 256,000 | 128,000",
                               "Spec | Widget 7B Pro | Widget 7B"), cmp, ctx())
    assert outcome(got_own) == ("proved", None, None) and got_own.value == 128000

    # 3-column table with Value + Output limit still refuses full-row quote.
    three = page(table(["Context window", "128,000", "8,192"],
                       header=["Feature", "Value", "Output limit"]))
    got_three = check_answer(ans("Context window | 128,000 | 8,192",
                                 "Feature | Value | Output limit"), three, ctx())
    assert outcome(got_three) == ("failed", "cannot_tell", "bound")

    # Subject table (Model | Value) and unknown D14 col-0 header (Region | Value) still refuse.
    subj = page(table(["Widget 7B", "128,000"], header=["Model", "Value"]))
    assert outcome(check_answer(ans("Widget 7B | 128,000", "Model | Value"), subj, ctx())) \
        == ("failed", "no_proof", "about_fact")
    region = page("<h1>Widget 7B</h1>"
                  + table(["Release date", "2026-03-01"], header=["Region", "Value"]))
    assert outcome(check_answer(ans("Release date | 2026-03-01", "Region | Value"),
                                region, ctx(RELEASE))) == ("failed", "cannot_tell", "read")

    # Value-cell-only quote on a KV row NEVER reads a value out of unquoted col 0.
    for facet, row_cells, col1_quote in (
        (CONTEXT, ["Context window 128K", "tokens"], "tokens"),
        (RELEASE, ["Release date 2026-01-15", "GA"], "GA"),
        ("feature.tool_calling", ["Tool calling supported", "notes"], "notes"),
        ("model.input_modalities", ["Input modalities: text, image", "details"], "details"),
    ):
        kv_leak = page("<h1>Widget 7B</h1>" + table(row_cells, header=["Feature", "Value"]))
        got_leak = check_answer(ans(col1_quote, "Feature | Value"), kv_leak, ctx(facet))
        assert got_leak.status == "failed" and got_leak.value is None, (facet, row_cells, got_leak)


def test_d2_percentage_guard_exempts_percentages_but_catches_model_versions() -> None:
    model = ctx("feature.batch")
    for safe in (
        "Batch API 50% discount",
        "Batch API 50%",
        "Discount 12.5% on async requests",
        "Save 50 % with batch processing",
        "Batch-50% savings",
        "Accuracy 99.5% on internal checks",
    ):
        assert not proof._unlisted_name(safe, model), safe

    for unlisted in (
        "Widget 5",
        "Model 3.5",
        "Pro 2.0",
        "Gizmo 3",
        "Widget 9X",
        "Widget 5 (50% faster)",
        "Gizmo 3, 50% cheaper",
        "Batch API 50% off for Gizmo 3",
        "Widget v5% discount",
        "Widget 5b% discount",
    ):
        assert proof._unlisted_name(unlisted, model), unlisted

    # End-to-end: percentage note in lead line no longer trips D2 on feature.batch.
    p_ok = page(
        "<h1>Widget 7B</h1>"
        "<p>Widget 7B supports Batch API 50% pricing reduction.</p>"
        + table(["Batch API", "Supported"], header=["Feature", "Value"]))
    got_ok = check_answer(ans("Batch API | Supported", "Feature | Value"), p_ok, model)
    assert outcome(got_ok) == ("proved", None, None) and got_ok.value is True

    # End-to-end: genuine unlisted model version in lead line still fails D2.
    p_bad = page(
        "<h1>Widget 7B</h1>"
        "<p>Widget 7B alongside Gizmo 3 (50% faster).</p>"
        + table(["Batch API", "Supported"], header=["Feature", "Value"]))
    got_bad = check_answer(ans("Batch API | Supported", "Feature | Value"), p_bad, model)
    assert outcome(got_bad) == ("failed", "cannot_tell", "about_model")


def test_bare_context_table_header_proves_context_window_and_blocks_prose() -> None:
    hdr = ["Model", "Context", "Max output", "Input price"]
    header_line = " | ".join(hdr)
    cmp = page(table(["Widget 7B", "1M", "64K", "$1 / MTok"],
                     ["Widget 7B Pro", "2M", "128K", "$5 / MTok"],
                     header=hdr),
               title="Models - docs.acme.example")
    for quote in ("Widget 7B | 1M | 64K | $1 / MTok", "Widget 7B | 1M", "1M"):
        got = check_answer(ans(quote, header_line), cmp, ctx(CONTEXT))
        assert outcome(got) == ("proved", None, None) and got.value == 1_000_000, quote

    # Max output column in the same table still proves max_output_tokens cleanly.
    got_out = check_answer(ans("Widget 7B | 1M | 64K | $1 / MTok", header_line), cmp, ctx(OUTPUT))
    assert outcome(got_out) == ("proved", None, None) and got_out.value == 64_000

    # Wrong model row under bare Context header still refuses.
    got_pro = check_answer(ans("Widget 7B Pro | 2M | 128K | $5 / MTok", header_line),
                           cmp, ctx(CONTEXT))
    assert outcome(got_pro) == ("failed", "no_proof", "about_model")

    # Adversarial negatives: bare "context" never proves in prose or non-exact headers.
    for prose in (
        "In this context, Widget 7B uses 128,000 tokens.",
        "Widget 7B context: 128,000 tokens",
    ):
        got_prose = check_answer(ans(prose), page(f"<p>{prose}</p>"), ctx(CONTEXT))
        assert outcome(got_prose) == ("failed", "no_proof", "about_fact"), prose

    for bad_hdr in ("Context (K)", "Context (beta)", "Context caching", "Long context"):
        t_bad = page(table(["Widget 7B", "128,000"], header=["Model", bad_hdr]),
                     title="Models - docs.acme.example")
        got_bad = check_answer(ans("Widget 7B | 128,000", f"Model | {bad_hdr}"),
                               t_bad, ctx(CONTEXT))
        assert got_bad.status == "failed" and got_bad.value is None, bad_hdr

    # D16: two context columns ("Context" and "Context window") refuse as ambiguous.
    dup = page(table(["Widget 7B", "128,000", "256,000"],
                     header=["Model", "Context", "Context window"]),
               title="Models - docs.acme.example")
    got_dup = check_answer(ans("128,000", "Model | Context | Context window"), dup, ctx(CONTEXT))
    assert outcome(got_dup) == ("failed", "cannot_tell", "bound")

    # max_output_tokens never accepts bare "Context" header.
    only_ctx = page(table(["Widget 7B", "8,192"], header=["Model", "Context"]),
                    title="Models - docs.acme.example")
    assert outcome(check_answer(ans("Widget 7B | 8,192", "Model | Context"),
                                only_ctx, ctx(OUTPUT))) == ("failed", "no_proof", "about_fact")

    # D25: conflicting value under a bare "Context" table header refuses prose context window.
    conflict_page = page(
        "<h1>Widget 7B</h1><p>Context window: 128,000 tokens</p>"
        + table(["Widget 7B", "256,000"], header=["Model", "Context"]))
    got_conf = check_answer(ans("Context window: 128,000 tokens"), conflict_page, ctx(CONTEXT))
    assert outcome(got_conf) == ("failed", "cannot_tell", "about_model")


def test_set_arrow_notation_proves_unambiguous_directions_and_blocks_wrong_direction() -> None:
    inp, out = "model.input_modalities", "model.output_modalities"

    # KV table with combined arrow-delimited modalities (both full-row and col-1-only quotes).
    for row_label, cell_val, want_in, want_out in (
        ("Input / Output", "Text, image → Text", ["image", "text"], ["text"]),
        ("Input → Output", "Text, image, PDF -> Audio", ["document", "image", "text"], ["audio"]),
        ("Modalities", "Text → Embeddings", ["text"], ["embedding"]),
        ("Modalities (Input → Output)", "Text, audio → Text, audio",
         ["audio", "text"], ["audio", "text"]),
    ):
        body = f"<h1>Widget 7B</h1>{table([row_label, cell_val], header=['Feature', 'Value'])}"
        for quote in (f"{row_label} | {cell_val}", cell_val):
            got_in = check_answer(ans(quote, "Feature | Value"), page(body), ctx(inp))
            got_out = check_answer(ans(quote, "Feature | Value"), page(body), ctx(out))
            assert outcome(got_in) == ("proved", None, None) and got_in.value == want_in, (
                row_label, quote, got_in)
            assert outcome(got_out) == ("proved", None, None) and got_out.value == want_out, (
                row_label, quote, got_out)

    # Comparison table with Modalities or Input / Output header.
    for mod_hdr in ("Modalities", "Input / Output", "Input → Output"):
        cmp = page(table(["Widget 7B", "Text, image → Audio", "64K"],
                         header=["Model", mod_hdr, "Max output"]),
                   title="Models - docs.acme.example")
        q = "Widget 7B | Text, image → Audio | 64K"
        h = f"Model | {mod_hdr} | Max output"
        got_in = check_answer(ans(q, h), cmp, ctx(inp))
        got_out = check_answer(ans(q, h), cmp, ctx(out))
        assert outcome(got_in) == ("proved", None, None) and got_in.value == ["image", "text"]
        assert outcome(got_out) == ("proved", None, None) and got_out.value == ["audio"]

    # Transposed comparison table: never bleeds sibling model's modalities.
    transposed = page(table(["Modalities", "Text, video → Text, audio", "Text, image → Text"],
                            header=["Spec", "Widget 7B Pro", "Widget 7B"]),
                      title="Models - docs.acme.example")
    th = "Spec | Widget 7B Pro | Widget 7B"
    tq = "Modalities | Text, video → Text, audio | Text, image → Text"
    got_tin = check_answer(ans(tq, th), transposed, ctx(inp))
    got_tout = check_answer(ans(tq, th), transposed, ctx(out))
    assert outcome(got_tin) == ("proved", None, None) and got_tin.value == ["image", "text"]
    assert outcome(got_tout) == ("proved", None, None) and got_tout.value == ["text"]

    # Adversarial negatives: reversed labels, wrong arrows, bare prose, non-modality labels.
    kv_hdr = ["Feature", "Value"]
    for html, quote, support in (
        ("<h1>Widget 7B</h1>" + table(["Output → Input", "Text, image → Text"], header=kv_hdr),
         "Output → Input | Text, image → Text", ("Feature | Value",)),
        ("<h1>Widget 7B</h1>" + table(["Output / Input", "Text, image → Text"], header=kv_hdr),
         "Output / Input | Text, image → Text", ("Feature | Value",)),
        ("<h1>Widget 7B</h1>" + table(["Modalities", "Text, image ← Text"], header=kv_hdr),
         "Modalities | Text, image ← Text", ("Feature | Value",)),
        ("<h1>Widget 7B</h1>" + table(["Modalities", "Text, image <-> Text"], header=kv_hdr),
         "Modalities | Text, image <-> Text", ("Feature | Value",)),
        ("<h1>Widget 7B</h1>" + table(["Input modalities", "Text → Image"], header=kv_hdr),
         "Input modalities | Text → Image", ("Feature | Value",)),
        ("<h1>Widget 7B</h1>" + table(["Modalities", "Text, image"], header=kv_hdr),
         "Modalities | Text, image", ("Feature | Value",)),
        ("<h1>Widget 7B</h1><p>Text, image → Text</p>", "Text, image → Text", ()),
        ("<h1>Widget 7B</h1><p>Pipeline: Text → Image</p>", "Pipeline: Text → Image", ()),
        ("<h1>Widget 7B</h1><p>Modalities: Text, image (beta) → Text</p>",
         "Modalities: Text, image (beta) → Text", ()),
    ):
        for facet in (inp, out):
            got = check_answer(ans(quote, *support), page(html), ctx(facet))
            assert got.status == "failed" and got.value is None, (facet, quote, got)

    # D21 and D25 conflict detection across arrow notation.
    twin_arrow = page("<h1>Widget 7B</h1>" + table(
        ["Modalities", "Text, image → Text"], ["Modalities", "Text → Text"],
        header=["Feature", "Value"]))
    assert outcome(check_answer(ans("Modalities | Text, image → Text", "Feature | Value"),
                                twin_arrow, ctx(inp))) == ("failed", "cannot_tell", "about_model")

    elsewhere_arrow = page(
        "<h1>Widget 7B</h1><p>Input: text, image</p>"
        + table(["Widget 7B", "Text → Text"], header=["Model", "Modalities"]))
    assert outcome(check_answer(ans("Input: text, image"), elsewhere_arrow, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # D25 and D21 still catch conflicting modalities on lines holding an unparseable arrow.
    d25_in = page(
        "<h1>Widget 7B</h1>"
        "<p>Input modalities: text, image</p>"
        "<p>Widget 7B accepts text, image and audio → fast</p>")
    assert outcome(check_answer(ans("Input modalities: text, image"), d25_in, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    d21_kv = page("<h1>Widget 7B</h1>" + table(
        ["Input", "Text and image"],
        ["Input", "Text, image, audio → see guide"],
        header=["Feature", "Value"]))
    assert outcome(check_answer(ans("Input | Text and image", "Feature | Value"),
                                d21_kv, ctx(inp))) == ("failed", "cannot_tell", "about_model")

    d25_out = page(
        "<h1>Widget 7B</h1>"
        "<p>Output modalities: text</p>"
        "<p>Generates text and audio → streaming</p>")
    assert outcome(check_answer(ans("Output modalities: text"), d25_out, ctx(out))) \
        == ("failed", "cannot_tell", "about_model")


# ── MODEL-706: bounded separate-line label/value pairing for features and modalities ──────


def test_adjacent_label_value_pairs_prove_features_and_modalities() -> None:
    # Div-based model-card layout with multiple repeated "Supported" and "Text" values.
    card = page(
        "<h1>Widget 7B</h1>"
        "<h2>Features</h2>"
        "<div><div>Streaming</div><div>Supported</div></div>"
        "<div><div>Structured outputs</div><div>Supported</div></div>"
        "<div><div>Function calling</div><div>Not supported</div></div>"
        "<div><div>Batch API</div><div>Supported</div></div>"
        "<div><div>Reasoning effort</div><div>low, medium, high</div></div>"
        "<h2>Modalities</h2>"
        "<div><div>Input</div><div>Text, image</div></div>"
        "<div><div>Output</div><div>Text</div></div>"
        "<h2>Overview</h2>"
        "<p>This overview mentions text, image, and audio use cases.</p>",
        title="Models - docs.acme.example",
    )
    cases = [
        ("feature.streaming", "Supported", ("Streaming",), True, (4, 3)),
        ("feature.structured_output", "Supported", ("Structured outputs",), True, (6, 5)),
        ("feature.tool_calling", "Not supported", ("Function calling",), False, (8, 7)),
        ("feature.batch", "Supported", ("Batch API",), True, (10, 9)),
        ("feature.effort_controls", "low, medium, high", ("Reasoning effort",), True, (12, 11)),
        ("model.input_modalities", "Text, image", ("Input",), ["image", "text"], (15, 14)),
        ("model.output_modalities", "Text", ("Output",), ["text"], (17, 16)),
    ]
    for facet, quote, support, expected, (q_line, l_line) in cases:
        got = check_answer(ans(quote, *support), card, ctx(facet))
        assert outcome(got) == ("proved", None, None) and got.value == expected, (facet, got)
        assert [(s.role, s.line) for s in got.spans] == [("quote", q_line), ("label", l_line)]

    # Support with both adjacent label and nearest section heading (either order) binds both.
    for support in (("Structured outputs", "Features"), ("Features", "Structured outputs")):
        got = check_answer(ans("Supported", *support), card, ctx("feature.structured_output"))
        assert outcome(got) == ("proved", None, None) and got.value is True, support
        assert {s.role for s in got.spans} == {"quote", "label", "heading"}

    # Safe redundant ancestor h1 alongside adjacent label is ignored without emitting a span.
    got_anc = check_answer(ans("Supported", "Structured outputs", "Widget 7B"),
                           card, ctx("feature.structured_output"))
    assert outcome(got_anc) == ("proved", None, None) and got_anc.value is True
    assert [(s.role, s.line) for s in got_anc.spans] == [("quote", 6), ("label", 5)]

    # Definition-list (<dl>/<dt>/<dd>) and colon-terminated sibling pairs prove cleanly.
    dl_page = page(
        "<h1>Widget 7B</h1>"
        "<dl>"
        "<dt>Structured outputs:</dt><dd>Supported</dd>"
        "<dt>Function calling:</dt><dd>Not supported</dd>"
        "<dt>Batch API:</dt><dd>Supported</dd>"
        "<dt>Streaming:</dt><dd>Supported</dd>"
        "<dt>Input modalities:</dt><dd>Text, image</dd>"
        "<dt>Output modalities:</dt><dd>Text</dd>"
        "</dl>",
    )
    for facet, quote, label, expected in (
        ("feature.structured_output", "Supported", "Structured outputs:", True),
        ("feature.tool_calling", "Not supported", "Function calling:", False),
        ("feature.batch", "Supported", "Batch API:", True),
        ("feature.streaming", "Supported", "Streaming:", True),
        ("model.input_modalities", "Text, image", "Input modalities:", ["image", "text"]),
        ("model.output_modalities", "Text", "Output modalities:", ["text"]),
    ):
        got = check_answer(ans(quote, label), dl_page, ctx(facet))
        assert outcome(got) == ("proved", None, None) and got.value == expected, (facet, got)

    # Combined arrow modality pair on separate lines proves both directions cleanly.
    arrow_page = page("<h1>Widget 7B</h1><div>Input / Output</div><div>Text, image → Text</div>")
    got_in = check_answer(ans("Text, image → Text", "Input / Output"),
                          arrow_page, ctx("model.input_modalities"))
    got_out = check_answer(ans("Text, image → Text", "Input / Output"),
                           arrow_page, ctx("model.output_modalities"))
    assert outcome(got_in) == ("proved", None, None) and got_in.value == ["image", "text"]
    assert outcome(got_out) == ("proved", None, None) and got_out.value == ["text"]

    # Same-text heading above a bare label still binds the adjacent label line cleanly.
    same_h = page("<h1>Widget 7B</h1><h2>Streaming</h2><div>Streaming</div><div>Supported</div>")
    got_same = check_answer(ans("Supported", "Streaming"), same_h, ctx("feature.streaming"))
    assert outcome(got_same) == ("proved", None, None) and got_same.value is True
    assert [(s.role, s.line) for s in got_same.spans] == [("quote", 4), ("label", 3)]

    # Complete sibling pairs for tokens@1 / date@1 immediately after a feature pair are allowed.
    mixed_card = page(
        "<h1>Widget 7B</h1>"
        "<div>Streaming</div><div>Supported</div>"
        "<div>Context window</div><div>128,000 tokens</div>"
        "<div>Batch API</div><div>Supported</div>"
        "<div>Release date</div><div>2026-03-01</div>",
    )
    got_stream = check_answer(ans("Supported", "Streaming"), mixed_card, ctx("feature.streaming"))
    assert outcome(got_stream) == ("proved", None, None) and got_stream.value is True
    got_batch = check_answer(ans("Supported", "Batch API"), mixed_card, ctx("feature.batch"))
    assert outcome(got_batch) == ("proved", None, None) and got_batch.value is True


def test_adjacent_label_value_adversarial_negatives() -> None:
    so = "feature.structured_output"
    inp = "model.input_modalities"
    out = "model.output_modalities"

    # Value-only quote without the label line in support refuses.
    plain = page("<h1>Widget 7B</h1><div>Structured outputs</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported"), plain, ctx(so))) \
        == ("failed", "no_proof", "about_fact")

    # Intervening line between label and value refuses.
    gap = page("<h1>Widget 7B</h1><div>Structured outputs</div>"
               "<div>See documentation</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), gap, ctx(so))) \
        == ("failed", "cannot_tell", "bound")

    # Heading as label line (not kind=="text") refuses.
    heading_lbl = page("<h1>Widget 7B</h1><h3>Structured outputs</h3><p>Supported</p>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), heading_lbl, ctx(so))) \
        == ("failed", "no_proof", "about_fact")

    # Label line naming another model or this model refuses.
    for bad_label in (
        "Widget 7B Pro structured outputs",
        "Widget 7B structured outputs",
        "Structured outputs: Supported",
        "Structured outputs (beta)",
        "Structured outputs?",
        "Enterprise structured outputs",
        "The model was tested on structured outputs benchmarks.",
    ):
        p = page(f"<h1>Widget 7B</h1><div>{bad_label}</div><div>Not supported</div>")
        got = check_answer(ans("Not supported", bad_label), p, ctx(so))
        assert outcome(got) == ("failed", "cannot_tell", "bound"), (bad_label, got)

    # Struck-out label or value line refuses.
    struck_lbl = page("<h1>Widget 7B</h1><div><del>Structured outputs</del></div>"
                      "<div>Supported</div>")
    assert check_answer(ans("Supported", "Structured outputs"), struck_lbl, ctx(so)).status \
        == "failed"
    struck_val = page("<h1>Widget 7B</h1><div>Structured outputs</div>"
                      "<div><del>Supported</del></div>")
    assert check_answer(ans("Supported", "Structured outputs"), struck_val, ctx(so)).status \
        == "failed"

    # Pairs inside <aside> or <nav> sidebar containers refuse.
    for wrap in (
        "<aside><div>Structured outputs</div><div>Supported</div></aside>",
        "<nav><div>Structured outputs</div><div>Supported</div></nav>",
        '<div role="complementary"><div>Structured outputs</div><div>Supported</div></div>',
    ):
        p_side = page(f"<h1>Widget 7B</h1>{wrap}")
        got = check_answer(ans("Supported", "Structured outputs"), p_side, ctx(so))
        assert outcome(got) == ("failed", "cannot_tell", "bound"), (wrap, got)

    # Multi-line / multi-<dd> continuation value below value line refuses (never drops a modality
    # or picks one side of a flattened multi-column grid).
    multi_dd_mod = page("<h1>Widget 7B</h1><dl><dt>Input</dt><dd>Text</dd><dd>Image</dd></dl>")
    assert outcome(check_answer(ans("Text", "Input"), multi_dd_mod, ctx(inp))) \
        == ("failed", "cannot_tell", "bound")
    multi_col_yn = page("<h1>Widget 7B</h1><div>Structured outputs</div>"
                        "<div>Yes</div><div>No</div>")
    assert outcome(check_answer(ans("Yes", "Structured outputs"), multi_col_yn, ctx(so))) \
        == ("failed", "cannot_tell", "bound")
    multi_col_sup = page("<h1>Widget 7B</h1><div>Structured outputs</div>"
                         "<div>Supported</div><div>Not supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), multi_col_sup, ctx(so))) \
        == ("failed", "cannot_tell", "on_page")

    # Partial quote dropping a modality or qualifier on value line refuses.
    partial = page("<h1>Widget 7B</h1><div>Input</div><div>Text, image</div>")
    assert outcome(check_answer(ans("Text", "Input"), partial, ctx(inp))) \
        == ("failed", "cannot_tell", "read")
    qualified_val = page("<h1>Widget 7B</h1><div>Structured outputs</div>"
                         "<div>Supported (Enterprise only)</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), qualified_val, ctx(so))) \
        == ("failed", "cannot_tell", "read")

    # Wrong modality direction and reversed arrow label refuse.
    mod_p = page("<h1>Widget 7B</h1><div>Input</div><div>Text, image</div>"
                 "<div>Output</div><div>Text</div>")
    assert outcome(check_answer(ans("Text, image", "Input"), mod_p, ctx(out))) \
        == ("failed", "cannot_tell", "bound")
    assert outcome(check_answer(ans("Text", "Output"), mod_p, ctx(inp))) \
        == ("failed", "cannot_tell", "on_page")
    out_only = page("<h1>Widget 7B</h1><div>Output</div><div>Text</div>")
    assert outcome(check_answer(ans("Text", "Output"), out_only, ctx(inp))) \
        == ("failed", "cannot_tell", "bound")
    rev_arrow = page("<h1>Widget 7B</h1><div>Output / Input</div><div>Text, image → Text</div>")
    assert outcome(check_answer(ans("Text, image → Text", "Output / Input"), rev_arrow, ctx(inp))) \
        == ("failed", "cannot_tell", "bound")

    # Narrowing caption/lead-in directly above the label and footnote below value refuse.
    narrow_above = page("<h1>Widget 7B</h1><p>Enterprise</p>"
                        "<div>Structured outputs</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), narrow_above, ctx(so))) \
        == ("failed", "cannot_tell", "about_model")
    lead_above = page("<h1>Widget 7B</h1><p>Dedicated:</p>"
                      "<div>Structured outputs</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), lead_above, ctx(so))) \
        == ("failed", "cannot_tell", "about_model")
    note_below = page("<h1>Widget 7B</h1><div>Structured outputs</div><div>Supported</div>"
                      "<p>* Enterprise plan only.</p>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), note_below, ctx(so))) \
        == ("failed", "cannot_tell", "bound")

    # Duplicate identical pairs on the same page refuse as ambiguous.
    dup_pair = page("<h1>Widget 7B</h1><div>Structured outputs</div><div>Supported</div>"
                    "<div>Structured outputs</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), dup_pair, ctx(so))) \
        == ("failed", "cannot_tell", "on_page")

    # Bare "Reasoning" is not a registered effort_controls label and refuses (R3 preserved).
    bare_reason = page("<h1>Widget 7B</h1><div>Reasoning</div><div>Supported</div>")
    assert outcome(check_answer(ans("Supported", "Reasoning"),
                                bare_reason, ctx("feature.effort_controls"))) \
        == ("failed", "cannot_tell", "bound")

    # Explicit scope boundaries: changelog / separate-line dates (date@1) and separate-line
    # token counts (tokens@1) remain out of scope for primary pairing.
    sep_date = page("<h1>Widget 7B</h1><div>Release date</div><div>2026-03-15</div>")
    assert outcome(check_answer(ans("2026-03-15", "Release date"), sep_date, ctx(RELEASE))) \
        == ("failed", "cannot_tell", "bound")
    changelog = page("<h1>Changelog</h1><h3>March 2026</h3><p>Mar 15</p>"
                     "<p>Widget 7B launched with new tools.</p>",
                     title="Changelog - docs.acme.example")
    assert outcome(check_answer(ans("Widget 7B launched with new tools.", "Mar 15"),
                                changelog, ctx(RELEASE))) \
        == ("failed", "cannot_tell", "bound")
    sep_tok = page("<h1>Widget 7B</h1><div>Context window</div><div>128,000 tokens</div>")
    assert outcome(check_answer(ans("128,000 tokens", "Context window"), sep_tok, ctx(CONTEXT))) \
        == ("failed", "cannot_tell", "bound")


def test_adjacent_label_value_d25_conflicts_still_refuse() -> None:
    so = "feature.structured_output"
    inp = "model.input_modalities"

    # Two conflicting adjacent pairs on the same page refuse via D25.
    two_yn = page("<h1>Widget 7B</h1>"
                  "<div>Structured outputs</div><div>Supported</div>"
                  "<div>Structured outputs</div><div>Not supported</div>")
    assert outcome(check_answer(ans("Supported", "Structured outputs"), two_yn, ctx(so))) \
        == ("failed", "cannot_tell", "about_model")

    # Conflicting colon-terminated adjacent pair elsewhere on page refuses single-line quote.
    colon_yn = page("<h1>Widget 7B</h1>"
                    "<p>Structured outputs: Supported</p>"
                    "<div>Structured outputs:</div><div>Not supported</div>")
    assert outcome(check_answer(ans("Structured outputs: Supported"), colon_yn, ctx(so))) \
        == ("failed", "cannot_tell", "about_model")

    # Conflicting adjacent modality pair (strict subset) refuses via D25.
    two_set = page("<h1>Widget 7B</h1>"
                   "<div>Input</div><div>Text, image</div>"
                   "<div>Input</div><div>Text</div>")
    assert outcome(check_answer(ans("Text, image", "Input"), two_set, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Conflicting adjacent combined arrow modality pair ("Modalities" / "Input / Output")
    # elsewhere on page refuses via D25.
    for arrow_lbl in ("Modalities", "Input / Output"):
        arrow_conf = page("<h1>Widget 7B</h1>"
                          "<div>Input</div><div>Text, image</div>"
                          f"<div>{arrow_lbl}</div><div>Text → Text</div>")
        got = check_answer(ans("Text, image", "Input"), arrow_conf, ctx(inp))
        assert outcome(got) == ("failed", "cannot_tell", "about_model"), (arrow_lbl, got)

    # Adjacent pair for sibling model under its own heading does NOT cause false D25 conflict.
    sibling_ok = page("<h2>Widget 7B</h2><div>Structured outputs</div><div>Supported</div>"
                      "<h2>Widget 7B Pro</h2><div>Structured outputs</div><div>Not supported</div>",
                      title="Models - docs.acme.example")
    got_sib = check_answer(ans("Supported", "Structured outputs"), sibling_ok, ctx(so))
    assert outcome(got_sib) == ("proved", None, None) and got_sib.value is True


def test_adjacent_label_span_works_with_bound_support_and_proof_record_words() -> None:
    from decision.cited_reader import ProofAnswer, bound_support
    from decision.proof_record import _words

    html = (b"<html><head><title>Models - docs.acme.example</title></head><body>"
            b"<h1>Widget 7B</h1><h2>Features</h2>"
            b"<div>Structured outputs</div><div>Supported</div></body></html>")
    answer = ans("Supported", "Structured outputs", "Widget 7B")
    got = check_answer(answer, page_lines(html), ctx("feature.structured_output"))
    assert outcome(got) == ("proved", None, None) and got.value is True
    assert [(s.role, s.line) for s in got.spans] == [("quote", 4), ("label", 3)]

    pa = ProofAnswer("r1", "openai", "1", answer, got, "a" * 64, {})
    assert bound_support(pa, html) == ("Structured outputs",)
    assert _words(pa) == [
        {"role": "quote", "text": "Supported"},
        {"role": "label", "text": "Structured outputs"},
    ]


def test_adjacent_label_value_boundary_allowlist_and_row_aware_d22() -> None:
    so = "feature.structured_output"
    batch = "feature.batch"
    stream = "feature.streaming"
    inp = "model.input_modalities"
    out = "model.output_modalities"

    # Inverted value-first feature lists MUST refuse (neither boundary is a valid pair).
    for body, facet, quote, label in (
        ("<p>Not supported</p><ul><li>Batch API</li></ul>"
         "<p>Supported</p><ul><li>Structured outputs</li></ul>",
         batch, "Supported", "Batch API"),
        ("<p>Unavailable</p><ul><li>Streaming</li></ul>"
         "<p>Available</p><ul><li>Batch API</li></ul>",
         stream, "Available", "Streaming"),
        ("<p>Not supported</p><ul><li>Structured outputs</li></ul>"
         "<p>Supported</p><ul><li>Batch API</li></ul>",
         so, "Supported", "Structured outputs"),
        ("<p>Supported</p><ul><li>Streaming</li></ul>"
         "<p>Not supported</p><ul><li>Batch API</li></ul>"
         "<p>Supported</p><ul><li>Structured outputs</li></ul>"
         "<p>Not supported</p>",
         batch, "Supported", "Batch API"),
        ("<p>Available:</p><div>Batch API</div><div>Supported</div>",
         batch, "Supported", "Batch API"),
    ):
        got = check_answer(ans(quote, label), page(f"<h1>Widget 7B</h1>{body}"), ctx(facet))
        assert got.status == "failed" and got.value is None, (body, got)

    # Trailing non-pair lines after value line MUST refuse (multi-<dd> modifiers, qualifiers,
    # unheaded prose, or bare feature label with no value underneath).
    for tail in (
        "<dd>PDF documents</dd>",
        "<dd>Image (beta)</dd>",
        "<dd>Images (via file upload)</dd>",
    ):
        p_mod = page(f"<h1>Widget 7B</h1><dl><dt>Input</dt><dd>Text</dd>{tail}</dl>")
        got = check_answer(ans("Text", "Input"), p_mod, ctx(inp))
        assert outcome(got) == ("failed", "cannot_tell", "bound"), (tail, got)

    for qualifier_tail in ("Partial", "Limited", "Beta", "Coming soon", "Preview"):
        p_yn = page(f"<h1>Widget 7B</h1><div>Structured outputs</div>"
                    f"<div>Yes</div><div>{qualifier_tail}</div>")
        got = check_answer(ans("Yes", "Structured outputs"), p_yn, ctx(so))
        assert outcome(got) == ("failed", "cannot_tell", "bound"), (qualifier_tail, got)

    unpaired_next = page("<h1>Widget 7B</h1><div>Batch API</div><div>Supported</div>"
                         "<div>Structured outputs</div>")
    assert outcome(check_answer(ans("Supported", "Batch API"), unpaired_next, ctx(batch))) \
        == ("failed", "cannot_tell", "bound")

    unheaded_prose = page("<h1>Widget 7B</h1><div>Output</div><div>Text</div>"
                          "<p>This overview mentions audio use cases.</p>")
    assert outcome(check_answer(ans("Text", "Output"), unheaded_prose, ctx(out))) \
        == ("failed", "cannot_tell", "bound")

    # Flattened 2-row grid with Sync/Async column headers above MUST refuse on every row.
    grid = page(
        "<h1>Widget 7B</h1>"
        "<div>Sync</div><div>Async</div>"
        "<div>Batch API</div><div>Supported</div>"
        "<div>Structured outputs</div><div>Supported</div>",
    )
    for facet, label in ((batch, "Batch API"), (so, "Structured outputs")):
        got = check_answer(ans("Supported", label), grid, ctx(facet))
        assert got.status == "failed" and got.value is None, (facet, got)

    # Row-aware D22 lead-in check walks backward over complete sibling pairs above place_at.
    ent_mod = page(
        "<h1>Widget 7B</h1>"
        "<p>Enterprise plan:</p>"
        "<div>Input</div><div>Text, image</div>"
        "<div>Output</div><div>Text</div>",
    )
    assert outcome(check_answer(ans("Text", "Output"), ent_mod, ctx(out))) \
        == ("failed", "cannot_tell", "about_model")
    assert outcome(check_answer(ans("Text, image", "Input"), ent_mod, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    for lead in ("Dedicated:", "Preview:"):
        p_lead = page(
            f"<h1>Widget 7B</h1>"
            f"<p>{lead}</p>"
            f"<div>Batch API:</div><div>Supported</div>"
            f"<div>Structured outputs:</div><div>Supported</div>",
        )
        got = check_answer(ans("Supported", "Structured outputs:"), p_lead, ctx(so))
        assert outcome(got) == ("failed", "cannot_tell", "about_model"), (lead, got)


def test_adjacent_label_price_summary_card_boundary_and_modality_matrix_d25() -> None:
    inp = "model.input_modalities"
    so = "feature.structured_output"
    # 3-line currency price summary card (Price / $2•$10 / Input•Output) + header UI CTA strip
    # under a prose description directly above a separate-line modality pair, plus a downstream
    # modality-status matrix (Image / Input only / Audio / Not supported), proves without a
    # false-positive D25 conflict on "Input only: Audio".
    header_strip = page(
        "<div>Widget 7B</div>"
        "<p>Fast frontier performance for complex work at a lower cost.</p>"
        "<div>Compare Try in Playground</div>"
        "<div>Price</div><div>$2•$10</div><div>Input•Output</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Not supported</div>"
        "<div>Video</div><div>Not supported</div>",
        title="Widget 7B Model | Lab API",
    )
    got = check_answer(ans("Text, Image", "Input"), header_strip, ctx(inp))
    assert got.status == "proved" and got.value == ["image", "text"], got

    # 2-line currency price summary card (Pricing / $2.00 / $10.00) works for set@1 and yes_no@1.
    two_line_price = page(
        "<h1>Widget 7B</h1>"
        "<div>Pricing</div><div>$2.00 / $10.00</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>",
    )
    got_two = check_answer(ans("Text, Image", "Input"), two_line_price, ctx(inp))
    assert got_two.status == "proved" and got_two.value == ["image", "text"], got_two

    yes_no_price = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2•$10</div><div>Input•Output</div>"
        "<div>Structured outputs</div><div>Supported</div>",
    )
    got_yn = check_answer(ans("Supported", "Structured outputs"), yes_no_price, ctx(so))
    assert got_yn.status == "proved" and got_yn.value is True, got_yn

    # B1 regression 1: bare status/value word above a price card MUST refuse at bound.
    status_above_price = page(
        "<h1>Widget 7B</h1>"
        "<div>Not supported</div>"
        "<div>Price</div><div>$2•$10</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), status_above_price, ctx(inp))) \
        == ("failed", "cannot_tell", "bound")

    # B1 regression 2: narrowing lead-in above a sibling pair above a price card MUST refuse D22.
    narrowed_above_sibling_and_price = page(
        "<h1>Widget 7B</h1>"
        "<p>Enterprise plan:</p>"
        "<div>Context window</div><div>200K</div>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>",
    )
    assert outcome(
        check_answer(ans("Text, Image", "Input"), narrowed_above_sibling_and_price, ctx(inp))
    ) == ("failed", "cannot_tell", "about_model")

    # Narrowing D22 lead-in directly above the price summary card MUST still refuse.
    narrowed_price = page(
        "<h1>Widget 7B</h1>"
        "<p>Enterprise plan:</p>"
        "<div>Price</div><div>$2•$10</div><div>Input•Output</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), narrowed_price, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Non-currency, inverted, or status-word lines mimicking a price card MUST refuse at bound.
    for fake in (
        "<div>Price</div><div>Available</div><div>Input•Output</div>",
        "<div>Price</div><div>$2•$10</div><div>Not supported</div>",
        "<div>Status</div><div>$2•$10</div><div>Input•Output</div>",
        "<div>$2</div><div>Price</div>",
    ):
        p_fake = page(
            f"<h1>Widget 7B</h1>{fake}"
            "<div>Input</div><div>Text, Image</div>"
            "<div>Output</div><div>Text</div>",
        )
        assert outcome(check_answer(ans("Text, Image", "Input"), p_fake, ctx(inp))) \
            == ("failed", "cannot_tell", "bound"), fake

    # Qualified price values MUST refuse (either at bound or at D22 about_model).
    for qualified in (
        "<div>Price</div><div>$2 (Enterprise)</div>",
        "<div>Price</div><div>$2 for EU customers</div>",
    ):
        p_qual = page(
            f"<h1>Widget 7B</h1>{qualified}"
            "<div>Input</div><div>Text, Image</div>"
            "<div>Output</div><div>Text</div>",
        )
        got_qual = check_answer(ans("Text, Image", "Input"), p_qual, ctx(inp))
        assert got_qual.status == "failed" and got_qual.reason == "cannot_tell" \
            and got_qual.check in ("bound", "about_model"), (qualified, got_qual)

    # Genuine conflicting adjacent Input / Audio pair elsewhere on the page MUST still refuse.
    real_conflict = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2•$10</div><div>Input•Output</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Details</h2>"
        "<div>Input</div><div>Audio</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), real_conflict, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # N1 regression: genuine combined-label arrow card (NOT preceded by a bare modality value)
    # MUST still trigger D25 conflict rather than being suppressed as a modality-status matrix row.
    combined_label_conflict = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2•$10</div><div>Input•Output</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Details</h2>"
        "<div>Inputs and outputs</div><div>Text, Audio → Text</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), combined_label_conflict, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Round-2 B1 regressions: contradicting modality-status matrices MUST trigger D25 conflict.
    matrix_missing_text = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Output only</div>"
        "<div>Image</div><div>Input only</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), matrix_missing_text, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    matrix_extra_video = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Video</div><div>Input only</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), matrix_extra_video, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    out = "model.output_modalities"
    matrix_output_conflict = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input and output</div>",
    )
    assert outcome(check_answer(ans("Text", "Output"), matrix_output_conflict, ctx(out))) \
        == ("failed", "cannot_tell", "about_model")

    # N2 CTA-strip fail-closed edge cases: status above CTA, CTA without price card, double CTA,
    # and sibling pair above CTA all refuse at bound.
    for cta_bad in (
        "<div>Not supported</div><div>Compare Try in Playground</div>"
        "<div>Price</div><div>$2</div>",
        "<div>Compare Try in Playground</div>",
        "<div>Compare Try in Playground</div><div>Open Docs</div>"
        "<div>Price</div><div>$2</div>",
        "<div>Context window</div><div>200K</div><div>Compare Try in Playground</div>"
        "<div>Price</div><div>$2</div>",
    ):
        p_cta = page(
            f"<h1>Widget 7B</h1>{cta_bad}"
            "<div>Input</div><div>Text, Image</div>"
            "<div>Output</div><div>Text</div>",
        )
        assert outcome(check_answer(ans("Text, Image", "Input"), p_cta, ctx(inp))) \
            == ("failed", "cannot_tell", "bound"), cta_bad

    # N3/N6 currency variants (€ and £) and top < 3 boundary (price card starting at line 0).
    for sym in ("€", "£"):
        p_cur = page(
            f"<h1>Widget 7B</h1>"
            f"<div>Price</div><div>{sym}2•{sym}10</div><div>Input•Output</div>"
            "<div>Input</div><div>Text, Image</div>"
            "<div>Output</div><div>Text</div>",
        )
        got_cur = check_answer(ans("Text, Image", "Input"), p_cur, ctx(inp))
        assert got_cur.status == "proved" and got_cur.value == ["image", "text"], (sym, got_cur)

    p_top0 = page(
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>",
        title="Widget 7B Model | Lab API",
    )
    got_top0 = check_answer(ans("Text, Image", "Input"), p_top0, ctx(inp))
    assert got_top0.status == "proved" and got_top0.value == ["image", "text"], got_top0


def test_modality_matrix_d25_last_row_trailing_unrecognized_and_edge_cases() -> None:
    inp = "model.input_modalities"
    out = "model.output_modalities"
    # Round-3 B1 regression: an unrecognized-status modality row directly trailing an agreeing
    # 2-row matrix (Text / Input and output, Image / Input only, Audio / Input (beta)) MUST refuse.
    trailing_unrecognized = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Input (beta)</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), trailing_unrecognized, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Agreeing output-direction matrix proves cleanly.
    agreeing_output = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Not supported</div>",
    )
    got_out = check_answer(ans("Text", "Output"), agreeing_output, ctx(out))
    assert got_out.status == "proved" and got_out.value == ["text"], got_out

    # Status-first layout (status line directly before first modality row) is NOT treated as an
    # agreeing matrix; falls through to normal D25 pairing and refuses on "Input only: Audio".
    status_first = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Not supported</div>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Not supported</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), status_first, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # One-row fallback (not a >= 2-row matrix) falls through to normal D25 and refuses.
    one_row = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Custom status</div>",
    )
    assert outcome(check_answer(ans("Text, Image", "Input"), one_row, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Round-4 B-1 regression: status-first layout with an unrecognized leading status ("Preview")
    # and decorated trailing modality ("Audio (beta)") MUST NOT be treated as an agreeing matrix.
    unrecognized_status_first = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Preview</div>"
        "<div>Text</div><div>Input only</div>"
        "<div>Image</div><div>Not supported</div>"
        "<div>Audio (beta)</div>",
    )
    assert outcome(check_answer(ans("Text", "Input"), unrecognized_status_first, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # Explicit trailing-row check isolation: matrix ending on "Not supported" followed by an
    # unrecognized-status modality row ("Video / Input (beta)") MUST refuse.
    trailing_after_not_supported = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text, Image</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input and output</div>"
        "<div>Image</div><div>Input only</div>"
        "<div>Audio</div><div>Not supported</div>"
        "<div>Video</div><div>Input (beta)</div>",
    )
    assert outcome(
        check_answer(ans("Text, Image", "Input"), trailing_after_not_supported, ctx(inp))
    ) == ("failed", "cannot_tell", "about_model")

    # R3 review regressions: bottom edge of modality matrix fails closed on tagged/compound
    # trailing rows (with or without following <h2>) and on repeated modalities in one matrix.
    for trailing_html in (
        "<div>Audio (preview)</div><div>Input only</div>",
        "<div>Audio (preview)</div><div>Input only</div><h2>Notes</h2>",
        "<div>Audio and video</div><div>Input only</div>",
    ):
        p_trail = page(
            "<h1>Widget 7B</h1>"
            "<div>Price</div><div>$2</div>"
            "<div>Input</div><div>Text, Image</div>"
            "<div>Output</div><div>Text</div>"
            "<h2>Modalities</h2>"
            "<div>Text</div><div>Input and output</div>"
            "<div>Image</div><div>Input only</div>"
            "<div>Video</div><div>Not supported</div>"
            f"{trailing_html}",
        )
        assert outcome(check_answer(ans("Text, Image", "Input"), p_trail, ctx(inp))) \
            == ("failed", "cannot_tell", "about_model"), trailing_html

    repeated_mod = page(
        "<h1>Widget 7B</h1>"
        "<div>Price</div><div>$2</div>"
        "<div>Input</div><div>Text</div>"
        "<div>Output</div><div>Text</div>"
        "<h2>Modalities</h2>"
        "<div>Text</div><div>Input only</div>"
        "<div>Text</div><div>Not supported</div>",
    )
    assert outcome(check_answer(ans("Text", "Input"), repeated_mod, ctx(inp))) \
        == ("failed", "cannot_tell", "about_model")

    # R3 review regression: scope-narrowing lines ("In API", "In Playground", "In Studio",
    # "API Console") above a price card MUST NOT be treated as a UI CTA strip.
    so = "feature.structured_output"
    for narrowing in ("In API", "In Playground", "In Studio", "API Console"):
        p_narrow = page(
            f"<h1>Widget 7B</h1><div>{narrowing}</div>"
            "<div>Price</div><div>$2</div>"
            "<div>Structured outputs</div><div>Supported</div>",
        )
        assert outcome(check_answer(ans("Supported", "Structured outputs"), p_narrow, ctx(so))) \
            == ("failed", "cannot_tell", "bound"), narrowing
