"""MODEL-646: the facet registry learns conventions, relations and proof blocks.

A ``proof`` block on a facet says how a cited reader proves its value; a convention
is a ruled sentence a proof block may name; a relation ties two token facts. Every
registry here is a copy of ``registry/`` in ``tmp_path`` with invented text.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import re
import shutil
import threading
from datetime import date
from pathlib import Path

import pytest
import yaml

from decision import registry as reg
from decision.registry import RegistryError

ROOT = Path(__file__).resolve().parent.parent

CONTEXT = "model.context_window"      # number, unit tokens, definition_version 3, epochs 2 & 3
OUTPUT = "model.max_output_tokens"    # number, unit tokens, definition_version 2, epoch 2
TOOLS = "feature.tool_calling"        # boolean
RELEASE = "model.release_date"        # date
INPUTS = "model.input_modalities"     # set

INPUT_VALUES = ("text", "image", "audio", "video", "document", "structured")


@pytest.fixture(autouse=True)
def public_fixture_diagnostics(monkeypatch):
    monkeypatch.setattr("schema.private_data", lambda path=None: False)


def _convention(id_, rule, **over):
    entry = {"id": id_, "rule": rule,
             "ruling": {"by": "jamie", "on": "2026-12-09", "ref": f"MODEL-0 {id_}"},
             "sentence": f"An invented sentence for the rule {id_}."}
    entry.update(over)
    return entry


CONVENTIONS = [
    _convention("R1", "decimal_abbreviation@1"),
    _convention("R2", "no_needs_denial@1"),
    _convention("R3", "thinking_switch@1"),
    _convention("R4", "lab_release_date@1"),
]

#: A valid proof block for each rule, on the facet it is written for. Every one is pending.
PROOFS = {
    CONTEXT: {"opens": 3, "rule": "tokens@1", "conventions": ["R1"],
              "labels": ["context window", "context length"],
              "minimum": 1024, "maximum": 100_000_000},
    OUTPUT: {"opens": 2, "rule": "tokens@1", "conventions": ["R1"],
             "labels": ["max output tokens"], "minimum": 256, "maximum": 10_000_000},
    TOOLS: {"opens": 2, "rule": "yes_no@1", "conventions": ["R2"],
            "labels": ["tool calling", "function calling"]},
    RELEASE: {"opens": 2, "rule": "date@1", "conventions": ["R4"],
              "labels": ["released"], "not_before": "2018-01-01"},
    INPUTS: {"opens": 2, "rule": "set@1", "conventions": [],
             "labels": ["input"], "io": ["input", "accepts"],
             "values": {value: [value] for value in INPUT_VALUES},
             "kind_labels": ["multimodal model"]},
}

RELATIONS = [{"left": OUTPUT, "op": "<=", "right": CONTEXT}]


def _facet(**over):
    base = {
        "id": "model.example", "subject": "model",
        "value_type": {"kind": "number"}, "unit": "tokens", "better": "higher",
        "definition": "The example token count for the model, as documented by its lab, in tokens.",
        "tier": "best_effort", "risk": "capability",
        "permitted_source_kinds": ["lab_documentation"],
        "proof": {**PROOFS[OUTPUT]},
    }
    base.update(over)
    return base


def _entry(data, facet_id):
    return next(e for e in data["facets"] if e["id"] == facet_id)


def _write(tmp_path, *edits, conventions=CONVENTIONS, relations=RELATIONS, proofs=PROOFS) -> Path:
    root = tmp_path / "registry"
    shutil.copytree(ROOT / "registry", root)
    path = root / "facets.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["conventions"] = copy.deepcopy(list(conventions))
    data["relations"] = copy.deepcopy(list(relations))
    # The shipped blocks name the shipped conventions; a fixture carries only its own.
    for entry in data["facets"]:
        entry.pop("proof", None)
    for facet_id, proof in proofs.items():
        _entry(data, facet_id)["proof"] = copy.deepcopy(proof)
    for edit in edits:
        edit(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return root


def _load(root: Path) -> reg.Registry:
    return reg.load(root, repo_root=ROOT)


# ── edits for the refusal table ────────────────────────────────────────────


def _proof(facet_id, **over):
    def edit(data):
        _entry(data, facet_id)["proof"].update(over)
    return edit


def _proof_without(facet_id, key):
    def edit(data):
        del _entry(data, facet_id)["proof"][key]
    return edit


def _facet_set(facet_id, **over):
    def edit(data):
        _entry(data, facet_id).update(over)
    return edit


def _add_facet(**over):
    return lambda data: data["facets"].append(_facet(**over))


def _add_open_set_facet():
    def edit(data):
        facet = _facet(id="model.example_languages",
                       value_type={"kind": "set", "unordered": True, "values_from": "bcp_47"},
                       proof={**PROOFS[INPUTS], "values": {"en": ["english"]}})
        del facet["unit"], facet["better"]
        data["facets"].append(facet)
    return edit


#: What the loader says of a key YAML read as a boolean in a ruling.
BOOLEAN_KEY = 'YAML reads a bare on: as a boolean; write it "on":'


def _conv(index, **over):
    def edit(data):
        data["conventions"][index].update(over)
    return edit


def _ruling(index, **over):
    def edit(data):
        data["conventions"][index]["ruling"].update(over)
    return edit


def _relation(**over):
    def edit(data):
        data["relations"][0].update(over)
    return edit


def _values(**over):
    def edit(data):
        values = _entry(data, INPUTS)["proof"]["values"]
        for value, words in over.items():
            if words is None:
                del values[value]
            else:
                values[value] = words
    return edit


# ── the schema version ─────────────────────────────────────────────────────


def test_facets_schema_is_5_and_4_is_refused(tmp_path):
    assert reg.REGISTRY_SCHEMA_VERSIONS["facets"] == 5
    shipped = yaml.safe_load((ROOT / "registry" / "facets.yaml").read_text(encoding="utf-8"))
    assert shipped["schema_version"] == 5
    root = _write(tmp_path, lambda d: d.update(schema_version=4))
    with pytest.raises(RegistryError, match=r"facets\.yaml: schema_version must be 5"):
        _load(root)


# ── the shipped registry ───────────────────────────────────────────────────

TEN = ("model.context_window", "model.max_output_tokens", "feature.tool_calling",
       "feature.structured_output", "feature.streaming", "feature.batch",
       "feature.effort_controls", "model.release_date", "model.input_modalities",
       "model.output_modalities")

#: The owner's rulings of 2026-12-09, word for word (MODEL-646).
SHIPPED_CONVENTIONS = {
    "R1": ("decimal_abbreviation@1",
           "An abbreviated size is decimal, so 32K means 32,000 tokens and 1M means 1,000,000 tokens."),
    "R2": ("no_needs_denial@1",
           'A "no" needs the page to say the model lacks the feature; a page that does not mention'
           " the feature states nothing."),
    "R3": ("thinking_switch@1",
           "A request parameter that turns thinking or reasoning on and off is an effort control."),
    "R4": ("lab_release_date@1",
           "The release date is the date the lab itself gives for the model's release, never a cloud"
           " provider's or reseller's date."),
}

KIND_LABELS = ("embedding model", "embeddings model", "reranker", "reranking model", "rerank model",
               "vision model", "multimodal model", "speech model", "image model", "chat model",
               "text model")

#: Every shipped block, whole. Token-count, yes/no and date blocks are open; two remain pending.
SHIPPED_PROOFS = {
    "model.context_window": reg.ProofSpec(
        opens=3, rule="tokens@1", conventions=("R1",),
        labels=("context window", "context length", "context size", "token context",
                "input token limit", "max input tokens", "maximum input tokens", "input context"),
        minimum=1_000, maximum=100_000_000),
    "model.max_output_tokens": reg.ProofSpec(
        opens=2, rule="tokens@1", conventions=("R1",),
        labels=("max output tokens", "maximum output tokens", "output token limit", "max output",
                "maximum output", "output tokens", "max completion tokens"),
        minimum=100, maximum=10_000_000),
    "feature.tool_calling": reg.ProofSpec(
        opens=2, rule="yes_no@1", conventions=("R2",),
        labels=("tool calling", "tool use", "tool calls", "function calling", "function calls")),
    "feature.structured_output": reg.ProofSpec(
        opens=2, rule="yes_no@1", conventions=("R2",),
        labels=("structured output", "structured outputs", "json schema", "response schema")),
    "feature.streaming": reg.ProofSpec(
        opens=2, rule="yes_no@1", conventions=("R2",),
        labels=("streaming", "stream", "server sent events")),
    "feature.batch": reg.ProofSpec(
        opens=2, rule="yes_no@1", conventions=("R2",),
        labels=("batch api", "batch processing", "batch mode", "batch requests", "batches api")),
    "feature.effort_controls": reg.ProofSpec(
        opens=2, rule="yes_no@1", conventions=("R2", "R3"),
        labels=("reasoning effort", "thinking budget", "budget tokens", "effort level",
                "effort parameter", "thinking level", "reasoning level")),
    "model.release_date": reg.ProofSpec(
        opens=2, rule="date@1", conventions=("R4",),
        labels=("released", "release date", "launched", "now available", "generally available",
                "available today"),
        not_before=date(2015, 1, 1)),
    "model.input_modalities": reg.ProofSpec(
        opens=2, rule="set@1", conventions=(),
        labels=("input", "inputs", "accepts", "accept"),
        values=(("text", ("text",)), ("image", ("image", "images", "vision")),
                ("audio", ("audio", "speech")), ("video", ("video",)),
                ("document", ("pdf", "pdfs", "document", "documents")),
                ("structured", ("structured data", "tabular data"))),
        io=("input", "inputs", "accepts", "accept"), kind_labels=KIND_LABELS),
    "model.output_modalities": reg.ProofSpec(
        opens=2, rule="set@1", conventions=(),
        labels=("output", "outputs", "generates", "returns", "produces"),
        values=(("text", ("text",)), ("image", ("image", "images")),
                ("audio", ("audio", "speech")), ("video", ("video",)),
                ("embedding", ("embedding", "embeddings", "vector", "vectors")),
                ("score", ("score", "scores", "relevance score")),
                ("label", ("label", "labels", "class label")),
                ("action", ("action", "actions", "computer use"))),
        io=("output", "outputs", "generates", "returns", "produces"), kind_labels=KIND_LABELS),
}


TOKEN_FACETS = (CONTEXT, OUTPUT)
YES_NO_FACETS = (
    "feature.tool_calling",
    "feature.structured_output",
    "feature.streaming",
    "feature.batch",
    "feature.effort_controls",
)
DATE_FACETS = (RELEASE,)
OPEN_FACETS = (*TOKEN_FACETS, *YES_NO_FACETS, *DATE_FACETS)
PENDING_FACETS = tuple(f for f in TEN if f not in OPEN_FACETS)
TOKEN_OPEN_DAY = date(2026, 12, 18)
YES_NO_OPEN_DAY = date(2026, 12, 19)
DATE_OPEN_DAY = date(2026, 12, 20)


def test_exactly_the_ten_facts_carry_a_proof_and_only_token_counts_yes_no_and_dates_are_open():
    """The gate that pins which proof blocks are open (MODEL-646 phase 7: counts, yes/no, dates).

    The loader alone does not keep the remaining two blocks pending: a definition change that
    opens an epoch on either of the two opens its block too, though the block was not touched.
    """
    loaded = reg.load()
    assert {f.id for f in loaded.facets() if f.proof} == set(TEN)
    assert {f for f in TEN if loaded.proof_open(f)} == set(OPEN_FACETS)
    assert set(PENDING_FACETS) == {"model.input_modalities", "model.output_modalities"}
    for facet_id in OPEN_FACETS:
        facet = loaded.facet(facet_id)
        assert facet.proof.opens == facet.definition_version, facet_id
    for facet_id in PENDING_FACETS:
        facet = loaded.facet(facet_id)
        assert facet.proof.opens == facet.definition_version + 1, facet_id


def test_the_ten_proof_blocks_are_as_ruled():
    loaded = reg.load()
    assert {f: loaded.facet(f).proof for f in TEN} == SHIPPED_PROOFS


def test_a_set_proof_repeats_its_io_words_as_its_labels():
    loaded = reg.load()
    for facet_id in ("model.input_modalities", "model.output_modalities"):
        proof = loaded.facet(facet_id).proof
        assert proof.labels == proof.io, facet_id
        assert [value for value, _ in proof.values] == list(loaded.facet(facet_id).value_type.values)


def test_r1_to_r4_are_the_owners_rulings_verbatim():
    assert dict(reg.load().conventions()) == {
        id_: reg.Convention(id=id_, sentence=sentence, rule=rule, ruled_by="jamie",
                            ruled_on=date(2026, 12, 9), ref=f"MODEL-646 {id_}")
        for id_, (rule, sentence) in SHIPPED_CONVENTIONS.items()}
    assert list(reg.load().conventions()) == ["R1", "R2", "R3", "R4"]


def test_the_one_relation_is_output_within_context():
    assert reg.load().relations() == (
        reg.Relation("model.max_output_tokens", "<=", "model.context_window"),)


def test_every_registered_rule_is_a_code_rule_and_back():
    loaded = reg.load()
    used = {f.proof.rule for f in loaded.facets() if f.proof} \
        | {c.rule for c in loaded.conventions().values()}
    assert used == set(reg.PROOF_TYPE_RULES) | set(reg.PROOF_CONVENTION_RULES)


#: ``sha256(facet_definition(f))`` for each of the ten, computed on main (3136a5f8) and on
#: eb7335f5 before the proof blocks were written: the text a reader is shown does not move.
READER_DEFINITION_SHA256 = {
    "model.context_window": "d8398406fec984739e8c0a9d71f703dabbce5937829ba3d78aec1cfbd1f3aa9e",
    "model.max_output_tokens": "533f0c19a2c9a6c2a1b7002fc84fd0ab6d7d39b75a4e55636d5eed7a31432055",
    "feature.tool_calling": "0d4b5f7b27f99cfe68496e8a27c5e898ecc8e5ed49d2e2aa5588fd1c829cdd34",
    "feature.structured_output": "4aa393198c1a5d1dd72c3e39025eff3deb101e6f412cfea0f42a502d07c6c296",
    "feature.streaming": "862b53654f08cb91d040b384576fc95ce9be612f4d6066fb0b1345f4522ab699",
    "feature.batch": "6eda2d46235e4883a24e49c6a7437a25de8c452abea27f95d476d9626c04470d",
    "feature.effort_controls": "9b8703d8708908b59cef66e36ef3f015567d177bb52d3b63dba0b06b0d953d6a",
    "model.release_date": "08d29a7f9ab9c8fbcc0599c73d0a0b7dd85f630bf3511ab50825dc287a925d41",
    "model.input_modalities": "e20ac5b4cbde744477cb46a599617a2dbe7eac96991f4396c22b618e18982aa2",
    "model.output_modalities": "230232fdb35199416287b5d032f1d95c57f5cf104ef8ae58d96a1514e523796d",
}


def test_nothing_a_reader_sees_changes():
    from decision.cited_reader import facet_definition
    assert {f: hashlib.sha256(facet_definition(f).encode("utf-8")).hexdigest() for f in TEN} \
        == READER_DEFINITION_SHA256


def test_only_token_count_yes_no_and_date_epochs_are_scheduled():
    """With the test above, the gate that pins every definition version and epoch of the ten.

    Phase 7 opened the two token-count epochs on 2026-12-18, the five yes/no feature epochs on
    2026-12-19, and opens the date epoch on 2026-12-20; the other two stay at version 1 with no
    epoch entries.
    """
    from decision.cited_reader import epoch_root
    loaded = reg.load()
    before_open = date(2026, 12, 17)
    assert {f: epoch_root(f, before_open) for f in TEN} == {
        f: ("def2" if f == CONTEXT else "initial") for f in TEN}
    assert {f: epoch_root(f, TOKEN_OPEN_DAY) for f in TEN} == {
        f: ("def3" if f == CONTEXT else "def2" if f == OUTPUT else "initial") for f in TEN}
    assert {f: epoch_root(f, YES_NO_OPEN_DAY) for f in TEN} == {
        f: (
            "def3" if f == CONTEXT
            else "def2" if (f == OUTPUT or f in YES_NO_FACETS)
            else "initial"
        )
        for f in TEN}
    assert {f: epoch_root(f, DATE_OPEN_DAY) for f in TEN} == {
        f: (
            "def3" if f == CONTEXT
            else "def2" if (f == OUTPUT or f in YES_NO_FACETS or f in DATE_FACETS)
            else "initial"
        )
        for f in TEN}
    assert {f: (loaded.facet(f).definition_version, loaded.facet(f).epoch_versions) for f in TEN} == {
        f: (
            (3, ((2, date(2026, 11, 27)), (3, TOKEN_OPEN_DAY))) if f == CONTEXT
            else (2, ((2, TOKEN_OPEN_DAY),)) if f == OUTPUT
            else (2, ((2, YES_NO_OPEN_DAY),)) if f in YES_NO_FACETS
            else (2, ((2, DATE_OPEN_DAY),)) if f in DATE_FACETS
            else (1, ())
        )
        for f in TEN}


# ── open and pending ───────────────────────────────────────────────────────


def test_a_pending_proof_is_not_open_and_an_opened_one_is(tmp_path):
    pending = _load(_write(
        tmp_path / "pending",
        _facet_set(CONTEXT, definition_version=2,
                   epoch_versions=[{"version": 2, "since": "2026-11-27"}]),
        _facet_set(OUTPUT, definition_version=1, epoch_versions=[]),
        _facet_set(TOOLS, definition_version=1, epoch_versions=[]),
        _facet_set(RELEASE, definition_version=1, epoch_versions=[]),
    ))
    assert pending.facet(CONTEXT).definition_version == 2
    assert pending.facet(CONTEXT).proof.opens == 3
    assert pending.proof_open(CONTEXT) is False
    assert pending.proof_open(OUTPUT) is False
    assert pending.proof_open(TOOLS) is False
    assert pending.proof_open(RELEASE) is False
    assert pending.proof_open(INPUTS) is False
    assert pending.proof_open("model.weights_openness") is False  # no proof at all

    opened = _load(_write(
        tmp_path / "opened",
        _facet_set(CONTEXT, definition_version=3,
                   epoch_versions=[{"version": 2, "since": "2026-11-27"},
                                   {"version": 3, "since": "2026-12-10"}]),
        _facet_set(OUTPUT, definition_version=1, epoch_versions=[]),
        _facet_set(TOOLS, definition_version=1, epoch_versions=[]),
        _facet_set(RELEASE, definition_version=1, epoch_versions=[]),
    ))
    assert opened.proof_open(CONTEXT) is True
    assert opened.proof_open(OUTPUT) is False
    assert opened.proof_open(TOOLS) is False
    assert opened.proof_open(RELEASE) is False
    assert opened.proof_open(INPUTS) is False


def test_proof_open_names_an_unknown_facet_loudly(tmp_path):
    loaded = _load(_write(tmp_path))
    with pytest.raises(reg.UnknownIdError):
        loaded.proof_open("model.nowhere")


def test_proof_open_refuses_a_block_the_loader_would_have_refused(tmp_path):
    """Opened at the definition version with no epoch for it: only a hand-built registry has one."""
    loaded = _load(_write(tmp_path))
    unopened = dataclasses.replace(loaded.facet(TOOLS), definition_version=2, epoch_versions=())
    loaded._facets = {**loaded._facets, TOOLS: unopened}
    with pytest.raises(RegistryError, match=re.escape(
            f"facet {TOOLS!r}: proof opens 2 with definition_version 2 and no epoch for it")):
        loaded.proof_open(TOOLS)


# ── refusals ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("edit, message", [
    # unknown keys, at every level
    pytest.param(_proof(CONTEXT, colour="red"), "proof: unknown field 'colour'", id="proof-unknown-key"),
    pytest.param(_conv(0, colour="red"), "conventions 'R1': unknown field 'colour'",
                 id="convention-unknown-key"),
    pytest.param(_ruling(0, colour="red"), "conventions 'R1' ruling: unknown field 'colour'",
                 id="ruling-unknown-key"),
    pytest.param(_relation(colour="red"), "relations 1: unknown field 'colour'",
                 id="relation-unknown-key"),
    pytest.param(_proof_without(CONTEXT, "rule"), "proof: missing required field 'rule'",
                 id="proof-missing-rule"),
    # opens
    pytest.param(_proof(OUTPUT, opens=1), "proof: opens must be a whole number of 2 or more",
                 id="opens-below-2"),
    pytest.param(_proof(OUTPUT, opens="2"), "proof: opens must be a whole number of 2 or more",
                 id="opens-not-a-number"),
    # the rule and its kind
    pytest.param(_proof(TOOLS, rule="words@1"), "proof: rule 'words@1' is not one of",
                 id="rule-unknown"),
    pytest.param(_proof(TOOLS, rule=["yes_no@1"]), "proof: rule ['yes_no@1'] is not one of",
                 id="rule-not-a-string"),
    pytest.param(_proof(TOOLS, rule="date@1"),
                 "proof: rule 'date@1' reads date facts; this facet is boolean", id="rule-wrong-kind"),
    pytest.param(_add_facet(unit="milliseconds", better="lower"),
                 "proof: tokens@1 needs a facet whose unit is tokens, not 'milliseconds'",
                 id="tokens-on-another-unit"),
    # conventions
    pytest.param(_proof(TOOLS, conventions=["R9"]),
                 "proof: convention 'R9' is not registered", id="convention-not-registered"),
    pytest.param(_conv(1, rule="guess@1"), "conventions 'R2': rule 'guess@1' is not one of",
                 id="convention-rule-unknown"),
    pytest.param(lambda d: d["conventions"].append(_convention("R1", "decimal_abbreviation@1")),
                 "conventions 'R1': duplicate id", id="convention-duplicate"),
    pytest.param(_ruling(0, by="someone"), "conventions 'R1' ruling: by 'someone' is not an owner",
                 id="ruled-by-not-an-owner"),
    pytest.param(_ruling(0, by=["jamie"]), "conventions 'R1' ruling: by ['jamie'] is not an owner",
                 id="ruled-by-not-a-string"),
    pytest.param(_ruling(0, on="9 December 2026"), "conventions 'R1' ruling: on must be an ISO day",
                 id="ruled-on-not-a-day"),
    pytest.param(_ruling(0, on="2026-12-09T10:00:00"), "conventions 'R1' ruling: on must be an ISO day",
                 id="ruled-on-a-time"),
    pytest.param(lambda d: d["conventions"][0]["ruling"].update({True: "2026-12-10"}),
                 f"conventions 'R1' ruling: key True is refused: {BOOLEAN_KEY}",
                 id="ruled-on-bare-and-quoted"),
    pytest.param(_conv(0, id=7), "conventions 7: id must be a non-empty string", id="convention-id-a-number"),
    pytest.param(_conv(0, id=" "), "conventions ' ': id must be a non-empty string",
                 id="convention-id-blank"),
    pytest.param(_conv(0, sentence=""), "conventions 'R1': sentence must be a non-empty string",
                 id="convention-sentence-empty"),
    pytest.param(_conv(0, sentence=["An invented sentence."]),
                 "conventions 'R1': sentence must be a non-empty string", id="convention-sentence-a-list"),
    pytest.param(_conv(0, ruling="jamie on 2026-12-09"),
                 "conventions 'R1' ruling: must be a mapping of by, on and ref", id="ruling-not-a-mapping"),
    pytest.param(_ruling(0, ref=""), "conventions 'R1' ruling: ref must be a non-empty string",
                 id="ruling-ref-empty"),
    pytest.param(_ruling(0, ref=646), "conventions 'R1' ruling: ref must be a non-empty string",
                 id="ruling-ref-a-number"),
    pytest.param(_proof(TOOLS, conventions="R2"), "proof: conventions must be a list of convention ids",
                 id="conventions-not-a-list"),
    pytest.param(_proof(TOOLS, conventions=["R2", "R2"]), "proof: convention 'R2' is named twice",
                 id="convention-named-twice"),
    # the block itself
    pytest.param(_facet_set(CONTEXT, proof=None), "'model.context_window' proof: must be a mapping",
                 id="proof-null"),
    pytest.param(_facet_set(TOOLS, proof="yes_no@1"), "'feature.tool_calling' proof: must be a mapping",
                 id="proof-not-a-mapping"),
    # words
    pytest.param(_proof(TOOLS, labels=[]), "proof: labels must be a non-empty list of words",
                 id="labels-empty"),
    pytest.param(_proof(INPUTS, io=[]), "proof: io must be a non-empty list of words", id="io-empty"),
    pytest.param(_proof_without(INPUTS, "io"), "proof: missing required field 'io'", id="io-missing"),
    pytest.param(_values(text=[]), "proof: values 'text' needs at least one word",
                 id="set-value-without-words"),
    pytest.param(_values(structured=None),
                 "proof: values must name exactly the facet's allowed values", id="values-missing-one"),
    pytest.param(_values(smell=["odour"]),
                 "proof: values must name exactly the facet's allowed values", id="values-extra-one"),
    pytest.param(_proof_without(INPUTS, "values"), "proof: missing required field 'values'",
                 id="values-missing"),
    pytest.param(_proof(INPUTS, values=list(INPUT_VALUES)),
                 "proof: values must map each allowed value to its words", id="values-a-list"),
    pytest.param(_proof(INPUTS, kind_labels="multimodal model"), "proof: kind_labels must be a list of words",
                 id="kind-labels-a-string"),
    pytest.param(_proof(INPUTS, kind_labels=["multimodal model", " "]),
                 "proof: kind_labels must be a list of words", id="kind-labels-blank-word"),
    pytest.param(_add_open_set_facet(), "proof: set@1 needs a facet with a closed list of values",
                 id="set-on-an-open-list"),
    # bounds by rule
    pytest.param(_proof(OUTPUT, minimum=4096, maximum=4096), "proof: minimum must be below maximum",
                 id="minimum-not-below-maximum"),
    pytest.param(_proof(OUTPUT, minimum=0), "proof: minimum must be a whole number of 1 or more",
                 id="minimum-zero"),
    pytest.param(_proof(OUTPUT, maximum=1.5e6), "proof: maximum must be a whole number of 1 or more",
                 id="maximum-not-whole"),
    pytest.param(_proof(OUTPUT, minimum=True), "proof: minimum must be a whole number of 1 or more",
                 id="minimum-a-boolean"),
    pytest.param(_proof(TOOLS, minimum=1), "proof: minimum and maximum apply only to tokens@1",
                 id="minimum-on-yes-no"),
    pytest.param(_proof(RELEASE, maximum=1), "proof: minimum and maximum apply only to tokens@1",
                 id="maximum-on-date"),
    pytest.param(_proof(OUTPUT, not_before="2020-01-01"), "proof: not_before applies only to date@1",
                 id="not-before-on-tokens"),
    pytest.param(_proof(RELEASE, not_before="last year"), "proof: not_before must be an ISO day",
                 id="not-before-not-a-day"),
    pytest.param(_proof(TOOLS, io=["input"]), "proof: io, values and kind_labels apply only to set@1",
                 id="io-on-yes-no"),
    # which facets may carry a proof
    pytest.param(_add_facet(subject="offering"), "proof applies only to a facet whose subject is model",
                 id="proof-not-a-model-facet"),
    pytest.param(_add_facet(identity=True), "proof cannot be set on an identity facet",
                 id="proof-on-identity"),
    pytest.param(_add_facet(computed_by="MODEL-0"), "proof cannot be set on a facet with computed_by",
                 id="proof-on-computed"),
    pytest.param(_add_facet(id="licence.example_tokens"), "proof cannot be set on a licence facet",
                 id="proof-on-licence"),
    # opens against the definition version and its epochs
    pytest.param(_add_facet(definition_version=2, proof={**PROOFS[OUTPUT], "opens": 2}),
                 "proof: opens 2 is the definition version, but epoch_versions holds no entry for it",
                 id="opened-without-an-epoch"),
    pytest.param(_add_facet(definition_version=3,
                            epoch_versions=[{"version": 2, "since": "2026-12-01"},
                                            {"version": 3, "since": "2026-12-05"}],
                            proof={**PROOFS[OUTPUT], "opens": 2}),
                 "proof: opens 2 is below definition_version 3", id="opens-below-the-definition"),
    # relations
    pytest.param(_relation(right=TOOLS), "relations 1: both facets need a tokens@1 proof",
                 id="relation-not-tokens"),
    pytest.param(_relation(right="model.weights_openness"),
                 "relations 1: both facets need a tokens@1 proof", id="relation-without-proof"),
    pytest.param(_relation(left="model.nowhere"), "relations 1: both facets need a tokens@1 proof",
                 id="relation-unknown-facet"),
    pytest.param(_relation(op=">="), "relations 1: op '>=' must be <=", id="relation-op"),
    pytest.param(_relation(right=OUTPUT), "relations 1: relates a fact to itself", id="relation-to-itself"),
    pytest.param(lambda d: d["relations"].append(dict(RELATIONS[0])),
                 "relations 2: repeats relations 1", id="relation-twice"),
])
def test_proof_refusals(tmp_path, edit, message):
    root = _write(tmp_path, edit)
    with pytest.raises(RegistryError, match=re.escape(message)):
        _load(root)


def test_every_problem_is_reported_not_just_the_first(tmp_path):
    root = _write(tmp_path, _proof(TOOLS, labels=[]), _relation(op=">="), _ruling(2, by="someone"))
    with pytest.raises(RegistryError) as raised:
        _load(root)
    text = str(raised.value)
    assert "labels must be a non-empty list of words" in text
    assert "op '>=' must be <=" in text
    assert "by 'someone' is not an owner" in text


def test_no_check_compares_with_today(tmp_path, monkeypatch):
    """A load as the Worker runs it never asks for today, and a day far in the future loads."""
    def no_today():
        raise AssertionError("the load asked for today's date")

    monkeypatch.setattr(reg, "_wall_clock_is_trusted", lambda: False)
    monkeypatch.setattr(reg, "_utc_today", no_today)
    root = _write(tmp_path, _ruling(0, on="2999-01-01"), _proof(RELEASE, not_before="2999-01-01"))
    loaded = _load(root)
    assert loaded.conventions()["R1"].ruled_on == date(2999, 1, 1)
    assert loaded.facet(RELEASE).proof.not_before == date(2999, 1, 1)


# ── what loads ─────────────────────────────────────────────────────────────


def test_conventions_and_relations_load_in_order(tmp_path):
    shuffled = [CONVENTIONS[2], CONVENTIONS[0], CONVENTIONS[3], CONVENTIONS[1]]
    relations = [*RELATIONS, {"left": "model.example", "op": "<=", "right": CONTEXT}]
    loaded = _load(_write(tmp_path, _add_facet(), conventions=shuffled, relations=relations))

    assert list(loaded.conventions()) == ["R3", "R1", "R4", "R2"]
    assert loaded.conventions()["R1"] == reg.Convention(
        id="R1", sentence="An invented sentence for the rule R1.", rule="decimal_abbreviation@1",
        ruled_by="jamie", ruled_on=date(2026, 12, 9), ref="MODEL-0 R1")
    assert loaded.relations() == (reg.Relation(OUTPUT, "<=", CONTEXT), reg.Relation("model.example", "<=", CONTEXT))

    assert loaded.facet(CONTEXT).proof == reg.ProofSpec(
        opens=3, rule="tokens@1", conventions=("R1",),
        labels=("context window", "context length"), minimum=1024, maximum=100_000_000)
    assert loaded.facet(RELEASE).proof == reg.ProofSpec(
        opens=2, rule="date@1", conventions=("R4",), labels=("released",),
        not_before=date(2018, 1, 1))
    assert loaded.facet(INPUTS).proof == reg.ProofSpec(
        opens=2, rule="set@1", conventions=(), labels=("input",),
        values=tuple((value, (value,)) for value in INPUT_VALUES),
        io=("input", "accepts"), kind_labels=("multimodal model",))
    assert loaded.facet("model.weights_openness").proof is None


def _write_ruling(tmp_path, day_key: str) -> Path:
    """A registry whose one convention is written as text, its ruling's day under ``day_key``."""
    root = _write(tmp_path, conventions=[], relations=[], proofs={CONTEXT: PROOFS[CONTEXT]})
    path = root / "facets.yaml"
    text = path.read_text(encoding="utf-8").replace("\nconventions: []\n", (
        "\nconventions:\n"
        f"- {{id: R1, rule: decimal_abbreviation@1, ruling: {{by: jamie, {day_key}: 2026-12-09,"
        " ref: MODEL-0 R1},\n"
        "   sentence: \"An invented sentence, with a comma.\"}\n"))
    path.write_text(text, encoding="utf-8")
    return root


def test_a_ruling_written_with_its_day_key_quoted_loads(tmp_path):
    convention = _load(_write_ruling(tmp_path, '"on"')).conventions()["R1"]
    assert (convention.ruled_by, convention.ruled_on, convention.ref) == (
        "jamie", date(2026, 12, 9), "MODEL-0 R1")


@pytest.mark.parametrize("day_key", ["on", "yes", "true", "On"])
def test_a_ruling_day_key_yaml_reads_as_a_boolean_is_refused(tmp_path, day_key):
    """YAML 1.1 reads a bare ``on:``, ``yes:`` or ``true:`` key as true; none of them is the day."""
    with pytest.raises(RegistryError, match=re.escape(
            f"conventions 'R1' ruling: key True is refused: {BOOLEAN_KEY}")):
        _load(_write_ruling(tmp_path, day_key))


def test_the_shipped_rulings_quote_their_day_key():
    text = (ROOT / "registry" / "facets.yaml").read_text(encoding="utf-8")
    assert text.count('ruling: {by: jamie, "on": 2026-12-09, ref: MODEL-646 R') == 4
    assert re.search(r"ruling: \{[^}]*[{ ,]on:", text) is None
    assert {c.ruled_on for c in reg.load().conventions().values()} == {date(2026, 12, 9)}


def test_unknown_keys_of_two_types_are_named(tmp_path):
    """A convention written without its ``ruling:`` wrapper: the bare ``on`` is the key True."""
    flat = {"id": "R5", "rule": "decimal_abbreviation@1", "by": "jamie", True: "2026-12-10",
            "ref": "MODEL-0 R5", "sentence": "An invented sentence."}
    root = _write(tmp_path, lambda d: d["conventions"].append(flat),
                  lambda d: _entry(d, CONTEXT)["proof"].update({False: 1, "colour": "red"}))
    with pytest.raises(RegistryError) as raised:
        _load(root)
    text = str(raised.value)
    for field in ("'by'", "True", "'ref'"):
        assert f"conventions 'R5': unknown field {field}" in text
    assert "conventions 'R5': missing required field 'ruling'" in text
    assert "'model.context_window' proof: unknown field 'colour'" in text
    assert "'model.context_window' proof: unknown field False" in text


def test_a_set_proof_keeps_its_values_in_the_files_order(tmp_path):
    backwards = tuple(reversed(INPUT_VALUES))
    loaded = _load(_write(tmp_path, _proof(INPUTS, values={value: [value] for value in backwards})))
    assert [value for value, _ in loaded.facet(INPUTS).proof.values] == list(backwards)


def test_a_registry_without_conventions_or_relations_loads(tmp_path):
    def drop(data):
        del data["conventions"], data["relations"]

    root = _write(tmp_path, drop, proofs={})
    assert reg._read(root, "facets", "conventions", optional=True) == []
    loaded = _load(root)
    assert (dict(loaded.conventions()), loaded.relations()) == ({}, ())


def test_the_records_cannot_be_changed_from_outside(tmp_path):
    loaded = _load(_write(tmp_path))
    with pytest.raises(TypeError):
        loaded.conventions()["R9"] = loaded.conventions()["R1"]
    assert isinstance(loaded.relations(), tuple)
    assert hash(loaded.facet(CONTEXT)) == hash(loaded.facet(CONTEXT))


# ── each file parsed once per load ─────────────────────────────────────────

REGISTRY_FILES = ("facets", "providers", "harnesses", "domains", "refinements", "families")


def _count_parses(monkeypatch, root: Path) -> dict[str, int]:
    """Counts each ``yaml.safe_load`` of a registry file under ``root``, by file name."""
    texts = {(root / f"{name}.yaml").read_text(encoding="utf-8"): name for name in REGISTRY_FILES}
    counts = dict.fromkeys(REGISTRY_FILES, 0)
    real = yaml.safe_load

    def counting(stream, *args, **kwargs):
        if isinstance(stream, str) and stream in texts:
            counts[texts[stream]] += 1
        return real(stream, *args, **kwargs)

    monkeypatch.setattr(reg.yaml, "safe_load", counting)
    return counts


def test_one_load_parses_each_registry_file_once(tmp_path, monkeypatch):
    root = _write(tmp_path)
    counts = _count_parses(monkeypatch, root)
    _load(root)
    assert counts == dict.fromkeys(REGISTRY_FILES, 1)


def test_a_load_leaves_the_parsed_documents_as_they_were_parsed(tmp_path, monkeypatch):
    """The documents one load shares between its readers are never changed by a reader."""
    root = _write(tmp_path)
    parsed: list[tuple[str, object]] = []
    real = yaml.safe_load

    def keeping(stream, *args, **kwargs):
        parsed.append((stream, real(stream, *args, **kwargs)))
        return parsed[-1][1]

    monkeypatch.setattr(reg.yaml, "safe_load", keeping)
    loaded = _load(root)
    for producer in loaded._named_lists.values():  # the lazy lists read the documents later
        if producer:
            producer()
    assert len({text for text, _ in parsed}) == len(REGISTRY_FILES)
    assert all(document == real(text) for text, document in parsed)


def _summary(loaded: reg.Registry) -> tuple:
    return (loaded.facets(), dict(loaded.conventions()), loaded.relations(), loaded.units(),
            loaded.providers(), loaded.vendors(), loaded.harnesses())


def test_two_overlapping_loads_each_load_alone_and_leave_no_memo(tmp_path, monkeypatch):
    """Load A begins, load B begins, A ends, then B ends: the order that once left A's memo."""
    root = _write(tmp_path)
    serial = _summary(_load(root))
    a_parsing, b_parsing, a_done = threading.Event(), threading.Event(), threading.Event()
    real = yaml.safe_load

    def pausing(stream, *args, **kwargs):
        name = threading.current_thread().name
        if name == "A" and not a_parsing.is_set():
            a_parsing.set()
            assert b_parsing.wait(10)
        elif name == "B" and not b_parsing.is_set():
            b_parsing.set()
            assert a_done.wait(10)
        return real(stream, *args, **kwargs)

    monkeypatch.setattr(reg.yaml, "safe_load", pausing)
    results: dict[str, object] = {}

    def run():
        name = threading.current_thread().name
        try:
            results[name] = _summary(_load(root))
        except BaseException as exc:  # reported by the assert below
            results[name] = exc
        finally:
            if name == "A":
                a_done.set()

    a, b = threading.Thread(target=run, name="A"), threading.Thread(target=run, name="B")
    a.start()
    assert a_parsing.wait(10)
    b.start()
    a.join(20)
    b.join(20)
    assert results == {"A": serial, "B": serial}
    assert reg._PARSED is None


def test_a_memo_never_hands_back_a_document_of_other_text(tmp_path, monkeypatch):
    """A memo another load left installed: a changed file is read as it now is."""
    root = _write(tmp_path)
    monkeypatch.setattr(reg, "_PARSED", {})
    labels = lambda: {e["id"]: e.get("label") for e in reg._read(root, "facets", "facets")}  # noqa: E731
    assert labels()[CONTEXT] == "Context window"
    _rewrite(root, _facet_set(CONTEXT, label="Window"))
    assert labels()[CONTEXT] == "Window"


def _rewrite(root: Path, *edits) -> None:
    path = root / "facets.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for edit in edits:
        edit(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def test_nothing_is_remembered_between_loads(tmp_path):
    root = _write(tmp_path)
    assert _load(root).facet(CONTEXT).label == "Context window"
    assert reg._PARSED is None
    _rewrite(root, _facet_set(CONTEXT, label="Window"))
    assert _load(root).facet(CONTEXT).label == "Window"


@pytest.mark.parametrize("break_it, message", [
    pytest.param(lambda root: (root / "families.yaml").write_text("families: [\n", encoding="utf-8"),
                 "families.yaml: not valid YAML", id="invalid-yaml"),
    pytest.param(lambda root: (root / "domains.yaml").write_text(
        (root / "domains.yaml").read_text(encoding="utf-8").replace(
            "schema_version: 1", "schema_version: 9"), encoding="utf-8"),
                 "domains.yaml: schema_version must be 1", id="wrong-version"),
    pytest.param(lambda root: _rewrite(root, _facet_set(CONTEXT, colour="red")),
                 "facets.yaml 'model.context_window': unknown field 'colour'", id="refused-entry"),
])
def test_a_load_that_raised_leaves_no_memo_behind(tmp_path, break_it, message):
    root = _write(tmp_path)
    good = {name: (root / f"{name}.yaml").read_text(encoding="utf-8") for name in REGISTRY_FILES}
    break_it(root)
    with pytest.raises(RegistryError, match=re.escape(message)):
        _load(root)
    assert reg._PARSED is None
    for name, text in good.items():
        (root / f"{name}.yaml").write_text(text, encoding="utf-8")
    assert _load(root).facet(CONTEXT).label == "Context window"


def test_read_outside_a_load_reads_the_file_itself(tmp_path, monkeypatch):
    root = _write(tmp_path)
    counts = _count_parses(monkeypatch, root)
    first = reg._read(root, "facets", "units")
    assert reg._read(root, "facets", "units") == first
    assert counts["facets"] == 2
    assert reg._PARSED is None


# ── what the module may depend on ──────────────────────────────────────────


def test_convention_owners_are_the_owner_rulings_owners():
    from decision.owner_ruling import OWNERS
    assert reg.CONVENTION_OWNERS == frozenset(OWNERS)


def test_the_proof_rules_are_the_four_kinds():
    assert reg.PROOF_TYPE_RULES == {
        "tokens@1": "number", "yes_no@1": "boolean", "date@1": "date", "set@1": "set"}
    assert set(reg.PROOF_TYPE_RULES.values()) <= set(reg.KINDS)
    assert reg.PROOF_CONVENTION_RULES == (
        "decimal_abbreviation@1", "no_needs_denial@1", "thinking_switch@1", "lab_release_date@1")


#: Every module ``decision/registry.py`` imports, at any depth (MODEL-684 moved ``api.classes`` -> ``schema.classes``).
REGISTRY_IMPORTS = {
    "__future__", "dataclasses", "datetime", "difflib", "functools", "pathlib",
    "re", "schema", "schema.availability", "schema.classes", "schema.enums", "sys", "types", "typing", "yaml",
}


def test_the_registry_module_imports_nothing_new():
    tree = ast.parse((ROOT / "decision" / "registry.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    assert imported == REGISTRY_IMPORTS
