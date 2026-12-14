"""Backward-compatible forwarding facade over ``schema.excluded``."""

from __future__ import annotations

import sys
import types

from schema import excluded as _impl
from schema.excluded import (
    LEGACY_SOURCE_KEY,
    PUBLISHER_NAMES,
    REMOVED_HOSTS,
    REMOVED_ID,
    REMOVED_TEXT,
    ExcludedSources,
    _fold,
    each_string,
    excluded_in,
    excluded_publisher,
    excluded_sources,
    publisher_excerpt,
    publisher_span,
    removed_text_hit,
)

__all__ = [
    "LEGACY_SOURCE_KEY",
    "PUBLISHER_NAMES",
    "REMOVED_HOSTS",
    "REMOVED_ID",
    "REMOVED_TEXT",
    "ExcludedSources",
    "_fold",
    "each_string",
    "excluded_in",
    "excluded_publisher",
    "excluded_sources",
    "publisher_excerpt",
    "publisher_span",
    "removed_text_hit",
]


class _ExcludedFacade(types.ModuleType):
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


sys.modules[__name__].__class__ = _ExcludedFacade
