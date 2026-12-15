"""Export, snapshot, and determination-store loading for the Worker entry point.

Holds the transport-level readers and TTL cache logic split out of `entry.py`.
All mutable cache dictionaries, runtime bindings (`fetch`, `bundled_data`), and
module hooks are accessed through `entry_mod` so per-test stubs and monkeypatches
on `entry` apply uniformly without cross-test state leakage.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from io import BytesIO, StringIO, TextIOWrapper
from urllib.parse import urlparse

import catalogue_store
import decide_service
import kv_value
import policy_service
import rank_service as service
from decision.json_stream import load_json


def _resolve_env(entry_mod, env=None):
    """Resolve the active Worker ``env`` from explicit arg, entry binding, or context."""
    if env is not None:
        return env
    bound = getattr(entry_mod, "_catalogue_env", None)
    if bound is not None:
        return bound
    return catalogue_store.active_env()


class _Fetched:
    def __init__(self, status: int, etag: str | None, body: bytes | None):
        self.status, self.etag, self.body = status, etag, body


def bundled_stream(bundle, path: str):
    """A bundled export as a binary stream, or None when the bundle lacks it.

    The generated bundle decompresses its blob as the stream is read, so a
    large export is never held as one bytes object beside its decoded form
    (MODEL-417). A bundle without `stream` is read whole.
    """
    stream = getattr(bundle, "stream", None)
    if stream is not None:
        return stream(path)
    raw = bundle.read(path)
    return None if raw is None else BytesIO(raw)


def bundled_read(entry_mod, url: str, *, stream: bool = False):
    try:
        import bundled_data
    except ModuleNotFoundError as exc:
        if exc.name != "bundled_data":
            raise
        return False, None
    # A bundled deployment never falls back to public data, including history.
    path = urlparse(url).path
    return True, entry_mod._bundled_stream(bundled_data, path) if stream else bundled_data.read(path)


async def get_json(entry_mod, url: str, *, env=None):
    configured, raw = await catalogue_store.read_catalogue(
        _resolve_env(entry_mod, env), url, stream=True,
    )
    if configured:
        if raw is None:
            raise RuntimeError("private catalogue is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return load_json(stream)
    bundled, raw = entry_mod._bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return load_json(stream)
    response = await entry_mod.fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return json.loads(await response.text())


def snapshot_fetcher(entry_mod, url: str, *, env=None):
    """A conditional GET of the snapshot, for `decide_service.SnapshotHolder`."""

    async def fetch_snapshot(etag: str | None) -> _Fetched:
        configured, status, tag, raw = await catalogue_store.fetch_catalogue(
            _resolve_env(entry_mod, env), url, if_none_match=etag,
        )
        if configured:
            return entry_mod._Fetched(status, tag, raw)
        bundled, raw = entry_mod._bundled_read(url)
        if bundled:
            if raw is None:
                return entry_mod._Fetched(404, None, None)
            tag = hashlib.sha256(raw).hexdigest()
            return entry_mod._Fetched(304, tag, None) if etag == tag else entry_mod._Fetched(200, tag, raw)
        headers = {"If-None-Match": etag} if etag else {}
        try:  # pragma: no cover - isolate only
            from js import Object  # type: ignore[import-not-found]
            from pyodide.ffi import to_js  # type: ignore[import-not-found]
            # no-store: the site serves the snapshot with max-age=14400, and a
            # cached copy would hide a new snapshot for hours. The conditional
            # header still makes an unchanged snapshot a cheap 304.
            options = to_js({"headers": headers, "cache": "no-store"},
                            dict_converter=Object.fromEntries)
        except ImportError:
            options = {"headers": headers, "cache": "no-store"}
        response = await entry_mod.fetch(url, options)
        status = int(response.status)
        # A missing header is JS null, which Pyodide does not turn into None.
        raw_tag = response.headers.get("etag")
        tag = None if kv_value.absent(raw_tag) else str(raw_tag)
        if status != 200:
            return entry_mod._Fetched(status, tag, None)
        from js import Uint8Array

        view = Uint8Array.new(await response.arrayBuffer())
        return entry_mod._Fetched(status, tag, bytes(view.to_py()))

    return fetch_snapshot


def load_bundled_successor(entry_mod, key):
    entry_mod._bundled_decision_snapshot = None
    entry_mod._bundled_vocabulary = None
    entry_mod._bundled_vocabulary_text = None
    raw = entry_mod.bundled_data.read("/api/decision/snapshot-successor.json.gz")
    metadata = entry_mod._bundled_successor_metadata
    if raw is None or hashlib.sha256(raw).hexdigest() != metadata["blob_sha256"]:
        raise decide_service.SnapshotRefusalError("bundled successor bytes do not match its descriptor")
    snapshot = decide_service.load_snapshot(raw, key=key)
    if (snapshot.content_hash != metadata["content_hash"]
            or snapshot.snapshot_id != metadata["snapshot_id"]
            or (snapshot.valid_from.isoformat() if snapshot.valid_from else None)
            != metadata["valid_from"]
            or (snapshot.valid_until.isoformat() if snapshot.valid_until else None)
            != metadata["valid_until"]):
        raise decide_service.SnapshotRefusalError(
            "bundled successor does not match its authenticated descriptor")
    raw_vocabulary = entry_mod.bundled_data.read("/api/decision/vocabulary-successor.json")
    if raw_vocabulary is not None:
        entry_mod._bundled_vocabulary_text = raw_vocabulary.decode("utf-8")
        entry_mod._bundled_vocabulary = json.loads(entry_mod._bundled_vocabulary_text)
    entry_mod._bundled_decision_snapshot = snapshot
    return snapshot


def decision_holder(entry_mod, origin: str, *, env=None):
    if entry_mod._bundled_decision_holder is not None:
        return entry_mod._bundled_decision_holder
    holder = entry_mod._decision_holders.get(origin)
    if holder is None:
        snapshot_url = origin + entry_mod.DECISION_SNAPSHOT_PATH
        fetcher = (
            entry_mod._snapshot_fetcher(snapshot_url, env=env)
            if env is not None
            else entry_mod._snapshot_fetcher(snapshot_url)
        )
        holder = entry_mod._decide_service().SnapshotHolder(
            fetcher,
            bundled_snapshot=entry_mod._bundled_decision_snapshot,
            bundled_successor=entry_mod._bundled_successor_metadata,
            load_successor=entry_mod._load_bundled_successor)
        entry_mod._decision_holders[origin] = holder
        if entry_mod._bundled_decision_snapshot is not None:
            entry_mod._bundled_decision_holder = holder
    return holder


async def read_vocabulary(
    entry_mod, origin: str = "", *, successor: bool = False, env=None,
) -> tuple[dict, str] | None:
    """Read the trimmed decision vocabulary from R2 ``CATALOGUE`` or ``bundled_data``."""
    path = (
        "/api/decision/vocabulary-successor.json"
        if successor
        else "/api/decision/vocabulary.json"
    )
    url = origin + path if origin else path
    configured, raw = await catalogue_store.read_catalogue(
        _resolve_env(entry_mod, env), url, stream=False,
    )
    if configured:
        if raw is None:
            return None
        text = raw.decode("utf-8")
        return json.loads(text), text
    bundled, raw = entry_mod._bundled_read(url)
    if bundled and raw is not None:
        text = raw.decode("utf-8")
        return json.loads(text), text
    return None


async def load_export(entry_mod, origin: str, *, force: bool = False, env=None):
    """Fetch the export, or reuse the copy this isolate already has.

    A failed refresh does not discard a good copy: an export that still answers
    beats an error, which is the same call the CLI makes about a stale snapshot.
    """
    cache = entry_mod._cache
    fresh = (entry_mod.time.time() - float(cache["at"])) < entry_mod.EXPORT_TTL_SECONDS
    resolved_env = _resolve_env(entry_mod, env)
    has_bundle = entry_mod._has_bundled_data() or catalogue_store.is_configured(resolved_env)
    if not force and (fresh or has_bundle) and cache["candidates"] is not None:
        return cache["candidates"], cache["hardware"]

    env_ctx = catalogue_store.use_env(env) if env is not None else nullcontext()
    with env_ctx:
        try:
            candidates, prepared = await entry_mod._read_rank_export(origin)
        except Exception as exc:  # noqa: BLE001 - surfaced on /v1/health, never swallowed
            cache["error"] = f"{type(exc).__name__}: {exc}"
            if cache["candidates"] is not None:
                return cache["candidates"], cache["hardware"]
            raise

        try:
            hardware = await entry_mod._get_json(origin + entry_mod.HARDWARE_PATH)
        except Exception:  # noqa: BLE001 - optional; `environment.hardware` reports its absence
            hardware = None

    cache.update({"at": entry_mod.time.time(), "candidates": candidates,
                  "prepared": prepared,
                  "hardware": hardware, "error": None})
    return candidates, hardware


async def read_rank_export(entry_mod, origin: str, *, env=None):
    """The rank export as retained metadata plus one `Candidate` per row."""
    url = origin + entry_mod.CANDIDATES_PATH
    configured, raw = await catalogue_store.read_catalogue(
        _resolve_env(entry_mod, env), url, stream=True,
    )
    if configured:
        if raw is None:
            raise RuntimeError("private catalogue is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return service.load_rank_export(stream)
    bundled, raw = entry_mod._bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return service.load_rank_export(stream)
    response = await entry_mod.fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return service.load_rank_export(StringIO(await response.text()))


async def read_policy_catalogue(entry_mod, origin: str, *, env=None):
    """Stream the catalogue into the fields a check reads.

    The export's other members (region lists, the primary provider) are dropped
    as each model is read, so the isolate does not keep a second fat copy
    (MODEL-409).
    """
    url = origin + entry_mod.POLICY_PATH
    configured, raw = await catalogue_store.read_catalogue(
        _resolve_env(entry_mod, env), url, stream=True,
    )
    if configured:
        if raw is None:
            raise RuntimeError("private catalogue is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return policy_service.load_policy_catalogue(stream)
    bundled, raw = entry_mod._bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return policy_service.load_policy_catalogue(stream)
    response = await entry_mod.fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return policy_service.load_policy_catalogue(StringIO(await response.text()))


async def load_policy_catalogue(entry_mod, origin: str, *, env=None):
    """Fetch `/api/policy/catalogue.json`, or reuse this isolate's copy.

    Same posture as `_load_export`: a failed refresh keeps a good copy rather
    than turning a working endpoint into an error.
    """
    policy_cache = entry_mod._policy_cache
    fresh = (entry_mod.time.time() - float(policy_cache["at"])) < entry_mod.EXPORT_TTL_SECONDS
    has_catalogue = catalogue_store.is_configured(_resolve_env(entry_mod, env))
    if (fresh or has_catalogue) and policy_cache["catalogue"] is not None:
        return policy_cache["catalogue"]
    env_ctx = catalogue_store.use_env(env) if env is not None else nullcontext()
    with env_ctx:
        try:
            catalogue = await entry_mod._read_policy_catalogue(origin)
        except Exception as exc:  # noqa: BLE001 - surfaced on /v1/health, never swallowed
            policy_cache["error"] = f"{type(exc).__name__}: {exc}"
            if policy_cache["catalogue"] is not None:
                return policy_cache["catalogue"]
            raise
    policy_cache.update({"at": entry_mod.time.time(), "catalogue": catalogue, "error": None})
    return catalogue


def store_state(entry_mod, state: str, *, error: str | None = None) -> None:
    entry_mod._store_cache.update({"state": state, "error": error,
                                   "message": error or entry_mod.STORE_MESSAGES.get(state)})


async def load_determinations(entry_mod, env):
    """Read the determination store out of KV, or return `None`.

    `None` means "not available", and every caller of this treats that as a
    refusal rather than as an empty store: an empty store would answer
    `undetermined` for everything, which is exactly the free answer, which is
    the one thing a paid caller must never receive by accident.

    The reason is recorded in `_store_cache["state"]`, one of the four
    `STORE_*` values. Only `broken` sets `_store_cache["error"]`: no binding
    and no manifest yet are states, not faults.

    The manifest is read first and each blob is verified against the SHA-256 it
    records. That is what makes the loader's write order meaningful — a load
    that died between the two blobs leaves a manifest describing the previous
    pair, and a mismatch here is a hard failure rather than a half-snapshot.
    """
    kv = getattr(env, "DETERMINATIONS", None)
    if kv is None:
        entry_mod._store_state(entry_mod.STORE_UNBOUND)
        return None
    store_cache = entry_mod._store_cache
    fresh = (entry_mod.time.time() - float(store_cache["at"])) < entry_mod.EXPORT_TTL_SECONDS
    if fresh and store_cache["store"] is not None:
        return store_cache["store"]

    try:
        manifest_text = await kv.get(entry_mod.KV_MANIFEST)
        if entry_mod._absent(manifest_text):
            # Nothing loaded yet. A missing manifest is the empty store, and the
            # blobs are not read: without a manifest there is nothing to verify
            # them against, and a stray blob is not a bundle.
            entry_mod._store_state(entry_mod.STORE_EMPTY)
            return None
        manifest = json.loads(str(manifest_text))
        if not isinstance(manifest, dict):
            raise RuntimeError(f"{entry_mod.KV_MANIFEST} is not a JSON object")
        blobs = {}
        for key in (entry_mod.KV_COMMERCIAL_USE, entry_mod.KV_RESIDENCY):
            text = await kv.get(key)
            if entry_mod._absent(text):
                raise RuntimeError(f"{key} is named by the manifest and is not in "
                                   "the namespace")
            text = str(text)
            expected = (manifest.get("blobs") or {}).get(key, {}).get("sha256")
            actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if expected != actual:
                raise RuntimeError(
                    f"{key} does not match the manifest (sha256 {actual[:12]} vs "
                    f"{expected}). The bundle is mid-load or was written by hand.")
            blobs[key] = json.loads(text)
        store = {
            "bundle_version": manifest.get("bundle_version"),
            "generated_on": manifest.get("generated_on"),
            "commercial_use": blobs[entry_mod.KV_COMMERCIAL_USE].get("commercial_use") or {},
            "residency": blobs[entry_mod.KV_RESIDENCY].get("residency") or {},
        }
    except Exception as exc:  # noqa: BLE001 - reported; never degraded into a free answer
        entry_mod._store_state(entry_mod.STORE_BROKEN, error=f"{type(exc).__name__}: {exc}")
        return None

    store_cache.update({"at": entry_mod.time.time(), "store": store})
    entry_mod._store_state(entry_mod.STORE_LOADED)
    return store
