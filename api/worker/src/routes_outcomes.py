"""Consented outcome upload and withdrawal route handler (MODEL-695, REV-9).

Split out of `entry.py`. Reads no API key and no headers other than origin
and client IP (used strictly as an isolate-memory HMAC input, never stored
or logged). Ships off behind `OUTCOME_UPLOAD_ENABLED = "false"`.
"""

from __future__ import annotations

import re

import body_json
import outcome_service


def _live_snapshot_ids(entry_mod) -> frozenset[str]:
    """Snapshot IDs already loaded in this isolate (current + successor + holders)."""
    known: set[str] = set()
    bundled = getattr(entry_mod, "_bundled_decision_snapshot", None)
    if bundled is not None and getattr(bundled, "snapshot_id", None):
        known.add(str(bundled.snapshot_id))
    successor = getattr(entry_mod, "_bundled_successor_metadata", None)
    if isinstance(successor, dict) and successor.get("snapshot_id"):
        known.add(str(successor["snapshot_id"]))
    holders = getattr(entry_mod, "_decision_holders", None)
    if isinstance(holders, dict):
        for holder in holders.values():
            snap = getattr(holder, "snapshot", None)
            if snap is not None and getattr(snap, "snapshot_id", None):
                known.add(str(snap.snapshot_id))
    return frozenset(known)


async def handle_outcomes(worker, entry_mod, request, method: str, service_commit: str):
    """`POST` and `DELETE /v1/outcomes` (MODEL-695). No key is read; no GET exists."""
    extra = str(getattr(worker.env, entry_mod.OUTCOME_DEV_ORIGINS_VAR, "") or "")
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
        return worker._method_not_allowed(
            service_commit, "/v1/outcomes", "POST or DELETE", method,
        )

    binding = getattr(worker.env, entry_mod.OUTCOMES_BINDING, None)
    db = (
        None if binding is None
        else binding if isinstance(binding, outcome_service.CloudflareD1)
        else outcome_service.CloudflareD1(binding)
    )
    store = outcome_service.Store(
        enabled=outcome_service.enabled(
            getattr(worker.env, entry_mod.OUTCOME_UPLOAD_ENABLED_VAR, None)
        ),
        db=db,
        pepper=str(getattr(worker.env, entry_mod.OUTCOME_PEPPER_VAR, "") or "").encode("utf-8"),
        known_snapshots=_live_snapshot_ids(entry_mod),
    )
    address = str(
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("x-modelspec-client-ip")
        or ""
    )
    handler = outcome_service.submit if method == "POST" else outcome_service.withdraw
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
