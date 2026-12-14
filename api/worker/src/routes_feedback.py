"""Feedback submission and withdrawal route handler (MODEL-221).

Split out of `entry.py`. Reads no API key and no headers other than origin
and client IP (used strictly as an HMAC input, never stored or logged).
"""

from __future__ import annotations

import re

import access_kv
import body_json
import feedback_service


async def handle_feedback(worker, entry_mod, request, method: str, service_commit: str):
    """`POST` and `DELETE /v1/feedback` (MODEL-221). No key is read."""
    extra = str(getattr(worker.env, entry_mod.FEEDBACK_DEV_ORIGINS_VAR, "") or "")
    # Local development only: a value naming any other host is ignored,
    # so a stray production setting cannot open the endpoint to a site.
    allowed = entry_mod.CORS_ORIGINS | frozenset(
        o.strip() for o in extra.split(",")
        if re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d+)?", o.strip()))
    origin = str(request.headers.get("origin") or "") or None
    cors = {}
    if origin in allowed:
        cors = {
            "access-control-allow-origin": origin,
            "access-control-allow-methods": "POST, DELETE, OPTIONS",
            "access-control-allow-headers": "content-type",
            "access-control-max-age": "86400",
            "vary": "Origin",
        }
    if method == "OPTIONS":
        return entry_mod.Response("", status=204 if cors else 403, headers=cors)
    if method not in ("POST", "DELETE"):
        return worker._method_not_allowed(service_commit, "/v1/feedback", "POST or DELETE",
                                          method)
    binding = getattr(worker.env, entry_mod.FEEDBACK_BINDING, None)
    store = feedback_service.Store(
        enabled=feedback_service.enabled(getattr(worker.env, entry_mod.FEEDBACK_ENABLED_VAR, None)),
        kv=None if binding is None else access_kv.CloudflareKV(binding),
        pepper=str(getattr(worker.env, entry_mod.FEEDBACK_PEPPER_VAR, "") or "").encode("utf-8"),
    )
    # Cloudflare sets CF-Connecting-IP on every request that reaches this
    # route and overwrites any the client sent. A request with none came
    # through a service binding: the MCP Worker, which forwards its own
    # caller's address in x-modelspec-client-ip so its callers are limited
    # one by one rather than as a crowd. Either way the address is only an
    # HMAC input; it is never stored or logged.
    address = str(request.headers.get("CF-Connecting-IP")
                  or request.headers.get("x-modelspec-client-ip") or "")
    handler = feedback_service.submit if method == "POST" else feedback_service.withdraw
    text = await body_json.read_text(request)
    outcome = await handler(
        raw=None if text is None else text.encode("utf-8"),
        address=address,
        origin=origin,
        allowed_origins=allowed,
        store=store,
    )
    outcome.body["service_commit"] = service_commit
    return entry_mod._json_response(outcome.status, outcome.body, {**outcome.headers, **cors})
