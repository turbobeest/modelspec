"""HTTP response builders, CORS, compression, and small transport helpers.

Split out of `entry.py`. Uses `entry_mod.Response` and `entry_mod._decide_service`
so per-test runtime stubs on `entry` remain authoritative.
"""

from __future__ import annotations

import json

import agent_guide
import billing_page
import human_gate
import telemetry
import visit_token
from urllib.parse import urlparse
from decision import hardware_fit


def known_hardware_for_sandbox(payload) -> set[str]:
    """The sandbox reads no hardware vocabulary, so it cannot refuse a device id.

    It accepts whichever id was sent, filters nothing by it, and says so by
    echoing it with `applied.hardware_id: null`. Every other field is validated
    by the live parser, so an integrator's error handling meets the same
    refusals it will meet with a live key.
    """
    environment = payload.get("environment") if isinstance(payload, dict) else None
    hardware = environment.get("hardware") if isinstance(environment, dict) else None
    return {hardware} if isinstance(hardware, str) else set()


async def verify_turnstile(entry_mod, secret: str, token: str) -> dict:
    response = await entry_mod._stripe_http(
        human_gate.SITEVERIFY, method="POST",
        headers={"content-type": "application/json"},
        body=json.dumps({"secret": secret, "response": token}), timeout_ms=10_000)
    return json.loads(await response.text()) if int(response.status) == 200 else {"success": False}


def hardware_fit_error(code: str, message: str, *, status: int = 400,
                       snapshot_id: str | None = None):
    return status, {
        "hardware_fit_version": hardware_fit.VERSION,
        "endpoint": hardware_fit.ENDPOINT,
        "snapshot": snapshot_id,
        "error": {"code": code, "message": message},
    }


def json_response(entry_mod, status: int, body: dict, extra_headers: dict | None = None):
    return entry_mod.Response(
        json.dumps(body, indent=2, default=str),
        status=status,
        headers={
            # The access gate's headers first, so none of them can replace the
            # three below: rate-limit state, the tier and the key's fingerprint
            # (never the key).
            **(extra_headers or {}),
            "content-type": "application/json; charset=utf-8",
            # A ranking is computed per request from data that changes on every
            # site deploy. Caching it at the edge would hand callers an answer
            # whose `build.commit` no longer describes the catalogue.
            "cache-control": "no-store",
            "x-modelspec-service-commit": str(body.get("service_commit") or ""),
        },
    )


def snapshot_response_headers(entry_mod, body: dict, extra_headers: dict) -> dict:
    headers = dict(extra_headers)
    name = entry_mod._decide_service().SNAPSHOT_HEADER
    headers.pop(name, None)
    if body.get("snapshot") is not None:
        headers[name] = body["snapshot"]
    return headers


class _DecisionTransport:
    def __init__(self):
        self.body: dict | None = None
        self.serialised: bytes | None = None
        self.headers: dict[str, str] = {}


def decision_response(entry_mod, status: int, body: dict,
                      extra_headers: dict | None = None,
                      transport: _DecisionTransport | None = None):
    decider = entry_mod._decide_service()
    if status != decider.HTTP_OK:
        transport = None
    # The timed bytes are reused only for the very body they encode: x402's
    # unfunded fallback answers with a copy that adds credits.exhausted.
    serialised = transport.serialised if transport is not None and transport.body is body else None
    headers = {
        **(extra_headers or {}),
        **(transport.headers if transport is not None else {}),
        "content-type": "application/json; charset=utf-8",
        "cache-control": "no-store",
    }
    # Billing may await after producing the answer while another request changes
    # the holder. Bind the signal to this response's snapshot.
    headers = entry_mod._snapshot_response_headers(body, headers)
    return entry_mod.Response(
        (serialised if serialised is not None else decider.serialise(body)).decode("utf-8"),
        status=status,
        headers=headers,
    )


def cors_headers(entry_mod, request, env=None) -> dict[str, str]:
    origin = str(request.headers.get("origin") or request.headers.get("Origin") or "")
    if origin not in entry_mod.CORS_ORIGINS:
        return {}
    # MODEL-292: the visit credential headers exist only while its gate is on.
    visit = visit_token.enabled(env)
    return {
        "access-control-allow-origin": origin,
        "access-control-allow-methods": "POST, OPTIONS",
        "access-control-allow-headers":
            "authorization, content-type, x-api-key, x-payment, x-modelspec-snapshot, x-modelspec-turnstile, x-modelspec-intent"
            + (f", {visit_token.HEADER}" if visit else ""),
        "access-control-expose-headers": (
            "x-modelspec-snapshot, x-modelspec-snapshot-stale, "
            "x-modelspec-decisions-remaining, "
            + (f"{visit_token.HEADER}, {visit_token.EXPIRY_HEADER}, " if visit else "")
            + "retry-after, Server-Timing"
        ),
        "access-control-max-age": "86400",
        "vary": "Origin",
    }


def options_response(entry_mod, request, env, allow_methods: str, *,
                     extra_headers: dict[str, str] | None = None):
    """Consistent CORS preflight response across Worker routes.

    Allowed origins receive 204 with the route's CORS allow-methods header.
    Disallowed or missing origins receive 403 with no CORS allow-origin header.
    """
    cors = entry_mod._cors_headers(request, env)
    if not cors:
        return entry_mod.Response("", status=403, headers=extra_headers or {})
    headers = {**cors, "access-control-allow-methods": allow_methods, **(extra_headers or {})}
    return entry_mod.Response("", status=204, headers=headers)


def html_response(entry_mod, status: int, page: str, service_commit: str,
                  extra_headers: dict | None = None):
    """A page for a person's browser (the claim page). Never cached: it holds a key."""
    return entry_mod.Response(
        page,
        status=status,
        headers={
            **(extra_headers or {}),
            **billing_page.HEADERS,
            "content-type": "text/html; charset=utf-8",
            "cache-control": "no-store",
            "x-modelspec-service-commit": service_commit,
        },
    )


def response_encoding(accepted: str) -> str | None:
    qualities = {}
    for item in accepted.lower().split(","):
        parts = item.strip().split(";")
        quality = 1.0
        for parameter in parts[1:]:
            if parameter.strip().startswith("q="):
                try:
                    quality = float(parameter.strip()[2:])
                except ValueError:
                    quality = 0.0
        qualities[parts[0].strip()] = quality if 0 <= quality <= 1 else 0.0
    choices = [(qualities.get(coding, qualities.get("*", 0)), coding)
               for coding in ("gzip", "br")]
    quality, coding = max(choices, key=lambda choice: (choice[0], choice[1] == "br"))
    return coding if quality > 0 else None


def compress_response(entry_mod, request, response):
    """Let workerd encode JSON/HTML streams on every route, including refusals.

    Response defaults to automatic encodeBody. Setting Content-Encoding selects
    its native compressor, without a Python Brotli dependency or a second JSON
    serialization. HEAD and bodyless responses must not acquire a body.
    """
    if str(request.method).upper() == "HEAD" or response.status in (204, 304) or response.body is None:
        return response
    headers = {key.lower(): value for key, value in response.headers.items()}
    if "content-encoding" in headers or "no-transform" in headers.get("cache-control", ""):
        return response
    coding = entry_mod._response_encoding(str(request.headers.get("accept-encoding") or ""))
    if coding is None:
        return response
    headers["content-encoding"] = coding
    headers.pop("content-length", None)
    vary = [value.strip() for value in headers.get("vary", "").split(",") if value.strip()]
    if not any(value.lower() in ("accept-encoding", "*") for value in vary):
        vary.append("Accept-Encoding")
    headers["vary"] = ", ".join(vary)
    return entry_mod.Response(response.body, status=response.status, headers=headers)


def finalize_fetch_response(entry_mod, request, response, *, cold: bool, started_ms: float,
                            cf_ray: str, route: str, method: str):
    """Attach Server-Timing, agent-guide Link headers, request telemetry, and compression."""
    headers = dict(response.headers.items())
    previous = next((value for key, value in headers.items()
                     if key.lower() == "server-timing"), "")
    headers = {key: value for key, value in headers.items()
               if key.lower() != "server-timing"}
    timing = 'isolate;desc="cold"' if cold else 'isolate;desc="warm"'
    if cold:
        # Python runs only after workerd has restored its memory. Its clock
        # also freezes between I/O in production. Do not invent a duration.
        timing += ', startup;desc="runtime restore unobservable from Python"'
    if urlparse(str(request.url)).path.startswith("/v1/"):
        headers["Link"] = f'<{agent_guide.GUIDE_URL}>; rel="describedby"'
        headers["x-modelspec-guide-version"] = agent_guide.GUIDE_VERSION
        exposed = headers.get("access-control-expose-headers", "")
        headers["access-control-expose-headers"] = ", ".join(
            filter(None, [exposed, "Link", "x-modelspec-guide-version"]))
    headers["Server-Timing"] = f"{previous}, {timing}" if previous else timing
    raw_body = response.body
    body = None if (method == "HEAD" or response.status in (204, 304)) else raw_body
    error_code = telemetry.extract_error_code(response.status, raw_body)
    auth_mode = telemetry.infer_auth_mode(
        request, path=route, response_headers=headers
    )
    telemetry.log_request(
        cf_ray=cf_ray,
        route=route,
        method=method,
        status=response.status,
        latency_ms=telemetry.elapsed_ms(started_ms),
        auth_mode=auth_mode,
        error_code=error_code,
    )
    response = entry_mod.Response(body, status=response.status, headers=headers)
    return entry_mod._compress_response(request, response)
