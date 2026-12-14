"""Device loading, KV-cache geometry, and graph FITS_ON computation.

Separated from ``decision/hardware_math.py`` (the pure arithmetic vendored into
the Worker) and re-exported by ``pipeline/hardware.py`` for backward
compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from decision.hardware_math import (
    BANDWIDTH_EFFICIENCY,
    KV_BYTES_PER_ELEMENT,
    QUANT_BYTES,
    QUANT_PREFERENCE,
    WORKING_ALLOWANCE,
    best_quant,
    fitting_quants,
    predicted_decode_tps,
    weights_gb,
)
from schema import private_errors
from schema.enums import DeviceClass, ModelType

if TYPE_CHECKING:
    from schema.graph import CollectingSink

TOKEN_GENERATING_MODEL_TYPES: frozenset[ModelType] = frozenset({
    ModelType.LLM_CHAT, ModelType.LLM_REASONING, ModelType.LLM_CODE, ModelType.LLM_BASE,
    ModelType.VLM, ModelType.MEDICAL, ModelType.LEGAL, ModelType.FINANCIAL,
    ModelType.AGENT_MODEL, ModelType.ROUTER,
    ModelType.ADAPTER, ModelType.QUANTIZED_VARIANT, ModelType.DISTILLED, ModelType.MERGED,
})


def is_token_generating(model_type: Any) -> bool:
    """Whether `model_type` decodes tokens and so gets a decode-speed prediction."""
    if model_type is None:
        return False
    if isinstance(model_type, ModelType):
        return model_type in TOKEN_GENERATING_MODEL_TYPES
    return str(model_type) in {t.value for t in TOKEN_GENERATING_MODEL_TYPES}


@dataclass(frozen=True)
class Device:
    id: str
    display_name: str
    vendor: str
    device_class: str
    bandwidth_gb_s: float
    capacity_options_gb: tuple[float, ...]
    precisions_native: tuple[str, ...]
    unified: bool
    single_device_fit: bool = True
    single_device_fit_reason: str | None = None

    @property
    def max_capacity_gb(self) -> float:
        return max(self.capacity_options_gb)


def _single_device_fit(raw: dict[str, Any], path: Path) -> tuple[bool, str | None]:
    if "single_device_fit" not in raw:
        return True, None
    flag = raw["single_device_fit"]
    if flag is True:
        reason = raw.get("single_device_fit_reason")
        if reason is None:
            return True, None
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"{path.name}: single_device_fit_reason must be a non-empty string when present"
            )
        return True, reason.strip()
    if flag is False:
        reason = raw.get("single_device_fit_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"{path.name}: single_device_fit is false but single_device_fit_reason "
                "is missing. A part that cannot answer single-device fit must say why."
            )
        return False, reason.strip()
    raise ValueError(
        f"{path.name}: single_device_fit must be true or false, not {flag!r}"
    )


def _device_class(raw: dict[str, Any], path: Path) -> str:
    value = raw.get("device_class")
    try:
        return DeviceClass(value).value
    except ValueError:
        allowed = ", ".join(c.value for c in DeviceClass)
        raise ValueError(
            f"{path.name}: device_class {value!r} is not one of {allowed}"
        ) from None


@dataclass(frozen=True)
class MaxContext:
    """Predicted context length at one (device, quant) pair."""
    tokens: int | None
    bound_by: str | None
    missing_geometry: bool
    kv_heads_from_attention: bool


def load_devices(root: Path) -> list[Device]:
    """Read hardware/*.yaml. A device without bandwidth is rejected, not defaulted."""
    out: list[Device] = []
    for path in sorted((root / "hardware").glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        with private_errors(path):
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            memory = raw["memory"]
            bandwidth = memory.get("bandwidth_gb_s")
            if not bandwidth:
                raise ValueError(
                    f"{path.name}: no memory.bandwidth_gb_s. A device without bandwidth "
                    "cannot answer how fast a model will run, which is the question this "
                    "layer exists to answer. Fix the definition or remove it."
                )
            options = memory.get("capacity_options_gb") or [memory["capacity_gb"]]
            fit, fit_reason = _single_device_fit(raw, path)
            out.append(Device(
                id=raw["id"], display_name=raw["display_name"], vendor=raw["vendor"],
                device_class=_device_class(raw, path), bandwidth_gb_s=float(bandwidth),
                capacity_options_gb=tuple(float(c) for c in options),
                precisions_native=tuple(raw.get("precisions_native") or []),
                unified=bool(memory.get("unified_with_host")),
                single_device_fit=fit,
                single_device_fit_reason=fit_reason,
            ))
    return out


def device_classes(devices: list[Device]) -> dict[str, str]:
    """Device id -> `DeviceClass` value, for the graph derivation (MODEL-76)."""
    return {device.id: device.device_class for device in devices}


def _kv_geometry(card: Any) -> tuple[float, bool] | None:
    arch = card.architecture
    layers = arch.num_layers
    attn = arch.num_attention_heads
    kv = arch.num_kv_heads
    hidden = arch.hidden_size

    if not layers or layers <= 0:
        return None

    from_attention = kv is None
    heads = attn if from_attention else kv
    if not heads or heads <= 0:
        return None

    if not attn or attn <= 0 or not hidden or hidden <= 0:
        return None
    if hidden % attn != 0:
        return None
    head_dim = hidden // attn
    if head_dim <= 0:
        return None

    bytes_per_token = 2 * layers * heads * head_dim * KV_BYTES_PER_ELEMENT
    return float(bytes_per_token), from_attention


def kv_bytes_per_token(card: Any) -> float | None:
    geo = _kv_geometry(card)
    return None if geo is None else geo[0]


def predicted_max_context(card: Any, capacity_gb: float, quant: str) -> MaxContext:
    geo = _kv_geometry(card)
    if geo is None:
        return MaxContext(
            tokens=None,
            bound_by=None,
            missing_geometry=True,
            kv_heads_from_attention=False,
        )
    kv_bpt, from_attn = geo
    params = card.architecture.total_parameters
    device_memory_bytes = capacity_gb * 1e9
    weight_bytes = weights_gb(params, quant) * 1e9
    working_allowance_bytes = device_memory_bytes * WORKING_ALLOWANCE
    available = device_memory_bytes - weight_bytes - working_allowance_bytes
    device_tokens = 0 if available <= 0 else int(available / kv_bpt)
    window = card.modalities.text.context_window
    if window and window > 0 and device_tokens >= window:
        return MaxContext(
            tokens=int(window),
            bound_by="model",
            missing_geometry=False,
            kv_heads_from_attention=from_attn,
        )
    return MaxContext(
        tokens=device_tokens,
        bound_by="device",
        missing_geometry=False,
        kv_heads_from_attention=from_attn,
    )


def compute(sink: CollectingSink, cards: list[Any], devices: list[Device]) -> dict[str, Any]:
    """Add Hardware nodes and FITS_ON edges. Returns counts for the summary."""
    for device in devices:
        sink.node("Hardware", "id", device.id, {
            "id": device.id,
            "display_name": device.display_name,
            "vendor": device.vendor,
            "device_class": device.device_class,
            "memory_bandwidth_gb_s": device.bandwidth_gb_s,
            "memory_gb": device.max_capacity_gb,
            "memory_options_gb": ",".join(str(c) for c in device.capacity_options_gb),
            "unified_memory": device.unified,
        })

    considered = fitted = skipped_closed = skipped_no_params = 0
    edges = edges_with_max_context = 0
    decode_predictions_omitted = 0

    used_active = 0
    for card in cards:
        params = card.architecture.total_parameters
        active = card.architecture.active_parameters or params
        if not card.licensing.open_weights:
            skipped_closed += 1
            continue
        if not params:
            skipped_no_params += 1
            continue
        considered += 1
        is_moe = bool(card.architecture.num_experts)
        has_active = bool(card.architecture.active_parameters)
        if has_active:
            used_active += 1
        fitted_any = False
        decode_eligible = is_token_generating(card.identity.model_type)

        for device in devices:
            if not device.single_device_fit:
                continue
            capacity = device.max_capacity_gb
            quants = fitting_quants(params, capacity)
            if not quants:
                continue
            fitted_any = True
            edges += 1
            best, smallest = quants[0], quants[-1]
            ctx = predicted_max_context(card, capacity, best)
            if ctx.tokens is not None:
                edges_with_max_context += 1
            if not decode_eligible:
                decode_predictions_omitted += 1
            sink.edge("Model", card.identity.model_id, "FITS_ON", "Hardware", device.id, {
                "quantization": best,
                "weights_gb": weights_gb(params, best),
                "device_memory_gb": capacity,
                "predicted_decode_tps": predicted_decode_tps(
                    device.bandwidth_gb_s, active, best) if decode_eligible else None,
                "decode_reads_params": active if decode_eligible else None,
                "fastest_quantization": smallest,
                "fastest_weights_gb": weights_gb(params, smallest),
                "fastest_predicted_decode_tps": predicted_decode_tps(
                    device.bandwidth_gb_s, active, smallest) if decode_eligible else None,
                "quantizations_that_fit": ",".join(quants),
                "max_context_at_quant": ctx.tokens,
                "max_context_bound_by": ctx.bound_by,
                "max_context_missing_geometry": ctx.missing_geometry,
                "kv_heads_from_attention_heads": ctx.kv_heads_from_attention,
                "basis": "computed",
                "assumes_working_allowance": WORKING_ALLOWANCE,
                "assumes_bandwidth_efficiency": BANDWIDTH_EFFICIENCY,
                "moe_prediction_is_conservative": decode_eligible and is_moe and not has_active,
            })
        fitted += 1 if fitted_any else 0

    return {
        "devices": len(devices),
        "models_considered": considered,
        "models_fitting_somewhere": fitted,
        "skipped_closed_weights": skipped_closed,
        "skipped_no_parameter_count": skipped_no_params,
        "skipped_single_device_fit": sum(
            1 for device in devices if not device.single_device_fit),
        "edges": edges,
        "edges_with_max_context": edges_with_max_context,
        "decode_predictions_omitted": decode_predictions_omitted,
        "working_allowance": WORKING_ALLOWANCE,
        "bandwidth_efficiency": BANDWIDTH_EFFICIENCY,
        "used_active_parameters": used_active,
    }


__all__ = [
    "BANDWIDTH_EFFICIENCY",
    "KV_BYTES_PER_ELEMENT",
    "QUANT_BYTES",
    "QUANT_PREFERENCE",
    "TOKEN_GENERATING_MODEL_TYPES",
    "WORKING_ALLOWANCE",
    "Device",
    "MaxContext",
    "_device_class",
    "_kv_geometry",
    "_single_device_fit",
    "best_quant",
    "compute",
    "device_classes",
    "fitting_quants",
    "is_token_generating",
    "kv_bytes_per_token",
    "load_devices",
    "predicted_decode_tps",
    "predicted_max_context",
    "weights_gb",
]
