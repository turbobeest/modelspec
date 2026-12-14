"""Backward-compatible facade over ``pipeline.accuracy_public``."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline import accuracy_public as _impl  # noqa: E402
from pipeline.accuracy_public import *  # noqa: E402, F401, F403
from pipeline.accuracy_public import (  # noqa: E402, F401
    _PUBLIC_STATUS,
    _other_fail_causes,
    _over_undetermined_limit,
    _overall_word,
    _public_layer_name,
    _public_layers,
    _public_summary,
    _stored_count,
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
