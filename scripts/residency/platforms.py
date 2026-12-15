#!/usr/bin/env python3
"""Backward-compatible re-export of ``schema.platforms`` (MODEL-79)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from schema.platforms import (  # noqa: E402
    LOCAL_RUNTIMES,
    NonDisclosure,
    ResidencyScope,
    is_local_runtime,
    platform_slugs,
    requires_determination,
    unknown_slugs,
)

__all__ = [
    "LOCAL_RUNTIMES",
    "NonDisclosure",
    "ResidencyScope",
    "is_local_runtime",
    "platform_slugs",
    "requires_determination",
    "unknown_slugs",
]
