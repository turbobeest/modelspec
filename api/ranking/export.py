"""Offline candidate building and ranking JSON export (MODEL-684)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from api.ranking.engine import (
    BENCHMARK_RANGES,
    RANKING_POLICY,
    USE_CASE_PROFILES,
    WIZARD_BENCHMARK_COVERAGE,
    ranking_policy,
)
from api.ranking.report import (
    FEATURED_PROFILES,
    Candidate,
    rank_report,
    reduce_readings,
    rehost_of,
)

from decision.credit import credit_record, is_epoch_url

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from schema.graph import CollectingSink

def build_candidates(cards: list[Any], sink: CollectingSink, *,
                     cited_facts: dict[str, list[dict[str, Any]]] | None = None) -> list[Candidate]:
    """One ranking record per card, with capability tiers and hardware fit attached."""
    from decision.retention import is_cite_only_restrictive

    tiers: dict[str, dict[str, str]] = {}
    fits: dict[str, dict[str, float]] = {}
    for edge in sink.edges:
        if edge["type"] == "HAS_CAPABILITY":
            props = edge.get("props") or {}
            if props.get("tier"):
                tiers.setdefault(edge["from"], {})[edge["to"]] = str(props["tier"])
        elif edge["type"] == "FITS_ON":
            # The capacity fit is meaningful even when there is no decode
            # speed (a non-token model, or a token model still missing
            # geometry): record the edge either way, with tps as None rather
            # than dropping the row. `--fits <device>` and the fit ranking
            # both need to see "this model fits" separately from "at this
            # speed" (MODEL-53).
            props = edge.get("props") or {}
            tps = props.get("fastest_predicted_decode_tps")
            fits.setdefault(edge["from"], {})[edge["to"]] = float(tps) if tps else None

    out = []
    for card in cards:
        ident = card.identity
        # Reviewed evidence takes precedence over the flat block for the same
        # benchmark: it is the same measurement, checked.
        scores = {k: float(v) for k, v in card.benchmarks.scores.items()
                  if isinstance(v, (int, float))}
        verified: set[str] = set()
        source = card.benchmarks.benchmark_source
        cited_benchmarks = ({key: {"status": "cited", "url": source} for key in scores}
                            if is_cite_only_restrictive(source) else {})
        by_benchmark: dict[str, list[tuple[Any, bool]]] = {}
        for record in card.benchmarks.evidence:
            by_benchmark.setdefault(record.benchmark_id, []).append(
                (record, is_cite_only_restrictive(record.source_url)))
        for benchmark_id, readings in by_benchmark.items():
            record, cited = reduce_readings(readings)
            scores[benchmark_id] = float(record.score)
            if cited:
                cited_benchmarks[benchmark_id] = {"status": "cited", "url": record.source_url}
            else:
                verified.add(benchmark_id)
                cited_benchmarks.pop(benchmark_id, None)
        out.append(Candidate(
            model_id=ident.model_id,
            display_name=ident.display_name or ident.model_id,
            provider=ident.provider_display or ident.provider or "",
            model_type=ident.model_type.value if ident.model_type else None,
            model_subtypes=[s.value for s in ident.model_subtypes] if ident.model_subtypes else [],
            benchmark_scores=scores,
            verified_benchmarks=verified,
            capability_tiers=tiers.get(ident.model_id, {}),
            cost_input=card.cost.input,
            context_window=card.modalities.text.context_window,
            open_weights=bool(card.licensing.open_weights),
            scores_as_of=str(card.benchmarks.benchmark_as_of or "") or None,
            fits=fits.get(ident.model_id, {}),
            rehost_of=rehost_of(card),
            total_parameters=card.architecture.total_parameters,
            active_parameters=card.architecture.active_parameters,
            release_date=str(ident.release_date or "").strip() or None,
            cited_facts=(cited_facts or {}).get(ident.model_id, []),
            cited_benchmarks=cited_benchmarks,
        ))
    return out


_EXPORTED_GUIDE_STATUSES = frozenset({"current", "stale"})


def authoring_guides_from_cards(cards: list[Any]) -> dict[str, dict[str, Any]]:
    """Card authoring guides as JSON, keyed by `model_id`.

    Cards with no guide are omitted — never an empty string, never invented
    text. The dump is what the card already holds (MODEL-8 sources and dates);
    this function does not generate claims. Build-time only: the Worker reads
    the map from `candidates.json` and must not import pydantic to do it.
    """
    out: dict[str, dict[str, Any]] = {}
    for card in cards:
        ident = getattr(card, "identity", None)
        model_id = getattr(ident, "model_id", None) if ident is not None else None
        if not model_id:
            continue
        guide = getattr(card, "authoring_guide", None)
        if guide is None:
            continue
        dump = getattr(guide, "model_dump", None)
        payload = dump(mode="json") if callable(dump) else None
        if isinstance(payload, dict) and payload.get("status") in _EXPORTED_GUIDE_STATUSES:
            out[str(model_id)] = payload
    return out


def write_export(out_dir: Any, cards: list[Any], sink: CollectingSink,
                 build_json: dict[str, Any], *,
                 cited_facts: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Emit the tables the browser needs, plus precomputed rankings."""
    import json
    from pathlib import Path

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    def dump(rel: str, payload: Any) -> None:
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")

    candidates = build_candidates(cards, sink, cited_facts=cited_facts)
    # Epoch AI's CC BY 4.0 asks for credit where its data is shown (MODEL-508).
    # Additive and absent when no score here came from Epoch, as `authoring_guides` was.
    credits = ([credit_record()] if any(
        is_epoch_url(record.source_url)
        for card in cards for record in card.benchmarks.evidence) else [])
    dump("profiles.json", {
        "build": build_json,
        "featured": list(FEATURED_PROFILES),
        "profiles": USE_CASE_PROFILES,
        "benchmark_ranges": {k: list(v) for k, v in BENCHMARK_RANGES.items()},
        "ranking_policy": RANKING_POLICY,
    })
    # `authoring_guides` is additive on this file (MODEL-81). Scoring rows stay
    # the shape they were; a consumer that does not read the new key is unchanged.
    # No `export_schema_version` bump: new optional map, not a widened field.
    dump("candidates.json", {
        "build": build_json,
        "count": len(candidates),
        "candidates": [c.to_json() for c in candidates],
        "authoring_guides": authoring_guides_from_cards(cards),
        **({"credits": credits} if credits else {}),
    })

    # The device vocabulary, without the 7 MB of FITS_ON edges that the graph
    # view carries. `offline rank --fits` refuses an unknown device id rather
    # than answering "nothing fits your GPU", because those are different
    # answers and a caller would act on them differently. The rank Worker
    # (MODEL-68) has to make the same distinction and cannot afford the graph
    # view per request, so the ids ship on their own. Additive: no consumer
    # pinning `export_schema_version` mis-parses a new file.
    devices = sorted(
        (props for (label, _id), props in sink.nodes.items() if label == "Hardware"),
        key=lambda d: str(d.get("id", "")),
    )
    dump("hardware.json", {
        "build": build_json,
        "count": len(devices),
        "hardware": devices,
    })

    precomputed = {}
    for key in FEATURED_PROFILES:
        precomputed[key] = rank_report(
            candidates, key, limit=25,
            min_benchmark_coverage=WIZARD_BENCHMARK_COVERAGE,
        )
    dump("rankings.json", {"schema_version": "2.0", "build": build_json, "rankings": precomputed,
                            **({"credits": credits} if credits else {})})

    return {
        "candidates": len(candidates),
        "hardware": len(devices),
        "profiles": len(USE_CASE_PROFILES),
        "featured": len(FEATURED_PROFILES),
        "precomputed": {k: len(v["ranked"]) for k, v in precomputed.items()},
    }

