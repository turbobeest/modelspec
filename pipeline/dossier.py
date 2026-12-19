"""Build-time compiler for public ModelSpec Model Dossiers (MODEL-702).

Emits ``m/dossier-data.json`` from the active repository's models, benchmarks,
and catalogue standing. In production ``deploy-sites.yml`` this runs against
live ``modelspec-data``; in public PR CI it runs against the public snapshot.

Invariants enforced here:
- S1: Never emits excluded publishers (MODEL-117) as a benchmark or source.
- S7: Emits structured facts, URLs, and dates only — never raw page bytes.
- A5: Emits zero private commit SHAs or internal operational metadata.
- K6 (amended 2026-12-17): Dossiers and adaptive plots are live and public;
  AoA (/v1/decide) stays keyed.
- K7: Preserves confidence intervals / unverified states honestly; never claims
  ties return the cheapest model.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from decision.contract import DEFAULT_TASK_TOKENS
from decision.excluded import REMOVED_ID, REMOVED_TEXT, excluded_publisher
from pipeline.load import Benchmark, Catalogue, Model

#: Panels with no live ModelSpec source today (MODEL-702 owner decision 2026-12-17):
#: Speed by provider is held under MODEL-635; Failure modes panel 1 has no live feed.
HIDDEN_NO_SOURCE_PANELS: tuple[str, ...] = ("speed", "failures_panel_1")

COMPOSITE_FORMULA = (
    "Unweighted plain average of admitted category indices "
    "(each category averages its available verified benchmarks)."
)


def _is_banned_source(text: str | None) -> bool:
    if not text:
        return False
    return bool(
        excluded_publisher(text)
        or REMOVED_TEXT.search(text)
        or REMOVED_ID.search(text)
    )


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _clean_url(value: Any) -> str:
    url = _clean_str(value)
    if not url.lower().startswith(("http://", "https://")):
        return ""
    if _is_banned_source(url):
        return ""
    return url


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _first_body_paragraph(body: str) -> str:
    """Extract the first plain-text prose paragraph from a model card body."""
    if not body:
        return ""
    for block in re.split(r"\n\s*\n", body.strip()):
        text = block.strip()
        if (
            not text
            or text.startswith(("#", "|", "```", ">"))
        ):
            continue
        # Strip simple Markdown links [label](url) -> label and bold/italic markers.
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"[*_`]+", "", text)
        text = " ".join(text.split())
        if len(text) >= 24 and not _is_banned_source(text):
            return text[:420]
    return ""


def _scrub_banned(value: Any) -> Any:
    """Standing rule S1: drop any emitted string that names a banned source."""
    if isinstance(value, str):
        return "" if _is_banned_source(value) else value
    if isinstance(value, list):
        out = []
        for item in value:
            cleaned = _scrub_banned(item)
            if isinstance(item, str) and not cleaned:
                continue
            out.append(cleaned)
        return out
    if isinstance(value, dict):
        return {
            k: _scrub_banned(v)
            for k, v in value.items()
            if not _is_banned_source(str(k))
        }
    return value


def _extract_editorial_nuance(front: dict[str, Any]) -> dict[str, Any] | None:
    """Extract human-authored editorial nuance separately from machine-verified facts."""
    raw = front.get("editorial_nuance")
    if not isinstance(raw, dict):
        return None
    summary = _clean_str(raw.get("summary"))
    strengths = [
        _clean_str(x) for x in (raw.get("strengths") or []) if _clean_str(x)
    ] if isinstance(raw.get("strengths"), list) else []
    caveats = [
        _clean_str(x) for x in (raw.get("caveats") or []) if _clean_str(x)
    ] if isinstance(raw.get("caveats"), list) else []
    notes = [
        _clean_str(x) for x in (raw.get("notes") or []) if _clean_str(x)
    ] if isinstance(raw.get("notes"), list) else []
    overrides = {
        _clean_str(k): _clean_str(v)
        for k, v in (raw.get("overrides") or {}).items()
        if _clean_str(k) and _clean_str(v)
    } if isinstance(raw.get("overrides"), dict) else {}
    if not (summary or strengths or caveats or notes or overrides):
        return None
    return {
        "summary": summary,
        "strengths": strengths,
        "caveats": caveats,
        "notes": notes,
        "overrides": overrides,
        "author": _clean_str(raw.get("author")) or "ModelSpec editorial",
        "updated_at": _clean_str(raw.get("updated_at")),
    }


def _extract_offerings(front: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, float] | None]:
    """Extract normalized provider offerings and primary USD/1M input+output price."""
    raw_offerings = front.get("offerings")
    if not isinstance(raw_offerings, list):
        raw_offerings = []
    offerings: list[dict[str, Any]] = []
    best_price: dict[str, float] | None = None

    for item in raw_offerings:
        if not isinstance(item, dict):
            continue
        provider = _clean_str(item.get("provider_display") or item.get("provider") or item.get("host"))
        if not provider:
            continue
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else item
        p_in = _as_float(
            pricing.get("input_per_million_usd")
            if pricing.get("input_per_million_usd") is not None
            else pricing.get("input_usd_per_m")
        )
        p_out = _as_float(
            pricing.get("output_per_million_usd")
            if pricing.get("output_per_million_usd") is not None
            else pricing.get("output_usd_per_m")
        )
        p_cached = _as_float(
            pricing.get("cached_input_per_million_usd")
            if pricing.get("cached_input_per_million_usd") is not None
            else pricing.get("cached_input_usd_per_m")
        )
        p_batch_in = _as_float(pricing.get("batch_input_per_million_usd"))
        p_batch_out = _as_float(pricing.get("batch_output_per_million_usd"))
        source_url = _clean_url(item.get("pricing_source") or item.get("source_url") or item.get("url"))
        eu_val = item.get("eu_resident")
        zero_ret = item.get("zero_retention")
        ret_days = _as_int(item.get("retention_days"))

        offerings.append({
            "provider": provider,
            "region": _clean_str(item.get("region")) or "Global",
            "input": p_in,
            "cached": p_cached,
            "output": p_out,
            "batch_in": p_batch_in,
            "batch_out": p_batch_out,
            "eu_resident": eu_val if isinstance(eu_val, bool) else None,
            "zero_retention": zero_ret if isinstance(zero_ret, bool) else None,
            "retention_days": ret_days,
            "source_url": source_url,
            "checked": _clean_str(item.get("last_verified") or item.get("as_of")),
        })
        if p_in is not None and p_out is not None:
            blend = p_in * DEFAULT_TASK_TOKENS.input + p_out * DEFAULT_TASK_TOKENS.output
            best_blend = (
                best_price["in"] * DEFAULT_TASK_TOKENS.input
                + best_price["out"] * DEFAULT_TASK_TOKENS.output
                if best_price is not None
                else None
            )
            if best_blend is None or blend < best_blend:
                best_price = {"in": p_in, "out": p_out}

    # Fall back to top-level cost / pricing blocks (ModelSpec v3.0 cards use `cost:`, USD per 1M tokens).
    if best_price is None:
        for block_name in ("cost", "pricing"):
            top_pricing = front.get(block_name)
            if not isinstance(top_pricing, dict):
                continue
            p_in = _as_float(
                top_pricing.get("input")
                if top_pricing.get("input") is not None
                else top_pricing.get("input_per_million_usd")
                if top_pricing.get("input_per_million_usd") is not None
                else top_pricing.get("input_price_per_million")
            )
            p_out = _as_float(
                top_pricing.get("output")
                if top_pricing.get("output") is not None
                else top_pricing.get("output_per_million_usd")
                if top_pricing.get("output_per_million_usd") is not None
                else top_pricing.get("output_price_per_million")
            )
            if p_in is None or p_out is None:
                continue
            p_cached = _as_float(top_pricing.get("cache_read"))
            p_batch_in = _as_float(top_pricing.get("batch_input"))
            p_batch_out = _as_float(top_pricing.get("batch_output"))
            best_price = {"in": p_in, "out": p_out}
            if not offerings:
                provider = _clean_str(front.get("provider_display") or front.get("provider"))
                if provider:
                    offerings.append({
                        "provider": provider,
                        "region": "",
                        "input": p_in,
                        "cached": p_cached,
                        "output": p_out,
                        "batch_in": p_batch_in,
                        "batch_out": p_batch_out,
                        "eu_resident": None,
                        "zero_retention": None,
                        "retention_days": None,
                        "source_url": "",
                        "checked": "",
                    })
            break

    return offerings, best_price


def _extract_links(front: dict[str, Any]) -> list[dict[str, str]]:
    """Collect public official links (model page, Hugging Face, docs, terms)."""
    links: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(label: str, raw_url: Any) -> None:
        url = _clean_url(raw_url)
        if url and url not in seen:
            seen.add(url)
            links.append({"label": label, "url": url})

    urls = front.get("urls") if isinstance(front.get("urls"), dict) else {}
    add("Model page", urls.get("homepage") or urls.get("model_page") or front.get("url"))
    add("Hugging Face", urls.get("huggingface") or front.get("huggingface_url"))
    add("API docs", urls.get("api_docs") or urls.get("docs"))
    add("System card", urls.get("system_card") or urls.get("paper") or urls.get("technical_report"))
    licensing = front.get("licensing") if isinstance(front.get("licensing"), dict) else {}
    add("Terms / Licence", licensing.get("license_url") or licensing.get("tos_url"))
    return links


def _extract_scores(
    model: Model,
    catalogue: Catalogue,
) -> dict[str, dict[str, Any]]:
    """Merge reviewed evidence scores (preferred) with card-level reported scores."""
    out: dict[str, dict[str, Any]] = {}
    for rec in model.evidence:
        bid = _clean_str(rec.get("benchmark_id"))
        if not bid or _is_banned_source(bid):
            continue
        source = _clean_url(rec.get("source_url") or rec.get("source"))
        if _is_banned_source(_clean_str(rec.get("source_url") or rec.get("source"))):
            continue
        disp = catalogue.for_benchmark(bid)
        canonical = disp.canonical_id or bid
        val = _as_float(rec.get("score"))
        if val is None:
            continue
        raw_ci = rec["ci"] if rec.get("ci") is not None else rec.get("confidence_interval")
        verified_at = _clean_str(rec.get("verified_at"))
        as_of = _clean_str(rec.get("date") or rec.get("as_of"))
        is_verified = bool(verified_at or rec.get("verified") is True)
        entry: dict[str, Any] = {
            "value": round(val, 2),
            "kind": "verified" if is_verified else "reported",
        }
        ci_val = _as_float(raw_ci)
        if ci_val is not None:
            entry["ci"] = ci_val
        if is_verified and (verified_at or as_of):
            entry["verified"] = verified_at or as_of
        elif as_of:
            entry["as_of"] = as_of
        if source:
            entry["source"] = source
        out[canonical] = entry
    for bid, raw_val in model.scores.items():
        if _is_banned_source(bid):
            continue
        disp = catalogue.for_benchmark(bid)
        canonical = disp.canonical_id or bid
        if canonical in out:
            continue
        val = _as_float(raw_val)
        if val is None:
            continue
        source = _clean_url(model.scores_source)
        entry = {
            "value": round(val, 2),
            "kind": "reported",
        }
        if model.scores_as_of:
            entry["verified"] = model.scores_as_of
        if source:
            entry["source"] = source
        out[canonical] = entry
    return out


def compile_dossier_bundle(
    models: Sequence[Model],
    benchmarks: Sequence[Benchmark],
    catalogue: Catalogue,
    generated_on: str,
) -> dict[str, Any]:
    """Compile a public-safe live dossier bundle for ``/m/dossier-data.json``."""
    bench_by_id = {b.benchmark_id: b for b in benchmarks}
    referenced_benches: set[str] = set()
    compiled_models: list[dict[str, Any]] = []

    for model in models:
        front = model.front
        slug = model.model_id.split("/", 1)[-1]
        licensing = front.get("licensing") if isinstance(front.get("licensing"), dict) else {}
        modalities = front.get("modalities") if isinstance(front.get("modalities"), dict) else {}
        text_mod = modalities.get("text") if isinstance(modalities.get("text"), dict) else {}
        lineage = front.get("lineage") if isinstance(front.get("lineage"), dict) else {}

        offerings, price = _extract_offerings(front)
        scores = _extract_scores(model, catalogue)
        referenced_benches.update(scores.keys())

        in_mods = [
            _clean_str(m) for m in (modalities.get("input") or []) if _clean_str(m)
        ] if isinstance(modalities.get("input"), list) else []
        out_mods = [
            _clean_str(m) for m in (modalities.get("output") or []) if _clean_str(m)
        ] if isinstance(modalities.get("output"), list) else []

        compiled_models.append({
            "id": model.model_id,
            "slug": slug,
            "name": model.display_name,
            "lab": model.provider,
            "lab_name": model.provider_display,
            "released": _clean_str(front.get("release_date")),
            "status": _clean_str(front.get("status")) or "active",
            "weights": "open" if licensing.get("open_weights") is True else "closed",
            "window": _as_int(text_mod.get("context_window")),
            "max_output": _as_int(text_mod.get("max_output_tokens")),
            "input_modalities": in_mods,
            "output_modalities": out_mods,
            "cutoff": _clean_str(lineage.get("training_data_cutoff")),
            "license_type": _clean_str(licensing.get("license_type")),
            "commercial_use": _clean_str(licensing.get("commercial_use")),
            "price": price,
            "offerings": offerings,
            "links": _extract_links(front),
            "scores": scores,
            "synopsis": _first_body_paragraph(model.body),
            "editorial_nuance": _extract_editorial_nuance(front),
        })

    compiled_models.sort(key=lambda m: (m["released"] or "", m["id"]), reverse=True)

    compiled_benches: dict[str, dict[str, Any]] = {}
    for bid in sorted(referenced_benches):
        if _is_banned_source(bid):
            continue
        bench = bench_by_id.get(bid)
        disp = catalogue.for_benchmark(bid)
        front = bench.front if bench else {}
        metric = front.get("metric") if isinstance(front.get("metric"), dict) else {}
        unit = _clean_str(metric.get("unit")) or ("Elo" if "elo" in bid.lower() else "%")
        publisher = _clean_str(front.get("publisher") or front.get("authors"))
        if _is_banned_source(publisher):
            publisher = ""
        compiled_benches[bid] = {
            "id": bid,
            "name": bench.name if bench else bid,
            "category": bench.category if bench else "uncategorised",
            "standing": disp.status,
            "version": _clean_str(front.get("version")),
            "publisher": publisher,
            "unit": unit,
            "lower_is_better": bench.lower_is_better if bench else False,
        }

    in_tok = DEFAULT_TASK_TOKENS.input
    out_tok = DEFAULT_TASK_TOKENS.output
    if out_tok and in_tok % out_tok == 0:
        ratio_text = f"{in_tok // out_tok}:1"
    elif out_tok:
        ratio_text = f"{in_tok / out_tok:.2f}:1"
    else:
        ratio_text = f"{in_tok}:{out_tok}"

    bundle = {
        "schema_version": 1,
        "generated_on": generated_on,
        "price_blend": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "ratio_label": f"{ratio_text} input:output (matches /v1/decide DEFAULT_TASK_TOKENS)",
        },
        "composite_formula": COMPOSITE_FORMULA,
        "hidden_panels": list(HIDDEN_NO_SOURCE_PANELS),
        "benchmarks": compiled_benches,
        "models": compiled_models,
    }
    return _scrub_banned(bundle)


def write(
    out_ms: Path,
    models: Sequence[Model],
    benchmarks: Sequence[Benchmark],
    catalogue: Catalogue,
    generated_on: str,
) -> dict[str, int]:
    """Write ``m/dossier-data.json`` into the built ``modelspec`` site tree."""
    bundle = compile_dossier_bundle(models, benchmarks, catalogue, generated_on)
    target = out_ms / "m" / "dossier-data.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(bundle, separators=(",", ":"), sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    return {
        "dossier_models": len(bundle["models"]),
        "dossier_benchmarks": len(bundle["benchmarks"]),
    }
