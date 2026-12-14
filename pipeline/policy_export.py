"""Backward-compatible facade over ``api.policy_catalogue`` (MODEL-80)."""

from __future__ import annotations

import sys
import types

from api import policy_catalogue as _impl
from api.policy_catalogue import (  # noqa: F401
    CATALOGUE_PATH,
    POLICY_EXPORT_SCHEMA_VERSION,
    _platform_rows,
    _source,
    build_catalogue,
    platform_classes,
    policy_row,
    write_export,
)


class _PolicyExportFacade(types.ModuleType):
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


sys.modules[__name__].__class__ = _PolicyExportFacade
