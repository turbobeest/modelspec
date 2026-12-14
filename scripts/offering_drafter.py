#!/usr/bin/env python3
"""Backward-compatible facade over ``release_signals.offering_drafter``."""

from __future__ import annotations

import sys
import types

from release_signals import offering_drafter as _impl
from release_signals.offering_drafter import *  # noqa: F401, F403


class _OfferingDrafterFacade(types.ModuleType):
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


sys.modules[__name__].__class__ = _OfferingDrafterFacade

if __name__ == "__main__":
    raise SystemExit(main())
