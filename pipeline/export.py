"""Turn the cards, the benchmark pages and the eligibility report into JSON.

One export feeds every consumer: the static pages for both sites and, later,
the CLI snapshot and the recommender. Producing it once means the site and the
CLI can never disagree about what the data says.

Every export carries the build date, the commit it came from, and
`export_schema_version` so a published page is traceable to a revision and a
consumer can tell when the JSON *shape* changed. That field is not the CLI
`--json` envelope (`schema_version` "1.0") and not the ranking-report document
(`rankings.json` top-level `schema_version` "2.0").
"""

from __future__ import annotations

import json
import sys
import types
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from decision import build_info as _build_info
from decision.build_info import (
    EXPORT_SCHEMA_VERSION,
    Build,
    _commit,
    build_day,
    make_build,
)
from decision.credit import credit_for
from decision.owner_ruling import has_internal, served_fact
from pipeline.load import REPO_ROOT, Benchmark, Catalogue, Model
from schema.benchmark import INTERNAL_PAGE_KEYS
from schema.card import applicability_block


#: What an evidence record says about its own score beyond the date and source.
#: A flat card score says none of it, so these are null on its row, not absent.
_EVIDENCE_ROW_KEYS = ("unit", "date_type", "source_kind", "model_id_as_evaluated",
                      "benchmark_version", "configuration", "verified_at")


def _coverage_row(model: Model, score: float, as_of: Any, source: Any,
                  attribution: str, record: dict[str, Any]) -> dict[str, Any]:
    row = {
        "model_id": model.model_id,
        "display_name": model.display_name,
        "provider": model.provider,
        "provider_display": model.provider_display,
        "score": score,
        "as_of": as_of,
        "source": source,
        "attribution": attribution,
        "release_date": str(model.front.get("release_date") or "") or None,
        **{key: record.get(key) for key in _EVIDENCE_ROW_KEYS},
    }
    # Where a licence asks for credit (Epoch AI, CC BY 4.0), the row carries it
    # (MODEL-508). Absent for every other source, so those rows are unchanged.
    credit = credit_for(source)
    if credit is not None:
        row["credit"] = credit
    return row


def models_by_benchmark(models: list[Model],
                        benchmarks: list[Benchmark]) -> dict[str, list[dict[str, Any]]]:
    """Which models report each benchmark, derived from the cards, best first.

    Never authored on the benchmark page. Every row carries its own date and
    attribution, so a reader can see how old a number is and who stands behind
    it rather than being shown a bare figure.

    A reviewed evidence record is `verified` and dated by its own
    `evidence_date`. A card can hold several for one benchmark (a provider's
    claim beside an independent run), and each is its own row. A flat card
    score is `unverified-legacy`, dated by the card's one collection date, and
    is dropped where the same card has evidence for that benchmark: it is the
    same measurement, checked. The ranking engine applies the same precedence.
    """
    index: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for model in models:
        for record in model.evidence:
            cited = record in model.cited_evidence
            row = _coverage_row(
                model, record["score"], record.get("evidence_date"),
                record.get("source_url"), "unverified-legacy" if cited else "verified", record)
            if cited:
                row["citation"] = {"status": "cited", "url": record["source_url"]}
            index[str(record["benchmark_id"])].append(row)
        reviewed = {str(record["benchmark_id"]) for record in model.evidence}
        for key, value in model.scores.items():
            if key not in reviewed:
                row = _coverage_row(
                    model, value, model.scores_as_of, model.scores_source,
                    "unverified-legacy", {})
                if model.scores_citation:
                    row["citation"] = model.scores_citation
                index[key].append(row)
    ascending = {b.benchmark_id for b in benchmarks if b.lower_is_better}
    for key, rows in index.items():
        sign = 1.0 if key in ascending else -1.0
        rows.sort(key=lambda r: (sign * float(r["score"]), r["display_name"].lower()))
    return dict(index)


def models_reporting(rows: list[dict[str, Any]]) -> int:
    """Distinct models in one benchmark's coverage; one model can hold several rows."""
    return len({row["model_id"] for row in rows})


def model_summary(model: Model) -> dict[str, Any]:
    front = model.front
    return {
        "model_id": model.model_id,
        "display_name": model.display_name,
        "provider": model.provider,
        "provider_display": model.provider_display,
        "family": front.get("family"),
        "status": front.get("status"),
        "model_type": front.get("model_type"),
        "release_date": str(front.get("release_date") or "") or None,
        "score_count": len(model.scores),
        "scores_as_of": model.scores_as_of,
    }


def benchmark_summary(bench: Benchmark, catalogue: Catalogue, covered: int) -> dict[str, Any]:
    disposition = catalogue.for_benchmark(bench.benchmark_id)
    return {
        "id": bench.benchmark_id,
        "name": bench.name,
        "category": bench.category,
        "summary": bench.summary,
        "aliases": bench.aliases,
        "disposition": disposition.status,
        "canonical_id": disposition.canonical_id,
        "reasons": list(disposition.reasons),
        "models_covered": covered,
    }


#: Every part is published in the modelspec.dev tree. benchgraph.dev only
#: redirects, so there is one copy of the export.
PARTS_ALL = ("index", "models", "catalogue", "benchmarks")


def _fact_identity(fact: dict[str, Any]) -> str:
    """A fact's identity in its served form, so a ruled card fact meets its cited copy."""
    return json.dumps({key: value for key, value in served_fact(fact).items()
                       if key not in {"verification", "citation"}}, sort_keys=True, default=str)


def write(out_dir: Path, models: list[Model], benchmarks: list[Benchmark],
          catalogue: Catalogue, build: Build,
          parts: tuple[str, ...] = PARTS_ALL) -> dict[str, int]:
    """Write the export tree. Returns counts for the run summary."""
    out_dir.mkdir(parents=True, exist_ok=True)
    coverage = models_by_benchmark(models, benchmarks)

    def dump(rel: str, payload: Any) -> None:
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=1, sort_keys=True, default=str), encoding="utf-8")

    dump("build.json", build.to_json())

    if "models" in parts:
      for model in models:
        card = model.front
        if model.cited_facts:
            cited_by_identity = {_fact_identity(fact): fact for fact in model.cited_facts}
            card = {**card, "facts": [cited_by_identity.get(_fact_identity(fact), fact)
                                     for fact in card.get("facts") or []]}
        if model.withheld_facets or any(has_internal(f) for f in card.get("facts") or []):
            # MODEL-551: a fact whose owner ruling does not stand is kept out, and a ruled
            # fact (or one a quarantine clearing made, MODEL-552) is published in the
            # snapshot's served form (``served_fact``).
            cited_by_identity = {_fact_identity(fact): fact for fact in model.cited_facts}
            facts = [f for f in card.get("facts") or []
                     if f.get("facet") not in model.withheld_facets]
            card = {**card, "facts": [cited_by_identity.get(_fact_identity(f), served_fact(f))
                                      for f in facts]}
        if model.cited_evidence:
            card = {**card, "benchmarks": {**card["benchmarks"], "evidence": [
                {**record, "citation": {"status": "cited", "url": record["source_url"]}}
                if record in model.cited_evidence else record
                for record in card["benchmarks"]["evidence"]
            ]}}
        if any(isinstance(r, dict) and "baseline" in r for r in model.evidence):
            # MODEL-537: the baseline is internal. Stripped after the cited mapping above, which
            # compares whole records, so a cite-only row keeps its citation marker.
            card = {**card, "benchmarks": {**card["benchmarks"], "evidence": [
                {k: v for k, v in r.items() if k != "baseline"} if isinstance(r, dict) else r
                for r in card["benchmarks"]["evidence"]]}}
        if any(isinstance(r, dict) and "derivation" in r
               for r in (card.get("benchmarks") or {}).get("evidence") or []):
            # The reading's cited-change derivation is internal; stripped after the cited
            # mapping above.
            card = {**card, "benchmarks": {**card["benchmarks"], "evidence": [
                {k: v for k, v in r.items() if k != "derivation"} if isinstance(r, dict) else r
                for r in card["benchmarks"]["evidence"]
            ]}}
        if model.scores_citation:
            card = {**card, "benchmarks": {**card["benchmarks"], "scores_citation": model.scores_citation}}
        dump(f"models/{model.model_id}.json", {
            "build": build.to_json(),
            "card": card,
            "body": model.body,
            **({"cited_facts": model.cited_facts} if model.cited_facts else {}),
            # MODEL-97. Derived from the card's class, never stored on it, so
            # no applicability field is written into the card. A consumer
            # that ignores this key reads exactly what it read before; one
            # that reads it can tell a null nobody has researched from a null
            # this class can never have.
            "applicability": applicability_block(
                model.front.get("model_type"), model.front.get("model_subtypes") or (),
                card=model.front),
        })

    if "benchmarks" in parts:
      for bench in benchmarks:
        disposition = catalogue.for_benchmark(bench.benchmark_id)
        dump(f"benchmarks/{bench.benchmark_id}.json", {
            "build": build.to_json(),
            "page": {k: v for k, v in bench.front.items() if k not in INTERNAL_PAGE_KEYS},
            "body": bench.body,
            "disposition": {
                "status": disposition.status,
                "canonical_id": disposition.canonical_id,
                "reasons": list(disposition.reasons),
                "verified_results": list(disposition.verified_results),
                **({"cited_results": list(disposition.cited_results)}
                   if disposition.cited_results else {}),
            },
            "models_covered": coverage.get(bench.benchmark_id, []),
        })

    if "index" in parts:
        dump("index.json", {
            "build": build.to_json(),
            "count": len(models),
            "models": [model_summary(m) for m in models],
        })

    catalogue_rows = [
        benchmark_summary(b, catalogue, models_reporting(coverage.get(b.benchmark_id, [])))
        for b in benchmarks
    ]
    by_status: dict[str, list[str]] = defaultdict(list)
    for row in catalogue_rows:
        by_status[str(row["disposition"])].append(str(row["id"]))
    if "catalogue" in parts:
      dump("catalogue.json", {
        "build": build.to_json(),
        "eligibility_as_of": catalogue.as_of.isoformat(),
        "active_ids": catalogue.active_ids,
        "counts": {k: len(v) for k, v in sorted(by_status.items())},
        "benchmarks": catalogue_rows,
    })

    return {
        "models": len(models),
        "benchmarks": len(benchmarks),
        "active": len(catalogue.active_ids),
        "score_keys": len(coverage),
    }


_BUILD_INFO_ATTRS = frozenset({
    "Build", "EXPORT_SCHEMA_VERSION", "_commit", "build_day", "date", "make_build",
})


class _ExportFacade(types.ModuleType):
    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if name in _BUILD_INFO_ATTRS:
            setattr(_build_info, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name in _BUILD_INFO_ATTRS and hasattr(_build_info, name):
            delattr(_build_info, name)


sys.modules[__name__].__class__ = _ExportFacade
