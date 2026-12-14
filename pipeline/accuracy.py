#!/usr/bin/env python3
"""Publishable accuracy report for the decision engine (MODEL-111 and MODEL-160).

The PR profile runs deterministic correctness, frozen-image engine recall, and
output parity. The data-pr profile is the catalogue check for a release-signal
card. It gates deterministic correctness and the Python output-parity suites.
It reports the vitest half as omitted: that half reads checked-in fixtures and
needs Node packages the job does not install. It reports frozen-image engine
recall as omitted: that layer scores the engine's committed public image, which
a data pull request cannot change, and on a linked tree it still reads the
private registry. The engine's own CI owns that check. The nightly profile
gates current-data freshness, re-reads verified values, compares domain leaders
with permitted independent boards, and reports recall changes without gating
on them. The pr and nightly profiles refuse a tree whose data path is a symlink.
The recall baseline update refuses that tree before it reads the catalogue.
The data-pr report builds that linked catalogue with the completeness gate on.
The snapshot line says "(linked catalogue)" when the linked-tree check finds
a symlink. Naming an omitted data-pr layer is an error.

The compare-approved-answers operation reads one recall report and the
baselines. It prints counts and question ids. A regression exits 0. It exits
non-zero only when those inputs cannot be validated.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from decision.log_segments import iter_lines, log_exists  # noqa: E402
from pipeline.accuracy_public import (  # noqa: E402
    public_nightly_report,
    public_report_location,
)

from pipeline.observation_dates import (  # noqa: E402
    day as _day,
    observation_metadata_date as _observation_metadata_date,
)

DEFAULT_CONFIG = ROOT / "accuracy.yaml"
DEFAULT_OUTPUT = ROOT / "accuracy-report"
DEFAULT_RECALL_BASELINE = ROOT / "tests" / "recall" / "baseline.json"
PROFILES = {
    "pr": ("deterministic_correctness", "frozen_image_engine_recall", "output_parity"),
    "data-pr": ("deterministic_correctness", "output_parity"),
    "nightly": ("freshness", "data_fidelity", "reference_agreement", "frozen_image_engine_recall"),
}
_DATA_PR_OMITTED_VITEST = (
    "Omitted: the vitest half reads checked-in fixtures and needs Node "
    "packages the job does not install."
)
_DATA_PR_OMITTED_RECALL = (
    "Omitted: frozen-image engine recall scores the engine's committed "
    "public image, which a data pull request cannot change, and on a "
    "linked tree it still reads the private registry. The engine's own "
    "CI owns this check."
)
Status = Literal["pass", "fail", "report", "undetermined"]
RecallVerdict = Literal["pass", "partial", "fail"]


@dataclass(frozen=True)
class FreshnessConfig:
    lineup_evidence_grace_days: int
    live_leaderboard_max_age_days: int


@dataclass(frozen=True)
class DataFidelityConfig:
    sample_size: int
    random_seed: str
    max_firecrawl_credits: int
    max_values_drawn: int
    max_undetermined_share: float


@dataclass(frozen=True)
class ReferenceConfig:
    top_k: int
    minimum_rank_correlation: float
    minimum_common_models: int


@dataclass(frozen=True)
class SuiteConfig:
    test_paths: tuple[str, ...] = ()
    python_test_paths: tuple[str, ...] = ()
    web_test_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccuracyConfig:
    freshness: FreshnessConfig
    data_fidelity: DataFidelityConfig
    reference: ReferenceConfig
    deterministic: SuiteConfig
    parity: SuiteConfig


@dataclass(frozen=True)
class RecallBaseline:
    snapshot: str
    as_of: date
    verdicts: Mapping[str, RecallVerdict]
    frozen_image_reason: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LayerResult:
    name: str
    status: Status
    gating: bool
    summary: str
    counts: Mapping[str, int] = field(default_factory=dict)
    details: Any = field(default_factory=list)
    duration_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AccuracyReport:
    generated_at: str
    profile: str
    snapshot: str | None
    layers: tuple[LayerResult, ...]
    linked_catalogue: bool = False

    @property
    def status(self) -> Literal["pass", "fail"]:
        """A gating layer that could not decide fails too: it did not check anything."""
        return (
            "fail"
            if any(row.gating and row.status in ("fail", "undetermined") for row in self.layers)
            else "pass"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "generated_at": self.generated_at,
            "profile": self.profile,
            "snapshot": self.snapshot,
            "status": self.status,
            "layers": [row.to_dict() for row in self.layers],
        }


def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{where} must be a mapping")
    return value


def load_config(path: str | Path = DEFAULT_CONFIG) -> AccuracyConfig:
    path = Path(path)
    raw = _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), str(path))
    if raw.get("schema_version") != 1:
        raise ValueError(f"{path}: schema_version must be 1")
    freshness = _mapping(raw.get("freshness"), "freshness")
    fidelity = _mapping(raw.get("data_fidelity"), "data_fidelity")
    reference = _mapping(raw.get("reference"), "reference")
    deterministic = _mapping(raw.get("deterministic"), "deterministic")
    parity = _mapping(raw.get("parity"), "parity")
    config = AccuracyConfig(
        FreshnessConfig(
            int(freshness["lineup_evidence_grace_days"]),
            int(freshness["live_leaderboard_max_age_days"]),
        ),
        DataFidelityConfig(
            int(fidelity["sample_size"]),
            str(fidelity["random_seed"]),
            int(fidelity["max_firecrawl_credits"]),
            int(fidelity["max_values_drawn"]),
            float(fidelity["max_undetermined_share"]),
        ),
        ReferenceConfig(
            int(reference["top_k"]),
            float(reference["minimum_rank_correlation"]),
            int(reference["minimum_common_models"]),
        ),
        SuiteConfig(test_paths=tuple(map(str, deterministic.get("test_paths") or ()))),
        SuiteConfig(
            python_test_paths=tuple(map(str, parity.get("python_test_paths") or ())),
            web_test_paths=tuple(map(str, parity.get("web_test_paths") or ())),
        ),
    )
    if config.freshness.lineup_evidence_grace_days < 0:
        raise ValueError("freshness.lineup_evidence_grace_days must be nonnegative")
    if config.freshness.live_leaderboard_max_age_days < 1:
        raise ValueError("freshness.live_leaderboard_max_age_days must be positive")
    if not 0 <= config.data_fidelity.max_firecrawl_credits <= 10:
        raise ValueError("data_fidelity.max_firecrawl_credits must be between 0 and 10")
    if config.data_fidelity.max_values_drawn < config.data_fidelity.sample_size:
        raise ValueError("data_fidelity.max_values_drawn must be at least sample_size")
    if not 0 <= config.data_fidelity.max_undetermined_share < 1:
        raise ValueError("data_fidelity.max_undetermined_share must be in [0, 1)")
    if config.reference.top_k < 1 or config.reference.minimum_common_models < 2:
        raise ValueError("reference top_k must be positive and minimum_common_models at least 2")
    return config


def _model_candidates(snapshot: Any) -> dict[str, list[str]]:
    result: dict[str, list[str]] = defaultdict(list)
    for candidate in snapshot.candidates():
        if snapshot.lifecycle(candidate) == "retired":
            continue
        result[snapshot.model_of(candidate)].append(candidate)
    return dict(result)


_LIVE_SOURCE_KINDS = frozenset({"live_leaderboard", "live-leaderboard", "live_board"})


def _evidence_record(snapshot: Any, row: Any) -> Mapping[str, Any]:
    record_id = getattr(row, "record_id", None)
    if record_id is None or not hasattr(snapshot, "record"):
        return {}
    try:
        record = snapshot.record(record_id)
    except (KeyError, TypeError):
        return {}
    return record if isinstance(record, Mapping) else {}


def _live_observation_date(
    snapshot: Any,
    row: Any,
    sources: Mapping[str, Any],
) -> tuple[bool, date | None]:
    """Classify a reading and return when the live board was observed.

    ``evaluated`` is deliberately not a live marker: it is also used for fixed
    benchmark runs. A live source kind makes the source metadata authoritative;
    an explicit ``observed`` date type means the evidence date is itself the
    observation date.
    """
    record = _evidence_record(snapshot, row)
    if record.get("not_published_since") not in (None, ""):
        return False, None
    date_type = getattr(row, "date_type", None) or record.get("date_type")
    source_kind = getattr(row, "source_kind", None) or record.get("source_kind")
    source_ids = set(getattr(row, "source_ids", ()) or ())
    refs = record.get("sources")
    if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
        source_ids.update(
            str(ref["source_id"])
            for ref in refs
            if isinstance(ref, Mapping) and ref.get("source_id")
        )
    if any(getattr(sources.get(source_id), "volatility", "static") == "live"
           for source_id in source_ids):
        return True, _observation_metadata_date(record)
    if source_kind in _LIVE_SOURCE_KINDS:
        return True, _observation_metadata_date(record)
    if date_type == "observed":
        return True, _day(getattr(row, "date", None) or record.get("evidence_date"))
    return False, None


def check_freshness(
    snapshot: Any,
    *,
    as_of: date,
    config: FreshnessConfig,
    sources: Mapping[str, Any] | None = None,
) -> LayerResult:
    """Gate lineup evidence and live-leaderboard observation age."""
    if sources is None:
        from decision.sources import load_sources

        sources = load_sources(ROOT / "registry" / "sources.yaml")
    problems: list[dict[str, Any]] = []
    models = _model_candidates(snapshot)
    seen_records: set[str] = set()
    marked_rows: set[str] = set()
    cited_records: set[tuple[str, str]] = set()
    cited_only_models = 0
    live_rows = 0
    for model_id, candidates in sorted(models.items()):
        released = _day(snapshot.fact(model_id, "model.release_date").value)
        evidence = [
            row
            for candidate in candidates
            for domain in snapshot.domain_ids()
            for row in snapshot.evidence_for_domain(candidate, domain)
            if getattr(row, "verified", False) or getattr(row, "cited", False)
        ]
        if evidence and not any(getattr(row, "verified", False) for row in evidence):
            cited_only_models += 1
        if (
            released is not None
            and (as_of - released).days > config.lineup_evidence_grace_days
            and not evidence
        ):
            problems.append(
                {
                    "model": model_id,
                    "release_date": released.isoformat(),
                    "reason": "no_admitted_domain_evidence",
                }
            )
        for row in evidence:
            key = row.record_id or f"{model_id}:{row.benchmark_id}:{row.date}:{row.value}"
            if getattr(row, "cited", False):
                cited_records.add((model_id, key))
            record = _evidence_record(snapshot, row)
            if record.get("not_published_since") not in (None, ""):
                marked_rows.add(key)
            live, observed = _live_observation_date(snapshot, row, sources)
            if key in seen_records or not live:
                continue
            seen_records.add(key)
            live_rows += 1
            if observed is None:
                problems.append(
                    {
                        "model": model_id,
                        "benchmark": row.benchmark_id,
                        "reason": "undated_live_leaderboard",
                    }
                )
            elif (as_of - observed).days > config.live_leaderboard_max_age_days:
                problems.append(
                    {
                        "model": model_id,
                        "benchmark": row.benchmark_id,
                        "observation_date": observed.isoformat(),
                        "age_days": (as_of - observed).days,
                        "reason": "stale_live_leaderboard",
                    }
                )
    status: Status = "fail" if problems else "pass"
    summary = (
        f"{len(models)} lineup models and {live_rows} dated live readings checked; "
        f"{len(cited_records)} domain records are cited, not machine-verified "
        f"({cited_only_models} models have only cited domain evidence); "
        f"{len(problems)} freshness failure(s)."
    )
    if marked_rows:
        summary += f" {len(marked_rows)} reading(s) are marked no longer published."
    return LayerResult(
        "freshness",
        status,
        True,
        summary,
        {"lineup_models": len(models), "live_readings": live_rows,
         "cited_domain_records": len(cited_records), "cited_only_models": cited_only_models,
         "failures": len(problems), "not_published_since": len(marked_rows)},
        problems,
    )


_VERDICT_LEVEL = {"fail": 0, "partial": 1, "pass": 2}


def load_recall_baseline(path: str | Path = DEFAULT_RECALL_BASELINE) -> RecallBaseline:
    path = Path(path)
    raw = _mapping(json.loads(path.read_text(encoding="utf-8")), str(path))
    if raw.get("schema_version") != 1:
        raise ValueError(f"{path}: schema_version must be 1")
    verdicts = _mapping(raw.get("verdicts"), f"{path}: verdicts")
    invalid = sorted(
        question_id
        for question_id, verdict in verdicts.items()
        if not isinstance(question_id, str) or verdict not in _VERDICT_LEVEL
    )
    if invalid:
        raise ValueError(f"{path}: invalid recall verdicts for {', '.join(invalid)}")
    as_of = _day(raw.get("as_of"))
    if as_of is None:
        raise ValueError(f"{path}: as_of must be an ISO date")
    snapshot = raw.get("snapshot")
    if not isinstance(snapshot, str) or not snapshot:
        raise ValueError(f"{path}: snapshot must be a non-empty string")
    reasons = _mapping(raw.get("frozen_image_reason", {}), f"{path}: frozen_image_reason")
    if any(
        key not in verdicts or not isinstance(reason, str) or not reason.strip()
        for key, reason in reasons.items()
    ):
        raise ValueError(f"{path}: frozen_image_reason must map question ids to non-empty reasons")
    return RecallBaseline(snapshot, as_of, dict(verdicts), dict(reasons))


def _recall_causes(question: Any) -> list[str]:
    labels = {"missing_data": "missing data", "engine_behavior": "engine behavior"}
    return sorted(
        {labels[finding.cause] for finding in question.findings if finding.severity != "pass"}
    )


def recall_ratchet(
    baseline: Mapping[str, RecallVerdict],
    questions: Sequence[Any],
    *,
    gating: bool,
    update_command: str,
    approved_baseline: Mapping[str, RecallVerdict] | None = None,
    frozen_image_reason: Mapping[str, str] | None = None,
    approved_frozen_image_reason: Mapping[str, str] | None = None,
) -> LayerResult:
    current = {row.id: row for row in questions}
    details: list[dict[str, Any]] = []
    reasons = frozen_image_reason or {}
    previous_reasons = approved_frozen_image_reason or {}
    missing_reasons = (
        []
        if frozen_image_reason is None
        else [
            question_id
            for question_id, verdict in sorted(baseline.items())
            if verdict != "pass" and not reasons.get(question_id, "").strip()
        ]
    )
    details.extend(
        {"id": question_id, "change": "missing_frozen_image_reason"}
        for question_id in missing_reasons
    )
    baseline_regressions = regressions = improvements = 0
    for question_id, before in sorted((approved_baseline or {}).items()):
        after = baseline.get(question_id)
        if after is not None and _VERDICT_LEVEL[after] >= _VERDICT_LEVEL[before]:
            continue
        # A changed reason is the reviewable exception to the merge-base minimum.
        # It only records the proposed verdict; it never excuses a live regression.
        if (
            after is not None
            and reasons.get(question_id, "").strip()
            and reasons[question_id] != previous_reasons.get(question_id)
        ):
            details.append(
                {
                    "id": question_id,
                    "change": "frozen_image_baseline_change",
                    "transition": f"{before} -> {after}",
                    "frozen_image_reason": reasons[question_id],
                }
            )
            continue
        baseline_regressions += 1
        details.append(
            {
                "id": question_id,
                "change": "baseline_regression",
                "transition": f"{before} -> {after or 'missing'}",
                "causes": ["proposed baseline"],
            }
        )
    for question_id in sorted(set(baseline) | set(current)):
        before = baseline.get(question_id)
        row = current.get(question_id)
        after = None if row is None else row.verdict
        if before is None or after is None:
            regressions += 1
            details.append(
                {
                    "id": question_id,
                    "change": "regression",
                    "transition": f"{before or 'missing'} -> {after or 'missing'}",
                    "causes": ["engine behavior"],
                }
            )
            continue
        delta = _VERDICT_LEVEL[after] - _VERDICT_LEVEL[before]
        if delta == 0:
            continue
        change = "improvement" if delta > 0 else "regression"
        regressions += int(delta < 0)
        improvements += int(delta > 0)
        details.append(
            {
                "id": question_id,
                "change": change,
                "transition": f"{before} -> {after}",
                "causes": _recall_causes(row),
            }
        )
    verdict_counts = {
        verdict: sum(row.verdict == verdict for row in questions)
        for verdict in ("pass", "partial", "fail")
    }
    counts = {
        **verdict_counts,
        "baseline_regressions": baseline_regressions,
        "regressions": regressions,
        "improvements": improvements,
    }
    changed = baseline_regressions + regressions + improvements + len(missing_reasons)
    if changed == 0:
        return LayerResult(
            "frozen_image_engine_recall",
            "pass",
            gating,
            f"All {len(questions)} frozen-image engine recall verdicts match the public baseline.",
            counts,
            details,
        )
    messages = []
    if missing_reasons:
        messages.append(f"{len(missing_reasons)} missing frozen_image_reason entries")
    if baseline_regressions:
        messages.append(f"{baseline_regressions} proposed baseline regression(s)")
    if regressions:
        messages.append(f"{regressions} recall regression(s)")
    if improvements:
        messages.append(
            f"{improvements} unrecorded improvement(s); update the baseline with: {update_command}"
        )
    return LayerResult(
        "frozen_image_engine_recall",
        "fail" if gating else "report",
        gating,
        "; ".join(messages) + ".",
        counts,
        details,
    )


_RECALL_APPROVAL_PATHS = frozenset({"tests/recall/expected.yaml", "tests/recall/README.md"})


def check_recall_approval(changed_paths: Sequence[str], labels: Sequence[str]) -> LayerResult:
    protected = sorted(
        path
        for path in changed_paths
        if path in _RECALL_APPROVAL_PATHS or path.startswith("tests/recall/specs/")
    )
    approved = "recall-approved" in labels
    failed = bool(protected) and not approved
    return LayerResult(
        "recall_approval",
        "fail" if failed else "pass",
        True,
        (
            "Protected recall inputs changed without the recall-approved label. "
            "Only Jamie may apply recall-approved."
            if failed
            else "Protected recall inputs are unchanged or the recall-approved label is present."
        ),
        {"protected_files": len(protected), "approved": int(approved)},
        protected,
    )


def _run_command(name: str, command: Sequence[str], *, cwd: Path) -> LayerResult:
    started = time.monotonic()
    completed = subprocess.run(
        list(command),
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(cwd)},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    duration = time.monotonic() - started
    output = completed.stdout.strip()
    tail = output.splitlines()[-20:]
    return LayerResult(
        name,
        "pass" if completed.returncode == 0 else "fail",
        True,
        f"Command exited {completed.returncode}: {' '.join(command)}",
        {"commands": 1, "failed": int(completed.returncode != 0)},
        {"command": list(command), "output_tail": tail},
        round(duration, 3),
    )


def deterministic_correctness(root: Path, config: SuiteConfig) -> LayerResult:
    result = _run_command(
        "deterministic_correctness",
        (sys.executable, "-m", "pytest", "-q", *config.test_paths),
        cwd=root,
    )
    output = result.details.get("output_tail", [])
    pytest_summary = next(
        (line for line in reversed(output) if " passed" in line or " failed" in line),
        result.summary,
    )
    return replace(
        result,
        summary=f"Existing decision-engine suites: {pytest_summary}",
        counts={"suites": len(config.test_paths), **result.counts},
    )


def output_parity(root: Path, config: SuiteConfig, include_web: bool = True) -> LayerResult:
    python_result = _run_command(
        "output_parity",
        (sys.executable, "-m", "pytest", "-q", *config.python_test_paths),
        cwd=root,
    )
    if not include_web:
        failed = python_result.status == "fail"
        return LayerResult(
            "output_parity",
            "fail" if failed else "pass",
            True,
            "Python output-parity suites passed."
            if not failed
            else "At least one output-parity suite failed.",
            {"commands": 1, "failed": int(failed)},
            [python_result.details],
            round(python_result.duration_seconds or 0, 3),
        )
    web_command = (
        "npm",
        "exec",
        "--",
        "vitest",
        "run",
        *config.web_test_paths,
    )
    web_result = _run_command("output_parity", web_command, cwd=root / "web")
    failed = python_result.status == "fail" or web_result.status == "fail"
    return LayerResult(
        "output_parity",
        "fail" if failed else "pass",
        True,
        "CLI/Worker byte parity and web-adapter spec mapping both passed."
        if not failed
        else "At least one output-parity suite failed.",
        {
            "commands": 2,
            "failed": int(python_result.status == "fail") + int(web_result.status == "fail"),
        },
        [python_result.details, web_result.details],
        round((python_result.duration_seconds or 0) + (web_result.duration_seconds or 0), 3),
    )


def _load_snapshot(root: Path, snapshot_file: Path | None, as_of: date, *,
                   private: bool = False):
    """``private``: the caller states ``root`` is the private data (MODEL-491's rule)."""
    from decision.snapshot import build_from_repo, load_built_snapshot, load_snapshot

    if snapshot_file is not None:
        return load_snapshot(snapshot_file, key=None, include_archive=False)
    built = build_from_repo(root, premier=root / "premier" / "slice-1.yaml", as_of=as_of,
                            private=private)
    return load_built_snapshot(built, include_archive=False, source="accuracy build")


def check_private_freshness(
    root: Path, *, as_of: date, config: FreshnessConfig, private: bool = False,
) -> LayerResult:
    """Check current data without publishing private records or parse errors."""
    from decision.sources import load_sources
    from pipeline.load import LoadError

    data_loggers = [logging.getLogger(name) for name in ("pipeline.load", "decision.snapshot")]
    logging_state = [logger.disabled for logger in data_loggers]
    for logger in data_loggers:
        logger.disabled = True
    try:
        if not all((root / directory).is_dir() for directory in ("models", "benchmarks")):
            raise ValueError("missing data directories")
        if not log_exists(root / "verification" / "log.jsonl"):  # or a segment (MODEL-599)
            raise ValueError("missing verification log")
        sources = load_sources(root / "registry" / "sources.yaml")
        if not sources:
            raise ValueError("empty source registry")
        snapshot = _load_snapshot(root, None, as_of, private=private)
        result = check_freshness(snapshot, as_of=as_of, config=config, sources=sources)
        if not result.counts["lineup_models"]:
            raise ValueError("empty lineup")
    except (OSError, ValueError, KeyError, TypeError, LoadError, yaml.YAMLError):
        raise ValueError("private freshness inputs could not be read") from None
    finally:
        for logger, disabled in zip(data_loggers, logging_state):
            logger.disabled = disabled
    return replace(result, summary="Private data: " + result.summary, details=[])


def _recall_update_command(as_of: date) -> str:
    return (
        "PYTHONPATH=$PWD python scripts/accuracy.py --update-recall-baseline "
        f"--date {as_of.isoformat()}"
    )


def linked_data_path(root: Path) -> str | None:
    """The first data path that is a symlink, or None on an ordinary checkout."""
    from pipeline.data_source import DATA_PATHS

    root = Path(root)
    for relative in DATA_PATHS:
        current = root
        for part in Path(relative).parts:
            current = current / part
            if current.is_symlink():
                return current.relative_to(root).as_posix()
    return None


def _refuse_linked_profile(root: Path, profile: str) -> None:
    if profile not in ("pr", "nightly"):
        return
    linked = linked_data_path(root)
    if linked is not None:
        raise SystemExit(f"{linked} is a symlink; use --profile data-pr")


def omitted_layers(profile: str) -> tuple[LayerResult, ...]:
    if profile != "data-pr":
        return ()
    return (
        LayerResult(
            "output_parity_web",
            "report",
            False,
            _DATA_PR_OMITTED_VITEST,
            {"omitted": 1},
        ),
        LayerResult(
            "frozen_image_engine_recall",
            "report",
            False,
            _DATA_PR_OMITTED_RECALL,
            {"omitted": 1},
        ),
    )


def run_golden(
    root: Path,
    snapshot_file: Path | None,
    as_of: date,
    *,
    gating: bool,
    approved_baseline_path: Path | None = None,
) -> LayerResult:
    from pipeline.recall_run import run

    with tempfile.TemporaryDirectory(prefix="modelspec-recall-") as temporary:
        result = run(
            root=root,
            snapshot_file=snapshot_file,
            output_dir=Path(temporary),
            report_date=as_of,
        )
    baseline = load_recall_baseline(root / "tests" / "recall" / "baseline.json")
    approved = (
        load_recall_baseline(approved_baseline_path)
        if approved_baseline_path is not None
        else None
    )
    return recall_ratchet(
        baseline.verdicts,
        result.questions,
        gating=gating,
        update_command=_recall_update_command(as_of),
        approved_baseline=None if approved is None else approved.verdicts,
        frozen_image_reason=baseline.frozen_image_reason,
        approved_frozen_image_reason=None if approved is None else approved.frozen_image_reason,
    )


def update_recall_baseline(
    *,
    root: Path,
    snapshot_file: Path | None,
    as_of: date,
    frozen_image_reason: Mapping[str, str] | None = None,
) -> RecallBaseline:
    linked = linked_data_path(root)
    if linked is not None:
        raise SystemExit(f"{linked} is a symlink; use --profile data-pr")
    from pipeline.recall_run import run

    path = root / "tests" / "recall" / "baseline.json"
    with tempfile.TemporaryDirectory(prefix="modelspec-recall-baseline-") as temporary:
        result = run(
            root=root,
            snapshot_file=snapshot_file,
            output_dir=Path(temporary),
            report_date=as_of,
        )
    verdicts = {row.id: row.verdict for row in result.questions}
    previous = load_recall_baseline(path) if path.is_file() else None
    reasons = dict(previous.frozen_image_reason) if previous is not None else {}
    supplied_reasons = _mapping(frozen_image_reason or {}, "frozen_image_reason")
    if any(
        key not in verdicts or not isinstance(reason, str) or not reason.strip()
        for key, reason in supplied_reasons.items()
    ):
        raise ValueError("frozen_image_reason must map current question ids to non-empty reasons")
    reasons.update(supplied_reasons)
    reasons = {key: reason for key, reason in reasons.items() if verdicts.get(key) != "pass"}
    missing = [
        key
        for key, verdict in verdicts.items()
        if verdict != "pass" and not reasons.get(key, "").strip()
    ]
    if missing:
        raise ValueError("frozen_image_reason required for " + ", ".join(missing))
    if previous is not None:
        comparison = recall_ratchet(
            previous.verdicts,
            result.questions,
            gating=True,
            update_command=_recall_update_command(as_of),
        )
        regressions = [
            row
            for row in comparison.details
            if row["change"] == "regression"
            and (
                not reasons.get(row["id"], "").strip()
                or reasons[row["id"]] == previous.frozen_image_reason.get(row["id"])
            )
        ]
        if regressions:
            transitions = ", ".join(f"{row['id']} {row['transition']}" for row in regressions)
            raise ValueError(f"refusing to lower the recall baseline: {transitions}")
    payload = {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "snapshot": result.snapshot_id,
        "generated_by": _recall_update_command(as_of),
        "verdicts": verdicts,
        "frozen_image_reason": reasons,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return load_recall_baseline(path)


def claim_category(claim: Any) -> Literal["fact", "evidence", "offering"]:
    if claim.target.kind == "evidence":
        return "evidence"
    if claim.field.startswith("offering."):
        return "offering"
    return "fact"


def sample_verified_claims(claims: Sequence[Any], *, size: int, seed: str) -> list[Any]:
    """Choose a repeatable random sample, representing every available value category."""
    if size < 1:
        raise ValueError("sample size must be positive")
    rng = random.Random(seed)
    groups: dict[str, list[Any]] = defaultdict(list)
    for claim in claims:
        groups[claim_category(claim)].append(claim)
    for rows in groups.values():
        rng.shuffle(rows)
    selected: list[Any] = []
    categories = [name for name in ("fact", "evidence", "offering") if groups[name]]
    while len(selected) < min(size, len(claims)):
        progressed = False
        for name in categories:
            if groups[name] and len(selected) < size:
                selected.append(groups[name].pop())
                progressed = True
        if not progressed:
            break
    return selected


def _latest_collected_claims(path: Path) -> list[Any]:
    """The latest filed claim per target, ordered as ``decision.verify.Queue`` orders the
    queue: by ``at`` (no zone means UTC), a later line on a tie. A ``retired`` event drops
    the target until a later ``collected`` files it again (MODEL-557), so a backdated
    retirement never hides a newer claim."""
    from decision.verify import Claim

    def event_time(event: dict[str, Any]) -> datetime:
        at = datetime.fromisoformat(event["at"])
        return at if at.tzinfo is not None else at.replace(tzinfo=UTC)

    # The legacy file, then its monthly segments in name order (MODEL-599).
    events = [json.loads(line) for line in iter_lines(path) if line.strip()]
    events = [e for e in events if e.get("event") in ("collected", "retired")]
    latest: dict[tuple[str, str], Claim] = {}
    for _, event in sorted(enumerate(events), key=lambda pair: (event_time(pair[1]), pair[0])):
        if event["event"] == "retired":
            target = event["target"]
            latest.pop((target["kind"], target["id"]), None)
            continue
        claim = Claim.from_dict(event["claim"])
        latest[(claim.target.kind, claim.target.id)] = claim
    return list(latest.values())


def _verified_claims(root: Path, *, private: bool = False) -> list[tuple[Any, str]]:
    """Each verified claim with the method of the verification that admitted it. ``private``:
    the caller states ``root`` is the private data (MODEL-491's counting rule)."""
    from decision.model import value_hash
    from decision.verify import VerificationLog

    directory = root / "verification"
    latest = VerificationLog(directory, private=private).latest()
    claims = _latest_collected_claims(directory / "queue" / "events.jsonl")
    return [
        (claim, record.verifier.method)
        for claim in claims
        if (record := latest.get((claim.target.kind, claim.target.id))) is not None
        and record.outcome == "verified"
        and record.target.value_hash == value_hash(claim.value)
    ]


def _private_corrections(
    root: Path, private: Path, as_of: date, *, rules: bool = False
) -> dict[tuple[str, str], tuple[Any, date, date]]:
    """Match frozen targets to independently verified, newer private values."""
    from decision.verify import VerificationLog

    for path in (private / "verification" / "log.jsonl",
                 private / "verification" / "queue" / "events.jsonl"):
        if not log_exists(path):  # the legacy file or a monthly segment (MODEL-599)
            raise ValueError("private correction checkout is missing verification records")
    public_log = VerificationLog(root / "verification").latest()
    try:
        # ``rules`` (``--private-data``): MODEL-491's counting rule; off, main's.
        private_log = VerificationLog(private / "verification", private=rules).latest()
        private_claims = _verified_claims(private, private=rules)
    except (ValueError, KeyError, TypeError):
        raise ValueError("private correction verification records could not be read") from None
    corrections = {}
    for claim, _ in private_claims:
        key = (claim.target.kind, claim.target.id)
        previous = public_log.get(key)
        current = private_log[key]
        if (claim.target.kind == "fact" and previous is not None
                and previous.date < current.date <= as_of
                and previous.target.value_hash != current.target.value_hash):
            corrections[key] = (claim, previous.date, current.date)
    return corrections


def _private_queue_view(path: Path, as_of: date) -> dict[tuple[str, str], dict[str, Any]]:
    """Per target, the private queue as of the end of ``as_of`` (UTC), in ``Queue`` order.

    Events after the cutoff are dropped first, then events are ordered by UTC instant, a
    later line on a tie. Each entry holds ``last`` (the latest event), ``claim`` (the latest
    filed claim, ``None`` once retired) and ``since_check`` (``collected`` events since the
    check before ``last``).
    """
    from decision.verify import Claim

    if not log_exists(path):
        return {}
    cutoff = datetime.combine(as_of, datetime.max.time(), tzinfo=UTC)

    def event_time(event: dict[str, Any]) -> datetime:
        at = datetime.fromisoformat(event["at"])
        return (at if at.tzinfo is not None else at.replace(tzinfo=UTC)).astimezone(UTC)

    # The legacy file, then its monthly segments in name order (MODEL-599).
    events = [json.loads(line) for line in iter_lines(path) if line.strip()]
    events = [e for e in events if e.get("event") in ("collected", "retired", "checked")
              and event_time(e) <= cutoff]
    view: dict[tuple[str, str], dict[str, Any]] = {}
    for _, event in sorted(enumerate(events), key=lambda pair: (event_time(pair[1]), pair[0])):
        target = event["claim"]["target"] if event["event"] == "collected" else event["target"]
        entry = view.setdefault((target["kind"], target["id"]),
                                {"last": None, "claim": None, "since_check": 0, "pending": 0})
        if event["event"] == "collected":
            entry["claim"] = Claim.from_dict(event["claim"])
            entry["pending"] += 1
        elif event["event"] == "retired":
            entry["claim"], entry["pending"] = None, 0
        else:
            entry["since_check"], entry["pending"] = entry["pending"], 0
        entry["last"] = {**event, "at_utc": event_time(event)}
    return view


#: Why a draw the private data has moved on from is replaced (MODEL-575).
SUPERSEDED_RECITED = "superseded_private_sources"
SUPERSEDED_RETIRED = "retired_in_private_data"


def _same_fact(frozen: Any, private: Any) -> bool:
    """The private claim states the frozen claim's value for the same scope."""
    from decision.model import value_hash
    from decision.registry import UnknownIdError, facet

    same_unit = frozen.unit == private.unit
    if not same_unit and (frozen.unit is None or private.unit is None):
        # An omitted unit is the facet's unit, as ``verify_fidelity_sample`` reads it.
        try:
            unit = facet(frozen.field).unit
        except UnknownIdError:
            unit = None
        same_unit = unit is not None and (frozen.unit or unit) == (private.unit or unit)
    return (value_hash(frozen.value) == value_hash(private.value)
            and same_unit
            and all(getattr(frozen, field) == getattr(private, field)
                    for field in ("subject", "field", "conditions", "base_model")))


def _private_supersessions(
    root: Path, private: Path, as_of: date
) -> dict[tuple[str, str], tuple[str, frozenset[str], date, date, Any]]:
    """Frozen targets the private data has moved on from without a new value (MODEL-575).

    Read as of the end of ``as_of`` (UTC). A target is superseded when either holds:

    - ``SUPERSEDED_RECITED``: its latest private queue event checks the latest filed claim
      as ``verified`` or ``cited`` (a cite-only re-home, as MODEL-556 filed them; the
      nightly counts ``cited`` as not machine-verified, never as a failure), after the
      frozen record's date; exactly one claim was filed since the check before it, so the
      check can only be of that claim; and that claim states the frozen value for the same
      scope and unit (``_same_fact``) on a different set of sources. A changed value is
      left to ``_private_corrections``.
    - ``SUPERSEDED_RETIRED``: its latest private queue event retires it, after the frozen
      record's date.

    Each entry carries the source ids the private version cites (none when retired) and
    that claim (``None`` when retired). The queue's ``checked`` event names no claim, so it
    is only a hint: the caller re-verifies the private claim on fresh copies of its sources
    before it excuses anything, and excuses a draw only when none of them is a failed one.
    """
    from decision.verify import VerificationLog

    public_log = VerificationLog(root / "verification").latest()
    try:
        view = _private_queue_view(private / "verification" / "queue" / "events.jsonl", as_of)
    except (ValueError, KeyError, TypeError):
        raise ValueError("private correction verification records could not be read") from None
    public_claims = {
        (claim.target.kind, claim.target.id): claim
        for claim, _ in _verified_claims(root)
    }
    superseded: dict[tuple[str, str], tuple[str, frozenset[str], date, date, Any]] = {}
    for key, entry in view.items():
        frozen, previous, last = public_claims.get(key), public_log.get(key), entry["last"]
        if frozen is None or previous is None or last is None:
            continue
        on = last["at_utc"].date()
        if not previous.date < on:
            continue
        if last["event"] == "retired":
            superseded[key] = (SUPERSEDED_RETIRED, frozenset(), previous.date, on, None)
            continue
        claim = entry["claim"]
        if (last["event"] != "checked" or last.get("outcome") not in ("verified", "cited")
                or claim is None or entry["since_check"] != 1 or not _same_fact(frozen, claim)):
            continue
        cited = frozenset(source.source_id for source in claim.sources)
        if cited != frozenset(source.source_id for source in frozen.sources):
            superseded[key] = (SUPERSEDED_RECITED, cited, previous.date, on, claim)
    return superseded


#: Terms-register refusals (MODEL-509). Loud whatever the private data says.
_REFUSAL_CATEGORIES = frozenset({"redirect_unclassified", "terms_register_unreadable"})


def _excused_by_private_data(
    key: tuple[str, str],
    rows: Sequence[Mapping[str, Any]],
    superseded: Mapping[tuple[str, str], tuple[str, frozenset[str], date, date, Any]],
    *,
    private_urls: Mapping[str, str] | None = None,
    healthy: Collection[str] = (),
) -> bool:
    """True when this draw's failed sources are all ones its private version dropped.

    At least one source must have failed this fetch. No failed source may be a
    terms-register refusal (MODEL-509), and none may share a source id or canonical URL
    with a source the private version cites. Every source the private version cites must
    be registered in the private data (``private_urls``) and have fetched a copy this run
    (``healthy``): a broken replacement never excuses a broken original.
    """
    from decision.sources import canonical_url

    entry = superseded.get(key)
    if entry is None:
        return False
    private_urls = private_urls or {}
    cited = entry[1]
    if any(sid not in private_urls or sid not in healthy for sid in cited):
        return False
    cited_urls = {canonical_url(private_urls[sid]) for sid in cited}
    failed = [row for row in rows if row["error_category"] is not None]
    return bool(failed) and all(
        row["error_category"] not in _REFUSAL_CATEGORIES
        and row["source_id"] not in cited
        and canonical_url(str(row["url"])) not in cited_urls
        for row in failed
    )


def _healthy_private_sources(
    source_ids: Collection[str],
    sources: Mapping[str, Any],
    *,
    store: Any,
    fetcher: Any,
    as_of: date,
) -> dict[str, tuple[str, datetime, list[str]]]:
    """The private sources that fetched a copy by plain HTTP this run, as the nightly fetches
    every source (MODEL-575), with that copy's ref, read time and resolved URLs. A shell,
    a refusal, an error or a missing registration is not healthy. Shell status is judged
    again once every fetch of this call is in: two different URLs on one host that return
    identical bytes are both shells (MODEL-519's same-bytes rule), so neither is healthy,
    whichever was fetched first. Nothing is reported per source: only the excuse depends on
    it."""
    from urllib.parse import urlsplit

    from decision.sources import canonical_url, fingerprint_bytes, recheck, shell_alias_urls

    wanted = sorted(sid for sid in source_ids if sid in sources)
    if not wanted:
        return {}
    report = recheck(
        [sources[sid].model_copy(update={"fetch": "http"}) for sid in wanted], {}, (),
        fetcher=fetcher, store=store,
        now=datetime.combine(as_of, datetime.min.time(), tzinfo=UTC),
    )
    fetched: dict[str, tuple[str, str, str]] = {}
    for sid in wanted:
        response = report.fetches.get(sid)
        if response is not None and response.outcome == "ok" and response.body is not None:
            url = canonical_url(str(sources[sid].url))
            fetched[sid] = (urlsplit(url).hostname or "", fingerprint_bytes(response.body), url)
    shells = {
        sid for sid, (host, digest, url) in fetched.items()
        if any(other != sid and other_host == host and other_digest == digest
               and other_url != url
               and other_url not in shell_alias_urls(sources[sid], sources.values())
               for other, (other_host, other_digest, other_url) in fetched.items())
    }
    return {
        sid: (state.snapshot.copy_ref, state.snapshot.retrieved_at,
              list(report.fetches[sid].resolved_urls))
        for sid, state in report.states.items()
        if state.snapshot is not None and sid not in shells
    }


def _private_version_reads(
    claim: Any,
    copies: Mapping[str, tuple[str, datetime, list[str]]],
    sources: Mapping[str, Any],
    *,
    store: Any,
    extractors: Sequence[Any],
    today: date,
) -> bool:
    """The private claim, pinned to this run's copies of its sources (ref, read time and
    resolved URLs all from this run, none from the queue), reads as ``verified`` by a
    nightly reader, or as ``cited`` when the engine's own cite-only rule grants it and this
    run's store holds a citation record for a fresh copy at its registered URL (the nightly
    never fails a ``cited`` draw either). A retirement (``claim`` is ``None``) needs no read.
    Anything else, an exception or a reader the nightly does not run included, keeps the
    draw (MODEL-575)."""
    from decision.verify import StoredRegions, verify

    if claim is None:
        return True
    if any(source.source_id not in copies for source in claim.sources):
        return False
    pinned = replace(claim, sources=tuple(
        source.model_copy(update={
            "snapshot_ref": copies[source.source_id][0],
            "retrieved_at": copies[source.source_id][1],
            "resolved_urls": copies[source.source_id][2],
        })
        for source in claim.sources
    ))
    try:
        result = verify(pinned, StoredRegions(store, sources), extractors, today=today)
        if result.outcome == "cited":
            return any(
                store.citation(copies[source.source_id][0],
                               url=str(sources[source.source_id].url)) is not None
                for source in claim.sources
            )
    except Exception:  # noqa: BLE001  (a failed private re-read only keeps the draw)
        return False
    return result.outcome == "verified"


def _superseded_detail(
    claim: Any,
    entry: tuple[str, frozenset[str], date, date, Any],
    rows: list[dict[str, Any]],
    source_urls: Mapping[str, str],
    today: date,
) -> dict[str, Any]:
    """The sample row of an excused draw: the frozen claim's sources only, no private ids."""
    from decision.verify import ref_str

    reason, _, public_date, private_date, _ = entry
    return {
        "target": ref_str(claim.target),
        "category": claim_category(claim),
        "outcome": "public_image_lag",
        "diff": [],
        "reason": reason,
        "source_urls": sorted(
            {source_urls[s.source_id] for s in claim.sources if s.source_id in source_urls}
        ),
        "sources": rows,
        "read_date": today.isoformat(),
        "verifier": None,
        "private_correction": {
            "public_verified_date": public_date.isoformat(),
            "superseded_date": private_date.isoformat(),
        },
    }


#: What the nightly can say about one re-read value. ``verified``, ``mismatch`` and
#: ``unreachable`` are ``decision.verify``'s. ``undetermined`` is a re-read in which
#: no nightly reader found the value at all. It is never a pass: finding nothing
#: says nothing about the value either way. Its reason is one of
#:
#: - ``source_unchanged``: the source returned the very bytes the value was
#:   verified against, by a method the nightly cannot perform (a retained-source
#:   proof, an LLM read, a derived recompute);
#: - ``source_changed``: the source has changed since. The value is re-queued for
#:   re-collection, not logged as a mismatch that would quarantine it.
#: - ``render_required``: every source of the claim refused plain HTTP, and each is
#:   declared rendered or answered a shell from a render-only host (MODEL-575). A 403
#:   from a page that needs a renderer says nothing about the value, so the draw is
#:   replaced. A failed ``fetch: http`` source stays ``unreachable``.
#: - ``missing_source_metadata``: an evidence reading lacks a recognised unit or
#:   the optional scoring metadata needed to determine agreement.
#: ``public_image_lag`` is an older public fact superseded by a newer verified
#: private value. It replaces a draw and does not count as assessed or undetermined.
#: ``cited`` is counted separately when retention policy prevents verification.
FIDELITY_OUTCOMES = ("verified", "mismatch", "unreachable", "undetermined", "public_image_lag")
_FIDELITY_FAILURES = ("mismatch", "unreachable")
_ASSESSED = ("verified", "mismatch", "unreachable")
Unread = Literal[
    "source_unchanged", "source_changed", "mismatch", "render_required", "redirect_unclassified",
]


def _oll_projection(url: str, raw: bytes) -> bytes:
    """Rebuild ``hf-result-projection@1`` from a fetched Open LLM Leaderboard result."""
    from decision.sources import fingerprint_bytes
    from pipeline import oll_projection as oll

    for version, (repository, revision) in oll.DATASETS.items():
        marker = f"/{repository}/resolve/{revision}/"
        if marker in url:
            path = url.split(marker, 1)[1]
            extract = oll.extract_v1_scores if version == "v1" else oll.extract_v2_scores
            identity, evaluated, scores = extract(json.loads(raw), path)
            return oll.project_result(
                identity, evaluated, scores, source_url=url, raw_ref=fingerprint_bytes(raw)
            )
    raise ValueError(f"not a pinned Open LLM Leaderboard result: {url}")


#: Collectors whose retained copy is a projection of the fetched page, and how to
#: rebuild it. While the page is unchanged the rebuild is byte-identical.
_PROJECTIONS = {"hf-result-projection@1": _oll_projection}

#: Hosts that serve a page only to a renderer (MODEL-575): plain HTTP gets a script shell,
#: whatever the page says. A shell whose fetch ends on one of these hosts says nothing about
#: the value, so it is ``render_required``, not a failing ``shell_page``. Only a shell
#: qualifies: an HTTP error, a timeout or a refusal from such a host still fails.
RENDER_ONLY_HOSTS = frozenset({"aistudio.google.com"})


def _lands_on_render_only_host(url: str, resolved_urls: Sequence[str]) -> bool:
    """The fetch of ``url`` ended (after any redirects) on a render-only host."""
    from urllib.parse import urlsplit

    final = resolved_urls[-1] if resolved_urls else url
    return (urlsplit(str(final)).hostname or "").lower() in RENDER_ONLY_HOSTS


def _read_nothing(result: Any) -> bool:
    """No reader found the value, as opposed to finding a different one.

    A mismatch only on conditions (effort, harness, date) the source does not state
    is a mismatch: the value itself was read.
    """
    from decision.verify import CONDITION_KEYS

    return result.outcome == "skipped" or (
        result.outcome == "mismatch"
        and all(diff.found is None for diff in result.diffs)
        and any(diff.field not in CONDITION_KEYS for diff in result.diffs)
    )


def _has_current_reading(result: Any) -> bool:
    """Unsupported kinds and incomplete evidence do not establish current values."""
    return result.outcome == "verified" or (
        result.outcome == "mismatch"
        and not _read_nothing(result)
        and not _incomplete_evidence_reading(result)
        and any(diff.field != "source_kind" for diff in result.diffs)
    )


def _incomplete_evidence_reading(result: Any) -> bool:
    """Missing source metadata cannot establish an evidence disagreement."""
    from decision.verify import UNITS, parse_quantity

    if result.target.kind != "evidence" or result.outcome != "mismatch" or not result.diffs:
        return False
    for diff in result.diffs:
        if diff.field in {"effort", "date", "interval", "n"} and diff.found is None:
            continue
        if diff.field == "unit" and isinstance(diff.found, str):
            quantity = parse_quantity(diff.found)
            if quantity is not None and quantity.unit not in UNITS:
                continue
        return False
    return True


def verify_fidelity_sample(
    claims: Sequence[Any],
    *,
    regions: Any,
    extractors: Sequence[Any],
    queue: Any,
    log: Any,
    today: date,
    source_urls: Mapping[str, str],
    unread: Mapping[tuple[str, str], Unread] | None = None,
    fetch_diagnostics: Mapping[tuple[str, str], list[dict[str, Any]]] | None = None,
    private_corrections: Mapping[tuple[str, str], tuple[Any, date, date]] | None = None,
    correction_catalogue: Path | None = None,
) -> LayerResult:
    """Re-read sampled claims and route failures through MODEL-140's recrawl queue.

    ``unread`` says what a claim is when no reader finds its value: ``undetermined``
    because its source is unchanged or changed (the default), or a ``mismatch``.
    ``render_required`` turns ``unreachable`` into ``undetermined``: the draw is
    replaced, and it is not logged, checked, or re-queued. So does
    ``redirect_unclassified``: every failed source was refused at the terms register
    before any request, so the fetch says nothing about the value (MODEL-608).
    A current reading must support a matching private correction before reporting
    ``public_image_lag``. With no usable current reading the prior private proof
    can replace the draw. Lag never writes a verification or changes the queue.
    ``correction_catalogue`` is the private tree: in the corrected re-read, a published
    model name the public cards lack is resolved against its cards, since a private
    correction can name models only it holds (MODEL-608).
    """
    from decision.verify import Diff, fallback_catalogue, ref_str, verify

    unread = unread or {}
    now = datetime.now(UTC)
    details = []
    counts = dict.fromkeys(FIDELITY_OUTCOMES, 0)
    for claim in claims:
        result = verify(claim, regions, extractors, today=today)
        outcome, undetermined = result.outcome, None
        key = (claim.target.kind, claim.target.id)
        correction_details = None
        if _incomplete_evidence_reading(result):
            outcome, undetermined = "undetermined", "missing_source_metadata"
        elif (
            result.outcome == "mismatch" and result.diffs and all(
                diff.field == "source_kind" and diff.found == "unknown" for diff in result.diffs
            )
        ) or (_read_nothing(result) and claim.field.startswith("offering.subscription.")):
            outcome = "undetermined"
            undetermined = unread.get(key, "source_changed")
            if undetermined == "mismatch":
                undetermined = "source_unchanged"
        elif _read_nothing(result):
            undetermined = unread.get(key, "source_changed")
            if undetermined == "mismatch":
                # The queue records what the nightly concluded, not verify's "skipped".
                outcome, undetermined = "mismatch", None
                result = replace(result, outcome="mismatch")
            else:
                outcome = "undetermined"
        elif outcome == "unreachable" and unread.get(key) in (
                "render_required", "redirect_unclassified"):
            outcome, undetermined = "undetermined", unread[key]
        if outcome != "cited" and key in (private_corrections or {}):
            correction, public_date, private_date = private_corrections[key]
            same_unit = claim.unit == correction.unit
            if not same_unit and (claim.unit is None or correction.unit is None):
                from decision.registry import UnknownIdError, facet

                try:
                    unit = facet(claim.field).unit
                except UnknownIdError:
                    unit = None
                same_unit = unit is not None and (claim.unit or unit) == (correction.unit or unit)
            same_fact = all(
                getattr(claim, field) == getattr(correction, field)
                for field in ("subject", "field", "conditions", "base_model")
            )
            if same_fact and same_unit:
                correction_details = {
                    "public_verified_date": public_date.isoformat(),
                    "verified_date": private_date.isoformat(),
                }
                with fallback_catalogue(correction_catalogue):
                    corrected = verify(
                        replace(claim, value=correction.value,
                                unit=correction.unit if correction.unit is not None
                                else claim.unit),
                        regions, extractors, today=today,
                    )
                if corrected.outcome == "verified" or (
                    not _has_current_reading(result) and not _has_current_reading(corrected)
                ):
                    outcome = "public_image_lag"
                    undetermined = "newer_verified_private_correction"
                elif not _has_current_reading(result) or result.outcome == "verified":
                    diffs = (Diff("private_correction", "supported", "not_supported"),)
                    verification = result.verification
                    if verification is not None:
                        verification = verification.model_copy(update={
                            "outcome": "mismatch",
                            "diff": json.dumps([diff.to_dict() for diff in diffs]),
                        })
                    result = replace(
                        result, outcome="mismatch", diffs=diffs, verification=verification,
                        reason="private_correction_not_supported",
                    )
                    outcome, undetermined = "mismatch", None
        if outcome == "cited":
            counts.setdefault("cited", 0)
        counts[outcome] += 1
        if outcome in ("verified", *_FIDELITY_FAILURES) and result.verification is not None:
            log.append(result.verification)
        if outcome in _FIDELITY_FAILURES:
            queue.checked(result, at=now)
        elif undetermined == "source_changed":
            queue.requeue([claim.target], at=now)
        detail = {
            "target": ref_str(result.target),
            "category": claim_category(claim),
            "outcome": outcome,
            "diff": [row.to_dict() for row in result.diffs],
            "reason": undetermined or result.reason,
            "source_urls": sorted(
                {
                    source_urls[source.source_id]
                    for source in claim.sources
                    if source.source_id in source_urls
                }
            ),
            "sources": (fetch_diagnostics or {}).get(key, [
                {
                    "source_id": source.source_id,
                    "url": source_urls.get(source.source_id),
                    "transport": None,
                    "http_status": None,
                    "error_category": "not_recorded",
                    "copy_ref": source.snapshot_ref,
                    "cited_copy_ref": source.snapshot_ref,
                    **({"retrieved_at": source.retrieved_at.isoformat()}
                       if source.retrieved_at is not None else {}),
                    **({"resolved_urls": list(map(str, source.resolved_urls))}
                       if source.resolved_urls else {}),
                }
                for source in claim.sources
            ]),
            "read_date": today.isoformat(),
            "verifier": result.verification.verifier.model_dump()
                if result.verification is not None and outcome in _ASSESSED
            else None,
        }
        if correction_details is not None:
            detail["private_correction"] = correction_details
        details.append(detail)
    failed = sum(counts[name] for name in _FIDELITY_FAILURES)
    cited = counts.get("cited", 0)
    return LayerResult(
        "data_fidelity",
        "fail" if failed else "pass",
        True,
        f"Re-read {len(claims) - cited} verified values from current source copies; "
        f"{failed} did not verify."
        + (f" {cited} cited value(s) were not machine-verified." if cited else ""),
        counts,
        details,
    )


def _current_copies(
    batch: Sequence[tuple[Any, str]],
    *,
    sources: Mapping[str, Any],
    store: Any,
    fetcher: Any,
    as_of: date,
    nightly_methods: frozenset[str],
    fetch_diagnostics: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[list[Any], dict[tuple[str, str], Unread]]:
    """Fetch each claim's sources with plain HTTP and pin the claim to the new copies.

    A projected copy is rebuilt from the fetch. When no reader finds a claim's value
    in the very bytes it was verified against, that is a ``mismatch`` if a nightly
    reader performed the verification (the reader regressed), and otherwise
    undetermined with ``source_unchanged``. When every source of the claim failed
    this fetch and each is declared ``FetchMode.RENDERED`` or answered a shell from a
    render-only host (``RENDER_ONLY_HOSTS``), the unread reason is ``render_required``.
    Such a shell's diagnostic row says ``render_required``, never ``shell_page``. When
    every failed source was refused at the terms register for a host with no class
    (``redirect_unclassified``, no request made, no bytes kept), the unread reason is
    ``redirect_unclassified`` (MODEL-608). An unreadable register is never that.
    """
    from decision.model import SourceRef
    from decision.sources import FetchMode, recheck, refusal_reason

    selected = {source.source_id for claim, _ in batch for source in claim.sources}
    report = recheck(
        [sources[source_id].model_copy(update={"fetch": "http"}) for source_id in sorted(selected)],
        {},
        (),
        fetcher=fetcher,
        store=store,
        now=datetime.combine(as_of, datetime.min.time(), tzinfo=UTC),
    )
    fetched = {
        source_id: state.snapshot.copy_ref
        for source_id, state in report.states.items()
        if state.snapshot is not None
    }
    current: list[Any] = []
    unread: dict[tuple[str, str], Unread] = {}

    def error_category(source_id: str) -> str | None:
        response = report.fetches[source_id]
        if (refused := refusal_reason(response)) is not None:
            # Refused at the terms register (MODEL-509): its own category, so the
            # layer counts it; never a plain transport error.
            return refused.partition(":")[0]
        if response.status is not None and response.status >= 400:
            return "http_error"
        if response.error:
            return "timeout" if response.error.startswith("timeout:") else "transport_error"
        if source_id in fetched:
            return None
        category = next(
            (row.reason for row in report.skipped if row.source_id == source_id), "no_copy")
        if category.startswith("shell_page:"):
            # Bytes that are a shell (MODEL-519): its own category, unless the fetch
            # ended on a host that serves only a renderer (MODEL-575).
            category = (
                "render_required"
                if _lands_on_render_only_host(
                    str(sources[source_id].url), report.fetches[source_id].resolved_urls)
                else "shell_page"
            )
        return category

    for claim, method in batch:
        project = _PROJECTIONS.get(claim.collector.method)
        refs: dict[str, str] = {}
        for source in claim.sources:
            ref = fetched.get(source.source_id)
            if ref is not None and project is not None and store.citation(ref) is None:
                try:
                    ref = store.put(project(str(sources[source.source_id].url), store.get(ref)), source_url=str(sources[source.source_id].url))
                except (KeyError, TypeError, ValueError):
                    pass
            if ref is not None:
                refs[source.source_id] = ref
        current.append(
            replace(
                claim,
                sources=tuple(
                    SourceRef.model_validate({
                        **source.model_dump(mode="json"),
                        "snapshot_ref": refs[source.source_id],
                        "retrieved_at": report.states[source.source_id].snapshot.retrieved_at,
                        "resolved_urls": list(dict.fromkeys([
                            *map(str, source.resolved_urls),
                            *report.fetches[source.source_id].resolved_urls,
                        ])),
                    })
                    if source.source_id in refs
                    else source
                    for source in claim.sources
                ),
            )
        )
        failed = [s.source_id for s in claim.sources if s.source_id not in fetched]
        key = (claim.target.kind, claim.target.id)
        if fetch_diagnostics is not None:
            diagnostics = []
            for source in claim.sources:
                response = report.fetches[source.source_id]
                observed = report.states[source.source_id].snapshot
                resolved_urls = list(dict.fromkeys([
                    *map(str, source.resolved_urls), *response.resolved_urls,
                ]))
                diagnostics.append({
                    "source_id": source.source_id,
                    "url": str(sources[source.source_id].url),
                    "declared_fetch": str(sources[source.source_id].fetch),
                    "transport": "http",
                    "http_status": response.status,
                    "error_category": error_category(source.source_id),
                    "copy_ref": refs.get(source.source_id),
                    "cited_copy_ref": source.snapshot_ref,
                    **({"retrieved_at": observed.retrieved_at.isoformat()} if observed else {}),
                    **({"resolved_urls": resolved_urls} if resolved_urls else {}),
                })
            fetch_diagnostics[key] = diagnostics
        if failed and len(failed) == len(claim.sources) and all(
            error_category(source_id) == "redirect_unclassified" for source_id in failed
        ):
            # Checked first, so a refusal is named as one even on a rendered source.
            unread[key] = "redirect_unclassified"
        elif failed and len(failed) == len(claim.sources) and all(
            sources[source_id].fetch == FetchMode.RENDERED
            or error_category(source_id) == "render_required"
            for source_id in failed
        ):
            unread[key] = "render_required"
        else:
            same_bytes = all(refs.get(s.source_id) == s.snapshot_ref for s in claim.sources)
            unread[key] = (
                ("mismatch" if method in nightly_methods else "source_unchanged")
                if same_bytes
                else "source_changed"
            )
    return current, unread


def fidelity_verdict(
    counts: Mapping[str, int], *, drawn: int, wanted: int, config: DataFidelityConfig
) -> tuple[Status, str, float]:
    """Fail on a value that did not verify, on fewer than N assessed values, and on
    more undetermined draws than ``max_undetermined_share``."""
    assessed = sum(counts[name] for name in _ASSESSED)
    failed = sum(counts[name] for name in _FIDELITY_FAILURES)
    cited = counts.get("cited", 0)
    current_draws = drawn - counts.get("public_image_lag", 0) - cited
    share = counts["undetermined"] / current_draws if current_draws else 0.0
    summary = (
        f"Re-read {assessed} verified values from current source copies; "
        f"{failed} did not verify. {counts['undetermined']} of {current_draws} draws "
        f"({share:.0%}) were undetermined: no nightly reader found the value."
    )
    if cited:
        summary += f" {cited} cited value(s) were not machine-verified."
    status: Status = "fail" if failed else "pass"
    if assessed < wanted:
        status = "fail"
        summary += f" Only {assessed} of {wanted} values could be assessed."
    if share > config.max_undetermined_share:
        status = "fail"
        summary += f" That is above the {config.max_undetermined_share:.0%} limit."
    return status, summary, share


def data_fidelity(
    root: Path,
    *,
    as_of: date,
    config: DataFidelityConfig,
    sample_size: int | None = None,
    seed: str | None = None,
    llm_reader: str | None = None,
    private_data_root: Path | None = None,
    private: bool = False,
    private_root_rules: bool = False,
) -> LayerResult:
    """Nightly source re-read. Plain HTTP is attempted before any paid renderer. ``private``:
    the caller states ``root`` is the private data (MODEL-491's counting rule).

    Every selected source gets a plain HTTP attempt, including sources normally
    marked rendered. Firecrawl use is therefore zero and cannot exceed the
    configured ten-credit ceiling. When every source of a claim stores no copy and
    each is declared rendered, the claim is undetermined (``render_required``):
    the refusal says nothing about the value. A failed ``fetch: http`` source stays
    unreachable. An undetermined value (no nightly reader found it) is replaced by
    a further draw, up to ``max_values_drawn``. The layer fails rather than
    silently reducing N when fewer than N values can be assessed, and fails when
    more than ``max_undetermined_share`` of the draws were undetermined: a harness
    that can read nothing must not pass.
    Newer verified private facts are reported as ``public_image_lag`` and replaced.
    So is a draw whose failed sources are all ones the private data dropped: its newer
    verified version cites other sources, or its target is retired there (MODEL-575). A
    source that version still cites, a draw with no failed source, and a terms-register
    refusal are never excused, and a source any kept draw cites still fails the layer.
    A draw whose every failed source was refused at the terms register for a host with no
    class is undetermined (``redirect_unclassified``) and replaced; the refused sources are
    counted and reported but do not fail the layer. An unreadable register does (MODEL-608).
    Those draws count towards the draw budget, but cannot satisfy the assessed
    floor or dilute the undetermined share.
    """
    from decision.excluded import excluded_sources
    from decision.sources import CopyStore, Fetcher
    from decision.verify import (
        Queue,
        StoredRegions,
        VerificationLog,
        claude_extractor,
        deterministic_extractors,
        load_sources,
        mistral_extractor,
    )

    wanted = sample_size or config.sample_size
    private_corrections = (
        _private_corrections(root, private_data_root, as_of, rules=private_root_rules)
        if private_data_root else {}
    )
    superseded = (
        _private_supersessions(root, private_data_root, as_of) if private_data_root else {}
    )
    private_sources = (
        load_sources(private_data_root / "registry" / "sources.yaml") if superseded else {}
    )
    private_urls = {sid: str(source.url) for sid, source in private_sources.items()}
    sources = load_sources(root / "registry" / "sources.yaml")
    excluded = excluded_sources()
    eligible = [
        (claim, method)
        for claim, method in _verified_claims(root, private=private)
        if claim.sources
        and all(
            source.source_id in sources
            and not excluded.url(sources[source.source_id].url)
            for source in claim.sources
        )
    ]
    methods = {(claim.target.kind, claim.target.id): method for claim, method in eligible}
    order = [
        (claim, methods[(claim.target.kind, claim.target.id)])
        for claim in sample_verified_claims(
            [claim for claim, _ in eligible],
            size=max(len(eligible), 1),
            seed=f"{seed or config.random_seed}:{as_of.isoformat()}",
        )
    ][: max(config.max_values_drawn, wanted)]
    extractors = deterministic_extractors()
    if llm_reader == "claude":
        extractors.append(claude_extractor())
    elif llm_reader == "mistral":
        extractors.append(mistral_extractor())
    nightly_methods = frozenset(extractor.actor.method for extractor in extractors)
    source_urls = {source_id: str(source.url) for source_id, source in sources.items()}
    counts = dict.fromkeys(FIDELITY_OUTCOMES, 0)
    sample: list[dict[str, Any]] = []
    drawn = 0
    fetched_sources: set[str] = set()
    refused_sources: set[str] = set()
    unreadable_sources: set[str] = set()
    shell_sources: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="modelspec-accuracy-sources-") as temporary:
        store = CopyStore(Path(temporary) / "public")
        # The private re-reads keep their own store: a citation record written for their
        # bytes must never touch a public draw's copy of the same bytes (MODEL-575).
        private_store = CopyStore(Path(temporary) / "private")
        fetcher = Fetcher()
        # Their own HTTP client too: no cookie a private response sets reaches a public
        # request (MODEL-575).
        private_fetcher = Fetcher() if superseded else None
        while drawn < len(order):
            assessed = sum(counts[name] for name in _ASSESSED)
            if assessed >= wanted:
                break
            batch = order[drawn : drawn + wanted - assessed]
            drawn += len(batch)
            fetched_sources.update(s.source_id for claim, _ in batch for s in claim.sources)
            fetch_diagnostics: dict[tuple[str, str], list[dict[str, Any]]] = {}
            current, unread = _current_copies(
                batch,
                sources=sources,
                store=store,
                fetcher=fetcher,
                as_of=as_of,
                nightly_methods=nightly_methods,
                fetch_diagnostics=fetch_diagnostics,
            )
            # A draw whose failed sources the private data has dropped (re-cited elsewhere,
            # or the target retired) is replaced as lag (MODEL-575). Every other draw's
            # rows still count, so a source any kept draw cites stays loud.
            candidates = {
                key for key, rows in fetch_diagnostics.items()
                if _excused_by_private_data(
                    key, rows, superseded, private_urls=private_urls,
                    healthy=superseded.get(key, ("", frozenset()))[1])
            }
            healthy = _healthy_private_sources(
                {sid for key in candidates for sid in superseded[key][1]},
                private_sources, store=private_store, fetcher=private_fetcher, as_of=as_of,
            )
            excused = {
                key for key in candidates
                if _excused_by_private_data(key, fetch_diagnostics[key], superseded,
                                            private_urls=private_urls, healthy=healthy)
                and _private_version_reads(superseded[key][4], healthy, private_sources,
                                           store=private_store, extractors=extractors,
                                           today=as_of)
            }
            refused_sources.update(
                row["source_id"] for key, rows in fetch_diagnostics.items()
                if key not in excused for row in rows
                if row["error_category"] == "redirect_unclassified")
            unreadable_sources.update(
                row["source_id"] for key, rows in fetch_diagnostics.items()
                if key not in excused for row in rows
                if row["error_category"] == "terms_register_unreadable")
            shell_sources.update(
                row["source_id"] for key, rows in fetch_diagnostics.items()
                if key not in excused for row in rows
                if row["error_category"] == "shell_page")
            for claim in current:
                key = (claim.target.kind, claim.target.id)
                if key in excused:
                    counts["public_image_lag"] += 1
                    sample.append(_superseded_detail(
                        claim, superseded[key], fetch_diagnostics[key], source_urls, as_of))
            result = verify_fidelity_sample(
                [claim for claim in current
                 if (claim.target.kind, claim.target.id) not in excused],
                regions=StoredRegions(store, sources),
                extractors=extractors,
                queue=Queue(root / "verification"),
                log=VerificationLog(root / "verification"),
                today=as_of,
                source_urls=source_urls,
                unread=unread,
                fetch_diagnostics=fetch_diagnostics,
                private_corrections=private_corrections,
                correction_catalogue=private_data_root,
            )
            for name, count in result.counts.items():
                if name == "cited":
                    counts.setdefault("cited", 0)
                counts[name] += count
            sample.extend(result.details)
    status, summary, share = fidelity_verdict(counts, drawn=drawn, wanted=wanted, config=config)
    # Rendered sources the nightly cannot read stay visible each night (MODEL-336).
    render_required = sum(row["reason"] == "render_required" for row in sample)
    summary += f" {render_required} draw(s) needed a renderer (render_required)."
    if refused_sources:
        # A hop to a host with no terms class is refused before any request (MODEL-509). It
        # says nothing about a value, so it is counted and reported, not failed (MODEL-608):
        # a draw whose every failed source was refused is undetermined and replaced, and
        # stays under the undetermined limit; any other failed source still fails the draw.
        summary += (f" {len(refused_sources)} source(s) were refused at the terms register "
                    "(redirect_unclassified).")
    if unreadable_sources:
        # An unreadable register refuses every hop: the harness is broken, so the layer fails.
        status = "fail"
        summary += (f" {len(unreadable_sources)} source(s) were refused because the terms "
                    "register could not be read (terms_register_unreadable).")
    if shell_sources:
        # A shell page is loud too (MODEL-519): the layer fails.
        status = "fail"
        summary += f" {len(shell_sources)} source(s) returned a shell page (shell_page)."
    superseded_draws = sum(
        row["reason"] in (SUPERSEDED_RECITED, SUPERSEDED_RETIRED) for row in sample)
    summary += (
        f" {counts['public_image_lag'] - superseded_draws} draw(s) lagged a newer verified "
        "private correction."
    )
    if superseded_draws:
        summary += (f" {superseded_draws} draw(s) were superseded in the private data "
                    "(re-cited or retired) and failed only on sources it no longer cites.")
    assessed = sum(counts[name] for name in _ASSESSED)
    return LayerResult(
        "data_fidelity",
        status,
        True,
        summary,
        counts,
        {
            "sample": sample,
            "eligible_values": len(eligible),
            "requested_sample_size": wanted,
            "actual_sample_size": assessed,
            "values_drawn": drawn,
            "max_values_drawn": config.max_values_drawn,
            "undetermined_share": round(share, 4),
            "max_undetermined_share": config.max_undetermined_share,
            # The gate's own raw comparison; the share above is rounded (MODEL-553).
            "over_undetermined_limit": share > config.max_undetermined_share,
            "undetermined_reasons": {
                reason: sum(row["reason"] == reason for row in sample)
                for reason in ("source_unchanged", "source_changed", "render_required",
                               "redirect_unclassified", "missing_source_metadata")
            },
            "plain_http_sources": len(fetched_sources),
            "redirect_unclassified": len(refused_sources),
            "terms_register_unreadable": len(unreadable_sources),
            "shell_page": len(shell_sources),
            "firecrawl_credits_used": 0,
            "firecrawl_credit_limit": config.max_firecrawl_credits,
        },
    )


def spearman(
    left: Mapping[str, int], right: Mapping[str, int], *, minimum_common: int
) -> float | None:
    """Pearson correlation of the two rank vectors (Spearman's rho)."""
    common = sorted(set(left) & set(right))
    if len(common) < minimum_common:
        return None
    xs = [float(left[key]) for key in common]
    ys = [float(right[key]) for key in common]
    xbar, ybar = sum(xs) / len(xs), sum(ys) / len(ys)
    numerator = sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys, strict=True))
    xnorm = sum((x - xbar) ** 2 for x in xs) ** 0.5
    ynorm = sum((y - ybar) ** 2 for y in ys) ** 0.5
    if xnorm == 0 or ynorm == 0:
        return None
    return round(numerator / (xnorm * ynorm), 6)


def compare_rankings(
    *,
    domain: str,
    engine_basis: str,
    engine_rows: Sequence[Mapping[str, Any]],
    reference_board: str,
    reference_rows: Sequence[Mapping[str, Any]],
    source_url: str,
    read_date: date,
    config: ReferenceConfig,
) -> dict[str, Any]:
    """Compare two orders over the models both rank.

    Each side's top k is taken among the shared models only: a board that has not
    measured the engine's leaders cannot disagree about them. Fewer shared models
    than ``minimum_common_models`` is undetermined, not a disagreement.
    """
    engine_rank = {str(row["model"]): i for i, row in enumerate(engine_rows, start=1)}
    reference_rank = {str(row["model"]): i for i, row in enumerate(reference_rows, start=1)}
    common = set(engine_rank) & set(reference_rank)
    rho = spearman(engine_rank, reference_rank, minimum_common=config.minimum_common_models)
    engine_top = [model for model in engine_rank if model in common][: config.top_k]
    reference_top = [model for model in reference_rank if model in common][: config.top_k]
    frontier = sorted(set(engine_top) & set(reference_top))
    reason = None
    if len(common) < config.minimum_common_models:
        status: Status = "undetermined"
        reason = "too_few_common_models"
    elif rho is None:
        status = "undetermined"
    elif not frontier or rho < config.minimum_rank_correlation:
        status = "fail"
    else:
        status = "pass"
    return {
        "domain": domain,
        "status": status,
        **({"reason": reason} if reason else {}),
        "engine_basis": engine_basis,
        "reference_board": reference_board,
        "rank_correlation": rho,
        "common_models": len(common),
        "known_frontier_present": bool(frontier),
        "frontier_models": frontier,
        "engine_top_k": engine_top,
        "reference_top_k": reference_top,
        "responsible_evidence": [
            dict(row) for row in engine_rows if row["model"] in engine_top
        ],
        "source_url": source_url,
        "read_date": read_date.isoformat(),
    }


def _engine_domain_ranking(snapshot: Any, domain: str) -> list[dict[str, Any]]:
    """The engine's own order in ``domain``: each model's capability estimate.

    A model whose 80% interval is wider than ``THIN_INTERVAL_WIDTH`` is left out,
    because the engine itself says that is too little evidence to rank it
    (``decision.bands``). Its place is not a claim the engine makes.
    """
    from decision.bands import THIN_INTERVAL_WIDTH

    rows = []
    for model, candidates in _model_candidates(snapshot).items():
        candidate, estimate = next(
            (
                (candidate, estimate)
                for candidate in candidates
                if (estimate := snapshot.capability_estimate(candidate, domain)) is not None
            ),
            (None, None),
        )
        if estimate is None or estimate.high - estimate.low > THIN_INTERVAL_WIDTH:
            continue
        rows.append(
            {
                "model": model,
                "value": estimate.value,
                "low": estimate.low,
                "high": estimate.high,
                "record_ids": sorted(
                    {driver.record_id for driver in snapshot.capability_drivers(candidate, domain)}
                ),
            }
        )
    rows.sort(key=lambda row: (-row["value"], row["model"]))
    return rows


#: The engine domains each permitted board ranks: the domains its benchmark's own
#: page tags ``direct`` (``benchmarks/*.md``). GPQA Diamond is engineering_stem,
#: not maths; WebDev Arena is chat_preference, and only a proxy for software
#: engineering.
_BOARD_DOMAINS: Mapping[str, tuple[str, ...]] = {
    "swe-bench-verified-bash": ("software_engineering",),
    "swe-bench-pro": ("software_engineering",),
    "terminal-bench-4.0": ("software_engineering",),
    "epoch-swe-bench-verified": ("software_engineering",),
    "arena-text": ("chat_preference",),
    "arena-webdev": ("chat_preference",),
    "arena-vision": ("vision_documents",),
    "matharena-expected": ("maths",),
    "epoch-frontiermath-tiers-1-3-v2": ("maths",),
    "epoch-gpqa-diamond": ("engineering_stem",),
    "mteb-eng-v2": ("retrieval",),
    "mteb-multilingual-v2": ("retrieval",),
    "mteb-eng-v2-rerank": ("retrieval",),
    "mteb-multilingual-v2-rerank": ("retrieval",),
}
_ALLOWED_BOARD_PREFIXES = (
    "arena-",
    "swe-bench",
    "terminal-bench",
    "matharena-",
    "epoch-",
    "mteb-",
)


def _reference_rows(board: Mapping[str, Any], index: Mapping[str, str]) -> list[dict[str, Any]]:
    from pipeline.premier_reference import rank_board

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rank_board(dict(board)):
        model = index.get(row["slug"])
        if model is None or model in seen:
            continue
        seen.add(model)
        rows.append({"model": model, "value": row["score"]})
    return rows


def reference_agreement(
    snapshot: Any,
    root: Path,
    *,
    as_of: date,
    config: ReferenceConfig,
) -> LayerResult:
    """Compare every registered domain with each applicable permitted board snapshot."""
    from pipeline import premier_reference as premier

    aliases = json.loads((root / "premier" / "inputs" / "aliases.json").read_text())
    cards = premier.load_cards()
    index = premier.match_index(cards, aliases)
    boards = [
        board
        for board in premier.leaderboards()
        if str(board["id"]).startswith(_ALLOWED_BOARD_PREFIXES)
    ]
    comparisons: list[dict[str, Any]] = [
        {
            "domain": None,
            "status": "undetermined",
            "reference_board": str(board["id"]),
            "reason": "board_has_no_domain",
        }
        for board in boards
        if str(board["id"]) not in _BOARD_DOMAINS
    ]
    for domain in snapshot.domain_ids():
        applicable = [board for board in boards if domain in _BOARD_DOMAINS.get(board["id"], ())]
        if not applicable:
            comparisons.append(
                {
                    "domain": domain,
                    "status": "undetermined",
                    "engine_basis": "domain_capability",
                    "reason": "no_permitted_independent_board",
                }
            )
            continue
        engine_rows = _engine_domain_ranking(snapshot, domain)
        for board in applicable:
            comparisons.append(
                compare_rankings(
                    domain=domain,
                    engine_basis="domain_capability",
                    engine_rows=engine_rows,
                    reference_board=str(board["id"]),
                    reference_rows=_reference_rows(board, index),
                    source_url=str(board["url"]),
                    read_date=_day(premier.READ_DATE) or as_of,
                    config=config,
                )
            )
    counts = {
        status: sum(row["status"] == status for row in comparisons)
        for status in ("pass", "fail", "undetermined")
    }
    status: Status = "fail" if counts["fail"] else "pass"
    if not counts["pass"] and not counts["fail"]:
        status = "undetermined"
    return LayerResult(
        "reference_agreement",
        status,
        True,
        f"Compared {len(snapshot.domain_ids())} domains across {len(comparisons)} "
        f"permitted board comparisons; {counts['fail']} disagreement(s), "
        f"{counts['undetermined']} undetermined.",
        counts,
        comparisons,
    )


def _markdown(report: AccuracyReport) -> str:
    snapshot = report.snapshot or "not used"
    snapshot_line = f"Snapshot: `{snapshot}`"
    if report.linked_catalogue:
        snapshot_line += " (linked catalogue)"
    lines = [
        "# Decision engine accuracy",
        "",
        f"**Overall: {report.status.upper()}**  ",
        f"Generated: {report.generated_at}  ",
        f"Profile: `{report.profile}`  ",
        snapshot_line,
        "",
        "| Layer | Status | Gate | Summary |",
        "| --- | --- | --- | --- |",
    ]
    for row in report.layers:
        summary = row.summary.replace("|", "\\|")
        lines.append(
            f"| {row.name.replace('_', ' ')} | {row.status.upper()} | "
            f"{'yes' if row.gating else 'no'} | {summary} |"
        )
    for row in report.layers:
        if not row.details:
            continue
        lines.extend(
            [
                "",
                f"## {row.name.replace('_', ' ').title()}",
                "",
                "```json",
                json.dumps(row.details, indent=2, sort_keys=True, default=str),
                "```",
            ]
        )
    return "\n".join(lines) + "\n"


def write_report(report: AccuracyReport, output_dir: str | Path) -> tuple[Path, Path]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown = output_dir / "accuracy.md"
    payload = output_dir / "accuracy.json"
    markdown.write_text(_markdown(report), encoding="utf-8")
    payload.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return markdown, payload


def run_profile(
    *,
    root: Path = ROOT,
    config_path: Path = DEFAULT_CONFIG,
    profile: str = "pr",
    layers: Sequence[str] | None = None,
    output_dir: Path = DEFAULT_OUTPUT,
    snapshot_file: Path | None = None,
    as_of: date | None = None,
    llm_reader: str | None = None,
    sample_size: int | None = None,
    random_seed: str | None = None,
    approved_recall_baseline: Path | None = None,
    private_data_root: Path | None = None,
    private_data: bool = False,
) -> AccuracyReport:
    del output_dir
    root = Path(root).resolve()
    # MODEL-491's counting rule only when the caller states the data is private
    # (``--private-data``); off, every profile is main's. The statement names the private data
    # this run reads: ``--private-data-root`` when given (``--root`` is then the public image),
    # else ``--root`` (the data-pr profile on the private data's own pull requests).
    private = private_data and private_data_root is None
    private_root_rules = private_data and private_data_root is not None
    _refuse_linked_profile(root, profile)
    as_of = as_of or datetime.now(UTC).date()
    config = load_config(config_path)
    selected = tuple(layers or PROFILES[profile])
    if profile == "data-pr":
        omitted = [
            name for name in selected
            if name in {"frozen_image_engine_recall", "output_parity_web"}
        ]
        if omitted:
            raise SystemExit(f"omitted from --profile data-pr: {', '.join(omitted)}")
    snapshot = None
    # data-pr scores the linked catalogue. The build's completeness gate stays
    # on: a card that does not compile fails this profile before the other layers.
    if profile == "data-pr":
        snapshot = _load_snapshot(root, snapshot_file, as_of, private=private)
    # Load the reference snapshot before fidelity can quarantine a mismatched
    # value in this run. Both nightly layers must assess the same starting state.
    if "reference_agreement" in selected:
        snapshot = _load_snapshot(root, snapshot_file, as_of, private=private)
    results: list[LayerResult] = []
    for layer in selected:
        if layer == "deterministic_correctness":
            results.append(deterministic_correctness(root, config.deterministic))
        elif layer == "freshness":
            if private_data_root is not None:
                results.append(check_private_freshness(
                    Path(private_data_root), as_of=as_of, config=config.freshness,
                    private=private_root_rules,
                ))
            else:
                from decision.sources import load_sources

                snapshot = snapshot or _load_snapshot(root, snapshot_file, as_of, private=private)
                results.append(check_freshness(
                    snapshot, as_of=as_of, config=config.freshness,
                    sources=load_sources(root / "registry" / "sources.yaml"),
                ))
        elif layer == "frozen_image_engine_recall":
            snapshot = snapshot or _load_snapshot(root, snapshot_file, as_of, private=private)
            results.append(
                run_golden(
                    root,
                    snapshot_file,
                    as_of,
                    gating=profile == "pr",
                    approved_baseline_path=approved_recall_baseline,
                )
            )
        elif layer == "output_parity":
            results.append(output_parity(root, config.parity, profile != "data-pr"))
        elif layer == "data_fidelity":
            results.append(
                data_fidelity(
                    root,
                    as_of=as_of,
                    config=config.data_fidelity,
                    sample_size=sample_size,
                    seed=random_seed,
                    llm_reader=llm_reader,
                    private_data_root=private_data_root,
                    private=private,
                    private_root_rules=private_root_rules,
                )
            )
        elif layer == "reference_agreement":
            snapshot = snapshot or _load_snapshot(root, snapshot_file, as_of, private=private)
            results.append(
                reference_agreement(snapshot, root, as_of=as_of, config=config.reference)
            )
        else:
            raise ValueError(f"unknown accuracy layer: {layer}")
    if layers is None:
        results.extend(omitted_layers(profile))
    return AccuracyReport(
        generated_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        profile=profile,
        snapshot=getattr(snapshot, "snapshot_id", None),
        layers=tuple(results),
        linked_catalogue=linked_data_path(root) is not None,
    )


_APPROVED_LEVEL = {"fail": 0, "partial": 1, "pass": 2}
_APPROVED_IDS = {f"Q{number:02d}" for number in range(1, 21)}


def _approved_verdicts(path: Path, *, report: bool = False) -> dict[str, str]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if report:
        rows = raw["questions"]
        result = {row["id"]: row["verdict"] for row in rows}
        if len(rows) != len(_APPROVED_IDS):
            raise ValueError("invalid question count")
    else:
        if raw["schema_version"] != 1:
            raise ValueError("invalid baseline schema")
        result = raw["verdicts"]
    if set(result) != _APPROVED_IDS or any(
        value not in _APPROVED_LEVEL for value in result.values()
    ):
        raise ValueError("invalid question verdicts")
    return result


def compare_approved_answers(
    report_dir: Path,
    baseline: Path,
    approved_baseline: Path | None,
    summary: Path,
) -> list[str]:
    """Print counts and question ids. Return the regressed question ids."""
    reports = list(Path(report_dir).glob("*.json"))
    if len(reports) != 1:
        raise ValueError("expected one report")
    current = _approved_verdicts(reports[0], report=True)
    minima = [_approved_verdicts(baseline)]
    if approved_baseline is not None:
        minima.append(_approved_verdicts(approved_baseline))
    proposed = minima[0]
    regressions = sorted(
        question
        for question in _APPROVED_IDS
        if any(
            _APPROVED_LEVEL[current[question]] < _APPROVED_LEVEL[minimum[question]]
            or _APPROVED_LEVEL[proposed[question]] < _APPROVED_LEVEL[minimum[question]]
            for minimum in minima
        )
    )
    lines = []
    for verdict in ("pass", "partial", "fail"):
        questions = sorted(
            question for question in _APPROVED_IDS if current[question] == verdict
        )
        lines.append(
            f"{verdict}: {len(questions)}; question ids: {', '.join(questions) or 'none'}"
        )
    lines.append("Regression question ids: " + (", ".join(regressions) or "none"))
    text = "\n".join(lines) + "\n"
    with Path(summary).open("a", encoding="utf-8") as output:
        output.write(text)
    print(text, end="")
    return regressions


STAGED_FAILURE = LayerResult(
    "staged_failure",
    "fail",
    True,
    "A synthetic failure that proves the alert path (MODEL-231); not a real regression.",
)

_PRIVATE_RUN_FAILURE = (
    "accuracy: the run failed before a report was written; details are not published"
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--profile", choices=tuple(PROFILES), default="pr")
    parser.add_argument(
        "--layers", help="Comma-separated layer names instead of the profile default."
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--snapshot-file", type=Path)
    parser.add_argument(
        "--private-data", action="store_true",
        help="the data read is the private data: apply MODEL-491's counting rule",
    )
    parser.add_argument(
        "--private-data-root", type=Path,
        help="Check private freshness and newer verified corrections without replacing the public image.",
    )
    parser.add_argument(
        "--approved-recall-baseline",
        type=Path,
        help="Compare the public engine baseline with the merge-base baseline.",
    )
    parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(UTC).date())
    parser.add_argument("--llm-reader", choices=("claude", "mistral"))
    parser.add_argument("--sample-size", type=int)
    parser.add_argument("--seed")
    parser.add_argument(
        "--update-recall-baseline",
        action="store_true",
        help="Record frozen-image engine verdicts in tests/recall/baseline.json.",
    )
    parser.add_argument(
        "--frozen-image-reasons",
        type=Path,
        help="JSON map of question ids to reviewed frozen-image baseline-change reasons.",
    )
    parser.add_argument(
        "--check-recall-approval",
        action="store_true",
        help="Check protected recall paths against pull-request labels.",
    )
    parser.add_argument(
        "--stage-failure",
        action="store_true",
        help="Add a synthetic failing gate, to prove the alert path (MODEL-231).",
    )
    parser.add_argument("--changed-files", type=Path)
    parser.add_argument("--labels-json")
    parser.add_argument(
        "--compare-approved-answers",
        action="store_true",
        help="Compare one recall report with the proposed and approved baselines.",
    )
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--approved-baseline", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--step-output", type=Path)
    args = parser.parse_args(argv)
    if args.compare_approved_answers and (
        args.update_recall_baseline or args.check_recall_approval
    ):
        parser.error("choose only one maintenance operation")
    if args.compare_approved_answers:
        if args.report_dir is None or args.baseline is None or args.summary is None:
            parser.error(
                "--compare-approved-answers requires --report-dir, --baseline, and --summary"
            )
        try:
            regressions = compare_approved_answers(
                args.report_dir,
                args.baseline,
                args.approved_baseline,
                args.summary,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if str(exc) == "expected one report":
                print(
                    "::error::Private recall inputs could not be validated: "
                    "expected one report."
                )
            else:
                print("::error::Private recall inputs could not be validated.")
            return 1
        if args.step_output is not None:
            with args.step_output.open("a", encoding="utf-8") as handle:
                handle.write(f"regressed={'true' if regressions else 'false'}\n")
                handle.write(f"regression_ids={', '.join(regressions)}\n")
            return 0
        return 1 if regressions else 0
    if args.update_recall_baseline and args.check_recall_approval:
        parser.error("choose only one maintenance operation")
    if args.update_recall_baseline:
        try:
            baseline = update_recall_baseline(
                root=args.root.resolve(),
                snapshot_file=args.snapshot_file,
                as_of=args.date,
                frozen_image_reason=(
                    json.loads(args.frozen_image_reasons.read_text(encoding="utf-8"))
                    if args.frozen_image_reasons
                    else None
                ),
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(
            f"Updated {args.root / 'tests' / 'recall' / 'baseline.json'}: "
            f"{len(baseline.verdicts)} verdicts from {baseline.snapshot}."
        )
        return 0
    if args.check_recall_approval:
        if args.changed_files is None or args.labels_json is None:
            parser.error("--check-recall-approval requires --changed-files and --labels-json")
        changed_paths = [
            line.strip()
            for line in args.changed_files.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        try:
            labels = json.loads(args.labels_json)
        except json.JSONDecodeError as exc:
            parser.error(f"--labels-json is not valid JSON: {exc}")
        if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
            parser.error("--labels-json must be a JSON list of strings")
        result = check_recall_approval(changed_paths, labels)
        print(result.summary)
        for path in result.details:
            print(path)
        return 1 if result.status == "fail" else 0
    from contextlib import nullcontext

    from decision import retention

    try:
        # MODEL-510: the terms register's forbids class applies to the private nightly too.
        with (retention.using_data_dir(args.private_data_root)
              if args.private_data_root is not None else nullcontext()):
            return _publish_profile(args)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        if args.private_data_root is None:
            raise
        print(f"{_PRIVATE_RUN_FAILURE} ({type(exc).__name__})", file=sys.stderr)
        return 1


def _publish_profile(args: argparse.Namespace) -> int:
    report = run_profile(
        root=args.root,
        config_path=args.config,
        profile=args.profile,
        layers=tuple(filter(None, args.layers.split(","))) if args.layers else None,
        output_dir=args.output_dir,
        snapshot_file=args.snapshot_file,
        as_of=args.date,
        llm_reader=args.llm_reader,
        sample_size=args.sample_size,
        random_seed=args.seed,
        approved_recall_baseline=args.approved_recall_baseline,
        private_data_root=args.private_data_root,
        private_data=args.private_data,
    )
    if args.stage_failure:
        report = replace(report, layers=(*report.layers, STAGED_FAILURE))
    markdown, payload = write_report(report, args.output_dir)
    if args.private_data_root is not None:
        print(public_nightly_report(report), end="")
        print(public_report_location(args.output_dir))
    else:
        print(markdown.read_text(encoding="utf-8"), end="")
        print(f"JSON: {payload}")
    return 1 if report.status == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
