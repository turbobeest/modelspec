"""A value outside a facet's vocabulary is refused, not gated into an empty answer (MODEL-318).

The 2026-10-04 Gemini proof run sent ``model.weights_openness = proprietary``.
Decide answered 200 ``no_feasible``, and the agent relaxed its way to a model
it had been told never to pick.
"""

from __future__ import annotations

import pytest

from tests.test_decide_worker import service, snapshot, snapshot_bytes  # noqa: F401

LOOKUP = "https://api.modelspec.dev/v1/vocabulary?section=facets&id="


def _decide(service, snapshot, *, where=(), weights=None):
    optimize = {"weights": weights} if weights else {"max": "model.context_window"}
    return service.decide({"spec_version": 1, "where": list(where), "optimize": optimize},
                          snapshot)


def _only_issue(status, body):
    assert status == 400, body
    assert body["error"]["code"] == "invalid_spec"
    [issue] = body["error"]["issues"]
    return issue


def test_an_unregistered_enum_gate_names_the_allowed_values(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot,
                                 where=["model.weights_openness = proprietary"]))
    assert issue == {
        "path": "where[0]",
        "condition": "model.weights_openness = proprietary",
        "field": "model.weights_openness",
        "reason": "'proprietary' is not a registered value of model.weights_openness",
        "value": "proprietary",
        "value_type": "enum",
        "allowed_values": ["closed_weights", "open_weights"],
        "next": LOOKUP + "model.weights_openness",
    }


@pytest.mark.parametrize("condition", [
    "model.weights_openness != proprietary",
    "model.weights_openness not in {proprietary}",
])
def test_a_negated_unregistered_value_is_refused_not_a_tautology(service, snapshot, condition):
    issue = _only_issue(*_decide(service, snapshot, where=[condition]))
    assert issue["value"] == "proprietary"
    assert issue["allowed_values"] == ["closed_weights", "open_weights"]


def test_a_set_gate_names_only_the_unregistered_member(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot,
                                 where=["model.input_modalities in {text, smell}"]))
    assert issue["value"] == "smell"
    assert issue["value_type"] == "set"
    assert issue["allowed_values"] == ["audio", "document", "image", "structured", "text", "video"]


def test_an_unregistered_enum_preference_names_the_allowed_values(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot, weights={
        "model.weights_openness": {"prefer": "proprietary", "weight": 1}}))
    assert issue["path"] == "optimize.weights"
    assert issue["reason"] == "preferred value 'proprietary' is not a registered value"
    assert issue["value"] == "proprietary"
    assert issue["allowed_values"] == ["closed_weights", "open_weights"]
    assert issue["next"] == LOOKUP + "model.weights_openness"


def test_a_word_on_a_number_facet_is_refused_not_a_server_error(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot, where=["model.context_window >= large"]))
    assert issue["reason"] == "model.context_window takes a number, not 'large'"
    assert issue["value"] == "large"
    assert issue["value_type"] == "number"
    assert "allowed_values" not in issue
    assert issue["next"] == LOOKUP + "model.context_window"


def test_a_date_window_on_a_number_facet_names_both_ends(service, snapshot):
    status, body = _decide(service, snapshot,
                           where=["model.context_window in [2026-01-01, 2026-02-01]"])
    assert status == 400
    assert [issue["value"] for issue in body["error"]["issues"]] == ["2026-01-01", "2026-02-01"]


def test_a_boolean_facet_takes_true_or_false(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot, where=["feature.tool_calling = yes"]))
    assert issue["value"] == "yes"
    assert issue["allowed_values"] == [False, True]


def test_a_date_facet_takes_a_date(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot, where=["model.release_date >= 5"]))
    assert issue["reason"] == "model.release_date takes an ISO date, not 5"


def test_a_long_value_is_clipped_before_it_is_echoed(service, snapshot):
    issue = _only_issue(*_decide(service, snapshot,
                                 where=[{"facet": "model.weights_openness", "op": "=",
                                         "value": "x" * 500}]))
    assert issue["value"] == "x" * 77 + "..."


@pytest.mark.parametrize("condition", [
    "model.weights_openness = open_weights",
    "model.weights_openness in {open_weights, closed_weights}",
    "origin.lab_jurisdiction in {US}",
    "offering.provider = openai",
    "offering.provider = cursor",  # a vendor owns a subscription plan
    "model.context_window >= 100000",
    "software_engineering >= 0.5",
    "swe_bench_pro >= 55 @independent",
    "known(model.weights_openness)",
])
def test_a_value_the_vocabulary_holds_is_still_answered(service, snapshot, condition):
    status, body = _decide(service, snapshot, where=[condition])
    assert status == 200, body.get("error")


@pytest.mark.parametrize("condition,section", [
    ("swe_bench_pro >= high", "benchmarks"),
    ("software_engineering >= high", "domains"),
])
def test_next_names_the_section_that_lists_the_facet(service, snapshot, condition, section):
    field = condition.split()[0]
    issue = _only_issue(*_decide(service, snapshot, where=[condition]))
    assert issue["next"] == (f"https://api.modelspec.dev/v1/vocabulary?section={section}&id={field}")


# MODEL-663: the origin facets take ISO 3166-1 alpha-2 codes, a registered code
# list. A value that is not one (`us`, `USA`) can match no stored fact, so it is
# refused under MODEL-318 as offering.region is (MODEL-659), not gated into an
# empty answer.

ORIGIN_FACETS = ("origin.lab_jurisdiction", "origin.base_lineage", "origin.weights_hosting")


def _origin_index():
    from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
    from tests.snapshot_records import SOURCES, fact, model

    def card(mid, jurisdiction, lineage, hosting):
        return model(mid, facts=[
            *model(mid)["facts"],
            fact("model", mid, "origin.lab_jurisdiction", jurisdiction),
            fact("model", mid, "origin.base_lineage", lineage),
            fact("model", mid, "origin.weights_hosting", hosting),
        ])

    built = build_snapshot(SnapshotInputs(
        models=[card("lab/us", ["US"], [], ["US"]), card("lab/cn", ["CN"], ["US"], ["CN"])],
        sources=SOURCES), gate=False)
    return load_built_snapshot(built, include_archive=True, source="origin test")


def _origin_spec(where: str):
    from decision.contract import parse_spec
    from decision.registry import facet as facets

    return parse_spec({"spec_version": 1, "where": [where],
                       "optimize": {"max": "model.context_window"}}, facets=facets)


@pytest.mark.parametrize("value,hint", [
    ("us", "US"),
    ("cn", "CN"),
    ("Us", "US"),
    ("USA", None),
    ("china", None),
    ("U", None),
    ("EU", None),
    ("UK", "GB"),
    ("uk", "GB"),
    ("ZZ", None),
    ("AA", None),
])
@pytest.mark.parametrize("form", [
    "{f} in {{{v}}}",
    "{f} not in {{{v}}}",
    "{f} in {{US, {v}}}",
    "{f} = {v}",
])
@pytest.mark.parametrize("facet_id", ORIGIN_FACETS)
def test_an_origin_value_that_is_not_a_country_code_is_refused(facet_id, form, value, hint):
    from decision.contract import SpecError

    where = form.format(f=facet_id, v=value)
    with pytest.raises(SpecError) as caught:
        _origin_spec(where)
    (issue,) = caught.value.issues
    row = issue.as_dict()
    assert row["field"] == facet_id
    assert row["path"] == "where[0]"
    assert row["value"] == value
    assert row["value_type"] == "set"
    assert "allowed_values" not in row
    assert row["reason"].startswith(
        f"{value!r} is not an ISO 3166-1 alpha-2 code of {facet_id}")
    if hint is None:
        assert "did you mean" not in row["reason"]
    else:
        assert row["reason"].endswith(f"did you mean {hint!r}?")


@pytest.mark.parametrize("facet_id", ORIGIN_FACETS)
def test_the_worker_refuses_an_origin_typo(service, snapshot, facet_id):
    issue = _only_issue(*_decide(service, snapshot, where=[f"{facet_id} in {{us}}"]))
    assert issue == {
        "path": "where[0]",
        "condition": f"{facet_id} in {{us}}",
        "field": facet_id,
        "reason": f"'us' is not an ISO 3166-1 alpha-2 code of {facet_id}; did you mean 'US'?",
        "value": "us",
        "value_type": "set",
        "next": LOOKUP + facet_id,
    }


@pytest.mark.parametrize("where,feasible", [
    ("origin.lab_jurisdiction in {US}", ["lab/us"]),
    ("origin.lab_jurisdiction not in {CN, RU}", ["lab/us"]),
    ("origin.base_lineage in {US}", ["lab/cn"]),
    ("origin.base_lineage not in {US}", ["lab/us"]),
    ("origin.weights_hosting in {CN}", ["lab/cn"]),
    ("origin.weights_hosting in {US, CN}", ["lab/cn", "lab/us"]),
    ("origin.weights_hosting not in {DE}", ["lab/cn", "lab/us"]),
])
def test_an_origin_country_code_still_ranks_what_it_matches(where, feasible):
    from decision.engine import decide
    from decision.registry import facet as facets

    decision = decide(_origin_spec(where), _origin_index(), facets=facets)
    assert sorted(row.offering.model for row in decision.results) == feasible


@pytest.mark.parametrize("facet_id", ORIGIN_FACETS)
def test_a_stored_origin_value_that_is_not_a_country_code_is_kept_out(facet_id):
    """The refusal hides no match: the build keeps such a fact out (MODEL-318's premise)."""
    from decision.model import Fact
    from decision.registry import default as default_registry
    from tests.snapshot_records import fact

    row = fact("model", "lab/x", facet_id, ["us"])
    with pytest.raises(ValueError, match="ISO 3166-1 alpha-2"):
        Fact.model_validate({**row, "verification": None},
                            context={"registry": default_registry()})
    Fact.model_validate({**fact("model", "lab/x", facet_id, ["US"]), "verification": None},
                        context={"registry": default_registry()})


def test_the_code_list_is_the_249_assigned_codes():
    from decision.regions import ISO_3166_1_ALPHA_2

    assert len(ISO_3166_1_ALPHA_2) == 249
    assert {"US", "CN", "GB", "SG", "SS", "BQ", "AX", "XK"} & ISO_3166_1_ALPHA_2 == {
        "US", "CN", "GB", "SG", "SS", "BQ", "AX"}
    assert not {"EU", "UK", "EL", "ZZ", "AA", "XK", "UN"} & ISO_3166_1_ALPHA_2


@pytest.mark.parametrize("facet_id", ORIGIN_FACETS)
def test_every_assigned_code_is_accepted(facet_id):
    from decision.regions import ISO_3166_1_ALPHA_2

    for code in sorted(ISO_3166_1_ALPHA_2):
        _origin_spec(f"{facet_id} in {{{code}}}")


@pytest.mark.parametrize("bad", ["UK", "EU", "ZZ", "us"])
@pytest.mark.parametrize("facet_id", ORIGIN_FACETS)
def test_the_snapshot_build_keeps_a_stored_non_code_out(facet_id, bad):
    """Through build_snapshot, not Fact alone: the bad value is never served."""
    from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
    from tests.snapshot_records import SOURCES, fact, model

    def card(mid, value):
        return model(mid, facts=[*model(mid)["facts"], fact("model", mid, facet_id, value)])

    built = build_snapshot(SnapshotInputs(
        models=[card("lab/bad", ["US", bad]), card("lab/good", ["US"])], sources=SOURCES),
        gate=False)
    index = load_built_snapshot(built, include_archive=True, source="origin build test")
    assert index.fact("lab/good", facet_id).value == ["US"]
    stored = index.fact("lab/bad", facet_id)
    assert stored.value is None and stored.state != "known"
