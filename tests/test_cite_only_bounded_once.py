"""MODEL-647: a bounded answer states the cite-only warning once, not on every row.

When the decision-level ``warnings`` carry ``cite_only_not_machine_verified`` and every
row of a bounded list carries it too, the rows drop their copy and
``explanation.omitted`` counts the copies under ``<list>.warnings.<code>``. A list in
which any row lacks it keeps every copy. The complete Decision is unchanged.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from decision import bounded
from decision.bounded import DEFAULT_FIELDS, mcp_default_request, project
from decision.contract import CITE_ONLY_NOTICE, CITE_ONLY_WARNING, ResponseOptions, parse_spec
from decision.engine import decide
from decision.registry import facet
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from decision.templates import load_templates
from qa.decide_budget import public_snapshot as build_public_snapshot, public_spec
from tests.corpus.corpus import load, snapshot_bytes, worker_service
from tests.snapshot_records import SOURCES, fact, model

KEY = f"results.warnings.{CITE_ONLY_WARNING}"
MAY_KEY = f"may_qualify.warnings.{CITE_ONLY_WARNING}"
TEMPLATES = load_templates()


def _model(mid, context, output=4000, *, cited=False, unknown_output=False):
    return model(mid, facts=[
        fact("model", mid, "model.context_window", context,
             source="src-xai" if cited else "src-lab-docs"),
        fact("model", mid, "model.max_output_tokens", output,
             state="not_disclosed" if unknown_output else "known"),
    ])


def _answer(models, *, where=(), limit=10):
    snapshot = load_built_snapshot(build_snapshot(SnapshotInputs(
        models=models, sources={**SOURCES, "src-xai": "https://docs.x.ai/models"},
    ), as_of=date(2026, 10, 19)))
    spec = parse_spec({"spec_version": 1, "where": list(where),
                       "optimize": {"max": "model.context_window"},
                       "explain": "none", "limit": limit}, facets=facet)
    decision = decide(spec, snapshot, facets=facet)
    return decision, project(decision, ResponseOptions(fields=["model_rank"]),
                             not_applied=[], spec=spec)


def _carrying(rows):
    return [row["model"] for row in rows if CITE_ONLY_WARNING in row.get("warnings", ())]


def test_every_row_cited_states_the_warning_once_at_the_top():
    decision, body = _answer([_model("lab/a", 32000, cited=True),
                              _model("lab/b", 16000, cited=True),
                              _model("lab/c", 8000, cited=True)])
    # The complete Decision keeps its row warnings.
    assert all(CITE_ONLY_WARNING in row.warnings for row in decision.results)
    assert body["warnings"].count(CITE_ONLY_WARNING) == 1
    assert len(body["results"]) == 3
    assert _carrying(body["results"]) == []
    assert all(isinstance(row["warnings"], list) for row in body["results"])
    assert body["explanation"]["omitted"][KEY] == 3
    assert body["explanation"]["fetch"]
    assert body["summary_for_user"].count(CITE_ONLY_NOTICE) == 1
    assert sum(CITE_ONLY_NOTICE in item for item in body["must_mention"]) == 1


def test_a_list_with_an_uncited_row_keeps_each_copy():
    decision, body = _answer([_model("lab/a", 32000, cited=True),
                              _model("lab/b", 16000),
                              _model("lab/c", 8000, cited=True)])
    assert CITE_ONLY_WARNING in body["warnings"]
    assert _carrying(body["results"]) == ["lab/a", "lab/c"]
    assert KEY not in body["explanation"]["omitted"]


def test_one_cited_row_is_not_repetition():
    _, body = _answer([_model("lab/a", 32000, cited=True)])
    assert _carrying(body["results"]) == ["lab/a"]
    assert KEY not in body["explanation"]["omitted"]


def test_may_qualify_rows_that_all_carry_it_drop_their_copy():
    decision, body = _answer([
        _model("lab/top", 64000, cited=True),
        _model("lab/maybe-1", 32000, cited=True, unknown_output=True),
        _model("lab/maybe-2", 16000, cited=True, unknown_output=True),
    ], where=["model.max_output_tokens >= 1000"])
    assert [row.model for row in decision.may_qualify] == ["lab/maybe-1", "lab/maybe-2"]
    assert all(CITE_ONLY_WARNING in row.warnings for row in decision.may_qualify)
    assert CITE_ONLY_WARNING in body["warnings"]
    assert _carrying(body["may_qualify"]) == []
    # MayQualify omits an empty warnings list.
    assert all("warnings" not in row for row in body["may_qualify"])
    assert body["explanation"]["omitted"][MAY_KEY] == 2


def test_rows_keep_the_copy_when_the_top_level_does_not_carry_it():
    _, body = _answer([_model("lab/maybe-1", 32000, cited=True, unknown_output=True),
                       _model("lab/maybe-2", 16000, cited=True, unknown_output=True)],
                      where=["model.max_output_tokens >= 1000"])
    assert CITE_ONLY_WARNING not in body["warnings"]
    assert _carrying(body["may_qualify"]) == ["lab/maybe-1", "lab/maybe-2"]
    assert MAY_KEY not in body["explanation"]["omitted"]


def test_public_mcp_default_answer_states_it_once():
    from tests.test_decide_worker import _load_service

    status, body = _load_service().decide(
        {**public_spec(), "fields": list(DEFAULT_FIELDS)}, build_public_snapshot())
    assert status == 200
    assert body["warnings"].count(CITE_ONLY_WARNING) == 1
    assert body["results"] and _carrying(body["results"]) == []
    assert body["explanation"]["omitted"][KEY] == len(body["results"])
    assert body["summary_for_user"].count(CITE_ONLY_NOTICE) == 1
    assert sum(CITE_ONLY_NOTICE in item for item in body["must_mention"]) == 1


def _strip(body):
    """The answer with the cite-only row copies and their count put back."""
    body = json.loads(json.dumps(body))
    omitted = body["explanation"]["omitted"]
    for prefix in ("results", "may_qualify"):
        omitted.pop(f"{prefix}.warnings.{CITE_ONLY_WARNING}", None)
        for row in body.get(prefix, ()):
            row["warnings"] = [code for code in row.get("warnings", ()) if code != CITE_ONLY_WARNING]
    for name in ("with_estate.results", "with_estate.may_qualify"):
        omitted.pop(f"{name}.warnings.{CITE_ONLY_WARNING}", None)
    for row in (body.get("with_estate") or {}).get("results", ()):
        row["warnings"] = [code for code in row.get("warnings", ()) if code != CITE_ONLY_WARNING]
    if not omitted:
        body["explanation"].pop("fetch", None)
    return body


@pytest.fixture(scope="module")
def template_answers(tmp_path_factory):
    snapshot = load(snapshot_bytes("repo", tmp_path_factory.mktemp("repo-snapshot")))
    service = worker_service()
    answers = {}
    original = bounded._state_cite_once
    for template in TEMPLATES:
        request = mcp_default_request(dict(template["spec"]))
        bodies = []
        for state in (original, lambda body: None):
            bounded._state_cite_once = state
            try:
                status, body = service.decide(request, snapshot, expected_snapshot=None)
            finally:
                bounded._state_cite_once = original
            assert status == 200
            bodies.append(json.loads(service.serialise(body)))
        answers[template["id"]] = bodies
    return answers


@pytest.mark.parametrize("template", TEMPLATES, ids=[t["id"] for t in TEMPLATES])
def test_published_templates_change_only_the_row_copies(template, template_answers):
    after, before = template_answers[template["id"]]
    for key in ("status", "answer", "pick", "warnings", "summary_for_user", "must_mention",
                "next_move", "truncated"):
        assert after.get(key) == before.get(key), key
    assert [row["offering"] for row in after["results"]] == [row["offering"] for row in before["results"]]
    assert _strip(after) == _strip(before)
