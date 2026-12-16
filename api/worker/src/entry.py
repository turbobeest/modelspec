"""The Worker's Cloudflare entry point (MODEL-68, MODEL-80, MODEL-685).

Thin router and runtime wiring. Per-domain handlers live in sibling modules
(`entry_exports.py`, `entry_http.py`, `routes_decision.py`, `routes_rank.py`,
`routes_billing.py`, `routes_credits.py`, `routes_signals.py`,
`routes_feedback.py`, `routes_post.py`) while every existing public/helper
symbol and `Default` method stays exported here for backwards compatibility.
"""

from __future__ import annotations

import functools
import hashlib  # noqa: F401 — re-exported on entry
import json
import re  # noqa: F401 — re-exported on entry
import time
from dataclasses import replace  # noqa: F401 — re-exported on entry
from datetime import UTC, datetime  # noqa: F401 — re-exported on entry
from io import BytesIO, StringIO, TextIOWrapper  # noqa: F401 — BytesIO/StringIO re-exported on entry
from urllib.parse import parse_qs, urlparse  # noqa: F401 — parse_qs re-exported on entry

# Load the private bundle before request schemas.
try:
    import bundled_data
except ModuleNotFoundError as exc:
    if exc.name != "bundled_data":
        raise

import access
import access_config
import access_keys
import access_kv
import access_limits  # noqa: F401 — re-exported on entry
import access_operator
import access_sandbox  # noqa: F401 — re-exported on entry
import agent_guide  # noqa: F401 — re-exported on entry
import billing
import billing_page  # noqa: F401 — re-exported on entry
import billing_stripe  # noqa: F401 — re-exported on entry
import body_json  # noqa: F401 — re-exported on entry
import catalogue_store
import credits
import decide_service
import decision_link
import display_vocabulary  # noqa: F401 — re-exported on entry
import entry_exports
import entry_http
import feedback_service  # noqa: F401 — re-exported on entry
import human_gate  # noqa: F401 — re-exported on entry
import kv_value
import outcome_service  # noqa: F401 — re-exported on entry
import policy_service
import rank_service as service
import routes_billing
import routes_credits
import routes_decision
import routes_feedback
import routes_outcomes
import routes_post
import routes_rank
import routes_signals
import signals_service  # noqa: F401 — re-exported on entry
import telemetry
import visitor
import visit_token
import x402
from credits_do import CreditsObject  # noqa: F401 — Wrangler class_name
from human_gate_do import HumanGateObject  # noqa: F401 — Wrangler class_name
from js import fetch  # noqa: F401 — re-exported & read via _MOD
from workers import Response, WorkerEntrypoint

from decision import hardware_fit  # noqa: F401 — re-exported on entry
from decision.json_stream import load_json  # noqa: F401 — re-exported on entry
from decision.registry import default as _decision_registry

CANDIDATES_PATH = "/api/rank/candidates.json"
HARDWARE_PATH = "/api/rank/hardware.json"
POLICY_PATH = "/api/policy/catalogue.json"
DECISION_SNAPSHOT_PATH = "/api/decision/snapshot.json.gz"
DECISION_HISTORY_TEMPLATE = "/api/decision/snapshots/{snapshot_id}.json.gz"
SNAPSHOT_KEY_VAR = "MODELSPEC_SNAPSHOT_KEY"
SIGNALS_ENABLED_VAR = "SIGNALS_ENABLED"
SIGNALS_HMAC_SECRET_VAR = "SIGNALS_HMAC_SECRET"
SIGNALS_READ_KEY_VAR = "SIGNALS_READ_KEY"
SIGNALS_BINDING = "SIGNALS"
FEEDBACK_ENABLED_VAR = "FEEDBACK_ENABLED"
FEEDBACK_BINDING = "FEEDBACK"
FEEDBACK_PEPPER_VAR = "FEEDBACK_LIMIT_PEPPER"
FEEDBACK_DEV_ORIGINS_VAR = "FEEDBACK_DEV_ORIGINS"
OUTCOME_UPLOAD_ENABLED_VAR = "OUTCOME_UPLOAD_ENABLED"
OUTCOMES_BINDING = "OUTCOMES"
OUTCOME_PEPPER_VAR = "OUTCOME_PEPPER"
OUTCOME_DEV_ORIGINS_VAR = "OUTCOME_DEV_ORIGINS"

KV_MANIFEST = "determinations/manifest"
KV_COMMERCIAL_USE = "determinations/commercial_use"
KV_RESIDENCY = "determinations/residency"

ACCESS_BINDING = "ACCESS"
ACCESS_ENFORCED_VAR = "ACCESS_ENFORCED"
BILLING_ENABLED_VAR = "BILLING_ENABLED"
STRIPE_WEBHOOK_SECRET_VAR = "STRIPE_WEBHOOK_SECRET"
STRIPE_SECRET_KEY_VAR = "STRIPE_SECRET_KEY"

ACCEPTED_ENDPOINTS = (
    "POST /v1/rank", "POST /v1/decide", "POST /v1/compare", "POST /v1/compare-models",
    "POST /v1/policy-check", "POST /v1/hardware-fit", "POST /v1/feedback", "DELETE /v1/feedback",
    "POST /v1/outcomes", "DELETE /v1/outcomes", "GET /v1/health",
    "POST /v1/signals", "POST /v1/signals/discovered",
    "GET /v1/signals/pending", "POST /v1/signals/ack",
    "GET /v1/credits", "GET /v1/human-status", "GET /v1/auth-check",
    "POST /v1/billing/checkout", "POST /v1/billing/stripe-webhook",
    "GET /v1/billing/claim", "POST /v1/billing/claim", "POST /v1/billing/rotate",
)

POST_ENDPOINTS = ("/v1/rank", "/v1/decide", "/v1/compare", "/v1/compare-models", "/v1/policy-check", "/v1/hardware-fit")

CORS_ORIGINS = frozenset({
    "https://modelspec.dev",
    "https://www.modelspec.dev",
    "https://internal.modelspec-ax6.pages.dev",
})

EXPORT_TTL_SECONDS = 300

_cache: dict[str, object] = {"at": 0.0, "candidates": None, "hardware": None,
                            "prepared": None, "error": None}
_policy_cache: dict[str, object] = {"at": 0.0, "catalogue": None, "error": None}
_decision_holders: dict[str, object] = {}
_store_cache: dict[str, object] = {"at": 0.0, "store": None, "error": None,
                                   "state": None, "message": None}

STORE_UNBOUND = "unbound"
STORE_EMPTY = "empty"
STORE_LOADED = "loaded"
STORE_BROKEN = "broken"

STORE_MESSAGES = {
    STORE_UNBOUND: "no DETERMINATIONS KV binding on this deployment",
    STORE_EMPTY: (f"no determinations loaded yet: {KV_MANIFEST} is not in the "
                  "namespace; run api/worker/load_determinations.py"),
}

_absent = kv_value.absent
_VOCABULARY_LOOKUP_KEYS = routes_decision.VOCABULARY_LOOKUP_KEYS
_Fetched = entry_exports._Fetched
_DecisionTransport = entry_http._DecisionTransport


class _ModuleProxy:
    """Live view over this `entry.py` module's namespace for split helpers."""

    def __init__(self, namespace: dict):
        object.__setattr__(self, "_ns", namespace)

    def __getattr__(self, name: str):
        ns = object.__getattribute__(self, "_ns")
        if name in ns:
            return ns[name]
        raise AttributeError(name)

    def __setattr__(self, name: str, value) -> None:
        object.__getattribute__(self, "_ns")[name] = value


_MOD = _ModuleProxy(globals())


def _has_bundled_data() -> bool:
    return globals().get("bundled_data") is not None


def _accepted_endpoints(env) -> list[str]:
    """ACCEPTED_ENDPOINTS plus the routes this deployment switches on."""
    return [*ACCEPTED_ENDPOINTS,
            *(["POST /v1/visit-token"] if visit_token.enabled(env) else []),
            *(["GET /v1/vocabulary", "GET /v1/models/{model_id}"]
              if (_has_bundled_data() or catalogue_store.is_configured(env)) else [])]


# Cloudflare captures top-level Python work in its deployment memory snapshot.
# No network or deployment secret is needed to parse/index the bundled bytes.
# The first request still authenticates their checked hash with the runtime key.
_decision_registry()
_bundled_decision_snapshot = None
_bundled_decision_holder = None
_bundled_successor_metadata = None
_bundled_vocabulary = None
_bundled_vocabulary_text = None
if globals().get("bundled_data") is not None:
    _snapshot_bytes = bundled_data.read(DECISION_SNAPSHOT_PATH)
    if _snapshot_bytes is not None:
        _bundled_decision_snapshot = decide_service.load_snapshot_bytes(
            _snapshot_bytes, key=None, public_keys={}, include_archive=True,
            source="bundled decision snapshot",
        )
    del _snapshot_bytes
    _bundled_successor_metadata = getattr(bundled_data, "SNAPSHOTS", {}).get(
        "/api/decision/snapshot-successor.json.gz")
    _vocabulary_bytes = bundled_data.read("/api/decision/vocabulary.json")
    if _vocabulary_bytes is not None:
        _bundled_vocabulary_text = _vocabulary_bytes.decode("utf-8")
        _bundled_vocabulary = json.loads(_bundled_vocabulary_text)
    del _vocabulary_bytes

_isolate_served = False


def _decide_service():
    return decide_service


# Export/snapshot/KV helpers re-exported on `entry` for callers and tests.
_bundled_stream = entry_exports.bundled_stream
_bundled_read = functools.partial(entry_exports.bundled_read, _MOD)
_get_json = functools.partial(entry_exports.get_json, _MOD)
_snapshot_fetcher = functools.partial(entry_exports.snapshot_fetcher, _MOD)
_load_bundled_successor = functools.partial(entry_exports.load_bundled_successor, _MOD)
_decision_holder = functools.partial(entry_exports.decision_holder, _MOD)
_load_export = functools.partial(entry_exports.load_export, _MOD)
_read_rank_export = functools.partial(entry_exports.read_rank_export, _MOD)
_read_policy_catalogue = functools.partial(entry_exports.read_policy_catalogue, _MOD)
_load_policy_catalogue = functools.partial(entry_exports.load_policy_catalogue, _MOD)
_store_state = functools.partial(entry_exports.store_state, _MOD)
_load_determinations = functools.partial(entry_exports.load_determinations, _MOD)

# Billing/overage/HTTP/CORS/compression helpers re-exported on `entry`.
_billing_unconfigured = routes_billing.billing_unconfigured
_billing_unreadable = functools.partial(routes_billing.billing_unreadable, _MOD)
_catalog_rate_limited = functools.partial(routes_credits.catalog_rate_limited, _MOD)
_post_overage = functools.partial(routes_billing.post_overage, _MOD)
_stripe_http = functools.partial(routes_billing.stripe_http, _MOD)
_known_hardware_for_sandbox = entry_http.known_hardware_for_sandbox
_sandbox_key_presented = routes_decision.sandbox_key_presented
_vocabulary_lookup = routes_decision.vocabulary_lookup
_verify_turnstile = functools.partial(entry_http.verify_turnstile, _MOD)
_hardware_fit_error = entry_http.hardware_fit_error
_json_response = functools.partial(entry_http.json_response, _MOD)
_snapshot_response_headers = functools.partial(entry_http.snapshot_response_headers, _MOD)
_decision_response = functools.partial(entry_http.decision_response, _MOD)
_cors_headers = functools.partial(entry_http.cors_headers, _MOD)
_options_response = functools.partial(entry_http.options_response, _MOD)
_html_response = functools.partial(entry_http.html_response, _MOD)
_response_encoding = entry_http.response_encoding
_compress_response = functools.partial(entry_http.compress_response, _MOD)

# Bundled exports cannot change within this deployment. Prepare them in the
# deployment memory snapshot, as we already do for the decision snapshot.
if globals().get("bundled_data") is not None:
    _rank_source = _bundled_stream(bundled_data, CANDIDATES_PATH)
    if _rank_source is not None:
        with TextIOWrapper(_rank_source, encoding="utf-8") as _rank_stream:
            _rank_export, _prepared = service.load_rank_export(_rank_stream)
        _hardware_bytes = None
        try:
            _hardware_bytes = bundled_data.read(HARDWARE_PATH)
            _hardware = json.loads(_hardware_bytes) if _hardware_bytes else None
        except Exception:  # noqa: BLE001 - optional, just as in _load_export
            _hardware = None
        _cache.update(candidates=_rank_export,
                      hardware=_hardware,
                      prepared=_prepared)
        del _rank_export, _prepared, _hardware_bytes, _hardware
    del _rank_source


def _exempt(tier) -> bool:
    return (tier is not None and tier.paid and tier.live_data
            and (tier.unlimited or tier.credits_exempt))


def _entitlement(tier, *, funded: bool = False) -> str:
    """Which store this request may read. The one place the private store is granted."""
    if funded:
        return policy_service.ENTITLEMENT_DETERMINATIONS
    if _exempt(tier):
        return policy_service.ENTITLEMENT_DETERMINATIONS
    return policy_service.ENTITLEMENT_PUBLIC


def _access_store(env):
    binding = getattr(env, ACCESS_BINDING, None)
    if binding is None:
        return access_kv.UnboundKV(ACCESS_BINDING)
    return access_kv.CloudflareKV(binding)


def _signals_store(env):
    binding = getattr(env, SIGNALS_BINDING, None)
    if binding is None:
        return _access_store(env)
    if isinstance(binding, (access_kv.CloudflareKV, access_kv.MemoryKV, access_kv.UnboundKV)):
        return binding
    return access_kv.CloudflareKV(binding)


def _rate_limiter(env):
    ledger = credits.ledger_from_env(env)
    return None if isinstance(ledger, credits.UnboundLedger) else ledger


def _key_authority(env):
    return billing.key_authority(credits.ledger_from_env(env))


def _site_free_visitor(request, api_key: str | None, enabled: bool, env=None) -> str | None:
    """Return the anonymous meter key for an admitted browser request."""
    if (api_key is not None or not enabled or visit_token.enabled(env)
            or access.enforcement(getattr(env, ACCESS_ENFORCED_VAR, None))):
        return None
    origin = str(request.headers.get("origin") or request.headers.get("Origin") or "")
    if origin not in CORS_ORIGINS:
        return None
    return visitor.visitor_id_for(request, env)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        global _isolate_served
        cold = not _isolate_served
        _isolate_served = True
        started_ms = telemetry.monotonic_ms()
        cf_ray = telemetry.cf_ray_from(request)
        route = urlparse(str(request.url)).path.rstrip("/") or "/"
        method = str(request.method).upper()
        with (
            telemetry.request_context(cf_ray=cf_ray, route=route, method=method),
            catalogue_store.use_env(getattr(self, "env", None)),
        ):
            try:
                response = await self._fetch(request)
            except Exception as exc:
                auth_mode = telemetry.infer_auth_mode(request, path=route)
                telemetry.log_error(
                    event="unhandled_exception",
                    where="entry.fetch",
                    exc=exc,
                    status=500,
                    auth_mode=auth_mode,
                    error_code="internal_error",
                )
                telemetry.log_request(
                    cf_ray=cf_ray,
                    route=route,
                    method=method,
                    status=500,
                    latency_ms=telemetry.elapsed_ms(started_ms),
                    auth_mode=auth_mode,
                    error_code="internal_error",
                )
                raise
            return entry_http.finalize_fetch_response(
                _MOD, request, response, cold=cold, started_ms=started_ms,
                cf_ray=cf_ray, route=route, method=method)

    async def _fetch(self, request):
        service_commit = str(getattr(self.env, "BUILD_COMMIT", "") or "unknown")
        origin = str(getattr(self.env, "EXPORT_ORIGIN", "") or "https://modelspec.dev")
        path = urlparse(str(request.url)).path.rstrip("/") or "/"
        method = str(request.method).upper()

        if path == "/v1/auth-check":
            return await routes_post.handle_auth_check(self, _MOD, request, path, method, service_commit)
        if path == "/v1/decision-link" and decision_link.enabled(self.env):
            return await self._decision_link(request, method, origin, service_commit)

        decider = _decide_service() if path in ("/v1/decide", "/v1/compare", "/v1/compare-models") else None
        decision_transport = _DecisionTransport()

        if decider is not None and method == "OPTIONS":
            headers = _cors_headers(request, self.env)
            if not headers:
                return _json_response(service.HTTP_NOT_FOUND, {
                    **decider.version_fields(path.rsplit("/", 1)[-1]),
                    "endpoint": path.rsplit("/", 1)[-1],
                    "snapshot": None,
                    "error": {"code": "origin_not_allowed",
                              "message": f"this origin may not call {path}"},
                })
            return Response("", status=204, headers=headers)

        if path == "/v1/visit-token" and visit_token.enabled(self.env):
            return await routes_decision.handle_visit_token(self, _MOD, request, path, method, service_commit)
        if path == "/v1/vocabulary" and (
            _has_bundled_data()
            or catalogue_store.is_configured(self.env)
            or _sandbox_key_presented(request, self.env)
        ):
            return await routes_decision.handle_vocabulary(
                self, _MOD, request, path, method, service_commit, origin)
        if (path == "/v1/models" or path.startswith("/v1/models/")) and (
            _has_bundled_data()
            or catalogue_store.is_configured(self.env)
            or _sandbox_key_presented(request, self.env)
        ):
            return await routes_decision.handle_model(
                self, _MOD, request, path, method, service_commit, origin)
        if path == "/v1/feedback":
            return await self._feedback(request, method, service_commit)
        if path == "/v1/outcomes":
            return await routes_outcomes.handle_outcomes(self, _MOD, request, method, service_commit)
        if path == "/v1/human-status":
            return await self._human_status(request, method)
        if path == "/v1/health":
            if method == "OPTIONS":
                return _options_response(request, self.env, "GET, HEAD, OPTIONS")
            if method not in ("GET", "HEAD"):
                return self._method_not_allowed(service_commit, path, "GET", method)
            return await self._health(service_commit, origin)
        if path == "/v1/signals" or path.startswith("/v1/signals/"):
            return await self._signals(request, path, method, service_commit)
        if path.startswith("/v1/billing/"):
            return await self._billing(request, path, method, service_commit)
        if path == "/v1/credits":
            if method == "OPTIONS":
                return _options_response(request, self.env, "GET, HEAD, OPTIONS")
            if method not in ("GET", "HEAD"):
                return self._method_not_allowed(service_commit, path, "GET", method)
            return await self._credits(request, service_commit, origin)

        operator_secret = (access_operator.configured_secret(self.env)
                           if path == access_operator.PATH else None)
        if operator_secret is not None:
            return await routes_post.handle_operator(
                self, _MOD, request, method, operator_secret, service_commit)

        if path not in POST_ENDPOINTS:
            return _json_response(service.HTTP_NOT_FOUND, {
                "schema_version": service.SCHEMA_VERSION,
                "service_commit": service_commit,
                "error": {"code": "not_found", "message": f"no endpoint at {path}",
                          "accepted": _accepted_endpoints(self.env)},
                "result": [],
            })
        if method == "OPTIONS":
            return _options_response(request, self.env, "POST, OPTIONS")
        if method != "POST":
            return self._method_not_allowed(service_commit, path, "POST", method)

        payload, error_response = await routes_post.read_and_parse_post_body(
            _MOD, request, path, decider, service_commit, origin, self.env)
        if error_response is not None:
            return error_response

        api_key = access_keys.extract(lambda name: request.headers.get(name))
        receipt_on = routes_post.attestation_signer.savings_receipt_enabled(self.env)
        require_key = path in ("/v1/compare-models", "/v1/hardware-fit") or (
            path == "/v1/decide" and isinstance(payload, dict)
            and (
                payload.get("router_config") is not None
                or (receipt_on and payload.get("savings_receipt") is not None)
            )
        )
        envelope, _anonymous, _live, _live_unfunded, sandbox, decision_sandboxed = (
            routes_post.build_post_handlers(
                self, _MOD, request, path, payload, decider,
                decision_transport, service_commit, origin))

        browser_response = await routes_post.admit_browser_decide(
            self, _MOD, request, path, require_key, api_key, payload, decider,
            envelope, origin, decision_transport, _anonymous)
        if browser_response is not None:
            return browser_response

        x402_trace = x402.ChargeTrace()
        free_visitor = None if require_key else _site_free_visitor(
            request, api_key, x402.load_config(self.env).enabled, self.env)
        anonymous = (
            _anonymous
            if free_visitor is not None
            else self._x402_wrap(_anonymous, request, path, api_key, envelope,
                                 payload, x402_trace, keyed=False)
        )
        live = self._x402_wrap(_live, request, path, api_key, envelope,
                               payload, x402_trace, keyed=True,
                               produce_unfunded=_live_unfunded)

        outcome = await access.gate(
            api_key=access_keys.extract(lambda name: request.headers.get(name)),
            enforced=access.enforcement(getattr(self.env, ACCESS_ENFORCED_VAR, None)),
            require_key=require_key,
            kv=_access_store(self.env), authority=_key_authority(self.env),
            rate_limiter=_rate_limiter(self.env),
            load_policy=lambda: access_config.load_policy(self.env),
            anonymous=anonymous, live=live, sandbox=sandbox, envelope=envelope,
            limits_for=self._limits_for(api_key),
            anonymous_id=free_visitor,
        )
        outcome = await routes_post.reseal_post_outcome(outcome, self.env, decider)
        return routes_post.finalize_post_response(
            _MOD, request, path, decider, outcome, x402_trace,
            decision_sandboxed, origin, decision_transport, self.env)

    async def _meter_catalog_read(self, api_key, outcome, cors):
        return await routes_credits.meter_catalog_read(self, _MOD, api_key, outcome, cors)

    async def _serve_catalog_as_free(self, outcome, cors, policy):
        return await routes_credits.serve_catalog_as_free(self, _MOD, outcome, cors, policy)

    def _credit_params(self, path: str, payload=None) -> tuple[int, int, str]:
        return routes_credits.credit_params(self, path, payload)

    def _limits_for(self, api_key):
        return routes_credits.limits_for(self, _MOD, api_key)

    async def _signals(self, request, path: str, method: str, service_commit: str):
        return await routes_signals.handle_signals(self, _MOD, request, path, method, service_commit)

    async def _human_status(self, request, method):
        return await routes_decision.handle_human_status(self, _MOD, request, method)

    async def _feedback(self, request, method: str, service_commit: str):
        return await routes_feedback.handle_feedback(self, _MOD, request, method, service_commit)

    def _x402_wrap(self, produce, request, path, api_key, envelope, payload, trace, *,
                   keyed: bool, produce_unfunded=None):
        return routes_credits.x402_wrap(
            self, _MOD, produce, request, path, api_key, envelope, payload, trace,
            keyed=keyed, produce_unfunded=produce_unfunded)

    async def _credits(self, request, service_commit: str, origin: str):
        return await routes_credits.handle_credits(self, _MOD, request, service_commit, origin)

    async def _billing(self, request, path: str, method: str, service_commit: str):
        return await routes_billing.handle_billing(self, _MOD, request, path, method, service_commit)

    async def _rank(self, payload, service_commit: str, origin: str):
        return await routes_rank.handle_rank(_MOD, payload, service_commit, origin)

    async def _hardware_fit(self, payload, origin: str, expected: str | None = None):
        return await routes_decision.handle_hardware_fit(self, _MOD, payload, origin, expected)

    def _sandbox_vocabulary(self, request, method: str, headers: dict, *, model_id: str | None = None) -> Response:
        return routes_decision._sandbox_vocabulary(_MOD, request, method, headers, model_id=model_id)

    async def _decide(self, payload, origin: str, expected: str | None = None,
                      transport: _DecisionTransport | None = None, *, compare_models: bool = False):
        return await routes_decision.handle_decide(
            self, _MOD, payload, origin, expected, transport, compare_models=compare_models)

    async def _decision_link(self, request, method, origin, service_commit):
        return await routes_decision.handle_decision_link(self, _MOD, request, method, origin, service_commit)

    async def _compare(self, payload, origin: str, expected: str | None = None):
        return await routes_decision.handle_compare(self, _MOD, payload, origin, expected)

    def _method_not_allowed(self, service_commit: str, path: str,
                            takes: str, method: str) -> Response:
        return _json_response(service.HTTP_METHOD_NOT_ALLOWED, {
            "schema_version": service.SCHEMA_VERSION,
            "service_commit": service_commit,
            "error": {"code": "method_not_allowed",
                      "message": f"{path} takes {takes}, not {method}"},
            "result": [],
        })

    async def _policy_check(self, payload, service_commit: str, origin: str,
                            entitlement: str = policy_service.ENTITLEMENT_PUBLIC) -> Response:
        return _json_response(*await self._policy_answer(payload, service_commit, origin, entitlement))

    async def _policy_answer(self, payload, service_commit: str, origin: str,
                             entitlement: str):
        return await routes_rank.handle_policy_answer(self, _MOD, payload, service_commit, origin, entitlement)

    async def _health(self, service_commit: str, origin: str) -> Response:
        return await routes_rank._health(self, _MOD, service_commit, origin)

    async def _determinations_health(self) -> dict:
        return await routes_rank._determinations_health(self, _MOD)
