"""Rank, policy-check, and health route handlers (MODEL-68, MODEL-80).

Split out of `entry.py`.
"""

from __future__ import annotations

import policy_service
import rank_service as service


async def handle_rank(entry_mod, payload, service_commit: str, origin: str):
    """`POST /v1/rank` from the published export. `(status, body)`."""
    try:
        candidates, hardware = await entry_mod._load_export(origin)
    except Exception as exc:  # noqa: BLE001 - reported, with the origin named
        return service.HTTP_BAD_GATEWAY, {
            "schema_version": service.SCHEMA_VERSION,
            "service_commit": service_commit,
            "export_origin": origin,
            "deprecation": service.DEPRECATION,
            "error": {"code": "export_unavailable",
                      "message": f"could not read the published export: {exc}"},
            "result": [],
        }

    cache = entry_mod._cache
    try:
        return service.rank(payload, candidates, hardware, service_commit, origin,
                            prepared_candidates=cache["prepared"]
                            if cache["candidates"] is candidates else None)
    except service.RequestError as exc:
        return service.error_response(exc, candidates, service_commit, origin)


async def handle_policy_answer(worker, entry_mod, payload, service_commit: str, origin: str,
                               entitlement: str):
    """`POST /v1/policy-check` (MODEL-80). `(status, body)`.

    The entitlement arrives decided — by `_entitlement`, from the tier the
    access gate resolved — and the store is read only when the request is
    entitled to it, so the free path never touches KV. When an entitled
    request cannot read the store, `policy_service.check` refuses with 503
    rather than answering from the public export alone — a paid caller
    cannot tell that answer from a real one.
    """
    try:
        catalogue = await entry_mod._load_policy_catalogue(origin)
    except Exception as exc:  # noqa: BLE001 - reported, with the origin named
        return service.HTTP_BAD_GATEWAY, {
            "schema_version": policy_service.SCHEMA_VERSION,
            "endpoint": "policy-check",
            "service_commit": service_commit,
            "export_origin": origin,
            "error": {"code": "export_unavailable",
                      "message": f"could not read the policy export: {exc}"},
            "result": [],
        }

    store = None
    if entitlement == policy_service.ENTITLEMENT_DETERMINATIONS:
        store = await entry_mod._load_determinations(worker.env)

    store_cache = entry_mod._store_cache
    try:
        status, body = policy_service.check(payload, catalogue, store, entitlement,
                                            service_commit, origin)
    except policy_service.RequestError as exc:
        if exc.code == "determinations_unavailable":
            # Why, in the store's own terms: unbound, empty or broken.
            # `last_error` is null unless it is broken.
            exc.detail.setdefault("store_state", store_cache.get("state"))
            exc.detail.setdefault("store_message", store_cache.get("message"))
            exc.detail.setdefault("last_error", store_cache.get("error"))
        status, body = policy_service.error_response(exc, catalogue, service_commit,
                                                     origin)
    return status, body


async def _health(worker, entry_mod, service_commit: str, origin: str):
    """What version is running, and can it read the catalogue.

    `service_commit` is fixed for the deployed script, so a stale answer
    cannot masquerade as a fresh one. The deploy smoke test polls this until
    it matches the sha it pushed, and fails loudly if it never does.
    """
    cache = entry_mod._cache
    policy_cache = entry_mod._policy_cache
    loaded, build, model_count, error = False, {}, 0, None
    try:
        candidates, _ = await entry_mod._load_export(origin)
        loaded = True
        build = candidates.get("build") or {}
        rows = candidates.get("candidates")
        if isinstance(rows, list):
            model_count = len(rows)
        elif cache.get("candidates") is candidates and cache.get("prepared") is not None:
            model_count = len(cache["prepared"])
        else:
            model_count = 0
    except Exception as exc:  # noqa: BLE001 - the diagnosis is the point
        error = f"{type(exc).__name__}: {exc}"

    policy_loaded, policy_count = False, 0
    try:
        catalogue = await entry_mod._load_policy_catalogue(origin)
        policy_loaded = True
        policy_count = len(catalogue.get("models") or [])
    except Exception as exc:  # noqa: BLE001 - reported, not hidden
        error = error or f"{type(exc).__name__}: {exc}"

    determinations = await worker._determinations_health()
    holder = entry_mod._decision_holder(origin)
    try:
        key = str(getattr(worker.env, entry_mod.SNAPSHOT_KEY_VAR, "") or "") or None
        await holder.current(key)
    except Exception as exc:  # noqa: BLE001 - public load diagnosis, as above
        error = error or f"{type(exc).__name__}: {exc}"

    status = service.HTTP_OK if loaded and policy_loaded else service.HTTP_BAD_GATEWAY
    return entry_mod._json_response(status, {
        "schema_version": service.SCHEMA_VERSION,
        "endpoint": "health",
        "service_commit": service_commit,
        "export_origin": origin,
        "export_loaded": loaded,
        "policy_export_loaded": policy_loaded,
        "build": {"commit": build.get("commit"),
                  "built_at": build.get("built_at"),
                  "export_schema_version": build.get("export_schema_version")},
        "model_count": model_count,
        "model_count_label": "Worker serving catalogue cards, including retired models",
        "policy_model_count": policy_count,
        "policy_model_count_label": "Worker serving policy catalogue cards, including retired models",
        # Whether a determination bundle is loadable, and which one — the
        # version and the day it was staged, so a KV load can be verified
        # from outside. Deliberately no counts and no content: this is a
        # public endpoint and the determinations are the product.
        "determinations": determinations,
        "decision_snapshot": holder.health(),
        "last_error": error or cache.get("error") or policy_cache.get("error"),
    })


async def _determinations_health(worker, entry_mod) -> dict:
    """Is a bundle staged, and which one. Metadata only, never content.

    `state` is one of `unbound`, `empty`, `loaded`, `broken`. Only
    `broken` carries a `last_error`: an unbound or empty store is a normal
    condition, and reporting it as an exception would send an operator
    looking for corruption that is not there.
    """
    store = await entry_mod._load_determinations(worker.env)
    store_cache = entry_mod._store_cache
    state = store_cache.get("state")
    if store is None:
        return {"bound": state != entry_mod.STORE_UNBOUND, "state": state, "loaded": False,
                "bundle_version": None, "generated_on": None,
                "message": store_cache.get("message"),
                "last_error": store_cache.get("error")}
    return {"bound": True, "state": entry_mod.STORE_LOADED, "loaded": True,
            "bundle_version": store.get("bundle_version"),
            "generated_on": store.get("generated_on"),
            "message": None, "last_error": None}
