"""Web leaderboard projectors (FrontierCode, OSWorld, Scale HLE, FinBenchmark)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from scripts import model_160_evidence as readers

def _project_frontiercode(body: bytes, *, url: str, page_ref: str,
                          observed_at: str) -> bytes:
    board = json.loads(body)["v1_1"]
    rows = []
    for model, efforts in board["data"].items():
        for effort, datasets in efforts.items():
            result = datasets.get("main")
            if not result:
                continue
            rows.append({
                "model": model,
                "reasoning_effort": None if effort == "none" else effort,
                "score": f"{result['new_score'] * 100}%",
                "pass_rate": f"{result['correct'] * 100}%",
                "agent": board.get("harness", {}).get(model),
            })
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="v1_1.data.<model>.<effort>.main from the board JSON")


def _project_osworld(body: bytes, *, url: str, page_ref: str,
                     observed_at: str) -> bytes:
    payload = json.loads(body)
    rows = [{
        "model": row["model"],
        "reasoning_effort": row.get("reasoning"),
        "version": row.get("releaseVersion"),
        "binary_reward": f"{row['binaryAccuracy']}%",
        "partial_reward": f"{row['partialScore']}%",
    } for row in payload["results"] if row.get("official")]
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="official results from official-results.json")


def _project_scale_hle(html: str, *, url: str, page_ref: str,
                       observed_at: str) -> bytes:
    payload = readers._rsc_payload(html)
    rows: list[dict[str, Any]] | None = None
    position = 0
    while True:
        try:
            start = payload.index('"entries":', position) + len('"entries":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if isinstance(value, list) and value and {"model", "score"} <= set(value[0]):
            rows = value
            break
        position = start + 1
    if rows is None:
        raise ValueError("Scale HLE: entries not found in React payload")
    projected = [{"model": row["model"].strip(), "accuracy": row["score"]} for row in rows]
    return readers.document(projected, url=url, page_ref=page_ref, read_date=observed_at,
                            note="entries from the page's React payload; score as accuracy")


#: MathArena's research-maths boards, the Overall table of each (MODEL-233). The


def _project_finbenchmark(html: str, *, url: str, page_ref: str,
                          observed_at: str) -> bytes:
    """Finance Benchmark v2 rows from the page's React payload (MODEL-232).

    The page carries one ``rows`` list of run records. Only ``task_set_version``
    v2 rows are kept: v2.1 and v3 results are different task sets, not newer v2
    readings. ``pass_at_1`` is a fraction on the page and percent on the cards.
    """
    payload = readers._rsc_payload(html)
    lists: list[list[Mapping[str, Any]]] = []
    position = 0
    while True:
        try:
            start = payload.index('"rows":', position) + len('"rows":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if (isinstance(value, list) and value and isinstance(value[0], Mapping)
                and {"model_name", "provider", "task_set_version", "pass_at_1"} <= set(value[0])):
            lists.append(value)
        position = start + 1
    if len(lists) != 1:
        raise ValueError(f"Finance Benchmark: expected one run-record list, got {len(lists)}")
    rows = [{
        "model": f"{row['provider']}/{row['model_name']}",
        "pass_at_1": round(float(row["pass_at_1"]) * 100, 4),
        "date": str(row["completed_at"]).split("T", 1)[0],
        "harness": f"finance-benchmark {row['harness_version']}",
        "task_set_version": row["task_set_version"],
    } for row in lists[0] if row["task_set_version"] == "v2" and row["pass_at_1"] is not None]
    if not rows:
        raise ValueError("Finance Benchmark: no v2 rows in the run-record list")
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="task_set_version v2 rows from the page's React payload; "
                                 "provider/model_name as model; pass_at_1 as percent; "
                                 "harness_version as the finance-benchmark harness")
