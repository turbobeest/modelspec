"""MODEL-658: a condition that removes no ranked row does not change the order.

Rows the objective cannot rank wait in ``may_qualify``. They used to set the min-max range
every ranked row is scored against, so adding ``offering.price.input >= 0`` (which moves a
row with no price from the objective's ``may_qualify`` to the hard conditions') reordered
answers. The range is now the ranked rows' alone.

Each published template is answered by the Worker's decide service over the repository
snapshot, with and without that condition.
"""

from __future__ import annotations

import json

import pytest

from decision.templates import load_templates
from tests.corpus.corpus import load, snapshot_bytes, worker_service

EXTRA = "offering.price.input >= 0"
TEMPLATES = load_templates()
#: Templates whose objective has rows in ``may_qualify`` and where the condition removes no
#: ranked row: each changed order or score before MODEL-658.
WERE_MOVED = ("assistant-balanced", "high-volume", "high-volume-balanced", "high-volume-best",
              "maths-reasoning-balanced", "private-self-host", "writing-balanced")


@pytest.fixture(scope="module")
def answer(tmp_path_factory):
    snapshot = load(snapshot_bytes("repo", tmp_path_factory.mktemp("repo-snapshot")))
    service = worker_service()
    seen: dict[str, dict] = {}

    def run(spec):
        key = json.dumps(spec, sort_keys=True)
        if key not in seen:
            seen[key] = _decide(service, snapshot, spec)
        return seen[key]

    return run


def _decide(service, snapshot, spec):
    status, body = service.decide(dict(spec) | {"explain": "full", "limit": 50}, snapshot,
                                  expected_snapshot=None)
    assert status == 200
    return json.loads(service.serialise(body))


def _with_extra(spec):
    return dict(spec) | {"where": [*spec.get("where", ()), EXTRA]}


def _offerings(body):
    return [json.dumps(row["offering"], sort_keys=True) for row in body.get("results", ())]


def _met_by_every_ranked_row(base, extra):
    """The condition removes no ranked row (it may set aside rows the objective could not
    rank anyway)."""
    return set(_offerings(base)) == set(_offerings(extra))


@pytest.mark.parametrize("template", TEMPLATES, ids=[t["id"] for t in TEMPLATES])
def test_a_condition_every_ranked_row_meets_changes_no_order_and_no_band(template, answer):
    base = answer(template["spec"])
    extra = answer(_with_extra(template["spec"]))
    if not _met_by_every_ranked_row(base, extra):
        pytest.skip(f"{EXTRA} removes a ranked row from {template['id']} in this snapshot")
    assert extra["results"] == base["results"]
    assert extra.get("bands") == base.get("bands")
    assert extra.get("answer") == base.get("answer")


def test_the_templates_the_condition_moved_are_checked(answer):
    """The check above is not vacuous: every template it used to reorder is still one the
    condition removes no ranked row from, and still has rows in ``may_qualify``."""
    by_id = {t["id"]: t for t in TEMPLATES}
    for template_id in WERE_MOVED:
        spec = by_id[template_id]["spec"]
        base, extra = answer(spec), answer(_with_extra(spec))
        assert _met_by_every_ranked_row(base, extra), template_id
        assert base["results"] and base["may_qualify"], template_id


def test_regulated_data_answer_is_pinned(answer):
    """A template with no row in ``may_qualify``: its answer is what it was before MODEL-658."""
    body = answer({t["id"]: t for t in TEMPLATES}["regulated-data"]["spec"])
    assert body["may_qualify"] == []
    assert [row["model"] for row in body["results"]] == [
        "anthropic/claude-opus-5-5", "google/gemini-3-8-flash", "google/gemini-3-7-flash",
        "anthropic/claude-opus-4-6", "anthropic/claude-opus-4-7", "anthropic/claude-opus-5",
        "google/gemini-3-1-pro-preview", "anthropic/claude-fable-5", "google/gemini-3-5-flash",
        "anthropic/claude-fable-5-1"]
    assert body["bands"]["leader"] == "anthropic/claude-opus-5-5"
    assert [entry["model"] for entry in body["bands"]["best"]] == ["anthropic/claude-opus-5-5"]
