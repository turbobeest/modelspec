"""MODEL-675: a `test_` key round-trips on decide, vocabulary and policy-check.

Through the Worker's real entry point (`entry.Default.fetch`), with a key store
and data loaders that fail the test if they are touched: the sandbox reads no
KV, no Durable Object, no export and no snapshot holder. Its answers come from
the shared engines over synthetic data, so a sandbox answer has the live
answer's shape, and a request the live parser refuses is refused here too.

The decision data is the generated `sandbox_data` module. It is built here by
`api/worker/sandbox_build.py`, exactly as `vendor.py` builds it for a deploy.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import sys
import types
from typing import Any

import pytest

from tests.test_access_wiring import (  # noqa: F401 - pytest fixtures
    RANK,
    ExplodingKV,
    Request,
    _call,
    _env,
    data,
    entry,
)

KEY = "test_sandbox_roundtrip"
SANDBOX_PREFIX = "sandbox/"
POLICY = {"policy": {
    "licence": {"prohibited": ["cc-by-nc-4.0"]},
    "origin": {"prohibited_countries": ["CA"]},
    "residency": {"required_regions": ["eu-west-1"]},
    "commercial_use": {"required": True},
}}


class Get(Request):
    def __init__(self, path: str, key: str | None = KEY) -> None:
        super().__init__(path, None, key=key)
        self.method = "GET"


@pytest.fixture(scope="module")
def generated() -> types.ModuleType:
    from api.worker import sandbox_build

    raw, vocabulary = sandbox_build.build()
    module = types.ModuleType("sandbox_data")
    exec(sandbox_build.module_source(raw, vocabulary), module.__dict__)  # noqa: S102
    return module


@pytest.fixture
def sandbox(entry, data, generated, monkeypatch):
    """The generated data in place, and every live data path made to fail."""
    monkeypatch.setitem(sys.modules, "sandbox_data", generated)
    monkeypatch.setattr(entry.access_sandbox, "_decision_data", None)
    monkeypatch.setattr(entry, "bundled_data", object(), raising=False)

    class Holder:
        """The live snapshot holder, empty, as a fresh isolate's is.

        The error envelope may name what it holds (nothing); the sandbox must
        never fetch the live snapshot or answer with its headers.
        """

        snapshot = None

        async def current(self, *args, **kwargs):
            raise AssertionError("the sandbox fetched the live decision snapshot")

        def headers(self):
            raise AssertionError("the sandbox answered with the live snapshot's headers")

    async def no_meter(*args, **kwargs):
        raise AssertionError("the sandbox metered a read")

    monkeypatch.setattr(entry, "_decision_holder", lambda origin: Holder())
    monkeypatch.setattr(entry.Default, "_meter_catalog_read", no_meter)
    yield entry
    assert data.reads == 0, "the sandbox read a published export"


def _env_sandbox(**kwargs: Any):
    return _env(access=ExplodingKV(), **kwargs)


def _snapshot_id(entry) -> str:
    return entry.access_sandbox.decision_snapshot().snapshot_id


def _models(rows) -> set[str]:
    return {row["model"] if "model" in row else row["model_id"] for row in rows}


def _vocabulary_of(module) -> dict[str, Any]:
    """The vocabulary a generated `sandbox_data` module holds (gzipped JSON, base64)."""
    return json.loads(gzip.decompress(base64.b64decode(module.VOCABULARY)))


# ── POST /v1/decide ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("enforced", ["false", "true"], ids=["off", "on"])
def test_decide_answers_a_test_key_from_the_synthetic_snapshot(sandbox, enforced):
    import agent_guide

    response = _call(sandbox, _env_sandbox(enforced=enforced),
                     Request("/v1/decide", agent_guide.MINIMAL_SPEC, key=KEY))

    assert response.status == 200, response.body
    body = response.json()
    assert body["contract_version"] == "3.0"
    assert body["snapshot"] == _snapshot_id(sandbox)
    assert body["signature_verified"] is False
    assert body["answer"]["leader"].startswith(SANDBOX_PREFIX)
    ranked = body["bands"]["best"] + body["bands"]["rest"]
    assert ranked and all(model.startswith(SANDBOX_PREFIX) for model in _models(ranked))
    assert response.headers["x-modelspec-tier"] == "sandbox"
    assert response.headers["x-modelspec-snapshot"] == body["snapshot"]
    assert "x-modelspec-snapshot-stale" not in response.headers
    assert response.headers["cache-control"] == "no-store"


def test_decide_in_the_sandbox_is_deterministic(sandbox):
    import agent_guide

    first, second = (_call(sandbox, _env_sandbox(),
                           Request("/v1/decide", agent_guide.MINIMAL_SPEC, key=KEY))
                     for _ in range(2))
    assert first.status == second.status == 200
    assert first.body == second.body


@pytest.mark.parametrize("family", ["Use case", "Coding"])
def test_the_guides_worked_specs_rank_the_sandbox(sandbox, family):
    """The worked Specs in docs/agents.md gate on `model.class = text-generator`.

    Every sandbox model states its class and lifecycle, so they rank fixtures
    rather than leaving all five in `may_qualify` (Codex review, PR #1309).
    """
    from pipeline import agent_copy

    spec = next(row["spec"] for row in agent_copy.guide_examples() if row["family"] == family)
    assert "model.class = text-generator" in spec["where"]
    response = _call(sandbox, _env_sandbox(), Request("/v1/decide", spec, key=KEY))

    assert response.status == 200, response.body
    body = response.json()
    assert body["status"] in {"answered", "partial"}
    members = body["answer"]["members"]  # a tied answer names no single leader
    assert members and all(model.startswith(SANDBOX_PREFIX) for model in members)
    assert body["bands"]["best"]
    unknown = {facet for row in body.get("may_qualify", []) for facet in row["unknown"]}
    assert not unknown & {"model.class", "model.lifecycle"}


def test_every_sandbox_model_states_its_class_and_lifecycle(sandbox):
    from decision.not_applicable import class_for_model_type

    snapshot = sandbox.access_sandbox.decision_snapshot()
    for spec in sandbox.access_sandbox._FIXTURES:
        klass = snapshot.fact(spec["model_id"], "model.class")
        lifecycle = snapshot.fact(spec["model_id"], "model.lifecycle")
        assert (klass.state, klass.value) == ("known", class_for_model_type(spec["model_type"]))
        assert (lifecycle.state, lifecycle.value) == ("known", "active")


def test_decide_in_the_sandbox_refuses_what_the_live_engine_refuses(sandbox):
    response = _call(sandbox, _env_sandbox(), Request(
        "/v1/decide", {"spec_version": 1, "optimize": {"max": "model.weights_openness"}}, key=KEY))

    assert response.status == 400
    body = response.json()
    assert body["error"]["code"] == "invalid_spec"
    assert body["snapshot"] == _snapshot_id(sandbox)


def test_decide_in_the_sandbox_names_a_vocabulary_from_another_snapshot(sandbox):
    """A live vocabulary's snapshot sent to the sandbox is `snapshot_changed`."""
    import agent_guide

    request = Request("/v1/decide", agent_guide.MINIMAL_SPEC, key=KEY)
    request._headers["x-modelspec-snapshot"] = "snap_0000000000000000"
    response = _call(sandbox, _env_sandbox(), request)

    assert response.status == 409
    assert response.json()["error"]["code"] == "snapshot_changed"


@pytest.mark.parametrize("path", ["/v1/compare", "/v1/compare-models"])
def test_the_sandbox_still_refuses_compare(sandbox, path, monkeypatch):
    class Holder:
        snapshot = None

        def headers(self):
            return {}

    # A refusal names what the isolate holds, as every decision refusal does.
    monkeypatch.setattr(sandbox, "_decision_holder", lambda origin: Holder())
    response = _call(sandbox, _env_sandbox(), Request(path, {}, key=KEY))

    assert response.status == 400
    error = response.json()["error"]
    assert error["code"] == "sandbox_not_available"
    assert "POST /v1/decide" in error["message"] and path in error["message"]


def test_decide_without_generated_sandbox_data_is_no_snapshot(entry, data, monkeypatch):
    monkeypatch.setitem(sys.modules, "sandbox_data", None)  # import raises ImportError
    monkeypatch.setattr(entry.access_sandbox, "_decision_data", None)
    import agent_guide

    response = _call(entry, _env_sandbox(),
                     Request("/v1/decide", agent_guide.MINIMAL_SPEC, key=KEY))

    assert response.status == 503
    assert response.json()["error"] == "no_snapshot"
    assert data.reads == 0


# ── GET /v1/vocabulary ───────────────────────────────────────────────────────

def test_vocabulary_answers_a_test_key_with_the_sandbox_snapshot_vocabulary(sandbox):
    response = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary"))

    assert response.status == 200, response.body
    body = json.loads(response.body)
    assert body["snapshot"] == _snapshot_id(sandbox)
    assert body["models"] and all(model.startswith(SANDBOX_PREFIX) for model in body["models"])
    assert {"facets", "domains", "benchmarks", "templates"} <= set(body)
    assert response.headers["x-modelspec-tier"] == "sandbox"
    assert response.headers["cache-control"] == "no-store"


def test_vocabulary_answers_a_test_key_in_a_bundle_without_catalogue_data(sandbox, monkeypatch):
    """A bundle vendored without `--data-dir` still carries the sandbox data (Codex review)."""
    monkeypatch.setattr(sandbox, "bundled_data", None)

    response = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary"))

    assert response.status == 200, response.body
    assert json.loads(response.body)["snapshot"] == _snapshot_id(sandbox)
    assert response.headers["x-modelspec-tier"] == "sandbox"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("key", [None, "live_not_a_sandbox_key", "  "], ids=["anonymous", "live", "blank"])
def test_without_catalogue_data_the_vocabulary_route_exists_only_for_a_test_key(sandbox, monkeypatch, key):
    monkeypatch.setattr(sandbox, "bundled_data", None)

    response = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary", key=key))

    assert response.status == 404


def test_vocabulary_lookups_in_the_sandbox_follow_the_live_rules(sandbox):
    found = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary?section=models&search=flagship"))
    refused = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary?section=nope"))

    assert found.status == 200
    assert set(json.loads(found.body)["models"]) == {"sandbox/fixture-flagship"}
    assert refused.status == 400
    assert refused.json()["error"]["code"] == "invalid_request"


def test_single_model_vocabulary_and_rest_lookup_in_sandbox(sandbox, monkeypatch):
    monkeypatch.setattr(sandbox, "bundled_data", None)
    by_query = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary?model_id=sandbox/fixture-flagship"))
    assert by_query.status == 200, by_query.body
    assert set(json.loads(by_query.body)) == {"models"}
    assert set(json.loads(by_query.body)["models"]) == {"sandbox/fixture-flagship"}
    assert by_query.headers["x-modelspec-tier"] == "sandbox"
    assert by_query.headers["cache-control"] == "no-store"

    missing_query = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary?model_id=sandbox/not-real"))
    assert missing_query.status == 200
    assert json.loads(missing_query.body) == {"models": {}}

    bad_query = _call(sandbox, _env_sandbox(), Get("/v1/vocabulary?model_id=bad&section=models"))
    assert bad_query.status == 400
    assert bad_query.json()["error"]["code"] == "invalid_request"

    by_rest = _call(sandbox, _env_sandbox(), Get("/v1/models/sandbox/fixture-flagship"))
    assert by_rest.status == 200, by_rest.body
    rest_body = json.loads(by_rest.body)
    assert rest_body["model_id"] == "sandbox/fixture-flagship"
    assert set(rest_body["model"]) == {"display_name"}
    assert rest_body["snapshot"] == _snapshot_id(sandbox)
    assert by_rest.headers["x-modelspec-tier"] == "sandbox"
    assert by_rest.headers["cache-control"] == "no-store"

    missing_rest = _call(sandbox, _env_sandbox(), Get("/v1/models/sandbox/not-real"))
    assert missing_rest.status == 404
    assert missing_rest.json()["error"]["code"] == "model_not_found"

    for bad_path in ("/v1/models", "/v1/models/", "/v1/models/not-valid"):
        bad_rest = _call(sandbox, _env_sandbox(), Get(bad_path))
        assert bad_rest.status == 400, bad_path
        assert bad_rest.json()["error"]["code"] == "invalid_request", bad_path

    head_req = Get("/v1/models/sandbox/fixture-flagship")
    head_req.method = "HEAD"
    head_res = _call(sandbox, _env_sandbox(), head_req)
    assert head_res.status == 200
    assert head_res.body is None


def test_vocabulary_head_in_the_sandbox_has_no_body(sandbox):
    request = Get("/v1/vocabulary")
    request.method = "HEAD"
    response = _call(sandbox, _env_sandbox(), request)

    assert response.status == 200
    assert response.body is None


def test_the_sandbox_vocabulary_names_the_snapshot_decide_answers_from(sandbox):
    """A client that reads the vocabulary and sends its snapshot back is not refused."""
    import agent_guide

    vocabulary = json.loads(_call(sandbox, _env_sandbox(), Get("/v1/vocabulary")).body)
    request = Request("/v1/decide", agent_guide.MINIMAL_SPEC, key=KEY)
    request._headers["x-modelspec-snapshot"] = vocabulary["snapshot"]

    assert _call(sandbox, _env_sandbox(), request).status == 200


# ── POST /v1/policy-check ────────────────────────────────────────────────────

def test_policy_check_answers_a_test_key_with_every_verdict_state(sandbox):
    response = _call(sandbox, _env_sandbox(), Request("/v1/policy-check", POLICY, key=KEY))

    assert response.status == 200, response.body
    body = response.json()
    assert body["sandbox"] is True
    assert body["schema_version"] == "2.0"
    assert body["determinations"]["entitlement"] == "determinations"
    assert body["determinations"]["undetermined_for_lack_of_entitlement"] == 0
    assert all(row["model_id"].startswith(SANDBOX_PREFIX) for row in body["result"])
    verdicts = body["summary"]["verdicts"]
    assert all(verdicts[state] > 0 for state in ("pass", "fail", "undetermined")), verdicts
    assert response.headers["x-modelspec-tier"] == "sandbox"


def test_policy_check_in_the_sandbox_refuses_what_the_live_parser_refuses(sandbox):
    response = _call(sandbox, _env_sandbox(), Request(
        "/v1/policy-check", {"policy": {}}, key=KEY))

    assert response.status == 400
    body = response.json()
    assert body["sandbox"] is True
    assert body["error"]["code"] != "sandbox_not_available"


def test_policy_check_in_the_sandbox_is_deterministic(sandbox):
    first, second = (_call(sandbox, _env_sandbox(),
                           Request("/v1/policy-check", POLICY, key=KEY)) for _ in range(2))
    assert first.body == second.body


# ── POST /v1/rank is unchanged ───────────────────────────────────────────────

def test_rank_in_the_sandbox_is_unchanged(sandbox):
    response = _call(sandbox, _env_sandbox(), Request(*RANK, key=KEY))

    assert response.status == 200
    body = response.json()
    assert body["sandbox"] is True
    assert all(row["model_id"].startswith(SANDBOX_PREFIX) for row in body["result"])


# ── the generated module ─────────────────────────────────────────────────────

def test_the_sandbox_data_is_reproducible_and_synthetic(generated):
    from api.worker import sandbox_build

    raw, vocabulary = sandbox_build.build()
    assert sandbox_build.module_source(raw, vocabulary) == (
        f"# Generated by api/worker/sandbox_build.py (MODEL-675). Do not edit.\n"
        f"# Synthetic sandbox data for test_ keys: not the catalogue.\n"
        f"SNAPSHOT = {generated.SNAPSHOT!r}\nVOCABULARY = {generated.VOCABULARY!r}\n")
    fixtures = {spec["model_id"] for spec in sandbox_build.access_sandbox._FIXTURES}
    assert set(_vocabulary_of(generated)["models"]) == fixtures
    assert _vocabulary_of(generated) == json.loads(json.dumps(vocabulary))


def test_the_generated_module_writes_no_number_down(generated):
    """It lands in the Worker source tree, where a decimal literal on an assignment
    line reads as a ranking floor written down twice (`tests/test_rank_worker.py`).
    Both constants are base64, which has no `.`, so no data value can trip it."""
    from api.worker import sandbox_build

    source = sandbox_build.module_source(*sandbox_build.build())
    code = [line for line in source.splitlines() if not line.startswith("#")]
    assert len(code) == 2
    assert not any(re.search(r"(?<![\w.])\d+\.\d+(?![\w.])", line) for line in code)
    assert re.fullmatch(r"[A-Za-z0-9+/=]+", generated.VOCABULARY)


def test_vendor_embeds_the_sandbox_data_and_git_ignores_it(tmp_path):
    from pathlib import Path

    from api.worker import vendor

    vendor.write_sandbox_data(tmp_path)
    assert (tmp_path / "sandbox_data.py").is_file()
    ignored = (Path(vendor.REPO_ROOT) / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "api/worker/src/sandbox_data.py" in ignored


# ── what the published copy says the sandbox answers ─────────────────────────

def test_every_surface_names_each_endpoint_the_sandbox_answers():
    """The pricing page, the agent guide, auth.md and the OpenAPI document follow
    `access_sandbox.ENDPOINTS`, so none of them can say "rank only" again."""
    from pathlib import Path

    from api.worker.src import access_sandbox
    from pipeline import agent_copy, agent_ready

    root = Path(__file__).resolve().parent.parent
    pricing = (root / "pipeline" / "pricing.py").read_text(encoding="utf-8")
    sandbox_line = next(line for line in pricing.split("<li>") if "The sandbox." in line)
    guide = agent_copy.guide()[1].partition("## Build and test: the sandbox")[2]
    auth = agent_ready.auth_markdown(root)
    openapi = (root / "api" / "worker" / "openapi.yaml").read_text(encoding="utf-8")
    for endpoint in access_sandbox.ENDPOINTS:
        path = endpoint.split(" ", 1)[1]
        name = path.rsplit("/", 1)[1]
        assert name in sandbox_line, f"/pricing/ does not say the sandbox answers {path}"
        assert name.replace("-", "_").replace("vocabulary", "vocab") in guide, (
            f"docs/agents.md does not say the sandbox answers {path}")
        assert endpoint in auth, f"auth.md does not say the sandbox answers {endpoint}"
        assert endpoint in openapi, f"openapi.yaml does not list {endpoint} as a sandbox endpoint"
    assert "rank only" not in sandbox_line + guide + auth
