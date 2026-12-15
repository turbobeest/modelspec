"""Agent lookup budgets and the unchanged page/data-split boundary (MODEL-280)."""
from __future__ import annotations

import asyncio
import copy
import json
import math
import sys
from types import SimpleNamespace

import pytest

from api.worker.src.display_vocabulary import PAGE_SIZE, SECTIONS, lookup, lookup_model, model_response, starter_ids, trim
from decision.registry import default
from tests.test_decision_vocabulary import NA_FACTS, na_vocabulary, snapshot, vocabulary  # noqa: F401
from tests.test_decision_vocabulary import by_id as rows_by_id


def tokens(value):
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    try:
        import tiktoken
    except ImportError:
        return math.ceil(len(text) / 4)
    return len(tiktoken.get_encoding("cl100k_base").encode(text))


def _trim(source):
    registry = default()
    values = {f.id: ([True, False] if f.value_type.kind == "boolean" else sorted(registry.allowed_values(f) or ()))
              for f in registry.facets() if f.value_type.kind in {"enum", "boolean"}}
    return trim(source, model_ids=set(source["models"]), facet_values=values)


@pytest.fixture(scope="module")
def display(vocabulary):
    return _trim(vocabulary)


def test_trim_keeps_snapshot_date_without_catalogue_coverage(vocabulary, display, snapshot):
    assert vocabulary["coverage"]["as_of"] == snapshot.as_of.isoformat() == "2026-09-24"
    assert display.get("as_of") == "2026-09-24"
    assert "coverage" not in display
    for key in ("snapshot", "vocabulary_version", "contract_version"):
        assert display[key] == vocabulary[key]


@pytest.mark.parametrize("coverage", [{}, {"models": 123}, {"as_of": None, "models": 123}])
def test_trim_does_not_invent_an_absent_snapshot_date(coverage):
    display = trim({"coverage": coverage}, model_ids=set(), facet_values={})
    assert "as_of" not in display
    assert "coverage" not in display


@pytest.mark.parametrize("section", SECTIONS)
def test_every_compact_section_page_has_a_token_budget(section, vocabulary, display):
    for source in (vocabulary, display):
        offset = 0
        while True:
            result = lookup(source, section=section, offset=offset)
            envelope = {"origin": "https://api.modelspec.dev/v1/vocabulary?section=" + section,
                        "status": 200, "body": result[section]}
            assert tokens(envelope) <= 4000, (section, offset)
            if len(result[section]) < PAGE_SIZE:
                break
            offset += PAGE_SIZE


def test_starter_is_derived_from_all_40_template_specs(vocabulary):
    assert len(vocabulary["templates"]) == 40
    assert starter_ids(vocabulary) == [
        "model.class", "offering.cost_per_task", "model.lifecycle", "model.context_window",
        "offering.speed.throughput", "licence.commercial_use", "model.weights_openness",
        "offering.data.trains_on_customer_data", "offering.attestation.baa",
        "offering.data.zero_retention", "offering.region",
    ]
    assert 10 <= len(lookup(vocabulary)["starter"]) <= 15
    altered = copy.deepcopy(vocabulary)
    altered["templates"] = [{"spec": {"where": ["model.context_window >= 4000"]}}]
    assert starter_ids(altered) == ["model.context_window"]


def test_compact_facets_have_finite_allowed_values_even_without_observations(vocabulary):
    facet = next(f for f in vocabulary["facets"] if f["id"] == "model.weights_openness")
    assert "closed_weights" in facet["allowed_values"]
    empty = copy.deepcopy(vocabulary)
    empty["facets"] = [facet | {"known": 0, "values": []}]
    row = lookup(empty, section="facets")["facets"][0]
    assert row["allowed_values"] == facet["allowed_values"]
    assert set(row) == {"id", "label", "definition", "value_type", "allowed_values"}
    assert "\n" not in row["definition"]


def test_trim_keeps_which_way_is_better_on_number_facets_only(vocabulary, display):
    """MODEL-297: the page reads the trimmed bundle, so `better` must survive it."""
    assert len(display["facets"]) == len(vocabulary["facets"])
    for row, source in zip(display["facets"], vocabulary["facets"]):
        if source["value_type"] == "number":
            assert row["better"] == source["better"] == default().facet(row["id"]).better, row["id"]
        else:
            assert "better" not in row, row["id"]
    by_id = {row["id"]: row for row in display["facets"]}
    assert by_id["offering.price.input"]["better"] == "lower"
    compact = lookup(display, section="facets", ids=["offering.price.input", "model.class"])["facets"]
    assert {row["id"]: row.get("better") for row in compact} == {
        "offering.price.input": "lower", "model.class": None}
    priced = next(row for row in lookup(display, section="facets", search="input price")["facets"]
                  if row["id"] == "offering.price.input")
    assert priced["better"] == "lower"


def test_trim_compact_and_full_keep_the_classes_a_fact_does_not_apply_to(na_vocabulary):
    """MODEL-639: the page and agents read the pairs from the trimmed bundle and its lookups."""
    source = rows_by_id(na_vocabulary["facets"])
    public = _trim(na_vocabulary)
    trimmed = rows_by_id(public["facets"])
    named, unnamed = "feature.tool_calling", "model.context_window"
    assert trimmed[named]["not_applicable_to"] == source[named]["not_applicable_to"]
    assert len(trimmed[named]["not_applicable_to"]) == 2
    assert all("not_applicable_to" not in row
               for row in public["facets"] if row["id"] not in NA_FACTS)
    for detail in ("compact", "full"):
        found = lookup(public, section="facets", ids=[named, unnamed], detail=detail)
        rows = rows_by_id(found["facets"])
        assert rows[named]["not_applicable_to"] == source[named]["not_applicable_to"], detail
        assert "not_applicable_to" not in rows[unnamed], detail
    searched = rows_by_id(lookup(public, section="facets", search="tool calling")["facets"])
    assert searched[named]["not_applicable_to"] == source[named]["not_applicable_to"]


def test_compact_facet_pages_keep_their_budget_with_the_version_1_table(na_vocabulary):
    public = _trim(na_vocabulary)
    for source in (na_vocabulary, public):
        offset = 0
        while True:
            result = lookup(source, section="facets", offset=offset)
            envelope = {"origin": "https://api.modelspec.dev/v1/vocabulary?section=facets",
                        "status": 200, "body": result["facets"]}
            assert tokens(envelope) <= 4000, offset
            if len(result["facets"]) < PAGE_SIZE:
                break
            offset += PAGE_SIZE


def test_search_ids_intersection_full_detail_and_pages(display):
    source = {"facets": [
        {"id": "x", "label": "Long Context", "definition": "First sentence. More details.", "value_type": "number", "operators": [">="]},
        {"id": "model.context", "label": "Window", "value_type": "number"},
        {"id": "cost", "label": "Price", "value_type": "number"},
    ]}
    assert [row["id"] for row in lookup(source, section="facets", search="CONTEXT")["facets"]] == ["x", "model.context"]
    assert lookup(source, section="facets", search="CONTEXT", ids=["x", "cost"])["facets"] == [source["facets"][0]]
    assert lookup(source, section="facets", ids=["missing"])["facets"] == []
    assert lookup(source, section="facets", detail="full", limit=1)["facets"] == source["facets"]
    assert lookup(source, section="facets", limit=1, offset=1)["facets"] == [source["facets"][1]]
    assert lookup(source, section="facets", offset=3)["facets"] == []
    assert lookup(source, section="facets")["facets"][0]["definition"] == "First sentence."
    assert lookup({"models": {"lab/id": {"display_name": "Friendly Model", "lab": "lab"}}}, section="models", search="FRIENDLY")["models"] == {"lab/id": {"display_name": "Friendly Model"}}
    assert lookup({"models": {"lab/id": {"display_name": None}}}, section="models", search="NONE")["models"] == {}
    assert lookup({"providers": {"id": "Provider Name"}}, section="providers", search="NAME")["providers"] == {"id": "Provider Name"}


@pytest.mark.parametrize("scored", [1, 2, 3])
def test_full_and_compact_cannot_escape_trim_allowances(scored):
    source = {"facets": [{"id": "number", "value_type": "number", "known": 9, "range": {"min": 123.456, "max": 123.456}}],
              "models": {"lab/private": {"display_name": "Private", "price": 123.456, "score": 98.765}},
              "benchmarks": [{"id": "b", "models": scored, "range": {"min": 98.765, "max": 99.765}}]}
    public = trim(source, model_ids={"lab/private"}, facet_values={})
    for args in ({}, {"detail": "full"}, {"ids": ["b", "number", "lab/private"]}):
        for section in ("facets", "models", "benchmarks"):
            result = lookup(public, section=section, **args)[section]
            encoded = json.dumps(result)
            assert "123.456" not in encoded
            for forbidden in ('"known"', '"count"', '"models"', '"price"', '"score"'):
                assert forbidden not in encoded
            if section != "benchmarks" or scored < 3 or not args:
                assert "98.765" not in encoded
    assert lookup(public, section="benchmarks", detail="full")["benchmarks"] == public["benchmarks"]


def test_http_keeps_the_page_bytes_and_handles_optional_queries(
    monkeypatch, display, plan_availability_vocabulary,
):
    from tests.test_feedback import entry as entry_fixture, Request
    display = copy.deepcopy(display)
    display["estate"] = trim(plan_availability_vocabulary, model_ids=set(), facet_values={})["estate"]
    # Whitespace deliberately differs from the lookup serializer.
    raw = (json.dumps(display, indent=3) + "\n").encode()
    monkeypatch.setitem(sys.modules, "bundled_data", SimpleNamespace(read=lambda path: raw
                        if path == "/api/decision/vocabulary.json" else None))
    context = entry_fixture.__wrapped__()
    entry = next(context)
    worker = entry.Default()
    worker.env = SimpleNamespace()

    def fetch(query="", method="GET"):
        request = Request(method, headers={"Origin": "https://modelspec.dev"})
        request.url = "https://api.modelspec.dev/v1/vocabulary" + query
        return asyncio.run(worker.fetch(request))

    try:
        assert fetch().body == raw.decode()
        assert fetch("?detail=full&section=facets").json()["facets"] == display["facets"]
        assert fetch("?section=facets&search=CONTEXT").json()["facets"] == lookup(display, section="facets", search="CONTEXT")["facets"]
        selected = fetch("?section=facets&id=model.context_window&ids=model.class,missing&ids=model.class").json()["facets"]
        assert {row["id"] for row in selected} == {"model.context_window", "model.class"}
        availability = fetch("?section=estate&id=offering.subscription.availability").json()
        assert availability["estate"]["plan_facets"][0]["allowed_values"] == [
            "existing_subscribers_only", "open", "retired"]
        assert "unknown_ids" not in availability
        assert fetch("?section=estate&search=Claude+Pro").json()["estate"]["plans"] == [{
            "id": "anthropic/subscription/pro", "name": "Claude Pro",
            "availability": "existing_subscribers_only",
        }]
        assert fetch("?section=starter", "HEAD").body is None
        assert set(fetch("?section=starter").json()) == {"starter", "facets", "domains", "templates", "models", "estate", "next", "spec"}
        for query in ("?section=bad", "?detail=bad", "?limit=0", "?limit=21", "?offset=-1", "?offset=1.5"):
            response = fetch(query)
            assert response.status == 400
            assert response.json()["error"]["code"] == "invalid_request"
    finally:
        context.close()


def test_openapi_documents_query_lookup_without_changing_legacy_schema(monkeypatch):
    import yaml
    from api.worker import openapi
    monkeypatch.setenv("DATA_SPLIT_ENABLED", "true")
    doc = yaml.safe_load(openapi.render())
    operation = doc["paths"]["/v1/vocabulary"]["get"]
    assert {p["name"] for p in operation["parameters"] if p["in"] == "query"} == {
        "section", "search", "id", "ids", "detail", "offset", "limit", "model_id",
    }
    assert {p["name"] for p in operation["parameters"] if p["in"] == "header"} == {"X-ModelSpec-Visit-Token"}
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["facets", "domains", "templates", "models", "estate"]
    assert schema["properties"]["as_of"]["type"] == "string"
    assert schema["properties"]["as_of"]["format"] == "date"
    assert "as_of" not in schema["required"]
    model_op = doc["paths"]["/v1/models/{model_id}"]["get"]
    assert model_op["operationId"] == "getModel"
    assert model_op["x-modelspec-probe"] == "skip"
    assert {"200", "400", "401", "403", "404", "429", "502", "503"} <= set(model_op["responses"])
    model_schema = model_op["responses"]["200"]["content"]["application/json"]["schema"]
    assert model_schema["required"] == ["model_id", "model"]
    assert model_schema["properties"]["model"]["additionalProperties"] is False
    assert set(model_schema["properties"]["model"]["properties"]) == {"display_name"}


def test_single_model_lookup_trims_fields_and_validates_id():
    source = {
        "snapshot": "snap_0123456789abcdef",
        "as_of": "2026-09-24",
        "models": {
            "openai/gpt-5-6": {"display_name": "GPT-5.6", "price": 99.9, "score": 88.8},
            "lab/no-name": {"display_name": None, "secret": "hidden"},
        },
    }
    assert lookup_model(source, "openai/gpt-5-6") == {"models": {"openai/gpt-5-6": {"display_name": "GPT-5.6"}}}
    assert lookup_model(source, "lab/no-name") == {"models": {"lab/no-name": {"display_name": None}}}
    assert lookup_model(source, "openai/unknown-model") == {"models": {}}
    assert model_response(source, "openai/gpt-5-6") == {
        "model_id": "openai/gpt-5-6",
        "model": {"display_name": "GPT-5.6"},
        "snapshot": "snap_0123456789abcdef",
        "as_of": "2026-09-24",
    }
    assert model_response(source, "openai/unknown-model") is None
    for bad in ("", " ", "openai", "openai/", "/gpt-5-6", "OpenAI/gpt-5-6", "a/b/c", "a/../b", "a/b " + "x" * 130):
        with pytest.raises(ValueError):
            lookup_model(source, bad)


def test_http_single_model_vocabulary_and_rest_model_endpoint(monkeypatch, display):
    from tests.test_feedback import Request, entry as entry_fixture

    display = copy.deepcopy(display)
    first_id, first_row = next(iter(display["models"].items()))
    display["models"][first_id] = {**first_row, "price": 8675.309, "score": 99.5}
    raw = json.dumps(display).encode()
    monkeypatch.setitem(sys.modules, "bundled_data", SimpleNamespace(read=lambda path: raw
                        if path == "/api/decision/vocabulary.json" else None))
    context = entry_fixture.__wrapped__()
    entry = next(context)
    worker = entry.Default()
    worker.env = SimpleNamespace()

    def call(path, method="GET"):
        request = Request(method, headers={"Origin": "https://modelspec.dev"})
        request.url = "https://api.modelspec.dev" + path
        return asyncio.run(worker.fetch(request))

    try:
        full_size = len(call("/v1/vocabulary").body)
        # GET /v1/vocabulary?model_id=<id> returns ONLY the single trimmed model record.
        single = call(f"/v1/vocabulary?model_id={first_id}")
        assert single.status == 200
        assert single.json() == {"models": {first_id: {"display_name": first_row.get("display_name")}}}
        assert len(single.body) < full_size
        assert "8675.309" not in single.body and "99.5" not in single.body
        # Unknown model returns empty models dict.
        missing = call("/v1/vocabulary?model_id=lab/does-not-exist")
        assert missing.status == 200
        assert missing.json() == {"models": {}}
        # HEAD works without body.
        assert call(f"/v1/vocabulary?model_id={first_id}", "HEAD").body is None
        # Malformed / empty / repeated / combined queries return 400 invalid_request.
        for bad_query in (
            "?model_id=",
            "?model_id=not-a-model",
            "?model_id=a/../b",
            f"?model_id={first_id}&model_id={first_id}",
            f"?model_id={first_id}&section=models",
            f"?model_id={first_id}&search=gpt",
        ):
            bad = call("/v1/vocabulary" + bad_query)
            assert bad.status == 400, bad_query
            assert bad.json()["error"]["code"] == "invalid_request", bad_query

        # GET /v1/models/<id> returns RESTful single-model payload (raw and percent-encoded slash).
        for route in (f"/v1/models/{first_id}", f"/v1/models/{first_id.replace('/', '%2F')}"):
            rest = call(route)
            assert rest.status == 200, route
            body = rest.json()
            assert body["model_id"] == first_id
            assert body["model"] == {"display_name": first_row.get("display_name")}
            assert body["snapshot"] == display["snapshot"]
            assert body["as_of"] == display["as_of"]
            assert "8675.309" not in rest.body and "99.5" not in rest.body
        assert call(f"/v1/models/{first_id}", "HEAD").body is None
        assert call(f"/v1/models/{first_id}", "POST").status == 405
        # Unknown model on /v1/models/<id> returns 404 model_not_found.
        not_found = call("/v1/models/lab/does-not-exist")
        assert not_found.status == 404
        assert not_found.json()["error"]["code"] == "model_not_found"
        # Invalid or empty model_id on /v1/models and /v1/models/<id> returns 400 invalid_request.
        for bad_path in ("/v1/models", "/v1/models/", "/v1/models/not-a-model", "/v1/models/a/b/c", "/v1/models/a/.."):
            bad_rest = call(bad_path)
            assert bad_rest.status == 400, bad_path
            assert bad_rest.json()["error"]["code"] == "invalid_request", bad_path

        # Under ACCESS_ENFORCED=true, empty /v1/models and /v1/models/ must hit the auth gate (401), not 404.
        worker.env = SimpleNamespace(ACCESS_ENFORCED="true")
        for empty_path in ("/v1/models", "/v1/models/"):
            gated = call(empty_path)
            assert gated.status == 401, empty_path
            assert gated.json()["error"]["code"] == "missing_api_key", empty_path
    finally:
        context.close()


def test_lookup_caps_ids_and_tolerates_a_template_without_a_spec():
    vocabulary = {"facets": [{"id": "a", "label": "A"}], "templates": [{"id": "t"}]}
    assert starter_ids(vocabulary) == []
    with pytest.raises(ValueError):
        lookup(vocabulary, section="facets", ids=[str(i) for i in range(101)])
    assert lookup(vocabulary, section="facets", ids=["a", "a"])["facets"]


@pytest.fixture
def plan_availability_vocabulary():
    return {
        "estate": {
            "providers": [],
            "devices": [],
            "plans": [
                {"id": "anthropic/subscription/pro", "provider": "anthropic",
                 "name": "Claude Pro", "availability": "existing_subscribers_only",
                 "price": {"amount": 20, "currency": "USD", "period": "monthly"}},
                {"id": "openai/subscription/plus", "provider": "openai",
                 "name": "ChatGPT Plus"},
            ],
            "plan_facets": [{
                "id": "offering.subscription.availability",
                "name": "Subscription plan availability",
                "definition": "Whether new buyers can subscribe to this plan.",
                "value_type": "enum",
                "allowed_values": ["existing_subscribers_only", "open", "retired"],
                "addressable": False,
            }],
        },
    }


@pytest.mark.parametrize("section", ["estate", "starter"])
def test_subscription_availability_resolves_by_its_exact_estate_facet_id(
    plan_availability_vocabulary, section,
):
    result = lookup(plan_availability_vocabulary, section=section,
                    ids=["offering.subscription.availability"])

    assert result["estate"] == {
        "providers": [], "devices": [], "plans": [],
        "plan_facets": [{
            "id": "offering.subscription.availability",
            "name": "Subscription plan availability",
            "definition": "Whether new buyers can subscribe to this plan.",
            "value_type": "enum",
            "allowed_values": ["existing_subscribers_only", "open", "retired"],
            "addressable": False,
        }],
    }
    assert result["matches"] == [{
        "section": "estate", "id": "offering.subscription.availability",
        "matched": "id", "label": "Subscription plan availability",
    }]
    assert "unknown_ids" not in result


def test_trim_preserves_subscription_availability_without_other_plan_facts(
    plan_availability_vocabulary,
):
    display = trim(plan_availability_vocabulary, model_ids=set(), facet_values={})

    assert display["estate"] == {
        "providers": [], "devices": [],
        "plans": [
            {"id": "anthropic/subscription/pro", "provider": "anthropic",
             "name": "Claude Pro", "availability": "existing_subscribers_only"},
            {"id": "openai/subscription/plus", "provider": "openai",
             "name": "ChatGPT Plus"},
        ],
        "plan_facets": [{
            "id": "offering.subscription.availability",
            "name": "Subscription plan availability",
            "definition": "Whether new buyers can subscribe to this plan.",
            "value_type": "enum",
            "allowed_values": ["existing_subscribers_only", "open", "retired"],
            "addressable": False,
        }],
    }


def test_compact_estate_plan_search_discloses_only_known_availability(
    plan_availability_vocabulary,
):
    closed = lookup(plan_availability_vocabulary, section="estate", search="Claude Pro")
    unknown = lookup(plan_availability_vocabulary, section="estate", search="ChatGPT")

    assert closed["estate"]["plans"] == [{
        "id": "anthropic/subscription/pro", "name": "Claude Pro",
        "availability": "existing_subscribers_only",
    }]
    assert unknown["estate"]["plans"] == [{
        "id": "openai/subscription/plus", "name": "ChatGPT Plus",
    }]


def test_plain_compact_estate_lists_the_subscription_availability_facet(
    plan_availability_vocabulary,
):
    result = lookup(plan_availability_vocabulary, section="estate")

    assert result["estate"] == {
        "providers": [], "devices": [],
        "plan_facets": [{
            "id": "offering.subscription.availability",
            "name": "Subscription plan availability",
            "definition": "Whether new buyers can subscribe to this plan.",
            "value_type": "enum",
            "allowed_values": ["existing_subscribers_only", "open", "retired"],
            "addressable": False,
        }],
    }
