"""Reference board and card-matching helpers shared by ``pipeline.accuracy`` and ``scripts/premier_slice1.py``."""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from api.classes import class_for_model_type
from decision.log_segments import read_log
from decision.model import value_hash, verification_row_counts
from decision.registry import default as default_registry

EXIT_CITE_ONLY = 2

def require_inputs(directory: Path, names: Iterable[str]) -> None:
    """Exit 2 with one message if any named input file is missing."""
    for name in sorted(set(names)):
        if not (Path(directory) / name).is_file():
            sys.stderr.write(
                f"premier input {name} is cite-only: "
                "re-read the board in memory at regeneration time\n"
            )
            raise SystemExit(EXIT_CITE_ONLY)

ROOT = Path(__file__).resolve().parents[1]

INPUTS = ROOT / "premier" / "inputs"

READ_DATE = "2026-09-24"

MAJOR_PLATFORMS = (
    "aws_bedrock",
    "azure_ai_foundry",
    "google_vertex_ai",
    "groq",
    "together_ai",
    "fireworks_ai",
    "replicate",
    "deepinfra",
    "cerebras",
    "sambanova",
    "nvidia_nim",
)

APPROVED_LINEUP_MINIMUM_ROWS = 1

STRICT_CLAUSE1_ROWS = 11

STRICT_BOARD_ROWS = False

EFFORT = {
    "max",
    "xhigh",
    "x-high",
    "high",
    "medium",
    "low",
    "none",
    "promax",
    "minimal",
    "thinking",
    "non-thinking",
    "nonthinking",
}

_NON_SLUG = re.compile(r"[^a-z0-9]+")

_DATE_TOKEN = re.compile(r"20\d{6}")

def slug(name: str, *, strip: bool) -> str:
    """Fold a leaderboard name or a card name onto one key."""
    text = (name or "").lower().strip()
    if "/" in text and "://" not in text:
        text = text.rsplit("/", 1)[-1]
    text = text.replace("+", " plus ")
    text = text.replace(".", " ")
    text = re.sub(r"\([^)]*\)", " ", text)
    parts = [p for p in _NON_SLUG.sub(" ", text).split() if p]
    if strip:
        while parts and parts[-1] in EFFORT:
            parts.pop()
        while parts and _DATE_TOKEN.fullmatch(parts[-1]):
            parts.pop()
        while (
            len(parts) >= 3
            and re.fullmatch(r"20\d{2}", parts[-3])
            and re.fullmatch(r"\d{2}", parts[-2])
            and re.fullmatch(r"\d{2}", parts[-1])
        ):
            parts = parts[:-3]
    return "-".join(parts)

def _load_json(name: str) -> dict:
    require_inputs(INPUTS, [name])
    return json.loads((INPUTS / name).read_text())

def _rows_from_csv(name: str) -> list[dict]:
    require_inputs(INPUTS, [name])
    with (INPUTS / name).open(newline="") as handle:
        return list(csv.DictReader(handle))

def leaderboards() -> list[dict]:
    """One ranking table per board. Higher score is better on every board."""
    boards: list[dict] = []

    swe = _load_json("swebench-verified.json")
    boards.append(
        {
            "id": "swe-bench-verified-bash",
            "domain": "software-engineering",
            "url": swe["source_url"],
            "family": "generation",
            "rows": [
                {
                    "name": row["model_display"] or row["name"],
                    "score": row["resolved"],
                    "date": row["date"],
                    "org": row.get("model_org") or "",
                }
                for row in swe["rows"]
                if row.get("agent") == "mini-SWE-agent" and row.get("resolved") is not None
            ],
        }
    )

    pro = _load_json("swebench-pro.json")
    boards.append(
        {
            "id": "swe-bench-pro",
            "domain": "software-engineering",
            "url": pro["source_url"],
            "family": "generation",
            "rows": [
                {
                    "name": row["model"],
                    "score": row["resolve_rate"],
                    "date": READ_DATE,
                    "org": "",
                }
                for row in pro["rows"]
            ],
        }
    )

    terminal = _load_json("terminal-bench-4.0.json")
    boards.append(
        {
            "id": "terminal-bench-4.0",
            "domain": "software-engineering",
            "url": "https://www.tbench.ai/",
            "family": "generation",
            "rows": [
                {
                    "name": row["model"],
                    "score": row["accuracy"],
                    "date": row["date"],
                    "org": row.get("model_org") or "",
                }
                for row in terminal["rows"]
            ],
        }
    )

    epoch_swe = _rows_from_csv("epoch-swe_bench_verified.csv")
    boards.append(
        {
            "id": "epoch-swe-bench-verified",
            "domain": "software-engineering",
            "url": "https://epoch.ai/benchmarks/use-this-data",
            "family": "generation",
            "rows": [
                {
                    "name": row["Model version"],
                    "score": float(row["mean_score"]),
                    "date": READ_DATE,
                    "org": row.get("Organization") or "",
                }
                for row in epoch_swe
                if row.get("mean_score")
            ],
        }
    )

    for config, domain in (
        ("text", "chat-or-preference"),
        ("webdev", "software-engineering"),
        ("vision", "vision"),
    ):
        arena = _load_json(f"arena-{config}.json")
        boards.append(
            {
                "id": f"arena-{config}",
                "domain": domain,
                "url": arena["source_url"],
                "family": "generation",
                "rows": [
                    {
                        "name": row["model_name"],
                        "score": row["rating"],
                        "date": row["leaderboard_publish_date"],
                        "org": row.get("organization") or "",
                    }
                    for row in arena["rows"]
                ],
            }
        )

    matharena = _load_json("matharena-expected.json")
    boards.append(
        {
            "id": "matharena-expected",
            "domain": "reasoning-and-maths",
            "url": matharena["source_url"],
            "family": "generation",
            "rows": [
                {
                    "name": row["name"],
                    "score": row["capability"],
                    "date": READ_DATE,
                    "org": row.get("creator") or "",
                }
                for row in matharena["rows"]
            ],
        }
    )

    for filename, board_id in (
        ("epoch-frontiermath_tiers_1_3_v2.csv", "epoch-frontiermath-tiers-1-3-v2"),
        ("epoch-gpqa_diamond.csv", "epoch-gpqa-diamond"),
    ):
        boards.append(
            {
                "id": board_id,
                "domain": "reasoning-and-maths",
                "url": "https://epoch.ai/benchmarks/use-this-data",
                "family": "generation",
                "rows": [
                    {
                        "name": row["Model version"],
                        "score": float(row["mean_score"]),
                        "date": READ_DATE,
                        "org": row.get("Organization") or "",
                    }
                    for row in _rows_from_csv(filename)
                    if row.get("mean_score")
                ],
            }
        )

    hle = _load_json("scale-hle.json")
    boards.append(
        {
            "id": "scale-hle",
            "domain": "reasoning-and-maths",
            "url": hle["source_url"],
            "family": "generation",
            "rows": [
                {
                    "name": row["model"],
                    "score": row["accuracy"],
                    "date": READ_DATE,
                    "org": "",
                }
                for row in hle["rows"]
            ],
        }
    )

    for filename, board_id, kind in (
        ("mteb-eng-v2.json", "mteb-eng-v2", "embedding"),
        ("mteb-multilingual-v2.json", "mteb-multilingual-v2", "embedding"),
        ("mteb-eng-v2.json", "mteb-eng-v2-rerank", "rerank"),
        ("mteb-multilingual-v2.json", "mteb-multilingual-v2-rerank", "rerank"),
    ):
        table = _load_json(filename)
        if kind == "embedding":
            source_rows = [row for row in table["rows"] if row.get("model_type") != "cross-encoder"]
            score_of = lambda row: row.get("mean_task")  # noqa: E731
        else:
            source_rows = [
                row
                for row in table["rows"]
                if row.get("model_type") == "cross-encoder" and row.get("reranking") is not None
            ]
            score_of = lambda row: row.get("reranking")  # noqa: E731
        boards.append(
            {
                "id": board_id,
                "domain": "retrieval-and-embedding",
                "url": table["api"],
                "family": kind,
                "rows": [
                    {
                        "name": row["name"],
                        "score": score_of(row),
                        "date": READ_DATE,
                        "org": "",
                    }
                    for row in source_rows
                    if score_of(row) is not None
                ],
            }
        )
    return boards

def clause1_minimum_rows() -> int:
    """Rows clause 1 requires before a board admits its top 10."""
    if STRICT_BOARD_ROWS:
        return STRICT_CLAUSE1_ROWS
    return APPROVED_LINEUP_MINIMUM_ROWS

def rank_board(board: dict, *, minimum_rows: int | None = None) -> list[dict]:
    """Best score per model identity, then a rank. Ties at the cutoff all count."""
    if minimum_rows is None:
        minimum_rows = clause1_minimum_rows()
    best: dict[str, dict] = {}
    direction = -1 if board.get("direction") == "lower_is_better" else 1
    for row in board["rows"]:
        key = row.get("model_id") or slug(row["name"], strip=True)
        if not key or row["score"] is None:
            continue
        current = best.get(key)
        if current is None or direction * row["score"] > direction * current["score"]:
            best[key] = {
                "slug": key,
                "name": row["name"],
                "score": row["score"],
                "date": row["date"] or READ_DATE,
                "org": row["org"],
            }
            for field in ("model_id", "url"):
                if field in row:
                    best[key][field] = row[field]
    ordered = sorted(best.values(), key=lambda item: (-direction * item["score"], item["slug"]))
    if not ordered:
        return []
    admits = len(ordered) >= minimum_rows
    cutoff = ordered[min(9, len(ordered) - 1)]["score"] if admits else None
    ranked = []
    for index, item in enumerate(ordered, start=1):
        item = dict(item)
        item["rank"] = index
        # A tie with the 10th score stays in. Below minimum_rows, nobody is in.
        item["top10"] = admits and direction * item["score"] >= direction * cutoff
        item["board"] = board["id"]
        item["domain"] = board["domain"]
        item["url"] = item.get("url", board["url"])
        ranked.append(item)
    return ranked

def load_cards(root: Path = ROOT, *, private: bool = False) -> dict[str, dict]:
    cards: dict[str, dict] = {}
    verifications = _verification_index(root, private=private)
    guaranteed = {
        facet.id
        for facet in default_registry().facets()
        if facet.subject == "model"
        and facet.tier == "guaranteed"
        and facet.computed_by is None
    }
    for path in sorted((root / "models").glob("*/*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if not text.startswith("---"):
            continue
        frontmatter = text.split("---", 2)[1]

        def scalar(name: str) -> str:
            match = re.search(rf"(?m)^{re.escape(name)}:\s*['\"]?([^\n'\"]*)", frontmatter)
            return match.group(1).strip() if match else ""

        data = yaml.safe_load(frontmatter)
        model_id = scalar("model_id")
        if not model_id:
            continue
        platforms = []
        availability = frontmatter.partition("\navailability:")[2].partition("\nbenchmarks:")[0]
        primary = re.search(
            r"(?ms)^  primary_provider:\n(.*?)(?=^  [a-z][a-z0-9_]*:|\Z)", availability
        )
        if primary and re.search(
            r"(?m)^    (?:api_endpoint|model_id_on_platform):\s*\S+", primary.group(1)
        ):
            platforms.append("lab_api")
        for name in MAJOR_PLATFORMS:
            entry = re.search(
                rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9_]*:|\Z)",
                availability,
            )
            if entry and re.search(r"(?m)^    available:\s*true\s*$", entry.group(1)):
                platforms.append(name)
        open_match = re.search(
            r"(?ms)^licensing:\n.*?^  open_weights:\s*(true|false)\s*$", frontmatter
        )
        release = scalar("release_date")[:10]
        retirement = scalar("retirement_date") or scalar("deprecation_date") or None
        model_type = scalar("model_type")
        verified_facets = {
            str(fact["facet"])
            for fact in data.get("facts") or []
            if fact.get("facet")
            and fact.get("sources")
            and (
                verification := verifications.get(
                    (
                        "fact",
                        f"{model_id}#{fact['facet']}",
                        value_hash(fact.get("value")),
                    )
                )
            )
            and verification["outcome"] == "verified"
        }
        cards[model_id] = {
            "model_id": model_id,
            "display_name": scalar("display_name"),
            "provider": scalar("provider"),
            "status": scalar("status"),
            "model_type": model_type,
            "class_id": class_for_model_type(model_type) or "",
            "open_weights": bool(open_match and open_match.group(1) == "true"),
            "release_date": release,
            "retirement_date": str(retirement)[:10] if retirement else None,
            "platforms": platforms,
            "guaranteed_facts_verified": guaranteed <= verified_facets,
            "path": str(path.relative_to(root)),
        }
    return cards

def _verification_index(root: Path = ROOT, *,
                        private: bool = False) -> dict[tuple[str, str, str], dict]:
    """Latest counting verification for each exact record value."""
    latest: dict[tuple[str, str, str], tuple[str, int, dict]] = {}
    for line_number, row in _counting_rows(root, private=private):
        target = row["target"]
        key = (str(target["kind"]), str(target["id"]), str(target["value_hash"]))
        candidate = (str(row["date"]), line_number, row)
        if key not in latest or candidate[:2] >= latest[key][:2]:
            latest[key] = candidate
    return {key: row for key, (_, _, row) in latest.items()}

def _counting_rows(root: Path, *, private: bool):
    path = root / "verification" / "log.jsonl"
    # The legacy file, then its monthly segments in name order: one line order (MODEL-599).
    for line_number, line in enumerate(read_log(path).splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        # The frozen public image keeps its rule as filed; the live lineup's caller states that it
        # reads the private data (``private``), and MODEL-491's rule applies (premier_live).
        if verification_row_counts(row, retire=private):
            yield line_number, row

def match_index(cards: dict[str, dict], aliases: dict[str, str]) -> dict[str, str]:
    """slug -> model_id. An alias wins. Otherwise one unambiguous card."""
    buckets: dict[str, list[str]] = {}
    for model_id, card in cards.items():
        keys = {
            slug(card["display_name"], strip=False),
            slug(card["display_name"], strip=True),
            slug(model_id, strip=False),
            slug(model_id, strip=True),
        }
        for key in keys:
            if key:
                buckets.setdefault(key, []).append(model_id)
    resolved: dict[str, str] = {}
    for key, model_ids in buckets.items():
        unique = list(dict.fromkeys(model_ids))
        if len(unique) == 1:
            resolved[key] = unique[0]
            continue
        undated = [mid for mid in unique if not _DATE_TOKEN.search(mid)]
        active = [mid for mid in (undated or unique) if cards[mid]["status"] == "active"]
        pool = active or undated or unique
        exact = [
            mid
            for mid in pool
            if slug(mid, strip=True) == key or slug(cards[mid]["display_name"], strip=True) == key
        ]
        pool = exact or pool
        if len(pool) == 1:
            resolved[key] = pool[0]
    for key, model_id in aliases.items():
        if model_id in cards:
            resolved[key] = model_id
    return resolved
