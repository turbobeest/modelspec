"""The Worker's Cloudflare entry point (MODEL-68, MODEL-80).

Deliberately thin. Everything that decides what the answer is lives in
`rank_service.py` and `policy_service.py`, which import nothing from the
Workers runtime and are therefore exercised directly by
`tests/test_rank_worker.py` and `tests/test_policy_check.py` under CPython.
What is left here is transport: route, read the body, fetch the published
export, read the determination store, serialise, and report the deployed
version.

The decision endpoints differ in one way that matters. `POST /v1/rank`,
`POST /v1/decide`, and `POST /v1/compare` hold no private data at all.
`POST /v1/policy-check` (MODEL-80) answers from the
public export *plus*, for an entitled caller, the policy determinations — which
are the paid product, are never in this repository, and reach the Worker only
through Workers KV, staged by `api/worker/load_determinations.py`. See
`docs/policy-check-api.md` for the trust boundary. `_entitlement()` below is the
one place a request is granted the private store, and it grants it by the tier
MODEL-69's access gate resolved from a presented key.

`POST /v1/signals` (MODEL-113) is a separate intake path. It authenticates the
exact body with a Grok Bot HMAC secret and writes a pending record to the
existing `ACCESS` KV namespace. Its read and acknowledgement routes require a
different secret held only by the repository workflow. The feature ships off.

`POST /v1/feedback` (MODEL-221) takes a rating of an answer from a person or an
agent, with no key. Storage ships off (`FEEDBACK_ENABLED`); when on, a record
goes to its own KV namespace, `FEEDBACK`, and holds no address, key or user
agent. `feedback_service.py` owns the rules; `docs/design/feedback-privacy.md`
says why.

All decision POST endpoints pass through that gate (`access.gate`, `docs/api-access.md`)
after the body is read and before any export is fetched. Access enforcement
is on (`ACCESS_ENFORCED`): machine data requests need a key. The free decide
page authenticates with a verified visit token for decide and vocabulary.
Presented keys are checked, metered and served per their tier; a bad key is
refused rather than downgraded to anonymous.

The export is the same static JSON the sites and the CLI read
(`https://modelspec.dev/api/rank/...`). There is no database and no private
store on this path: the endpoint computes a fresh answer from current public
data on every request, which is the whole reason it exists.

`BUILD_COMMIT` is the deployed version. CI injects it per deploy
(`wrangler deploy --var`), `/v1/health` and every response echo it back as
`service_commit`, and the deploy's smoke test refuses to pass until the value it
reads is the sha it just pushed. MODEL-9 shipped three changes that were never
exercised because a smoke test could not tell a new deployment from an old
instance still answering; this is the cheap version of that lesson for a Worker.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO, StringIO, TextIOWrapper
from urllib.parse import parse_qs, urlparse

# Load the private bundle before request schemas.
try:
    import bundled_data
except ModuleNotFoundError as exc:
    if exc.name != "bundled_data":
        raise

import access
import access_limits
import agent_guide
import access_config
import access_keys
import access_kv
import billing_stripe
import access_sandbox
import billing
import billing_page
import body_json
import credits
import decide_service
import decision_link
import display_vocabulary
import feedback_service
import human_gate
import kv_value
import access_operator
import policy_service
import rank_service as service
import signals_service
import telemetry
import visitor
import visit_token
import x402
from credits_do import CreditsObject  # noqa: F401 — Wrangler class_name
from human_gate_do import HumanGateObject  # noqa: F401 — Wrangler class_name
from js import fetch
from workers import Response, WorkerEntrypoint

from decision.registry import default as _decision_registry
from decision.json_stream import load_json
from decision import hardware_fit

#: Files the endpoint reads. `candidates.json` is the catalogue; `hardware.json`
#: is the device vocabulary, added by MODEL-68 and absent from older exports —
#: its loss degrades `environment.hardware` to "refused", never to a wrong
#: answer.
CANDIDATES_PATH = "/api/rank/candidates.json"
HARDWARE_PATH = "/api/rank/hardware.json"
#: The public half of the compliance answer (MODEL-80): licence, origin,
#: commercial-use grant and per-platform availability for every card.
POLICY_PATH = "/api/policy/catalogue.json"
DECISION_SNAPSHOT_PATH = "/api/decision/snapshot.json.gz"
#: Reserved URL shape for the separate retained-snapshot hosting work. Unlike
#: ``DECISION_SNAPSHOT_PATH``, this is not a currently published static path;
#: comparison requests report ``comparison_snapshot_unavailable`` on its 404.
DECISION_HISTORY_TEMPLATE = "/api/decision/snapshots/{snapshot_id}.json.gz"
SNAPSHOT_KEY_VAR = "MODELSPEC_SNAPSHOT_KEY"
SIGNALS_ENABLED_VAR = "SIGNALS_ENABLED"
SIGNALS_HMAC_SECRET_VAR = "SIGNALS_HMAC_SECRET"
SIGNALS_READ_KEY_VAR = "SIGNALS_READ_KEY"
#: MODEL-221. Feedback storage: the switch (ships off), its own KV namespace,
#: and the secret that keys the abuse-limit counters so no address is stored.
FEEDBACK_ENABLED_VAR = "FEEDBACK_ENABLED"
FEEDBACK_BINDING = "FEEDBACK"
FEEDBACK_PEPPER_VAR = "FEEDBACK_LIMIT_PEPPER"
#: Comma-separated extra browser origins for local development only
#: (`--var FEEDBACK_DEV_ORIGINS:http://localhost:8000`). Empty in wrangler.jsonc.
FEEDBACK_DEV_ORIGINS_VAR = "FEEDBACK_DEV_ORIGINS"

#: KV keys holding the private determinations, staged by
#: `api/worker/load_determinations.py`. The manifest is read first and verified
#: against the blobs, so a half-finished load is never served.
KV_MANIFEST = "determinations/manifest"
KV_COMMERCIAL_USE = "determinations/commercial_use"
KV_RESIDENCY = "determinations/residency"

#: MODEL-69. The KV binding that holds key records and their counters — not
#: `DETERMINATIONS`, which holds our research and is only ever read. Bound in
#: `wrangler.jsonc` since 2026-09-18; a Worker deployed without it refuses a
#: presented live key `access_store_not_configured`.
ACCESS_BINDING = "ACCESS"
#: The enforcement switch. Off: an unkeyed request is served as the free tier,
#: exactly as before MODEL-69, and a presented key is checked. On: an unkeyed
#: request is a 401. Flipped in `wrangler.jsonc` once keys can be obtained.
ACCESS_ENFORCED_VAR = "ACCESS_ENFORCED"
#: MODEL-73. Hosted Checkout and the webhook that records the entitlement. Ships off.
BILLING_ENABLED_VAR = "BILLING_ENABLED"
STRIPE_WEBHOOK_SECRET_VAR = "STRIPE_WEBHOOK_SECRET"
STRIPE_SECRET_KEY_VAR = "STRIPE_SECRET_KEY"

#: Everything this Worker serves. Named back to the caller by every 404, so an
#: unrouted path — the bare root included — is a usable answer rather than a
#: dead end. `.github/scripts/check_rank_response.py` asserts every one of them
#: is named. `/v1/policy-check` (MODEL-80) is on this list for the same reason
#: `/v1/rank` is: a caller who mistypes it must be told it exists.
ACCEPTED_ENDPOINTS = (
    "POST /v1/rank", "POST /v1/decide", "POST /v1/compare", "POST /v1/compare-models",
    "POST /v1/policy-check", "POST /v1/hardware-fit", "POST /v1/feedback", "DELETE /v1/feedback", "GET /v1/health",
    "POST /v1/signals", "POST /v1/signals/discovered",
    "GET /v1/signals/pending", "POST /v1/signals/ack",
    "GET /v1/credits", "GET /v1/human-status", "GET /v1/auth-check",
    "POST /v1/billing/checkout", "POST /v1/billing/stripe-webhook",
    "GET /v1/billing/claim", "POST /v1/billing/claim", "POST /v1/billing/rotate",
)



def _accepted_endpoints(env) -> list[str]:
    """ACCEPTED_ENDPOINTS plus the routes this deployment switches on."""
    return [*ACCEPTED_ENDPOINTS,
            *(["POST /v1/visit-token"] if visit_token.enabled(env) else []),
            *(["GET /v1/vocabulary"] if globals().get("bundled_data") is not None else [])]


#: The subset that takes a body. All refuse a wrong verb through the one
#: `_method_not_allowed` below, and a path outside this tuple is a 404 before
#: anything is read or fetched.
POST_ENDPOINTS = ("/v1/rank", "/v1/decide", "/v1/compare", "/v1/compare-models", "/v1/policy-check", "/v1/hardware-fit")

# The browser clients: the production site (what SITE_MODE=live serves on the
# apex and www) and the private Pages preview branch deployed by
# `.github/workflows/deploy-sites.yml`, which is what gets tested before a flip.
CORS_ORIGINS = frozenset({
    "https://modelspec.dev",
    "https://www.modelspec.dev",
    "https://internal.modelspec-ax6.pages.dev",
})

#: How long a fetched export is reused inside one isolate. Short enough that a
#: site deploy reaches callers quickly, long enough that a burst of requests
#: does not re-fetch 2 MB each time.
EXPORT_TTL_SECONDS = 300

#: Module-scope, so it survives across requests within an isolate and is
#: rebuilt by the memory snapshot on a cold start.
_cache: dict[str, object] = {"at": 0.0, "candidates": None, "hardware": None,
                            "prepared": None, "error": None}

#: The policy export and the determination store, cached on the same terms. The
#: determinations change when someone runs the loader, which is rare; the TTL
#: is the same one so that a deploy and a load both reach callers in five
#: minutes rather than by two different rules.
_policy_cache: dict[str, object] = {"at": 0.0, "catalogue": None, "error": None}
#: One `decide_service.SnapshotHolder` per export origin (MODEL-159): the
#: verified snapshot, revalidated against the origin at most once a minute.
_decision_holders: dict[str, object] = {}
#: `state` is one of the `STORE_*` values below; `error` is set only when it is
#: `broken`; `message` is the operator-facing sentence for whichever it is.
_store_cache: dict[str, object] = {"at": 0.0, "store": None, "error": None,
                                   "state": None, "message": None}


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
        # A malformed required vocabulary must fail deployment snapshot creation,
        # rather than publish an isolate that cannot serve its bundled data.
        _bundled_vocabulary_text = _vocabulary_bytes.decode("utf-8")
        _bundled_vocabulary = json.loads(_bundled_vocabulary_text)
    del _vocabulary_bytes

# Captured as False at deployment, then claimed before the first request awaits.
# Never retain a request, environment, or timer from deployment in the snapshot.
_isolate_served = False


def _decide_service():
    return decide_service


def _bundled_read(url: str, *, stream: bool = False):
    try:
        import bundled_data
    except ModuleNotFoundError as exc:
        if exc.name != "bundled_data":
            raise
        return False, None
    # A bundled deployment never falls back to public data, including history.
    path = urlparse(url).path
    return True, _bundled_stream(bundled_data, path) if stream else bundled_data.read(path)


def _bundled_stream(bundle, path: str):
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


async def _get_json(url: str):
    bundled, raw = _bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return load_json(stream)
    response = await fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return json.loads(await response.text())


# Bundled exports cannot change within this deployment. Prepare them in the
# deployment memory snapshot, as we already do for the decision snapshot.
if globals().get("bundled_data") is not None:
    _rank_source = _bundled_stream(bundled_data, CANDIDATES_PATH)
    if _rank_source is not None:
        # Malformed required candidates must fail deployment snapshot creation.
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


class _Fetched:
    def __init__(self, status: int, etag: str | None, body: bytes | None):
        self.status, self.etag, self.body = status, etag, body


def _snapshot_fetcher(url: str):
    """A conditional GET of the snapshot, for `decide_service.SnapshotHolder`."""

    async def fetch_snapshot(etag: str | None) -> _Fetched:
        bundled, raw = _bundled_read(url)
        if bundled:
            if raw is None:
                return _Fetched(404, None, None)
            import hashlib
            tag = hashlib.sha256(raw).hexdigest()
            return _Fetched(304, tag, None) if etag == tag else _Fetched(200, tag, raw)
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
        response = await fetch(url, options)
        status = int(response.status)
        # A missing header is JS null, which Pyodide does not turn into None.
        raw_tag = response.headers.get("etag")
        tag = None if kv_value.absent(raw_tag) else str(raw_tag)
        if status != 200:
            return _Fetched(status, tag, None)
        from js import Uint8Array

        view = Uint8Array.new(await response.arrayBuffer())
        return _Fetched(status, tag, bytes(view.to_py()))

    return fetch_snapshot


def _load_bundled_successor(key):
    import hashlib

    global _bundled_decision_snapshot, _bundled_vocabulary, _bundled_vocabulary_text
    _bundled_decision_snapshot = None
    _bundled_vocabulary = None
    _bundled_vocabulary_text = None
    raw = bundled_data.read("/api/decision/snapshot-successor.json.gz")
    metadata = _bundled_successor_metadata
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
    raw_vocabulary = bundled_data.read("/api/decision/vocabulary-successor.json")
    if raw_vocabulary is not None:
        _bundled_vocabulary_text = raw_vocabulary.decode("utf-8")
        _bundled_vocabulary = json.loads(_bundled_vocabulary_text)
    _bundled_decision_snapshot = snapshot
    return snapshot


def _decision_holder(origin: str):
    global _bundled_decision_holder
    if _bundled_decision_holder is not None:
        return _bundled_decision_holder
    holder = _decision_holders.get(origin)
    if holder is None:
        holder = _decide_service().SnapshotHolder(
            _snapshot_fetcher(origin + DECISION_SNAPSHOT_PATH),
            bundled_snapshot=_bundled_decision_snapshot,
            bundled_successor=_bundled_successor_metadata,
            load_successor=_load_bundled_successor)
        _decision_holders[origin] = holder
        if _bundled_decision_snapshot is not None:
            _bundled_decision_holder = holder
    return holder


async def _load_export(origin: str, *, force: bool = False):
    """Fetch the export, or reuse the copy this isolate already has.

    A failed refresh does not discard a good copy: an export that still answers
    beats an error, which is the same call the CLI makes about a stale snapshot.
    """
    fresh = (time.time() - float(_cache["at"])) < EXPORT_TTL_SECONDS
    if not force and (fresh or globals().get("bundled_data") is not None) and _cache["candidates"] is not None:
        return _cache["candidates"], _cache["hardware"]

    try:
        candidates, prepared = await _read_rank_export(origin)
    except Exception as exc:  # noqa: BLE001 - surfaced on /v1/health, never swallowed
        _cache["error"] = f"{type(exc).__name__}: {exc}"
        if _cache["candidates"] is not None:
            return _cache["candidates"], _cache["hardware"]
        raise

    try:
        hardware = await _get_json(origin + HARDWARE_PATH)
    except Exception:  # noqa: BLE001 - optional; `environment.hardware` reports its absence
        hardware = None

    _cache.update({"at": time.time(), "candidates": candidates,
                   "prepared": prepared,
                   "hardware": hardware, "error": None})
    return candidates, hardware


async def _read_rank_export(origin: str):
    """The rank export as retained metadata plus one `Candidate` per row."""
    url = origin + CANDIDATES_PATH
    bundled, raw = _bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return service.load_rank_export(stream)
    response = await fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return service.load_rank_export(StringIO(await response.text()))


async def _read_policy_catalogue(origin: str):
    """Stream the catalogue into the fields a check reads.

    The export's other members (region lists, the primary provider) are dropped
    as each model is read, so the isolate does not keep a second fat copy
    (MODEL-409).
    """
    url = origin + POLICY_PATH
    bundled, raw = _bundled_read(url, stream=True)
    if bundled:
        if raw is None:
            raise RuntimeError("private bundle is missing a required export")
        with TextIOWrapper(raw, encoding="utf-8") as stream:
            return policy_service.load_policy_catalogue(stream)
    response = await fetch(url)
    if not response.ok:
        raise RuntimeError(f"{url} returned HTTP {response.status}")
    return policy_service.load_policy_catalogue(StringIO(await response.text()))


async def _load_policy_catalogue(origin: str):
    """Fetch `/api/policy/catalogue.json`, or reuse this isolate's copy.

    Same posture as `_load_export`: a failed refresh keeps a good copy rather
    than turning a working endpoint into an error.
    """
    fresh = (time.time() - float(_policy_cache["at"])) < EXPORT_TTL_SECONDS
    if fresh and _policy_cache["catalogue"] is not None:
        return _policy_cache["catalogue"]
    try:
        catalogue = await _read_policy_catalogue(origin)
    except Exception as exc:  # noqa: BLE001 - surfaced on /v1/health, never swallowed
        _policy_cache["error"] = f"{type(exc).__name__}: {exc}"
        if _policy_cache["catalogue"] is not None:
            return _policy_cache["catalogue"]
        raise
    _policy_cache.update({"at": time.time(), "catalogue": catalogue, "error": None})
    return catalogue


#: The four states of the determination store, as `/v1/health` names them.
#: `unbound` and `empty` are normal and carry no error; `broken` is the only
#: one that does, and it stays loud. Every state but `loaded` makes
#: `_load_determinations` return `None`, so an entitled request is refused
#: with 503 in all three — an empty store is not an empty answer.
STORE_UNBOUND = "unbound"
STORE_EMPTY = "empty"
STORE_LOADED = "loaded"
STORE_BROKEN = "broken"

#: What each non-error state means, in the words an operator reads.
STORE_MESSAGES = {
    STORE_UNBOUND: "no DETERMINATIONS KV binding on this deployment",
    STORE_EMPTY: (f"no determinations loaded yet: {KV_MANIFEST} is not in the "
                  "namespace; run api/worker/load_determinations.py"),
}

#: "No such key", whichever way KV and Pyodide spell it. Shared with the access
#: store's adapter so the two cannot disagree (`kv_value.py`, #104).
_absent = kv_value.absent


def _store_state(state: str, *, error: str | None = None) -> None:
    _store_cache.update({"state": state, "error": error,
                         "message": error or STORE_MESSAGES.get(state)})


async def _load_determinations(env):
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
        _store_state(STORE_UNBOUND)
        return None
    fresh = (time.time() - float(_store_cache["at"])) < EXPORT_TTL_SECONDS
    if fresh and _store_cache["store"] is not None:
        return _store_cache["store"]

    try:
        manifest_text = await kv.get(KV_MANIFEST)
        if _absent(manifest_text):
            # Nothing loaded yet. A missing manifest is the empty store, and the
            # blobs are not read: without a manifest there is nothing to verify
            # them against, and a stray blob is not a bundle.
            _store_state(STORE_EMPTY)
            return None
        manifest = json.loads(str(manifest_text))
        if not isinstance(manifest, dict):
            raise RuntimeError(f"{KV_MANIFEST} is not a JSON object")
        blobs = {}
        for key in (KV_COMMERCIAL_USE, KV_RESIDENCY):
            text = await kv.get(key)
            if _absent(text):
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
            "commercial_use": blobs[KV_COMMERCIAL_USE].get("commercial_use") or {},
            "residency": blobs[KV_RESIDENCY].get("residency") or {},
        }
    except Exception as exc:  # noqa: BLE001 - reported; never degraded into a free answer
        _store_state(STORE_BROKEN, error=f"{type(exc).__name__}: {exc}")
        return None

    _store_cache.update({"at": time.time(), "store": store})
    _store_state(STORE_LOADED)
    return store


def _exempt(tier) -> bool:
    return (tier is not None and tier.paid and tier.live_data
            and (tier.unlimited or tier.credits_exempt))


def _entitlement(tier, *, funded: bool = False) -> str:
    """Which store this request may read. The one place the private store is granted.

    A funded key (credits remaining for this call) gets the determinations.
    A credit-exempt paid tier still does. Exemption is configured on its row
    or follows unlimited limits. Everything else,
    anonymous included, is the free tier: a complete and labelled answer
    (`determinations.included: false`), not a degraded one.
    """
    if funded:
        return policy_service.ENTITLEMENT_DETERMINATIONS
    if _exempt(tier):
        return policy_service.ENTITLEMENT_DETERMINATIONS
    return policy_service.ENTITLEMENT_PUBLIC


def _access_store(env):
    """The key store, or a stand-in that refuses every read when none is bound."""
    binding = getattr(env, ACCESS_BINDING, None)
    if binding is None:
        return access_kv.UnboundKV(ACCESS_BINDING)
    return access_kv.CloudflareKV(binding)


def _key_authority(env):
    """The authoritative key state: the ledger Durable Object, or None unbound.

    KV holds a cache of each key record. Revocation and new keys are written
    to the ledger object first, and every keyed request reads both.
    """
    return billing.key_authority(credits.ledger_from_env(env))


def _billing_unconfigured(service_commit: str):
    """The tier table is missing, so Checkout/webhook cannot map a price."""
    outcome = billing._refusal(
        billing.BILLING_NOT_CONFIGURED,
        "the access/billing layer is not configured on this deployment",
        service_commit=service_commit, endpoint="billing")
    return outcome.status, outcome.body


def _billing_unreadable(service_commit: str, endpoint: str):
    """A billing body the runtime could not read: the documented 400, never a raise."""
    outcome = billing._refusal(
        billing.INVALID_REQUEST, "the body could not be read",
        service_commit=service_commit, endpoint=endpoint)
    return _json_response(outcome.status, outcome.body, outcome.headers)


def _catalog_rate_limited(begun, policy, outcome, cors):
    """The read meter's 429, in the same shape as a tier rate limit."""
    now = datetime.now(UTC)
    day_bucket, day_reset = access_limits.day_window(now)
    minute_bucket, minute_reset = access_limits.minute_window(now)
    day = access_limits.WindowState(
        scope=access_limits.DAY, bucket=day_bucket, limit=begun.daily_cap,
        used=begun.read_count, resets_at=day_reset,
        window="1 day, fixed, resetting at 00:00:00 UTC",
        window_seconds=access_limits.DAY_SECONDS,
    )
    minute = access_limits.WindowState(
        scope=access_limits.MINUTE, bucket=minute_bucket, limit=begun.burst_limit,
        used=begun.read_burst, resets_at=minute_reset,
        window="1 minute, fixed, resetting on the UTC minute",
        window_seconds=access_limits.MINUTE_SECONDS,
    )
    refused = day if begun.reason == "daily" else minute
    meter = access_limits.MeterOutcome(False, (day, minute), refused)
    record = access_keys.KeyRecord(
        key_id=getattr(outcome, "key_id", None) or "",
        tier=getattr(outcome, "tier", None) or "",
        owner="", created_at="")
    status, body = access.rate_limited_body(meter, record, policy, now, {})
    return _json_response(status, body, {**cors, **access._rate_limit_headers(meter, now)})


async def _post_overage(env, spec, customer_id: str, units: int, identifier: str, *,
                        holder: str = "") -> None:
    """Report settled Scale overage. Never raises: the answer is already owed.

    Sends at most 3 stored events, then the open backlog, then this
    event. Each post waits at most 5 seconds and sends `timestamp` so Stripe
    bills the period the usage happened. The backlog identifier comes from the
    ledger. When that identifier is missing, this event is parked and nothing
    is sent under a made-up id. An event without an identifier is never sent;
    parking it adds its units to `overage_unreported`. The first of those sends that is not
    accepted stops the report: the rest are skipped, and this event is parked
    with `note_uncertain` under the identifier it already has. A retry that
    gets a definite non-duplicate 4xx is removed and its units go to
    `overage_unreconciled`. Entries older than 20 hours are moved there
    before any retry. A definite HTTP 4xx on this event's own send still adds
    its units to `overage_unreported`. Zero units drains stored commits only.
    """
    if spec is None or not spec.active or not customer_id:
        return
    secret = str(getattr(env, "STRIPE_SECRET_KEY", "") or "")
    if not secret:
        return
    ledger = credits.ledger_from_env(env)
    occurred = int(time.time())

    async def send(value: int, event_id: str, timestamp: int) -> None:
        await billing_stripe.create_meter_event(
            secret=secret, event_name=spec.meter_event, customer_id=customer_id,
            value=value, identifier=event_id, timestamp=timestamp, http=_stripe_http,
            timeout_ms=5_000)

    named = bool(str(identifier or "").strip())

    async def park() -> None:
        """Keep this event for a later report. An unnamed one was never sent,
        so it joins the unreported total, which the next backlog names."""
        if units < 1:
            return
        try:
            if named:
                await ledger.note_uncertain(holder, units, identifier, occurred)
            else:
                await ledger.note_unreported(
                    holder, units, "unreported", customer_id, spec.meter_event)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_unreported_write_failed",
                where="entry._post_overage.park",
                exc=exc,
                error_code="overage_record_failed",
                detail="could not record unreported overage",
            )

    if holder:
        pending: list[tuple[str, int, int, bool]] = []
        try:
            pending = await ledger.open_meter_events(holder, occurred)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_uncertain_read_failed",
                where="entry._post_overage.open_meter_events",
                exc=exc,
                error_code="overage_read_failed",
                detail="could not read uncertain overage",
            )
        limit = credits.UNCERTAIN_RETRIES_PER_REQUEST
        for event_id, value, created_at, first_attempt in pending[:limit]:
            try:
                await send(value, event_id, int(created_at))
            except Exception as exc:
                if billing_stripe.meter_event_was_rejected(exc):
                    try:
                        if first_attempt:
                            await ledger.note_unreported(
                                holder, value, event_id, customer_id, spec.meter_event)
                        else:
                            await ledger.unreconcile_uncertain(holder, event_id)
                    except Exception as inner_exc:
                        telemetry.log_dead_letter(
                            event="overage_unreconcile_failed",
                            where="entry._post_overage.unreconcile",
                            exc=inner_exc,
                            error_code="overage_unreconcile_failed",
                            detail="could not unreconcile overage",
                        )
                else:
                    telemetry.log_dead_letter(
                        event="overage_retry_failed",
                        where="entry._post_overage.retry",
                        exc=exc,
                        error_code="overage_retry_failed",
                        detail="scale overage retry failed",
                    )
                await park()
                return
            try:
                await ledger.ack_uncertain(holder, event_id)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_ack_failed",
                    where="entry._post_overage.ack_uncertain",
                    exc=exc,
                    error_code="overage_ack_failed",
                    detail="could not clear uncertain overage",
                )

        outstanding = 0
        seq = 0
        backlog_id = ""
        try:
            outstanding, seq, backlog_id = await ledger.open_backlog(holder)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_backlog_read_failed",
                where="entry._post_overage.open_backlog",
                exc=exc,
                error_code="overage_read_failed",
                detail="could not read unreported overage",
            )
        if outstanding > 0:
            if not str(backlog_id or "").strip():
                telemetry.log_dead_letter(
                    event="overage_backlog_missing_id",
                    where="entry._post_overage.backlog",
                    error_code="overage_backlog_missing_id",
                    detail="scale overage backlog has no identifier",
                )
                await park()
                return
            try:
                await send(outstanding, backlog_id, occurred)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_backlog_send_failed",
                    where="entry._post_overage.send_backlog",
                    exc=exc,
                    error_code="overage_backlog_failed",
                    detail="scale overage backlog failed",
                )
                await park()
                return
            try:
                await ledger.ack_backlog(holder, outstanding, seq, backlog_id)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_backlog_ack_failed",
                    where="entry._post_overage.ack_backlog",
                    exc=exc,
                    error_code="overage_ack_failed",
                    detail="could not clear unreported overage",
                )

    if units < 1:
        return
    if not named:
        await park()
        return
    try:
        await send(units, identifier, occurred)
    except Exception as exc:
        telemetry.log_dead_letter(
            event="overage_meter_send_failed",
            where="entry._post_overage.send",
            exc=exc,
            error_code="overage_meter_failed",
            detail="scale overage meter event failed",
        )
        try:
            if billing_stripe.meter_event_was_rejected(exc):
                await ledger.note_unreported(
                    holder, units, identifier, customer_id, spec.meter_event)
            else:
                await ledger.note_uncertain(holder, units, identifier, occurred)
        except Exception as inner_exc:
            telemetry.log_dead_letter(
                event="overage_unreported_write_failed",
                where="entry._post_overage.fallback_record",
                exc=inner_exc,
                error_code="overage_record_failed",
                detail="could not record unreported overage",
            )


async def _stripe_http(url: str, *, method: str, headers: dict, body: str,
                       timeout_ms: int | None = None):
    """Workers HTTP adapter, injected into billing and Turnstile tests."""
    native = {"method": method, "headers": headers}
    if method not in {"GET", "HEAD"}:
        native["body"] = body
    try:  # pragma: no cover - isolate only
        from js import Object  # type: ignore[import-not-found]
        from pyodide.ffi import to_js  # type: ignore[import-not-found]
        if timeout_ms is not None:
            from js import AbortSignal
            native["signal"] = AbortSignal.timeout(timeout_ms)
        options = to_js(native, dict_converter=Object.fromEntries)
    except ImportError:
        options = native
        if timeout_ms is not None:
            options["timeout_ms"] = timeout_ms
    return await fetch(url, options)


def _known_hardware_for_sandbox(payload) -> set[str]:
    """The sandbox reads no hardware vocabulary, so it cannot refuse a device id.

    It accepts whichever id was sent, filters nothing by it, and says so by
    echoing it with `applied.hardware_id: null`. Every other field is validated
    by the live parser, so an integrator's error handling meets the same
    refusals it will meet with a live key.
    """
    environment = payload.get("environment") if isinstance(payload, dict) else None
    hardware = environment.get("hardware") if isinstance(environment, dict) else None
    return {hardware} if isinstance(hardware, str) else set()


_VOCABULARY_LOOKUP_KEYS = ("section", "search", "id", "ids", "detail", "offset", "limit")


def _sandbox_key_presented(request, env) -> bool:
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


def _vocabulary_lookup(vocabulary: dict, text: str, request) -> str:
    """The served vocabulary text, narrowed by the request's lookup parameters.

    ``text`` is returned unchanged without one. A malformed lookup raises
    ``ValueError``, answered as ``400 invalid_request``. Shared by the live and
    the sandbox vocabulary (MODEL-675), so both refuse the same lookups.
    """
    query = parse_qs(urlparse(str(request.url)).query, keep_blank_values=True)
    if not any(key in query for key in _VOCABULARY_LOOKUP_KEYS):
        return text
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


async def _verify_turnstile(secret: str, token: str) -> dict:
    response = await _stripe_http(
        human_gate.SITEVERIFY, method="POST",
        headers={"content-type": "application/json"},
        body=json.dumps({"secret": secret, "response": token}), timeout_ms=10_000)
    return json.loads(await response.text()) if int(response.status) == 200 else {"success": False}


def _hardware_fit_error(code: str, message: str, *, status: int = 400,
                        snapshot_id: str | None = None):
    return status, {
        "hardware_fit_version": hardware_fit.VERSION,
        "endpoint": hardware_fit.ENDPOINT,
        "snapshot": snapshot_id,
        "error": {"code": code, "message": message},
    }


def _json_response(status: int, body: dict, extra_headers: dict | None = None) -> Response:
    return Response(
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


def _snapshot_response_headers(body: dict, extra_headers: dict) -> dict:
    headers = dict(extra_headers)
    name = _decide_service().SNAPSHOT_HEADER
    headers.pop(name, None)
    if body.get("snapshot") is not None:
        headers[name] = body["snapshot"]
    return headers


class _DecisionTransport:
    def __init__(self):
        self.body: dict | None = None
        self.serialised: bytes | None = None
        self.headers: dict[str, str] = {}


def _decision_response(status: int, body: dict,
                       extra_headers: dict | None = None,
                       transport: _DecisionTransport | None = None) -> Response:
    decider = _decide_service()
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
    headers = _snapshot_response_headers(body, headers)
    return Response(
        (serialised if serialised is not None else decider.serialise(body)).decode("utf-8"),
        status=status,
        headers=headers,
    )


def _cors_headers(request, env=None) -> dict[str, str]:
    origin = str(request.headers.get("origin") or request.headers.get("Origin") or "")
    if origin not in CORS_ORIGINS:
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


def _options_response(request, env, allow_methods: str, *,
                      extra_headers: dict[str, str] | None = None) -> Response:
    """Consistent CORS preflight response across Worker routes.

    Allowed origins receive 204 with the route's CORS allow-methods header.
    Disallowed or missing origins receive 403 with no CORS allow-origin header.
    """
    cors = _cors_headers(request, env)
    if not cors:
        return Response("", status=403, headers=extra_headers or {})
    headers = {**cors, "access-control-allow-methods": allow_methods, **(extra_headers or {})}
    return Response("", status=204, headers=headers)


def _site_free_visitor(request, api_key: str | None, enabled: bool, env=None) -> str | None:
    """Return the anonymous meter key for an admitted browser request.

    None when the keyed visitor id is unavailable (no VISITOR_HMAC_KEY): the
    request then takes the paid path rather than a bare-hash meter. Access
    enforcement also returns None. A site Origin is not a keyless credential.
    """
    if (api_key is not None or not enabled or visit_token.enabled(env)
            or access.enforcement(getattr(env, ACCESS_ENFORCED_VAR, None))):
        return None
    origin = str(request.headers.get("origin") or request.headers.get("Origin") or "")
    if origin not in CORS_ORIGINS:
        return None
    return visitor.visitor_id_for(request, env)


def _html_response(status: int, page: str, service_commit: str,
                   extra_headers: dict | None = None) -> Response:
    """A page for a person's browser (the claim page). Never cached: it holds a key."""
    return Response(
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


def _response_encoding(accepted: str) -> str | None:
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


def _compress_response(request, response):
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
    coding = _response_encoding(str(request.headers.get("accept-encoding") or ""))
    if coding is None:
        return response
    headers["content-encoding"] = coding
    headers.pop("content-length", None)
    vary = [value.strip() for value in headers.get("vary", "").split(",") if value.strip()]
    if not any(value.lower() in ("accept-encoding", "*") for value in vary):
        vary.append("Accept-Encoding")
    headers["vary"] = ", ".join(vary)
    return Response(response.body, status=response.status, headers=headers)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        global _isolate_served
        cold = not _isolate_served
        _isolate_served = True
        started_ms = telemetry.monotonic_ms()
        cf_ray = telemetry.cf_ray_from(request)
        route = urlparse(str(request.url)).path.rstrip("/") or "/"
        method = str(request.method).upper()
        with telemetry.request_context(cf_ray=cf_ray, route=route, method=method):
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
            response = Response(body, status=response.status, headers=headers)
            return _compress_response(request, response)

    async def _fetch(self, request):
        service_commit = str(getattr(self.env, "BUILD_COMMIT", "") or "unknown")
        origin = str(getattr(self.env, "EXPORT_ORIGIN", "") or "https://modelspec.dev")
        path = urlparse(str(request.url)).path.rstrip("/") or "/"
        method = str(request.method).upper()

        if path == "/v1/auth-check":
            if method == "OPTIONS":
                return _options_response(request, self.env, "GET, OPTIONS")
            if method != "GET":
                return self._method_not_allowed(service_commit, path, "GET", method)

            async def authenticated(*args):
                return 200, {"authenticated": True}

            async def skip_auth_limits(record, tier):
                return True

            outcome = await access.gate(
                api_key=access_keys.extract(lambda name: request.headers.get(name)),
                enforced=True, require_key=True, require_live_data=True,
                kv=_access_store(self.env), authority=_key_authority(self.env),
                load_policy=lambda: access_config.load_policy(self.env),
                anonymous=authenticated, live=authenticated,
                sandbox=lambda: access.refusal(
                    access.SANDBOX_NOT_AVAILABLE,
                    "Use a key authorized for live catalogue data.", envelope={}),
                skip_limits=skip_auth_limits,
            )
            return _json_response(outcome.status, outcome.body, outcome.headers)

        if path == "/v1/decision-link" and decision_link.enabled(self.env):
            return await self._decision_link(request, method, origin, service_commit)

        decider = None
        decision_transport = _DecisionTransport()
        if path in ("/v1/decide", "/v1/compare", "/v1/compare-models"):
            decider = _decide_service()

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

        # With its gate off, the route does not exist: the generic 404 below answers it.
        if path == "/v1/visit-token" and visit_token.enabled(self.env):
            if method == "OPTIONS":
                return _options_response(request, self.env, "POST, OPTIONS")
            cors = _cors_headers(request, self.env)
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
            status, body = await visit_token.exchange(request, self.env, CORS_ORIGINS, _verify_turnstile)
            return _json_response(status, body, cors)

        if path == "/v1/vocabulary":
            if (globals().get("bundled_data") is not None
                    or _sandbox_key_presented(request, self.env)):
                cache_control = "no-store" if visit_token.enabled(self.env) else "private, max-age=3600"
                if method == "OPTIONS":
                    return _options_response(request, self.env, "GET, HEAD, OPTIONS")
                cors = _cors_headers(request, self.env)
                if method not in ("GET", "HEAD"):
                    return self._method_not_allowed(service_commit, path, "GET", method)
                api_key = access_keys.extract(lambda name: request.headers.get(name))
                admitted = False
                if visit_token.enabled(self.env):
                    if api_key is None and request.headers.get(visit_token.HEADER):
                        status, code, message, headers = await visit_token.admit(request, self.env, CORS_ORIGINS, "vocabulary")
                        admitted = status == 200
                        if not admitted and not (code == "visit_token_invalid" and not access.enforcement(getattr(self.env, ACCESS_ENFORCED_VAR, None))):
                            return _json_response(status, {"error": {"code": code, "message": message}}, {**cors, **headers})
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
                        if tier.unlimited or _exempt(tier):
                            return False
                        if tier.paid:
                            return True
                        if access_config.load_policy(self.env).credits.reads is None:
                            return False
                        holder = x402.holder_from_key(api_key)
                        if not holder:
                            return False
                        return await credits.ledger_from_env(self.env).has_read_funding(holder)

                    outcome = await access.gate(
                        api_key=api_key,
                        enforced=access.enforcement(getattr(self.env, ACCESS_ENFORCED_VAR, None)),
                        kv=_access_store(self.env), load_policy=lambda: access_config.load_policy(self.env),
                        authority=_key_authority(self.env),
                        anonymous=allowed, live=allowed,
                        sandbox=sandbox_vocabulary,
                        skip_limits=skip_catalog_limits,
                    )
                    if not outcome.served:
                        return _json_response(outcome.status, outcome.body, {**cors, **outcome.headers})
                    cors.update(outcome.headers)
                    if sandboxed:
                        return self._sandbox_vocabulary(request, method, cors)
                if api_key is None and not visit_token.enabled(self.env) and human_gate.enabled(self.env):
                    try:
                        stub = human_gate.stub_for(request, self.env)
                        if stub is None:
                            raise RuntimeError("visitor identity unavailable")
                        meter = human_gate.as_dict(await stub.take_vocabulary())
                    except Exception as exc:
                        human_gate.log_unavailable("vocabulary", exc)
                        return _json_response(503, {"error": {"code": "human_gate_unavailable", "message": human_gate.UNAVAILABLE}}, cors)
                    if meter["reason"]:
                        return _json_response(429, {"error": {"code": human_gate.LIMIT_CODES[meter["reason"]], "message": "Vocabulary lookup limit reached."}},
                                              {**cors, "retry-after": str(meter["retry_after"])})
                if _bundled_decision_snapshot is not None or _bundled_decision_holder is not None:
                    try:
                        snapshot = await _decision_holder(origin).current(
                            str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None)
                    except (decide_service.SnapshotMissingError, decide_service.SnapshotValidityError) as exc:
                        return _json_response(503, {"error": {"code": "no_snapshot", "message": str(exc)}}, cors)
                    except decide_service.SnapshotRefusalError as exc:
                        return _json_response(503, {"error": {"code": "snapshot_refused", "message": str(exc)}}, cors)
                    if snapshot.valid_from is not None or snapshot.valid_until is not None:
                        cache_control = "no-store"
                    if (_bundled_vocabulary is not None
                            and _bundled_vocabulary.get("snapshot") != snapshot.snapshot_id):
                        return _json_response(service.HTTP_BAD_GATEWAY, {"error": {
                            "code": "export_unavailable", "message": "bundled vocabulary snapshot does not match",
                        }}, cors)
                    del snapshot
                text = _bundled_vocabulary_text
                vocabulary = _bundled_vocabulary
                if text is None:
                    return _json_response(service.HTTP_BAD_GATEWAY, {"error": {
                        "code": "export_unavailable", "message": "bundled vocabulary is missing",
                    }}, cors)
                try:
                    text = _vocabulary_lookup(vocabulary, text, request)
                except ValueError as exc:
                    return _json_response(400, {"error": {"code": "invalid_request", "message": str(exc)}}, cors)
                del vocabulary
                if not admitted:
                    refusal = await self._meter_catalog_read(api_key, outcome, cors)
                    if refusal is not None:
                        return refusal
                return Response("" if method == "HEAD" else text, status=200,
                                headers={**cors, "content-type": "application/json; charset=utf-8",
                                         "cache-control": cache_control, "vary": "Origin"})
        if path == "/v1/feedback":
            return await self._feedback(request, method, service_commit)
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
            # MODEL-627: operator scripts write the authoritative key state.
            # Unlisted; with the operator secret unset it is the plain 404 below.
            if method == "OPTIONS":
                return Response("", status=403, headers={})
            outcome = await access_operator.handle(
                method=method, authorization=request.headers.get("authorization"),
                request=request, secret=operator_secret,
                kv=_access_store(self.env), authority=_key_authority(self.env),
                load_policy=lambda: access_config.load_policy(self.env))
            return _json_response(outcome.status, {
                "schema_version": service.SCHEMA_VERSION,
                "service_commit": service_commit, **outcome.body})
        if path not in POST_ENDPOINTS:
            # Including the bare root: the route covers the whole host, so an
            # unknown path is answered here rather than left to Cloudflare's
            # 522, which reads like an outage. No export fetch — a crawler
            # asking for /favicon.ico must not cost a subrequest.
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
                return _json_response(*_hardware_fit_error(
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
                return _decision_response(
                    service.HTTP_PAYLOAD_TOO_LARGE, response, _cors_headers(request, self.env)
                )
            return _json_response(service.HTTP_PAYLOAD_TOO_LARGE, response)

        try:
            payload = body_json.loads(raw) if raw.strip() else None
        except ValueError as exc:
            if path == "/v1/hardware-fit":
                status, body = _hardware_fit_error(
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
                return _decision_response(status, body, _cors_headers(request, self.env))
            else:
                status, body = service.error_response(
                    service.RequestError(
                        "invalid_request", f"the body is not valid JSON: {exc}"),
                    None, service_commit, origin)
            return _json_response(status, body)

        # MODEL-69. Everything above is transport and costs no data; from here
        # on the access gate decides. It runs before either export is fetched,
        # so the sandbox never reaches data and a refused key costs nothing.
        api_key = access_keys.extract(lambda name: request.headers.get(name))
        require_key = path in ("/v1/compare-models", "/v1/hardware-fit") or (
            path == "/v1/decide" and isinstance(payload, dict)
            and payload.get("router_config") is not None
        )
        #: Set when a `test_` key is answered from the sandbox decision snapshot.
        decision_sandboxed: list[bool] = []
        if path == "/v1/policy-check":
            envelope = policy_service._envelope({}, service_commit, origin)

            async def _anonymous():
                return await self._policy_answer(payload, service_commit, origin,
                                                 _entitlement(None))

            async def _live(record, tier):
                return await self._policy_answer(payload, service_commit, origin,
                                                 _entitlement(tier, funded=True))

            async def _live_unfunded(record, tier):
                return await self._policy_answer(payload, service_commit, origin,
                                                 _entitlement(tier, funded=False))

            def sandbox():
                # MODEL-675: the real check over a synthetic catalogue and store.
                return access_sandbox.policy_response(
                    payload, service_commit=service_commit, origin=origin)
        elif path == "/v1/hardware-fit":
            envelope = {
                "hardware_fit_version": hardware_fit.VERSION,
                "endpoint": hardware_fit.ENDPOINT,
                "snapshot": getattr(_decision_holder(origin).snapshot, "snapshot_id", None),
                "service_commit": service_commit,
                "export_origin": origin,
            }
            sent = request.headers.get(decide_service.SNAPSHOT_HEADER)
            expected = None if _absent(sent) else str(sent).strip()

            async def _anonymous():
                return await self._hardware_fit(payload, origin, expected)

            async def _live(record, tier):
                return await self._hardware_fit(payload, origin, expected)

            async def _live_unfunded(record, tier):
                if human_gate.enabled(self.env):
                    return _hardware_fit_error(
                        "payment_required", "Machine hardware checks require remaining paid credits. "
                        "Use a funded API key or the paid MCP service.", status=402,
                        snapshot_id=envelope["snapshot"])
                return await self._hardware_fit(payload, origin, expected)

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
                "snapshot": getattr(_decision_holder(origin).snapshot, "snapshot_id", None),
                "service_commit": service_commit,
                "export_origin": origin,
            }

            sent = request.headers.get(decider.SNAPSHOT_HEADER)
            expected = None if _absent(sent) else str(sent).strip()

            async def _answer():
                if path == "/v1/compare":
                    return await self._compare(payload, origin, expected)
                if path == "/v1/compare-models":
                    return await self._decide(payload, origin, expected, compare_models=True)
                return await self._decide(payload, origin, expected, decision_transport)

            async def _anonymous():
                return await _answer()

            async def _live(record, tier):
                return await _answer()

            async def _live_unfunded(record, tier):
                if path in ("/v1/decide", "/v1/compare-models") and human_gate.enabled(self.env):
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
                return decider.decide(payload, snapshot, expected_snapshot=expected)
        else:
            envelope = service._envelope({}, service_commit, origin)

            async def _anonymous():
                return await self._rank(payload, service_commit, origin)

            async def _live(record, tier):
                return await self._rank(payload, service_commit, origin)

            async def _live_unfunded(record, tier):
                return await self._rank(payload, service_commit, origin)

            def sandbox():
                try:
                    parsed = service.parse_request(payload,
                                                   _known_hardware_for_sandbox(payload))
                except service.RequestError as exc:
                    return service.error_response(exc, None, service_commit, origin)
                return access_sandbox.rank_response(parsed, envelope=envelope)

        if path == "/v1/decide" and not require_key and api_key is None and visit_token.enabled(self.env) and request.headers.get(visit_token.HEADER):
            status, code, message, gate_headers = await visit_token.admit(
                request, self.env, CORS_ORIGINS, "decide", payload)
            if status == 200:
                status, body = await _anonymous()
                return _decision_response(status, body, {
                    **gate_headers, **_decision_holder(origin).headers(), **_cors_headers(request, self.env),
                }, decision_transport)
            if not (code == "visit_token_invalid" and not access.enforcement(getattr(self.env, ACCESS_ENFORCED_VAR, None))):
                return _json_response(status, {**envelope, "error": {"code": code, "message": message}},
                                      {**gate_headers, **_cors_headers(request, self.env)})

        if path == "/v1/decide" and not require_key and api_key is None and human_gate.enabled(self.env) and not visit_token.enabled(self.env):
            site_origin = str(request.headers.get("origin") or "") in CORS_ORIGINS
            # Other callers can still pay per call through x402 when it is on.
            if site_origin or not x402.load_config(self.env).enabled:
                status, code, message, gate_headers = await human_gate.admit(
                    request, self.env, CORS_ORIGINS, _verify_turnstile, payload)
                if status == 200:
                    status, body = await _anonymous()
                else:
                    return _json_response(status, {
                        "contract_version": decider.contract.CONTRACT_VERSION,
                        "endpoint": "decide",
                        "snapshot": None,
                        "error": {"code": code, "message": message},
                    }, {**gate_headers, **_cors_headers(request, self.env)})
                return _decision_response(status, body, {
                    **gate_headers, **_decision_holder(origin).headers(),
                    **_cors_headers(request, self.env),
                }, decision_transport)

        # MODEL-75. One wrap around the live/anonymous producers: x402 verify
        # and settle run before either of them writes an answer. The sandbox
        # is not wrapped. X402_ENABLED default off is a no-op.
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
                               payload,
                               x402_trace, keyed=True,
                               produce_unfunded=_live_unfunded)

        outcome = await access.gate(
            api_key=access_keys.extract(lambda name: request.headers.get(name)),
            enforced=access.enforcement(getattr(self.env, ACCESS_ENFORCED_VAR, None)),
            require_key=require_key,
            kv=_access_store(self.env), authority=_key_authority(self.env),
            load_policy=lambda: access_config.load_policy(self.env),
            anonymous=anonymous, live=live, sandbox=sandbox, envelope=envelope,
            limits_for=self._limits_for(api_key),
            anonymous_id=free_visitor,
        )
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
            holder_headers = {} if decision_sandboxed else _decision_holder(origin).headers()
            return _decision_response(
                outcome.status, outcome.body,
                {**headers, **holder_headers, **_cors_headers(request, self.env)},
                decision_transport,
            )
        if path == "/v1/hardware-fit":
            if (outcome.status == 503
                    and outcome.body.get("error", {}).get("code") == "no_snapshot"):
                headers["retry-after"] = str(decide_service.RETRY_AFTER_SECONDS)
            headers.update(_decision_holder(origin).headers())
            headers.update(_cors_headers(request, self.env))
            return _json_response(
                outcome.status, outcome.body,
                _snapshot_response_headers(outcome.body, headers),
            )
        return _json_response(outcome.status, outcome.body, headers)

    async def _meter_catalog_read(self, api_key, outcome, cors):
        """Admit and charge a successful keyed vocabulary read from ledger funding.

        Visit tokens never reach here. HEAD is the same read as GET and has no
        body. A credit-exempt tier draws nothing. Unfunded free keys have
        already used the tier's limits at admission. Funded keys use the ledger
        regardless of stored tier; exhausted reads retain the free fallback.
        A refused or invalid read is not charged: the caller validates the
        query before this runs.
        """
        tier_name = getattr(outcome, "tier", None)
        if not tier_name:
            return None
        try:
            policy = access_config.load_policy(self.env)
            tier = policy.tier(tier_name)
        except access_config.PolicyError:
            return None
        reads = policy.credits.reads
        if reads is None or tier.unlimited or _exempt(tier):
            return None
        if outcome.meter is not None and outcome.meter.windows:
            return None
        holder = x402.holder_from_key(api_key)
        if not holder:
            return None
        ledger = credits.ledger_from_env(self.env)
        try:
            bal = await ledger.balance(holder)
            cap, spec = access_config.overage_for(
                policy, bal.plan, bal.stripe_customer_id)
            taken = await ledger.take_read(
                holder, reads.reads_per_credit, reads.daily_cap, reads.burst_limit,
                overage_cap=cap)
        except credits.StoreNotConfigured:
            return _json_response(503, {"error": {
                "code": "credits_store_not_configured",
                "message": "the credit ledger is not bound",
            }}, cors)
        if not taken.ok:
            if taken.reason == "exhausted":
                return await self._serve_catalog_as_free(outcome, cors, policy)
            return _catalog_rate_limited(taken, policy, outcome, cors)
        try:
            kept = await ledger.keep_read(holder, int(taken.token))
        except Exception:
            try:
                await ledger.release_read(holder, int(taken.token))
            except Exception as inner_exc:
                telemetry.log_dead_letter(
                    event="catalog_read_release_failed",
                    where="entry._meter_catalog_read.release_read",
                    exc=inner_exc,
                    error_code="catalog_read_release_failed",
                    detail="could not release catalog read",
                )
            raise
        if not kept:
            # A previous UTC day's undo ticket is dropped without a refund, so
            # the overage is already settled and still has to be reported.
            if taken.overage:
                try:
                    await ledger.note_unreported(holder, int(taken.overage), "read")
                except Exception as exc:
                    telemetry.log_dead_letter(
                        event="catalog_overage_record_failed",
                        where="entry._meter_catalog_read.note_unreported",
                        exc=exc,
                        error_code="overage_record_failed",
                        detail="could not record settled catalog overage",
                    )
            return None
        if taken.overage:
            event_id = ""
            try:
                event_id = await ledger.meter_identifier(
                    holder, "read", int(taken.token))
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="catalog_overage_name_failed",
                    where="entry._meter_catalog_read.meter_identifier",
                    exc=exc,
                    error_code="overage_name_failed",
                    detail="could not name catalog overage",
                )
            if event_id:
                await _post_overage(
                    self.env, spec, bal.stripe_customer_id, taken.overage,
                    event_id, holder=holder)
            else:
                try:
                    await ledger.note_unreported(
                        holder, int(taken.overage), "read",
                        bal.stripe_customer_id,
                        getattr(spec, "meter_event", "") or "")
                except Exception as exc:
                    telemetry.log_dead_letter(
                        event="catalog_overage_record_failed",
                        where="entry._meter_catalog_read.note_unreported_fallback",
                        exc=exc,
                        error_code="overage_record_failed",
                        detail="could not record settled catalog overage",
                    )
        return None

    async def _serve_catalog_as_free(self, outcome, cors, policy):
        """Nothing left to bill. Serve the catalog under the free tier's limits."""
        try:
            free = policy.tier("free")
        except access_config.PolicyError:
            return None
        now = datetime.now(UTC)
        meter = await access_limits.consume(
            _access_store(self.env), getattr(outcome, "key_id", None) or "", free, now)
        if meter.allowed:
            return None
        record = access_keys.KeyRecord(
            key_id=getattr(outcome, "key_id", None) or "",
            tier=getattr(outcome, "tier", None) or "",
            owner="", created_at="")
        status, body = access.rate_limited_body(meter, record, policy, now, {})
        return _json_response(
            status, body, {**cors, **access._rate_limit_headers(meter, now)})

    def _credit_params(self, path: str, payload=None) -> tuple[int, int, str]:
        try:
            policy = access_config.load_policy(self.env)
            clean_path = path.rstrip("/")
            if clean_path.endswith("policy-check"):
                resource = "policy-check"
            elif clean_path.endswith("decide"):
                explain = (
                    payload.get("explain", "summary")
                    if isinstance(payload, dict) else "summary"
                )
                resource = f"decide.{explain}"
            elif clean_path.endswith(("compare", "compare-models", "hardware-fit")):
                resource = "decide.full"
            else:
                resource = "rank"
            return (policy.credits.weight(resource), policy.credits.pack_expiry_days,
                    policy.url("get_a_key") or "https://modelspec.dev/pricing")
        except access_config.PolicyError:
            return 1, 365, "https://modelspec.dev/pricing"

    def _limits_for(self, api_key):
        """Funded keys drop the daily window; unfunded billed keys use free limits."""

        async def limits_for(record, tier):
            if tier.unlimited or _exempt(tier):
                return tier
            holder = x402.holder_from_key(api_key)
            if not holder:
                return tier
            try:
                bal = await credits.ledger_from_env(self.env).balance(holder)
            except credits.StoreNotConfigured:
                return tier
            try:
                policy = access_config.load_policy(self.env)
            except access_config.PolicyError:
                return tier
            cap, _spec = access_config.overage_for(
                policy, bal.plan, bal.stripe_customer_id)
            if bal.available > 0 or cap > bal.overage_used:
                return replace(tier, daily_limit=None,
                               burst_limit=policy.credits.burst_limit)
            try:
                return policy.tier("free")
            except access_config.PolicyError:
                return tier

        return limits_for

    async def _signals(self, request, path: str, method: str, service_commit: str):
        """Release-signal intake and the repository-only pending queue."""
        flag = signals_service.enabled(getattr(self.env, SIGNALS_ENABLED_VAR, None))
        if not flag:
            outcome = signals_service._error(
                404, "not_found", "release-signal intake is disabled"
            )
        elif (
            path in ("/v1/signals", "/v1/signals/discovered", "/v1/signals/pending", "/v1/signals/ack")
            and method == "OPTIONS"
        ):
            # Machine-only release-signal routes never expose CORS.
            return Response("", status=403, headers={})
        elif path == "/v1/signals":
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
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
                    secret=str(getattr(self.env, SIGNALS_HMAC_SECRET_VAR, "") or "").encode(),
                    enabled=True,
                    kv=_access_store(self.env),
                )
        elif path == "/v1/signals/discovered":
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
            authorization = request.headers.get("authorization")
            read_key = str(getattr(self.env, SIGNALS_READ_KEY_VAR, "") or "") or None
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
                    kv=_access_store(self.env),
                )
        elif path == "/v1/signals/pending":
            if method != "GET":
                return self._method_not_allowed(service_commit, path, "GET", method)
            outcome = await signals_service.pending(
                authorization=request.headers.get("authorization"),
                read_key=str(getattr(self.env, SIGNALS_READ_KEY_VAR, "") or "") or None,
                kv=_access_store(self.env),
                today=datetime.now(UTC).date(),
            )
        elif path == "/v1/signals/ack":
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
            authorization = request.headers.get("authorization")
            read_key = str(getattr(self.env, SIGNALS_READ_KEY_VAR, "") or "") or None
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
                        kv=_access_store(self.env),
                        payload=payload,
                        today=datetime.now(UTC).date(),
                    )
        else:
            outcome = signals_service._error(404, "not_found", f"no endpoint at {path}")
        outcome.body["service_commit"] = service_commit
        return _json_response(outcome.status, outcome.body)

    async def _human_status(self, request, method):
        if method == "OPTIONS":
            return _options_response(request, self.env, "GET, OPTIONS")
        cors = _cors_headers(request, self.env)
        if not cors:
            return _json_response(403, {"enabled": human_gate.enabled(self.env)})
        if method != "GET":
            return _json_response(405, {"error": "method_not_allowed"}, cors)
        if visit_token.enabled(self.env):
            try:
                day, burst = visit_token.limits(self.env, "decide")
                return _json_response(200, {"enabled": True, "mode": "visit", "day_limit": day, "burst_limit": burst}, cors)
            except Exception as exc:
                human_gate.log_unavailable("visit_status", exc)
                return _json_response(503, {"enabled": True, "message": "Human verification is temporarily unavailable."}, cors)
        if not human_gate.enabled(self.env):
            return _json_response(200, {"enabled": False}, cors)
        try:
            stub = human_gate.stub_for(request, self.env)
            if stub is None:
                raise RuntimeError(human_gate.unconfigured_reason(request, self.env))
            remaining = int(await stub.remaining())
            return _json_response(200, {"enabled": True, "remaining": remaining}, cors)
        except Exception as exc:
            human_gate.log_unavailable("status", exc)
            return _json_response(503, {"enabled": True, "message": human_gate.UNAVAILABLE}, cors)

    async def _feedback(self, request, method: str, service_commit: str):
        """`POST` and `DELETE /v1/feedback` (MODEL-221). No key is read."""
        extra = str(getattr(self.env, FEEDBACK_DEV_ORIGINS_VAR, "") or "")
        # Local development only: a value naming any other host is ignored,
        # so a stray production setting cannot open the endpoint to a site.
        allowed = CORS_ORIGINS | frozenset(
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
            return Response("", status=204 if cors else 403, headers=cors)
        if method not in ("POST", "DELETE"):
            return self._method_not_allowed(service_commit, "/v1/feedback", "POST or DELETE",
                                            method)
        binding = getattr(self.env, FEEDBACK_BINDING, None)
        store = feedback_service.Store(
            enabled=feedback_service.enabled(getattr(self.env, FEEDBACK_ENABLED_VAR, None)),
            kv=None if binding is None else access_kv.CloudflareKV(binding),
            pepper=str(getattr(self.env, FEEDBACK_PEPPER_VAR, "") or "").encode("utf-8"),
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
        return _json_response(outcome.status, outcome.body, {**outcome.headers, **cors})

    def _x402_wrap(self, produce, request, path, api_key, envelope, payload, trace, *,
                   keyed: bool, produce_unfunded=None):
        """MODEL-75/93 hook. `keyed` uses the presented API key as the credit holder."""
        units, expiry_days, buy = self._credit_params(path, payload)

        async def wrapped(*args, **kwargs):
            if keyed and _exempt(args[1]):
                trace.note("exempt")
                return await produce(*args, **kwargs)
            cfg = x402.load_config(self.env)
            holder = x402.holder_from_key(api_key) if keyed else None
            ledger = credits.ledger_from_env(self.env)
            cap = 0
            spec = None
            customer = ""
            if holder:
                try:
                    policy = access_config.load_policy(self.env)
                    bal = await ledger.balance(holder)
                except access_config.PolicyError:
                    policy = None
                    bal = None
                if policy is not None and bal is not None:
                    cap, spec = access_config.overage_for(
                        policy, bal.plan, bal.stripe_customer_id)
                    customer = bal.stripe_customer_id

            async def on_overage(spent: int, identifier: str) -> None:
                await _post_overage(
                    self.env, spec, customer, spent, identifier,
                    holder=holder or "")

            unfunded = None
            if produce_unfunded is not None:
                unfunded = lambda: produce_unfunded(*args, **kwargs)
            return await x402.charge(
                config=cfg,
                ledger=ledger,
                facilitator=x402.facilitator_from_env(self.env, cfg),
                get_header=lambda name: request.headers.get(name),
                holder=holder,
                resource_url=x402.resource_url(str(request.url), path, envelope.get(
                    "export_origin") or "https://api.modelspec.dev"),
                envelope=envelope,
                produce=lambda: produce(*args, **kwargs),
                produce_unfunded=unfunded,
                units=units,
                pack_expiry_days=expiry_days,
                buy_url=buy,
                trace=trace,
                overage_cap=cap,
                on_overage=on_overage,
                env=self.env,
                alert_ctx=getattr(self, "ctx", None),
            )

        return wrapped

    async def _credits(self, request, service_commit: str, origin: str):
        """`GET /v1/credits` — the holder's prepaid balance."""
        envelope = service._envelope({}, service_commit, origin)
        envelope["endpoint"] = "credits"
        del envelope["deprecation"]  # rank's notice, not the balance's
        api_key = access_keys.extract(lambda name: request.headers.get(name))
        if api_key is None:
            return _json_response(*x402._error(
                envelope, 401, x402.MISSING_HOLDER,
                "A credit balance requires an active live API key."))
        try:
            policy = access_config.load_policy(self.env)
            if (access_keys.is_sandbox(api_key, policy)
                    or not api_key.startswith(policy.live_prefix)):
                return _json_response(*x402._error(
                    envelope, 401, x402.MISSING_HOLDER,
                    "A credit balance requires an active live API key."))
            record = await access_keys.resolve(
                _access_store(self.env), api_key, authority=_key_authority(self.env))
        except Exception as exc:
            telemetry.log_error(
                event="credits_auth_failed",
                where="entry._credits.resolve",
                exc=exc,
                error_code=x402.CREDITS_STORE_NOT_CONFIGURED,
            )
            return _json_response(*x402._error(
                envelope, 503, x402.CREDITS_STORE_NOT_CONFIGURED,
                "The credit account could not be authenticated."))
        if record is None or not record.active:
            return _json_response(*x402._error(
                envelope, 401 if record is None else 403, x402.MISSING_HOLDER,
                "A credit balance requires an active live API key."))
        status, body = await x402.balance_query(
            config=x402.load_config(self.env),
            ledger=credits.ledger_from_env(self.env),
            api_key=api_key,
            envelope=envelope,
        )
        return _json_response(status, body)

    async def _billing(self, request, path: str, method: str, service_commit: str):
        """MODEL-73: Checkout, webhook, claim, rotate. Routing only.

        `BILLING_ENABLED` gates Checkout alone (no new purchase can start).
        The webhook, claim and rotate serve purchases already paid for, so
        they answer with the flag off too (2026-09-24, holding mode).
        """
        if path not in ("/v1/billing/stripe-webhook", "/v1/billing/checkout",
                        "/v1/billing/claim", "/v1/billing/rotate"):
            return _json_response(service.HTTP_NOT_FOUND, {
                "schema_version": service.SCHEMA_VERSION,
                "service_commit": service_commit,
                "error": {"code": "not_found", "message": f"no endpoint at {path}",
                          "accepted": _accepted_endpoints(self.env)},
                "result": [],
            })

        flag = billing.enabled(getattr(self.env, BILLING_ENABLED_VAR, None))
        kv = _access_store(self.env)
        origin = (f"{urlparse(str(request.url)).scheme}://"
                  f"{urlparse(str(request.url)).netloc}")
        now = datetime.now(UTC)
        header = request.headers.get
        try:
            policy = access_config.load_policy(self.env)
        except access_config.PolicyError:
            policy = None

        if path == "/v1/billing/stripe-webhook":
            if method == "OPTIONS":
                return _options_response(request, self.env, "POST, OPTIONS")
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
            if policy is None:
                return _json_response(*_billing_unconfigured(service_commit))
            # The signature is checked on exactly this text, unaltered.
            raw = await body_json.read_text(request)
            if raw is None:
                return _billing_unreadable(service_commit, "billing.stripe-webhook")
            outcome = await billing.webhook(
                payload=raw,
                signature=header("stripe-signature") or header("Stripe-Signature"),
                secret=str(getattr(self.env, STRIPE_WEBHOOK_SECRET_VAR, "") or "") or None,
                kv=kv, policy=policy, now=now,
                service_commit=service_commit,
                stripe_secret=str(getattr(self.env, STRIPE_SECRET_KEY_VAR, "") or "") or None,
                http=_stripe_http,
                ledger=credits.ledger_from_env(self.env),
                env=self.env,
                alert_ctx=getattr(self, "ctx", None))
            return _json_response(outcome.status, outcome.body, outcome.headers)

        if path == "/v1/billing/claim":
            if method == "OPTIONS":
                return _options_response(request, self.env, "GET, POST, OPTIONS")
            if method not in ("GET", "POST"):
                return self._method_not_allowed(service_commit, path, "GET or POST", method)
            if policy is None:
                return _json_response(*_billing_unconfigured(service_commit))
            raw = await body_json.read_text(request) if method == "POST" else ""
            if raw is None:
                return _billing_unreadable(service_commit, "billing.claim")
            payload = None
            if raw.strip():
                try:
                    payload = body_json.loads(raw)
                except ValueError as exc:
                    bad = billing._refusal(
                        billing.INVALID_REQUEST, f"the body is not valid JSON: {exc}",
                        service_commit=service_commit, endpoint="billing.claim")
                    return _json_response(bad.status, bad.body, bad.headers)
            session_id = billing.session_id_from_request(
                query=billing.query_string(str(request.url)), payload=payload)
            outcome = await billing.claim(
                session_id=session_id, kv=kv, policy=policy, now=now,
                service_commit=service_commit,
                ledger=credits.ledger_from_env(self.env))
            if billing_page.prefers_html(header("accept")):
                # MODEL-105: Stripe's success redirect lands a person here.
                return _html_response(
                    outcome.status, billing_page.claim_page(outcome.status, outcome.body),
                    service_commit, outcome.headers)
            return _json_response(outcome.status, outcome.body, outcome.headers)

        if path == "/v1/billing/rotate":
            if method == "OPTIONS":
                return _options_response(request, self.env, "POST, OPTIONS")
            if method != "POST":
                return self._method_not_allowed(service_commit, path, "POST", method)
            if policy is None:
                return _json_response(*_billing_unconfigured(service_commit))
            outcome = await billing.rotate(
                api_key=access_keys.extract(lambda name: header(name)),
                kv=kv, policy=policy, now=now,
                service_commit=service_commit,
                ledger=credits.ledger_from_env(self.env),
                idempotency_key=header("Idempotency-Key") or header("idempotency-key"))
            return _json_response(outcome.status, outcome.body, outcome.headers)

        if method == "OPTIONS":
            return _options_response(request, self.env, "POST, OPTIONS")
        if method != "POST":
            return self._method_not_allowed(service_commit, path, "POST", method)
        if policy is None:
            return _json_response(*_billing_unconfigured(service_commit))
        raw = await body_json.read_text(request)
        if raw is None:
            return _billing_unreadable(service_commit, "billing.checkout")
        stripe_secret = str(getattr(self.env, STRIPE_SECRET_KEY_VAR, "") or "") or None
        if billing.is_form_post(header("content-type"), raw):
            # MODEL-105: the /pricing buy button. 303 to Stripe; anonymous.
            outcome = await billing.checkout_form(
                raw=raw, flag=flag, secret=stripe_secret, origin=origin, kv=kv,
                policy=policy, service_commit=service_commit, http=_stripe_http)
            return _json_response(outcome.status, outcome.body, outcome.headers)
        payload = None
        if raw.strip():
            try:
                payload = body_json.loads(raw)
            except ValueError as exc:
                bad = billing._refusal(
                    billing.INVALID_REQUEST, f"the body is not valid JSON: {exc}",
                    service_commit=service_commit, endpoint="billing.checkout")
                return _json_response(bad.status, bad.body, bad.headers)
        outcome = await billing.checkout(
            payload=payload, flag=flag,
            secret=str(getattr(self.env, STRIPE_SECRET_KEY_VAR, "") or "") or None,
            origin=origin, kv=kv, policy=policy, service_commit=service_commit,
            http=_stripe_http,
            api_key=access_keys.extract(lambda name: header(name)),
            authority=_key_authority(self.env))
        return _json_response(outcome.status, outcome.body, outcome.headers)

    async def _rank(self, payload, service_commit: str, origin: str):
        """`POST /v1/rank` from the published export. `(status, body)`."""
        try:
            candidates, hardware = await _load_export(origin)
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

        try:
            return service.rank(payload, candidates, hardware, service_commit, origin,
                                prepared_candidates=_cache["prepared"]
                                if _cache["candidates"] is candidates else None)
        except service.RequestError as exc:
            return service.error_response(exc, candidates, service_commit, origin)

    async def _hardware_fit(self, payload, origin: str, expected: str | None = None):
        """Check concrete hardware against the same verified snapshot as decide."""
        key = str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None
        if key is None:
            return _hardware_fit_error(
                "no_snapshot", "the snapshot verification key is not configured", status=503)
        holder = _decision_holder(origin)
        try:
            snapshot = await holder.current(key)
            if expected and expected != snapshot.snapshot_id:
                snapshot = await holder.current(key, force=True)
        except (decide_service.SnapshotMissingError, decide_service.SnapshotValidityError):
            return _hardware_fit_error(
                "no_snapshot", "the published decision snapshot does not exist", status=503)
        except decide_service.SnapshotRefusalError as exc:
            return _hardware_fit_error("snapshot_refused", str(exc), status=503)
        except Exception as exc:  # noqa: BLE001 - report the failed snapshot fetch
            return _hardware_fit_error(
                "snapshot_unavailable", f"could not read the published decision snapshot: {exc}",
                status=502)
        return hardware_fit.check(payload, snapshot, expected_snapshot=expected)

    def _sandbox_vocabulary(self, request, method: str, headers: dict) -> Response:
        """``GET /v1/vocabulary`` for a ``test_`` key (MODEL-675).

        The vocabulary of the sandbox decision snapshot, narrowed and refused by
        the same lookup rules as the live one. No snapshot holder, meter, KV or
        ledger is touched, and nothing is cached: a client cache must never
        hand a later live-key request the synthetic vocabulary.
        """
        try:
            vocabulary, text = access_sandbox.vocabulary()
        except access_sandbox.SandboxDataMissing as exc:
            return _json_response(service.HTTP_BAD_GATEWAY, {"error": {
                "code": "export_unavailable", "message": str(exc)}}, headers)
        try:
            text = _vocabulary_lookup(vocabulary, text, request)
        except ValueError as exc:
            return _json_response(400, {"error": {"code": "invalid_request", "message": str(exc)}}, headers)
        return Response("" if method == "HEAD" else text, status=200,
                        headers={**headers, "content-type": "application/json; charset=utf-8",
                                 "cache-control": "no-store", "vary": "Origin"})

    async def _decide(self, payload, origin: str, expected: str | None = None,
                      transport: _DecisionTransport | None = None, *, compare_models: bool = False):
        """``POST /v1/decide`` against the isolate's verified snapshot.

        ``expected`` is the snapshot the caller's vocabulary names. When this
        isolate holds another, it revalidates at once: the site may have just
        deployed it. Still different, the caller gets ``snapshot_changed``.
        """
        decider = _decide_service()
        endpoint = "compare-models" if compare_models else "decide"
        key = str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None
        if key is None:
            return decider.no_snapshot(
                "no signed decision snapshot is published because the verification key "
                "is not configured", endpoint=endpoint
            )
        holder = _decision_holder(origin)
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
        answer = decider.compare_models if compare_models else decider.decide
        status, body = answer(payload, snapshot, expected_snapshot=expected)
        if status == decider.HTTP_OK and not compare_models:
            decision_link.attach(body, payload, snapshot, self.env)
        if status == decider.HTTP_OK and transport is not None:
            transport.body = body
            transport.serialised = decider.serialise(body)
            # Workers freeze the clock during synchronous work (it moves only at
            # I/O), so the decision itself always measured 0.0 ms in production.
            # Only snapshot work, which waits on a fetch, has a real duration.
            if snapshot_timings:
                transport.headers["Server-Timing"] = f"snapshot;dur={sum(snapshot_timings):.1f}"
        return status, body

    async def _decision_link(self, request, method, origin, service_commit):
        cors = _cors_headers(request, self.env)
        headers = {**cors, "cache-control": "no-store", "referrer-policy": "no-referrer",
                   "x-robots-tag": "noindex, nofollow", "vary": "Origin"}
        if method == "OPTIONS":
            return Response("", status=204 if cors else 403, headers=headers)
        if method != "POST":
            return _json_response(405, {"error": {"message": "Use POST for this human view."}}, headers)
        key = decision_link.secret_for(self.env)
        if key is None or not visit_token.enabled(self.env):
            return _json_response(503, {"error": {"message": "Decision link viewing is unavailable."}}, headers)
        status, code, message, gate_headers = await visit_token.admit(
            request, self.env, CORS_ORIGINS, "decision-link")
        headers.update(gate_headers)
        if status != 200:
            return _json_response(status, {"error": {"code": code, "message": message}}, headers)
        try:
            raw = await body_json.read_text(request)
            if raw is None or len(raw.encode()) > decision_link.MAX_TOKEN_CHARS + 256:
                return _json_response(413, {"error": {"message": "Decision link is too large."}}, headers)
            payload = body_json.loads(raw)
            if not isinstance(payload, dict):
                raise decision_link.LinkRefusal(404, "This decision link is invalid.")
            capsule = decision_link.verify(payload.get("token"), payload.get("decision_id"), key)
            snapshot_key = str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None
            snapshot = await _decision_holder(origin).current(snapshot_key)
            body = decision_link.replay(capsule, snapshot, service_commit)
        except decision_link.LinkRefusal as exc:
            return _json_response(exc.status, {"error": {"message": str(exc)}}, headers)
        except (ValueError, TypeError):
            return _json_response(404, {"error": {"message": "This decision link is invalid."}}, headers)
        except Exception as exc:
            telemetry.log_error(
                event="decision_link_unavailable",
                where="entry._decision_link",
                exc=exc,
                error_code="decision_link_unavailable",
            )
            return _json_response(503, {"error": {"message": "The pinned decision is unavailable."}}, headers)
        return _json_response(200, body, headers)

    async def _compare(self, payload, origin: str, expected: str | None = None):
        """``POST /v1/compare`` against the current and one named snapshot."""
        decider = _decide_service()
        key = str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None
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
            current = await _decision_holder(origin).current(key)
            if expected and expected != current.snapshot_id:
                current = await _decision_holder(origin).current(key, force=True)
            del current
            fetched = await _snapshot_fetcher(
                origin + DECISION_HISTORY_TEMPLATE.format(snapshot_id=compare_to)
            )(None)
            current = await _decision_holder(origin).current(key)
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

    def _method_not_allowed(self, service_commit: str, path: str,
                            takes: str, method: str) -> Response:
        """One 405, so every endpoint refuses a verb the same way.

        `/v1/health` used to answer any method, including PUT and DELETE. It
        never mattered while the route stopped everything outside `/v1/*` at a
        522; with the whole host routed here it is the Worker's own answer.
        """
        return _json_response(service.HTTP_METHOD_NOT_ALLOWED, {
            "schema_version": service.SCHEMA_VERSION,
            "service_commit": service_commit,
            "error": {"code": "method_not_allowed",
                      "message": f"{path} takes {takes}, not {method}"},
            "result": [],
        })

    async def _policy_check(self, payload, service_commit: str, origin: str,
                            entitlement: str = policy_service.ENTITLEMENT_PUBLIC) -> Response:
        """`_policy_answer` as a response, for callers that hold an entitlement."""
        return _json_response(*await self._policy_answer(payload, service_commit, origin,
                                                         entitlement))

    async def _policy_answer(self, payload, service_commit: str, origin: str,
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
            catalogue = await _load_policy_catalogue(origin)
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
            store = await _load_determinations(self.env)

        try:
            status, body = policy_service.check(payload, catalogue, store, entitlement,
                                                service_commit, origin)
        except policy_service.RequestError as exc:
            if exc.code == "determinations_unavailable":
                # Why, in the store's own terms: unbound, empty or broken.
                # `last_error` is null unless it is broken.
                exc.detail.setdefault("store_state", _store_cache.get("state"))
                exc.detail.setdefault("store_message", _store_cache.get("message"))
                exc.detail.setdefault("last_error", _store_cache.get("error"))
            status, body = policy_service.error_response(exc, catalogue, service_commit,
                                                         origin)
        return status, body

    async def _health(self, service_commit: str, origin: str) -> Response:
        """What version is running, and can it read the catalogue.

        `service_commit` is fixed for the deployed script, so a stale answer
        cannot masquerade as a fresh one. The deploy smoke test polls this until
        it matches the sha it pushed, and fails loudly if it never does.
        """
        loaded, build, model_count, error = False, {}, 0, None
        try:
            candidates, _ = await _load_export(origin)
            loaded = True
            build = candidates.get("build") or {}
            rows = candidates.get("candidates")
            if isinstance(rows, list):
                model_count = len(rows)
            elif _cache.get("candidates") is candidates and _cache.get("prepared") is not None:
                model_count = len(_cache["prepared"])
            else:
                model_count = 0
        except Exception as exc:  # noqa: BLE001 - the diagnosis is the point
            error = f"{type(exc).__name__}: {exc}"

        policy_loaded, policy_count = False, 0
        try:
            catalogue = await _load_policy_catalogue(origin)
            policy_loaded = True
            policy_count = len(catalogue.get("models") or [])
        except Exception as exc:  # noqa: BLE001 - reported, not hidden
            error = error or f"{type(exc).__name__}: {exc}"

        determinations = await self._determinations_health()
        holder = _decision_holder(origin)
        try:
            key = str(getattr(self.env, SNAPSHOT_KEY_VAR, "") or "") or None
            await holder.current(key)
        except Exception as exc:  # noqa: BLE001 - public load diagnosis, as above
            error = error or f"{type(exc).__name__}: {exc}"

        status = service.HTTP_OK if loaded and policy_loaded else service.HTTP_BAD_GATEWAY
        return _json_response(status, {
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
            "last_error": error or _cache.get("error") or _policy_cache.get("error"),
        })

    async def _determinations_health(self) -> dict:
        """Is a bundle staged, and which one. Metadata only, never content.

        `state` is one of `unbound`, `empty`, `loaded`, `broken`. Only
        `broken` carries a `last_error`: an unbound or empty store is a normal
        condition, and reporting it as an exception would send an operator
        looking for corruption that is not there.
        """
        store = await _load_determinations(self.env)
        state = _store_cache.get("state")
        if store is None:
            return {"bound": state != STORE_UNBOUND, "state": state, "loaded": False,
                    "bundle_version": None, "generated_on": None,
                    "message": _store_cache.get("message"),
                    "last_error": _store_cache.get("error")}
        return {"bound": True, "state": STORE_LOADED, "loaded": True,
                "bundle_version": store.get("bundle_version"),
                "generated_on": store.get("generated_on"),
                "message": None, "last_error": None}
