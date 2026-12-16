"""POST data endpoint body validation, handler assembly, and response finalization.

Split out of `entry.py` so `Default._fetch` remains a thin, readable router
while `access.gate(...)` continues to live directly in `entry.py`.
"""

from __future__ import annotations

import dataclasses

import access
import access_config
import access_keys
import access_operator
import access_sandbox
import attestation_signer
import body_json
import decide_service
import human_gate
import policy_service
import rank_service as service
import telemetry
import visit_token
import x402
from decision import hardware_fit


async def handle_auth_check(worker, entry_mod, request, path: str, method: str, service_commit: str):
    """Verify a live API key for MCP/CLI static reads (`GET /v1/auth-check`)."""
    if method == "OPTIONS":
        return entry_mod._options_response(request, worker.env, "GET, OPTIONS")
    if method != "GET":
        return worker._method_not_allowed(service_commit, path, "GET", method)

    async def authenticated(*args):
        return 200, {"authenticated": True}

    async def skip_auth_limits(record, tier):
        return True

    outcome = await access.gate(
        api_key=access_keys.extract(lambda name: request.headers.get(name)),
        enforced=True, require_key=True, require_live_data=True,
        kv=entry_mod._access_store(worker.env), authority=entry_mod._key_authority(worker.env),
        load_policy=lambda: access_config.load_policy(worker.env),
        anonymous=authenticated, live=authenticated,
        sandbox=lambda: access.refusal(
            access.SANDBOX_NOT_AVAILABLE,
            "Use a key authorized for live catalogue data.", envelope={}),
        skip_limits=skip_auth_limits,
    )
    return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)


async def handle_operator(worker, entry_mod, request, method: str, operator_secret: str,
                          service_commit: str):
    """MODEL-627: operator scripts write the authoritative key state."""
    if method == "OPTIONS":
        return entry_mod.Response("", status=403, headers={})
    outcome = await access_operator.handle(
        method=method, authorization=request.headers.get("authorization"),
        request=request, secret=operator_secret,
        kv=entry_mod._access_store(worker.env), authority=entry_mod._key_authority(worker.env),
        load_policy=lambda: access_config.load_policy(worker.env))
    return entry_mod._json_response(outcome.status, {
        "schema_version": service.SCHEMA_VERSION,
        "service_commit": service_commit, **outcome.body})


async def read_and_parse_post_body(entry_mod, request, path: str, decider,
                                   service_commit: str, origin: str, env):
    """Read, size-check, and JSON-parse a POST data endpoint body.

    Returns ``(payload, None)`` on success, or ``(None, response)`` when the
    body exceeds the endpoint limit or is invalid JSON.
    """
    max_body = (
        policy_service.MAX_BODY_BYTES
        if path == "/v1/policy-check"
        else decide_service.MAX_BODY_BYTES
        if path == "/v1/hardware-fit"
        else decider.MAX_BODY_BYTES
        if decider is not None
        else service.MAX_BODY_BYTES
    )
    # None: the runtime refused to buffer the body; it is over every limit.
    raw = await body_json.read_text(request)
    if raw is None or len(raw.encode("utf-8")) > max_body:
        if path == "/v1/hardware-fit":
            return None, entry_mod._json_response(*entry_mod._hardware_fit_error(
                "payload_too_large", f"the body must be at most {max_body} bytes",
                status=service.HTTP_PAYLOAD_TOO_LARGE,
            ))
        response = {
            "schema_version": service.SCHEMA_VERSION,
            "service_commit": service_commit,
            "error": {"code": "payload_too_large",
                      "message": f"the body must be at most {max_body} bytes"},
            "result": [],
        }
        if decider is not None:
            response = decider.error_response(
                "payload_too_large",
                f"the body must be at most {max_body} bytes",
                status=service.HTTP_PAYLOAD_TOO_LARGE,
                snapshot_id=None,
                endpoint=path.rsplit("/", 1)[-1],
            )[1]
            return None, entry_mod._decision_response(
                service.HTTP_PAYLOAD_TOO_LARGE, response, entry_mod._cors_headers(request, env)
            )
        return None, entry_mod._json_response(service.HTTP_PAYLOAD_TOO_LARGE, response)

    try:
        payload = body_json.loads(raw) if raw.strip() else None
    except ValueError as exc:
        if path == "/v1/hardware-fit":
            status, body = entry_mod._hardware_fit_error(
                "invalid_request", f"the body is not valid JSON: {exc}")
        elif path == "/v1/policy-check":
            status, body = policy_service.error_response(
                policy_service.RequestError(
                    "invalid_request", f"the body is not valid JSON: {exc}"),
                None, service_commit, origin)
        elif decider is not None:
            status, body = decider.error_response(
                "invalid_request",
                f"the body is not valid JSON: {exc}",
                status=decider.HTTP_BAD_REQUEST,
                snapshot_id=None,
                endpoint=path.rsplit("/", 1)[-1],
            )
            return None, entry_mod._decision_response(status, body, entry_mod._cors_headers(request, env))
        else:
            status, body = service.error_response(
                service.RequestError(
                    "invalid_request", f"the body is not valid JSON: {exc}"),
                None, service_commit, origin)
        return None, entry_mod._json_response(status, body)
    return payload, None


def build_post_handlers(worker, entry_mod, request, path: str, payload, decider,
                        decision_transport, service_commit: str, origin: str):
    """Build `(envelope, _anonymous, _live, _live_unfunded, sandbox, decision_sandboxed)`."""
    #: Set when a `test_` key is answered from the sandbox decision snapshot.
    decision_sandboxed: list[bool] = []
    if path == "/v1/policy-check":
        envelope = policy_service._envelope({}, service_commit, origin)

        async def _anonymous():
            return await worker._policy_answer(payload, service_commit, origin,
                                               entry_mod._entitlement(None))

        async def _live(record, tier):
            return await worker._policy_answer(payload, service_commit, origin,
                                               entry_mod._entitlement(tier, funded=True))

        async def _live_unfunded(record, tier):
            return await worker._policy_answer(payload, service_commit, origin,
                                               entry_mod._entitlement(tier, funded=False))

        def sandbox():
            # MODEL-675: the real check over a synthetic catalogue and store.
            return access_sandbox.policy_response(
                payload, service_commit=service_commit, origin=origin)
    elif path == "/v1/hardware-fit":
        envelope = {
            "hardware_fit_version": hardware_fit.VERSION,
            "endpoint": hardware_fit.ENDPOINT,
            "snapshot": getattr(entry_mod._decision_holder(origin).snapshot, "snapshot_id", None),
            "service_commit": service_commit,
            "export_origin": origin,
        }
        sent = request.headers.get(decide_service.SNAPSHOT_HEADER)
        expected = None if entry_mod._absent(sent) else str(sent).strip()

        async def _anonymous():
            return await worker._hardware_fit(payload, origin, expected)

        async def _live(record, tier):
            return await worker._hardware_fit(payload, origin, expected)

        async def _live_unfunded(record, tier):
            if human_gate.enabled(worker.env):
                return entry_mod._hardware_fit_error(
                    "payment_required", "Machine hardware checks require remaining paid credits. "
                    "Use a funded API key or the paid MCP service.", status=402,
                    snapshot_id=envelope["snapshot"])
            return await worker._hardware_fit(payload, origin, expected)

        def sandbox():
            return access.refusal(
                access.SANDBOX_NOT_AVAILABLE,
                "the sandbox has no synthetic hardware workloads; use a live key",
                envelope=envelope,
            )
    elif decider is not None:
        endpoint = path.rsplit("/", 1)[-1]
        envelope = {
            **decider.version_fields(endpoint),
            "endpoint": endpoint,
            "snapshot": getattr(entry_mod._decision_holder(origin).snapshot, "snapshot_id", None),
            "service_commit": service_commit,
            "export_origin": origin,
        }

        sent = request.headers.get(decider.SNAPSHOT_HEADER)
        expected = None if entry_mod._absent(sent) else str(sent).strip()

        async def _answer():
            if path == "/v1/compare":
                return await worker._compare(payload, origin, expected)
            if path == "/v1/compare-models":
                return await worker._decide(payload, origin, expected, compare_models=True)
            return await worker._decide(payload, origin, expected, decision_transport)

        async def _anonymous():
            return await _answer()

        async def _live(record, tier):
            return await _answer()

        async def _live_unfunded(record, tier):
            if path in ("/v1/decide", "/v1/compare-models") and human_gate.enabled(worker.env):
                return decider.error_response(
                    "payment_required", "Machine decisions require remaining paid credits. "
                    "Use a funded API key or the paid MCP service.",
                    status=402, snapshot_id=envelope["snapshot"], endpoint=endpoint)
            return await _answer()

        def sandbox():
            if path != "/v1/decide":
                return access.refusal(
                    access.SANDBOX_NOT_AVAILABLE,
                    "the sandbox answers " + ", ".join(access_sandbox.ENDPOINTS)
                    + f"; {path} needs a live key",
                    envelope=envelope,
                )
            # MODEL-675: the shared engine over the synthetic snapshot.
            # Its body names that snapshot, so the response headers do too.
            decision_sandboxed.append(True)
            try:
                snapshot = access_sandbox.decision_snapshot()
            except access_sandbox.SandboxDataMissing as exc:
                return decider.no_snapshot(str(exc))
            if attestation_signer.savings_receipt_enabled(worker.env):
                return decider.decide(
                    payload,
                    snapshot,
                    expected_snapshot=expected,
                    savings_receipt_enabled=True,
                    service_commit=service_commit,
                )
            return decider.decide(payload, snapshot, expected_snapshot=expected)
    else:
        envelope = service._envelope({}, service_commit, origin)

        async def _anonymous():
            return await worker._rank(payload, service_commit, origin)

        async def _live(record, tier):
            return await worker._rank(payload, service_commit, origin)

        async def _live_unfunded(record, tier):
            return await worker._rank(payload, service_commit, origin)

        def sandbox():
            try:
                parsed = service.parse_request(payload,
                                               entry_mod._known_hardware_for_sandbox(payload))
            except service.RequestError as exc:
                return service.error_response(exc, None, service_commit, origin)
            return access_sandbox.rank_response(parsed, envelope=envelope)

    return envelope, _anonymous, _live, _live_unfunded, sandbox, decision_sandboxed


async def admit_browser_decide(worker, entry_mod, request, path: str, require_key: bool,
                               api_key, payload, decider, envelope, origin: str,
                               decision_transport, _anonymous):
    """Handle visit-token or human-gate admission for unkeyed browser `/v1/decide` calls.

    Returns a Response when handled (admitted or refused), or ``None`` to fall
    through to `access.gate`.
    """
    if path == "/v1/decide" and not require_key and api_key is None and visit_token.enabled(worker.env) and request.headers.get(visit_token.HEADER):
        status, code, message, gate_headers = await visit_token.admit(
            request, worker.env, entry_mod.CORS_ORIGINS, "decide", payload)
        if status == 200:
            status, body = await _anonymous()
            return entry_mod._decision_response(status, body, {
                **gate_headers, **entry_mod._decision_holder(origin).headers(),
                **entry_mod._cors_headers(request, worker.env),
            }, decision_transport)
        if not (code == "visit_token_invalid" and not access.enforcement(
                getattr(worker.env, entry_mod.ACCESS_ENFORCED_VAR, None))):
            return entry_mod._json_response(
                status, {**envelope, "error": {"code": code, "message": message}},
                {**gate_headers, **entry_mod._cors_headers(request, worker.env)})

    if path == "/v1/decide" and not require_key and api_key is None and human_gate.enabled(worker.env) and not visit_token.enabled(worker.env):
        site_origin = str(request.headers.get("origin") or "") in entry_mod.CORS_ORIGINS
        # Other callers can still pay per call through x402 when it is on.
        if site_origin or not x402.load_config(worker.env).enabled:
            status, code, message, gate_headers = await human_gate.admit(
                request, worker.env, entry_mod.CORS_ORIGINS, entry_mod._verify_turnstile, payload)
            if status == 200:
                status, body = await _anonymous()
            else:
                return entry_mod._json_response(status, {
                    "contract_version": decider.contract.CONTRACT_VERSION,
                    "endpoint": "decide",
                    "snapshot": None,
                    "error": {"code": code, "message": message},
                }, {**gate_headers, **entry_mod._cors_headers(request, worker.env)})
            return entry_mod._decision_response(status, body, {
                **gate_headers, **entry_mod._decision_holder(origin).headers(),
                **entry_mod._cors_headers(request, worker.env),
            }, decision_transport)
    return None


async def reseal_post_outcome(outcome, env, decider=None):
    """Ensure ``attestation.decision_digest`` matches the final HTTP response body."""
    if outcome.status == 200 and isinstance(outcome.body, dict) and "attestation" in outcome.body:
        try:
            resealed = await attestation_signer.reseal_if_mutated(outcome.body, env)
        except attestation_signer.AttestationError as exc:
            telemetry.log_error(
                event="attestation_unavailable",
                where="routes_post.reseal_post_outcome",
                exc=exc,
                error_code="attestation_unavailable",
            )
            snap_id = outcome.body.get("snapshot") if isinstance(outcome.body, dict) else None
            if decider is not None:
                status, err_body = decider.error_response(
                    "attestation_unavailable",
                    "decision attestation signing is unavailable; retry without savings_receipt or later",
                    status=decider.HTTP_SERVICE_UNAVAILABLE,
                    snapshot_id=snap_id,
                )
            else:
                status = 503
                err_body = {
                    "error": {
                        "code": "attestation_unavailable",
                        "message": "decision attestation signing is unavailable",
                    }
                }
            return dataclasses.replace(outcome, status=status, body=err_body)
        if resealed is not outcome.body:
            return dataclasses.replace(outcome, body=resealed)
    return outcome


def finalize_post_response(entry_mod, request, path: str, decider, outcome, x402_trace,
                           decision_sandboxed: list[bool], origin: str,
                           decision_transport, env):
    """Wrap the `access.gate` outcome in the route's HTTP response and headers."""
    headers = {
        **(outcome.headers or {}),
        **x402.http_headers(
            outcome.status, outcome.body, settlement=x402_trace.settlement
        ),
    }
    if path in ("/v1/decide", "/v1/compare", "/v1/compare-models"):
        if outcome.status == decider.HTTP_SERVICE_UNAVAILABLE \
                and outcome.body.get("error") == "no_snapshot":
            headers["retry-after"] = str(decider.RETRY_AFTER_SECONDS)
        # A sandbox answer names the sandbox snapshot; the live holder's
        # headers (its snapshot, a stale refresh) describe another one.
        holder_headers = {} if decision_sandboxed else entry_mod._decision_holder(origin).headers()
        return entry_mod._decision_response(
            outcome.status, outcome.body,
            {**headers, **holder_headers, **entry_mod._cors_headers(request, env)},
            decision_transport,
        )
    if path == "/v1/hardware-fit":
        if (outcome.status == 503
                and outcome.body.get("error", {}).get("code") == "no_snapshot"):
            headers["retry-after"] = str(decide_service.RETRY_AFTER_SECONDS)
        headers.update(entry_mod._decision_holder(origin).headers())
        headers.update(entry_mod._cors_headers(request, env))
        return entry_mod._json_response(
            outcome.status, outcome.body,
            entry_mod._snapshot_response_headers(outcome.body, headers),
        )
    return entry_mod._json_response(outcome.status, outcome.body, headers)
