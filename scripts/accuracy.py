#!/usr/bin/env python3
"""Backward-compatible facade over ``pipeline.accuracy``."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline import accuracy as _impl  # noqa: E402
from pipeline.accuracy import *  # noqa: E402, F401, F403
from pipeline.accuracy import (  # noqa: E402, F401
    _ALLOWED_BOARD_PREFIXES,
    _APPROVED_IDS,
    _APPROVED_LEVEL,
    _ASSESSED,
    _BOARD_DOMAINS,
    _DATA_PR_OMITTED_RECALL,
    _DATA_PR_OMITTED_VITEST,
    _FIDELITY_FAILURES,
    _LIVE_SOURCE_KINDS,
    _PRIVATE_RUN_FAILURE,
    _PROJECTIONS,
    _RECALL_APPROVAL_PATHS,
    _REFUSAL_CATEGORIES,
    _VERDICT_LEVEL,
    _approved_verdicts,
    _current_copies,
    _engine_domain_ranking,
    _evidence_record,
    _excused_by_private_data,
    _has_current_reading,
    _healthy_private_sources,
    _incomplete_evidence_reading,
    _lands_on_render_only_host,
    _latest_collected_claims,
    _live_observation_date,
    _load_snapshot,
    _mapping,
    _markdown,
    _model_candidates,
    _oll_projection,
    _private_corrections,
    _private_queue_view,
    _private_supersessions,
    _private_version_reads,
    _publish_profile,
    _read_nothing,
    _recall_causes,
    _recall_update_command,
    _reference_rows,
    _refuse_linked_profile,
    _run_command,
    _same_fact,
    _superseded_detail,
    _verified_claims,
)


class _Facade(types.ModuleType):
    def __getattr__(self, name: str):
        return getattr(_impl, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name not in {"_impl", "_REPO_ROOT"}:
            setattr(_impl, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name not in {"_impl", "_REPO_ROOT"} and hasattr(_impl, name):
            delattr(_impl, name)


sys.modules[__name__].__class__ = _Facade

if __name__ == "__main__":
    raise SystemExit(main())
