"""MODEL-69 through the Worker's real entry point: `entry.Default.fetch`.

`tests/test_api_access.py` proves the access modules on their own. This file
proves the wiring — that the switch, the key store binding and the tier table
reach `access.gate` the way `wrangler.jsonc` and the deploy set them, and that
what a caller sees is what `docs/api-access.md` says:

* **Enforcement off** (rollback): no key is served exactly as before; a
  presented key is checked — sandbox, metered live, or refused. A bad key is
  never downgraded to anonymous.
* **Enforcement on** (as shipped): no key is a 401 naming where to get one.
* **ACCESS bound** (as shipped): a presented live key is checked against the
  store. Checkout purchases issue keys at claim (MODEL-73).
* **No ACCESS binding** (fallback): a presented live key is refused
  `access_store_not_configured`; anonymous and `test_` requests are unaffected.
* The ACCESS store is a stub that behaves as Workers KV does under Pyodide: a
  missing key reads as a `jsnull` stand-in, not `None`.

`entry.py` imports the Workers runtime (`js`, `workers`), stubbed here with the
least that lets it import, exactly as `tests/test_policy_store_state.py` does.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
TIERS = (REPO_ROOT / "api" / "worker" / "tiers.json").read_text(encoding="utf-8")

EXPORT = {"build": {"commit": "deadbeef", "built_at": "2026-09-17T00:00:00Z",
                    "export_schema_version": "2.0"},
          "candidates": []}
CATALOGUE = {"build": {"commit": "deadbeef"}, "models": [],
             "platform_classes": {"all": [], "unbounded": []}}


class _Response:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers or {}

    def json(self):
        return json.loads(self.body)


class _WorkerEntrypoint:
    pass


@pytest.fixture(scope="module")
def entry():
    saved = {name: sys.modules.get(name) for name in ("js", "workers")}
    js = types.ModuleType("js")

    async def _no_fetch(url):  # pragma: no cover - every test stubs the loaders
        raise AssertionError(f"unexpected fetch of {url}")

    js.fetch = _no_fetch
    workers = types.ModuleType("workers")
    workers.Response = _Response
    workers.WorkerEntrypoint = _WorkerEntrypoint
    sys.modules["js"], sys.modules["workers"] = js, workers
    for path in (str(REPO_ROOT), str(WORKER_SRC)):
        if path not in sys.path:
            sys.path.insert(0, path)
    try:
        spec = importlib.util.spec_from_file_location(
            "modelspec_worker_entry_access", WORKER_SRC / "entry.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class DataPath:
    """Counts reads of the published exports, so a test can say none happened."""

    def __init__(self) -> None:
        self.reads = 0


@pytest.fixture
def data(entry, monkeypatch) -> DataPath:
    seen = DataPath()
    entry._store_cache.update({"at": 0.0, "store": None, "error": None,
                               "state": None, "message": None})

    async def export(origin, *, force=False):
        seen.reads += 1
        return EXPORT, None

    async def catalogue(origin):
        seen.reads += 1
        return CATALOGUE

    def rank(payload, candidates, hardware, service_commit, origin, *, prepared_candidates=None):
        # The scorer is proven elsewhere; here a live answer only has to be
        # recognisable as one, and an empty catalogue would make it a 422.
        return 200, {**entry.service._envelope(candidates, service_commit, origin),
                     "live": True, "result": [{"rank": 1}]}

    monkeypatch.setattr(entry, "_load_export", export)
    monkeypatch.setattr(entry, "_load_policy_catalogue", catalogue)
    monkeypatch.setattr(entry.service, "rank", rank)
    return seen


class JsNull:
    """`pyodide.ffi.jsnull`, as Workers KV's `null` reaches Python."""

    def __str__(self):
        return "jsnull"


class WorkersKV:
    """A Workers KV binding: a missing key reads as `jsnull`, not `None`."""

    def __init__(self, missing: Any = None) -> None:
        self.missing = JsNull() if missing is None else missing
        self.values: dict[str, str] = {}
        self.ops: list[tuple[str, str]] = []

    async def get(self, name):
        self.ops.append(("get", name))
        return self.values.get(name, self.missing)

    async def put(self, name, value, options=None):
        self.ops.append(("put", name))
        self.values[name] = value

    async def delete(self, name):
        self.ops.append(("delete", name))
        self.values.pop(name, None)


class ExplodingKV:
    async def get(self, name):
        raise AssertionError(f"the store was read: {name}")

    async def put(self, name, value, options=None):
        raise AssertionError(f"the store was written: {name}")

    async def delete(self, name):
        raise AssertionError(f"the store was written: {name}")


class Request:
    def __init__(self, path: str, body: Any, key: str | None = None,
                 header: str = "authorization") -> None:
        self.url = f"https://api.modelspec.test{path}"
        self.method = "POST"
        self._body = json.dumps(body)
        self._headers = {}
        if key is not None:
            self._headers[header] = f"Bearer {key}" if header == "authorization" else key
        self.headers = types.SimpleNamespace(get=lambda name: self._headers.get(name.lower()))

    async def text(self):
        return self._body


def _env(*, enforced: str | None = "false", access: Any = None, tier_policy: bool = True,
         determinations: Any = None):
    env = types.SimpleNamespace(BUILD_COMMIT="c0ffee", EXPORT_ORIGIN="https://modelspec.test")
    if enforced is not None:
        env.ACCESS_ENFORCED = enforced
    if access is not None:
        env.ACCESS = access
    if tier_policy:
        env.TIER_POLICY = TIERS  # what the deploy passes with --var
    if determinations is not None:
        env.DETERMINATIONS = determinations
    return env


def _call(entry, env, request) -> _Response:
    worker = entry.Default()
    worker.env = env
    return asyncio.run(worker.fetch(request))


RANK = ("/v1/rank", {"use_case": "general"})
POLICY = ("/v1/policy-check", {"policy": {"licence": {"prohibited": ["cc-by-nc-4.0"]}}})


@pytest.mark.parametrize(
    "raw, status, code",
    [
        ("{", 400, "invalid_request"),
        (None, 413, "payload_too_large"),
    ],
    ids=["malformed-json", "oversized-body"],
)
def test_compare_transport_errors_name_the_compare_endpoint(entry, raw, status, code):
    request = Request("/v1/compare", None)
    request._body = raw or "x" * (entry._decide_service().MAX_BODY_BYTES + 1)

    response = _call(entry, _env(), request)

    assert response.status == status
    assert response.json()["endpoint"] == "compare"
    assert response.json()["error"]["code"] == code


def _issue(entry, binding: WorkersKV, tier: str, secret: str) -> None:
    import access_config
    import access_keys
    import access_kv
    asyncio.run(access_keys.issue(
        access_kv.CloudflareKV(binding), tier=tier, owner="tests@modelspec.dev",
        now=datetime.now(UTC), policy=access_config.policy_from_json(TIERS), secret=secret))
    binding.ops.clear()


# ── enforcement off: anonymous is unchanged ──────────────────────────────────

@pytest.mark.parametrize("endpoint", [RANK, POLICY], ids=["rank", "policy-check"])
def test_off_an_unkeyed_request_is_answered_exactly_as_before(entry, data, endpoint):
    """No store read, no meter, no tier table needed, no access headers."""
    path, body = endpoint
    response = _call(entry, _env(access=ExplodingKV(), tier_policy=False), Request(path, body))
    assert response.status != 401
    answer = response.json()
    assert "error" not in answer or answer["error"]["code"] not in {
        "missing_api_key", "access_not_configured", "access_store_not_configured"}
    assert not {h for h in response.headers if h.startswith(("ratelimit", "x-modelspec-tier"))}
    assert data.reads == 1
    if path == "/v1/policy-check":
        assert answer["determinations"]["entitlement"] == "public_export"


def test_the_shipped_configuration_is_enforced_and_bound():
    """What this file tests as 'the default' is what `wrangler.jsonc` ships."""
    config = (REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8")
    from pipeline.worker_flags import parse_jsonc

    live = parse_jsonc(config)
    assert live["vars"]["ACCESS_ENFORCED"] == "true"
    assert {"binding": "ACCESS", "id": "f7d2155e91e34ef99db4c7eb3408fb0e"} in live["kv_namespaces"]
    assert live["env"]["staging"]["vars"]["ACCESS_ENFORCED"] == "false"


def test_the_deploy_hands_the_isolate_the_tier_table():
    """The table ships in the bundle: every deploy job runs vendor.py first.

    vendor.py writes `tier_policy.py` from tiers.json (a `TIER_POLICY` text var
    is capped at 5.1 kB, which Pricing v2 exceeds).
    """
    import re

    workflow = (REPO_ROOT / ".github" / "workflows" / "rank-api.yml").read_text(encoding="utf-8")
    jobs = re.split(r"\n  (?=[\w-]+:\n)", workflow)
    deploy = re.compile(r"pywrangler deploy(?! --dry-run)[^\n]*")
    deploys = [job for job in jobs if deploy.search(job)]
    assert len(deploys) == 2
    for job in deploys:
        command = deploy.search(job)
        vendor = re.search(r"python api/worker/vendor\.py(?! --check)", job)
        assert vendor is not None and vendor.start() < command.start()
        assert "TIER_POLICY" not in command.group(0)


# ── enforcement off: a presented key is checked ──────────────────────────────

def test_off_a_sandbox_key_gets_the_sandbox_and_touches_no_data(entry, data):
    response = _call(entry, _env(access=ExplodingKV()), Request(*RANK, key="test_anything"))
    assert response.status == 200
    body = response.json()
    assert body["sandbox"] is True
    assert all(row["model_id"].startswith("sandbox/") for row in body["result"])
    assert data.reads == 0
    assert response.headers["x-modelspec-tier"] == "sandbox"


def test_the_sandbox_refuses_what_the_live_parser_refuses(entry, data):
    response = _call(entry, _env(), Request("/v1/rank", {"use_case": "nope"}, key="test_x"))
    assert response.status == 400
    assert response.json()["error"]["code"] == "unknown_use_case"
    assert data.reads == 0


def test_the_sandbox_answers_policy_check_from_synthetic_data_and_touches_no_data(entry, data):
    """MODEL-675: policy-check answers a `test_` key; `tests/test_sandbox_endpoints.py`
    holds the round trips on decide, vocabulary and policy-check."""
    response = _call(entry, _env(access=ExplodingKV()), Request(*POLICY, key="test_x"))
    assert response.status == 200
    body = response.json()
    assert body["sandbox"] is True
    assert all(row["model_id"].startswith("sandbox/") for row in body["result"])
    assert response.headers["x-modelspec-tier"] == "sandbox"
    assert data.reads == 0


@pytest.mark.parametrize("missing", [JsNull(), "", None], ids=["jsnull", "empty-string", "none"])
@pytest.mark.parametrize("enforced", ["false", "true"], ids=["off", "on"])
def test_an_unknown_key_is_refused_never_served_as_anonymous(entry, data, missing, enforced):
    """The jsnull bug, end to end: a mistyped key is a clean 401, not a crash."""
    binding = WorkersKV()
    binding.missing = missing
    response = _call(entry, _env(enforced=enforced, access=binding),
                     Request(*RANK, key="live_mistyped"))
    assert response.status == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert data.reads == 0
    assert [op for op, _ in binding.ops] == ["get"]


def test_off_a_revoked_key_is_refused(entry, data):
    import access_keys
    import access_kv
    binding = WorkersKV()
    _issue(entry, binding, "free", "live_gone")
    asyncio.run(access_keys.revoke(access_kv.CloudflareKV(binding), "live_gone"))
    response = _call(entry, _env(access=binding), Request(*RANK, key="live_gone"))
    assert response.status == 403
    assert response.json()["error"]["code"] == "key_revoked"
    assert data.reads == 0


def test_off_a_free_key_is_metered_and_the_429_says_when(entry, data):
    binding = WorkersKV()
    _issue(entry, binding, "free", "live_free")
    env = _env(access=binding)
    statuses = [_call(entry, env, Request(*RANK, key="live_free")).status for _ in range(5)]
    assert statuses == [200] * 5
    refused = _call(entry, env, Request(*RANK, key="live_free"))
    assert refused.status == 429
    error = refused.json()["error"]
    assert error["code"] == "rate_limited"
    for field in ("limit", "window", "resets_at", "retry_after_seconds"):
        assert field in error
    assert refused.headers["retry-after"]
    assert refused.headers["ratelimit-limit"]
    # Every value the store holds is a count or a record; none of it is the key.
    assert "live_free" not in json.dumps(binding.values) + "".join(binding.values)
    assert "live_free" not in refused.body + json.dumps(refused.headers)


def test_the_key_is_read_from_x_api_key_too(entry, data):
    binding = WorkersKV()
    _issue(entry, binding, "free", "live_header")
    response = _call(entry, _env(access=binding),
                     Request(*RANK, key="live_header", header="x-api-key"))
    assert response.status == 200
    assert response.headers["x-modelspec-tier"] == "free"


# ── the entitlement follows the tier ─────────────────────────────────────────

def test_a_free_key_gets_the_free_policy_answer(entry, data):
    binding = WorkersKV()
    _issue(entry, binding, "free", "live_free_pc")
    response = _call(entry, _env(access=binding, determinations=ExplodingKV()),
                     Request(*POLICY, key="live_free_pc"))
    assert response.status == 200
    assert response.json()["determinations"]["entitlement"] == "public_export"


@pytest.mark.parametrize("tier", ["paid", "dpf"])
def test_a_paid_or_exempt_key_is_entitled_to_the_determinations(entry, data, tier):
    """Entitled, so it reads the store — and with none loaded it is the 503,
    never the free answer. That the 503 arrives is the proof of entitlement.

    MODEL-93: a `paid` row is entitled only while it has remaining credits.
    The exempt unlimited row is still entitled without a balance.
    """
    binding = WorkersKV()
    secret = f"live_{tier}_pc"
    _issue(entry, binding, tier, secret)
    env = _env(access=binding)
    if tier == "paid":
        import credits
        import x402
        ledger = credits.MemoryLedger()
        asyncio.run(ledger.set_monthly(
            x402.holder_from_key(secret), 20, "in_paid", "Solo"))
        env.CREDITS = ledger
    response = _call(entry, env, Request(*POLICY, key=secret))
    assert response.status == 503
    assert response.json()["error"]["code"] == "determinations_unavailable"


def test_the_exempt_key_takes_the_paid_keys_path_through_the_entry_point(
        entry, data, monkeypatch):
    """DPF is exempt and on the same handler as a paid key: identical steps,
    both metered, through `Default.fetch` and not only through `serve`."""
    import access
    outcomes = []
    real = access.gate

    async def recording(**kwargs):
        outcome = await real(**kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(entry.access, "gate", recording)
    binding = WorkersKV()
    _issue(entry, binding, "paid", "live_paying")
    _issue(entry, binding, "dpf", "live_exempt")
    env = _env(access=binding)
    paid = _call(entry, env, Request(*RANK, key="live_paying"))
    exempt = _call(entry, env, Request(*RANK, key="live_exempt"))
    assert paid.status == exempt.status == 200
    assert outcomes[0].trace == outcomes[1].trace == ("key.lookup", "limits.consume",
                                                     "serve.live")
    assert outcomes[0].meter.window("daily").used == outcomes[1].meter.window("daily").used == 1
    assert outcomes[1].meter.window("daily").limit is None


# ── no key store bound (as shipped) ──────────────────────────────────────────

@pytest.mark.parametrize("enforced", ["false", "true"], ids=["off", "on"])
def test_with_no_access_binding_a_live_key_is_refused_clearly(entry, data, enforced):
    response = _call(entry, _env(enforced=enforced), Request(*RANK, key="live_someone"))
    assert response.status == 503
    error = response.json()["error"]
    assert error["code"] == "access_store_not_configured"
    assert "access store not configured" in error["message"]
    assert data.reads == 0


def test_with_no_access_binding_anonymous_and_sandbox_are_unaffected(entry, data):
    assert _call(entry, _env(), Request(*RANK)).status == 200
    sandbox = _call(entry, _env(), Request(*RANK, key="test_x"))
    assert sandbox.status == 200 and sandbox.json()["sandbox"] is True


def test_with_no_tier_table_a_key_is_refused_and_anonymous_is_unaffected(
        entry, data, monkeypatch, tmp_path):
    import access_config
    monkeypatch.setattr(access_config, "DEFAULT_POLICY_PATH", tmp_path / "absent.json")
    monkeypatch.setitem(sys.modules, "tier_policy", None)
    env = _env(access=WorkersKV(), tier_policy=False)
    keyed = _call(entry, env, Request(*RANK, key="live_x"))
    assert keyed.status == 500
    assert keyed.json()["error"]["code"] == "access_not_configured"
    assert _call(entry, env, Request(*RANK)).status == 200


# ── enforcement on ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("endpoint", [RANK, POLICY], ids=["rank", "policy-check"])
def test_on_an_unkeyed_request_is_refused_and_told_how_to_get_a_key(entry, data, endpoint):
    response = _call(entry, _env(enforced="true", access=ExplodingKV()), Request(*endpoint))
    assert response.status == 401
    error = response.json()["error"]
    assert error["code"] == "missing_api_key"
    assert error["how_to_get_a_key"].startswith("https://")
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert data.reads == 0


def test_on_a_valid_key_is_served(entry, data):
    binding = WorkersKV()
    _issue(entry, binding, "free", "live_on")
    response = _call(entry, _env(enforced="true", access=binding), Request(*RANK, key="live_on"))
    assert response.status == 200
    assert response.headers["x-modelspec-tier"] == "free"


def test_on_the_sandbox_still_needs_no_store(entry, data):
    response = _call(entry, _env(enforced="true"), Request(*RANK, key="test_on"))
    assert response.status == 200 and response.json()["sandbox"] is True


@pytest.mark.parametrize("method", ["GET", "POST", "OPTIONS"])
def test_retired_internal_paths_use_the_generic_not_found_response(entry, method):
    env = _env()
    unknown = Request("/unknown-path", {})
    unknown.method = method
    expected = _call(entry, env, unknown)
    assert expected.status == 404
    for action in ("status", "export", "import", "unseal", "transfer"):
        request = Request(f"/internal/ledger/{action}", {})
        request.method = method
        response = _call(entry, env, request)
        assert response.status == expected.status
        body = expected.json()
        body["error"]["message"] = f"no endpoint at /internal/ledger/{action}"
        assert response.json() == body


def _auth_request(key=None, *, header="authorization", method="GET"):
    request = Request("/v1/auth-check", None, key=key, header=header)
    request.method = method
    return request


@pytest.mark.parametrize("enforced", ["false", "true"])
@pytest.mark.parametrize("tier", ["free", "paid", "dpf"])
@pytest.mark.parametrize("header", ["authorization", "x-api-key"])
def test_auth_check_returns_only_status_without_data_or_usage(entry, data, monkeypatch, enforced, tier, header):
    import access_keys

    binding = WorkersKV()
    key = "live_authentication"
    _issue(entry, binding, tier, key)
    before = dict(binding.values)
    env = _env(enforced=enforced, access=binding)
    env.BILLING_ENABLED = "true"
    env.X402_ENABLED = "true"
    env.CREDITS = ExplodingKV()

    class KeyStateOnly:
        """The ledger object answers the authoritative key state and nothing else."""

        def __init__(self):
            self.reads = 0

        async def key_state(self, fingerprint):
            self.reads += 1
            return None

        def __getattr__(self, name):
            pytest.fail(f"authentication must not use the credit ledger: {name}")

    authority = KeyStateOnly()
    monkeypatch.setattr(entry.credits, "ledger_from_env", lambda env: authority)
    for _ in range(12):
        response = _call(entry, env, _auth_request(key, header=header))
        assert response.status == 200
        assert response.json() == {"authenticated": True}
        assert response.headers["cache-control"] == "no-store"
        assert not any(name.startswith("ratelimit") for name in response.headers)
    assert binding.values == before
    assert binding.ops == [("get", access_keys.storage_name(key))] * 12
    assert authority.reads == 12
    assert data.reads == 0


@pytest.mark.parametrize("enforced", ["false", "true"])
@pytest.mark.parametrize("kind, status, code", [
    ("missing", 401, "missing_api_key"),
    ("unknown", 401, "invalid_api_key"),
    ("revoked", 403, "key_revoked"),
    ("sandbox", 400, "sandbox_not_available"),
    ("restricted", 400, "sandbox_not_available"),
    ("unbound", 503, "access_store_not_configured"),
    ("tier-missing", 500, "tier_not_configured"),
])
def test_auth_check_preserves_key_refusals(entry, data, enforced, kind, status, code):
    import access_keys
    import access_kv

    binding = WorkersKV()
    key = "live_authentication"
    env = _env(enforced=enforced, access=binding)
    if kind in {"revoked", "restricted", "tier-missing"}:
        _issue(entry, binding, "free", key)
    if kind == "missing":
        key = None
    elif kind == "sandbox":
        key = "test_authentication"
    elif kind == "revoked":
        asyncio.run(access_keys.revoke(access_kv.CloudflareKV(binding), key))
    elif kind == "restricted":
        policy = json.loads(TIERS)
        policy["tiers"]["free"]["live_data"] = False
        env.TIER_POLICY = json.dumps(policy)
    elif kind == "tier-missing":
        name = access_keys.storage_name(key)
        record = json.loads(binding.values[name])
        record["tier"] = "unconfigured"
        binding.values[name] = json.dumps(record)
    elif kind == "unbound":
        del env.ACCESS
    before = dict(binding.values)
    binding.ops.clear()

    response = _call(entry, env, _auth_request(key))

    assert response.status == status
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"
    assert response.json().get("authenticated") is not True
    assert binding.values == before
    assert all(op == "get" for op, _ in binding.ops)
    assert data.reads == 0


def test_auth_check_is_a_discoverable_get_operation(entry, data):
    assert "GET /v1/auth-check" in entry.ACCEPTED_ENDPOINTS
    response = _call(entry, _env(), _auth_request(method="POST"))
    assert response.status == 405
    assert response.json()["error"]["code"] == "method_not_allowed"
    assert response.json()["error"]["message"] == "/v1/auth-check takes GET, not POST"
    assert response.headers["cache-control"] == "no-store"
    assert data.reads == 0
