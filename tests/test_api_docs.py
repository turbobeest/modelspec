"""MODEL-72: the API reference and the OpenAPI spec cannot drift from the Worker.

Documentation rots silently, so nothing here reads the prose for plausibility.
Every assertion is between a document and the implementation:

* `api/worker/openapi.yaml` must be exactly what `api/worker/openapi.py`
  generates from `rank_service`, `policy_service`, `entry.py` and the scorer —
  so a field added to a response, a new enum value or a new refusal fails the
  build until the spec is regenerated;
* the spec's operations must be exactly the endpoints `entry.py` routes;
* every `error.code` each endpoint can emit must appear in its reference
  (`docs/api.md` for rank, `docs/api-policy-check.md` for policy-check) with a
  stated fix, and every `HTTP_*` status with it;
* the requests in the spec must be ones the parsers accept and the endpoints
  answer with a 200, and the worked responses pasted in the references must
  validate against the spec — they are real captures, not illustrations;
* the policy verdicts are a tagged union in the spec: a check or row carrying a
  sibling variant's key is invalid, which is what stops a spec-driven client
  reading `undetermined` as a pass;
* the quotas in the reference must be the numbers in `tiers.json`, and what the
  references say about keys must match the deployed switch: the access gate is
  wired with `ACCESS_ENFORCED` on, so machine data requests need a key. The free
  decide page uses its verified visit token. The tests fail if the switch or the key store binding changes,
  which is the day the references have to change;
* the neutrality commitment (MODEL-70) is live as data and linked; the terms,
  privacy statement and commitment were adopted on 2026-09-19 and are linked as
  in force. Each of those flips a test the day it stops being true.

The live endpoint is exercised by `api/worker/openapi.py --probe`, which CI runs
after a deploy. It is opt-in here (`MODELSPEC_LIVE_API=1`) so the suite needs no
network.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import itertools
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from api.ranking.engine import (  # noqa: E402
    CLOUD_PLATFORMS,
    LOCAL_PLATFORMS,
    PROVIDER_PLATFORMS,
    USE_CASE_PROFILES,
)

REFERENCE = REPO_ROOT / "docs" / "api.md"
POLICY_REFERENCE = REPO_ROOT / "docs" / "api-policy-check.md"
DECIDE_REFERENCE = REPO_ROOT / "docs" / "decide-api.md"
SPEC_PATH = REPO_ROOT / "api" / "worker" / "openapi.yaml"
TIERS_PATH = REPO_ROOT / "api" / "worker" / "tiers.json"
ENTRY = REPO_ROOT / "api" / "worker" / "src" / "entry.py"

#: The reference's own budget, from the ticket. Fenced blocks are the worked
#: example and the OpenAPI document, which the ticket excludes. It applies per
#: reference: one endpoint's reference did not fit twice in 800 words, so
#: policy-check has its own page under the same budget rather than an
#: overrun one (MODEL-72, after MODEL-80 landed).
WORD_BUDGET = 800
REFERENCES = (REFERENCE, POLICY_REFERENCE)


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generator = _load(REPO_ROOT / "api" / "worker" / "openapi.py", "modelspec_openapi_generator")
service = generator.service
policy = generator.policy
decide = generator.decide_service


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    return yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))


def test_generator_prefers_repository_packages_to_the_vendored_subset() -> None:
    """The generated src/pipeline package does not contain build-only modules."""
    source = (REPO_ROOT / "api" / "worker" / "openapi.py").read_text(encoding="utf-8")
    assert "for path in (str(SRC), str(REPO_ROOT)):" in source


@pytest.fixture(scope="module")
def reference() -> str:
    return REFERENCE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def policy_reference() -> str:
    return POLICY_REFERENCE.read_text(encoding="utf-8")


def _statuses(module: Any, floor: int = 0) -> set[int]:
    return {value for name, value in vars(module).items()
            if name.startswith("HTTP_") and isinstance(value, int) and value >= floor}


def _worked_response(text: str) -> dict[str, Any]:
    import json

    blocks = re.findall(r"```json\n(.*?)```", text, flags=re.S)
    assert blocks, "the reference has no worked response"
    return json.loads(blocks[0])


def _prose(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.S)


def _error_table(text: str) -> dict[str, str]:
    """`error.code -> the stated fix`, read out of the reference's own table."""
    fixes: dict[str, str] = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 4 or not cells[0].isdigit():
            continue
        code = cells[1].strip("`*")
        fixes[code] = cells[3]
    return fixes


# ── the spec is generated, not maintained ────────────────────────────────────

def test_the_committed_spec_is_what_the_implementation_generates() -> None:
    """The one assertion that makes every other document trustworthy."""
    assert SPEC_PATH.read_text(encoding="utf-8") == generator.render(), (
        "api/worker/openapi.yaml no longer matches the implementation. Run "
        "`python api/worker/openapi.py` and commit the result.")


def test_schema_compaction_preserves_validation_and_fields_named_title() -> None:
    from jsonschema import Draft202012Validator

    source_schema = {
        "type": "object", "title": "Generated source record",
        "description": "A cited source with a bounded score.",
        "additionalProperties": False, "required": ["title", "score"],
        "properties": {
            "title": {"type": "string", "title": "Publication title", "minLength": 1,
                      "description": "The source publication title."},
            "score": {"type": "integer", "title": "Score", "minimum": 1, "maximum": 4},
            "mode": {"type": "string", "title": "Mode", "enum": ["summary", "full"],
                     "default": "summary"},
            "note": {"title": "Optional note", "default": None,
                     "anyOf": [{"type": "string"}, {"type": "null"}]},
        },
    }
    document = {"paths": {}, "components": {"schemas": {"SourceRecord": copy.deepcopy(source_schema)}}}
    compacted = generator.compact_schemas(document)["components"]["schemas"]["SourceRecord"]
    assert "title" not in compacted
    assert compacted["description"] == "A cited source with a bounded score."
    assert compacted["properties"] == {
        "title": {"type": "string", "minLength": 1, "description": "The source publication title."},
        "score": {"type": "integer", "minimum": 1, "maximum": 4},
        "mode": {"type": "string", "enum": ["summary", "full"], "default": "summary"},
        "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    }
    for schema in (source_schema, compacted):
        validator = Draft202012Validator(schema)
        for value, accepted in [
            ({"title": "Source", "score": 1}, True),
            ({"title": "Source", "score": 4, "mode": "full", "note": None}, True),
            ({}, False),
            ({"title": "", "score": 2}, False),
            ({"title": "Source", "score": 0}, False),
            ({"title": "Source", "score": 5}, False),
            ({"title": "Source", "score": True}, False),
            ({"title": "Source", "score": 2, "mode": "unknown"}, False),
            ({"title": "Source", "score": 2, "unexpected": 1}, False),
        ]:
            assert validator.is_valid(value) is accepted, value


@pytest.mark.parametrize("rail_on", [False, True])
@pytest.mark.parametrize("human_gate_on", [False, True])
@pytest.mark.parametrize("endpoint", ["decide", "compare-models"])
def test_openapi_keeps_machine_credit_refusals_without_advertising_a_disabled_rail(
        monkeypatch: pytest.MonkeyPatch, rail_on: bool, human_gate_on: bool,
        endpoint: str) -> None:
    variables = {**generator.production_vars(REPO_ROOT),
                 "HUMAN_GATE_ENABLED": str(human_gate_on).lower()}
    monkeypatch.setattr(generator, "production_vars", lambda root: variables)
    monkeypatch.setattr(generator, "x402_enabled", lambda: rail_on)
    text = generator.render()
    spec = yaml.safe_load(text)
    assert ("x-modelspec-x402" in spec) is rail_on
    if not rail_on:
        assert re.search(r"\bx402\b", text, re.I) is None
        assert "402" not in spec["paths"]["/v1/rank"]["post"]["responses"]
    responses = spec["paths"][f"/v1/{endpoint}"]["post"]["responses"]
    assert ("402" in responses) is (rail_on or human_gate_on)
    if human_gate_on:
        schema = responses["402"]["content"]["application/json"]["schema"]
        for snapshot in (None, "snap_fixture"):
            _, body = decide.error_response("payment_required", "Remaining credits required.",
                                             status=402, snapshot_id=snapshot, endpoint=endpoint)
            assert generator._validate(body, schema, spec) == []


def test_decide_response_description_uses_the_bounded_version(monkeypatch) -> None:
    monkeypatch.setattr(generator.decide_service.contract, "BOUNDED_VERSION", "7.9")
    description = generator.build_spec()["paths"]["/v1/decide"]["post"]["responses"]["200"]["description"]
    assert description == (
        "A decision pinned to the snapshot that produced it: a complete "
        "Decision (contract_version 3.0), with optional "
        "top[].hardware_estimates and unknown_facets; or, when the request sends "
        "fields, evidence_for or router_config, the separate bounded representation "
        "(representation: bounded, bounded_version 7.9, no contract_version)."
    )


def test_every_local_discriminator_mapping_resolves(spec: dict[str, Any]) -> None:
    def mappings(value: Any):
        if isinstance(value, dict):
            discriminator = value.get("discriminator")
            if isinstance(discriminator, dict):
                yield from (discriminator.get("mapping") or {}).values()
            for child in value.values():
                yield from mappings(child)
        elif isinstance(value, list):
            for child in value:
                yield from mappings(child)

    def resolve(pointer: str) -> Any:
        value: Any = spec
        for token in pointer.removeprefix("#/").split("/"):
            value = value[token.replace("~1", "/").replace("~0", "~")]
        return value

    dangling = []
    for pointer in mappings(spec):
        if not isinstance(pointer, str) or not pointer.startswith("#/"):
            continue
        try:
            resolve(pointer)
        except (KeyError, TypeError):
            dangling.append(pointer)

    assert dangling == []


def test_payment_required_schema_requires_the_canonical_terms_url(
        spec: dict[str, Any]) -> None:
    from api.ranking.engine import neutrality_commitment

    error = spec["components"]["schemas"]["PaymentRequired"]["properties"]["error"]
    assert "terms_url" in error["required"]
    assert error["properties"]["terms_url"]["type"] == "string"
    assert neutrality_commitment()["terms_url"] == "https://modelspec.dev/legal/terms/"


@pytest.mark.parametrize("offer_packs", [False, True])
def test_payment_required_always_links_terms_before_payment(offer_packs: bool) -> None:
    config = generator.x402.Config(
        enabled=True,
        mainnet=False,
        network=generator.x402.NETWORK_BASE_SEPOLIA,
        asset=generator.x402._norm_addr(generator.x402.USDC_BASE_SEPOLIA),
        pay_to="0x209693bc6afc0c5328ba36faf03c514ef312287c",
        price_atomic=20_000,
        facilitator_url=generator.x402.DEFAULT_ORIGIN,
        resource_origin="https://api.modelspec.dev",
        packs=generator.x402.packs_from_policy(generator.access_config.load_policy()),
        terms_url="",
    )
    body = generator.x402.payment_required_body(
        config, {}, "https://api.modelspec.dev/v1/decide", offer_packs=offer_packs)

    assert body["error"]["terms_url"] == "https://modelspec.dev/legal/terms/"
    assert body["error"]["how_to_pay"].endswith(
        "Paying accepts the terms at https://modelspec.dev/legal/terms/.")


def test_payment_required_schema_accepts_keyed_and_keyless_offers(
        spec: dict[str, Any]) -> None:
    schema = spec["components"]["schemas"]["PaymentRequired"]
    price_schema = schema["properties"]["error"]["properties"]["price"]
    assert {"placeholder", "placeholder_note"} <= set(price_schema["required"])
    config = generator.x402.Config(
        enabled=True,
        mainnet=False,
        network=generator.x402.NETWORK_BASE_SEPOLIA,
        asset=generator.x402._norm_addr(generator.x402.USDC_BASE_SEPOLIA),
        pay_to="0x209693bc6afc0c5328ba36faf03c514ef312287c",
        price_atomic=20_000,
        facilitator_url=generator.x402.DEFAULT_ORIGIN,
        resource_origin="https://api.modelspec.dev",
        packs=generator.x402.packs_from_policy(generator.access_config.load_policy()),
    )
    envelope = {"schema_version": "1.0", "service_commit": "test"}
    keyed = generator.x402.payment_required_body(
        config, envelope, "https://api.modelspec.dev/v1/decide",
        offer_packs=True,
    )
    keyless = generator.x402.payment_required_body(
        config, envelope, "https://api.modelspec.dev/v1/decide",
        offer_packs=False, units=2,
    )

    assert generator._validate(keyed, schema, spec) == []
    assert generator._validate(keyless, schema, spec) == []


def test_the_spec_describes_exactly_the_endpoints_the_worker_routes(spec: dict[str, Any]) -> None:
    """Read from `entry.ACCEPTED_ENDPOINTS`, the list every 404 names back."""
    import ast

    tree = ast.parse(ENTRY.read_text(encoding="utf-8"))
    routed = next(
        {elt.value for elt in node.value.elts}
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "ACCEPTED_ENDPOINTS")
    # MODEL-292: /v1/visit-token is routed (and documented) only while the
    # production VISIT_GATE_ENABLED flag is on.
    from pipeline.worker_flags import OFF_VALUES, production_vars
    if str(production_vars(ENTRY.parents[3]).get("VISIT_GATE_ENABLED", "false")).strip().lower() not in OFF_VALUES:
        routed = routed | {"POST /v1/visit-token"}
    described = {f"{method.upper()} {path}"
                 for path, operations in spec["paths"].items() for method in operations}
    assert described == routed, (
        f"entry.py routes {sorted(routed)}; the spec describes {sorted(described)}")
    assert spec["openapi"].startswith("3.")
    assert spec["servers"][0]["url"] == "https://api.modelspec.dev"
    assert spec["info"]["version"] == service.SCHEMA_VERSION == policy.SCHEMA_VERSION


def test_the_request_vocabulary_is_the_engines(spec: dict[str, Any]) -> None:
    properties = spec["components"]["schemas"]["RankRequest"]["properties"]
    assert properties["use_case"]["enum"] == sorted(USE_CASE_PROFILES)
    environment = properties["environment"]["properties"]
    assert environment["hosting"]["enum"] == [*sorted(service.HOSTING_MODES), None]
    assert environment["runtime"]["enum"] == [
        *sorted(LOCAL_PLATFORMS | CLOUD_PLATFORMS | PROVIDER_PLATFORMS), None]
    assert properties["limit"]["maximum"] == service.MAX_LIMIT
    assert spec["info"]["x-max-request-bytes"] == {
        "/v1/rank": service.MAX_BODY_BYTES,
        "/v1/decide": decide.MAX_BODY_BYTES,
        "/v1/compare": decide.MAX_BODY_BYTES,
        "/v1/compare-models": decide.MAX_BODY_BYTES,
        "/v1/hardware-fit": decide.MAX_BODY_BYTES,
        "/v1/policy-check": policy.MAX_BODY_BYTES,
        "/v1/signals": generator.signals.MAX_BODY_BYTES,
        "/v1/signals/discovered": generator.signals.MAX_BODY_BYTES,
        "/v1/feedback": generator.feedback.MAX_BODY_BYTES,
        "/v1/outcomes": generator.outcomes.MAX_BODY_BYTES,
    }


def test_hardware_fit_documents_its_separate_keyed_contract(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/v1/hardware-fit"]["post"]
    assert operation["security"] == [{"bearer": []}, {"apiKey": []}]
    assert "decide.full" in operation["description"]
    assert set(operation["responses"]) >= {"200", "400", "401", "403", "409", "413", "429", "500", "502", "503"}
    request = spec["components"]["schemas"]["HardwareFitRequest"]
    assert request["additionalProperties"] is False
    assert set(request["properties"]) == {
        "model", "sku", "device_count", "memory", "runtime", "quantisation", "batch", "context",
    }
    response = spec["components"]["schemas"]["HardwareFitResponse"]
    assert response["discriminator"]["propertyName"] == "status"
    assert set(response["discriminator"]["mapping"]) == {"measured", "estimated", "undetermined"}
    assert generator._validate({"model": "lab/example"}, request, spec) == []
    assert generator._validate({"model": "lab/example", "device_count": True}, request, spec)


@pytest.mark.parametrize("assessment", ["measured", "estimated", "undetermined"])
def test_hardware_fit_schema_accepts_real_answers_and_forbids_estimates_claiming_fit(
    spec: dict[str, Any], assessment: str
) -> None:
    from jsonschema import Draft202012Validator
    from decision.hardware_fit import check
    from tests.test_hardware_fit import REQUEST, fixture_snapshot, hardware_fit_record

    records = [] if assessment == "undetermined" else [hardware_fit_record(assessment)]
    status, body = check(REQUEST, fixture_snapshot(records))
    assert status == 200
    response = spec["components"]["schemas"]["HardwareFitResponse"]
    validator = Draft202012Validator({**response, "components": spec["components"]})
    assert validator.is_valid(body), list(validator.iter_errors(body))
    if assessment == "estimated":
        assert not validator.is_valid({**body, "fits": True})
        assert not validator.is_valid({**body, "measured_fit": True})
        assert not validator.is_valid({**body, "estimated_fit": True})


def test_hardware_fit_openapi_stays_keyed_when_enforcement_is_disabled(monkeypatch) -> None:
    monkeypatch.setattr(generator, "access_enforced", lambda: False)
    spec = generator.build_spec()
    assert {} in spec["security"]
    assert spec["paths"]["/v1/hardware-fit"]["post"]["security"] == [
        {"bearer": []}, {"apiKey": []},
    ]


def test_signal_operations_are_documented_as_authenticated_automation(
        spec: dict[str, Any]) -> None:
    intake = spec["paths"]["/v1/signals"]["post"]
    pending = spec["paths"]["/v1/signals/pending"]["get"]
    acknowledge = spec["paths"]["/v1/signals/ack"]["post"]
    discovered = spec["paths"]["/v1/signals/discovered"]["post"]
    assert intake["security"] == [{"signalHmac": []}]
    assert pending["security"] == acknowledge["security"] == discovered["security"] == [
        {"signalReadKey": []}
    ]
    assert {intake["x-modelspec-probe"], pending["x-modelspec-probe"],
            acknowledge["x-modelspec-probe"], discovered["x-modelspec-probe"]} == {"skip"}
    signal = spec["components"]["schemas"]["ReleaseSignal"]
    assert signal["additionalProperties"] is False
    assert set(signal["required"]) == {
        "model_name", "provider", "first_seen_url", "timestamp", "confidence", "signal_id",
    }


def test_the_policy_request_vocabulary_is_the_parsers(spec: dict[str, Any]) -> None:
    from pipeline.policy_export import platform_classes

    properties = spec["components"]["schemas"]["PolicyCheckRequest"]["properties"]
    assert properties["verdicts"]["items"]["enum"] == list(policy.VERDICTS)
    assert properties["platforms"]["items"]["enum"] == platform_classes()["all"]
    assert properties["limit"]["maximum"] == policy.MAX_LIMIT
    assert properties["limit"]["default"] == policy.DEFAULT_LIMIT
    assert properties["models"]["maxItems"] == policy.MAX_NAMED_MODELS
    accepted = generator._reject_unknown_sets()
    assert sorted(properties) == accepted["top-level"]
    assert sorted(properties["policy"]["properties"]) == accepted["policy"]


def test_every_status_the_worker_can_return_is_in_the_spec(spec: dict[str, Any]) -> None:
    rank = set(spec["paths"]["/v1/rank"]["post"]["responses"])
    rank |= set(spec["paths"]["/v1/health"]["get"]["responses"])
    missing = {str(s) for s in _statuses(service)} - rank
    assert missing == set(), f"the rank Worker has a status the spec does not describe: {missing}"

    checked = set(spec["paths"]["/v1/policy-check"]["post"]["responses"])
    missing = {str(s) for s in _statuses(policy)} - checked
    assert missing == set(), f"policy-check has a status the spec does not describe: {missing}"


# ── the documented request works ─────────────────────────────────────────────

def test_the_spec_example_is_a_request_the_endpoint_answers(spec: dict[str, Any]) -> None:
    """Built from the spec alone, and answered by the real code with a 200."""
    content = spec["paths"]["/v1/rank"]["post"]["requestBody"]["content"]["application/json"]
    example = generator._example_from_schema(content, spec)
    assert example == content["example"], "the spec's example is not what the spec describes"

    status, body = service.rank(example, generator._export(), generator._HARDWARE,
                                "0" * 40, "https://modelspec.dev")
    assert status == service.HTTP_OK, body
    assert body["result"], "the documented example returned an empty shortlist"

    problems = generator._validate(body, spec["components"]["schemas"]["RankResponse"], spec)
    assert problems == [], problems


def test_comparison_result_schema_rejects_missing_and_malformed_fields(
        spec: dict[str, Any]) -> None:
    schema = spec["components"]["schemas"]["ComparisonResponse"]
    for response in generator._comparison_responses():
        assert generator._validate(response, schema, spec) == []

    valid = {
        "contract_version": generator.decide_service.contract.CONTRACT_VERSION,
        "endpoint": "compare",
        "snapshot": "snap_new",
        "compare_to": "snap_old",
        "result": {
            "changed": False,
            "snapshot": {
                "old": {"id": "snap_old", "as_of": "2026-09-26"},
                "new": {"id": "snap_new", "as_of": "2026-09-27"},
            },
            "status": {"old": "answered", "new": "answered"},
            "counts": {
                "entered": 0,
                "left": 0,
                "rank_changed": 0,
                "may_qualify_changed": 0,
                "models_changed": 0,
            },
            "models": [],
            "spec_snapshot_ignored": False,
        },
    }
    assert generator._validate(valid, schema, spec) == []

    missing = copy.deepcopy(valid)
    del missing["result"]["counts"]
    malformed = copy.deepcopy(valid)
    malformed["result"]["models"] = "not an array"
    nonsense = copy.deepcopy(valid)
    nonsense["result"] = {"nonsense": 1}

    assert generator._validate(missing, schema, spec)
    assert generator._validate(malformed, schema, spec)
    assert generator._validate(nonsense, schema, spec)


def test_named_model_comparison_documents_bounded_keyed_facts(
        spec: dict[str, Any]) -> None:
    from jsonschema import Draft202012Validator

    operation = spec["paths"]["/v1/compare-models"]["post"]
    assert operation["security"] == [{"bearer": []}, {"apiKey": []}]
    assert "409" in operation["responses"]
    assert any(parameter["name"] == "X-ModelSpec-Snapshot"
               for parameter in operation["parameters"])
    content = operation["requestBody"]["content"]["application/json"]
    request_schema = generator._resolve(content["schema"], spec)
    validator = Draft202012Validator({**request_schema, "components": spec["components"]})
    assert validator.is_valid({"models": ["lab/a", "lab/b"]})
    for models in (["lab/a"], ["lab/a", "lab/b", "lab/c", "lab/d", "lab/e"],
                   ["lab/a", "lab/a"], ["not-an-id", "lab/b"]):
        assert not validator.is_valid({"models": models})
    assert not validator.is_valid({"models": ["lab/a", "lab/b"], "spec": {}})
    response = operation["responses"]["200"]
    assert response["x-max-response-bytes"] <= 14_000
    assert "caller order" in response["description"]
    assert "rank" in response["description"]
    for name in ("DecisionModelComparison", "ModelComparisonRequestRefused",
                 "ModelComparisonSnapshotUnavailable", "ModelComparisonAccessRefused"):
        schema = spec["components"]["schemas"][name]
        assert "comparison_version" in schema["properties"]
        assert "contract_version" not in schema["properties"]
        version = generator._resolve(schema["properties"]["comparison_version"], spec)
        assert version.get("const", version.get("enum")) in ("2.0", ["2.0"])


def test_comparison_schema_accepts_every_facet_value_and_sparse_offering(
        spec: dict[str, Any]) -> None:
    """The schema describes contract values, not only the generator's examples."""
    contract = generator.decide_service.contract
    #: A compared fact that does not apply: its sentence in place of the value (3.0).
    not_applicable = object()
    reason = "this kind of model returns vectors or scores, not generated text"
    old_values = [False, 1, 1.5, date(2026, 9, 26), "old", ["old"], None, "old", not_applicable]
    new_values = [True, 2, 2.5, date(2026, 9, 27), "new", ["new"], "known", not_applicable, "new"]

    def decision(snapshot: str, value: Any, cost: Any = None):
        offering = contract.OfferingRef(model="lab/value")
        shown = (contract.CandidateValues(offering=offering, not_applicable_facets=[
            contract.NotApplicableFacet(facet="model.test", reason=reason),
        ]) if value is not_applicable else contract.CandidateValues(offering=offering, facts=[
            contract.ShownFact(facet="model.test", value=value),
        ]))
        contributions = [] if cost is None else [
            contract.Contribution(dimension="-offering.cost_per_task", value=0.0,
                                  not_applicable_reason=reason)
            if cost is not_applicable else
            contract.Contribution(dimension="-offering.cost_per_task", value=1.0,
                                  raw_value=cost, unit="usd_per_task",
                                  records=["lab/value#price"])
        ]
        return contract.Decision(
            decision_id="dec_" + snapshot.removeprefix("snap_")[:24],
            snapshot=snapshot,
            spec_hash="sha256:" + "1" * 64,
            explain="full",
            status="answered",
            results=[contract.Result(rank=1, offering=offering, contributions=contributions)],
            top=[shown],
        )

    old_snapshot = "snap_" + "a" * 64
    new_snapshot = "snap_" + "b" * 64
    schema = spec["components"]["schemas"]["ComparisonResponse"]
    cases = [(decision(old_snapshot, old_value), decision(new_snapshot, new_value))
             for old_value, new_value in zip(old_values, new_values, strict=True)]
    cases += [(decision(old_snapshot, "same", old_cost), decision(new_snapshot, "same", new_cost))
              for old_cost, new_cost in ((0.1, not_applicable), (not_applicable, 0.2))]
    sides = []
    for old_decision, new_decision in cases:
        result = generator.decide_service.compare_decisions(old_decision, new_decision)
        result["spec_snapshot_ignored"] = False
        response = {
            "contract_version": contract.CONTRACT_VERSION,
            "endpoint": "compare",
            "snapshot": new_snapshot,
            "compare_to": old_snapshot,
            "result": result,
        }
        serialized = json.loads(json.dumps(response, default=str))

        assert serialized["result"]["models"][0]["values"][0]["offering"] == {
            "model": "lab/value", "provider": None, "region": None, "tier": None,
        }
        assert generator._validate(serialized, schema, spec) == []
        sides += [(change["kind"], side) for change in serialized["result"]["models"][0]["values"]
                  for side in (change["old"], change["new"]) if "not_applicable_reason" in side]
    assert sides == [(kind, {"not_applicable_reason": reason})
                     for kind in ("facet", "facet", "cost_per_task", "cost_per_task")]


def test_decision_and_comparison_refusals_keep_endpoint_contracts_separate(
        spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    assert schemas["DecisionRequestRefused"]["properties"]["endpoint"]["enum"] == [
        "decide"
    ]
    assert schemas["DecisionSnapshotUnavailable"]["properties"]["endpoint"]["enum"] == [
        "decide"
    ]
    assert schemas["ComparisonRequestRefused"]["properties"]["endpoint"]["enum"] == [
        "compare"
    ]
    assert schemas["ComparisonSnapshotUnavailable"]["properties"]["endpoint"]["enum"] == [
        "compare"
    ]
    decision_codes = schemas["DecisionRequestRefused"]["properties"]["error"][
        "properties"
    ]["code"]["enum"]
    assert decision_codes == [
        "invalid_request",
        "invalid_spec",
        "origin_not_allowed",
        "payload_too_large",
        "snapshot_changed",
        "snapshot_not_loaded",
        "snapshot_refused",
        "snapshot_unavailable",
    ]
    decision_error = schemas["DecisionRequestRefused"]["properties"]["error"]["properties"]
    assert decision_error["recovery"]["maxItems"] == 5
    assert decision_error["recovery_omitted"]["minimum"] == 0
    for name in ("ComparisonRequestRefused", "HumanGateRefused"):
        error_properties = schemas[name]["properties"]["error"]["properties"]
        assert "recovery" not in error_properties
        assert "recovery_omitted" not in error_properties

    responses = spec["paths"]["/v1/compare"]["post"]["responses"]
    assert responses["400"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ComparisonRequestRefused"
    }


def test_the_policy_example_is_a_request_the_endpoint_answers(spec: dict[str, Any]) -> None:
    content = spec["paths"]["/v1/policy-check"]["post"]["requestBody"]["content"][
        "application/json"]
    example = generator._example_from_schema(content, spec)
    assert example == content["example"]
    assert generator._validate(example, content["schema"], spec) == []

    status, body = generator._policy_answer(example)
    assert status == policy.HTTP_OK, body
    assert body["determinations"]["entitlement"] == policy.ENTITLEMENT_PUBLIC
    problems = generator._validate(
        body, spec["components"]["schemas"]["PolicyCheckResponse"], spec)
    assert problems == [], problems


def test_both_worked_responses_validate_against_the_spec(
        spec: dict[str, Any], reference: str, policy_reference: str) -> None:
    """The pasted responses are real captures, so they must be bodies the spec accepts."""
    schemas = spec["components"]["schemas"]
    rank = _worked_response(reference)
    assert rank["schema_version"] == service.SCHEMA_VERSION
    assert generator._validate(rank, schemas["RankResponse"], spec) == []

    checked = _worked_response(policy_reference)
    assert checked["endpoint"] == "policy-check"
    assert generator._validate(checked, schemas["PolicyCheckResponse"], spec) == []


def test_the_spec_will_not_let_undetermined_pass_for_a_pass(spec: dict[str, Any]) -> None:
    """The tagged union holds in the spec, not only in the prose."""
    import copy

    status, body = generator._policy_answer(generator._FULL_POLICY_REQUEST, paid=True)
    assert status == policy.HTTP_OK
    rows = {row["verdict"]: row for row in body["result"]}
    assert set(rows) == set(policy.VERDICTS), "the fixtures must produce every verdict"
    row_schema = {"$ref": "#/components/schemas/PolicyRow"}
    for row in rows.values():
        assert generator._validate(row, row_schema, spec) == []

    smuggled = copy.deepcopy(rows["undetermined"])
    check = next(c for c in smuggled["checks"] if c["state"] == "undetermined")
    check["satisfied"] = {}
    assert generator._validate(smuggled, row_schema, spec), (
        "an undetermined check carrying a `satisfied` key validated")

    relabelled = copy.deepcopy(rows["fail"])
    relabelled["passed"] = {"constraints": [], "conditions": []}
    assert generator._validate(relabelled, row_schema, spec), (
        "a failed row carrying a `passed` key validated")


def test_no_snapshot_response_documents_retry_after(spec: dict[str, Any]) -> None:
    unavailable = spec["paths"]["/v1/decide"]["post"]["responses"]["503"]
    assert "Retry-After" in unavailable["headers"]
    assert unavailable["headers"]["Retry-After"]["schema"]["minimum"] == 1


# ── every error, with its fix ────────────────────────────────────────────────

def _codes_of(*modules: str) -> set[str]:
    import ast

    codes: set[str] = set()
    for name in modules:
        tree = ast.parse((ENTRY.parent / f"{name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            call_name = (
                node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                else ""
            )
            if (isinstance(node, ast.Call)
                    and call_name in {"RequestError", "error_response"}
                    and node.args and isinstance(node.args[0], ast.Constant)):
                codes.add(node.args[0].value)
            if isinstance(node, ast.Dict):
                codes |= {v.value for k, v in zip(node.keys, node.values)
                          if isinstance(k, ast.Constant) and k.value in {"code", "error"}
                          and isinstance(v, ast.Constant) and isinstance(v.value, str)}
    return codes


def test_every_error_code_the_worker_emits_has_a_documented_fix(
        reference: str, policy_reference: str) -> None:
    assert _codes_of(
        "rank_service", "decide_service", "policy_service", *generator.WORKER_ENTRY_MODULES
    ) | set(generator.human_error_codes()) == generator.source_error_codes()
    decide_transport = {
        "no_snapshot", "origin_not_allowed", "snapshot_refused", "snapshot_unavailable"
    }
    transport = set(generator.entry_error_codes()) - decide_transport
    for text, name, modules in ((reference, "docs/api.md", ("rank_service",)),
                                (policy_reference, "docs/api-policy-check.md",
                                 ("policy_service",))):
        fixes = _error_table(text)
        missing = sorted((_codes_of(*modules) | transport) - set(fixes))
        assert missing == [], f"{name} does not tell a caller what to do about: {missing}"
        for code, fix in fixes.items():
            assert len(fix.split()) >= 3, f"{name}: {code} has no usable fix: {fix!r}"

    decide_fixes = _error_table(DECIDE_REFERENCE.read_text(encoding="utf-8"))
    decide_codes = _codes_of("decide_service") | {
        "invalid_request", "payload_too_large", *decide_transport, *generator.human_error_codes(),
    }
    missing = sorted(decide_codes - set(decide_fixes))
    assert missing == [], f"docs/decide-api.md has no fix for: {missing}"


def test_comparison_snapshot_unavailable_is_advertised(spec: dict[str, Any]) -> None:
    assert "comparison_snapshot_unavailable" in spec["info"]["x-error-codes"]


def test_every_refusal_status_is_documented(reference: str, policy_reference: str) -> None:
    for text, module in ((reference, service), (policy_reference, policy)):
        statuses = {int(line.strip().strip("|").split("|")[0].strip())
                    for line in text.splitlines()
                    if line.strip().startswith("| 4") or line.strip().startswith("| 5")}
        emitted = _statuses(module, 400)
        assert emitted <= statuses, f"undocumented status(es): {sorted(emitted - statuses)}"


def test_the_policy_reference_states_the_parsers_limits(policy_reference: str) -> None:
    assert str(policy.MAX_BODY_BYTES) in policy_reference
    assert f"0–{policy.MAX_LIMIT}, default {policy.DEFAULT_LIMIT}" in policy_reference
    for why in policy.WHY:
        assert f"`{why}`" in policy_reference, f"undetermined.why={why} is not explained"


def test_a_no_match_names_the_constraint_to_relax(reference: str) -> None:
    """The 422 the reference promises is the 422 the endpoint produces."""
    status, body = service.rank(
        {"use_case": "coding", "constraints": {"max_cost_per_million_input_tokens": 0.0}},
        generator._export(), generator._HARDWARE, "0" * 40, "https://modelspec.dev")
    assert status == service.HTTP_NO_MATCH
    error = body["error"]
    assert error["code"] == "no_match"
    assert error["relax"] == "constraints.max_cost_per_million_input_tokens"
    assert error["eliminated_by"]["survivors_after"] == 0
    assert "error.relax" in reference


# ── the reference's own budget, and its honesty ──────────────────────────────

@pytest.mark.parametrize("path", REFERENCES, ids=lambda p: p.name)
def test_each_reference_is_under_the_word_budget(path: Path) -> None:
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'`_./-]*", _prose(path.read_text(encoding="utf-8")))
    assert len(words) < WORD_BUDGET, (
        f"{path.name} is {len(words)} words of prose; the budget is {WORD_BUDGET}")


@pytest.mark.parametrize("path", REFERENCES, ids=lambda p: p.name)
def test_each_reference_starts_with_a_use_when_sentence(path: Path) -> None:
    head = path.read_text(encoding="utf-8").split("\n\n", 2)[1]
    assert head.startswith("**Use when**"), head


def test_the_quotas_in_the_reference_are_the_numbers_in_tiers_json(reference: str) -> None:
    import json

    policy = json.loads(TIERS_PATH.read_text(encoding="utf-8"))
    free = policy["tiers"]["free"]
    assert re.search(rf"\|\s*free\s*\|\s*{free['daily_limit']}\s*\|"
                     rf"\s*{free['burst_limit']}/min\s*\|", reference), (
        "the free tier's quota in docs/api.md is not the one in tiers.json")
    for unlimited in ("sandbox", "dpf"):
        assert policy["tiers"][unlimited]["daily_limit"] is None, (
            f"docs/api.md calls the {unlimited} tier unlimited; tiers.json now sets a limit")
    assert f"`{policy['sandbox_prefix']}`" in reference, (
        "the reference must name the sandbox key prefix tiers.json actually uses")


def test_the_access_gate_is_wired_and_the_reference_says_it_is_enforced(
        reference: str) -> None:
    """MODEL-96: the reference and generated spec describe the live gate."""
    entry = ENTRY.read_text(encoding="utf-8")
    assert "access.gate(" in entry, "entry.py no longer calls the access gate"
    assert generator.access_enforced() is True
    prose = _prose(reference)
    assert "not live yet" not in prose.lower()
    assert "takes no key and meters nothing" not in prose
    assert "**Machine data access needs an API key.**" in prose
    assert "free tier, unmetered" not in prose
    assert "Keyless API calls are still answered" not in prose
    assert "`ACCESS_ENFORCED`" in prose
    assert "`ACCESS_ENFORCED` is on" in prose
    assert "401 `missing_api_key`" in prose
    assert "Turnstile-verified visit token" in prose
    assert generator.access_store_bound(), (
        "the ACCESS key store is no longer bound. docs/api.md still describes it as bound.")
    assert "the key store is unbound" not in prose
    assert "access_store_not_configured" in prose


def test_every_access_refusal_is_documented_in_both_references(
        reference: str, policy_reference: str) -> None:
    """The gate stands in front of both endpoints, so both references name its refusals."""
    for text, name in ((reference, "docs/api.md"),
                       (policy_reference, "docs/api-policy-check.md")):
        fixes = _error_table(text)
        missing = sorted(set(generator.access.REFUSALS) - set(fixes))
        # The sandbox answers rank and policy-check (MODEL-675), so neither
        # refuses a test_ key; api.md's prose names the endpoints that do.
        missing = sorted(set(missing) - {"sandbox_not_available"})
        if name != "docs/api.md":
            # Its reference points at api.md's table for the shared ones.
            missing = sorted(set(missing) - {"missing_api_key", "invalid_api_key",
                                             "key_revoked", "rate_limited",
                                             "tier_not_configured", "access_not_configured",
                                             "access_store_not_configured"})
        assert missing == [], f"{name} does not tell a caller what to do about: {missing}"
        for code, fix in fixes.items():
            assert len(fix.split()) >= 3, f"{name}: {code} has no usable fix: {fix!r}"
    for status in {str(s) for s in generator.access.REFUSALS.values()}:
        assert f"| {status} |" in reference, f"docs/api.md does not list status {status}"


def test_the_paid_policy_entitlement_follows_the_tier_and_the_reference_says_so(
        spec: dict[str, Any], policy_reference: str) -> None:
    """The day `_entitlement` grants the store any other way, this fails."""
    assert generator.entitlement_follows_tier(), (
        "entry.py::_entitlement no longer grants the determinations to a funded key "
        "(or an unlimited paid row). docs/api-policy-check.md and openapi.yaml must match.")
    assert "The paid tier is not live." not in policy_reference
    assert "remaining credits" in policy_reference
    block = spec["x-modelspec-access"]["policy_check_paid_entitlement"]
    assert "remaining credits" in block["status"]


NEUTRALITY_URL = "https://modelspec.dev/api/rank/profiles.json"


def test_the_live_neutrality_commitment_is_linked(reference: str) -> None:
    """MODEL-70 published the commitment as data; the reference links where it lives.

    This used to assert the opposite — that nothing was linked, because nothing
    existed. The commitment is now written into `profiles.json` by the build and
    into every `/v1/rank` answer, so the link must be there and must point at it.
    """
    from api.ranking.engine import neutrality_commitment
    from pipeline.ranking import RANKING_POLICY

    assert f"]({NEUTRALITY_URL})" in reference
    assert "`.ranking_policy.neutrality`" in reference
    # What the link serves is what the build writes, and what a rank answer carries.
    assert RANKING_POLICY["neutrality"] == neutrality_commitment()
    assert generator._answer(generator.EXAMPLE_REQUEST)["policy"]["neutrality"] == (
        neutrality_commitment())
    assert neutrality_commitment()["pledge"].split(",")[0] in reference


def test_the_adopted_terms_are_linked_as_in_force(reference: str) -> None:
    """The legal pages were adopted as v1.0 on 2026-09-19. The reference links all
    three and no longer says no terms are in force. If `pipeline.legal.DRAFT`
    flips back, this fails and the reference has to stop presenting them."""
    from pipeline import legal

    assert legal.DRAFT is False, (
        "the MODEL-70 legal pages are drafts again; docs/api.md presents them as in "
        "force — update it.")
    assert "No terms of use are in force." not in reference
    assert "Terms and privacy are in force" in reference
    for page in ("modelspec.dev/legal/terms/", "modelspec.dev/legal/privacy/",
                 "modelspec.dev/legal/neutrality/"):
        assert f"](https://{page})" in reference, f"docs/api.md does not link {page}"


@pytest.mark.skipif(os.environ.get("MODELSPEC_LIVE_API") != "1",
                    reason="set MODELSPEC_LIVE_API=1 to fetch modelspec.dev")
def test_the_linked_neutrality_commitment_resolves() -> None:
    """The link in the reference answers, and answers with the commitment."""
    import json
    import urllib.request

    from api.ranking.engine import neutrality_commitment

    request = urllib.request.Request(NEUTRALITY_URL,
                                     headers={"user-agent": generator.USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        assert response.status == 200
        published = json.loads(response.read())
    assert published["ranking_policy"]["neutrality"] == neutrality_commitment()


def test_the_spec_records_the_access_layer_as_wired_and_enforced(
        spec: dict[str, Any]) -> None:
    import json

    block = spec["x-modelspec-access"]
    assert block["status"] == "wired; enforced"
    assert block["enforced"] is True and block["key_store_bound"] is True
    assert "Every machine data endpoint needs an API key" in block["effect_today"]
    assert "Turnstile-verified visit token" in block["effect_today"]
    tiers = json.loads(TIERS_PATH.read_text(encoding="utf-8"))
    assert block["sandbox_prefix"] == tiers["sandbox_prefix"]
    assert block["tiers"]["sandbox"]["daily_limit"] is None
    assert block["refusals"] == dict(sorted(generator.access.REFUSALS.items()))
    assert spec["security"] == [{"bearer": []}, {"apiKey": []}]
    assert spec["paths"]["/v1/health"]["get"]["security"] == []
    assert spec["paths"]["/v1/feedback"]["post"]["security"] == [{}]
    assert spec["paths"]["/v1/decide"]["post"]["security"] == [
        {"bearer": []}, {"apiKey": []}, {"visitToken": []}]
    # Global security requires a key. These three stay open: Checkout accepts
    # an optional key, and the webhook and POST claim authenticate another way.
    assert spec["paths"]["/v1/billing/checkout"]["post"]["security"] == [
        {}, {"bearer": []}, {"apiKey": []}
    ]
    assert spec["paths"]["/v1/billing/stripe-webhook"]["post"]["security"] == []
    assert spec["paths"]["/v1/billing/claim"]["post"]["security"] == []
    assert spec["paths"]["/v1/billing/claim"]["get"]["security"] == []
    assert {"bearer", "apiKey"} <= set(spec["components"]["securitySchemes"])
    for path in ("/v1/rank", "/v1/policy-check"):
        responses = spec["paths"][path]["post"]["responses"]
        for status in {str(s) for s in generator.access.REFUSALS.values()}:
            if path == "/v1/rank" and status == "400":
                continue  # rank answers a test_ key; policy-check's 400 is its request refusal
            assert status in responses, f"{path} does not describe {status}"


def test_every_access_refusal_the_gate_produces_validates_against_the_spec(
        spec: dict[str, Any]) -> None:
    schema = spec["components"]["schemas"]["AccessRefused"]
    for code, (status, body) in generator._access_refusals().items():
        assert generator._validate(body, schema, spec) == [], code
        assert status == generator.access.REFUSALS[code]


# ── the gate stays in CI ─────────────────────────────────────────────────────

def test_ci_checks_the_spec_and_probes_it_after_a_deploy() -> None:
    """Docs that are only checked locally drift the moment nobody looks."""
    workflow = (REPO_ROOT / ".github" / "workflows" / "rank-api.yml").read_text(encoding="utf-8")
    assert "python api/worker/openapi.py --check" in workflow
    assert "python -m pytest -q tests/test_api_docs.py" in workflow
    assert "openapi.py --probe" in workflow
    bundle, deploy = workflow.split("\n  deploy:", 1)
    assert "--check" in bundle, "the drift check must run on pull requests, not only on main"
    assert "--probe" in deploy, "the live proof belongs after the deploy"
    # #97: nothing in the smoke step may be able to abort it before the retry
    # loop has run. The probe comes after the loop and cannot exit on its own.
    loop = deploy.index('while [ "$SECONDS" -lt "$deadline" ]')
    probe_start = deploy.rindex("python3 api/worker/openapi.py --probe")
    probe_line = deploy[probe_start:].splitlines()[0]
    assert probe_start > loop, "the spec probe must run after the retry loop"
    after = deploy[probe_start:].split("\n", 2)[1]
    assert "|| fail" in probe_line + after, "the spec probe must report through fail()"
    split_branch = deploy[deploy.index('if [ "$DATA_SPLIT_ENABLED" = "true" ]; then'):loop]
    assert split_branch.index("check_private_rank.py") < split_branch.index("openapi.py --probe")
    assert "::error::private Worker OpenAPI probe failed" in split_branch


# ── the live proof, opt-in ───────────────────────────────────────────────────

@pytest.mark.skipif(os.environ.get("MODELSPEC_LIVE_API") != "1",
                    reason="set MODELSPEC_LIVE_API=1 to call api.modelspec.dev")
def test_a_request_built_only_from_the_spec_succeeds_against_the_live_service() -> None:
    assert generator.probe("https://api.modelspec.dev") == 0


def test_probe_validator_accepts_json_schema_null_type():
    """pydantic writes Optional fields as anyOf [T, {"type": "null"}]; the
    post-deploy probe must accept null there and reject a non-null value for
    a null-only schema. (A live /v1/decide `chart: null` failed it.)"""
    import importlib.util
    spec_obj = importlib.util.spec_from_file_location(
        "openapi_probe", REPO_ROOT / "api" / "worker" / "openapi.py")
    mod = importlib.util.module_from_spec(spec_obj)
    spec_obj.loader.exec_module(mod)
    optional = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert mod._validate(None, optional, {}) == []
    assert mod._validate("svg", optional, {}) == []
    assert mod._validate(3, optional, {}) != []
    assert mod._validate(None, {"type": "null"}, {}) == []
    assert mod._validate("x", {"type": "null"}, {}) != []
    assert mod._validate(None, {"type": "string"}, {}) != []


def test_human_access_errors_leave_decision_error_enum_unchanged(spec):
    schemas = spec["components"]["schemas"]
    codes = schemas["DecisionRequestRefused"]["properties"]["error"]["properties"]["code"]["enum"]
    assert codes == [
        "invalid_request", "invalid_spec", "origin_not_allowed", "payload_too_large",
        "snapshot_changed", "snapshot_not_loaded", "snapshot_refused", "snapshot_unavailable",
    ]
    human = set(schemas["HumanGateRefused"]["properties"]["error"]["properties"]["code"]["enum"])
    assert human.isdisjoint(codes)
    assert human == set(generator.human_error_codes())


# ── published schemas match the responses and the parsers (MODEL-458) ────────

def _nullable_to_jsonschema(value: Any) -> Any:
    """OpenAPI 3.0 `nullable` is not a JSON Schema keyword. Make it one."""
    if isinstance(value, list):
        return [_nullable_to_jsonschema(item) for item in value]
    if not isinstance(value, dict):
        return value
    converted = {key: _nullable_to_jsonschema(item) for key, item in value.items() if key != "nullable"}
    if value.get("nullable") and "type" in converted:
        kind = converted["type"]
        if isinstance(kind, list):
            if "null" not in kind:
                converted["type"] = [*kind, "null"]
        else:
            converted["type"] = [kind, "null"]
    return converted


def _schema_problems(document: dict[str, Any], schema: dict[str, Any], instance: Any) -> list[str]:
    if "$ref" in schema or "components" not in schema:
        schema = {**schema, "components": document["components"]}
    validator = jsonschema.Draft202012Validator(schema)

    def leaves(error: jsonschema.ValidationError) -> list[str]:
        if not error.context:
            return [f"{list(error.absolute_path)} {error.message}"]
        return [leaf for child in error.context for leaf in leaves(child)]

    return [leaf for error in validator.iter_errors(instance) for leaf in leaves(error)]


def _component_problems(spec: dict[str, Any], instance: Any, name: str) -> list[str]:
    document = _nullable_to_jsonschema(spec)
    return _schema_problems(document, {"$ref": f"#/components/schemas/{name}"}, instance)


def _status_problems(spec: dict[str, Any], path: str, status: int, instance: Any) -> list[str]:
    document = _nullable_to_jsonschema(spec)
    schema = document["paths"][path]["post"]["responses"][str(status)]["content"]["application/json"]["schema"]
    return _schema_problems(document, schema, instance)


def test_widened_output_ranges_took_a_contract_major() -> None:
    """Nullable fields, open maps and a new decide refusal code are majors."""
    assert service.SCHEMA_VERSION == "2.0"
    assert policy.SCHEMA_VERSION == "2.0"
    assert decide.contract.CONTRACT_VERSION == "3.0"
    assert decide.contract.BOUNDED_VERSION == "2.0"
    assert decide.contract.MODEL_COMPARISON_VERSION == "2.0"


def test_coding_rank_success_matches_rank_response(spec: dict[str, Any]) -> None:
    from tests.test_rank_worker import _catalogue

    export, hardware, _ = _catalogue()
    status, body = service.rank(
        {"use_case": "coding"}, export, hardware, "audit", "https://modelspec.test")
    assert status == 200
    assert _component_problems(spec, body, "RankResponse") == []


@pytest.mark.parametrize("use_case", sorted(USE_CASE_PROFILES))
def test_every_use_case_rank_matches_rank_response(spec: dict[str, Any], use_case: str) -> None:
    from tests.test_rank_worker import _catalogue

    export, hardware, _ = _catalogue()
    status, body = service.rank(
        {"use_case": use_case}, export, hardware, "audit", "https://modelspec.test")
    assert status in (200, 422), body
    if status == 200:
        assert _component_problems(spec, body, "RankResponse") == [], use_case
    else:
        assert _status_problems(spec, "/v1/rank", status, body) == [], use_case


def test_no_match_matches_its_status_schema(spec: dict[str, Any]) -> None:
    status, body = service.rank(
        {"use_case": "coding", "constraints": {"max_cost_per_million_input_tokens": 0}},
        generator._export(), generator._HARDWARE, generator._COMMIT, generator._ORIGIN)
    assert status == 422
    assert _status_problems(spec, "/v1/rank", status, body) == []


def test_sparse_authoring_guide_matches_rank_response(spec: dict[str, Any]) -> None:
    status, body = service.rank(
        {"use_case": "coding"}, generator._export(), generator._HARDWARE,
        generator._COMMIT, generator._ORIGIN)
    assert status == 200, body
    sparse = copy.deepcopy(body)
    sections = sparse["authoring_guide"]["guide"]["sections"]
    del sections["failure_modes"]
    assert _component_problems(spec, sparse, "RankResponse") == []


_POLICY_BLOCKS = {
    "licence": {"allowed": ["mit"]},
    "origin": {"permitted_countries": ["US"]},
    "residency": {"required_regions": ["eu-west-1"]},
    "commercial_use": {"required": True},
}


def _policy_subset_payloads() -> list[tuple[str, dict[str, Any], bool]]:
    names = tuple(_POLICY_BLOCKS)
    cases = []
    for size in range(1, len(names) + 1):
        for combo in itertools.combinations(names, size):
            policy_body = {name: _POLICY_BLOCKS[name] for name in combo}
            for paid in (False, True):
                for require in (False, True):
                    cases.append((
                        "+".join(combo) + ("/paid" if paid else "/public")
                        + ("/strict" if require else "/report"),
                        {"policy": policy_body, "require_no_undetermined": require},
                        paid,
                    ))
    return cases


_POLICY_CASES = _policy_subset_payloads()


@pytest.mark.parametrize("label,payload,paid", _POLICY_CASES, ids=[case[0] for case in _POLICY_CASES])
def test_policy_constraint_subsets_match_their_status_schema(
        spec: dict[str, Any], label: str, payload: dict[str, Any], paid: bool) -> None:
    status, body = generator._policy_answer(payload, paid=paid)
    assert status in (200, 422), body
    assert _status_problems(spec, "/v1/policy-check", status, body) == [], label


@pytest.mark.parametrize("payload", [
    {"use_case": "coding", "environment": None},
    {"use_case": "coding", "constraints": None},
    {"use_case": "coding", "limit": None},
    {"use_case": "coding", "constraints": {"price_sensitivity": None}},
    {"use_case": "coding", "constraints": {"include_rehosts": None}},
])
def test_rank_optional_nulls_match_the_parser(spec: dict[str, Any], payload: dict[str, Any]) -> None:
    service.parse_request(payload, set())
    assert _component_problems(spec, payload, "RankRequest") == []


@pytest.mark.parametrize("payload", [
    {"policy": {}},
    {"policy": {"name": "named-only"}},
    {"policy": {"licence": {}}},
    {"policy": {"origin": {}}},
    {"policy": {"licence": {"allowed": [], "prohibited": []}}},
    {"policy": {"origin": {"permitted_countries": [], "prohibited_countries": []}}},
])
def test_empty_policy_shapes_are_outside_the_request_schema(
        spec: dict[str, Any], payload: dict[str, Any]) -> None:
    with pytest.raises(policy.RequestError):
        policy.parse_request(payload, set())
    assert _component_problems(spec, payload, "PolicyCheckRequest")


from tests.test_x402 import _Req, _entry_env, entry  # noqa: E402, F401


@pytest.mark.parametrize("path,raw,status", [
    ("/v1/rank", "[]", 400),
    ("/v1/rank", "{bad", 400),
    ("/v1/rank", "x" * 16385, 413),
    ("/v1/decide", "{bad", 400),
    ("/v1/policy-check", "x" * 262145, 413),
], ids=["rank_shape", "rank_json", "rank_oversize", "decide_json", "policy_oversize"])
def test_transport_errors_match_openapi(entry, spec, path, raw, status):
    worker = entry.Default()
    worker.env = _entry_env(ACCESS_ENFORCED="true", X402_ENABLED="false")
    response = asyncio.run(worker.fetch(_Req(
        path, raw, headers={"Authorization": "Bearer test_audit"})))
    assert response.status == status, response.body
    assert _status_problems(spec, path, status, response.json()) == []
