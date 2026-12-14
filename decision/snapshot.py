"""Backward-compatible facade over ``decision.snapshot_loader`` and ``decision.snapshot_compiler`` (MODEL-684).

Runtime callers (the Cloudflare Worker and decision engine runtime modules)
should import directly from ``decision.snapshot_loader`` so they never pull in
the offline compiler or repository-loading code. Offline build tools and
existing callers/tests continue to work seamlessly through this facade,
including wildcard imports (``from decision.snapshot import *``).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import json
import logging
import math
import os
import sys
import types
import warnings
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import yaml

from decision import snapshot_compiler as _compiler
from decision import snapshot_loader as _loader
from decision.citation import fact_citation, ref_states
from decision.excluded import (
    ExcludedSources,
    excluded_in,
    excluded_sources,
    removed_text_hit,
)
from decision.fact_state import (
    AUTHORED_STATES,
    FACT_STATES,
    NOT_APPLICABLE,
    FactState,
    does_not_apply,
    has_value,
    is_state,
)
from decision.json_stream import JSONStreamReader
from decision.model import (
    DERIVED_FACETS,
    DERIVED_RECOMPUTE_METHOD,
    Fact,
    Measurement,
    SourceRef,
    evidence_verification_value,
    exceeds_legacy_orderings,
    fact_verification_value,
    matching_value_hashes,
    unordered_facet,
    validate_price_schedules,
    value_hash,
    verification_row_counts,
)
from decision.snapshot_compiler import (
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
from decision.snapshot_loader import (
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

__all__ = [
    "AUTHORED_STATES",
    "Any",
    "Bitset3",
    "BuildAudit",
    "Callable",
    "CapabilityDriverValue",
    "CapabilityEstimateValue",
    "CompletenessError",
    "Counter",
    "DERIVED_FACETS",
    "DERIVED_RECOMPUTE_METHOD",
    "Directness",
    "ED25519_KEY_ENV",
    "ED25519_SIGNATURE_ALG",
    "Ed25519Signer",
    "EvidenceValue",
    "ExcludedSources",
    "ExplanationIndex",
    "FACT_STATES",
    "FORMAT",
    "FORMAT_VERSION",
    "Fact",
    "FactState",
    "FactValue",
    "Gap",
    "HELD_LISTED",
    "Iterable",
    "Iterator",
    "JSONStreamReader",
    "JurisdictionCoverage",
    "KEY_ENV",
    "LIFECYCLES",
    "Lifecycle",
    "Literal",
    "LoadedSnapshot",
    "Mapping",
    "Measurement",
    "NARROWABLE",
    "NOT_APPLICABLE",
    "NOT_OFFERED",
    "PUBLIC_KEY_SET_PATH",
    "Path",
    "Protocol",
    "RankedLog",
    "RefinementEstimateValue",
    "SIGNATURE_ALG",
    "Sequence",
    "Snapshot",
    "SnapshotBuildError",
    "SnapshotError",
    "SnapshotIndex",
    "SnapshotInputs",
    "SnapshotIntegrityError",
    "SourceRef",
    "UNBOUNDED",
    "UNKNOWN",
    "UNPROVISIONED_SIGNATURE_STATUS",
    "UTC",
    "VOCABULARY_SIGNATURES_FIELD",
    "annotations",
    "array",
    "audit_build",
    "base64",
    "bisect_left",
    "bisect_right",
    "bound_verdict",
    "build_from_repo",
    "build_snapshot",
    "canonical_json",
    "check_identity_region",
    "check_snapshot_offering_regions",
    "check_stored_region",
    "collect_repo",
    "content_hash",
    "dataclass",
    "date",
    "datetime",
    "default_registry",
    "does_not_apply",
    "env_ed25519_signer",
    "env_key",
    "evidence_verification_value",
    "exceeds_legacy_orderings",
    "excluded_in",
    "excluded_sources",
    "fact_citation",
    "fact_measurement_stale",
    "fact_verification_value",
    "field",
    "gzip",
    "has_value",
    "hashlib",
    "hmac",
    "io",
    "is_state",
    "json",
    "load_built_snapshot",
    "load_premier",
    "load_public_keys",
    "load_snapshot",
    "load_snapshot_bytes",
    "logger",
    "logging",
    "matching_value_hashes",
    "math",
    "narrow",
    "os",
    "ref_states",
    "refinement_fallback_value",
    "removed_text_hit",
    "replace",
    "runtime_checkable",
    "sign_vocabulary",
    "snapshot_id_for",
    "timedelta",
    "unordered_facet",
    "validate_price_schedules",
    "value_hash",
    "verification_row_counts",
    "verify_hmac_signature",
    "verify_vocabulary",
    "vocabulary_digest",
    "warnings",
    "yaml",
]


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
