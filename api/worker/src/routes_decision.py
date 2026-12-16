"""Decision, compare, hardware-fit, vocabulary, visit-token, human-status, and decision-link routes.

Split out of `entry.py`. All runtime bindings and caches are accessed through
`entry_mod` so per-test stubs and monkeypatches on `entry` apply uniformly.
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, unquote, urlparse

import access
import access_config
import access_keys
import access_sandbox
import attestation_signer
import body_json
import catalogue_store
import credits
import decide_service
import decision_link
import display_vocabulary
import entry_exports
import human_gate
import rank_service as service
import telemetry
import visit_token
import x402
from decision import hardware_fit

VOCABULARY_LOOKUP_KEYS = ("section", "search", "id", "ids", "detail", "offset", "limit", "model_id")


def sandbox_key_presented(request, env) -> bool:
    """Does the request carry a sandbox (`test_`) key? By the prefix alone, as the gate decides.

    No KV read and no data. A bundle built without the catalogue (no `--data-dir`)
    still answers `GET /v1/vocabulary` for such a key from the sandbox data, which
    every bundle carries (MODEL-675); any other caller there gets the generic 404.
    A policy that fails to load counts as no: the route stays absent.
    """
    key = access_keys.normalise(access_keys.extract(lambda name: request.headers.get(name)))
    if key is None:
        return False
    try:
        return access_keys.is_sandbox(key, access_config.load_policy(env))
    except Exception:
        return False


def vocabulary_lookup(vocabulary: dict, text: str, request) -> str:
    """The served vocabulary text, narrowed by the request's lookup parameters.

    ``text`` is returned unchanged without one. A malformed lookup raises
    ``ValueError``, answered as ``400 invalid_request``. Shared by the live and
    the sandbox vocabulary (MODEL-675), so both refuse the same lookups.
    """
    query = parse_qs(urlparse(str(request.url)).query, keep_blank_values=True)
    if not any(key in query for key in VOCABULARY_LOOKUP_KEYS):
        return text
    if "model_id" in query:
        if any(key in query for key in VOCABULARY_LOOKUP_KEYS if key != "model_id"):
            raise ValueError("model_id cannot be combined with other vocabulary lookup parameters")
        if len(query["model_id"]) != 1:
            raise ValueError("model_id must be specified once")
        return json.dumps(
            display_vocabulary.lookup_model(vocabulary, query["model_id"][0]),
            ensure_ascii=False,
        )
    selected = display_vocabulary.lookup(
        vocabulary, section=query.get("section", ["starter"])[0],
        search=query.get("search", [""])[0],
        ids=[*query.get("id", []), *(item for value in query.get("ids", []) for item in value.split(","))],
        detail=query.get("detail", ["compact"])[0],
        offset=int(query.get("offset", ["0"])[0]),
        limit=int(query.get("limit", ["20"])[0]),
    )
    return json.dumps({"facets": [], "domains": [], "templates": [], "models": {}, "estate": {},
                       **selected}, ensure_ascii=False)


def _single_model_text(vocabulary: dict, model_id: str) -> tuple[int, str | dict]:
    """Resolve one model id against the trimmed display vocabulary."""
    try:
        body = display_vocabulary.model_response(vocabulary, model_id)
    except ValueError as exc:
        return 400, {"error": {"code": "invalid_request", "message": str(exc)}}
    if body is None:
        return 404, {"error": {"code": "model_not_found", "message": f"unknown model {model_id}"}}
    return 200, json.dumps(body, ensure_ascii=False)


def _sandbox_vocabulary(entry_mod, request, method: str, headers: dict, *, model_id: str | None = None):
    """``GET /v1/vocabulary`` and ``GET /v1/models/<id>`` for a ``test_`` key (MODEL-675).

    The vocabulary of the sandbox decision snapshot, narrowed and refused by
    the same lookup rules as the live one. No snapshot holder, meter, KV or
    ledger is touched, and nothing is cached: a client cache must never
    hand a later live-key request the synthetic vocabulary.
    """
    try:
        vocabulary, text = access_sandbox.vocabulary()
    except access_sandbox.SandboxDataMissing as exc:
        return entry_mod._json_response(service.HTTP_BAD_GATEWAY, {"error": {
            "code": "export_unavailable", "message": str(exc)}}, headers)
    if model_id is not None:
        status, payload = _single_model_text(vocabulary, model_id)
        if status != 200:
            return entry_mod._json_response(status, payload, headers)
        text = payload
    else:
        try:
            text = entry_mod._vocabulary_lookup(vocabulary, text, request)
        except ValueError as exc:
            return entry_mod._json_response(400, {"error": {"code": "invalid_request", "message": str(exc)}}, headers)
    return entry_mod.Response("" if method == "HEAD" else text, status=200,
                              headers={**headers, "content-type": "application/json; charset=utf-8",
                                       "cache-control": "no-store", "vary": "Origin"})


async def handle_visit_token(worker, entry_mod, request, path: str, method: str, service_commit: str):
    """Exchange a Turnstile token for a signed browser visit token (MODEL-292)."""
    if method == "OPTIONS":
        return entry_mod._options_response(request, worker.env, "POST, OPTIONS")
    cors = entry_mod._cors_headers(request, worker.env)
    if method != "POST":
        return worker._method_not_allowed(service_commit, path, "POST", method)
    status, body = await visit_token.exchange(
        request, worker.env, entry_mod.CORS_ORIGINS, entry_mod._verify_turnstile)
    return entry_mod._json_response(status, body, cors)


async def handle_model(worker, entry_mod, request, path: str, method: str,
                       service_commit: str, origin: str):
    """Serve `GET/HEAD /v1/models/<id>` from bundled or sandbox display vocabulary."""
    raw_id = "" if path == "/v1/models" else unquote(path.removeprefix("/v1/models/"))
    return await handle_vocabulary(
        worker, entry_mod, request, path, method, service_commit, origin,
        model_id=raw_id,
    )


async def handle_vocabulary(worker, entry_mod, request, path: str, method: str,
                            service_commit: str, origin: str, *, model_id: str | None = None):
    """Serve `GET/HEAD /v1/vocabulary` and `GET/HEAD /v1/models/<id>` from bundled or sandbox data."""
    cache_control = "no-store" if visit_token.enabled(worker.env) else "private, max-age=3600"
    if method == "OPTIONS":
        return entry_mod._options_response(request, worker.env, "GET, HEAD, OPTIONS")
    cors = entry_mod._cors_headers(request, worker.env)
    if method not in ("GET", "HEAD"):
        return worker._method_not_allowed(service_commit, path, "GET", method)
    api_key = access_keys.extract(lambda name: request.headers.get(name))
    admitted = False
    if visit_token.enabled(worker.env):
        if api_key is None and request.headers.get(visit_token.HEADER):
            status, code, message, headers = await visit_token.admit(
                request, worker.env, entry_mod.CORS_ORIGINS, "vocabulary")
            admitted = status == 200
            if not admitted and not (code == "visit_token_invalid" and not access.enforcement(
                    getattr(worker.env, entry_mod.ACCESS_ENFORCED_VAR, None))):
                return entry_mod._json_response(
                    status, {"error": {"code": code, "message": message}}, {**cors, **headers})
            if admitted:
                cors.update(headers)
    sandboxed = False

    def sandbox_vocabulary():
        # MODEL-675: answered below from the sandbox snapshot's own
        # vocabulary, with no snapshot holder, meter or ledger.
        nonlocal sandboxed
        sandboxed = True
        return 200, {}

    if not admitted:
        async def allowed(*args):
            return 200, {}

        async def skip_catalog_limits(record, tier):
            if tier.unlimited or entry_mod._exempt(tier):
                return False
            if tier.paid:
                return True
            if access_config.load_policy(worker.env).credits.reads is None:
                return False
            holder = x402.holder_from_key(api_key)
            if not holder:
                return False
            return await credits.ledger_from_env(worker.env).has_read_funding(holder)

        outcome = await access.gate(
            api_key=api_key,
            enforced=access.enforcement(getattr(worker.env, entry_mod.ACCESS_ENFORCED_VAR, None)),
            kv=entry_mod._access_store(worker.env),
            load_policy=lambda: access_config.load_policy(worker.env),
            authority=entry_mod._key_authority(worker.env),
            rate_limiter=entry_mod._rate_limiter(worker.env),
            anonymous=allowed, live=allowed,
            sandbox=sandbox_vocabulary,
            skip_limits=skip_catalog_limits,
        )
        if not outcome.served:
            return entry_mod._json_response(outcome.status, outcome.body, {**cors, **outcome.headers})
        cors.update(outcome.headers)
        if sandboxed:
            return worker._sandbox_vocabulary(request, method, cors, model_id=model_id)
    if api_key is None and not visit_token.enabled(worker.env) and human_gate.enabled(worker.env):
        try:
            stub = human_gate.stub_for(request, worker.env)
            if stub is None:
                raise RuntimeError("visitor identity unavailable")
            meter = human_gate.as_dict(await stub.take_vocabulary())
        except Exception as exc:
            human_gate.log_unavailable("vocabulary", exc)
            return entry_mod._json_response(
                503, {"error": {"code": "human_gate_unavailable", "message": human_gate.UNAVAILABLE}}, cors)
        if meter["reason"]:
            return entry_mod._json_response(
                429, {"error": {"code": human_gate.LIMIT_CODES[meter["reason"]],
                                "message": "Vocabulary lookup limit reached."}},
                {**cors, "retry-after": str(meter["retry_after"])})
    r2_catalogue = catalogue_store.is_configured(worker.env)
    snapshot_key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
    snapshot = None
    if (entry_mod._bundled_decision_snapshot is not None
            or entry_mod._bundled_decision_holder is not None
            or (r2_catalogue and snapshot_key is not None)):
        try:
            snapshot = await entry_mod._decision_holder(origin).current(snapshot_key)
        except (decide_service.SnapshotMissingError, decide_service.SnapshotValidityError) as exc:
            return entry_mod._json_response(503, {"error": {"code": "no_snapshot", "message": str(exc)}}, cors)
        except decide_service.SnapshotRefusalError as exc:
            return entry_mod._json_response(503, {"error": {"code": "snapshot_refused", "message": str(exc)}}, cors)
        if snapshot.valid_from is not None or snapshot.valid_until is not None:
            cache_control = "no-store"
    if r2_catalogue:
        loaded = await entry_exports.read_vocabulary(entry_mod, origin, env=worker.env)
        vocabulary, text = loaded if loaded is not None else (None, None)
    else:
        text = entry_mod._bundled_vocabulary_text
        vocabulary = entry_mod._bundled_vocabulary
    if snapshot is not None:
        if vocabulary is not None and vocabulary.get("snapshot") != snapshot.snapshot_id:
            return entry_mod._json_response(service.HTTP_BAD_GATEWAY, {"error": {
                "code": "export_unavailable", "message": "bundled vocabulary snapshot does not match",
            }}, cors)
        del snapshot
    if text is None:
        return entry_mod._json_response(service.HTTP_BAD_GATEWAY, {"error": {
            "code": "export_unavailable", "message": "bundled vocabulary is missing",
        }}, cors)
    if model_id is not None:
        status, payload = _single_model_text(vocabulary, model_id)
        if status != 200:
            return entry_mod._json_response(status, payload, cors)
        text = payload
    else:
        try:
            text = entry_mod._vocabulary_lookup(vocabulary, text, request)
        except ValueError as exc:
            return entry_mod._json_response(400, {"error": {"code": "invalid_request", "message": str(exc)}}, cors)
    del vocabulary
    if not admitted:
        refusal = await worker._meter_catalog_read(api_key, outcome, cors)
        if refusal is not None:
            return refusal
    return entry_mod.Response("" if method == "HEAD" else text, status=200,
                              headers={**cors, "content-type": "application/json; charset=utf-8",
                                       "cache-control": cache_control, "vary": "Origin"})


async def handle_human_status(worker, entry_mod, request, method: str):
    if method == "OPTIONS":
        return entry_mod._options_response(request, worker.env, "GET, OPTIONS")
    cors = entry_mod._cors_headers(request, worker.env)
    if not cors:
        return entry_mod._json_response(403, {"enabled": human_gate.enabled(worker.env)})
    if method != "GET":
        return entry_mod._json_response(405, {"error": "method_not_allowed"}, cors)
    if visit_token.enabled(worker.env):
        try:
            day, burst = visit_token.limits(worker.env, "decide")
            return entry_mod._json_response(
                200, {"enabled": True, "mode": "visit", "day_limit": day, "burst_limit": burst}, cors)
        except Exception as exc:
            human_gate.log_unavailable("visit_status", exc)
            return entry_mod._json_response(
                503, {"enabled": True, "message": "Human verification is temporarily unavailable."}, cors)
    if not human_gate.enabled(worker.env):
        return entry_mod._json_response(200, {"enabled": False}, cors)
    try:
        stub = human_gate.stub_for(request, worker.env)
        if stub is None:
            raise RuntimeError(human_gate.unconfigured_reason(request, worker.env))
        remaining = int(await stub.remaining())
        return entry_mod._json_response(200, {"enabled": True, "remaining": remaining}, cors)
    except Exception as exc:
        human_gate.log_unavailable("status", exc)
        return entry_mod._json_response(503, {"enabled": True, "message": human_gate.UNAVAILABLE}, cors)


async def handle_hardware_fit(worker, entry_mod, payload, origin: str, expected: str | None = None):
    """Check concrete hardware against the same verified snapshot as decide."""
    key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
    if key is None:
        return entry_mod._hardware_fit_error(
            "no_snapshot", "the snapshot verification key is not configured", status=503)
    holder = entry_mod._decision_holder(origin)
    try:
        snapshot = await holder.current(key)
        if expected and expected != snapshot.snapshot_id:
            snapshot = await holder.current(key, force=True)
    except (decide_service.SnapshotMissingError, decide_service.SnapshotValidityError):
        return entry_mod._hardware_fit_error(
            "no_snapshot", "the published decision snapshot does not exist", status=503)
    except decide_service.SnapshotRefusalError as exc:
        return entry_mod._hardware_fit_error("snapshot_refused", str(exc), status=503)
    except Exception as exc:  # noqa: BLE001 - report the failed snapshot fetch
        return entry_mod._hardware_fit_error(
            "snapshot_unavailable", f"could not read the published decision snapshot: {exc}",
            status=502)
    return hardware_fit.check(payload, snapshot, expected_snapshot=expected)


async def handle_decide(worker, entry_mod, payload, origin: str, expected: str | None = None,
                        transport=None, *, compare_models: bool = False):
    """``POST /v1/decide`` against the isolate's verified snapshot.

    ``expected`` is the snapshot the caller's vocabulary names. When this
    isolate holds another, it revalidates at once: the site may have just
    deployed it. Still different, the caller gets ``snapshot_changed``.
    """
    decider = entry_mod._decide_service()
    endpoint = "compare-models" if compare_models else "decide"
    key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
    if key is None:
        return decider.no_snapshot(
            "no signed decision snapshot is published because the verification key "
            "is not configured", endpoint=endpoint
        )
    holder = entry_mod._decision_holder(origin)
    snapshot_timings = []
    try:
        snapshot = await holder.current(key, timings=snapshot_timings)
        if expected and expected != snapshot.snapshot_id:
            snapshot = await holder.current(key, force=True, timings=snapshot_timings)
    except (decider.SnapshotMissingError, decider.SnapshotValidityError):
        return decider.no_snapshot("the published decision snapshot does not exist", endpoint=endpoint)
    except decider.SnapshotRefusalError as exc:
        return decider.error_response(
            "snapshot_refused",
            str(exc),
            status=decider.HTTP_SERVICE_UNAVAILABLE,
            snapshot_id=None,
            endpoint=endpoint,
        )
    except Exception as exc:  # noqa: BLE001 - the fetched path is named to the caller
        return decider.error_response(
            "snapshot_unavailable",
            f"could not read the published decision snapshot: {exc}",
            status=decider.HTTP_BAD_GATEWAY,
            snapshot_id=None,
            endpoint=endpoint,
        )
    if compare_models:
        status, body = decider.compare_models(payload, snapshot, expected_snapshot=expected)
    else:
        receipt_on = attestation_signer.savings_receipt_enabled(worker.env)
        if receipt_on:
            status, body = decider.decide(
                payload,
                snapshot,
                expected_snapshot=expected,
                savings_receipt_enabled=True,
                service_commit=str(getattr(worker.env, "BUILD_COMMIT", "") or "unknown"),
            )
        else:
            status, body = decider.decide(payload, snapshot, expected_snapshot=expected)
    if status == decider.HTTP_OK and not compare_models:
        if isinstance(body, dict) and "attestation" in body:
            try:
                body["attestation"] = await attestation_signer.sign_envelope(
                    body["attestation"], worker.env
                )
            except attestation_signer.AttestationError as exc:
                telemetry.log_error(
                    event="attestation_unavailable",
                    where="routes_decision.handle_decide",
                    exc=exc,
                    error_code="attestation_unavailable",
                )
                status, body = decider.error_response(
                    "attestation_unavailable",
                    "decision attestation signing is unavailable; retry without savings_receipt or later",
                    status=decider.HTTP_SERVICE_UNAVAILABLE,
                    snapshot_id=snapshot.snapshot_id,
                )
            else:
                if body.get("representation") == "bounded":
                    from decision import bounded as _bounded
                    from decision import contract as _contract

                    try:
                        _bounded.check_savings_receipt_budget(
                            body,
                            evidence_for=bool(
                                isinstance(payload, dict) and payload.get("evidence_for") is not None
                            ),
                        )
                    except _contract.SpecError as exc:
                        status, body = decider.error_response(
                            "invalid_spec",
                            "the request body is not a valid decision spec",
                            status=decider.HTTP_BAD_REQUEST,
                            snapshot_id=snapshot.snapshot_id,
                            issues=decider._issues(exc),
                        )
        else:
            decision_link.attach(body, payload, snapshot, worker.env)
    if status == decider.HTTP_OK and transport is not None:
        transport.body = body
        transport.serialised = decider.serialise(body)
        # Workers freeze the clock during synchronous work (it moves only at
        # I/O), so the decision itself always measured 0.0 ms in production.
        # Only snapshot work, which waits on a fetch, has a real duration.
        if snapshot_timings:
            transport.headers["Server-Timing"] = f"snapshot;dur={sum(snapshot_timings):.1f}"
    return status, body


async def handle_decision_link(worker, entry_mod, request, method, origin, service_commit):
    cors = entry_mod._cors_headers(request, worker.env)
    headers = {**cors, "cache-control": "no-store", "referrer-policy": "no-referrer",
               "x-robots-tag": "noindex, nofollow", "vary": "Origin"}
    if method == "OPTIONS":
        return entry_mod.Response("", status=204 if cors else 403, headers=headers)
    if method != "POST":
        return entry_mod._json_response(405, {"error": {"message": "Use POST for this human view."}}, headers)
    key = decision_link.secret_for(worker.env)
    if key is None or not visit_token.enabled(worker.env):
        return entry_mod._json_response(503, {"error": {"message": "Decision link viewing is unavailable."}}, headers)
    status, code, message, gate_headers = await visit_token.admit(
        request, worker.env, entry_mod.CORS_ORIGINS, "decision-link")
    headers.update(gate_headers)
    if status != 200:
        return entry_mod._json_response(status, {"error": {"code": code, "message": message}}, headers)
    try:
        raw = await body_json.read_text(request)
        if raw is None or len(raw.encode()) > decision_link.MAX_TOKEN_CHARS + 256:
            return entry_mod._json_response(413, {"error": {"message": "Decision link is too large."}}, headers)
        payload = body_json.loads(raw)
        if not isinstance(payload, dict):
            raise decision_link.LinkRefusal(404, "This decision link is invalid.")
        capsule = decision_link.verify(payload.get("token"), payload.get("decision_id"), key)
        snapshot_key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
        snapshot = await entry_mod._decision_holder(origin).current(snapshot_key)
        body = decision_link.replay(capsule, snapshot, service_commit)
    except decision_link.LinkRefusal as exc:
        return entry_mod._json_response(exc.status, {"error": {"message": str(exc)}}, headers)
    except (ValueError, TypeError):
        return entry_mod._json_response(404, {"error": {"message": "This decision link is invalid."}}, headers)
    except Exception as exc:
        telemetry.log_error(
            event="decision_link_unavailable",
            where="entry._decision_link",
            exc=exc,
            error_code="decision_link_unavailable",
        )
        return entry_mod._json_response(503, {"error": {"message": "The pinned decision is unavailable."}}, headers)
    return entry_mod._json_response(200, body, headers)


async def handle_compare(worker, entry_mod, payload, origin: str, expected: str | None = None):
    """``POST /v1/compare`` against the current and one named snapshot."""
    decider = entry_mod._decide_service()
    key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
    if key is None:
        return decider.no_snapshot(
            "no signed decision snapshot is published because the verification key "
            "is not configured",
            endpoint="compare",
        )
    if not isinstance(payload, dict) or not isinstance(payload.get("compare_to"), str):
        return decider.error_response(
            "invalid_request",
            "the request body must contain a spec object and compare_to snapshot ID",
            status=decider.HTTP_BAD_REQUEST,
            snapshot_id=None,
            endpoint="compare",
        )
    compare_to = payload["compare_to"]
    if re.fullmatch(decider.contract.SNAPSHOT_PATTERN, compare_to) is None:
        return decider.error_response(
            "invalid_request",
            "compare_to must be a snapshot ID",
            status=decider.HTTP_BAD_REQUEST,
            snapshot_id=None,
            endpoint="compare",
        )
    try:
        current = await entry_mod._decision_holder(origin).current(key)
        if expected and expected != current.snapshot_id:
            current = await entry_mod._decision_holder(origin).current(key, force=True)
        del current
        fetched = await entry_mod._snapshot_fetcher(
            origin + entry_mod.DECISION_HISTORY_TEMPLATE.format(snapshot_id=compare_to)
        )(None)
        current = await entry_mod._decision_holder(origin).current(key)
        if fetched.status == 404:
            return decider.error_response(
                "comparison_snapshot_unavailable",
                f"the origin does not publish retained decision snapshot {compare_to}",
                status=decider.HTTP_CONFLICT,
                snapshot_id=current.snapshot_id,
                endpoint="compare",
            )
        if fetched.status != 200 or fetched.body is None:
            raise RuntimeError(f"comparison snapshot returned HTTP {fetched.status}")
        previous = decider.load_snapshot(fetched.body, key=key)
    except (decider.SnapshotMissingError, decider.SnapshotValidityError):
        return decider.no_snapshot(
            "the published decision snapshot does not exist", endpoint="compare"
        )
    except decider.SnapshotRefusalError as exc:
        return decider.error_response(
            "snapshot_refused", str(exc), status=decider.HTTP_SERVICE_UNAVAILABLE,
            snapshot_id=None, endpoint="compare",
        )
    except Exception as exc:  # noqa: BLE001 - the failed origin read is returned
        return decider.error_response(
            "snapshot_unavailable",
            f"could not read the published decision snapshots: {exc}",
            status=decider.HTTP_BAD_GATEWAY,
            snapshot_id=None,
            endpoint="compare",
        )
    return decider.compare(
        payload, previous, current, expected_snapshot=expected
    )
