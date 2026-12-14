"""Rank models against a use-case profile, without a database.

Backward-compatible facade over ``api.ranking.report`` (runtime scorer) and
``api.ranking.export`` (offline candidate builder/exporter), plus the
standalone report CLI ``main()``.
"""

from __future__ import annotations

import sys
import types

from api.ranking import export as _export
from api.ranking import report as _report
from api.ranking.engine import (  # noqa: F401
    BENCHMARK_RANGES,
    RANKING_POLICY,
    USE_CASE_PROFILES,
    WIZARD_BENCHMARK_COVERAGE,
    _benchmark_evidence,
    _ranking_status,
    _tier_points,
    _tier_rank,
    ranking_policy,
)
from api.ranking.export import (  # noqa: F401
    _EXPORTED_GUIDE_STATUSES,
    authoring_guides_from_cards,
    build_candidates,
    write_export,
)
from api.ranking.report import (  # noqa: F401
    FEATURED_PROFILES,
    UNRANKED_CANDIDATES_CAP,
    UNRANKED_REASONS,
    Candidate,
    _ORDERABLE_DATE,
    _basis,
    _matches_profile_type,
    _score_with_total,
    _unranked_reason,
    format_report,
    rank,
    rank_report,
    reduce_readings,
    rehost_of,
    score,
    unranked_candidates,
)


def main() -> None:
    """Report CLI, usable without changes to the legacy list-only CLI."""
    import argparse
    import json
    from pathlib import Path
    from schema.card import ModelCard
    from schema.graph import derive_graph
    from pipeline.load import load_models

    parser = argparse.ArgumentParser(description="Rank models with explicit incomplete evidence.")
    parser.add_argument("profile", choices=sorted(USE_CASE_PROFILES))
    parser.add_argument("--limit", type=int, default=10, help="Maximum ranked rows; all unranked models remain visible.")
    parser.add_argument("--json", action="store_true", help="Emit the version 2 ranking report.")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be nonnegative")
    root = Path(__file__).resolve().parents[1]
    models = load_models(root)
    cards = [ModelCard.from_yaml_file(model.path) for model in models]
    candidates = build_candidates(
        cards, derive_graph(cards),
        cited_facts={model.model_id: model.cited_facts for model in models if model.cited_facts},
    )
    report = rank_report(candidates, args.profile, args.limit)
    if args.json:
        print(json.dumps({"schema_version": "2.0", **report}, indent=2))
    else:
        print(format_report(report))


if __name__ == "__main__":
    main()


class _RankingFacade(types.ModuleType):
    def __getattr__(self, name: str):
        if hasattr(_report, name):
            return getattr(_report, name)
        return getattr(_export, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name not in {"_report", "_export", "main"}:
            if hasattr(_report, name):
                setattr(_report, name, value)
            if hasattr(_export, name):
                setattr(_export, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name not in {"_report", "_export", "main"}:
            if hasattr(_report, name):
                delattr(_report, name)
            if hasattr(_export, name):
                delattr(_export, name)


sys.modules[__name__].__class__ = _RankingFacade
