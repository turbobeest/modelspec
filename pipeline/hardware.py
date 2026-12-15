"""Backward-compatible re-export of ``decision.hardware_math`` and ``decision.hardware_devices``."""

from __future__ import annotations

import sys
import types

from decision import hardware_devices as _devices
from decision import hardware_math as _math
from decision.hardware_devices import (  # noqa: F401
    BANDWIDTH_EFFICIENCY,
    KV_BYTES_PER_ELEMENT,
    QUANT_BYTES,
    QUANT_PREFERENCE,
    TOKEN_GENERATING_MODEL_TYPES,
    WORKING_ALLOWANCE,
    Device,
    MaxContext,
    _device_class,
    _kv_geometry,
    _single_device_fit,
    best_quant,
    compute,
    device_classes,
    fitting_quants,
    is_token_generating,
    kv_bytes_per_token,
    load_devices,
    predicted_decode_tps,
    predicted_max_context,
    weights_gb,
)


class _HardwareFacade(types.ModuleType):
    def __getattr__(self, name: str):
        if hasattr(_devices, name):
            return getattr(_devices, name)
        return getattr(_math, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name not in {"_devices", "_math"}:
            if hasattr(_devices, name):
                setattr(_devices, name, value)
            if hasattr(_math, name):
                setattr(_math, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name not in {"_devices", "_math"}:
            if hasattr(_devices, name):
                delattr(_devices, name)
            if hasattr(_math, name):
                delattr(_math, name)


sys.modules[__name__].__class__ = _HardwareFacade
