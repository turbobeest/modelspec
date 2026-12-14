"""Hugging Face config.json architecture extractor."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from decision.model import DETERMINISTIC, VerificationActor
from schema.enums import ArchitectureType
from ..catalogue import _hf_bound_subject, _hf_json
from ..models import Claim, Reading, VERIFY_AGENT

ARCHITECTURE_FACTS = frozenset(
    {
        "model.architecture",
        "model.parameters_total",
        "model.parameters_active",
        "model.experts_total",
        "model.experts_per_token",
    }
)
DENSE_ARCHITECTURES = frozenset(
    {
        ArchitectureType.DENSE_TRANSFORMER.value,
        ArchitectureType.ENCODER_ONLY.value,
    }
)
_ROUTED_EXPERTS = ("n_routed_experts", "num_local_experts", "num_experts", "moe_num_experts")
_EXPERTS_PER_TOKEN = (
    "num_experts_per_tok",
    "num_experts_per_token",
    "moe_topk",
    "moe_top_k",
    "top_k_experts",
    "router_top_k",
)
_DENSE_DECODERS = frozenset(
    {
        "llama",
        "mistral",
        "qwen2",
        "qwen3",
        "gemma",
        "gemma2",
        "gemma3",
        "gemma3_text",
        "gemma4",
        "gemma4_text",
        "phi",
        "phi3",
        "phi4",
        "gpt2",
        "gpt_neox",
        "gptj",
        "opt",
        "bloom",
        "falcon",
        "mpt",
        "olmo",
        "olmo2",
        "stablelm",
        "starcoder2",
    }
)


def _hf_config(text: str) -> Mapping[str, Any] | None:
    data = _hf_json(text)
    if data is None:
        return None
    if "config" in data:
        if not isinstance(data.get("id"), str) or not isinstance(data["config"], Mapping):
            return None
        data = data["config"]
    if "text_config" in data:
        if not isinstance(data["text_config"], Mapping):
            return None
    recognised = {
        "model_type",
        "architectures",
        "num_attention_heads",
        "n_head",
        "n_heads",
        "num_heads",
        *_ROUTED_EXPERTS,
    }
    if not any(set(part).intersection(recognised) for part in _config_maps(data)):
        return None
    return data


def _config_maps(
    config: Mapping[str, Any], *, text_only: bool = False,
) -> Iterable[Mapping[str, Any]]:
    pending: list[Any] = [config]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            yield item
            pending.extend(
                value for key, value in item.items()
                if not text_only or not _nontext_tower_key(key)
            )
        elif isinstance(item, list):
            pending.extend(item)


def _expert_count(config: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    values = []
    for part in _config_maps(config):
        for key in keys:
            if key not in part:
                continue
            raw = part[key]
            members = raw if isinstance(raw, list) else [raw]
            if not members or any(type(n) is not int or n < 0 for n in members):
                return None
            values.extend(n for n in members if n > 0)
    return values[0] if values and len(set(values)) == 1 else None


def _expert_settings_block_dense(config: Mapping[str, Any]) -> bool:
    flags = {"enable_moe_block", "enable_moe", "use_moe", "moe_enabled"}
    settings = [
        (key.casefold(), value)
        for part in _config_maps(config)
        for key, value in part.items()
        if "expert" in key.casefold() or "moe" in key.casefold()
    ]
    disabled = any(key in flags and value is False for key, value in settings)
    for key, value in settings:
        if value is None or (key in flags and value is False):
            continue
        if not disabled and key in {*_ROUTED_EXPERTS, *_EXPERTS_PER_TOKEN, "n_shared_experts"}:
            members = value if isinstance(value, list) else [value]
            if members and all(n is False or (type(n) is int and n in {0, 1}) for n in members):
                continue
        return True
    return False


def _populated_ple(config: Mapping[str, Any]) -> bool:
    return any(
        key == "hidden_size_per_layer_input"
        and type(value) in {int, float}
        and value > 0
        for part in _config_maps(config)
        for key, value in part.items()
    )


def _nontext_tower_key(key: str) -> bool:
    return key.casefold() in {"img_processor", "audio_processor", "visual"} or bool(
        re.search(
            r"(?:vision|audio|image|video|speech).*?(?:config|encoder|tower)"
            r"|(?:encoder|tower).*?(?:vision|audio|image|video|speech)",
            key, re.I,
        )
    )


def _nontext_tower(config: Mapping[str, Any]) -> bool:
    return any(
        value is not None
        and _nontext_tower_key(key)
        for part in _config_maps(config)
        for key, value in part.items()
    )


def hf_config_architecture(config: Mapping[str, Any]) -> str | None:
    """Inspect every level; routed experts win, and dense decoders are allowlisted.

    Shared experts never contribute to the routed count. Populated expert or
    MoE settings block dense; null placeholders and explicit disable flags do not.
    Embedding tasks do not determine a backbone's architecture.
    """
    parts = list(_config_maps(config))
    if any(
        type(n) is int and n > 1
        for part in parts
        for key in _ROUTED_EXPERTS
        for n in (part[key] if isinstance(part.get(key), list) else [part.get(key)])
    ):
        return ArchitectureType.MOE.value
    if _expert_settings_block_dense(config):
        return None
    recurrent = re.compile(r"mamba|ssm|hybrid|rwkv|recurrent", re.I)
    if any(
        recurrent.search(key)
        or (key == "model_type" and isinstance(value, str) and recurrent.search(value))
        or (
            key in {"layer_types", "layers_block_type"}
            and isinstance(value, list)
            and any(
                isinstance(layer, str)
                and (recurrent.search(layer) or layer in {"linear_attention", "linear-attention"})
                for layer in value
            )
        )
        for part in parts
        for key, value in part.items()
    ):
        backbone = config.get("text_config", config)
        if isinstance(backbone, Mapping):
            attention = any(
                type(part.get(key)) is int and part[key] > 0
                for part in _config_maps(backbone, text_only=True)
                for key in ("num_attention_heads", "n_head", "n_heads")
            ) or any(
                layer in {"attention", "full_attention", "self_attention"}
                or (
                    re.search(r"(?:^|[_-])attention(?:$|[_-])", layer, re.I)
                    and re.search(r"(?:^|[_-])hybrid(?:$|[_-])", layer, re.I)
                )
                for part in _config_maps(backbone, text_only=True)
                for key in ("layer_types", "layers_block_type")
                if isinstance(part.get(key), list)
                for layer in part[key] if isinstance(layer, str)
            )
            if attention:
                return ArchitectureType.HYBRID_SSM_TRANSFORMER.value
            ssm = re.compile(r"mamba|ssm|rwkv|recurrent", re.I)
            if any(
                ssm.search(key)
                or (key == "model_type" and isinstance(value, str) and ssm.search(value))
                or (
                    key in {"layer_types", "layers_block_type"}
                    and isinstance(value, list)
                    and any(
                        isinstance(layer, str)
                        and (ssm.search(layer) or layer in {"linear_attention", "linear-attention"})
                        for layer in value
                    )
                )
                for part in parts
                for key, value in part.items()
            ):
                return ArchitectureType.SSM.value
        return None
    backbone = config.get("text_config", config)
    if not isinstance(backbone, Mapping):
        return None
    if (
        (
            isinstance(backbone.get("model_type"), str)
            and backbone["model_type"]
            in {
                "bert",
                "roberta",
                "xlm-roberta",
                "distilbert",
                "albert",
                "electra",
                "deberta",
                "deberta-v2",
                "modernbert",
                "nomic_bert",
            }
        )
        or (
            isinstance(backbone.get("architectures"), list)
            and any(
                isinstance(name, str) and name.endswith("ForMaskedLM")
                for name in backbone["architectures"]
            )
        )
    ):
        return ArchitectureType.ENCODER_ONLY.value
    if (
        isinstance(backbone.get("model_type"), str)
        and backbone["model_type"] in _DENSE_DECODERS
        and any(
            type(backbone.get(key)) is int and backbone[key] > 0
            for key in ("num_attention_heads", "n_head", "n_heads", "num_heads")
        )
    ):
        return ArchitectureType.DENSE_TRANSFORMER.value
    return None


class HFConfigExtractor:
    """Read backbone architecture and routed expert counts from a retained config."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="hf-config@1")
    fields = frozenset({"model.architecture", "model.experts_total", "model.experts_per_token"})

    def accepts(self, text: str) -> bool:
        return _hf_config(text) is not None

    def extract(
        self,
        claim: Claim,
        text: str,
        *,
        page_url: str | None = None,
        bindings: Sequence[tuple[str, str | None]] = (),
    ) -> list[Reading]:
        if claim.field not in self.fields:
            return []
        config = _hf_config(text)
        subject = _hf_bound_subject(claim, text, page_url)
        if (
            config is None
            or subject is None
            or not (page_url.endswith("/config.json") or "/api/models/" in page_url)
        ):
            return []
        if claim.field == "model.architecture":
            value = hf_config_architecture(config)
            return [Reading(subject, value)] if value is not None else []
        keys = _ROUTED_EXPERTS if claim.field == "model.experts_total" else _EXPERTS_PER_TOKEN
        value = _expert_count(config, keys)
        if (
            value is None
            or value <= 0
            or hf_config_architecture(config) != ArchitectureType.MOE.value
        ):
            return []
        return [Reading(subject, value, "experts")]
