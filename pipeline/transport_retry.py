"""Backward-compatible forwarding facade over ``schema.transport_retry`` (MODEL-597)."""
from __future__ import annotations

import sys
import time
import types

from schema import transport_retry as _impl
from schema.transport_retry import (
    BACKOFF,
    BUDGET,
    RUN_RETRIES,
    TRIES,
    T,
    _chain,
    _run,
    is_transport_error,
    open_with_retry,
    response_arrived,
)

__all__ = [
    "BACKOFF",
    "BUDGET",
    "RUN_RETRIES",
    "TRIES",
    "T",
    "_chain",
    "_run",
    "is_transport_error",
    "open_with_retry",
    "response_arrived",
    "time",
]


class _TransportRetryFacade(types.ModuleType):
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


sys.modules[__name__].__class__ = _TransportRetryFacade
