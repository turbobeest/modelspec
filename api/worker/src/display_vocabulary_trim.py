"""Trim display vocabulary projections and single-model lookup helpers."""
from __future__ import annotations

import re

FACET_FIELDS = ("id", "label", "definition", "subject", "value_type", "unit", "unit_definition",
                "operators", "objective", "preference", "better", "risk", "computed_by", "literals",
                "not_applicable_to")
BENCHMARK_FIELDS = ("id", "name", "unit", "higher_is_better", "domains")
DOMAIN_FIELDS = ("id", "name", "proxy_only", "default_basis", "default_benchmark", "benchmarks")
TEMPLATE_FIELDS = ("id", "category", "tier", "tradeoff", "canvas", "name", "purpose", "where",
                   "weights", "task_tokens", "needs", "teaches", "spec", "available")

MAX_MODEL_ID = 128
MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$")


def pick(row, fields):
    return {key: row[key] for key in fields if key in row}


def facet_values(registry):
    """The values `trim` lists for each enum and boolean facet of ``registry``.

    One rule for the live export and the sandbox (MODEL-675), so both
    vocabularies list the same values for the same facet.
    """
    values = {}
    for facet in registry.facets():
        if facet.value_type.kind in {"enum", "boolean"}:
            values[facet.id] = ([True, False] if facet.value_type.kind == "boolean"
                                else sorted(registry.allowed_values(facet) or ()))
    return values


def trim(vocabulary, *, model_ids, facet_values):
    """Project explicit display fields. Only approved aggregates cross this boundary."""
    result = pick(vocabulary, ("vocabulary_version", "contract_version", "snapshot", "default_task_tokens",
                               "task_types", "providers", "vendors", "template_categories", "template_tiers"))
    as_of = vocabulary.get("coverage", {}).get("as_of")
    if as_of is not None:
        result["as_of"] = as_of
    result["facets"] = [pick(row, FACET_FIELDS) for row in vocabulary.get("facets", [])]
    for row, source in zip(result["facets"], vocabulary.get("facets", [])):
        row["has_data"] = source.get("known", 0) > 0
        observed = {item["value"]: item for item in source.get("values", [])}
        values = facet_values.get(row["id"], list(observed)) if source.get("value_type") in {"enum", "boolean", "set", "string"} else []
        if values:
            row["values"] = [dict(pick(observed.get(value, {"value": value}), ("value", "label")),
                                  has_data=observed.get(value, {}).get("count", 0) > 0)
                             for value in values]
    result["benchmarks"] = [pick(row, BENCHMARK_FIELDS + (("range",) if row.get("models", 0) >= 3 else ()))
                            for row in vocabulary.get("benchmarks", [])]
    result["refinements"] = [dict(pick(row, ("id", "name", "parent_domain", "kind", "definition", "benchmarks", "weight_key")),
                                  thin=row.get("evidence_state") == "thin")
                             for row in vocabulary.get("refinements", [])]
    result["domains"] = [pick(row, DOMAIN_FIELDS) for row in vocabulary.get("domains", [])]
    result["models"] = {mid: {"display_name": row.get("display_name")} for mid, row in
                        vocabulary.get("models", {}).items() if mid in model_ids}
    estate = vocabulary.get("estate", {})
    result["estate"] = {"providers": estate.get("providers", []), "devices": estate.get("devices", []),
                        "plans": [pick(row, ("id", "provider", "name", "availability"))
                                  for row in estate.get("plans", [])]}
    if estate.get("plan_facets"):
        result["estate"]["plan_facets"] = [
            pick(row, ("id", "name", "definition", "value_type", "allowed_values", "addressable"))
            for row in estate["plan_facets"]]
    result["templates"] = [pick(row, TEMPLATE_FIELDS) for row in vocabulary.get("templates", [])]
    return result


def validate_model_id(model_id: str) -> str:
    """Reject malformed or path-traversal model ids with ValueError."""
    if (
        not isinstance(model_id, str)
        or not model_id
        or len(model_id) > MAX_MODEL_ID
        or model_id != model_id.strip()
        or ".." in model_id
        or MODEL_ID_RE.fullmatch(model_id) is None
    ):
        raise ValueError("model_id must be a catalogue id such as openai/gpt-5-6")
    return model_id


def lookup_model(vocabulary: dict, model_id: str) -> dict:
    """Return only the trimmed display record for one model, or an empty models dict."""
    validate_model_id(model_id)
    models = vocabulary.get("models")
    row = models.get(model_id) if isinstance(models, dict) else None
    if row is None:
        return {"models": {}}
    record = pick(row, ("display_name",)) if isinstance(row, dict) else row
    return {"models": {model_id: record}}


def model_response(vocabulary: dict, model_id: str) -> dict | None:
    """Return the RESTful single-model display payload, or None when unknown."""
    selected = lookup_model(vocabulary, model_id)["models"]
    if model_id not in selected:
        return None
    body: dict = {"model_id": model_id, "model": selected[model_id]}
    if vocabulary.get("snapshot") is not None:
        body["snapshot"] = vocabulary["snapshot"]
    if vocabulary.get("as_of") is not None:
        body["as_of"] = vocabulary["as_of"]
    return body
