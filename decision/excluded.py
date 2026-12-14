"""Backward-compatible re-export of ``schema.excluded``."""

from __future__ import annotations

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
