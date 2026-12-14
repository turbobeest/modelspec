"""Backward-compatible facade over ``decision.snapshot_loader`` and ``decision.snapshot_compiler`` (MODEL-684).

Runtime callers (the Cloudflare Worker and decision engine runtime modules)
should import directly from ``decision.snapshot_loader`` so they never pull in
the offline compiler or repository-loading code. Offline build tools and
existing callers/tests continue to work seamlessly through this facade.
"""

from __future__ import annotations

import sys
import types

from decision import snapshot_compiler as _compiler
from decision import snapshot_loader as _loader
from decision.snapshot_compiler import (  # noqa: F401
    HELD_LISTED,
    NARROWABLE,
    _LIFECYCLE_FROM_STATUS,
    _PRIMARY_PROVIDER_ALIASES,
    BuildAudit,
    CompletenessError,
    Ed25519Signer,
    Gap,
    JurisdictionCoverage,
    RankedLog,
    Snapshot,
    SnapshotInputs,
    _as_dict,
    _card_identifier_candidates,
    _card_identity,
    _compile,
    _Compiler,
    _counts,
    _fact_yaml,
    _finish,
    _load_ed25519_private_key,
    _offering_id,
    _pack_records,
    _recompute_row,
    _record_fields,
    _row_key,
    audit_build,
    bound_verdict,
    build_from_repo,
    build_snapshot,
    collect_repo,
    default_registry,
    env_ed25519_signer,
    fact_measurement_stale,
    load_built_snapshot,
    load_premier,
    logger,
    narrow,
    sign_vocabulary,
    verify_vocabulary,
)
from decision.snapshot_loader import (  # noqa: F401
    ED25519_KEY_ENV,
    ED25519_SIGNATURE_ALG,
    FORMAT,
    FORMAT_VERSION,
    KEY_ENV,
    LIFECYCLES,
    NOT_OFFERED,
    PUBLIC_KEY_SET_PATH,
    SIGNATURE_ALG,
    UNBOUNDED,
    UNKNOWN,
    UNPROVISIONED_SIGNATURE_STATUS,
    VOCABULARY_SIGNATURES_FIELD,
    _FROM_ENV,
    _RECORD_TABLE_TRANSFORMS,
    _SNAPSHOT_TRANSFORMS,
    _VOCABULARY_DOMAIN,
    Bitset3,
    CapabilityDriverValue,
    CapabilityEstimateValue,
    Directness,
    EvidenceValue,
    ExplanationIndex,
    FactValue,
    Lifecycle,
    LoadedSnapshot,
    RefinementEstimateValue,
    SnapshotBuildError,
    SnapshotError,
    SnapshotIndex,
    SnapshotIntegrityError,
    _date,
    _Drivers,
    _equality_key,
    _Evidence,
    _FacetBitsets,
    _holds,
    _key,
    _key_bytes,
    _or_all,
    _ordered,
    _pack_row,
    _sign,
    _stream_canonical_envelope,
    _unpack_record,
    _vocabulary_message,
    canonical_json,
    check_identity_region,
    check_snapshot_offering_regions,
    check_stored_region,
    content_hash,
    env_key,
    load_public_keys,
    load_snapshot,
    load_snapshot_bytes,
    refinement_fallback_value,
    snapshot_id_for,
    verify_hmac_signature,
    vocabulary_digest,
)

# Re-export symbols some existing tests monkeypatch on ``decision.snapshot``.
from decision.excluded import excluded_sources  # noqa: F401
from datetime import datetime  # noqa: F401


class _SnapshotFacade(types.ModuleType):
    def __getattr__(self, name: str):
        if hasattr(_loader, name):
            return getattr(_loader, name)
        return getattr(_compiler, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name not in {"_loader", "_compiler"}:
            if hasattr(_loader, name):
                setattr(_loader, name, value)
            if hasattr(_compiler, name):
                setattr(_compiler, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name not in {"_loader", "_compiler"}:
            if hasattr(_loader, name):
                delattr(_loader, name)
            if hasattr(_compiler, name):
                delattr(_compiler, name)


sys.modules[__name__].__class__ = _SnapshotFacade
