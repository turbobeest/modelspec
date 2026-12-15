"""Open LLM Leaderboard projection helpers shared by ``pipeline.accuracy`` and ``scripts/migrate_oll_evidence.py``."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from statistics import mean
from typing import Any

READ_DATE = date(2026, 9, 25)

DATASETS = {
    "v1": ("open-llm-leaderboard-old/results", "23474373f8874f9057d23b97e5a41e911d2721c5"),
    "v2": ("open-llm-leaderboard/results", "aa81ecc38fdc5708254b833923368970efdf5ef5"),
}

V1_METRICS = {
    "arc_challenge": ("harness|arc:challenge|25", "acc_norm"),
    "gsm8k": ("harness|gsm8k|5", "acc"),
    "hellaswag": ("harness|hellaswag|10", "acc_norm"),
    "truthfulqa": ("harness|truthfulqa:mc|0", "mc2"),
    "winogrande": ("harness|winogrande|5", "acc"),
}

def _percent(value: Any) -> float:
    return 100.0 * float(value)

def extract_v1_scores(result: dict[str, Any], path: str) -> tuple[str, date, dict[str, float]]:
    """Return the evaluated identity, date and OLL v1 metrics from one result file."""
    identity = str((result.get("config_general") or {}).get("model_name") or "")
    match = re.search(r"/results_(\d{4}-\d{2}-\d{2})T", "/" + path)
    if not identity or match is None:
        raise ValueError(f"not an OLL v1 result file: {path}")
    rows = result.get("results") or {}
    scores: dict[str, float] = {}
    for benchmark_id, (task, metric) in V1_METRICS.items():
        if metric in (rows.get(task) or {}):
            scores[benchmark_id] = _percent(rows[task][metric])
    prefix = "harness|hendrycksTest-"
    for task, metrics in rows.items():
        if task.startswith(prefix) and "|" in task[len(prefix):] and "acc" in metrics:
            subject = task[len(prefix):].split("|", 1)[0]
            scores[f"mmlu_{subject}"] = _percent(metrics["acc"])
    return identity, date.fromisoformat(match.group(1)), scores

def extract_v2_scores(result: dict[str, Any], path: str) -> tuple[str, date, dict[str, float]]:
    """Return the evaluated identity, date and canonical OLL v2 metrics."""
    model_args = str((result.get("config") or {}).get("model_args") or "")
    match = re.search(r"(?:^|,)pretrained=([^,]+)", model_args)
    if match is None or result.get("date") is None:
        raise ValueError(f"not an OLL v2 result file: {path}")
    identity = match.group(1)
    evaluated = datetime.fromtimestamp(float(result["date"]), UTC).date()
    rows = result.get("results") or {}

    def values(prefix: str, metric: str) -> list[float]:
        return [float(row[metric]) for task, row in rows.items()
                if task.startswith(prefix) and metric in row]

    scores: dict[str, float] = {}
    strict = rows.get("leaderboard_ifeval") or {}
    if all(key in strict for key in (
        "prompt_level_strict_acc,none", "inst_level_strict_acc,none"
    )):
        scores["ifeval"] = _percent(mean([
            strict["prompt_level_strict_acc,none"],
            strict["inst_level_strict_acc,none"],
        ]))
    for benchmark_id, prefix in (("bbh", "leaderboard_bbh_"),
                                 ("musr", "leaderboard_musr_")):
        found = values(prefix, "acc_norm,none")
        if found:
            scores[benchmark_id] = _percent(mean(found))
    direct = {
        "math_lvl5": ("leaderboard_math_hard", "exact_match,none"),
        "gpqa_pooled": ("leaderboard_gpqa", "acc_norm,none"),
        "mmlu_pro": ("leaderboard_mmlu_pro", "acc,none"),
    }
    for benchmark_id, (task, metric) in direct.items():
        if metric in (rows.get(task) or {}):
            scores[benchmark_id] = _percent(rows[task][metric])
    return identity, evaluated, scores

def project_result(identity: str, evaluated: date, scores: dict[str, float], *,
                source_url: str, raw_ref: str) -> bytes:
    row = {"model": identity, "date": evaluated.isoformat(),
           **{key: f"{value}%" for key, value in scores.items()}}
    payload = {
        "source_url": source_url,
        "read_date": READ_DATE.isoformat(),
        "provenance": {
            "fetched_copy": raw_ref,
            "projection": "OLL result metrics converted from fractions to percent; aggregates are arithmetic means of the published subtasks",
        },
        "rows": [row],
    }
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
