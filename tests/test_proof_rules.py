"""MODEL-646: the four rules that read a value (docs/design/proof-of-a-value.md, 9.4).

Every page and name here is invented: the model ``acme/widget-7b`` ("Widget 7B"), its sibling
"Widget 7B Pro" and the host ``docs.acme.example``. Nothing calls a model or the network.
Most cases go through ``check_answer``; the rest call a rule directly with the text the check
would give it.
"""

from __future__ import annotations

import socket
from datetime import date

import pytest

from decision import proof
from decision.page_lines import Line, page_lines
from decision.proof import (
    CLAUSE,
    CONVENTIONS_BUILT,
    RULES,
    THINKING_SWITCH,
    Answer,
    Checked,
    Context,
    check_answer,
)
from decision.registry import PROOF_CONVENTION_RULES, PROOF_TYPE_RULES, default

CONTEXT = "model.context_window"
OUTPUT = "model.max_output_tokens"
RELEASE = "model.release_date"
INPUT = "model.input_modalities"
OUTPUTS = "model.output_modalities"
TOOLS = "feature.tool_calling"
STRUCTURED = "feature.structured_output"
STREAMING = "feature.streaming"
BATCH = "feature.batch"
EFFORT = "feature.effort_controls"
TITLE = "Widget 7B - docs.acme.example"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


def ctx(facet: str = CONTEXT, *, lab_source: bool = True, names=("Widget 7B", "widget-7b"),
        others=("Widget 7B Pro",)) -> Context:
    return Context(facet=facet, names=names, others=others, lab_source=lab_source, related={},
                   today=date(2026, 12, 9), keeps_copies=True)


def spec(facet: str):
    return default().facet(facet).proof


def rule(facet: str):
    return RULES[spec(facet).rule]


def read(facet: str, text: str, header_cell: str | None = None, line: Line | None = None,
         **kw) -> tuple:
    """The rule's reading of ``text``, as the check gives it."""
    line = line if line is not None else Line(text, "text")
    got = rule(facet).read(line, text, header_cell, spec(facet), ctx(facet, **kw))
    return got[1] if got[0] == "value" else got[0]


def row(*cells: str) -> Line:
    return Line(" | ".join(cells), "row", table=0, cells=tuple(cells))


def check(facet: str, body: str, quote: str, *support: str, title: str = TITLE,
          **kw) -> Checked:
    page = page_lines(f"<html><head><title>{title}</title></head><body>{body}</body></html>"
                      .encode())
    return check_answer(Answer(quote, tuple(support), None), page, ctx(facet, **kw))


def result(got: Checked):
    return got.value if got.status == "proved" else (got.status, got.reason, got.check)


def table(header, *rows) -> str:
    head = "<tr>" + "".join(f"<th>{c}</th>" for c in header) + "</tr>" if header else ""
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table>{head}{body}</table>"


# ── the table of rules ──────────────────────────────────────────────────────────────────


def test_every_registered_rule_has_code_and_no_more() -> None:
    assert set(RULES) == set(PROOF_TYPE_RULES) and CONVENTIONS_BUILT == set(PROOF_CONVENTION_RULES)


def test_the_convention_ids_match_the_registry() -> None:
    assert dict(proof.CONVENTION_RULES) == {
        c.id: c.rule for c in default().conventions().values()}


def test_every_size_label_and_io_word_of_the_registry_is_known() -> None:
    reg = default()
    blocks = [f.proof for f in reg.facets() if f.proof is not None]
    sizes = {label for b in blocks if b.rule == "tokens@1" for label in b.labels}
    assert sizes <= set(proof.SIZE_LABELS)
    assert proof.CONTEXT_LABELS == reg.facet(CONTEXT).proof.labels
    assert proof.OUTPUT_LABELS == reg.facet(OUTPUT).proof.labels
    words = {w for b in blocks if b.rule == "set@1" for w in b.io}
    assert words <= set(proof.IO_WORDS)
    assert proof._ARROW_INPUT_VALUES == tuple(
        w for _, ws in reg.facet(INPUT).proof.values for w in ws)
    assert proof._ARROW_OUTPUT_VALUES == tuple(
        w for _, ws in reg.facet(OUTPUTS).proof.values for w in ws)


def test_the_listed_constants() -> None:
    assert CLAUSE.pattern == r";|,\s|\bbut\b|\bwhile\b|\bwhereas\b"
    assert THINKING_SWITCH == ("enable thinking", "disable thinking", "thinking mode",
                               "thinking on", "thinking off", "toggle thinking", "turn thinking",
                               "extended thinking")


# ── tokens@1 (R1) ───────────────────────────────────────────────────────────────────────


TOKENS_PROVES = [
    (CONTEXT, "Context window: 32K tokens", 32000),                  # R1: never 32,768
    (CONTEXT, "Context window 32K (32,768 tokens)", 32768),          # the full number wins
    (CONTEXT, "Context window 200K, max output 64K", 200000),        # clause cut
    (OUTPUT, "Context window 200K, max output 64K", 64000),
    (CONTEXT, "Context window: 1M (1,048,576 tokens)", 1048576),
    (CONTEXT, "Context window: 1.5M tokens", 1500000),
    (CONTEXT, "Context window: 128 thousand tokens", 128000),
    (CONTEXT, "Context window: 1 million tokens", 1000000),
    (CONTEXT, "Context window: 200000", 200000),
    (CONTEXT, "Context window: up to 200K tokens", 200000),          # a maximum, not a bound
    (CONTEXT, "Context window: maximum 128K tokens", 128000),
    (OUTPUT, "Max output tokens: 8,192", 8192),
    (CONTEXT, "Widget 7B supports a 32K-token context window.", 32000),
]
#: D18: a line with the model's id after its owner proves only when the names list
#: that whole id: (facet, text, the id to list, the value).
OWNED_PROVES = [
    (CONTEXT, "acme/widget-7b: context window 32,768 (32K)", "acme/widget-7b", 32768),
    (CONTEXT, "acme/widget-7b context window: 32K tokens", "acme/widget-7b", 32000),
    (CONTEXT, "acme-ai/widget-7b context window: 32K tokens", "acme-ai/widget-7b", 32000),
]
NAMES = ("Widget 7B", "widget-7b")


@pytest.mark.parametrize("facet, text, expected", TOKENS_PROVES)
def test_tokens_proves_one_reading(facet, text, expected) -> None:
    assert read(facet, text) == expected


@pytest.mark.parametrize("facet, text, listed, expected", OWNED_PROVES)
def test_an_id_with_an_owner_reads_only_when_it_is_listed(facet, text, listed, expected) -> None:
    # D18: no owner word is known; the whole "owner/name" is one of the model's names or it is
    # another owner's copy
    assert read(facet, text, names=NAMES + (listed,)) == expected
    assert result(check(facet, f"<p>{text}</p>", text, names=NAMES + (listed,))) == expected
    assert read(facet, text) == "cannot_tell"
    assert result(check(facet, f"<p>{text}</p>", text)) == ("failed", "cannot_tell", "bound")
    other = text.replace(listed, "tinker-lab/widget-7b")
    assert read(facet, other, names=NAMES + (listed,)) == "cannot_tell"
    assert result(check(facet, f"<p>{other}</p>", other, names=NAMES + (listed,))) == \
        ("failed", "cannot_tell", "bound")


@pytest.mark.parametrize("text", [
    # B1 read these; the gate (B10, B11) refuses each: a year, a word or a number it does not know
    "Context window: raised in 2024 to 128K tokens",
    "Context window since 2025: 200,000 tokens",
    "Context window (March 2026): 128K tokens",
    "Context window: 128,000 tokens (about 96K words)",
    "Widget 7B pairs a 600M parameter encoder with a 32K token context window.",
    "The context window is now 131,072 tokens, up from 32,768.",
])
def test_tokens_the_gate_refuses_what_b1_read(text) -> None:
    assert read(CONTEXT, text) == "cannot_tell"


@pytest.mark.parametrize("text", [
    "Supports a 128K or 200K context window",
    "Context window: 128K or 200K tokens",
    "Context window: 128K to 200K tokens",
    "Context window: 128K-200K tokens",
    "Context window: 128K/200K tokens",
    "Context window sizes: 1, 2 or 4 million tokens",
    "Context window: 128K (100,000 tokens)",                         # they do not agree
    "Context window: 128,000 or 256,000 tokens",
    # a bound or an estimate
    "Context window: over 100K tokens", "Context window: more than 100K tokens",
    "Context window: at least 100K tokens", "Context window: above 100K tokens",
    "Context window: exceeds 100K tokens", "Context window: >100K tokens",
    "Context window: ≥100K tokens", "Context window: >= 100K tokens",
    "Context window: 128K+ tokens", "Context window: 128K tokens or more",
    "Context window: about 200,000 tokens", "Context window: around 200K tokens",
    "Context window: approximately 200K tokens", "Context window: roughly 200K tokens",
    "Context window: nearly 200K tokens", "Context window: almost 200K tokens",
    "Context window: ~ 32k tokens", "Context window: ≈32K tokens",
    # denied or retired
    "The context window is no longer 32,768 tokens; it is now 131,072.",
    "Context window: previously 32K tokens", "Context window: formerly 32K tokens",
    "The context window used to be 32K tokens", "Context window: not 128K tokens",
    "Context window of 32K tokens instead of 16K",
    # B8: a scale or multiplier that stands apart from the number
    "Context window: 2,000 tokens K", "Context window: 128 tokens (thousands)",
    "Context window: 128 (x1000)", "Context window: 128 ×1000",
    "Context window: 128 x 1,000 tokens",
    "Context window in thousands: 128", "Context window (in K): 128",
    "Context window (thousands): 128", "Context window (K): 128", "Context window, in millions: 1",
    "Context window: 1,000. Thousand", "Context window: 128, K",
    "Context window: 2,000 K tokens", "Context window: 1,000 thousand tokens",
    "Context window: 128 (K) tokens", "Context window: 128-thousand tokens",
    "Context window: 128/K tokens", "Context window: a 2-million-token window",
    "Max output (K tokens): 128", "Context window, in thousands of tokens: 128",
    "Context window: 1.5 tokens",
])
def test_tokens_cannot_tell(text) -> None:
    facet = OUTPUT if text.startswith("Max output") else CONTEXT
    assert read(facet, text) == "cannot_tell"


@pytest.mark.parametrize("facet, text", [
    (CONTEXT, "The page lists models and pricing"),
    (CONTEXT, "Context window: very large"),
    (CONTEXT, "Context window: approx. 200K tokens"),                 # the sentence end cuts
    (CONTEXT, "Context window: up to 8,192 characters per request"),
    (CONTEXT, "Context window: 8,192 words"), (CONTEXT, "Context window: 8,192 bytes"),
    (CONTEXT, "Context window: 300 pages"), (CONTEXT, "Context window: 600M parameters"),
    (CONTEXT, "Context window: 7B parameters"), (CONTEXT, "Context window: 1,536 dimensions"),
    (CONTEXT, "Context window: 20 images"), (CONTEXT, "Context window: 4K video"),
    (CONTEXT, "Context window: 300 frames"), (CONTEXT, "Context window: 50 requests"),
    (CONTEXT, "Context window: 10 users"), (CONTEXT, "Context window: $2"),
    (CONTEXT, "Context window: 40%"), (CONTEXT, "Context window: 30 seconds"),
    (CONTEXT, "Context window: 16 GB"), (CONTEXT, "Context window: 16GB"),
    (OUTPUT, "Max output: 4K video at 30 frames per second"),
    (OUTPUT, "Max output speed: 1,000 tokens per second"),            # a rate is not a size
    (OUTPUT, "Max output: 1,000 tokens per minute"), (OUTPUT, "Max output: 1,000 tokens/s"),
    (OUTPUT, "Max output: 1,000 TPM"), (OUTPUT, "Max output: 8,192 per request"),
    (OUTPUT, "Output tokens per minute: 40,000"),
    (OUTPUT, "Output: $0.40 per 1M output tokens"),
    (CONTEXT, "128K tokens, max output 8K"),                          # no label of its own
    (CONTEXT, "Max output tokens: 8,192"),                            # another fact's label
])
def test_tokens_no_proof(facet, text) -> None:
    assert read(facet, text) == "no_proof"


def test_tokens_the_row_of_two_labelled_cells() -> None:
    whole = "Context window 128,000 | Max output 8,192"
    # B1: "Input" and "Output" are no header words of a size, so
    # the gate refuses each cell's quote (B10, B11); the whole row never reads the other fact's
    # value
    body = table(["Input", "Output"], ["Context window 128,000", "Max output 8,192"])
    header = "Input | Output"
    assert result(check(CONTEXT, body, "Context window 128,000", header)) == \
        ("failed", "cannot_tell", "read")
    assert result(check(OUTPUT, body, "Max output 8,192", header)) == \
        ("failed", "cannot_tell", "read")
    assert result(check(CONTEXT, body, whole, header)) == ("failed", "no_proof", "read")
    # under header words a size may hold, each fact reads its own cell
    body = table(["Size", "Limit"], ["Context window 128,000", "Max output 8,192"])
    header = "Size | Limit"
    assert result(check(CONTEXT, body, "Context window 128,000", header)) == 128000
    assert result(check(OUTPUT, body, "Max output 8,192", header)) == 8192
    assert result(check(OUTPUT, body, whole, header)) == 8192
    assert check(CONTEXT, body, whole, header).value != 8192
    assert result(check(CONTEXT, body, whole, header)) == ("failed", "no_proof", "read")


def test_tokens_a_value_cell_under_a_labelled_header() -> None:
    header = "Model | Context window | Max output tokens"
    body = table(header.split(" | "), ["Widget 7B", "128,000", "8,192"])
    assert result(check(CONTEXT, body, "Widget 7B | 128,000 | 8,192", header)) == 128000
    assert result(check(OUTPUT, body, "Widget 7B | 128,000 | 8,192", header)) == 8192
    sixteen = table(["Model", "Max output tokens"], ["Widget 7B", "16K"])
    assert result(check(OUTPUT, sixteen, "Widget 7B | 16K", "Model | Max output tokens")) == 16000
    # "Supports 128K or 200K context": two readings in one value cell. Tested on a row only: in
    # prose "context" alone is no label, so the prose form needs the full label (B14)
    assert read(CONTEXT, "Supports 128K or 200K context", "Context window",
                row("Widget 7B", "Supports 128K or 200K context")) == "cannot_tell"


def test_tokens_a_comparison_table_takes_the_label_from_the_first_cell() -> None:
    body = table(["Spec", "Widget 7B", "Widget 7B Pro"], ["Context window", "128K", "256K"])
    got = check(CONTEXT, body, "Context window | 128K | 256K", "Spec | Widget 7B | Widget 7B Pro",
                title="docs.acme.example")
    assert result(got) == 128000


@pytest.mark.parametrize("header_cell, cells", [
    ("Context (K tokens)", ("Widget 7B", "128")),
    ("Value, thousands", ("Context window", "128")),
    ("Context window", ("Context window (in thousands)", "128")),
])
def test_tokens_a_note_of_scale_beside_the_value_cannot_tell(header_cell, cells) -> None:
    assert read(CONTEXT, cells[1], header_cell, row(*cells)) == "cannot_tell"


def test_tokens_a_note_of_scale_in_a_headerless_row_cannot_tell() -> None:
    text = "Limits (in thousands) | Context window | 128"
    assert read(CONTEXT, text, None, row(*text.split(" | "))) == "cannot_tell"
    body = table(None, ["Limits (in thousands)", "Context window", "128"])
    got = check(CONTEXT, body, "Context window | 128")
    assert result(got) == ("failed", "cannot_tell", "read")


@pytest.mark.parametrize("text, refuses", [
    ("K tokens", True), ("(thousands)", True), ("in millions", True), ("Characters", True),
    ("Tokens per minute", True), ("Max output (K tokens)", True), ("x1000", True),
    ("Context window", False), ("Max output", False), ("Preview", False), ("Notes", False),
    ("", False), ("Widget 7B", False),
])
def test_tokens_refuses_a_note_of_scale_or_another_unit(text, refuses) -> None:
    assert rule(CONTEXT).refuses(text, spec(CONTEXT)) is refuses


def test_tokens_a_rate_label_is_not_about_the_fact() -> None:
    rows = table(["Limit", "Value"], ["Output tokens per minute", "40,000"])
    body = "<h2>Rate limits</h2>" + rows
    got = check(OUTPUT, body, "Output tokens per minute | 40,000", "Limit | Value")
    assert result(got) == ("failed", "no_proof", "about_fact")


# ── yes_no@1 (R2, R3) ───────────────────────────────────────────────────────────────────


YES_NO_PROVES = [
    (TOOLS, "Function calling: not supported", False),                # R2 with a denial
    (TOOLS, "Function calling: No", False), (TOOLS, "Tool calling: None", False),
    (TOOLS, "Tool calling: unsupported", False),
    (TOOLS, "Tool calling: not available", False), (STREAMING, "Streaming: ✕", False),
    (STREAMING, "Streaming: ×", False), (STREAMING, "Streaming: ✗", False),
    (STREAMING, "Streaming: ✘", False),
    (TOOLS, "The model doesn’t support function calling", False),
    (TOOLS, "Widget 7B does not support function calling.", False),
    (STREAMING, "Streaming is not supported", False),
    (STREAMING, "Widget 7B supports streaming.", True),               # a value word, no denial
    (STRUCTURED, "Structured outputs: supported (JSON schema)", True),
    (STRUCTURED, "Structured outputs: no", False),                    # the longest label wins
    (STREAMING, "Streaming: No", False),
    (STREAMING, "Streaming: yes", True), (TOOLS, "Tool calling: ✓", True),
    (TOOLS, "Function calling is available", True),
    (EFFORT, "Set enable_thinking to false to turn thinking off", True),  # R3: a switch
    (EFFORT, "Set the thinking.type parameter to turn thinking on", True),
    (EFFORT, "Effort level: low, medium or high", True),                 # R3: levels
]


@pytest.mark.parametrize("facet, text, expected", YES_NO_PROVES)
def test_yes_no_proves(facet, text, expected) -> None:
    assert rule(facet).about(text, None, spec(facet))
    assert read(facet, text) is expected


@pytest.mark.parametrize("facet, text", [
    (STREAMING, "Streaming: -"), (STREAMING, "Streaming: –"), (STREAMING, "Streaming: —"),
    (STREAMING, "Streaming: n/a"), (STREAMING, "Streaming: TBD"), (STREAMING, "Streaming:"),
    (TOOLS, "Function calling: coming soon"), (BATCH, "Batch API: planned"),
    (TOOLS, "Function calling is on the roadmap"), (TOOLS, "Function calling: not yet"),
    (STREAMING, "Streaming will be supported"), (TOOLS, "Function calling is upcoming"),
    (TOOLS, "Function calling is in development"), (TOOLS, "Function calling: waitlist"),
    (TOOLS, "Function calling: soon"),
    (EFFORT, "reasoning_effort is ignored for this model"),
    (EFFORT, "reasoning_effort has no effect"),
    (EFFORT, "reasoning_effort: not used"),
    (STREAMING, "Widget 7B does not not support streaming."),
    (STREAMING, "Streaming: yes; streaming: no"),
    (TOOLS, "Widget 7B offers no function calling"),
    (TOOLS, "Function calling: partial"), (TOOLS, "Function calling: see the guide"),
    (STREAMING, "Streaming: low"),
    # B2 read these; the gate (B10, B11) refuses each: a word it does not know
    (TOOLS, "Tool calling: false"), (TOOLS, "Widget 7B does not offer function calling"),
    (TOOLS, "Tool calling: Yes (not in streaming mode)"),
    (TOOLS, "Tool calling: yes, with no limits"), (TOOLS, "Function calling with no extra setup"),
    (STREAMING, "Streaming cannot be disabled"),
    (STREAMING, "Streaming is not only supported but on by default"),
    (BATCH, "The Batch API accepts up to 10,000 requests per job."),
    (EFFORT, "reasoning-effort: high"),                               # one level states no control
])
def test_yes_no_cannot_tell(facet, text) -> None:
    assert read(facet, text) == "cannot_tell"


@pytest.mark.parametrize("facet, text", [
    (TOOLS, "The page lists models and pricing"),                     # R2: silence is never False
    (STREAMING, "Try the Streamorra demo app."), (STREAMING, "Downstream tasks: chat"),
    (BATCH, "Minibatch: 8"), (BATCH, "Recommended batch size: 32"),
    (STRUCTURED, "Each tool takes a JSON Schema of the tool arguments."),
    (STRUCTURED, "Function parameters are given as a JSON schema."),
    (STREAMING, "Set enable_thinking to false to turn thinking off"),  # R3 is effort's only
    (EFFORT, "Toggle thinking in the chat app"),
    (EFFORT, "Thinking mode: on by default"),
    (EFFORT, "Widget 7B is not a reasoning model."),
])
def test_yes_no_no_proof(facet, text) -> None:
    assert not rule(facet).about(text, None, spec(facet))
    assert read(facet, text) == "no_proof"


@pytest.mark.parametrize("text", [
    "Extended thinking is always on and cannot be turned off; the thinking parameter is fixed.",
    "Thinking is always active: enable_thinking is accepted but changes nothing",
    "The enable_thinking parameter is permanently enabled",
    "Toggle thinking in the chat app, or with the thinking parameter",
    "Use enable_thinking to switch to the reasoning model",
    "With enable_thinking the model decides when thinking is on",
])
def test_yes_no_a_thinking_switch_that_is_no_control(text) -> None:
    assert read(EFFORT, text) == "no_proof"


def test_yes_no_a_row_is_read_as_a_row() -> None:
    header = "Model | Streaming | Batch API"
    body = table(header.split(" | "), ["Widget 7B", "Yes", "No"])
    assert result(check(STREAMING, body, "Widget 7B | Yes | No", header)) is True
    assert result(check(BATCH, body, "Widget 7B | Yes | No", header)) is False
    status = table(["Feature", "Status"], ["Function calling", "Not supported"])
    assert result(check(TOOLS, status, "Function calling | Not supported",
                        "Feature | Status")) is False
    cmp = table(["Parameter", "Widget 7B"], ["reasoning_effort", "✕"])
    assert result(check(EFFORT, cmp, "reasoning_effort | ✕", "Parameter | Widget 7B")) is False
    bare = table(None, ["Function calling", "No"])
    assert result(check(TOOLS, bare, "Function calling | No")) is False
    two = table(None, ["Streaming", "Yes", "No"])
    assert result(check(STREAMING, two, "Streaming | Yes | No")) == \
        ("failed", "cannot_tell", "read")
    for cell in ["-", "N/A", "TBD", "Coming soon"]:
        body = table(["Feature", "Status"], ["Streaming", cell])
        assert result(check(STREAMING, body, f"Streaming | {cell}", "Feature | Status")) == \
            ("failed", "cannot_tell", "read"), cell


def test_yes_no_a_bound_header_names_the_feature() -> None:
    # ("Streaming", True) only with a bound header cell "Streaming" over the value "Yes"
    body = table(["Model", "Streaming"], ["Widget 7B", "Yes"])
    assert result(check(STREAMING, body, "Widget 7B | Yes", "Model | Streaming")) is True
    assert read(STREAMING, "Yes", "Streaming", row("Widget 7B", "Yes")) is True
    assert read(STREAMING, "Streaming") == "no_proof"


# ── date@1 (R4) ─────────────────────────────────────────────────────────────────────────


DATE_PROVES = [
    ("Released March 5, 2026", "2026-03-05"),
    ("Widget 7B was released on March 5, 2026.", "2026-03-05"),
    ("Released 2026-03-05", "2026-03-05"), ("Released 5 March 2026", "2026-03-05"),
    ("Released Mar 5, 2026", "2026-03-05"), ("Released 2026/03/05", "2026-03-05"),
    ("Release date: March 5, 2026", "2026-03-05"),
    ("We released Widget 7B to the API on March 5, 2026.", "2026-03-05"),
]
DATE_REFUSES = [
    ("Widget 7B, our new model, was released on March 5, 2026", "cannot_tell"),  # gate: "our new"
    ("Updated March 5, 2026 and March 9, 2026", "cannot_tell"),
    ("Released March 5, 2026 and updated March 9, 2026", "cannot_tell"),
    ("Released in April 2026", "no_proof"),                           # a month is not a day
    ("Released: Gizmo 4.9 April 2026", "no_proof"),                    # a version is not a day
    ("Now available: widget-7b-2026-08-06", "no_proof"),               # inside an identifier
    ("Widget 7B was not released on March 1, 2026", "cannot_tell"),
    ("Widget 7B was released on March 1, 2026, not as planned", "cannot_tell"),
    ("Released: delayed to March 1, 2026", "cannot_tell"),
    ("Release delayed: March 1, 2026", "no_proof"),            # no release wording
    ("Released, then postponed, March 1, 2026", "cannot_tell"),
    ("Widget 7B will be released on March 1, 2026", "cannot_tell"),
    ("The release is planned: released March 1, 2026", "cannot_tell"),
    ("Released June 5", "no_proof"),                                   # no year, no heading
    ("The page lists models and pricing", "no_proof"),
]


@pytest.mark.parametrize("text, expected", DATE_PROVES + DATE_REFUSES)
def test_date_reads_one_full_date(text, expected) -> None:
    assert read(RELEASE, text) == expected


def test_date_a_reseller_page_is_no_proof() -> None:
    assert read(RELEASE, "Released March 5, 2026", lab_source=False) == "no_proof"


def test_date_a_version_or_a_name_is_never_a_day() -> None:
    gizmo = ("Gizmo Z4.9", "gizmo-z4.9")
    assert read(RELEASE, "Released: Gizmo Z4.9 April 2026", names=gizmo) == "no_proof"
    assert read(RELEASE, "Released: Gizmo Z4.9 April 2026", names=("Gizmo",),
                others=gizmo) == "no_proof"
    assert read(RELEASE, "Released v2.5 March 2026") == "no_proof"


def test_date_about_needs_release_wording_in_the_quote() -> None:
    about = rule(RELEASE).about
    assert about("Widget 7B was released on March 5, 2026.", None, spec(RELEASE))
    assert not about("Widget 7B | March 5, 2026", "Release date", spec(RELEASE))
    assert not about("Introducing Widget 7B 2026-07-14", None, spec(RELEASE))
    assert not about("Last updated 2026-07-14 | Release notes", None, spec(RELEASE))


@pytest.mark.parametrize("heading, quote, expected", [
    ("2026 updates", "March 5: Widget 7B released", "2026-03-05"),
    ("2026", "Sep 17: Released Widget 7B to the API", "2026-09-17"),
    ("Changelog", "Widget 7B released June 5", ("failed", "no_proof", "read")),
    ("2025 and 2026", "Widget 7B released June 5", ("failed", "no_proof", "read")),
    ("1999", "Widget 7B released June 5", ("failed", "no_proof", "read")),
])
def test_date_a_month_and_day_take_the_year_of_the_bound_heading(heading, quote,
                                                                  expected) -> None:
    body = f"<h1>Changelog</h1><h2>{heading}</h2><p>{quote}</p><p>Copyright 2025 Acme</p>"
    assert result(check(RELEASE, body, quote, heading, title="Changelog")) == expected


def test_date_a_year_comes_from_the_bound_heading_only() -> None:
    body = "<h2>2026</h2><p>Widget 7B released June 5</p>"
    assert result(check(RELEASE, body, "Widget 7B released June 5")) == \
        ("failed", "no_proof", "read")  # the heading was not given in support
    assert read(RELEASE, "Widget 7B released June 5. Copyright 2025") == "no_proof"


# ── set@1 ───────────────────────────────────────────────────────────────────────────────


SET_PROVES = [
    (INPUT, "Input: text, images and PDF", ["document", "image", "text"]),
    (INPUT, "Inputs: text, image, audio", ["audio", "image", "text"]),
    (OUTPUTS, "Output: text", ["text"]),
    (INPUT, "Widget 7B input is text and image.", ["image", "text"]),
    (INPUT, "Accepts: text and image", ["image", "text"]),        # a label, then ":", then values
    # B17: left of the first ":" a label with plain words; right of it only the values
    (INPUT, "Input modalities: text, image, audio", ["audio", "image", "text"]),
    (INPUT, "Supported input types: text, image", ["image", "text"]),
    (INPUT, "Widget 7B input: text, image", ["image", "text"]),
]
SET_REFUSES = [
    # B15, 4: a verb before the values, or the values before the noun, states no list
    (INPUT, "Accepts text and image input", "cannot_tell"),
    (OUTPUTS, "Widget 7B generates text.", "cannot_tell"),
    (INPUT, "Supports image input", "cannot_tell"),
    (INPUT, "Image input", "cannot_tell"),
    (INPUT, "Image input modalities", "cannot_tell"),               # B17: no parting
    (INPUT, "Input: text. Supports image input", "cannot_tell"),    # B17: words right of it
    (INPUT, "Input: text, image only", "cannot_tell"),             # a word after the last value
    (INPUT, "Input: text, images and PDF documents", "cannot_tell"),   # gate: two value words
    (OUTPUTS, "Returns embeddings with 1,024 dimensions.", "cannot_tell"),  # gate: a number
    (INPUT, "Accepts text input. Image generation is separate.", "cannot_tell"),
    (INPUT, "Widget 7B is a text model. It accepts images.", "cannot_tell"),
    (INPUT, "Input: text and image; output: text", "cannot_tell"),     # both directions
    (OUTPUTS, "Input: text and image; output: text", "cannot_tell"),
    (INPUT, "Input: text only. Images are not supported.", "cannot_tell"),
    (INPUT, "Accepts text input. Image input is coming soon.", "cannot_tell"),
    (INPUT, "Input: text; audio input will be added", "cannot_tell"),
    (INPUT, "Accepts text but not images", "cannot_tell"),
    (OUTPUTS, "Outputs: an embedding model", "cannot_tell"),           # a kind label alone
    (INPUT, "Accepts long-context prompts", "no_proof"),               # whole words only
    (OUTPUTS, "Widget 7B returns results in under a second.", "no_proof"),
    (INPUT, "Model type: Text embedding", "no_proof"),
]


@pytest.mark.parametrize("facet, text, expected", SET_PROVES + SET_REFUSES)
def test_set_reads_value_words_beside_this_direction(facet, text, expected) -> None:
    assert read(facet, text) == expected


def test_set_an_embedding_model_alone_cannot_tell() -> None:
    # ("An embedding model", "cannot_tell"): under an output header, a kind label tells nothing
    assert read(OUTPUTS, "An embedding model", "Outputs",
                row("Widget 7B", "An embedding model")) == "cannot_tell"
    assert not rule(OUTPUTS).about("An embedding model", None, spec(OUTPUTS))


def test_set_the_cell_under_the_bound_header() -> None:
    header = "Model | Input | Output"
    body = table(header.split(" | "), ["Widget 7B", "Text, image", "Text"])
    quote = "Widget 7B | Text, image | Text"
    assert result(check(INPUT, body, quote, header)) == ["image", "text"]
    assert result(check(OUTPUTS, body, quote, header)) == ["text"]
    # B17: a label with plain words, then a cell edge, then the values
    first = table(["Spec", "Value"], ["Input modalities", "Text, audio"])
    assert result(check(INPUT, first, "Input modalities | Text, audio", "Spec | Value")) == \
        ["audio", "text"]


def test_set_about_needs_an_io_word_of_this_direction() -> None:
    about = rule(INPUT).about
    assert about("Accepts text", None, spec(INPUT))
    assert about("Text, image", "Input", spec(INPUT))
    assert not about("Widget 7B produces textual embeddings.", None, spec(INPUT))
    assert not about("Input: text and image", None, spec(OUTPUTS))


# ── the gate (B10 to B13): a value only for text the rule knows whole ─────────────────────


def p(facet: str, text: str, reason: str = "cannot_tell", quote: str | None = None):
    return (facet, f"<p>{text}</p>", quote or text, (), reason)


def t(facet: str, header: list[str], cells: list[str], reason: str = "cannot_tell"):
    return (facet, table(header, cells), " | ".join(cells), (" | ".join(header),), reason)


C, OT, R, T, S, E = CONTEXT, OUTPUT, RELEASE, TOOLS, STREAMING, EFFORT
IN, OM = INPUT, OUTPUTS
#: Inputs that hold a value and do not state it for this fact and this model, each with the
#: reason it is refused for (B10 to B13).
REFUSED = [
    # a clause that leaves the label out
    p(C, "Context window: 128,000; 1M in beta", quote="Context window: 128,000"),
    *[case for text in ("Context window: 128,000 tokens; 1,000,000 tokens in beta",
                        "Context window: 128,000 tokens but 1M in beta",
                        "Context window: 128,000 tokens while 1M is available in beta",
                        "Context window: 128,000 tokens. 1M in beta.",
                        "Context window: 128,000 tokens; 64,000 on the free tier",
                        "Context window: 128,000 tokens. The default is 32,000.")
      for case in (p(C, text), p(C, text, quote="Context window: 128,000 tokens"))],
    p(OT, "Max output: 8K tokens; 16K with the beta header"),
    p(OT, "Max output: 8K tokens; 16K with the beta header", quote="Max output: 8K tokens"),
    p(OT, "Max output tokens: default 1,024, maximum 8,192"),
    p(OT, "Max output tokens: default 1,024, maximum 8,192",
      quote="Max output tokens: default 1,024"),
    # a number glued to "," or "."
    p(C, "Context window: 128K,1M"), p(C, "Context window: 1M,128K"),
    p(C, "Context window: 128K..1M"), p(C, "Context window: 128K.256K tokens"),
    # a word after a number
    p(C, "Context window: 128,000 normally and 1,000,000 with the beta header"),
    p(C, "Context window: 128,000 natively, 1,000,000 with retrieval"),
    p(OT, "Max output tokens raised to 8,192 from 4,096"),
    *[p(OT, f"Max output tokens: 8,192 {word} {year}")
      for word in ("until", "through", "before", "after", "starting") for year in (2026, 2027)],
    # " | " in prose
    p(OT, "Max output tokens: 8,192 | 16,384"),
    p(C, "Context window: 128,000 tokens | 1,000,000 tokens (beta)"),
    # switching to another model
    p(E, "Disable thinking by switching models in the dropdown; usage.thinking_tokens counts it"),
    # a schema in a tool setting
    p(STRUCTURED, "Tools are defined with a JSON schema."),
    p(STRUCTURED, "Each tool is described by a JSON schema."),
    p(STRUCTURED, "Pass a JSON schema in the tools array."),
    p(STRUCTURED, "JSON schema for tools: supported"),
    t(STRUCTURED, ["Model", "JSON schema for tools"], ["Widget 7B", "Yes"]),
    # the future and plans
    p(T, "Function calling is expected next quarter."),
    p(T, "Function calling is scheduled for Q3."), p(T, "Function calling launches next month."),
    p(T, "We plan to add function calling."), p(T, "Function calling may be supported."),
    p(T, "Function calling is supported in a future version."),
    p(T, "Function calling is supported starting next month."),
    t(S, ["Model", "Streaming (coming soon)"], ["Widget 7B", "Yes"]),
    t(S, ["Model", "Streaming (planned)"], ["Widget 7B", "Yes"]),
    t(S, ["Model", "Streaming in 2027"], ["Widget 7B", "Yes"]),
    p(IN, "Input: text, images may be supported"), p(IN, "Input: text, images later"),
    p(IN, "Input: text, images next year"), p(IN, "Input: text, images (expected)"),
    p(R, "Will launch March 5, 2026; launched teaser today"),
    p(R, "Release target: March 5, 2026; released"),
    # naming a feature is never a yes
    *[p(T, text) for text in (
        "Is function calling supported?", "See the function calling guide.",
        "Function calling guide", "Function calling examples", "Learn about function calling.",
        "Users ask about function calling.", "Function calling was removed in v2.",
        "Function calling is deprecated.", "Function calling is disabled.",
        "Function calling was discontinued.", "Function calling has been sunset.",
        "Function calling used to be supported.", "Function calling was previously supported.",
        "Function calling is broken.", "Function calling requires a different model.")],
    # D2: a name in no list is another model's, so step 4 refuses it
    p(T, "For function calling, use Widget 9.", "no_proof"),
    p(E, "reasoning_effort is deprecated"), p(E, "reasoning_effort was removed"),
    # "every ... but X", and a denial in a clause that names no feature
    p(T, "Every feature but function calling is supported."),
    p(T, "Function calling is supported in version 3, not this one."),
    # a sign
    p(OT, "Max output tokens: -8192"),
    # tokens@1: the future
    p(C, "Context window will be 1M tokens"), p(C, "Context window: 1M tokens coming soon"),
    p(C, "Context window: 1M tokens (planned)"), p(C, "A context window of 1M tokens is planned"),
    p(OT, "Max output tokens will increase to 8,192"), p(C, "Context window: 128K tokens in 2027"),
    # bounds and estimates
    *[p(C, f"Context window: 128K tokens{tail}") for tail in (
        " minimum", " (minimum)", " at minimum", " and above", " and up", " or so", " (approx.)",
        " (approximate)", ", approximately", " (estimate)", ", estimated", " on average")],
    p(C, "Context window: typically 128K tokens"),
    p(C, "Context window: an average of 128K tokens"),
    p(C, "Context window: ±128K tokens"), p(C, "Context window: ca 128K tokens"),
    # a bound symbol or an arrow between two numbers
    p(C, "Context window: 32K -> 128K tokens"), p(OT, "Max output tokens: 4K ~ 8K"),
    p(OT, "Max output tokens: 8K + 8K"), p(C, "Context window: was 32K, now 128K"),
    # a share of another size
    p(C, "Context window: 50% of 256K tokens"), p(C, "Context window: half of 256K tokens"),
    # a qualified or another quantity under a size label
    p(C, "Recommended context window: 32K tokens"), p(C, "Effective context window: 32K tokens"),
    p(C, "Context window (default): 32K tokens"), p(C, "Context window: 32K tokens for free users"),
    p(OT, "max output tokens (default: 4096)"), p(OT, "Max output tokens: 1,024 by default"),
    p(OT, "Set max output tokens to 1,024"), p(OT, "max_output_tokens = 1024"),
    p(OT, "Average output tokens: 300"), p(OT, "This response used 300 output tokens"),
    p(OT, "Output tokens used: 100,000"),
    # rates the B8 line does not list
    p(OT, "Output tokens: 400 tokens a second"), p(OT, "Output tokens: 4,000 a day"),
    # a qualifier in the header cell over the value
    *[t(C, ["Model", head], ["Widget 7B", "32,000"]) for head in (
        "Recommended context window", "Default context window", "Planned context window",
        "Previous context window", "Old context window", "Min context window",
        "Context window (min)", "Context window (approx.)", "Context window (est.)",
        "Context window (beta)", "Context window (free tier)", "Context window in 2027",
        "Avg context window used")],
    t(OT, ["Model", "Average output tokens"], ["Widget 7B", "300"]),
    # wording beside the value with no digit (B12's qualifiers)
    *[t(C, ["Model", "Context window", "Max output tokens", "Notes"],
        ["Widget 7B", "128,000", "8,192", note])
      for note in ("Planned", "Deprecated", "Retired", "Estimate", "Approximate", "Minimum")],
    # yes_no@1: a sub-feature's denial is not the feature's
    p(T, "Parallel tool calls are not supported."), p(T, "Forced tool use is not supported."),
    p(T, "Streaming of tool calls is not supported."),
    p(T, "Tool calling in streaming mode is not supported."),
    t(T, ["Model", "Parallel tool calls"], ["Widget 7B", "No"]),
    t(T, ["Model", "Forced tool use"], ["Widget 7B", "No"]),
    t(T, ["Model", "Tool calls in streaming"], ["Widget 7B", "No"]),
    t(S, ["Model", "Tool calls in streaming"], ["Widget 7B", "No"]),
    t(S, ["Model", "Streaming only"], ["Widget 7B", "No"]),
    # "without X"
    p(T, "Widget 7B can answer without tool use."),
    p(T, "Widget 7B answers in text without function calling."),
    # a header cell that denies, or names another property
    *[t(S, ["Model", head], ["Widget 7B", "Yes"]) for head in (
        "No streaming", "Streaming not supported", "Streaming disabled", "Streaming deprecated",
        "Streaming latency", "Streaming cost", "Requires streaming")],
    # a note in brackets
    p(T, "Tool calling: Yes (deprecated)"), p(T, "Tool calling: Yes (removed in v2)"),
    p(T, "Tool calling: Yes (not for Widget 7B)"),
    t(S, ["Model", "Streaming"], ["Widget 7B", "Yes (deprecated)"]),
    # R3: a response or usage field is no request parameter
    p(E, "Thinking mode can be toggled in the console; the request_id is returned"),
    p(E, "Extended thinking produces a thinking_block in the response"),
    p(E, "Extended thinking output appears in response.thinking"),
    p(E, "Extended thinking is enabled; reasoning_tokens are billed as output"),
    p(E, "Thinking on by default (usage.reasoning_tokens)"),
    # R3: a fixed setting
    p(E, "Effort level: medium, cannot be changed"), p(E, "Effort level: high (fixed)"),
    p(E, "Thinking budget is fixed at 32K tokens"), p(E, "Effort level is set by the model"),
    p(T, "Tool calling: Yes, No"),
    # date@1: another event's date
    *[p(R, text) for text in (
        "Widget 7B, released last year, got an update on March 5, 2026",
        "We released tool use for Widget 7B on March 5, 2026",
        "Released a patch on March 5, 2026", "Widget 7B released an update on March 5, 2026",
        "Fine-tuning for Widget 7B released March 5, 2026",
        "Widget 7B weights released March 5, 2026",
        "The paper on Widget 7B was released March 5, 2026",
        "Pricing for Widget 7B is now available as of March 5, 2026",
        "Now available in Europe since March 5, 2026",
        "Widget 7B is generally available on Acme Cloud since March 5, 2026")],
    # D2: "SDK 2.1" is a name in no list, so step 4 refuses it
    p(R, "Released: SDK 2.1 on March 5, 2026", "no_proof"),
    # a bound or an estimate on the date
    *[p(R, f"Released {word} March 5, 2026") for word in ("before", "after", "by", "around",
                                                         "on or around")],
    *[p(R, f"Released March 5, 2026 ({note})") for note in ("estimated", "tentative", "TBC")],
    # the year of a heading that is a plan or a name: the day has no year
    (R, "<h2>2026 plans</h2><p>March 5: Widget 7B released</p>", "March 5: Widget 7B released",
     ("2026 plans",), "no_proof"),
    # D7 and D8: a word before "edition" in the heading above
    (R, "<h2>Widget 2026 edition</h2><p>Released March 5</p>", "Released March 5",
     ("Widget 2026 edition",), "cannot_tell"),
    # set@1: a value word that is the object of another word
    *[p(OM, text) for text in (
        "Generates captions for images", "Generates text from speech",
        "Generates text descriptions of images", "Generates alt text for images",
        "Returns labels for images", "Produces image embeddings", "Generates video thumbnails")],
    p(IN, "Input: text extracted from images"), p(IN, "Input: text prompts for image generation"),
    p(IN, "Input: image URLs"),
    # retired wording
    *[p(IN, f"Input: text, {tail}") for tail in (
        "images (deprecated)", "images (removed)", "images were removed", "images disabled",
        "image support dropped", "previously images", "formerly images")],
    # a header cell that denies or plans, and a plan in the value cell
    t(IN, ["Model", "Unsupported input"], ["Widget 7B", "Image"]),
    t(IN, ["Model", "Input not accepted"], ["Widget 7B", "Image"]),
    t(IN, ["Model", "Input (planned)"], ["Widget 7B", "Text, image"]),
    t(IN, ["Model", "Input (deprecated)"], ["Widget 7B", "Text, image"]),
    t(IN, ["Model", "Input", "Output"], ["Widget 7B", "Text; image (Pro)", "Text"]),
]


@pytest.mark.parametrize("facet, body, quote, support, reason", REFUSED)
def test_every_input_of_the_list_is_refused(facet, body, quote, support, reason) -> None:
    got = check(facet, body, quote, *support)
    assert (got.status, got.reason) == ("failed", reason), result(got)


def h(facet: str, tag: str, text: str, reason: str, after: str = ""):
    return (facet, f"<{tag}>{text}</{tag}>{after}", text, (), reason)


#: Inputs that B15 refuses, each with the reason it gives.
REFUSED_B15 = [
    # B15, 1: a sentence that opens with its verb states nothing; 3: a heading states no value
    *[case for facet, text in ((S, "Is streaming supported"), (T, "Are tool calls supported"),
                               (T, "Is function calling available"),
                               (STRUCTURED, "Is structured output supported"),
                               (BATCH, "Is the batch api available"))
      for case in (p(facet, text), h(facet, "h3", text, "no_proof", "<p>See below.</p>"))],
    # B15, 2 and 3: "support" alone is no yes word; a heading states no value
    h(S, "h2", "Streaming support", "no_proof", "<p>Widget 7B does not stream responses.</p>"),
    h(T, "h2", "Function calling support", "no_proof",
      "<p>Function calling is coming to Widget 7B later.</p>"),
    h(BATCH, "h2", "Batch API support", "no_proof", "<p>See below.</p>"),
    h(STRUCTURED, "h2", "Structured output support", "no_proof", "<p>See below.</p>"),
    # in prose "support" is no known word of the text any more: left over, not a value word
    p(S, "Streaming support"), p(T, "Function calling support"),
    # B15, 3 and 4: a heading that names a modality; the same words in prose
    h(IN, "h2", "Image input", "no_proof", "<p>Widget 7B does not accept images.</p>"),
    h(IN, "h2", "Audio input", "no_proof", "<p>See below.</p>"),
    h(OM, "h2", "Audio output", "no_proof", "<p>See below.</p>"),
    h(IN, "h2", "Vision input support", "no_proof", "<p>See below.</p>"),
    h(OM, "h2", "Image outputs", "no_proof", "<p>See below.</p>"),
    p(IN, "Image input"), p(OM, "Audio output"), p(IN, "Vision input support"),
    # B15, 5: a response field is no request parameter
    p(E, "Extended thinking: yes (reasoning_content)"),
    p(E, "Thinking mode: supported (reasoning_content)"),
    p(E, "Extended thinking is enabled: reasoning_content"),
    p(E, "Extended thinking is supported; reasoning.summary"),
    # B15, 6: "api" is known only in "to the api"
    p(R, "We released the API on March 5, 2026."), p(R, "The API was released on March 5, 2026."),
    p(R, "API release date: March 5, 2026"), p(R, "Now available: the API date is March 5, 2026"),
    # B15, 7: a bare number that may be a year
    p(C, "Context window 2026"), h(C, "h2", "Context window 2026", "no_proof", "<p>See below.</p>"),
    # B15, 8: the owner word
    p(C, "legacy/widget-7b context window: 32K tokens"),
    p(C, "preview/widget-7b: context window 32K tokens"),
    p(S, "deprecated/widget-7b streaming: yes"),
    p(C, "gizmo-3/widget-7b context window: 1M tokens"),
]


@pytest.mark.parametrize("facet, body, quote, support, reason", REFUSED_B15)
def test_b15_every_input_is_refused(facet, body, quote, support, reason) -> None:
    got = check(facet, body, quote, *support)
    assert (got.status, got.reason) == ("failed", reason), result(got)


#: B15, 7: a number from 1900 to 2100 is read after ":" or a cell edge, or as a whole cell.
#: A line with the model's id after its owner is in ``OWNED_PROVES`` (D18).
READ_B15 = [
    (C, "<p>Context window: 2048</p>", "Context window: 2048", 2048),
    (OT, "<p>Max output tokens: 2048 tokens</p>", "Max output tokens: 2048 tokens", 2048),
    (OT, table(None, ["Max output tokens", "2048"]), "Max output tokens | 2048", 2048),
    (OT, table(["Model", "Max output tokens"], ["Widget 7B", "2048"]), "Widget 7B | 2048", 2048),
]


@pytest.mark.parametrize("facet, body, quote, value", READ_B15)
def test_b15_what_is_read(facet, body, quote, value) -> None:
    support = ("Model | Max output tokens",) if "<th>" in body else ()
    assert result(check(facet, body, quote, *support)) == value


@pytest.mark.parametrize("text", ["Context window 2048", "Context window of 1999 tokens"])
def test_tokens_a_number_that_may_be_a_year_needs_a_colon(text) -> None:
    # "tokens" after the number makes it a size: "of 1999 tokens" is read
    expected = 1999 if text.endswith("tokens") else "cannot_tell"
    assert read(CONTEXT, text) == expected


#: Inputs that B18 refuses, each with the reason it gives.
REFUSED_B18 = [
    # B18, 1: a "," is a thousands comma only before three digits
    p(C, "Context window 2026,"), p(C, "Context window 2026, max output 4096"),
    p(C, "Context window 2026, max output tokens 8,192"), p(C, "The context window is 2026,"),
    p(OT, "Max output tokens 2026,"),
    (C, table(["Size", "Limit"], ["Context window 2026,", "Max output 4,096"]),
     "Context window 2026,", ("Size | Limit",), "cannot_tell"),
    # B18, 3: a verb before "it" or "this" is a question turned round
    p(S, "(Streaming) is it supported"), p(S, "Streaming is it supported"),
    p(S, "Streaming available, is it"), p(C, "Context window: is it 128K tokens"),
    p(C, "Context window is it 128K tokens"), p(R, "Released: is it March 5, 2026"),
    p(R, "Release date: was it March 5, 2026"),
    # B18, 4: an owner word that is no owner
    *[p(C, f"{owner}/widget-7b context window: 32K tokens")
      for owner in ("deprecated-models", "beta-models", "legacy.acme", "preview-acme", "staging",
                    "internal", "free", "turbo", "pro", "mini", "widget")],
]


@pytest.mark.parametrize("facet, body, quote, support, reason", REFUSED_B18)
def test_b18_every_input_is_refused(facet, body, quote, support,
                                                         reason) -> None:
    got = check(facet, body, quote, *support)
    assert (got.status, got.reason) == ("failed", reason), result(got)


#: What B18 reads. A line with the model's id after its owner is in ``OWNED_PROVES`` (D18).
READ_B18 = [
    # B18, 2: the token word in its hyphen form; known parts between the ":" and the number
    (C, "<p>A 2048-token context window</p>", "A 2048-token context window", (), 2048),
    (OT, table(["Model", "Max output tokens"], ["Widget 7B", "2048-token"]),
     "Widget 7B | 2048-token", ("Model | Max output tokens",), 2048),
    (OT, "<p>Max output tokens: up to 2048</p>", "Max output tokens: up to 2048", (), 2048),
    (OT, "<p>Max output tokens: max 2048</p>", "Max output tokens: max 2048", (), 2048),
    # B18, 1: a true thousands comma is still one
    (C, "<p>Context window 2,048</p>", "Context window 2,048", (), 2048),
]


@pytest.mark.parametrize("facet, body, quote, support, value", READ_B18)
def test_b18_what_is_read(facet, body, quote, support, value) -> None:
    assert result(check(facet, body, quote, *support)) == value


def test_no_list_of_owner_words_is_left() -> None:
    # D18: a caller lists the model's ids, and the check holds no list of owner words
    for name in ("NOT_OWNERS", "NOT_OWNER_PARTS", "_owner_known"):
        assert not hasattr(proof, name), name


LONG = "2026 " + "news " * 239


@pytest.mark.parametrize("heading", [LONG + "2027", LONG + "2025", LONG + "2026 plans"])
def test_a_heading_past_the_limit_gives_no_year(heading) -> None:
    # B16: refused whole, never cut at the limit
    assert len(heading) > 4 * proof.MAX_QUOTE_CHARS
    body = f"<h1>Changelog</h1><h2>{heading}</h2><p>March 5: Widget 7B released</p>"
    got = check(RELEASE, body, "March 5: Widget 7B released", heading, title="Changelog")
    assert result(got) == ("failed", "no_proof", "read")


def test_what_the_word_lists_hold() -> None:
    assert "support" not in proof.YES_WORDS and "support" in proof.HEADER_WORDS
    assert "api" not in proof.DATE_NEUTRAL
    assert set(proof.QUALIFIERS) >= {"dropped", "broken", "withdrawn", "suspended", "paused",
                                     "end of life", "eol"}
    assert proof.PARAMETER_PARTS == ("enable", "enabled", "disable", "thinking", "think",
                                     "reasoning", "effort", "budget", "tokens", "max", "type",
                                     "mode", "level", "extended", "config")


#: The rows and header cells the tests above prove a value in: (facet, header, row, the first
#: and last cell the quote covers, the value's column, the value).
TABLE_PROVES = [
    (CONTEXT, ["Size", "Limit"], ["Context window 128,000", "Max output 8,192"], 0, 0, 0, 128000),
    (OUTPUT, ["Size", "Limit"], ["Context window 128,000", "Max output 8,192"], 1, 1, 1, 8192),
    (OUTPUT, ["Size", "Limit"], ["Context window 128,000", "Max output 8,192"], 0, 1, 1, 8192),
    (CONTEXT, ["Model", "Context window", "Max output tokens"], ["Widget 7B", "128,000", "8,192"],
     0, 2, 1, 128000),
    (OUTPUT, ["Model", "Context window", "Max output tokens"], ["Widget 7B", "128,000", "8,192"],
     0, 2, 2, 8192),
    (OUTPUT, ["Model", "Max output tokens"], ["Widget 7B", "16K"], 0, 1, 1, 16000),
    (OUTPUT, ["Model", "Max output tokens"], ["Widget 7B", "2048"], 0, 1, 1, 2048),
    (CONTEXT, ["Spec", "Widget 7B", "Widget 7B Pro"], ["Context window", "128K", "256K"],
     0, 2, 1, 128000),
    (STREAMING, ["Model", "Streaming", "Batch API"], ["Widget 7B", "Yes", "No"], 0, 2, 1, True),
    (BATCH, ["Model", "Streaming", "Batch API"], ["Widget 7B", "Yes", "No"], 0, 2, 2, False),
    (TOOLS, ["Feature", "Status"], ["Function calling", "Not supported"], 0, 1, 1, False),
    (EFFORT, ["Parameter", "Widget 7B"], ["reasoning_effort", "✕"], 0, 1, 1, False),
    (TOOLS, None, ["Function calling", "No"], 0, 1, None, False),
    (STREAMING, ["Model", "Streaming"], ["Widget 7B", "Yes"], 0, 1, 1, True),
    (INPUT, ["Model", "Input", "Output"], ["Widget 7B", "Text, image", "Text"], 0, 2, 1,
     ["image", "text"]),
    (OUTPUTS, ["Model", "Input", "Output"], ["Widget 7B", "Text, image", "Text"], 0, 2, 2,
     ["text"]),
    (INPUT, ["Spec", "Value"], ["Input modalities", "Text, audio"], 0, 1, 1, ["audio", "text"]),
    # the rows that B15 and B18 read (C7)
    (OUTPUT, None, ["Max output tokens", "2048"], 0, 1, None, 2048),
    (OUTPUT, ["Model", "Max output tokens"], ["Widget 7B", "2048-token"], 0, 1, 1, 2048),
]
#: The headings a day takes its year from, as the tests above prove it.
HEADING_PROVES = [("2026 updates", "March 5: Widget 7B released", "2026-03-05"),
                  ("2026", "Sep 17: Released Widget 7B to the API", "2026-09-17")]


def florbed(text: str):
    """``text`` with the word "florb" put at the start, at the end and between any two words."""
    words = text.split()
    for i in range(len(words) + 1):
        yield " ".join(words[:i] + ["florb"] + words[i:])


def table_check(facet, header, cells, first, last):
    support = (" | ".join(header),) if header else ()
    return check(facet, table(header, cells), " | ".join(cells[first:last + 1]), *support,
                 title="docs.acme.example" if header and "Widget 7B" in header else TITLE)


def test_every_proved_row_and_heading_is_proved_here() -> None:
    for facet, header, cells, first, last, _, value in TABLE_PROVES:
        assert result(table_check(facet, header, cells, first, last)) == value, (facet, cells)
    for heading, quote, value in HEADING_PROVES:
        body = f"<h1>Changelog</h1><h2>{heading}</h2><p>{quote}</p>"
        assert result(check(RELEASE, body, quote, heading, title="Changelog")) == value


def _paragraph(body: str) -> str | None:
    """The text of a body that is one paragraph, else ``None``."""
    return body[3:-4] if body.startswith("<p>") and body.endswith("</p>") else None


#: Every text the tests above prove in prose, with the names it is proved under: the lists of
#: each rule, the paragraphs of ``READ_B15`` and ``READ_B18`` (C7), and the lines with
#: an id after its owner, under the names that list that id (D18).
PROSE_PROVES = ([(f, text, NAMES) for f, text, _ in TOKENS_PROVES + YES_NO_PROVES + SET_PROVES]
                + [(RELEASE, text, NAMES) for text, _ in DATE_PROVES]
                + [(f, _paragraph(body), NAMES) for f, body, *_ in READ_B15 + READ_B18
                   if _paragraph(body)]
                + [(f, text, NAMES + (listed,)) for f, text, listed, _ in OWNED_PROVES])


def test_the_insertion_lists_hold_what_b15_and_b18_read() -> None:
    prose = {(facet, text) for facet, text, _ in PROSE_PROVES}
    rows = {(facet, tuple(header or ()), tuple(cells)) for facet, header, cells, *_ in TABLE_PROVES}
    for facet, body, quote, *_ in READ_B15 + READ_B18:
        text = _paragraph(body)
        if text is not None:
            assert (facet, text) in prose, text
        else:
            header = ("Model", "Max output tokens") if "<th>" in body else ()
            assert (facet, header, tuple(quote.split(" | "))) in rows, quote
    assert len(PROSE_PROVES) == len({(f, t) for f, t, _ in PROSE_PROVES})


@pytest.mark.parametrize("facet, text, names", PROSE_PROVES)
def test_a_word_put_into_a_proved_text_refuses_it(facet, text, names) -> None:
    r, s = rule(facet), spec(facet)
    assert r.read(Line(text, "text"), text, None, s, ctx(facet, names=names))[0] == "value"
    assert check(facet, f"<p>{text}</p>", text, names=names).status == "proved"
    for florb in florbed(text):
        got = r.read(Line(florb, "text"), florb, None, s, ctx(facet, names=names))
        assert got[0] != "value", florb
        assert check(facet, f"<p>{florb}</p>", florb, names=names).status != "proved", florb


@pytest.mark.parametrize("case", TABLE_PROVES, ids=lambda c: f"{c[0]}-{'-'.join(c[2])}")
def test_a_word_put_into_a_proved_row_or_its_header_cell_refuses_it(case) -> None:
    facet, header, cells, first, last, column, _ = case
    for i in range(first, last + 1):
        if column is not None and i not in (0, column):
            # B10: the gate reads the row's first cell and the value's. A cell under another
            # fact's header is that fact's own, and the rules of group D read what else stands
            # beside a value.
            continue
        for florb in florbed(cells[i]):
            row_cells = [florb if j == i else c for j, c in enumerate(cells)]
            assert table_check(facet, header, row_cells, first, last).status != "proved", florb
    if column is not None:
        for florb in florbed(header[column]):
            head = [florb if j == column else c for j, c in enumerate(header)]
            assert table_check(facet, head, cells, first, last).status != "proved", florb
    # and as the check gives a rule the cell under a bound header, read directly
    if column is not None:
        r, s = rule(facet), spec(facet)
        line = row(*cells)
        for florb in florbed(cells[column]):
            assert r.read(line, florb, header[column], s, ctx(facet))[0] != "value", florb
        for florb in florbed(header[column]):
            assert r.read(line, cells[column], florb, s, ctx(facet))[0] != "value", florb


@pytest.mark.parametrize("heading, quote, value", HEADING_PROVES)
def test_a_word_put_into_a_proved_heading_or_quote_refuses_it(heading, quote, value) -> None:
    for head, text in [(h, quote) for h in florbed(heading)] + \
            [(heading, q) for q in florbed(quote)]:
        body = f"<h1>Changelog</h1><h2>{head}</h2><p>{text}</p>"
        assert check(RELEASE, body, text, head, title="Changelog").status != "proved", (head, text)


def test_read_row_proves_with_a_bound_header_cell() -> None:
    # read directly, as the check gives it: the value cell and the header cell over it
    assert read(STREAMING, "Yes", "Streaming", row("Widget 7B", "Yes")) is True
    for florb in florbed("Yes"):
        assert read(STREAMING, florb, "Streaming", row("Widget 7B", florb)) != True  # noqa: E712
    for florb in florbed("Streaming"):
        assert read(STREAMING, "Yes", florb, row("Widget 7B", "Yes")) != True  # noqa: E712


def test_every_rule_refuses_a_qualifier_beside_the_value() -> None:
    assert set(proof.QUALIFIERS) >= {"planned", "deprecated", "estimate", "default", "tbc"}
    for facet in (CONTEXT, TOOLS, RELEASE, INPUT):
        r, s = rule(facet), spec(facet)
        assert r.refuses is not None
        for word in ("Planned", "Coming soon", "Deprecated", "No longer", "Estimated", "Avg",
                     "Default", "Recommended", "TBD", "at least"):
            assert r.refuses(word, s) is True, (facet, word)
        for word in ("Notes", "", "Widget 7B", "No", "Not available", "Yes"):
            assert r.refuses(word, s) is False, (facet, word)


def test_the_check_sets_the_heading_a_rule_reads() -> None:
    # a caller's ``heading`` is ignored: the check gives the bound heading's text, or None
    body = "<p>Widget 7B released June 5</p>"
    page = page_lines(f"<html><head><title>{TITLE}</title></head><body>{body}</body></html>"
                      .encode())
    given = Context(facet=RELEASE, names=("Widget 7B",), others=(), lab_source=True, related={},
                    today=date(2026, 12, 9), keeps_copies=True, heading="2026")
    got = check_answer(Answer("Widget 7B released June 5", (), None), page, given)
    assert result(got) == ("failed", "no_proof", "read")


def test_the_io_directions_are_named() -> None:
    assert proof.IO_WORDS == proof.INPUT_WORDS + proof.OUTPUT_WORDS
    assert proof._IO_DIRECTIONS == (frozenset(proof.INPUT_WORDS), frozenset(proof.OUTPUT_WORDS))


# ── B5: never raise ─────────────────────────────────────────────────────────────────────

ODD = ["", " ", "x" * 10000, "Context window: " + "1" * 10000, "!?.,;:|" * 400,
       "| | |", "Context window: " + "1," * 3000 + " tokens", "Released " + "March 5, " * 2000,
       "Accepts " + "text " * 3000, "Streaming: " + "not " * 3000, " –—",
       "(((((((((([[[[[", "✕×✗✘" * 100, "١٢٣ tokens context window",
       "Context window: 128K tokens " + "1" * 5000]
LINES = [Line("", "row"), Line("", "text"), Line("", "heading", level=2),
         Line("a | b", "row", table=0, cells=("a", "b")), Line("", "header", table=0, cells=())]


@pytest.mark.parametrize("facet", [CONTEXT, OUTPUT, TOOLS, STRUCTURED, STREAMING, BATCH, EFFORT,
                                   RELEASE, INPUT, OUTPUTS])
def test_no_rule_raises_on_odd_text(facet) -> None:
    r, s = rule(facet), spec(facet)
    for text in ODD:
        for header_cell in (None, "", text):
            assert isinstance(r.about(text, header_cell, s), bool)
            for line in LINES + [Line(text, "text"), row(text, text)]:
                got = r.read(line, text, header_cell, s, ctx(facet))
                assert got[0] in ("value", "cannot_tell", "no_proof"), (text[:40], got)
                assert got[0] == "value" or got[1] is None
        if r.refuses is not None:
            assert isinstance(r.refuses(text, s), bool)


def test_the_check_never_raises_on_odd_pages() -> None:
    for facet in (CONTEXT, TOOLS, RELEASE, INPUT):
        for text in ODD[1:]:
            body = f"<h2>2026</h2><p>{text}</p>" + table(["Model", "Value"], ["Widget 7B", text])
            for quote in (text.strip()[:300], f"Widget 7B | {text}"[:300]):
                if quote:
                    got = check(facet, body, quote, "2026")
                    assert got.status in ("proved", "failed")


# ── "none" where it may be a level of the control (G5) ──────────────────────────────────


@pytest.mark.parametrize("text", [
    "Reasoning effort: none", "Reasoning effort: None", "reasoning_effort: none",
    "Effort level: none", "Thinking budget: none", "Reasoning effort: none or low",
])
def test_g5_none_is_no_denial_of_an_effort_control(text) -> None:
    assert read(EFFORT, text) == "cannot_tell"
    assert result(check(EFFORT, f"<p>{text}</p>", text)) == ("failed", "cannot_tell", "read")


def test_g5_none_in_a_cell_of_an_effort_control() -> None:
    cells = row("Reasoning effort", "none")
    assert read(EFFORT, "none", "Value", cells) == "cannot_tell"
    assert read(EFFORT, cells.text, None, cells) == "cannot_tell"
    spec_rows = table(["Spec", "Value"], ["Reasoning effort", "none"])
    for quote in ("Reasoning effort | none", "none"):
        got = check(EFFORT, spec_rows, quote, "Spec | Value")
        assert got.status == "failed" and got.value is None, quote
    assert result(check(EFFORT, spec_rows, "Reasoning effort | none", "Spec | Value")) \
        == ("failed", "cannot_tell", "read")
    models = table(["Model", "Reasoning effort"], ["Widget 7B", "none"])
    assert result(check(EFFORT, models, "Widget 7B | none", "Model | Reasoning effort")) \
        == ("failed", "cannot_tell", "read")
    bare = table(None, ["Reasoning effort", "none"])
    assert result(check(EFFORT, bare, "Reasoning effort | none")) \
        == ("failed", "cannot_tell", "read")


def test_g5_a_denial_in_other_words_and_none_for_another_feature_prove() -> None:
    for text in ("Reasoning effort: not supported", "Reasoning effort: No",
                 "Reasoning effort: unsupported", "Reasoning effort is not supported"):
        assert read(EFFORT, text) is False, text
        assert result(check(EFFORT, f"<p>{text}</p>", text)) is False, text
    for facet, text in ((STREAMING, "Streaming: none"), (TOOLS, "Tool calling: None"),
                        (BATCH, "Batch API: none")):
        assert read(facet, text) is False, text
        assert result(check(facet, f"<p>{text}</p>", text)) is False, text
    models = table(["Model", "Reasoning effort"], ["Widget 7B", "Not supported"])
    assert result(check(EFFORT, models, "Widget 7B | Not supported",
                        "Model | Reasoning effort")) is False
    # the levels of the control still state it
    assert read(EFFORT, "Reasoning effort: low, medium or high") is True


# ── a question turned round about the model by name (B18, 3) ────────────────────────────


@pytest.mark.parametrize("facet, text", [
    (STREAMING, "Streaming is Widget 7B supported"),
    (STREAMING, "Streaming is the model supported"),
    (STREAMING, "Streaming: is Widget 7B supported"),
    (STREAMING, "Streaming is widget-7b supported"),
    (STREAMING, "Streaming is the Widget 7B supported"),
    (STREAMING, "Streaming is the Widget 7B model supported"),
    (STREAMING, "Streaming are the Widget 7B not supported"),
    (TOOLS, "Function calling is Widget 7B available"),
    (TOOLS, "Tool calling has the model enabled"),
    (CONTEXT, "Context window: is Widget 7B 128K tokens"),
    (CONTEXT, "Context window of 128,000 tokens has the model now"),
    (RELEASE, "Released was Widget 7B on March 5, 2026"),
    (RELEASE, "Release date: was the model March 5, 2026"),
    (INPUT, "Input: is the model text and image"),
])
def test_a_verb_before_the_models_name_and_then_more_is_a_question_turned_round(facet,
                                                                               text) -> None:
    assert read(facet, text) == "cannot_tell"
    got = check(facet, f"<p>{text}</p>", text)
    assert (got.status, got.reason, got.value) == ("failed", "cannot_tell", None)


@pytest.mark.parametrize("facet, text, value", [
    # the name after the verb ends the sentence, or a mark follows it: a statement
    (STREAMING, "Streaming is supported. The model is Widget 7B.", True),
    (STREAMING, "Streaming is supported: the model is Widget 7B", True),
    (STREAMING, "The model is Widget 7B, streaming is supported", True),
    (STREAMING, "Widget 7B: streaming is supported", True),
    (STREAMING, "Streaming is supported. This is the Widget 7B.", True),
    (STREAMING, "Widget 7B supports streaming.", True),
    (CONTEXT, "The model is Widget 7B: context window 128K tokens", 128000),
    (CONTEXT, "Context window of 128,000 tokens has Widget 7B", 128000),
    (CONTEXT, "Widget 7B has a context window of 128,000 tokens.", 128000),
    (CONTEXT, "The model has a context window of 128,000 tokens.", 128000),
    (CONTEXT, "The context window of the model is 128,000 tokens", 128000),
    (RELEASE, "Released on March 5, 2026 was Widget 7B", "2026-03-05"),
    (RELEASE, "Widget 7B was released on March 5, 2026", "2026-03-05"),
    (RELEASE, "The model was released on March 5, 2026", "2026-03-05"),
])
def test_a_statement_that_names_the_model_is_no_question(facet, text, value) -> None:
    assert result(check(facet, f"<p>{text}</p>", text)) == value


# ── three bounds, each held on both sides ───────────────────────────────────────────────


def test_tokens_a_label_of_another_size_beside_this_facts_label() -> None:
    # B1: a clause or a header cell that holds another size's label too gives no size
    for text in ("Token limit: 8,192 of the context window",
                 "Context window and token limit: 128,000",
                 "Context window: 128,000 token limit"):
        assert read(CONTEXT, text) == "no_proof", text
        assert result(check(CONTEXT, f"<p>{text}</p>", text)) == ("failed", "no_proof", "read")
    both = ["Model", "Context window and token limit"]
    got = check(CONTEXT, table(both, ["Widget 7B", "128,000"]), "Widget 7B | 128,000",
                " | ".join(both))
    assert result(got) == ("failed", "cannot_tell", "read")
    # this fact's label alone is read
    assert read(CONTEXT, "Context window: 128,000") == 128000
    one = ["Model", "Context window"]
    got = check(CONTEXT, table(one, ["Widget 7B", "128,000"]), "Widget 7B | 128,000",
                " | ".join(one))
    assert result(got) == 128000


def test_tokens_the_years_a_bare_number_may_be_run_from_1900_to_2100() -> None:
    # B15, 7: with no ":" and no token word, a number in the range may be a year
    for year in (1900, 1901, 2099, 2100):
        text = f"Context window {year}"
        assert read(CONTEXT, text) == "cannot_tell", text
        assert result(check(CONTEXT, f"<p>{text}</p>", text)) \
            == ("failed", "cannot_tell", "read"), text
    # the numbers on either side of the range are sizes
    for size in (1899, 2101):
        text = f"Context window {size}"
        assert read(CONTEXT, text) == size, text
        assert result(check(CONTEXT, f"<p>{text}</p>", text)) == size, text


def test_tokens_the_years_set_aside_after_a_date_word_run_from_1900_to_2100() -> None:
    # B1: "in 1900" is a year and no second size; "in 1899" is a number beside the size
    def reading(text: str) -> tuple:
        return proof._tokens_reading(Line(text, "text"), text, None, spec(CONTEXT), ctx(CONTEXT))

    for year in (1900, 2100):
        assert reading(f"Context window in {year}: 128,000 tokens") == ("value", 128000), year
    for number in (1899, 2101):
        assert reading(f"Context window in {number}: 128,000 tokens") == ("cannot_tell", None), \
            number
    # the gate refuses each of them: a text with a year in it is not known whole (B10)
    for number in (1899, 1900, 2100, 2101):
        text = f"Context window in {number}: 128,000 tokens"
        assert read(CONTEXT, text) == "cannot_tell", text


def test_a_contrast_word_counts_within_three_words_before_the_name() -> None:
    # A11, under a title that names no model
    def under(heading: str) -> Checked:
        line = "Context window: 128,000 tokens"
        return check(CONTEXT, f"<h2>{heading}</h2><p>{line}</p>", line,
                     title="Models - docs.acme.example")

    # the first, second and third word before the name
    for heading in ("Unlike Widget 7B", "Cheaper than the Widget 7B",
                    "Faster than our new Widget 7B", "Cheaper than ever, the Widget 7B",
                    "Compared to our new Widget 7B"):
        assert result(under(heading)) == ("failed", "cannot_tell", "about_model"), heading
    # the fourth: the words between say that the heading is this model's own
    for heading in ("Cheaper than ever: meet the Widget 7B",
                    "Unlike anything so far: the Widget 7B"):
        assert result(under(heading)) == 128000, heading


# ── MODEL-708: set@1 arrow notation rule-level tests ─────────────────────────────────────


@pytest.mark.parametrize("facet, text, expected", [
    (INPUT, "Modalities: Text, image → Text", ["image", "text"]),
    (OUTPUTS, "Modalities: Text, image → Text", ["text"]),
    (INPUT, "Modalities: Text, image, PDF → Text", ["document", "image", "text"]),
    (OUTPUTS, "Modalities: Text, image, PDF → Text", ["text"]),
    (INPUT, "Input → Output: Text → Embeddings", ["text"]),
    (OUTPUTS, "Input → Output: Text → Embeddings", ["embedding"]),
    (INPUT, "Input / Output: Text, audio -> Text, audio", ["audio", "text"]),
    (OUTPUTS, "Input / Output: Text, audio -> Text, audio", ["audio", "text"]),
    (INPUT, "Modalities (Input → Output): Text, image → Audio", ["image", "text"]),
    (OUTPUTS, "Modalities (Input → Output): Text, image → Audio", ["audio"]),
    (INPUT, "Widget 7B modalities: Text, image -> Text", ["image", "text"]),
    (OUTPUTS, "Widget 7B modalities: Text, image -> Text", ["text"]),
    # Adversarial negatives: reversed labels, wrong arrows, single-direction labels, qualifiers
    (INPUT, "Output → Input: Text, image → Text", "cannot_tell"),
    (OUTPUTS, "Output → Input: Text, image → Text", "cannot_tell"),
    (INPUT, "Output / Input: Text, image → Text", "cannot_tell"),
    (OUTPUTS, "Output / Input: Text, image → Text", "cannot_tell"),
    (INPUT, "Input: Text → Image", "cannot_tell"),
    (OUTPUTS, "Output: Text → Image", "cannot_tell"),
    (INPUT, "Modalities: Text, image ← Text", "no_proof"),
    (OUTPUTS, "Modalities: Text, image <- Text", "no_proof"),
    (INPUT, "Modalities: Text, image <-> Text", "no_proof"),
    (INPUT, "Modalities: Text → Image → Audio", "cannot_tell"),
    (INPUT, "Modalities: Text → ", "cannot_tell"),
    (OUTPUTS, "Modalities: → Text", "cannot_tell"),
    (INPUT, "Modalities: Text, image (beta) → Text", "cannot_tell"),
    (OUTPUTS, "Modalities: Text, image (beta) → Text", "cannot_tell"),
    (INPUT, "Modalities: Text, image → Text (coming soon)", "cannot_tell"),
    (OUTPUTS, "Modalities: Text, image → Text (coming soon)", "cannot_tell"),
    (INPUT, "Modalities: Text, not image → Text", "cannot_tell"),
    (OUTPUTS, "Modalities: Text, not image → Text", "cannot_tell"),
    (INPUT, "Modalities: Text, image", "no_proof"),
    (OUTPUTS, "Modalities: Text, image", "no_proof"),
    (INPUT, "Pipeline: Text → Image", "cannot_tell"),
    (OUTPUTS, "Pipeline: Text → Image", "cannot_tell"),
])
def test_set_arrow_notation_reading(facet: str, text: str, expected: object) -> None:
    assert read(facet, text) == expected
