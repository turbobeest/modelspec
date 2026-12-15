"""MODEL-645: the fill loop's work list, and the private build it reads.

The work list is tested on in-memory records built by the public ``audit_build``; the
private build is tested with the engine's calls stubbed. Every id and host is invented.
"""

from __future__ import annotations

import copy
import dataclasses
import os
from datetime import date

import pytest

from decision import retention
from decision.excluded import ExcludedSources
from decision.snapshot import HELD_LISTED, SnapshotInputs, audit_build
from scripts.fill_loop import build as build_module
from scripts.fill_loop.build import Built, private_build
from scripts.fill_loop.config import Config, FactScope, Rung
from scripts.fill_loop.worklist import ROWS, Item, cited_sources, work_items
from tests.snapshot_records import fact, model, offering, registry_with_not_applicable

AS_OF = date(2026, 12, 1)
TOOLS = "feature.tool_calling"
STREAMING = "feature.streaming"
BATCH = "feature.batch"
SOURCES = {
    "src-acme-docs": "https://docs.acme.example/models",
    "src-acme-post": "https://acme.example/blog/widget-7b",
    "src-other-docs": "https://docs.other.example/models",
}
RUNG = Rung("model_page", "lab_documentation", '"{name}"')


def config(*searched):
    facts = {facet: FactScope(facet, True, False, (RUNG.id,)) for facet in searched}
    facts[BATCH] = FactScope(BATCH, False, False, ())
    return Config(rungs={RUNG.id: RUNG}, discovery='"{name}" {lab}', facts=facts,
                  shared_hosts={}, never_paths=())


def card(mid, *rows, klass="text-generator", source="src-acme-docs", **kw):
    return model(mid, facts=[fact("model", mid, "model.class", klass, source=source),
                             fact("model", mid, "model.weights_openness", "open_weights",
                                  source=source),
                             *rows], **kw)


def tools(mid, state, value=None):
    return fact("model", mid, TOOLS, value, state=state, source="src-acme-docs")


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    """The shipped registry with one rule: tool calling does not apply to a vectoriser."""
    return registry_with_not_applicable(
        tmp_path_factory.mktemp("na"), {TOOLS: {"vectoriser": "it returns vectors"}})


def built(registry, models, offerings=(), *, rejected=None):
    audit = audit_build(SnapshotInputs(models=list(models), offerings=list(offerings),
                                       sources=SOURCES),
                        registry=registry, premier=[m["id"] for m in models], as_of=AS_OF,
                        guard=None)
    if rejected:
        audit = dataclasses.replace(audit, rejected={**audit.rejected, **rejected})
    return Built(audit=audit, registry=registry, sources={}, premier=tuple(m["id"] for m in models),
                 names={}, classified=frozenset())


# One model for each rule, in order; RERANKER is a class the fixture's table does not name.
KNOWN = "acme/widget-1b"
EMBEDDER = "acme/widget-2b"
RERANKER = "acme/widget-3b"
HELD = "acme/widget-4b"
HIDDEN = "acme/widget-5b"
CONTRACT = "acme/widget-6b"
MISSING = "acme/widget-7b"
STATED_UNKNOWN = "acme/widget-7c"
RETIRED = "acme/widget-0b"


def lineup():
    return [
        card(KNOWN, tools(KNOWN, "known", True)),
        {**card(EMBEDDER, klass="vectoriser"), "model_type": "embedding-text"},
        card(RERANKER, tools(RERANKER, "not_disclosed"), klass="orderer"),
        card(HELD),
        card(HIDDEN, tools(HIDDEN, "not_disclosed")),
        card(CONTRACT, tools(CONTRACT, "requires_contract")),
        card(MISSING),
        card(STATED_UNKNOWN, tools(STATED_UNKNOWN, "unknown")),
        card(RETIRED, lifecycle="retired"),
    ]


def test_each_rule_places_its_model(registry):
    items = work_items(built(registry, lineup(), rejected={(HELD, TOOLS): HELD_LISTED}),
                       config(TOOLS))
    assert items == (
        Item(RERANKER, "acme", TOOLS, "not_disclosed", None),
        Item(HIDDEN, "acme", TOOLS, "not_disclosed", None),
        Item(MISSING, "acme", TOOLS, "none", None),
        Item(STATED_UNKNOWN, "acme", TOOLS, "unknown", None),
    )
    assert {item.row for item in items} <= set(ROWS)


def test_any_other_rejection_keeps_the_builds_reason(registry):
    b = built(registry, [card(MISSING)], rejected={(MISSING, TOOLS): "invalid_citation"})
    assert work_items(b, config(TOOLS)) == (
        Item(MISSING, "acme", TOOLS, "rejected", "invalid_citation"),)


def test_the_build_stores_what_each_rule_reads(registry):
    """The rules above are met by the build, not by the fixture alone."""
    audit = built(registry, lineup()).audit
    stored = audit.snapshot.content["lineup"]
    ids = [c["id"] for c in stored["candidates"]]
    column = stored["facets"][TOOLS]
    states = {ids[r]: state for r, state in zip(column["row"], column["state"], strict=True)}
    assert states == {KNOWN: "known", EMBEDDER: "not_applicable", RERANKER: "not_disclosed",
                      HIDDEN: "not_disclosed", CONTRACT: "requires_contract"}
    assert audit.rejected[(STATED_UNKNOWN, TOOLS)] == "unknown"
    assert RETIRED not in ids


def test_a_stored_unknown_row_is_an_item(registry):
    b = built(registry, [card(HIDDEN, tools(HIDDEN, "not_disclosed"))])
    content = copy.deepcopy(b.audit.snapshot.content)
    content["lineup"]["facets"][TOOLS]["state"] = ["unknown"]
    snapshot = dataclasses.replace(b.audit.snapshot, content=content)
    b = dataclasses.replace(b, audit=dataclasses.replace(b.audit, snapshot=snapshot))
    assert work_items(b, config(TOOLS)) == (Item(HIDDEN, "acme", TOOLS, "unknown", None),)


def test_a_stored_state_no_rule_covers_raises(registry):
    b = built(registry, [card(HIDDEN, tools(HIDDEN, "not_disclosed"))])
    content = copy.deepcopy(b.audit.snapshot.content)
    content["lineup"]["facets"][TOOLS]["state"] = ["no_such_state"]
    snapshot = dataclasses.replace(b.audit.snapshot, content=content)
    b = dataclasses.replace(b, audit=dataclasses.replace(b.audit, snapshot=snapshot))
    with pytest.raises(ValueError, match="a stored state the work list has no rule for"):
        work_items(b, config(TOOLS))


def test_a_held_fact_is_not_an_item(registry):
    rows = [card(HELD), card(HIDDEN, tools(HIDDEN, "not_disclosed")), card(MISSING)]
    held = {(HELD, TOOLS): HELD_LISTED, (HIDDEN, TOOLS): HELD_LISTED}
    assert work_items(built(registry, rows, rejected=held), config(TOOLS)) == (
        Item(MISSING, "acme", TOOLS, "none", None),)


def test_a_fact_the_build_holds_as_not_applicable_is_not_an_item_on_another_class_it_is(registry):
    rows = [{**card(EMBEDDER, tools(EMBEDDER, "not_disclosed"), klass="vectoriser"),
             "model_type": "embedding-text"},
            card(RERANKER, tools(RERANKER, "not_disclosed"), klass="orderer")]
    assert work_items(built(registry, rows), config(TOOLS)) == (
        Item(RERANKER, "acme", TOOLS, "not_disclosed", None),)


def test_a_fact_that_is_not_searched_is_never_an_item(registry):
    assert work_items(built(registry, [card(MISSING)]), config()) == ()


def test_an_offering_row_is_never_an_item(registry):
    oid = f"sambanova/{MISSING}/global/standard"
    offer = offering(MISSING, facts=[fact("offering", oid, "offering.price.input", 3.0,
                                          source="src-acme-docs")])
    items = work_items(built(registry, [card(MISSING)], [offer]), config(TOOLS))
    assert items == (Item(MISSING, "acme", TOOLS, "none", None),)


def test_a_retired_model_is_never_an_item(registry):
    assert work_items(built(registry, [card(RETIRED, lifecycle="retired"), card(MISSING)]),
                      config(TOOLS)) == (Item(MISSING, "acme", TOOLS, "none", None),)


def test_items_are_sorted_by_model_then_facet_and_carry_the_lab(registry):
    rows = [card("other/gadget-1b"), card(MISSING)]
    items = work_items(built(registry, rows), config(TOOLS, STREAMING))
    assert [(i.model, i.lab, i.facet) for i in items] == [
        (MISSING, "acme", STREAMING), (MISSING, "acme", TOOLS),
        ("other/gadget-1b", "other", STREAMING), ("other/gadget-1b", "other", TOOLS)]


def test_cited_sources_are_the_models_own_sorted(registry):
    rows = [card(MISSING, fact("model", MISSING, "model.context_window", 128000,
                               source="src-acme-post")),
            card("other/gadget-1b", source="src-other-docs")]
    b = built(registry, rows)
    assert cited_sources(b, MISSING) == ("src-acme-docs", "src-acme-post")
    assert cited_sources(b, "other/gadget-1b") == ("src-other-docs",)
    assert cited_sources(b, "acme/not-in-the-lineup") == ()


# ── the private build, with the engine's calls stubbed ─────────────────────────────

PREMIER = """\
schema_version: 1
models:
- model_id: acme/widget-7b
  display_name: Widget 7B
- id: acme/widget-2b
  display_name: Widget 2B
- model_id: acme/widget-9b
- acme/widget-1b
"""
REGISTERED = """\
schema_version: 1
sources:
- id: src-acme-docs
  url: https://docs.acme.example/models
  kind: lab_documentation
  publisher: acme
"""


@pytest.fixture
def engine_calls(monkeypatch):
    """Stubs for the engine's calls; each records its name, its arguments and the data
    directory named while it ran."""
    monkeypatch.delenv(retention.DATA_DIR_ENV, raising=False)
    calls: list[tuple] = []

    def seen(name, *args):
        calls.append((name, *args, os.environ.get(retention.DATA_DIR_ENV)))

    def overlay(public, private, out):
        seen("overlay", public, private, out)
        (out / "premier").mkdir()
        (out / "premier" / "slice-1.yaml").write_text(PREMIER)
        (out / "registry").mkdir()
        (out / "registry" / "sources.yaml").write_text(REGISTERED)
        return out

    def load_registry(path, *, repo_root):
        seen("registry", path, repo_root)
        return "the registry"

    def collect_repo(root, *, private):
        seen("collect", root, private)
        return "the inputs"

    def audit_build(inputs, *, registry, premier, as_of, guard):
        seen("audit", inputs, registry, premier, as_of, type(guard))
        return "the audit"

    def classified_hosts():
        seen("classified")
        return frozenset({"docs.acme.example"})

    monkeypatch.setattr(build_module, "overlay", overlay)
    monkeypatch.setattr(build_module, "load_registry", load_registry)
    monkeypatch.setattr(build_module, "collect_repo", collect_repo)
    monkeypatch.setattr(build_module, "audit_build", audit_build)
    monkeypatch.setattr(retention, "classified_hosts", classified_hosts)
    return calls


def test_the_build_calls_the_engine_in_order(engine_calls, tmp_path):
    engine, data = tmp_path / "engine", tmp_path / "data"
    with private_build(engine, data, as_of=AS_OF) as b:
        root = engine_calls[1][3]
        assert root.is_dir()
    assert [call[0] for call in engine_calls] == [
        "classified", "overlay", "registry", "collect", "audit"]
    assert all(call[-1] == str(data) for call in engine_calls)
    assert engine_calls[1][1:3] == (engine, data)
    assert engine_calls[2][1:3] == (root / "registry", root)
    assert engine_calls[3][1:3] == (root, True)
    premier = ("acme/widget-1b", "acme/widget-2b", "acme/widget-7b", "acme/widget-9b")
    assert engine_calls[4][1:6] == ("the inputs", "the registry", premier, AS_OF, ExcludedSources)
    assert (b.audit, b.registry, b.premier) == ("the audit", "the registry", premier)
    assert b.classified == frozenset({"docs.acme.example"})
    assert dict(b.names) == {"acme/widget-7b": "Widget 7B", "acme/widget-2b": "Widget 2B",
                             "acme/widget-9b": "widget-9b", "acme/widget-1b": "widget-1b"}
    assert b.sources["src-acme-docs"].publisher == "acme"


def test_the_environment_variable_does_not_outlive_the_build(engine_calls, tmp_path):
    with private_build(tmp_path / "engine", tmp_path / "data", as_of=AS_OF):
        assert os.environ[retention.DATA_DIR_ENV] == str(tmp_path / "data")
    assert retention.DATA_DIR_ENV not in os.environ
    assert not engine_calls[1][3].exists()


def test_nothing_outlives_a_build_whose_body_raises(engine_calls, tmp_path):
    with pytest.raises(RuntimeError, match="the body"):
        with private_build(tmp_path / "engine", tmp_path / "data", as_of=AS_OF):
            raise RuntimeError("the body")
    assert retention.DATA_DIR_ENV not in os.environ
    assert not engine_calls[1][3].exists()


def _unreadable():
    raise retention.TermsRegisterUnreadable


@pytest.mark.parametrize("classified_hosts", [lambda: None, _unreadable],
                         ids=["none", "unreadable"])
def test_an_unread_terms_register_is_an_error_not_an_empty_set(engine_calls, monkeypatch,
                                                               tmp_path, classified_hosts):
    monkeypatch.setattr(retention, "classified_hosts", classified_hosts)
    with pytest.raises(retention.TermsRegisterUnreadable):
        with private_build(tmp_path / "engine", tmp_path / "data", as_of=AS_OF):
            pytest.fail("the build was entered")
    assert retention.DATA_DIR_ENV not in os.environ


def test_a_build_with_no_source_registry_is_refused_before_the_audit(engine_calls, tmp_path,
                                                                     monkeypatch):
    def bare(public, private, out):
        (out / "premier").mkdir()
        (out / "premier" / "slice-1.yaml").write_text(PREMIER)
        return out

    monkeypatch.setattr(build_module, "overlay", bare)
    with pytest.raises(FileNotFoundError):
        with private_build(tmp_path / "engine", tmp_path / "data", as_of=AS_OF):
            pass
    assert "audit" not in [call[0] for call in engine_calls]
