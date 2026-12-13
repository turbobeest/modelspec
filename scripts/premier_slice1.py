#!/usr/bin/env python3
"""Reproduce the slice-1 premier set from the snapshots in ``premier/inputs``.

The snapshots are plain-HTTP reads taken on 2026-09-24. This script does not
fetch anything. It ranks models, maps them onto cards, applies the premier-set
rule, and writes ``premier/slice-1.yaml``.

    python scripts/premier_slice1.py           # write the YAML
    python scripts/premier_slice1.py --check   # fail if the YAML differs
    python scripts/premier_slice1.py --report  # print the cut, write nothing

Live proposals read current private records, without fetching sources or changing
the input checkout. The mixed-date check covers only a board whose every row is
an Arena dataset-root reading: those boards publish one date for the whole
board. A board whose rows carry each model's own evaluation date is not
refused. An Arena top 10 that mixes publish dates exits 3 and names the boards
on stderr, unless ``--allow-mixed-boards`` is set. ``--check`` still exits 1
when the proposed membership differs. The approved ``--check`` path, with no
``--data-dir``, is unchanged. The workflow that runs this proposer fails the
job on any non-zero exit before it opens a proposal, so exit 3 stops the
proposal without a workflow change.

The JSON diff compares membership with its premier list::

    python scripts/premier_slice1.py --data-dir ../modelspec-data \
        --output proposal.yaml --diff proposal.json --as-of 2026-10-04
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api.classes import class_for_model_type  # noqa: E402
from decision.excluded import excluded_sources  # noqa: E402
from decision.log_segments import read_log  # noqa: E402
from decision.model import value_hash, verification_row_counts  # noqa: E402
from decision.registry import default as default_registry  # noqa: E402
from decision.sources import load_sources  # noqa: E402
from scripts.premier_inputs import require_inputs  # noqa: E402

INPUTS = ROOT / "premier" / "inputs"
OUTPUT = ROOT / "premier" / "slice-1.yaml"
SLICE2_INPUT = INPUTS / "slice-2.yaml"

READ_DATE = "2026-09-24"
RELEASE_WINDOW_START = "2026-06-26"  # 90 days before the read date
PAST_YEAR_START = "2025-09-24"

# Slice-1 balance. Sum is 29, inside the "about 30" cap. A short group stays
# short: the script does not borrow from another group to fill it.
QUOTA = {
    "frontier-generation": 12,
    "open-weights-generation": 6,
    "embedding": 6,
    "rerank": 2,
    "vision": 4,
    "decision": 1,
}
# Boards whose tables were current on the read date. The official SWE-bench
# Verified bash table's newest row is 2026-02-26, so it does not lead the cut.
FRESH_BOARDS = {
    "terminal-bench-4.0",
    "swe-bench-pro",
    "arena-text",
    "arena-webdev",
    "arena-vision",
    "matharena-expected",
    "epoch-frontiermath-tiers-1-3-v2",
    "epoch-gpqa-diamond",
    "epoch-swe-bench-verified",
    "scale-hle",
    "mteb-eng-v2",
    "mteb-multilingual-v2",
    "mteb-eng-v2-rerank",
    "mteb-multilingual-v2-rerank",
}
GROUP_ORDER = list(QUOTA)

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
# Evidence benchmark id to the slice-1 board that benchmark's leaderboard file feeds.
# matharena-expected and mteb-multilingual-v2-rerank have no evidence benchmark id.
# swe_bench_verified is two boards; slice1_board_id splits it by source host.
SLICE1_BENCHMARK_BOARDS = {
    "arena_elo_style_control": "arena-text",
    "arena_webdev": "arena-webdev",
    "arena_sc_vision": "arena-vision",
    "swe_bench_pro": "swe-bench-pro",
    "terminal_bench_v4_0": "terminal-bench-4.0",
    "frontiermath_tiers_1_3_v2": "epoch-frontiermath-tiers-1-3-v2",
    "gpqa_diamond": "epoch-gpqa-diamond",
    "hle": "scale-hle",
    "mteb_eng_v2": "mteb-eng-v2",
    "mteb_multilingual_v2": "mteb-multilingual-v2",
    "mteb_v2_reranking": "mteb-eng-v2-rerank",
}
# The approved lineup admits the top 10 of a board of any length. That is the
# default for --check and for a live proposal. STRICT_BOARD_ROWS turns on the
# stricter count, so a top 10 leaves someone off the board.
APPROVED_LINEUP_MINIMUM_ROWS = 1
STRICT_CLAUSE1_ROWS = 11
STRICT_BOARD_ROWS = False
# A live proposal keeps every current top 10 when its group is already full.
# The approved file (--check, no --data-dir) still applies the quota cut from
# the 2026-09-26 approval, so that file stays the lineup that was approved.
# --quota-cuts-top10 applies that same cut to a live proposal.
KEEP_EVERY_CURRENT_TOP10 = True

# MODEL-495: a live proposal does not add a model whose card fails the premier
# completeness gate (a guaranteed facet unknown). Seats already in the reviewed
# lineup stay; the gate is not a removal rule. The skipped models are reported.
SKIP_INCOMPLETE_CARDS = True
SLICE_CLASSES = {"text-generator", "vectoriser", "orderer", "decider"}
VISION_DOMAINS = {"vision", "vision_documents"}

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

# Reviewer addition required by the MODEL-136 brief.
DECISION_MODEL = "typesafe/jev-1-13"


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


def slice1_board_id(
    benchmark_id: str,
    *,
    harness: str | None = None,
    version: str | None = None,
    source_url: str | None = None,
    configuration: str | None = None,
) -> str | None:
    """Named slice-1 board for one evidence row, or None when the row is not on that set."""
    if benchmark_id == "swe_bench_verified":
        host = (urlparse(source_url or "").hostname or "").lower()
        if host == "epoch.ai" or host.endswith(".epoch.ai"):
            return "epoch-swe-bench-verified"
        text = " ".join(part for part in (harness, version, configuration) if part).lower()
        bash = (harness or "").lower() == "mini-swe-agent" or (
            "bash-only" in text and "mini-swe-agent" in text
        )
        if host in {"swebench.com", "www.swebench.com"} and bash:
            return "swe-bench-verified-bash"
        return None
    return SLICE1_BENCHMARK_BOARDS.get(benchmark_id)


# Each slice-1 board id comes from one evidence benchmark id.
_BOARD_BENCHMARK = {
    board_id: benchmark_id for benchmark_id, board_id in SLICE1_BENCHMARK_BOARDS.items()
}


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


def log_rows_by_target(root: Path = ROOT, *,
                       private: bool = False) -> dict[tuple[str, str], list[tuple[str, int, dict]]]:
    """Every counting row for each record, whatever value it read, as ``(date, line, row)``:
    the order ``_verification_index`` keeps (date, then line), for MODEL-673's cited prices."""
    rows: dict[tuple[str, str], list[tuple[str, int, dict]]] = {}
    for line_number, row in _counting_rows(root, private=private):
        key = (str(row["target"]["kind"]), str(row["target"]["id"]))
        rows.setdefault(key, []).append((str(row["date"]), line_number, row))
    return rows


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


def _sources_admitted(record: dict, *, kind: str, source_urls: dict[str, str]) -> bool:
    """The record has an id and sources, every source resolves, and none is excluded."""
    sources = record.get("sources") or []
    source_ids = [str(source.get("source_id") or "") for source in sources]
    if (
        not record.get("id")
        or not source_ids
        or any(source_id not in source_urls for source_id in source_ids)
    ):
        return False
    guard = excluded_sources()
    if any(guard.url(source_urls[source_id]) for source_id in source_ids):
        return False
    return not (kind == "evidence" and guard.benchmark(record.get("benchmark_id")))


def _record_is_admitted(
    record: dict,
    *,
    kind: str,
    value_field: str,
    verifications: dict[tuple[str, str, str], dict],
    source_urls: dict[str, str],
) -> bool:
    if not _sources_admitted(record, kind=kind, source_urls=source_urls):
        return False
    key = (kind, str(record["id"]), value_hash(record.get(value_field)))
    verification = verifications.get(key)
    return verification is not None and verification["outcome"] == "verified"


# Clause 5's wording. A seat whose price is verified keeps the approved text byte for byte; a
# seat admitted through a cited price that matches its last verified reading (MODEL-673) says so.
CLAUSE5_NOTE = "Within the cheapest verified, benchmarked candidates in its class."
CLAUSE5_CITED_NOTE = (
    "Within the cheapest priced, benchmarked candidates in its class "
    "(price cited; matches its last verified reading)."
)
CLAUSE5_LAPSE = "not among the cheapest verified, benchmarked candidates in its class"
CLAUSE5_CITED_LAPSE = "not among the cheapest priced, benchmarked candidates in its class"
CLAUSE5_RULE = (
    "Among the cheapest verified candidates in its class with admitted benchmark evidence."
)
CLAUSE5_CITED_RULE = (
    "Among the cheapest candidates in its class with admitted benchmark evidence whose prices "
    "are verified, or cited and matching their last verified reading."
)


def _cited_prices_count() -> bool:
    """``premier_live.CITE_ONLY_PRICES_COUNT_AS_VERIFIED``, read when called (it imports this)."""
    from scripts import premier_live

    return bool(premier_live.CITE_ONLY_PRICES_COUNT_AS_VERIFIED)


def select_budget_candidates(candidates: list[dict], *, quota_per_class: int) -> list[dict]:
    """Select the cheapest eligible candidates in each class."""
    by_class: dict[str, list[dict]] = {}
    for candidate in candidates:
        priced = candidate.get("prices_verified") or (
            _cited_prices_count() and candidate.get("prices_cited"))
        if not priced or not candidate.get("has_admitted_evidence"):
            continue
        by_class.setdefault(str(candidate["class"]), []).append(candidate)
    selected = []
    for class_id in sorted(by_class):
        rows = sorted(
            by_class[class_id],
            key=lambda row: (
                float(row["input_price_per_million"]),
                float(row["output_price_per_million"]),
                str(row["model_id"]),
            ),
        )
        selected.extend(rows[:quota_per_class])
    return selected


def select_widely_offered_candidates(
    cards: dict[str, dict], *, minimum_major_providers: int
) -> list[dict]:
    """Select every card offered by the required number of major providers."""
    selected = []
    for model_id, card in cards.items():
        providers = sorted(set(card.get("platforms") or []))
        if card.get("guaranteed_facts_verified") and len(providers) >= minimum_major_providers:
            selected.append({"model_id": model_id, "providers": providers})
    return sorted(selected, key=lambda row: row["model_id"])


def select_local_candidates(candidates: list[dict], *, max_memory_gb: float) -> list[dict]:
    """Admit local models only when every size fact is verified and runtime fits."""
    return [
        candidate
        for candidate in candidates
        if candidate.get("parameter_verified")
        and candidate.get("artifact_verified")
        and candidate.get("runtime_memory_verified")
        and float(candidate["published_size_gb"]) <= max_memory_gb
        and float(candidate["runtime_memory_gb"]) <= max_memory_gb
    ]


def local_candidate_universe(candidates: list[dict], root: Path = ROOT, *,
                             private: bool = False) -> list[dict]:
    """Attach exact-value verification state to the filed local facts."""
    verifications = _verification_index(root, private=private)
    suffixes = {
        "parameter_verified": ("model.parameters_total", "parameter_count"),
        "artifact_verified": ("local.quantised_size_bytes", "published_size_bytes"),
        "runtime_memory_verified": ("local.runtime_memory_gb", "runtime_memory_gb"),
    }
    normalized = []
    for candidate in candidates:
        row = dict(candidate)
        for flag, (suffix, value_field) in suffixes.items():
            key = (
                "fact",
                f"{row['model_id']}#{suffix}",
                value_hash(row.get(value_field)),
            )
            verification = verifications.get(key)
            row[flag] = verification is not None and verification["outcome"] == "verified"
        normalized.append(row)
    return normalized


def _price_fact_reading(fact: dict, *, verifications: dict, source_urls: dict[str, str],
                        log_rows: dict) -> dict | None:
    """How one filed price counts for clause 5, or None.

    The approved rule admits any price, cited or not, whose exact value the log verifies; a
    boolean is never a price. With ``premier_live.CITE_ONLY_PRICES_COUNT_AS_VERIFIED`` that rule
    stays, so nothing it admitted stops counting, and a cited price also counts through
    ``premier_live.cited_price_reading``, as on the live path (MODEL-673). Off, it is exactly
    the approved rule."""
    from decision.citation import fact_citation
    from scripts import premier_live

    value = fact.get("value")
    if (
        fact.get("state") != "known"
        or isinstance(value, bool)
        or not isinstance(value, int | float)
    ):
        return None
    approved = _record_is_admitted(fact, kind="fact", value_field="value",
                                   verifications=verifications, source_urls=source_urls)
    if premier_live.CITE_ONLY_PRICES_COUNT_AS_VERIFIED and _sources_admitted(
            fact, kind="fact", source_urls=source_urls):
        try:
            cited = fact_citation(fact, source_urls) is not None
        except ValueError:
            cited = False
        reading = cited and premier_live.cited_price_reading(str(fact["id"]), value, log_rows)
        if reading:
            return reading
    if not approved:
        return None
    return {"cited": False, "date": fact.get("verified_at") or "2026-09-26"}


def budget_candidate_universe(cards: dict[str, dict], root: Path | None = None) -> list[dict]:
    """Derive budget candidates from admitted offering prices and card evidence."""
    root = ROOT if root is None else root
    verifications = _verification_index(root)
    log_rows = log_rows_by_target(root)
    sources = load_sources(root / "registry" / "sources.yaml")
    source_urls = {source_id: str(source.url) for source_id, source in sources.items()}

    evidence_by_model: dict[str, dict] = {}
    for model_id, card in cards.items():
        raw = yaml.safe_load((root / card["path"]).read_text(encoding="utf-8").split("---", 2)[1])
        for evidence in (raw.get("benchmarks") or {}).get("evidence") or []:
            if _record_is_admitted(
                evidence,
                kind="evidence",
                value_field="score",
                verifications=verifications,
                source_urls=source_urls,
            ):
                evidence_by_model[model_id] = evidence
                break

    cheapest: dict[str, dict] = {}
    for path in sorted((root / "offerings").glob("*/*/*.yaml")):
        for offering in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            model_id = str(offering.get("model") or "")
            card = cards.get(model_id)
            if card is None or card["status"] == "sunset" or model_id not in evidence_by_model:
                continue
            facts = {fact.get("facet"): fact for fact in offering.get("facts") or []}
            input_fact = facts.get("offering.price.input")
            output_fact = facts.get("offering.price.output")
            if not input_fact or not output_fact:
                continue
            readings = [
                _price_fact_reading(fact, verifications=verifications,
                                    source_urls=source_urls, log_rows=log_rows)
                for fact in (input_fact, output_fact)
            ]
            if not all(readings):
                continue
            cited = any(reading["cited"] for reading in readings)
            source_id = str((input_fact.get("sources") or [{}])[0].get("source_id") or "")
            candidate = {
                "model_id": model_id,
                "class": card["class_id"],
                "input_price_per_million": input_fact["value"],
                "output_price_per_million": output_fact["value"],
                "benchmark_id": evidence_by_model[model_id]["benchmark_id"],
                "source_url": source_urls[source_id],
                "read_date": str(readings[0]["date"])[:10],
                "prices_verified": not cited,
                "has_admitted_evidence": True,
            }
            if cited:
                candidate["prices_cited"] = True
            current = cheapest.get(model_id)
            key = (candidate["input_price_per_million"], candidate["output_price_per_million"])
            if current is None or key < (
                current["input_price_per_million"],
                current["output_price_per_million"],
            ):
                cheapest[model_id] = candidate
    return list(cheapest.values())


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


def bucket_for(card: dict, domains: set[str]) -> str:
    class_id = card["class_id"]
    if class_id == "decider":
        return "decision"
    if class_id == "vectoriser":
        return "embedding"
    if class_id == "orderer":
        return "rerank"
    if card["model_type"] == "vlm" and domains and domains <= VISION_DOMAINS:
        return "vision"
    if card["open_weights"]:
        return "open-weights-generation"
    return "frontier-generation"


def _evidence(hit: dict, read_date: str = READ_DATE) -> dict:
    return {
        "clause": 1,
        "domain": hit["domain"],
        "board": hit["board"],
        "rank": hit["rank"],
        "score": round(float(hit["score"]), 4),
        "model_on_board": hit["name"],
        "url": hit["url"],
        "read_date": read_date,
    }


class MixedBoards(Exception):
    """An Arena dataset-root top 10 holds more than one publish date."""


def _as_arena_reading(board: dict, row: dict) -> dict:
    """The fields ``_arena_reading_row`` reads, from a live slice-1 row."""
    benchmark_id = str(row.get("benchmark_id") or "")
    if not benchmark_id:
        benchmark_id = _BOARD_BENCHMARK.get(str(board.get("id") or ""), "")
    source_url = row.get("source_url") or row.get("url") or ""
    return {"benchmark_id": benchmark_id, "source_url": source_url}


def _arena_dataset_root_board(board: dict) -> bool:
    """True when every row is an Arena dataset-root reading.

    The predicate is the refresh writer's ``_arena_reading_row``. A board that
    publishes one date per model fails it and stays out of the mixed-date check.
    """
    from scripts.refresh_leaderboards import _arena_reading_row

    rows = list(board.get("rows") or [])
    if not rows:
        return False
    return all(_arena_reading_row(_as_arena_reading(board, row)) for row in rows)


def mixed_publish_dates(board: dict) -> str | None:
    """``board id: N at date, ...`` when this Arena top 10 mixes publish dates.

    Only a board whose every row is an Arena dataset-root reading is in scope.
    Fewer than ten rows uses every row. A dateless row occupies a seat and
    adds no date. Higher scores lead, unless the board says ``lower_is_better``.
    """
    if not _arena_dataset_root_board(board):
        return None
    scored: list[dict] = []
    for row in board.get("rows") or []:
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            continue
        scored.append(row)
    if not scored or not any(str(row.get("date") or "") for row in scored):
        return None
    higher = board.get("direction") != "lower_is_better"

    def sort_key(row: dict) -> tuple:
        score = float(row["score"])
        primary = -score if higher else score
        return (primary, str(row.get("model_id") or ""), str(row.get("name") or ""))

    counts: dict[str, int] = {}
    for row in sorted(scored, key=sort_key)[:10]:
        day = str(row.get("date") or "")
        if not day:
            continue
        counts[day] = counts.get(day, 0) + 1
    if len(counts) < 2:
        return None
    parts = [f"{counts[day]} at {day}" for day in sorted(counts)]
    return f"{board['id']}: " + ", ".join(parts)


def mixed_slice1_boards(boards: list[dict]) -> list[str]:
    """Refusal lines for slice-1 boards whose current top 10 mixes dates."""
    found: list[str] = []
    for board in boards:
        line = mixed_publish_dates(board)
        if line:
            found.append(line)
    return found


def build(*, data_dir: Path | None = None, as_of: date | None = None,
          allow_mixed_boards: bool = False, baseline_ids: frozenset[str] = frozenset(),
          private: bool = False) -> dict:
    audit_note = None
    if data_dir is None:
        require_inputs(INPUTS, ["aliases.json", SLICE2_INPUT.name])
        aliases = json.loads((INPUTS / "aliases.json").read_text())
        cards = load_cards()
        boards = leaderboards()
        slice2 = yaml.safe_load(SLICE2_INPUT.read_text(encoding="utf-8"))
        budget_universe = budget_candidate_universe(cards)
        local_universe = local_candidate_universe(slice2["local"]["candidates"])
        read_date, window_start, year_start = READ_DATE, RELEASE_WINDOW_START, PAST_YEAR_START
        protected_frontier, protected_release = "2026-09-01", "2026-09-19"
        fresh_boards = FRESH_BOARDS
        reviewer_clauses = {DECISION_MODEL: [{
            "clause": 4,
            "note": "Reviewer addition. The MODEL-136 brief requires one "
                    "decision model, and this card is the TypeSafe Jev card.",
        }]}
    else:
        from scripts.premier_live import load_inputs

        as_of = as_of or datetime.now(UTC).date()
        live = load_inputs(data_dir, as_of, private=private)
        audit_note = {"completeness_audit": live["completeness_audit"],
                      "unregistered_offerings": live["unregistered_offerings"]}
        cards, boards, aliases = live["cards"], live["boards"], live["aliases"]
        slice2 = live["slice2"]
        budget_universe, local_universe = live["budget_candidates"], live["local_candidates"]
        read_date = as_of.isoformat()
        window_start = (as_of - timedelta(days=90)).isoformat()
        year_start = (as_of - timedelta(days=365)).isoformat()
        protected_frontier = (as_of - timedelta(days=23)).isoformat()
        protected_release = (as_of - timedelta(days=5)).isoformat()
        fresh_boards = {board["id"] for board in boards}
        reviewer_clauses = live["reviewer_clauses"]
        if not allow_mixed_boards:
            mixed = mixed_slice1_boards(boards)
            if mixed:
                raise MixedBoards("refusing a mixed top 10\n" + "\n".join(mixed))
    minimum_rows = clause1_minimum_rows()
    index = match_index(cards, aliases)

    missing: list[dict] = []
    by_model: dict[str, dict] = {}
    # MODEL-670: every model's place on every current board, top 10 or not.
    board_places: dict[str, dict[str, dict]] = {}
    for board in boards:
        for hit in rank_board(board, minimum_rows=minimum_rows):
            model_id = hit.get("model_id") or index.get(hit["slug"])
            if model_id is not None:
                board_places.setdefault(model_id, {}).setdefault(board["id"], {
                    "rank": hit["rank"], "top10": hit["top10"], "date": hit["date"],
                })
            if not hit["top10"]:
                continue
            if hit["date"] and hit["date"] < year_start:
                continue
            if model_id is None:
                missing.append(
                    {
                        "board": hit["board"],
                        "domain": hit["domain"],
                        "rank": hit["rank"],
                        "score": round(float(hit["score"]), 4),
                        "name": hit["name"],
                        "organization": hit["org"],
                        "slug": hit["slug"],
                    }
                )
                continue
            card = cards[model_id]
            entry = by_model.setdefault(
                model_id,
                {"card": card, "evidence": [], "clauses": set()},
            )
            entry["evidence"].append(_evidence(hit, hit["date"] if data_dir else read_date))
            entry["clauses"].add(1)

    qualifying_labs = {
        item["card"]["provider"] for item in by_model.values() if item["card"]["provider"]
    }

    clause2_pool: list[str] = []
    for model_id, card in cards.items():
        if card["provider"] not in qualifying_labs:
            continue
        if not card["release_date"] or card["release_date"] < window_start:
            continue
        if data_dir and card["release_date"] > read_date:
            continue
        if card["class_id"] not in SLICE_CLASSES:
            continue
        if card["status"] == "sunset":
            continue
        clause2_pool.append(model_id)
        entry = by_model.setdefault(model_id, {"card": card, "evidence": [], "clauses": set()})
        entry["clauses"].add(2)

    widely_offered_candidates = select_widely_offered_candidates(
        cards,
        minimum_major_providers=int(slice2["widely_offered"]["minimum_major_providers"]),
    )
    widely_offered = {candidate["model_id"] for candidate in widely_offered_candidates}
    clause3_pool: list[str] = []
    for candidate in widely_offered_candidates:
        model_id = candidate["model_id"]
        card = cards[model_id]
        if card["class_id"] not in SLICE_CLASSES:
            continue
        if card["status"] == "sunset":
            continue
        clause3_pool.append(model_id)
        entry = by_model.setdefault(model_id, {"card": card, "evidence": [], "clauses": set()})
        entry["clauses"].add(3)
        entry["platforms"] = candidate["providers"]

    # Reviewer additions must be explicit; a draft packet is not a review.
    for model_id in reviewer_clauses:
        if model_id not in cards:
            continue
        entry = by_model.setdefault(
            model_id,
            {"card": cards[model_id], "evidence": [], "clauses": set()},
        )
        entry["clauses"].add(4)

    budget_candidates = select_budget_candidates(
        budget_universe,
        quota_per_class=int(slice2["budget"]["quota_per_class"]),
    )
    for candidate in budget_candidates:
        model_id = candidate["model_id"]
        entry = by_model.setdefault(
            model_id, {"card": cards[model_id], "evidence": [], "clauses": set()}
        )
        entry["clauses"].add(5)
        entry["budget"] = candidate

    local_limit = float(slice2["local"]["max_memory_gb"])
    local_candidates = select_local_candidates(
        local_universe,
        max_memory_gb=local_limit,
    )
    for candidate in local_candidates:
        model_id = candidate["model_id"]
        if model_id not in cards or cards[model_id]["status"] == "sunset":
            continue
        entry = by_model.setdefault(
            model_id, {"card": cards[model_id], "evidence": [], "clauses": set()}
        )
        entry["clauses"].add(6)
        entry["local"] = candidate

    def release_key(model_id: str) -> int:
        raw = by_model[model_id]["card"]["release_date"]
        digits = raw.replace("-", "") if raw else ""
        return int(digits) if digits.isdigit() else 0

    def sort_key(model_id: str) -> tuple:
        entry = by_model[model_id]
        fresh = [item["rank"] for item in entry["evidence"] if item["board"] in fresh_boards]
        fresh_best = min(fresh) if fresh else 50
        return (fresh_best, -release_key(model_id), model_id)

    archived: list[dict] = []
    for model_id, entry in by_model.items():
        card = entry["card"]
        domains = {item["domain"] for item in entry["evidence"]}
        entry["group"] = bucket_for(card, domains)
        if card["status"] == "sunset" and (1 in entry["clauses"] or 4 in entry["clauses"]):
            archived.append(_archived_row(entry))

    # The vision board's leaders are general generators. Holding the four
    # strongest of them in the vision balance keeps that domain in the set
    # without spending the frontier quota on the same four names.
    vision_leaders = []
    for model_id, entry in by_model.items():
        if entry["card"]["status"] == "sunset" or 1 not in entry["clauses"]:
            continue
        vision = [item for item in entry["evidence"] if item["domain"] in VISION_DOMAINS]
        if vision:
            vision_leaders.append((min(item["rank"] for item in vision), model_id))
    vision_leaders.sort()
    for _, model_id in vision_leaders[: QUOTA["vision"]]:
        by_model[model_id]["group"] = "vision"

    grouped: dict[str, list[str]] = {name: [] for name in GROUP_ORDER}
    for model_id, entry in by_model.items():
        if entry["card"]["status"] == "sunset":
            continue
        if entry["group"] in grouped and (1 in entry["clauses"] or 4 in entry["clauses"]):
            grouped[entry["group"]].append(model_id)
    for model_ids in grouped.values():
        model_ids.sort(key=sort_key)

    selected: list[str] = []
    selected_set: set[str] = set()

    def take(group: str, model_ids: list[str]) -> None:
        for model_id in model_ids:
            filled = sum(1 for mid in selected if by_model[mid]["group"] == group)
            if filled >= QUOTA[group]:
                return
            if model_id in selected_set:
                continue
            selected.append(model_id)
            selected_set.add(model_id)

    for group in (
        "vision",
        "frontier-generation",
        "open-weights-generation",
        "embedding",
        "rerank",
        "decision",
    ):
        take(group, grouped[group])

    # Quota seats are already in `selected`. A live run then keeps every other
    # current top 10, in sort_key order, whatever the group count. Clause 2
    # still fills a group only while that group is under its quota, and `take`
    # counts these seats. The approved path leaves this list empty.
    over_quota_by_group = {name: 0 for name in GROUP_ORDER}
    extra_ids: list[str] = []
    if data_dir is not None and KEEP_EVERY_CURRENT_TOP10:
        extra_ids = [
            model_id
            for model_id, entry in by_model.items()
            if entry["card"]["status"] != "sunset"
            and 1 in entry["clauses"]
            and model_id not in selected_set
        ]
        extra_ids.sort(key=sort_key)
        for model_id in extra_ids:
            selected.append(model_id)
            selected_set.add(model_id)

    # Slice 2 clauses are additions to the balanced frontier cut. Clause 3 is
    # no longer suppressed by a full quota: continued sale by three major
    # providers is the evidence that keeps an older model in the live lineup.
    supplemental = [
        model_id
        for model_id, entry in by_model.items()
        if entry["card"]["status"] != "sunset"
        and (entry["clauses"].intersection({5, 6}) or model_id in widely_offered)
    ]
    supplemental.sort()
    for model_id in supplemental:
        if model_id not in selected_set:
            selected.append(model_id)
            selected_set.add(model_id)

    # A model that reached a top 10 and shipped in the last three weeks is not
    # cut to honour the quota. Grok 4.7 is the case this is here for.
    protected = [
        model_id
        for model_id, entry in by_model.items()
        if entry["card"]["status"] != "sunset"
        and (
            (1 in entry["clauses"] and entry["card"]["release_date"] >= protected_frontier)
            or (2 in entry["clauses"] and entry["card"]["release_date"] >= protected_release)
        )
    ]
    protected.sort(key=sort_key)
    for model_id in protected:
        if model_id not in selected_set:
            selected.append(model_id)
            selected_set.add(model_id)

    # Seats this rule keeps that supplemental clauses and the time window would
    # not. Those other clauses already put their seats in the lineup.
    already_kept = set(supplemental) | set(protected)
    for model_id in extra_ids:
        if model_id in already_kept:
            continue
        group = by_model[model_id]["group"]
        over_quota_by_group[group] = over_quota_by_group.get(group, 0) + 1

    # Clause 2 fills a quota that clause 1 left open, newest release first.
    clause2_only = [
        model_id
        for model_id in clause2_pool
        if model_id not in selected_set and 1 not in by_model[model_id]["clauses"]
    ]
    clause2_only.sort(key=lambda mid: (cards[mid]["release_date"], mid), reverse=True)
    for group in GROUP_ORDER:
        pool = [
            model_id for model_id in clause2_only if bucket_for(cards[model_id], set()) == group
        ]
        take(group, pool)

    clause3_only = [
        model_id
        for model_id in clause3_pool
        if model_id not in selected_set and 1 not in by_model[model_id]["clauses"]
    ]
    clause3_only.sort(key=lambda mid: (-len(cards[mid]["platforms"]), mid))
    for group in GROUP_ORDER:
        pool = [
            model_id for model_id in clause3_only if bucket_for(cards[model_id], set()) == group
        ]
        take(group, pool)

    # A reviewer's clause-4 note keeps a member whatever its group's quota
    # says. The selection above runs as before, a noted model competing for
    # and taking a seat; this adds back only a noted model the quota cut. Live
    # proposals only; the approved path is unchanged. A retired model never
    # comes back: sunset cards are archived above. Seats past the quota are
    # counted apart from the over-quota top 10.
    reviewer_past_quota = {name: 0 for name in GROUP_ORDER}
    if data_dir is not None:
        for model_id, entry in sorted(by_model.items()):
            if 4 not in entry["clauses"] or entry["card"]["status"] == "sunset":
                continue
            if model_id in selected_set:
                continue
            group = entry["group"]
            filled = sum(1 for mid in selected if by_model[mid]["group"] == group)
            if group in QUOTA and filled >= QUOTA[group]:
                reviewer_past_quota[group] = reviewer_past_quota.get(group, 0) + 1
            selected.append(model_id)
            selected_set.add(model_id)

    # MODEL-495: a new seat whose card fails the completeness gate is not
    # proposed. Reported apart, so a reviewer sees why it is missing.
    not_proposed: list[dict] = []
    if data_dir is not None and SKIP_INCOMPLETE_CARDS:
        for model_id in list(selected):
            gaps = by_model[model_id]["card"].get("completeness_gaps")
            if gaps and model_id not in baseline_ids:
                not_proposed.append({"model_id": model_id, "facets": list(gaps)})
                selected.remove(model_id)
                selected_set.discard(model_id)
    skipped_ids = {row["model_id"] for row in not_proposed}

    models = []
    for model_id in selected:
        entry = by_model[model_id]
        card = entry["card"]
        clauses = []
        for item in sorted(
            entry["evidence"],
            key=lambda row: (row["domain"], row["board"], row["rank"]),
        ):
            clauses.append(item)
        if 2 in entry["clauses"]:
            clauses.append(
                {
                    "clause": 2,
                    "release_date": card["release_date"],
                    "lab": card["provider"],
                    "note": (
                        "Released on or after "
                        f"{window_start} by {card['provider']}, a lab with a "
                        "top-10 model on a current board."
                    ),
                }
            )
        if 3 in entry["clauses"]:
            clauses.append(
                {
                    "clause": 3,
                    "providers": card["platforms"],
                    "note": (
                        "At least three major providers have recorded offerings."
                        if data_dir else "At least three recorded major providers on the card."
                    ),
                }
            )
        if 4 in entry["clauses"]:
            clauses.extend(reviewer_clauses[model_id])
        if 5 in entry["clauses"]:
            candidate = entry["budget"]
            clauses.append(
                {
                    "clause": 5,
                    "class": candidate["class"],
                    "input_price_per_million": candidate["input_price_per_million"],
                    "output_price_per_million": candidate["output_price_per_million"],
                    "benchmark": candidate["benchmark_id"],
                    "url": candidate["source_url"],
                    "read_date": candidate["read_date"],
                    "note": CLAUSE5_CITED_NOTE if candidate.get("prices_cited")
                    else CLAUSE5_NOTE,
                }
            )
        if 6 in entry["clauses"]:
            candidate = entry["local"]
            clauses.append(
                {
                    "clause": 6,
                    "quantisation": candidate["quantisation"],
                    "parameter_count": candidate["parameter_count"],
                    "published_size_bytes": candidate["published_size_bytes"],
                    "published_size_gb": candidate["published_size_gb"],
                    "runtime_memory_gb": candidate["runtime_memory_gb"],
                    "context_tokens": candidate["context_tokens"],
                    "memory_method": candidate["memory_method"],
                    "max_memory_gb": slice2["local"]["max_memory_gb"],
                    "parameter_url": candidate["parameter_source_url"],
                    "artifact_url": candidate["size_source_url"],
                    "url": candidate["memory_source_url"],
                    "read_date": candidate["read_date"],
                    "note": (
                        "The published runtime-memory requirement at this quantisation and "
                        "context is no larger than the 24 GB limit."
                    ),
                }
            )
        row = {
            "model_id": model_id,
            "display_name": card["display_name"],
            "class": card["class_id"],
            "model_type": card["model_type"],
            "slice1_group": entry["group"],
            "open_weights": card["open_weights"],
            "status": card["status"],
            "release_date": card["release_date"] or None,
            "lab": card["provider"],
            "clauses": clauses,
        }
        if card["status"] == "deprecated":
            row["retirement_date"] = card["retirement_date"]
        models.append(row)

    models.sort(
        key=lambda row: (
            GROUP_ORDER.index(row["slice1_group"]) if row["slice1_group"] in GROUP_ORDER else 99,
            row["model_id"],
        )
    )

    near = []
    for model_id, entry in sorted(by_model.items()):
        if model_id in selected_set or model_id in skipped_ids:
            continue
        card = entry["card"]
        if card["status"] == "sunset":
            continue
        if 1 in entry["clauses"]:
            why = f"clause 1 on {entry['group']}; outside that group's slice-1 quota"
        else:
            continue
        near.append(
            {
                "model_id": model_id,
                "display_name": card["display_name"],
                "class": card["class_id"],
                "slice1_group": entry["group"],
                "why": why,
            }
        )

    newest_by_lab: dict[str, list[str]] = {}
    for model_id in clause2_only:
        lab = cards[model_id]["provider"]
        newest_by_lab.setdefault(lab, []).append(model_id)
    for lab, model_ids in sorted(newest_by_lab.items()):
        model_ids.sort(key=lambda mid: cards[mid]["release_date"], reverse=True)
        for model_id in model_ids[:3]:
            if model_id in selected_set:
                continue
            card = cards[model_id]
            near.append(
                {
                    "model_id": model_id,
                    "display_name": card["display_name"],
                    "class": card["class_id"],
                    "slice1_group": bucket_for(card, set()),
                    "why": (
                        f"clause 2; among the three newest {lab} releases in the "
                        "window and not needed to fill a quota"
                    ),
                }
            )

    missing.sort(key=lambda row: (row["board"], row["rank"], row["slug"]))
    # One row per board+slug.
    seen_missing = set()
    missing_unique = []
    for row in missing:
        key = (row["board"], row["slug"])
        if key in seen_missing:
            continue
        seen_missing.add(key)
        missing_unique.append(row)

    rule = [
        "Top 10 of its class on a slice-1 board, after collapsing effort "
        "settings of the same model.",
        "Released on or after the window start by a lab that has a model in the first clause.",
        "At least three major providers recorded on the card.",
        "A reviewer added it. Slice 1 adds the TypeSafe Jev card.",
        CLAUSE5_RULE,
        "Verified parameter count, quantised artifact size, and runtime/peak memory "
        "at the stated quantisation and context all fit the 24 GB consumer-hardware limit.",
    ]
    if data_dir is not None and KEEP_EVERY_CURRENT_TOP10:
        rule[0] = (
            "Top 10 of its class on a slice-1 board, after collapsing effort "
            "settings of the same model. A current top 10 stays when its group "
            "quota is full. The quota limits only seats with no board row."
        )
    if any(candidate.get("prices_cited") for candidate in budget_candidates):
        rule[4] = CLAUSE5_CITED_RULE
    counts = {
        "selected": len(models),
        "clause_1_cards": sum(1 for entry in by_model.values() if 1 in entry["clauses"]),
        "clause_2_pool": len(clause2_pool),
        "clause_3_pool": len(clause3_pool),
        "missing_top10_rows": len(missing_unique),
    }
    # The approved document has no over-quota count. Adding the key would
    # change premier/slice-1.yaml. Live proposals always carry it, including 0
    # when --quota-cuts-top10 is set.
    if data_dir is not None:
        counts["over_quota_top10"] = sum(over_quota_by_group.values())
        counts["over_quota_top10_by_group"] = {
            group: count for group, count in over_quota_by_group.items() if count
        }
        counts["reviewer_additions_past_quota"] = sum(reviewer_past_quota.values())
        counts["reviewer_additions_past_quota_by_group"] = {
            group: count for group, count in reviewer_past_quota.items() if count
        }
    document = {
        "schema_version": 1,
        "status": "proposed" if data_dir else "approved",
        "approved_date": None if data_dir else "2026-09-26",
        "read_date": read_date,
        "release_window_start": window_start,
        "rule": rule,
        "quota": QUOTA,
        "models": models,
        "archived": archived,
        "missing_cards": missing_unique,
        "near_misses": near,
        "counts": counts,
    }
    if not_proposed:
        document["not_proposed"] = not_proposed  # main() moves it out of the YAML
    if audit_note is not None:
        stale = live.get("stale_readings") or {}
        unverified_prices = set(live.get("unverified_prices") or ())
        audit_note["standing"] = {
            "current_boards": {board["id"]: len(board["rows"]) for board in boards},
            "minimum_rows": minimum_rows,
            "read_date": read_date,
            "window_start": window_start,
            "year_start": year_start,
            "qualifying_labs": sorted(qualifying_labs),
            "minimum_major_providers": int(slice2["widely_offered"]["minimum_major_providers"]),
            "models": {
                model_id: {
                    "status": card["status"],
                    "class": card["class_id"],
                    "lab": card["provider"],
                    "release_date": card["release_date"] or None,
                    "major_providers": len(set(card.get("platforms") or [])),
                    "guaranteed_facts_verified": bool(card.get("guaranteed_facts_verified")),
                    "price_unverified": model_id in unverified_prices,
                    "clauses": sorted(by_model[model_id]["clauses"]) if model_id in by_model
                    else [],
                    "boards": board_places.get(model_id, {}),
                    "stale": {board: readings[model_id]
                              for board, readings in sorted(stale.items())
                              if model_id in readings},
                }
                for model_id, card in cards.items()
            },
        }
        document["audit_note"] = audit_note  # main() moves it out of the YAML
    return document


def _archived_row(entry: dict) -> dict:
    card = entry["card"]
    return {
        "model_id": card["model_id"],
        "display_name": card["display_name"],
        "status": card["status"],
        "why": "Sunset on the card, so it leaves the premier set for the live archive.",
    }


def _dump(document: dict) -> str:
    return yaml.safe_dump(
        document,
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )


GENERIC_REMOVAL = "No current admission clause selects this model."


def clause_lapse(clause: dict, model: dict | None, standing: dict) -> str | None:
    """Why an approved clause no longer admits its model today (MODEL-670).

    ``model`` and ``standing`` come from the build's audit note. None when no
    specific lapse is known, so the row keeps the generic reason.
    """
    number = clause.get("clause")
    if model is None:
        return "no current card"
    if model["status"] == "sunset":
        return "card sunset"
    if model["class"] not in SLICE_CLASSES:
        return "class outside the slice"
    holds = number in model["clauses"]
    if number == 1:
        board = clause.get("board")
        place = model["boards"].get(board)
        if holds and place and place["top10"]:
            return "quota full"
        if board not in standing["current_boards"]:
            return "board not current"
        if place is None:
            return "outside the window" if board in model["stale"] else "not on the board"
        if not place["top10"]:
            if place["rank"] <= 10:
                return f"board below {standing['minimum_rows']} rows"
            return f"rank {place['rank']} outside the cut"
        if place["date"] and place["date"] < standing["year_start"]:
            return "outside the window"
        return "quota full"
    if number == 2:
        release = model["release_date"]
        if not release or release < standing["window_start"]:
            return "outside the window"
        if release > standing["read_date"]:
            return "released after the read date"
        if model["lab"] not in standing["qualifying_labs"]:
            return "lab no longer qualifying"
        return "quota full"
    if number == 3:
        if not model["guaranteed_facts_verified"]:
            return "clause-3 facts not verified"
        if model["major_providers"] < standing["minimum_major_providers"]:
            return (f"{model['major_providers']} major providers, fewer than "
                    f"{standing['minimum_major_providers']}")
        return "quota full"
    if number == 4:
        from scripts.premier_live import REVIEWER_MARKER

        text = (clause.get("note") or clause.get("reason") or "").strip()
        if not text.startswith(REVIEWER_MARKER):
            return "not a reviewer addition"
        return None
    if number == 5:
        if model.get("price_unverified"):
            return "price not verified"
        if clause.get("note") == CLAUSE5_CITED_NOTE:
            return CLAUSE5_CITED_LAPSE
        return CLAUSE5_LAPSE
    if number == 6:
        return "local size facts not verified or over the memory limit"
    return None


def _removal_reason(clauses: list[dict]) -> str | None:
    parts = []
    for clause in clauses:
        if "now" not in clause:
            continue
        where = f" on {clause['board']}" if clause.get("board") else ""
        parts.append(f"clause {clause['clause']}{where}: {clause['now']}")
    if not parts:
        return None
    return "No current admission clause selects this model: " + "; ".join(parts) + "."


def membership_diff(document: dict, baseline: dict, standing: dict | None = None) -> dict:
    """Report changed seats, with the clauses that admitted each old or new seat.

    A removed seat's old clauses each carry ``now``, the reason that clause no
    longer admits it, when the build's audit note gives the current standing.
    """
    if standing is None:
        standing = (document.get("audit_note") or {}).get("standing")
    current = {row["model_id"]: row for row in document["models"]}
    previous = {
        row if isinstance(row, str) else row["model_id"]:
        {"model_id": row, "clauses": []} if isinstance(row, str) else row
        for row in baseline["models"]
    }
    near = {row["model_id"]: row["why"] for row in document["near_misses"]}
    archived = {row["model_id"]: row["why"] for row in document["archived"]}
    added = [current[mid] for mid in sorted(current.keys() - previous.keys())]
    removed = []
    for mid in sorted(previous.keys() - current.keys()):
        row = dict(previous[mid])
        if standing is not None:
            model = standing["models"].get(mid)
            clauses = []
            for clause in row.get("clauses") or []:
                now = clause_lapse(clause, model, standing)
                clauses.append(clause if now is None else {**clause, "now": now})
            row["clauses"] = clauses
        row["reason"] = (archived.get(mid) or _removal_reason(row.get("clauses") or [])
                         or near.get(mid) or GENERIC_REMOVAL)
        removed.append(row)
    return {"added": added, "removed": removed, "changed": bool(added or removed)}


def not_proposed_line(row: dict) -> str:
    return f"not proposed: card incomplete ({', '.join(row['facets'])}): {row['model_id']}"


def approval_stamp(as_of: date) -> str:
    """The one-line change the owner makes to a merged proposal (approval is the owner's, J9)."""
    return (
        "A merged proposal stays `status: proposed`. To approve it, change "
        "`premier/slice-1.yaml` as the owner: `status: proposed` to `status: approved` and "
        f"`approved_date: null` to `approved_date: <merge date, e.g. {as_of.isoformat()}>`."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the YAML differs")
    parser.add_argument("--report", action="store_true", help="print a short summary")
    parser.add_argument("--private-data", action="store_true",
                        help="--data-dir is the private data: apply MODEL-491's counting rule")
    parser.add_argument("--data-dir", type=Path,
                        help="read live private data instead of frozen inputs")
    parser.add_argument("--as-of", type=date.fromisoformat,
                        help="live evaluation date, UTC today by default")
    parser.add_argument("--output", type=Path, help="write the live proposed YAML to this path")
    parser.add_argument("--diff", type=Path, help="write the live membership diff as JSON")
    parser.add_argument(
        "--strict-board-rows",
        action="store_true",
        help="use the strict clause 1 row count instead of the approved lineup default",
    )
    parser.add_argument(
        "--quota-cuts-top10",
        action="store_true",
        help="let a full group quota cut a current top 10, the approval-time rule",
    )
    parser.add_argument(
        "--allow-incomplete-cards",
        action="store_true",
        help="propose a new model even when its card fails the completeness gate",
    )
    parser.add_argument(
        "--allow-mixed-boards",
        action="store_true",
        help="propose even when an Arena top 10 mixes publish dates",
    )
    args = parser.parse_args()
    if args.strict_board_rows:
        global STRICT_BOARD_ROWS
        STRICT_BOARD_ROWS = True
    if args.allow_incomplete_cards or os.environ.get("MODELSPEC_ALLOW_INCOMPLETE_CARDS") == "1":
        global SKIP_INCOMPLETE_CARDS
        SKIP_INCOMPLETE_CARDS = False
    if args.quota_cuts_top10:
        global KEEP_EVERY_CURRENT_TOP10
        KEEP_EVERY_CURRENT_TOP10 = False
    if not args.data_dir and (args.as_of or args.output or args.diff):
        parser.error("--as-of, --output and --diff require --data-dir")
    if args.data_dir:
        baseline_path = args.data_dir / "premier/slice-1.yaml"
        if any(path and path.resolve() == baseline_path.resolve()
               for path in (args.output, args.diff)):
            parser.error("output paths must not overwrite the reviewed premier list")
        baseline = yaml.safe_load(baseline_path.read_text())
        baseline_ids = frozenset(
            row if isinstance(row, str) else row["model_id"] for row in baseline["models"]
        )
        as_of = args.as_of or datetime.now(UTC).date()
        try:
            document = build(
                data_dir=args.data_dir,
                as_of=as_of,
                allow_mixed_boards=args.allow_mixed_boards,
                baseline_ids=baseline_ids,
                private=args.private_data,
            )
        except MixedBoards as error:
            print(error, file=sys.stderr)
            return 3
        not_proposed = document.pop("not_proposed", [])
        audit_note = document.pop("audit_note", None)
        changes = membership_diff(document, baseline,
                                  (audit_note or {}).get("standing"))
        if audit_note is not None:
            changes["completeness_audit"] = audit_note["completeness_audit"]
            if audit_note["unregistered_offerings"]:
                changes["unregistered_offerings"] = audit_note["unregistered_offerings"]
        if not_proposed:
            changes["not_proposed"] = not_proposed
            for row in not_proposed:
                print(not_proposed_line(row), file=sys.stderr)
        if changes["changed"]:
            changes["approval_stamp"] = approval_stamp(as_of)
        text = json.dumps(changes, indent=2, ensure_ascii=False) + "\n"
        for path, content in ((args.output, _dump(document)), (args.diff, text)):
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        print(text, end="")
        return int(args.check and changes["changed"])
    document = build()
    if args.report:
        counts: dict[str, int] = {}
        for row in document["models"]:
            counts[row["slice1_group"]] = counts.get(row["slice1_group"], 0) + 1
        print("selected", document["counts"])
        print("groups", counts)
        for row in document["models"]:
            boards = sorted({item["board"] for item in row["clauses"] if item.get("board")})
            print(f"  {row['slice1_group']:24} {row['model_id']}  {boards}")
        print("missing", len(document["missing_cards"]))
        for row in document["missing_cards"]:
            if row["rank"] <= 10:
                print(f"  {row['board']:28} #{row['rank']} {row['name']}")
        return 0
    text = _dump(document)
    if args.check:
        current = OUTPUT.read_text() if OUTPUT.exists() else ""
        if yaml.safe_load(current) != document:
            print("premier/slice-1.yaml does not match the script", file=sys.stderr)
            return 1
        return 0
    OUTPUT.write_text(text)
    print(f"wrote {OUTPUT.relative_to(ROOT)} ({document['counts']['selected']} models)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
