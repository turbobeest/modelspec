"""The public half of the compliance answer: `/api/policy/catalogue.json` (MODEL-80).

Lives under ``api/`` so ``api/worker/openapi.py`` and ``api/worker/vendor.py``
never import ``pipeline``. Re-exported by ``pipeline/policy_export.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from schema.card import Availability, ModelCard, PlatformEntry, PolicySource
from schema.platforms import is_local_runtime, platform_slugs

POLICY_EXPORT_SCHEMA_VERSION = "1.0"
CATALOGUE_PATH = "policy/catalogue.json"


def _source(source: PolicySource | None) -> dict[str, Any] | None:
    if source is None:
        return None
    return {
        "kind": str(source.kind),
        "url": source.url,
        "read_on": source.read_on,
        "quote": source.quote,
    }


def _platform_rows(availability: Availability) -> list[dict[str, Any]]:
    rows = []
    for name, value in availability:
        if isinstance(value, PlatformEntry) and value.available:
            rows.append({
                "platform": name,
                "model_id_on_platform": value.model_id,
                "url": value.url,
                "gated": value.gated,
                "listed_regions": list(value.regions),
            })
    return rows


def policy_row(card: ModelCard) -> dict[str, Any]:
    """One card's public policy facts, in the shape the endpoint reads."""
    licensing = card.licensing
    provider = card.availability.primary_provider
    return {
        "model_id": card.identity.model_id,
        "display_name": card.identity.display_name,
        "provider": card.identity.provider,
        "licence": {
            "license_type": licensing.license_type.value if licensing.license_type else None,
            "license_url": licensing.license_url,
            "tos_url": licensing.tos_url,
            "open_weights": licensing.open_weights,
        },
        "commercial_use": {
            "value": licensing.commercial_use.value,
            "conditions": licensing.commercial_use_conditions,
            "source": _source(licensing.commercial_use_source),
        },
        "origin": {
            "country": licensing.origin_country,
            "org_type": licensing.origin_org_type.value if licensing.origin_org_type else None,
        },
        "primary_provider": {
            "name": provider.name,
            "data_residency": (list(provider.data_residency)
                               if provider.data_residency is not None else None),
            "data_residency_disclosure": provider.data_residency_disclosure.value,
            "data_residency_source": _source(provider.data_residency_source),
        },
        "platforms": _platform_rows(card.availability),
    }


def platform_classes() -> dict[str, list[str]]:
    """The platform namespace, and which of it residency cannot be asked about."""
    slugs = platform_slugs()
    return {
        "all": sorted(slugs),
        "unbounded": sorted(s for s in slugs if is_local_runtime(s)),
    }


def build_catalogue(cards: list[ModelCard], build_json: dict[str, Any]) -> dict[str, Any]:
    """The whole file, sorted by `model_id` so two builds of one commit match."""
    rows = sorted((policy_row(c) for c in cards), key=lambda r: r["model_id"])
    return {
        "schema_version": POLICY_EXPORT_SCHEMA_VERSION,
        "build": build_json,
        "platform_classes": platform_classes(),
        "count": len(rows),
        "models": rows,
    }


def write_export(out_dir: Any, cards: list[ModelCard],
                 build_json: dict[str, Any]) -> dict[str, int]:
    """Write `<out_dir>/policy/catalogue.json`. Returns counts for the summary."""
    out = Path(out_dir)
    catalogue = build_catalogue(cards, build_json)
    path = out / CATALOGUE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(catalogue, sort_keys=True, default=str), encoding="utf-8")
    return {
        "models": catalogue["count"],
        "platform_rows": sum(len(r["platforms"]) for r in catalogue["models"]),
    }
