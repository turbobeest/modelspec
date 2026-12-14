"""Shared provider identity maps, known-identity loader, and slugifier (MODEL-684).

Extracted from ``scripts/seed_models_dev.py`` and ``scripts/seed_huggingface.py``
so library modules (``release_signals/``) never import from ``scripts/``.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KNOWN_IDENTITIES_PATH = PROJECT_ROOT / "scripts" / "models_dev_known_identities.yaml"

PROVIDER_MAP: dict[str, dict] = {
    "openai": {
        "slug": "openai",
        "display": "OpenAI",
        "country": "US",
        "org_type": "private",
    },
    "anthropic": {
        "slug": "anthropic",
        "display": "Anthropic",
        "country": "US",
        "org_type": "private",
    },
    "google": {
        "slug": "google",
        "display": "Google DeepMind",
        "country": "US",
        "org_type": "private",
    },
    "llama": {
        "slug": "meta",
        "display": "Meta",
        "country": "US",
        "org_type": "private",
    },
    "mistral": {
        "slug": "mistral",
        "display": "Mistral AI",
        "country": "FR",
        "org_type": "private",
    },
    "deepseek": {
        "slug": "deepseek",
        "display": "DeepSeek",
        "country": "CN",
        "org_type": "private",
    },
    "alibaba": {
        "slug": "qwen",
        "display": "Alibaba / Qwen Team",
        "country": "CN",
        "org_type": "private",
    },
    "xai": {
        "slug": "xai",
        "display": "xAI",
        "country": "US",
        "org_type": "private",
    },
    "cohere": {
        "slug": "cohere",
        "display": "Cohere",
        "country": "CA",
        "org_type": "private",
    },
    "minimax": {
        "slug": "minimax",
        "display": "MiniMax",
        "country": "CN",
        "org_type": "private",
    },
    "perplexity": {
        "slug": "perplexity",
        "display": "Perplexity AI",
        "country": "US",
        "org_type": "private",
    },
    "moonshotai": {
        "slug": "moonshot",
        "display": "Moonshot AI",
        "country": "CN",
        "org_type": "private",
    },
    "inception": {
        "slug": "inception",
        "display": "Inception (Mercury)",
        "country": "AE",
        "org_type": "private",
    },
    "stepfun": {
        "slug": "stepfun",
        "display": "StepFun",
        "country": "CN",
        "org_type": "private",
    },
    "cerebras": {
        "slug": "cerebras",
        "display": "Cerebras",
        "country": "US",
        "org_type": "private",
    },
    # NOTE: perplexity-agent excluded -- it lists proxy entries for other
    # providers' models (openai/*, anthropic/*, etc.), not original Perplexity models.
    # The "perplexity" provider already covers Sonar models.
    "upstage": {
        "slug": "upstage",
        "display": "Upstage",
        "country": "KR",
        "org_type": "private",
    },
}



def load_known_identities(path: Path | None = None) -> dict[str, str]:
    """Load the explicit models.dev → canonical catalogue mapping.

    Keys are models.dev ``provider/id`` strings and, when present, the seeder's
    ``slug/file-slug`` identity. Values are catalogue ``model_id``s. Display
    names never appear here.
    """
    path = path or KNOWN_IDENTITIES_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = raw.get("identities")
    if not isinstance(rows, list):
        raise ValueError(f"{path} has no identities list")
    mapping: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{path} identity row is not a mapping: {row!r}")
        try:
            models_dev_id = row["models_dev"]
            canonical = row["canonical"]
        except KeyError as exc:
            raise ValueError(f"{path} identity row missing {exc}: {row!r}") from exc
        keys = [models_dev_id]
        seeder_id = row.get("seeder")
        if seeder_id:
            keys.append(seeder_id)
        for key in keys:
            previous = mapping.get(key)
            if previous and previous != canonical:
                raise ValueError(
                    f"conflicting identity {key}: {previous} vs {canonical}"
                )
            mapping[key] = canonical
    return mapping



def slugify(name: str) -> str:
    """Turn a model name/id into a filesystem-safe slug."""
    s = name.lower().strip()
    # Take just the model part if it has org/ prefix
    if "/" in s:
        s = s.split("/", 1)[1]
    s = s.replace(".", "-")
    s = re.sub(r"[_/:\\]+", "-", s)
    s = re.sub(r"[^a-z0-9-]+", "-", s)
    s = re.sub(r"-+", "-", s)
    s = s.strip("-")
    return s

