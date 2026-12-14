"""Arena leaderboard collection adapter (Hugging Face parquet dataset)."""

from __future__ import annotations

from collections.abc import Callable

from decision.sources import CopyStore
from scripts import model_160_evidence as readers

from ..models import ARENA_BOARDS, BoardReading, RowFailure
from ..transport import _reading_from_projection, _reason


def _arena_source_id(config: str) -> str:
    if config == "webdev":
        return "model-143-evidence-arena-webdev-json"
    return readers.arena_source(config)


def collect_arena_readings(
    *,
    observed_at: str,
    store: CopyStore,
    revision: str,
    arena_complete: bool,
    fetch_arena_fn: Callable[[str], bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch and project every Arena config at one dataset revision."""
    kept: dict[str, tuple[bytes, str, str]] = {}
    missed: list[RowFailure] = []
    for config in sorted({config for config, _ in ARENA_BOARDS.values()}):
        fetch_url = readers.arena_parquet_url(config, revision)
        try:
            raw = fetch_arena_fn(fetch_url)
            raw_ref = store.put(raw, source_url=fetch_url)
        except Exception as exc:
            missed.append(RowFailure("*", f"arena:{config}", fetch_url, _reason(exc)))
            continue
        kept[config] = (raw, raw_ref, fetch_url)

    if arena_complete and missed:
        missing = ", ".join(sorted(row.benchmark.removeprefix("arena:") for row in missed))
        detail = "; ".join(row.reason for row in missed)
        return [], [RowFailure(
            "*", "arena", readers.ARENA_DATASET_API,
            f"config fallback: revision {revision} is missing {missing}; "
            f"no Arena rows written ({detail})",
        )]

    produced: list[BoardReading] = []
    project_errors: list[RowFailure] = []
    for config, (raw, raw_ref, fetch_url) in kept.items():
        produced_here: list[BoardReading] = []
        error: RowFailure | None = None
        for benchmark, (cfg, category) in ARENA_BOARDS.items():
            if cfg != config:
                continue
            try:
                projected = readers.project_arena(
                    raw, config, category, url=fetch_url, page_ref=raw_ref,
                    read_date=observed_at,
                )
                produced_here.append(_reading_from_projection(
                    key=f"arena:{benchmark}",
                    source_id=_arena_source_id(config),
                    benchmarks=(benchmark,), source_url=fetch_url, projected=projected,
                    observed_at=observed_at, value_field="rating", store=store,
                    card_urls=("https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset",),
                ))
            except Exception as exc:
                error = RowFailure("*", f"arena:{config}", fetch_url, _reason(exc))
                break
        if error is None:
            produced.extend(produced_here)
        else:
            project_errors.append(error)
    return produced, [*missed, *project_errors]
