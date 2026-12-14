"""Release-signal intake and pending queue route handlers (MODEL-113).

Split out of `entry.py`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import body_json
import signals_service


async def handle_signals(worker, entry_mod, request, path: str, method: str, service_commit: str):
    """Release-signal intake and the repository-only pending queue."""
    flag = signals_service.enabled(getattr(worker.env, entry_mod.SIGNALS_ENABLED_VAR, None))
    if not flag:
        outcome = signals_service._error(
            404, "not_found", "release-signal intake is disabled"
        )
    elif (
        path in ("/v1/signals", "/v1/signals/discovered", "/v1/signals/pending", "/v1/signals/ack")
        and method == "OPTIONS"
    ):
        # Machine-only release-signal routes never expose CORS.
        return entry_mod.Response("", status=403, headers={})
    elif path == "/v1/signals":
        if method != "POST":
            return worker._method_not_allowed(service_commit, path, "POST", method)
        signature = request.headers.get("x-modelspec-signature")
        token = signature.strip() if isinstance(signature, str) else ""
        digest = token[7:] if token.startswith("sha256=") else ""
        well_formed = (
            len(digest) == 64
            and all(character in "0123456789abcdef" for character in digest)
        )
        if not well_formed:
            outcome = signals_service._error(
                401, "invalid_signal", "the signal signature is invalid"
            )
        else:
            text = await body_json.read_text(request)
            outcome = await signals_service.intake(
                raw=None if text is None else text.encode("utf-8"),
                signature=signature,
                secret=str(getattr(worker.env, entry_mod.SIGNALS_HMAC_SECRET_VAR, "") or "").encode(),
                enabled=True,
                kv=entry_mod._signals_store(worker.env),
            )
    elif path == "/v1/signals/discovered":
        if method != "POST":
            return worker._method_not_allowed(service_commit, path, "POST", method)
        authorization = request.headers.get("authorization")
        read_key = str(getattr(worker.env, entry_mod.SIGNALS_READ_KEY_VAR, "") or "") or None
        if not signals_service._authorised(authorization, read_key):
            outcome = signals_service._error(
                401, "unauthorised", "a valid signals read key is required"
            )
        else:
            text = await body_json.read_text(request)
            outcome = await signals_service.discovered(
                raw=None if text is None else text.encode("utf-8"),
                authorization=authorization,
                read_key=read_key,
                kv=entry_mod._signals_store(worker.env),
            )
    elif path == "/v1/signals/pending":
        if method != "GET":
            return worker._method_not_allowed(service_commit, path, "GET", method)
        outcome = await signals_service.pending(
            authorization=request.headers.get("authorization"),
            read_key=str(getattr(worker.env, entry_mod.SIGNALS_READ_KEY_VAR, "") or "") or None,
            kv=entry_mod._signals_store(worker.env),
            today=datetime.now(UTC).date(),
        )
    elif path == "/v1/signals/ack":
        if method != "POST":
            return worker._method_not_allowed(service_commit, path, "POST", method)
        authorization = request.headers.get("authorization")
        read_key = str(getattr(worker.env, entry_mod.SIGNALS_READ_KEY_VAR, "") or "") or None
        if not signals_service._authorised(authorization, read_key):
            outcome = signals_service._error(
                401, "unauthorised", "a valid signals read key is required"
            )
        elif (text := await body_json.read_text(request)) is None:
            outcome = signals_service._error(
                400, "invalid_request", "the body could not be read"
            )
        else:
            try:
                payload = json.loads(text)
            except (ValueError, RecursionError) as exc:
                # ValueError covers JSONDecodeError. RecursionError is the
                # decoder's nesting limit, and it is still invalid input.
                outcome = signals_service._error(
                    400, "invalid_request", f"the body is not valid JSON: {exc}"
                )
            else:
                outcome = await signals_service.acknowledge(
                    authorization=authorization,
                    read_key=read_key,
                    kv=entry_mod._signals_store(worker.env),
                    payload=payload,
                    today=datetime.now(UTC).date(),
                )
    else:
        outcome = signals_service._error(404, "not_found", f"no endpoint at {path}")
    outcome.body["service_commit"] = service_commit
    return entry_mod._json_response(outcome.status, outcome.body)
