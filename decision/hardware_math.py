"""Pure hardware-fit arithmetic shared by decision and pipeline layers.

Zero repository imports (stdlib only), so it can be vendored cleanly into the
Worker bundle without pulling in ``schema.graph`` or ``pipeline.hardware``.
"""

from __future__ import annotations

#: Bytes per parameter at each quantisation, best case.
QUANT_BYTES: dict[str, float] = {
    "fp16": 2.0, "bf16": 2.0, "fp8": 1.0, "int8": 1.0,
    "q6": 0.75, "q5": 0.625, "int4": 0.5, "q4": 0.5,
}

#: Preference order when choosing the best quantisation that fits.
QUANT_PREFERENCE = ("bf16", "fp16", "fp8", "int8", "q6", "q5", "q4")

#: Headroom for activations, the framework and the OS, as a fraction of device memory.
WORKING_ALLOWANCE = 0.25

#: Bytes per KV-cache element.
KV_BYTES_PER_ELEMENT = 2.0

#: Real bandwidth utilisation.
BANDWIDTH_EFFICIENCY = 0.70


def weights_gb(params: float, quant: str) -> float:
    return params * QUANT_BYTES[quant] / 1e9


def fitting_quants(params: float, capacity_gb: float) -> list[str]:
    """Every quantisation whose weights fit in the usable memory, best quality first."""
    usable = capacity_gb * (1.0 - WORKING_ALLOWANCE)
    return [q for q in QUANT_PREFERENCE if weights_gb(params, q) <= usable]


def best_quant(params: float, capacity_gb: float, native: tuple[str, ...] = ()) -> str | None:
    """The highest-quality quantisation that fits, or None."""
    quants = fitting_quants(params, capacity_gb)
    return quants[0] if quants else None


def predicted_decode_tps(bandwidth_gb_s: float, params: float, quant: str) -> float:
    """Roofline estimate: bandwidth divided by the bytes read per token."""
    per_token_gb = weights_gb(params, quant)
    if per_token_gb <= 0:
        return 0.0
    return round(bandwidth_gb_s * BANDWIDTH_EFFICIENCY / per_token_gb, 1)
