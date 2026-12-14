#!/usr/bin/env python3
"""Backward-compatible facade over ``pipeline.recall_run``."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline import recall_run as _impl  # noqa: E402
from pipeline.recall_run import *  # noqa: E402, F401, F403
from pipeline.recall_run import (  # noqa: E402, F401
    _CANNOT_SEPARATE,
    _WEIGHTS_FACET,
    _catalogue,
    _decision_models,
    _definitively_eliminated,
    _direct_objective_has_a_value,
    _entry_id,
    _expects_no_separation,
    _load_yaml,
    _markdown,
    _model_ids,
    _models,
    _models_with_fact,
    _one_row_per_model,
    _question_payload,
    _raw_value,
    _record_sources,
    _rows_by_id,
    _rule_flag_models,
    _score,
    _snapshot,
    _top_is_tied,
    _top_rows,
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
