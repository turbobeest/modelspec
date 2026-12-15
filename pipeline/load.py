"""Backward-compatible facade re-exporting ``decision.repo_load``.

Keeps ``pipeline.load`` callers and monkeypatches working while allowing
``decision/`` modules (such as ``decision.snapshot_compiler``) to import
``decision.repo_load`` without creating a ``decision -> pipeline`` cycle.
"""

from __future__ import annotations

import sys
import types

from decision import repo_load as _impl
from decision.repo_load import (  # noqa: F401
    FRONT_MATTER,
    FROZEN_DUPLICATE_PAGES,
    NOT_CONTENT,
    REPO_ROOT,
    Benchmark,
    Catalogue,
    LoadError,
    Model,
    _correction_inputs,
    load_benchmarks,
    load_catalogue,
    load_models,
    split_front_matter,
)


class _LoadFacade(types.ModuleType):
    def __getattr__(self, name: str):
        return getattr(_impl, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name != "_impl":
            setattr(_impl, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name != "_impl" and hasattr(_impl, name):
            delattr(_impl, name)


_module = sys.modules[__name__]
_module.__class__ = _LoadFacade
