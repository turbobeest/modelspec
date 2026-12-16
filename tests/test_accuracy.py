"""The decision-engine accuracy harness reports each independent layer honestly."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ops_cli import legacy as cli_mod
from decision.log_segments import log_files, read_log, segment_for_write
from decision.model import SourceRef, TargetRef, VerificationActor
from decision.sources import CopyStore, FetchResult, Source
from decision.verify import (
    Claim, KeyValueExtractor, Queue, Result, StoredRegions, VerificationLog, verify,
)
from scripts import accuracy
from scripts.recall_run import Finding, QuestionResult

pytestmark = pytest.mark.usefixtures("copy_store_terms_register")


class FakeFact:
    def __init__(self, value=None, state: str = "known"):
        self.value = value
        self.state = state


class FakeEvidence:
    def __init__(
        self,
        benchmark: str,
        value: float,
        when: date,
        *,
        date_type="published",
        source_kind=None,
        source_ids=(),
        verified_at=None,
        verified=True,
        cited=False,
        not_published_since=None,
    ):
        self.benchmark_id = benchmark
        self.value = value
        self.date = when
        self.date_type = date_type
        self.source_kind = source_kind
        self.source_ids = tuple(source_ids)
        self.verified_at = verified_at
        self.verified = verified
        self.cited = cited
        self.not_published_since = not_published_since
        self.record_id = f"evidence:{benchmark}"


class FakeSnapshot:
    snapshot_id = "snap_test_accuracy"
    as_of = date(2026, 9, 25)

    def __init__(self, *, evidence=(), released=date(2026, 9, 1)):
        self._evidence = tuple(evidence)
        self._released = released

    def candidates(self):
        return ("lab/model",)

    def kind(self, candidate):
        return "model"

    def model_of(self, candidate):
        return candidate

    def lifecycle(self, candidate):
        return "active"

    def fact(self, candidate, facet):
        if facet == "model.release_date":
            return FakeFact(self._released.isoformat())
        return FakeFact(state="unknown")

    def domain_ids(self):
        return ("software_engineering",)

    def evidence_for_domain(self, candidate, domain):
        return self._evidence

    def benchmark_ids(self):
        return tuple(sorted({row.benchmark_id for row in self._evidence}))

    def record(self, record_id):
        row = next(row for row in self._evidence if row.record_id == record_id)
        stored = {
            "source_kind": row.source_kind,
            "evidence_date": row.date.isoformat(),
            "date_type": row.date_type,
            "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        }
        if row.not_published_since is not None:
            stored["not_published_since"] = row.not_published_since
        return stored


def test_thresholds_and_budgets_live_in_one_config() -> None:
    config = accuracy.load_config(Path("accuracy.yaml"))

    assert config.freshness.lineup_evidence_grace_days == 7
    assert config.freshness.live_leaderboard_max_age_days == 30
    assert config.data_fidelity.max_firecrawl_credits == 10
    assert config.reference.top_k > 0


def test_freshness_fails_for_an_established_lineup_model_without_evidence() -> None:
    result = accuracy.check_freshness(
        FakeSnapshot(),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "fail"
    assert result.details[0]["model"] == "lab/model"
    assert result.details[0]["reason"] == "no_admitted_domain_evidence"


def test_freshness_fails_for_a_stale_live_leaderboard_reading() -> None:
    evidence = FakeEvidence(
        "terminal_bench_v4_0",
        70,
        date(2026, 8, 1),
        date_type="observed",
    )
    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "fail"
    assert any(row["reason"] == "stale_live_leaderboard" for row in result.details)
    assert any(row["benchmark"] == "terminal_bench_v4_0" for row in result.details)


def test_freshness_accepts_and_labels_cited_domain_evidence() -> None:
    evidence = FakeEvidence(
        "terminal_bench_v4_0", 70, date(2026, 9, 24), verified=False, cited=True,
    )
    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "pass"
    assert result.details == []
    assert result.counts["cited_domain_records"] == 1
    assert result.counts["cited_only_models"] == 1
    assert "cited, not machine-verified" in result.summary


@pytest.mark.parametrize("when,reason", [
    (date(2026, 8, 1), "stale_live_leaderboard"),
    (None, "undated_live_leaderboard"),
])
def test_freshness_still_checks_cited_live_reading_age(when, reason) -> None:
    evidence = FakeEvidence(
        "terminal_bench_v4_0", 70, date(2026, 8, 1),
        source_kind="live_leaderboard", verified_at=when,
        verified=False, cited=True,
    )
    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "fail"
    assert result.counts["live_readings"] == 1
    assert [item["reason"] for item in result.details] == [reason]


def test_freshness_still_rejects_unadmitted_domain_evidence() -> None:
    evidence = FakeEvidence(
        "terminal_bench_v4_0", 70, date(2026, 9, 24), verified=False,
    )
    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "fail"
    assert result.counts["live_readings"] == 0
    assert result.counts["failures"] == 1


def test_freshness_uses_when_a_live_board_was_observed_not_when_run_was_evaluated() -> None:
    evidence = FakeEvidence(
        "terminal_bench_v4_0",
        70,
        date(2026, 7, 1),
        date_type="evaluated",
        source_kind="live_leaderboard",
        verified_at=date(2026, 9, 24),
    )

    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "pass"
    assert result.counts["live_readings"] == 1
    assert result.details == []


def test_freshness_exempts_an_old_static_evaluated_result() -> None:
    evidence = FakeEvidence(
        "gpqa_diamond",
        80.3,
        date(2026, 7, 1),
        date_type="evaluated",
        source_kind="independent_evaluator",
        verified_at=date(2026, 7, 2),
    )

    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(evidence,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
    )

    assert result.status == "pass"
    assert result.counts["live_readings"] == 0
    assert result.details == []


def test_freshness_uses_registered_source_volatility() -> None:
    live = Source(
        id="live-board",
        url="https://example.test/live",
        volatility="live",
    )
    static = Source(
        id="static-paper",
        url="https://example.test/paper",
    )
    old_live = FakeEvidence(
        "live_benchmark",
        70,
        date(2026, 7, 1),
        source_ids=(live.id,),
        verified_at=date(2026, 7, 1),
    )
    old_static = FakeEvidence(
        "static_benchmark",
        80,
        date(2026, 7, 1),
        source_ids=(static.id,),
        verified_at=date(2026, 7, 1),
    )

    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(old_live, old_static)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
        sources={live.id: live, static.id: static},
    )

    assert result.status == "fail"
    assert result.counts["live_readings"] == 1
    assert [row["benchmark"] for row in result.details] == ["live_benchmark"]
    assert result.details[0]["reason"] == "stale_live_leaderboard"


def test_not_published_since_is_not_a_live_reading() -> None:
    live = Source(id="live-board", url="https://example.test/live", volatility="live")
    marked = FakeEvidence(
        "fixture_benchmark", 61.5, date(2026, 8, 1),
        source_ids=(live.id,), verified_at=date(2026, 8, 1),
        not_published_since="2026-10-01",
    )
    undated = FakeEvidence(
        "undated_benchmark", 40, date(2026, 8, 1),
        source_ids=(live.id,), verified_at=None,
        not_published_since="2026-10-01",
    )
    sibling = FakeEvidence(
        "sibling_benchmark", 70, date(2026, 8, 1),
        source_ids=(live.id,), verified_at=date(2026, 8, 1),
    )

    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(marked, undated, sibling)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
        sources={live.id: live},
    )

    assert result.status == "fail"
    assert result.counts["not_published_since"] == 2
    assert result.counts["live_readings"] == 1
    assert [(row["benchmark"], row["reason"]) for row in result.details] == [
        ("sibling_benchmark", "stale_live_leaderboard"),
    ]
    assert "undated_live_leaderboard" not in {row["reason"] for row in result.details}
    assert "2 reading(s) are marked no longer published." in result.summary


def test_not_published_since_blank_still_ages() -> None:
    live = Source(id="live-board", url="https://example.test/live", volatility="live")
    blank = FakeEvidence(
        "fixture_benchmark", 61.5, date(2026, 8, 1),
        source_ids=(live.id,), verified_at=date(2026, 8, 1),
        not_published_since="",
    )

    result = accuracy.check_freshness(
        FakeSnapshot(evidence=(blank,)),
        as_of=date(2026, 9, 25),
        config=accuracy.load_config(Path("accuracy.yaml")).freshness,
        sources={live.id: live},
    )

    assert result.status == "fail"
    assert result.counts["not_published_since"] == 0
    assert result.details[0]["reason"] == "stale_live_leaderboard"
    assert "no longer published" not in result.summary


def test_not_published_since_stays_out_of_the_public_freshness_summary() -> None:
    from scripts.accuracy_public import _public_summary

    text = _public_summary(
        "freshness", "pass", {"failures": 0, "not_published_since": 4}, {},
    )

    assert "not_published" not in text
    assert "no longer published" not in text
    assert "4" not in text


@pytest.mark.parametrize("age,expected", [(3, "pass"), (30, "pass"), (31, "fail"), (None, "fail")])
def test_private_freshness_uses_current_data_and_its_registry_without_disclosure(
    tmp_path: Path, monkeypatch, caplog, age: int | None, expected: str,
) -> None:
    import logging
    from datetime import timedelta

    from scripts import accuracy_alert

    as_of = date(2026, 11, 5)
    private = tmp_path / "private"
    for directory in ("models", "benchmarks", "registry", "verification"):
        (private / directory).mkdir(parents=True)
    (private / "verification" / "log.jsonl").write_text("")
    (private / "registry" / "sources.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "sources": [{"id": "private-sentinel-source", "url": "https://private-sentinel.test/",
                     "volatility": "live"}],
    }))
    public_snapshot = FakeSnapshot(evidence=(FakeEvidence(
        "frozen", 70, date(2026, 9, 25), date_type="observed",
    ),))
    private_snapshot = FakeSnapshot(evidence=(FakeEvidence(
        "private-sentinel-benchmark", 71, date(2026, 7, 1),
        source_ids=("private-sentinel-source",),
        verified_at=as_of - timedelta(days=age) if age is not None else None,
    ),))
    private_snapshot.snapshot_id = "private-sentinel-snapshot"

    def load(root, snapshot_file, when, **_):
        assert when == as_of
        if root == private:
            logging.getLogger("pipeline.load").warning("private-sentinel-model")
            logging.getLogger("decision.snapshot").warning("private-sentinel-source-url")
            assert snapshot_file is None
            return private_snapshot
        assert root == accuracy.ROOT
        assert snapshot_file == tmp_path / "public.json"
        return public_snapshot

    monkeypatch.setattr(accuracy, "_load_snapshot", load)
    report = accuracy.run_profile(
        profile="nightly", layers=("freshness",), as_of=as_of,
        private_data_root=private, snapshot_file=tmp_path / "public.json",
    )

    assert report.status == expected
    layer, = report.layers
    assert layer.gating is True
    assert layer.counts["live_readings"] == 1
    assert layer.counts["failures"] == int(expected == "fail")
    assert layer.details == []
    assert report.snapshot is None
    markdown, payload = accuracy.write_report(report, tmp_path / "report")
    alert = accuracy_alert.body(report.to_dict(), "https://example.test/run")
    assert "private-sentinel" not in markdown.read_text() + payload.read_text() + alert + caplog.text


@pytest.mark.parametrize("problem", ["missing", "empty", "malformed"])
def test_private_freshness_rejects_unreadable_inputs_without_disclosure(
    tmp_path: Path, monkeypatch, problem: str,
) -> None:
    private = tmp_path / "private"
    if problem != "missing":
        for directory in ("models", "benchmarks", "registry", "verification"):
            (private / directory).mkdir(parents=True)
        (private / "verification" / "log.jsonl").write_text("")
        (private / "registry" / "sources.yaml").write_text(yaml.safe_dump({
            "schema_version": 1,
            "sources": [{"id": "board", "url": "https://example.test/", "volatility": "live"}],
        }))

    def load(root, snapshot_file, when, **_):
        if problem == "malformed":
            raise ValueError("private-sentinel-content")
        snapshot = FakeSnapshot()
        snapshot.candidates = lambda: ()
        return snapshot

    monkeypatch.setattr(accuracy, "_load_snapshot", load)
    with pytest.raises(ValueError, match="private freshness inputs could not be read") as caught:
        accuracy.run_profile(
            profile="nightly", layers=("freshness",), private_data_root=private,
        )
    assert "private-sentinel" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_nightly_private_freshness_keeps_reference_and_recall_on_public_inputs(
    tmp_path: Path, monkeypatch,
) -> None:
    public_snapshot = FakeSnapshot()
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **_: public_snapshot)
    calls = []

    def public_layer(name):
        def run(*args, **kwargs):
            calls.append((name, args, kwargs))
            return accuracy.LayerResult(name, "pass", kwargs.get("gating", True), "ok")
        return run

    for function in ("data_fidelity", "reference_agreement", "run_golden"):
        monkeypatch.setattr(accuracy, function, public_layer(function))
    monkeypatch.setattr(
        accuracy, "check_private_freshness",
        public_layer("freshness"), raising=False,
    )
    public_file = tmp_path / "public.json"
    baseline = tmp_path / "approved.json"
    report = accuracy.run_profile(
        profile="nightly", snapshot_file=public_file, private_data_root=tmp_path / "private",
        approved_recall_baseline=baseline,
    )

    assert {layer.name for layer in report.layers} == {
        "freshness", "data_fidelity", "reference_agreement", "run_golden",
    }
    assert report.snapshot == public_snapshot.snapshot_id
    reference = next(args for name, args, _ in calls if name == "reference_agreement")
    assert reference[:2] == (public_snapshot, accuracy.ROOT)
    recall, options = next((args, kwargs) for name, args, kwargs in calls if name == "run_golden")
    assert recall[:2] == (accuracy.ROOT, public_file)
    assert options["gating"] is False
    assert options["approved_baseline_path"] == baseline


def test_pr_checks_frozen_engine_without_a_current_data_age_gate(tmp_path: Path, monkeypatch) -> None:
    snapshot = FakeSnapshot()
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **_: snapshot)
    monkeypatch.setattr(accuracy, "check_freshness", lambda *args, **kwargs: pytest.fail("frozen age gate"))
    for name in ("deterministic_correctness", "output_parity"):
        monkeypatch.setattr(accuracy, name, lambda *args: accuracy.LayerResult("engine", "pass", True, "ok"))
    baseline = tmp_path / "approved.json"

    def recall(root, snapshot_file, as_of, *, gating, approved_baseline_path):
        assert root == accuracy.ROOT
        assert gating is True
        assert approved_baseline_path == baseline
        return accuracy.LayerResult("frozen_image_engine_recall", "pass", gating, "ok")

    monkeypatch.setattr(accuracy, "run_golden", recall)
    report = accuracy.run_profile(profile="pr", approved_recall_baseline=baseline)

    assert report.status == "pass"
    assert report.snapshot == snapshot.snapshot_id


def test_data_pr_profile_gates_python_parity_and_omits_only_vitest(monkeypatch) -> None:
    snapshot = FakeSnapshot()
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **kwargs: snapshot)
    commands = []

    def run_command(name, command, cwd):
        commands.append((name, tuple(command), Path(cwd)))
        return accuracy.LayerResult(name, "pass", True, "ok", duration_seconds=0.1)

    monkeypatch.setattr(accuracy, "_run_command", run_command)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness",
        lambda *args: accuracy.LayerResult("deterministic_correctness", "pass", True, "ok"),
    )
    recall_calls = []

    def recall(*args, **kwargs):
        recall_calls.append(kwargs)
        return accuracy.LayerResult(
            "frozen_image_engine_recall", "pass", kwargs.get("gating", True), "ok",
        )

    monkeypatch.setattr(accuracy, "run_golden", recall)

    report = accuracy.run_profile(profile="data-pr")
    config = accuracy.load_config()
    parity_commands = [command for name, command, _cwd in commands if name == "output_parity"]

    assert parity_commands == [
        (sys.executable, "-m", "pytest", "-q", *config.parity.python_test_paths),
    ]
    assert all("vitest" not in command for command in parity_commands)
    assert recall_calls == []
    assert [row.name for row in report.layers] == [
        "deterministic_correctness",
        "output_parity",
        "output_parity_web",
        "frozen_image_engine_recall",
    ]
    assert report.layers[1].status == "pass"
    assert report.layers[1].gating is True
    omitted = report.layers[2]
    assert omitted.status == "report"
    assert omitted.gating is False
    assert omitted.summary == (
        "Omitted: the vitest half reads checked-in fixtures and needs Node "
        "packages the job does not install."
    )
    recall = report.layers[3]
    assert recall.status == "report"
    assert recall.gating is False
    assert recall.summary == (
        "Omitted: frozen-image engine recall scores the engine's committed "
        "public image, which a data pull request cannot change, and on a "
        "linked tree it still reads the private registry. The engine's own "
        "CI owns this check."
    )
    assert report.status == "pass"
    assert accuracy.PROFILES["data-pr"] == ("deterministic_correctness", "output_parity")


def _linked_engine(tmp_path: Path) -> Path:
    repo = tmp_path / "engine"
    private = tmp_path / "private-models"
    repo.mkdir()
    private.mkdir()
    (repo / "models").symlink_to(private)
    return repo


def test_pr_profile_on_a_linked_tree_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    repo = _linked_engine(tmp_path)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness", lambda *args, **kwargs: pytest.fail("ran"),
    )
    monkeypatch.setattr(accuracy, "output_parity", lambda *args, **kwargs: pytest.fail("ran"))
    monkeypatch.setattr(accuracy, "run_golden", lambda *args, **kwargs: pytest.fail("ran"))

    with pytest.raises(SystemExit) as raised:
        accuracy.main([
            "--root", str(repo), "--profile", "pr", "--output-dir", str(tmp_path / "out"),
        ])

    assert raised.value.code == "models is a symlink; use --profile data-pr"


def test_nightly_profile_on_a_linked_tree_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    repo = _linked_engine(tmp_path)
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **kwargs: pytest.fail("ran"))

    with pytest.raises(SystemExit) as raised:
        accuracy.run_profile(root=repo, profile="nightly")

    assert raised.value.code == "models is a symlink; use --profile data-pr"


def test_an_ordinary_directory_still_runs_the_pr_profile(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "engine"
    (repo / "models").mkdir(parents=True)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness",
        lambda *args, **kwargs: accuracy.LayerResult(
            "deterministic_correctness", "pass", True, "ok",
        ),
    )
    monkeypatch.setattr(
        accuracy, "output_parity",
        lambda *args, **kwargs: accuracy.LayerResult("output_parity", "pass", True, "ok"),
    )
    monkeypatch.setattr(
        accuracy, "run_golden",
        lambda *args, **kwargs: accuracy.LayerResult(
            "frozen_image_engine_recall", "pass", True, "ok",
        ),
    )
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **kwargs: FakeSnapshot())

    report = accuracy.run_profile(root=repo, profile="pr")

    assert report.status == "pass"
    assert [row.name for row in report.layers] == [
        "deterministic_correctness", "frozen_image_engine_recall", "output_parity",
    ]


def test_data_pr_profile_runs_on_a_linked_tree(tmp_path: Path, monkeypatch) -> None:
    repo = _linked_engine(tmp_path)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness",
        lambda *args, **kwargs: accuracy.LayerResult(
            "deterministic_correctness", "pass", True, "ok",
        ),
    )
    monkeypatch.setattr(
        accuracy, "_run_command",
        lambda *args, **kwargs: accuracy.LayerResult(
            "output_parity", "pass", True, "ok", duration_seconds=0,
        ),
    )
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **kwargs: FakeSnapshot())

    report = accuracy.run_profile(root=repo, profile="data-pr")

    assert report.status == "pass"
    assert report.profile == "data-pr"


def test_run_golden_reads_data_that_stays_inside_the_root(
    tmp_path: Path, monkeypatch,
) -> None:
    repo = tmp_path / "engine"
    (repo / "models").mkdir(parents=True)
    (repo / "models" / "marker.txt").write_text("local\n", encoding="utf-8")
    seen = {}

    def fake_run(*, root, snapshot_file, output_dir, report_date):
        seen["marker"] = (Path(root) / "models" / "marker.txt").read_text(encoding="utf-8")
        return type("Run", (), {"questions": (), "snapshot_id": "snap_test"})()

    monkeypatch.setattr("scripts.recall_run.run", fake_run)
    monkeypatch.setattr(
        accuracy, "load_recall_baseline",
        lambda path: accuracy.RecallBaseline(
            snapshot="snap", as_of=date(2026, 11, 12), verdicts={},
        ),
    )
    monkeypatch.setattr(
        accuracy, "recall_ratchet",
        lambda *args, **kwargs: accuracy.LayerResult(
            "frozen_image_engine_recall", "pass", True, "ok",
        ),
    )

    accuracy.run_golden(repo, None, date(2026, 11, 12), gating=True)

    assert seen["marker"] == "local\n"


def test_committed_public_image_recall_matches_the_baseline() -> None:
    result = accuracy.run_golden(accuracy.ROOT, None, date.today(), gating=True)

    assert result.status == "pass"
    assert result.gating is True
    assert result.counts["improvements"] == 0
    assert result.counts["regressions"] == 0


def _recall_question(
    question_id: str, verdict: str, cause: str = "engine_behavior"
) -> QuestionResult:
    return QuestionResult(
        id=question_id,
        question=f"Question {question_id}",
        verdict=verdict,
        decision=None,
        findings=(Finding(cause, verdict, "test finding"),),
    )


def test_recall_regression_fails_and_names_its_cause() -> None:
    result = accuracy.recall_ratchet(
        {"Q01": "pass", "Q02": "partial"},
        (_recall_question("Q01", "partial", "missing_data"), _recall_question("Q02", "fail")),
        gating=True,
        update_command="python scripts/accuracy.py --update-recall-baseline --date 2026-09-25",
    )

    assert result.status == "fail"
    assert result.gating is True
    assert result.counts["regressions"] == 2
    assert result.details[0]["transition"] == "pass -> partial"
    assert result.details[0]["causes"] == ["missing data"]
    assert result.details[1]["causes"] == ["engine behavior"]


def test_unrecorded_recall_improvement_fails_with_update_command() -> None:
    command = "python scripts/accuracy.py --update-recall-baseline --date 2026-09-25"
    result = accuracy.recall_ratchet(
        {"Q01": "partial"},
        (_recall_question("Q01", "pass"),),
        gating=True,
        update_command=command,
    )

    assert result.status == "fail"
    assert result.details[0]["transition"] == "partial -> pass"
    assert command in result.summary


def test_recorded_recall_improvement_passes() -> None:
    result = accuracy.recall_ratchet(
        {"Q01": "pass"},
        (_recall_question("Q01", "pass"),),
        gating=True,
        update_command="unused",
        approved_baseline={"Q01": "partial"},
    )

    assert result.status == "pass"
    assert result.gating is True
    assert result.counts == {
        "pass": 1,
        "partial": 0,
        "fail": 0,
        "baseline_regressions": 0,
        "regressions": 0,
        "improvements": 0,
    }


def test_recall_baseline_cannot_hide_a_regression() -> None:
    result = accuracy.recall_ratchet(
        {"Q01": "fail"},
        (_recall_question("Q01", "fail"),),
        gating=True,
        update_command="unused",
        approved_baseline={"Q01": "pass"},
    )

    assert result.status == "fail"
    assert result.counts["baseline_regressions"] == 1
    assert result.details == [
        {
            "id": "Q01",
            "change": "baseline_regression",
            "transition": "pass -> fail",
            "causes": ["proposed baseline"],
        }
    ]


def test_nightly_reports_recall_regressions_without_gating() -> None:
    result = accuracy.recall_ratchet(
        {"Q01": "pass"},
        (_recall_question("Q01", "fail"),),
        gating=False,
        update_command="unused",
    )

    assert result.status == "report"
    assert result.gating is False
    assert result.counts["regressions"] == 1


def test_recall_approval_guard_requires_the_label_for_spec_edits() -> None:
    changed = ["tests/recall/specs/Q01.yaml", "decision/engine.py"]

    denied = accuracy.check_recall_approval(changed, labels=[])
    allowed = accuracy.check_recall_approval(changed, labels=["recall-approved"])

    assert denied.status == "fail"
    assert denied.details == ["tests/recall/specs/Q01.yaml"]
    assert "recall-approved" in denied.summary
    assert allowed.status == "pass"


def test_recall_approval_guard_covers_answers_and_approval_record() -> None:
    changed = ["tests/recall/expected.yaml", "tests/recall/README.md"]

    result = accuracy.check_recall_approval(changed, labels=[])

    assert result.status == "fail"
    assert result.details == sorted(changed)


def test_recall_approval_guard_does_not_cover_ratchet_documentation() -> None:
    result = accuracy.check_recall_approval(["tests/recall/RATCHET.md"], labels=[])

    assert result.status == "pass"
    assert result.details == []


def _stub_data_pr_layers(monkeypatch) -> None:
    monkeypatch.setattr(
        accuracy, "deterministic_correctness",
        lambda *args, **kwargs: accuracy.LayerResult(
            "deterministic_correctness", "pass", True, "ok",
        ),
    )
    monkeypatch.setattr(
        accuracy, "_run_command",
        lambda *args, **kwargs: accuracy.LayerResult(
            "output_parity", "pass", True, "ok", duration_seconds=0,
        ),
    )


def test_data_pr_report_labels_the_linked_catalogue_snapshot(tmp_path: Path, monkeypatch) -> None:
    repo = _linked_engine(tmp_path)
    snapshot = FakeSnapshot()
    loads = []

    def load(root, snapshot_file, as_of, **_):
        loads.append(root)
        return snapshot

    monkeypatch.setattr(accuracy, "_load_snapshot", load)
    _stub_data_pr_layers(monkeypatch)

    report = accuracy.run_profile(root=repo, profile="data-pr")
    text = accuracy._markdown(report)

    assert loads == [repo.resolve()]
    assert report.snapshot == "snap_test_accuracy"
    assert "linked_catalogue" not in report.to_dict()
    assert "Snapshot: `snap_test_accuracy` (linked catalogue)" in text


def test_data_pr_report_without_a_link_omits_the_catalogue_label(monkeypatch) -> None:
    snapshot = FakeSnapshot()

    def load(root, snapshot_file, as_of, **_):
        return snapshot

    monkeypatch.setattr(accuracy, "_load_snapshot", load)
    _stub_data_pr_layers(monkeypatch)

    report = accuracy.run_profile(profile="data-pr")
    text = accuracy._markdown(report)

    assert "linked catalogue" not in text


@pytest.mark.parametrize("layer", ["frozen_image_engine_recall", "output_parity_web"])
def test_data_pr_rejects_an_omitted_layer(layer: str, tmp_path: Path, monkeypatch) -> None:
    def recall(*args, **kwargs):
        raise AssertionError(f"ran gating={kwargs.get('gating')}")

    monkeypatch.setattr(accuracy, "run_golden", recall)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness", lambda *args, **kwargs: pytest.fail("ran"),
    )
    monkeypatch.setattr(accuracy, "output_parity", lambda *args, **kwargs: pytest.fail("ran"))
    monkeypatch.setattr(accuracy, "_load_snapshot", lambda *args, **kwargs: FakeSnapshot())

    with pytest.raises(SystemExit) as raised:
        accuracy.main([
            "--profile", "data-pr",
            "--layers", layer,
            "--output-dir", str(tmp_path / "out"),
        ])

    assert raised.value.code == f"omitted from --profile data-pr: {layer}"


def test_data_pr_snapshot_build_failure_fails_before_the_other_layers(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise ValueError("completeness gate")

    monkeypatch.setattr(accuracy, "_load_snapshot", boom)
    monkeypatch.setattr(
        accuracy, "deterministic_correctness", lambda *args, **kwargs: pytest.fail("ran"),
    )

    with pytest.raises(ValueError, match="completeness gate"):
        accuracy.run_profile(profile="data-pr")


def test_pr_snapshot_line_does_not_claim_the_linked_catalogue() -> None:
    report = accuracy.AccuracyReport(
        generated_at="2026-09-25T12:00:00Z",
        profile="pr",
        snapshot="snap_test_accuracy",
        layers=(),
    )

    text = accuracy._markdown(report)

    assert "Snapshot: `snap_test_accuracy`\n" in text
    assert "linked catalogue" not in text


def test_report_writes_publishable_markdown_and_json(tmp_path: Path) -> None:
    report = accuracy.AccuracyReport(
        generated_at="2026-09-25T12:00:00Z",
        profile="pr",
        snapshot="snap_test_accuracy",
        layers=(
            accuracy.LayerResult("freshness", "pass", True, "Fresh enough", {"checked": 1}),
            accuracy.LayerResult(
                "frozen_image_engine_recall", "report", False, "Jamie approval pending"
            ),
        ),
    )

    markdown, payload = accuracy.write_report(report, tmp_path)

    assert "# Decision engine accuracy" in markdown.read_text()
    assert "PASS" in markdown.read_text()
    raw = json.loads(payload.read_text())
    assert raw["status"] == "pass"
    assert raw["layers"][1]["gating"] is False


def test_accuracy_profile_help_lists_the_profiles_that_exist() -> None:
    listed = CliRunner().invoke(cli_mod.app, ["verify", "accuracy", "--help"])
    rejected = CliRunner().invoke(cli_mod.app, ["verify", "accuracy", "--profile", "nope"])

    assert listed.exit_code == 0, listed.output
    assert rejected.exit_code != 0
    for profile in accuracy.PROFILES:
        assert profile in listed.output
        assert profile in rejected.output


def test_modelspect_verify_accuracy_is_a_command_group(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        accuracy,
        "run_profile",
        lambda **kwargs: accuracy.AccuracyReport(
            generated_at="2026-09-25T12:00:00Z",
            profile="pr",
            snapshot="snap_test_accuracy",
            layers=(accuracy.LayerResult("freshness", "pass", True, "Fresh enough"),),
        ),
    )

    result = CliRunner().invoke(
        cli_mod.app,
        ["verify", "accuracy", "--profile", "pr", "--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output
    assert "Decision engine accuracy" in result.output
    assert (tmp_path / "accuracy.json").is_file()


class DictRegions:
    def __init__(self, text: str):
        self.region = text

    def text(self, source_id, copy_ref, region_id):
        return self.region


def _claim(target: str, field: str, value, subject: str = "lab/model") -> Claim:
    return Claim(
        target=TargetRef(kind="evidence" if field == "bench" else "fact", id=target),
        subject=subject,
        names=("Model",),
        field=field,
        label=field,
        value=value,
        collector=VerificationActor(agent="collector", model_family="gpt", method="read"),
        sources=(
            SourceRef(
                source_id="source",
                snapshot_ref="sha256:" + "a" * 64,
                cited_regions=["table"],
            ),
        ),
    )


def test_fidelity_sampling_covers_facts_evidence_and_offerings() -> None:
    claims = [
        _claim("lab/model#model.context_window", "model.context_window", 10),
        _claim("e-1", "bench", 80),
        _claim(
            "provider/lab/model/global/standard#offering.price.input",
            "offering.price.input",
            1,
            subject="provider/lab/model/global/standard",
        ),
    ]

    sampled = accuracy.sample_verified_claims(claims, size=3, seed="fixed")

    assert {accuracy.claim_category(row) for row in sampled} == {
        "fact",
        "evidence",
        "offering",
    }


def test_a_fidelity_mismatch_enters_the_existing_recrawl_queue(tmp_path: Path) -> None:
    queue = Queue(tmp_path / "verification")
    log = VerificationLog(tmp_path / "verification")
    claim = _claim("lab/model#model.context_window", "context", 10)

    result = accuracy.verify_fidelity_sample(
        [claim],
        regions=DictRegions("Model: Model\ncontext: 20"),
        extractors=[KeyValueExtractor()],
        queue=queue,
        log=log,
        today=date(2026, 9, 25),
        source_urls={"source": "https://example.test/model"},
    )

    assert result.status == "fail"
    assert result.details[0]["outcome"] == "mismatch"
    assert queue.recrawl_requests() == [(claim.target, "mismatch")]
    assert log.latest()[("fact", claim.target.id)].outcome == "mismatch"
    assert result.details[0]["source_urls"] == ["https://example.test/model"]
    assert result.details[0]["read_date"] == "2026-09-25"


def _fidelity(tmp_path: Path, region: str, unread=None):
    queue = Queue(tmp_path / "verification")
    log = VerificationLog(tmp_path / "verification")
    claim = _claim("lab/model#model.context_window", "context", 10)
    result = accuracy.verify_fidelity_sample(
        [claim],
        regions=DictRegions(region),
        extractors=[KeyValueExtractor()],
        queue=queue,
        log=log,
        today=date(2026, 9, 29),
        source_urls={"source": "https://example.test/model"},
        unread=unread,
    )
    return claim, result, queue, log


def test_a_value_no_reader_finds_in_a_changed_source_is_requeued_not_quarantined(
    tmp_path: Path,
) -> None:
    claim, result, queue, log = _fidelity(tmp_path, "Model: Model\nrelease: soon")

    assert result.status == "pass"
    assert result.details[0]["outcome"] == "undetermined"
    assert result.details[0]["reason"] == "source_changed"
    assert result.counts["undetermined"] == 1
    assert result.counts["verified"] == 0
    assert log.latest() == {}
    assert queue.recrawl_requests() == []
    assert queue.pending(changed_only=True) == ([], [claim.target])


def test_a_value_no_reader_finds_in_its_unchanged_source_is_undetermined_not_passed(
    tmp_path: Path,
) -> None:
    claim, result, queue, log = _fidelity(
        tmp_path,
        "Model: Model\nrelease: soon",
        {("fact", "lab/model#model.context_window"): "source_unchanged"},
    )

    assert result.details[0]["outcome"] == "undetermined"
    assert result.details[0]["reason"] == "source_unchanged"
    assert result.counts["verified"] == 0
    assert log.latest() == {}
    assert queue.pending() == ([], [])


def test_a_mismatch_only_on_an_unstated_condition_is_still_a_mismatch() -> None:
    from decision.verify import Diff, Result

    target = TargetRef(kind="evidence", id="lab/model#bench#1")
    condition = Result(target, "mismatch", diffs=(Diff("harness", "unregistered", None),))
    value = Result(target, "mismatch", diffs=(Diff("value", "92.0 percent", None),))

    assert accuracy._read_nothing(condition) is False
    assert accuracy._read_nothing(value) is True


class _Fetches:
    def __init__(self, bodies):
        self.bodies = bodies

    def fetch(self, url, *, etag=None, last_modified=None):
        return FetchResult("ok", 200, body=self.bodies[url], content_type="text/plain")


class _FetchResults:
    def __init__(self, results):
        self.results = results

    def fetch(self, url, *, etag=None, last_modified=None):
        return self.results[url]


def _text_source(source_id: str, fetch: str) -> Source:
    return Source(
        id=source_id,
        url=f"https://example.test/{source_id}",
        fetch=fetch,
        normaliser="text-default",
        cited_regions=[{"id": "table", "locator": {"kind": "page", "value": ""}}],
    )


def _sourced(target: str, source_id: str, snapshot: str = "b") -> Claim:
    return replace(
        _claim(target, "context", 10),
        sources=(
            SourceRef(
                source_id=source_id,
                snapshot_ref="sha256:" + snapshot * 64,
                cited_regions=["table"],
            ),
        ),
    )


def _run_fidelity_fetch(tmp_path: Path, sources, claims, responses):
    store = CopyStore(tmp_path / "copies")
    fetch_diagnostics = {}
    current, unread = accuracy._current_copies(
        [(claim, "key-value-match@1") for claim in claims],
        sources=sources,
        store=store,
        fetcher=_FetchResults(responses),
        as_of=date(2026, 10, 6),
        nightly_methods=frozenset({"key-value-match@1"}),
        fetch_diagnostics=fetch_diagnostics,
    )
    queue = Queue(tmp_path / "verification")
    log = VerificationLog(tmp_path / "verification")
    result = accuracy.verify_fidelity_sample(
        current,
        regions=StoredRegions(store, sources),
        extractors=[KeyValueExtractor()],
        queue=queue,
        log=log,
        today=date(2026, 10, 6),
        source_urls={source_id: str(source.url) for source_id, source in sources.items()},
        unread=unread,
        fetch_diagnostics=fetch_diagnostics,
    )
    return result, unread, queue, log


_PAGE = b"Model: Model\ncontext: 10\n"
_FORBIDDEN = FetchResult("unreachable", 403, error="HTTP 403")


def test_current_copies_pin_new_copies_and_say_what_an_unread_value_is(tmp_path: Path) -> None:
    from decision.sources import CopyStore, fingerprint_bytes

    same, moved = b"context: 10\n", b"context: 10 tokens, revised\n"
    sources = {
        sid: Source(
            id=sid,
            url=f"https://example.test/{sid}",
            fetch="http",
            normaliser="text-default",
            cited_regions=[{"id": "table", "locator": {"kind": "page", "value": ""}}],
        )
        for sid in ("same", "moved")
    }

    def claim(target, source_id, snapshot_ref):
        return replace(
            _claim(target, "context", 10),
            sources=(SourceRef(source_id=source_id, snapshot_ref=snapshot_ref,
                               cited_regions=["table"]),),
        )

    batch = [
        (claim("lab/a#context", "same", fingerprint_bytes(same)), "key-value-match@1"),
        (claim("lab/b#context", "same", fingerprint_bytes(same)), "retained-source-proof@1"),
        (claim("lab/c#context", "moved", fingerprint_bytes(b"old copy")), "key-value-match@1"),
    ]
    store = CopyStore(tmp_path)

    current, unread = accuracy._current_copies(
        batch,
        sources=sources,
        store=store,
        fetcher=_Fetches({"https://example.test/same": same,
                          "https://example.test/moved": moved}),
        as_of=date(2026, 9, 29),
        nightly_methods=frozenset({"key-value-match@1"}),
    )

    assert unread == {
        ("fact", "lab/a#context"): "mismatch",
        ("fact", "lab/b#context"): "source_unchanged",
        ("fact", "lab/c#context"): "source_changed",
    }
    assert current[2].sources[0].snapshot_ref == fingerprint_bytes(moved)
    assert store.get(current[2].sources[0].snapshot_ref) == moved


def test_a_rendered_source_403_is_undetermined_and_the_layer_passes(tmp_path: Path) -> None:
    rendered = _text_source("rendered", "rendered")
    plain = _text_source("plain", "http")
    blocked = _sourced("lab/blocked#context", "rendered")
    others = [_sourced(f"lab/ok-{i}#context", "plain", snapshot="c") for i in range(12)]

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"rendered": rendered, "plain": plain},
        [blocked, *others],
        {
            "https://example.test/rendered": _FORBIDDEN,
            "https://example.test/plain": FetchResult(
                "ok", 200, body=_PAGE, content_type="text/plain"
            ),
        },
    )

    assert unread[("fact", "lab/blocked#context")] == "render_required"
    assert result.details[0]["outcome"] == "undetermined"
    assert result.details[0]["reason"] == "render_required"
    assert result.counts == {"verified": 12, "mismatch": 0, "unreachable": 0, "undetermined": 1,
                             "public_image_lag": 0}
    assert result.status == "pass"
    assert set(log.latest()) == {("fact", claim.target.id) for claim in others}
    assert queue.recrawl_requests() == []
    assert queue.pending() == ([], [])
    config = accuracy.load_config(Path("accuracy.yaml")).data_fidelity
    status, summary, share = accuracy.fidelity_verdict(
        result.counts, drawn=13, wanted=12, config=config
    )
    assert (status, round(share, 3)) == ("pass", 0.077)
    assert "1 of 13 draws (8%) were undetermined" in summary


def test_a_rendered_http_failure_retains_transport_and_copy_in_the_report(tmp_path: Path) -> None:
    claim = _sourced("lab/blocked#context", "rendered")
    result, _, _, _ = _run_fidelity_fetch(
        tmp_path,
        {"rendered": _text_source("rendered", "rendered")},
        [claim],
        {"https://example.test/rendered": _FORBIDDEN},
    )

    assert result.details[0]["sources"] == [{
        "source_id": "rendered",
        "url": "https://example.test/rendered",
        "declared_fetch": "rendered",
        "transport": "http",
        "http_status": 403,
        "error_category": "http_error",
        "copy_ref": None,
        "cited_copy_ref": "sha256:" + "b" * 64,
    }]
    report = accuracy.AccuracyReport(
        generated_at="2026-10-06T00:00:00Z", profile="nightly", snapshot=None,
        layers=(result,),
    )
    markdown, payload = accuracy.write_report(report, tmp_path / "report")
    for path in (markdown, payload):
        text = path.read_text()
        assert '"transport": "http"' in text
        assert '"http_status": 403' in text
        assert "fact:lab/blocked#context" in text
        assert "sha256:" + "b" * 64 in text


def _file_verified(root: Path, claim: Claim, day: date) -> None:
    Queue(root / "verification").file(
        claim, at=datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    )
    result = verify(
        claim, DictRegions(f"Model: Model\ncontext: {claim.value}"),
        [KeyValueExtractor()], today=day,
    )
    assert result.verification is not None
    VerificationLog(root / "verification").append(result.verification)


def _public_and_private_fidelity(tmp_path: Path, monkeypatch, *, corrected_value=20,
                                 corrected_date=date(2026, 10, 10), page_value=20):
    from decision import sources as source_module

    public, private = tmp_path / "public", tmp_path / "private"
    sources = {sid: _text_source(sid, "http") for sid in ("lag", "plain")}
    registry = public / "registry" / "sources.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text(yaml.safe_dump({
        "schema_version": 1,
        "sources": [source.model_dump(mode="json") for source in sources.values()],
    }))
    lag = _sourced("lab/lag#context", "lag")
    claims = [lag, *[_sourced(f"lab/ok-{i}#context", "plain") for i in range(12)]]
    for claim in claims:
        _file_verified(public, claim, date(2026, 10, 6))
    _file_verified(private, replace(lag, value=corrected_value), corrected_date)
    (private / "registry").mkdir(parents=True, exist_ok=True)
    (private / "registry" / "source-terms.json").write_text(json.dumps({"example.test": "permits"}))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": FetchResult(
            "ok", 200, body=f"Model: Model\ncontext: {page_value}\n".encode(), content_type="text/plain"
        ),
        "https://example.test/plain": FetchResult(
            "ok", 200, body=_PAGE, content_type="text/plain"
        ),
    }))
    return public, private, lag


def test_newer_verified_private_correction_reports_public_image_lag_and_replaces_draw(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag = _public_and_private_fidelity(tmp_path, monkeypatch)
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13),
        config=accuracy.load_config().data_fidelity, seed="model335",
        private_data_root=private,
    )

    assert result.status == "pass"
    assert result.counts == {
        "verified": 12, "mismatch": 0, "unreachable": 0, "undetermined": 0,
        "public_image_lag": 1,
    }
    row = next(row for row in result.details["sample"] if row["target"] == "fact:" + lag.target.id)
    assert row["outcome"] == "public_image_lag"
    assert row["reason"] == "newer_verified_private_correction"
    assert row["private_correction"]["verified_date"] == "2026-10-10"
    assert row["private_correction"]["public_verified_date"] == "2026-10-06"
    assert result.details["actual_sample_size"] == 12
    assert result.details["values_drawn"] == 13
    assert "1 draw(s) lagged a newer verified private correction" in result.summary
    assert VerificationLog(public / "verification").latest()[("fact", lag.target.id)].outcome == "verified"
    assert Queue(public / "verification").recrawl_requests() == []


@pytest.mark.parametrize("page_value", [30, 10], ids=["third_value", "frozen_value"])
def test_a_current_reading_that_rejects_the_private_correction_keeps_fidelity_red(
    tmp_path: Path, monkeypatch, page_value,
) -> None:
    from scripts import accuracy_alert

    public, private, claim = _public_and_private_fidelity(
        tmp_path, monkeypatch, page_value=page_value,
    )
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private,
    )

    assert result.status == "fail"
    assert result.counts["mismatch"] == 1
    assert result.counts["public_image_lag"] == 0
    row = next(row for row in result.details["sample"] if row["target"] == "fact:" + claim.target.id)
    assert row["outcome"] == "mismatch"
    assert Queue(public / "verification").recrawl_requests() == [(claim.target, "mismatch")]
    record = VerificationLog(public / "verification").latest()[("fact", claim.target.id)]
    assert record.outcome == "mismatch"
    assert json.loads(record.diff) == row["diff"]
    from decision.model import value_hash
    assert record.target.value_hash == value_hash(10)
    assert record.target.value_hash != value_hash(20)
    if page_value == 30:
        assert row["diff"] == [{"field": "value", "expected": "10", "found": "30"}]
    else:
        assert row["reason"] == "private_correction_not_supported"
        assert row["diff"] == [{
            "field": "private_correction", "expected": "supported", "found": "not_supported",
        }]
    report = accuracy.AccuracyReport(
        generated_at="2026-10-13T00:00:00Z", profile="nightly", snapshot=None, layers=(result,),
    )
    markdown, payload = accuracy.write_report(report, tmp_path / "report")
    alert = accuracy_alert.body(report.to_dict(), "https://example.test/run")
    assert "fact:" + claim.target.id in markdown.read_text()
    assert "fact:" + claim.target.id not in alert
    assert "mismatches 1" in alert
    for text in (markdown.read_text(), payload.read_text(), alert,
                 read_log(Queue(public / "verification").path),
                 read_log(VerificationLog(public / "verification").path)):
        assert '"expected": "20"' not in text
        assert value_hash(20) not in text


def test_private_licence_correction_matches_an_omitted_facet_unit(tmp_path: Path) -> None:
    claim = _claim("deepseek/deepseek-v3-1#licence.user_cap", "licence.user_cap", None,
                   subject="deepseek/deepseek-v3-1")
    correction = replace(claim, value="unbounded", unit="monthly_active_users")
    result = accuracy.verify_fidelity_sample(
        [claim], regions=DictRegions("README without a licence"), extractors=[KeyValueExtractor()],
        queue=Queue(tmp_path / "verification"), log=VerificationLog(tmp_path / "verification"),
        today=date(2026, 10, 13), source_urls={"source": "https://example.test/readme"},
        private_corrections={
            ("fact", claim.target.id): (correction, date(2026, 9, 26), date(2026, 10, 8))
        },
    )

    assert result.details[0]["outcome"] == "public_image_lag"
    assert result.counts["mismatch"] == 0


def _covered_models_draw(tmp_path: Path, private_catalogue: Path | None,
                         page_models: str = "Claude Sonnet 5, Fixture Nova 2") -> dict:
    """A plan's frozen ``models_covered`` that the page has moved on from, and a newer
    private correction naming a model only the private cards hold (MODEL-608)."""
    claim = replace(
        _claim("vendor/subscription/team#offering.subscription.models_covered",
               "offering.subscription.models_covered",
               ["anthropic/claude-sonnet-5", "openai/gpt-5-4"],
               subject="vendor/subscription/team"),
        label="models covered",
    )
    correction = replace(claim, value=["anthropic/claude-sonnet-5", "fixture/nova-2"])
    page = f"Model: Model\nmodels covered: {page_models}\n"
    return accuracy.verify_fidelity_sample(
        [claim], regions=DictRegions(page), extractors=[KeyValueExtractor()],
        queue=Queue(tmp_path / "verification"), log=VerificationLog(tmp_path / "verification"),
        today=date(2026, 12, 5), source_urls={"source": "https://example.test/plans"},
        private_corrections={
            ("fact", claim.target.id): (correction, date(2026, 9, 29), date(2026, 12, 3))
        },
        correction_catalogue=private_catalogue,
    )


def _private_cards(tmp_path: Path) -> Path:
    private = tmp_path / "private"
    for model_id, name in (("anthropic/claude-sonnet-5", "Claude Sonnet 5"),
                           ("fixture/nova-2", "Fixture Nova 2")):
        card = private / "models" / f"{model_id}.md"
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(f"---\nmodel_id: {model_id}\ndisplay_name: {name}\n---\n")
    return private


def test_a_private_correction_is_read_against_the_private_model_cards(tmp_path: Path) -> None:
    """The public cards lack the private-only model, so read against them the page never
    supports the correction; the private tree's cards do (MODEL-608)."""
    result = _covered_models_draw(tmp_path / "with", _private_cards(tmp_path))

    assert result.details[0]["outcome"] == "public_image_lag"
    assert result.details[0]["reason"] == "newer_verified_private_correction"
    assert result.counts["mismatch"] == 0
    # The override ends with the check: the public cards still read the public draw.
    from decision.verify import _catalogue_ids
    assert "fixture/nova-2" not in _catalogue_ids()


def test_the_private_cards_never_hide_a_public_model_the_page_still_lists(
    tmp_path: Path,
) -> None:
    """A model the public cards know keeps its public match even when the private cards
    lack it, so a correction that drops it is not supported (MODEL-608)."""
    result = _covered_models_draw(
        tmp_path / "with", _private_cards(tmp_path),
        page_models="Claude Sonnet 5, GPT-5.4, Fixture Nova 2",
    )

    assert result.details[0]["outcome"] == "mismatch"
    assert result.counts["public_image_lag"] == 0


def test_a_page_listing_only_another_private_model_does_not_support_the_correction(
    tmp_path: Path,
) -> None:
    """The subscription reader keeps a plan's list whose every name only the private cards
    hold, so a page naming a different private model rejects the correction (MODEL-608)."""
    from decision.verify import SubscriptionPageExtractor

    private = tmp_path / "private"
    for model_id, name in (("fixture/nova-2", "Fixture Nova 2"),
                           ("fixture/orion-3", "Fixture Orion 3")):
        card = private / "models" / f"{model_id}.md"
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(f"---\nmodel_id: {model_id}\ndisplay_name: {name}\n---\n")
    claim = replace(
        _claim("vendor/subscription/team#offering.subscription.models_covered",
               "offering.subscription.models_covered", ["anthropic/claude-sonnet-5"],
               subject="vendor/subscription/team"),
        names=("Team",),
    )
    correction = replace(claim, value=["fixture/nova-2"])
    page = "Plan | Team\nFixture Orion 3 | Included\n"
    result = accuracy.verify_fidelity_sample(
        [claim], regions=DictRegions(page), extractors=[SubscriptionPageExtractor()],
        queue=Queue(tmp_path / "verification"), log=VerificationLog(tmp_path / "verification"),
        today=date(2026, 12, 5), source_urls={"source": "https://example.test/plans"},
        private_corrections={
            ("fact", claim.target.id): (correction, date(2026, 9, 29), date(2026, 12, 3))
        },
        correction_catalogue=private,
    )

    assert result.details[0]["outcome"] != "public_image_lag"
    assert result.counts["public_image_lag"] == 0


def test_without_the_private_cards_the_private_only_model_keeps_the_draw_red(
    tmp_path: Path,
) -> None:
    result = _covered_models_draw(tmp_path, None)

    assert result.details[0]["outcome"] == "mismatch"
    assert result.counts["mismatch"] == 1


def test_a_newer_private_citation_replaces_a_failed_frozen_source(tmp_path: Path, monkeypatch) -> None:
    from decision import sources as source_module

    public, private, lag = _public_and_private_fidelity(tmp_path, monkeypatch)
    corrected = replace(lag, value=20, sources=(SourceRef(
        source_id="corrected-licence", snapshot_ref="sha256:" + "f" * 64,
        cited_regions=["page"],
    ),))
    Queue(private / "verification").file(corrected, at=datetime(2026, 10, 10, tzinfo=UTC))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": _FORBIDDEN,
        "https://example.test/plain": FetchResult(
            "ok", 200, body=_PAGE, content_type="text/plain"
        ),
    }))
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private,
    )

    assert result.status == "pass"
    assert result.counts["public_image_lag"] == 1
    assert result.counts["unreachable"] == 0
    assert result.details["actual_sample_size"] == 12
    assert result.details["values_drawn"] == 13
    row = next(row for row in result.details["sample"] if row["outcome"] == "public_image_lag")
    assert row["sources"][0]["http_status"] == 403
    assert row["sources"][0]["copy_ref"] is None
    assert "value_hash" not in row["private_correction"]
    assert "corrected-licence" not in json.dumps(result.details)
    assert VerificationLog(public / "verification").latest()[("fact", lag.target.id)].outcome == "verified"
    assert Queue(public / "verification").recrawl_requests() == []


def test_nightly_cli_loads_private_corrections(tmp_path: Path, monkeypatch) -> None:
    public, private, _ = _public_and_private_fidelity(tmp_path, monkeypatch)
    output = tmp_path / "report"

    assert accuracy.main([
        "--root", str(public), "--profile", "nightly", "--layers", "data_fidelity",
        "--private-data-root", str(private), "--date", "2026-10-13",
        "--seed", "model335", "--output-dir", str(output),
    ]) == 0
    report = json.loads((output / "accuracy.json").read_text())
    assert report["layers"][0]["counts"]["public_image_lag"] == 1


_SHELL = FetchResult("ok", 200, body=b"", content_type="text/plain")
_OK = FetchResult("ok", 200, body=_PAGE, content_type="text/plain")


def _write_registry(root: Path, sources: dict[str, Source]) -> None:
    registry = root / "registry" / "sources.yaml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(yaml.safe_dump({
        "schema_version": 1,
        "sources": [source.model_dump(mode="json") for source in sources.values()],
    }))


def _shell_fidelity(tmp_path: Path, monkeypatch, *, kept_on_shell: int = 0, rehomed=_OK,
                    cite_only=_OK):
    """A public image whose ``lag`` source now answers a shell (MODEL-575), with 12 values
    on a readable source and ``kept_on_shell`` more values on the shell source. The private
    data registers ``rehomed`` (answering ``rehomed``), ``lag-alias`` (``lag``'s URL) and
    ``citeonly`` on a cite-only host (answering ``cite_only``)."""
    from decision import sources as source_module

    public, private = tmp_path / "public", tmp_path / "private"
    _write_registry(public, {sid: _text_source(sid, "http") for sid in ("lag", "plain")})
    alias = _text_source("lag-alias", "http").model_copy(
        update={"url": "https://example.test/lag"})
    _write_registry(private, {
        **{sid: _text_source(sid, "http") for sid in ("lag", "plain", "rehomed", "rehomed2")},
        "lag-alias": alias,
        "citeonly": _text_source("citeonly", "http").model_copy(
            update={"url": "https://x.ai/rehomed"}),
    })
    lag = _sourced("lab/lag#context", "lag")
    kept = [_sourced(f"lab/kept-{i}#context", "lag") for i in range(kept_on_shell)]
    claims = [lag, *kept, *[_sourced(f"lab/ok-{i}#context", "plain") for i in range(12)]]
    for claim in claims:
        _file_verified(public, claim, date(2026, 10, 6))
    # The private data starts as the image did: each claim filed and checked.
    for claim in claims:
        _file_verified(private, claim, date(2026, 10, 6))
        Queue(private / "verification").checked(
            Result(claim.target, "verified"), at=datetime(2026, 10, 6, 1, tzinfo=UTC))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": _SHELL,
        "https://example.test/plain": _OK,
        "https://example.test/rehomed": rehomed,
        "https://example.test/rehomed2": rehomed,
        "https://x.ai/rehomed": cite_only,
    }))
    return public, private, lag, len(claims)


def _file_checked(root: Path, claim: Claim, at: datetime, outcome: str = "verified") -> None:
    queue = Queue(root / "verification")
    queue.file(claim, at=at)
    queue.checked(Result(claim.target, outcome), at=at + timedelta(hours=1))


def _rehomed(claim: Claim, *source_ids: str) -> Claim:
    return replace(claim, sources=tuple(
        SourceRef(source_id=sid, snapshot_ref="sha256:" + "e" * 64, cited_regions=["table"])
        for sid in source_ids))


def _shell_run(public: Path, private: Path, size: int, as_of: date = date(2026, 10, 13)):
    # Every value is drawn: the sample asks for all of them but one.
    return accuracy.data_fidelity(
        public, as_of=as_of, config=accuracy.load_config().data_fidelity,
        sample_size=size - 1, seed="model575", private_data_root=private,
    )


def _lag_row(result, lag: Claim) -> dict:
    return next(row for row in result.details["sample"] if row["target"] == "fact:" + lag.target.id)


@pytest.mark.parametrize("outcome", ["verified", "cited"])
def test_a_draw_re_cited_on_other_sources_in_private_data_is_lag_not_a_shell_failure(
    tmp_path: Path, monkeypatch, outcome,
) -> None:
    # ``cited``: MODEL-556 filed cite-only re-homes with a cited check and no log record.
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC), outcome)

    result = _shell_run(public, private, size)

    assert result.status == "pass", result.summary
    assert result.counts["public_image_lag"] == 1
    assert result.counts["unreachable"] == 0
    assert result.details["shell_page"] == 0
    assert result.details["values_drawn"] == size
    row = _lag_row(result, lag)
    assert row["outcome"] == "public_image_lag"
    assert row["reason"] == accuracy.SUPERSEDED_RECITED
    assert row["sources"][0]["error_category"] == "shell_page"
    assert row["private_correction"] == {
        "public_verified_date": "2026-10-06", "superseded_date": "2026-10-10"}
    # The private version's sources never reach the report.
    assert "rehomed" not in json.dumps(result.details)
    assert "0 draw(s) lagged a newer verified private correction" in result.summary
    assert "1 draw(s) were superseded in the private data" in result.summary
    frozen = VerificationLog(public / "verification").latest()[("fact", lag.target.id)]
    assert frozen.outcome == "verified"
    assert Queue(public / "verification").recrawl_requests() == []


def test_a_draw_retired_in_private_data_is_lag_not_a_shell_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _append_retired(private, lag, "2026-10-09T00:00:00+00:00")

    result = _shell_run(public, private, size)

    assert result.status == "pass", result.summary
    assert result.counts["public_image_lag"] == 1
    assert result.details["shell_page"] == 0
    row = _lag_row(result, lag)
    assert row["reason"] == accuracy.SUPERSEDED_RETIRED
    assert row["private_correction"]["superseded_date"] == "2026-10-09"


def _append_retired(private: Path, claim: Claim, at: str) -> None:
    events = private / "verification" / "queue" / "events.jsonl"
    with segment_for_write(events).open("a", encoding="utf-8") as handle:  # a later line
        handle.write(json.dumps({"event": "retired", "at": at,
                                 "target": claim.target.model_dump(), "reason": "no_data_row"})
                     + "\n")


def _assert_shell_fails(result, lag: Claim) -> None:
    assert result.status == "fail"
    assert result.details["shell_page"] == 1
    assert "returned a shell page (shell_page)" in result.summary
    assert _lag_row(result, lag)["outcome"] != "public_image_lag"


@pytest.mark.parametrize("private_sources", [
    ("lag",), ("lag", "rehomed"), ("lag-alias",), ("unregistered",),
], ids=["same_sources", "still_cites_the_shell", "same_url_other_id", "unregistered"])
def test_a_shell_source_the_private_version_still_cites_still_fails(
    tmp_path: Path, monkeypatch, private_sources,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, *private_sources), datetime(2026, 10, 10, tzinfo=UTC))

    _assert_shell_fails(_shell_run(public, private, size), lag)


@pytest.mark.parametrize("replacement", [_SHELL, _FORBIDDEN], ids=["shell", "forbidden"])
def test_a_broken_replacement_never_excuses_a_broken_original(
    tmp_path: Path, monkeypatch, replacement,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch, rehomed=replacement)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC))

    _assert_shell_fails(_shell_run(public, private, size), lag)


def test_a_replacement_that_does_not_state_the_value_never_excuses_a_shell(
    tmp_path: Path, monkeypatch,
) -> None:
    # The private queue says "verified", but this run's copy of the replacement reads
    # another value: the check may have been of an earlier claim (MODEL-575 review).
    other = FetchResult("ok", 200, body=b"Model: Model\ncontext: 30\n", content_type="text/plain")
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch, rehomed=other)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC))

    _assert_shell_fails(_shell_run(public, private, size), lag)


def test_a_fresh_cite_only_copy_of_the_replacement_excuses_a_shell(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, "citeonly"), datetime(2026, 10, 10, tzinfo=UTC),
                  "cited")

    result = _shell_run(public, private, size)

    assert result.status == "pass", result.summary
    assert _lag_row(result, lag)["reason"] == accuracy.SUPERSEDED_RECITED
    assert "x.ai" not in json.dumps(result.details)
    # The cite-only copy has the very bytes of the public ``plain`` page; its citation
    # record must not turn those public draws into ``cited``.
    assert _OK.body == _PAGE
    assert result.counts["verified"] == 12
    assert result.counts.get("cited", 0) == 0
    assert {row["outcome"] for row in result.details["sample"]
            if row["target"].startswith("fact:lab/ok-")} == {"verified"}


def test_a_stale_cite_only_redirect_never_grants_cited_to_a_fresh_wrong_page(
    tmp_path: Path, monkeypatch,
) -> None:
    # The queued claim remembers a cite-only redirect; this run's copy is an ordinary page
    # that states another value. Only this run's fetch metadata counts.
    other = FetchResult("ok", 200, body=b"Model: Model\ncontext: 30\n", content_type="text/plain")
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch, rehomed=other)
    stale = _rehomed(lag, "rehomed")
    stale = replace(stale, sources=(stale.sources[0].model_copy(
        update={"resolved_urls": ["https://x.ai/rehomed"]}),))
    _file_checked(private, stale, datetime(2026, 10, 10, tzinfo=UTC), "cited")

    _assert_shell_fails(_shell_run(public, private, size), lag)


def test_two_identical_same_host_replacements_are_both_shells(
    tmp_path: Path, monkeypatch,
) -> None:
    # Two different URLs on one host, the same bytes: MODEL-519 calls both shells, so the
    # one fetched first may not excuse the draw either.
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, "rehomed", "rehomed2"),
                  datetime(2026, 10, 10, tzinfo=UTC))

    _assert_shell_fails(_shell_run(public, private, size), lag)


def _redirected_shell(monkeypatch, *hops: str) -> None:
    """``lag`` answers a shell after redirecting through ``hops`` (MODEL-575)."""
    from decision import sources as source_module

    shell = replace(_SHELL, resolved_urls=("https://example.test/lag", *hops))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": shell, "https://example.test/plain": _OK}))


def test_a_shell_that_lands_on_a_render_only_host_is_render_required(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _redirected_shell(monkeypatch, "https://aistudio.google.com/models/lag")

    result = _shell_run(public, private, size)

    assert result.status == "pass", result.summary
    assert result.details["shell_page"] == 0
    assert result.counts["unreachable"] == 0
    assert result.counts["undetermined"] == 1
    assert result.details["values_drawn"] == size
    assert "1 draw(s) needed a renderer (render_required)" in result.summary
    row = _lag_row(result, lag)
    assert row["outcome"] == "undetermined"
    assert row["reason"] == "render_required"
    assert row["sources"][0]["error_category"] == "render_required"
    assert Queue(public / "verification").recrawl_requests() == []


@pytest.mark.parametrize("hops", [
    (),
    ("https://ai.google.dev/elsewhere",),
    ("https://aistudio.google.com.example.test/lag",),
    ("https://aistudio.google.com/lag", "https://example.test/landing"),
], ids=["no_redirect", "other_host", "lookalike_host", "passes_through_only"])
def test_a_shell_that_does_not_land_on_a_render_only_host_still_fails(
    tmp_path: Path, monkeypatch, hops,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _redirected_shell(monkeypatch, *hops)

    result = _shell_run(public, private, size)

    _assert_shell_fails(result, lag)
    assert _lag_row(result, lag)["outcome"] == "unreachable"


@pytest.mark.parametrize(("other_fetch", "expected"), [
    ("http", "unreachable"), ("rendered", "undetermined"),
], ids=["http_source_fails", "rendered_source_as_before"])
def test_a_render_only_shell_beside_another_failed_source(
    tmp_path: Path, other_fetch, expected,
) -> None:
    # The render-only shell counts as a rendered source would, no more: a failed
    # ``fetch: http`` source beside it keeps the draw unreachable (MODEL-575).
    sources = {"lag": _text_source("lag", "http"), "other": _text_source("other", other_fetch)}
    claim = replace(_sourced("lab/mixed#context", "lag"), sources=tuple(
        SourceRef(source_id=sid, snapshot_ref="sha256:" + "b" * 64, cited_regions=["table"])
        for sid in ("lag", "other")))
    shell = replace(_SHELL, resolved_urls=(
        "https://example.test/lag", "https://aistudio.google.com/models/lag"))

    result, unread, _, _ = _run_fidelity_fetch(tmp_path, sources, [claim], {
        "https://example.test/lag": shell, "https://example.test/other": _FORBIDDEN})

    assert result.details[0]["outcome"] == expected
    assert unread[("fact", claim.target.id)] == (
        "render_required" if expected == "undetermined" else "source_changed")
    categories = [row["error_category"] for row in result.details[0]["sources"]]
    assert categories == ["render_required", "http_error"]


def test_an_http_error_from_a_render_only_host_still_fails(
    tmp_path: Path, monkeypatch,
) -> None:
    from decision import sources as source_module

    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    gone = FetchResult("ok", 404, content_type="text/html", resolved_urls=(
        "https://example.test/lag", "https://aistudio.google.com/models/lag"))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": gone, "https://example.test/plain": _OK}))

    result = _shell_run(public, private, size)

    assert result.status == "fail"
    row = _lag_row(result, lag)
    assert row["outcome"] == "unreachable"
    assert row["sources"][0]["error_category"] == "http_error"


def test_two_identical_same_host_replacements_are_both_shells_unit(tmp_path: Path) -> None:
    from decision.sources import CopyStore

    sources = {sid: _text_source(sid, "http") for sid in ("rehomed", "rehomed2", "solo")}
    bodies = {"https://example.test/rehomed": _OK, "https://example.test/rehomed2": _OK,
              "https://example.test/solo": FetchResult(
                  "ok", 200, body=b"Model: Model\ncontext: 11\n", content_type="text/plain")}
    healthy = accuracy._healthy_private_sources(
        {"rehomed", "rehomed2", "solo"}, sources, store=CopyStore(tmp_path / "copies"),
        fetcher=_FetchResults(bodies), as_of=date(2026, 10, 13))
    assert set(healthy) == {"solo"}


def test_private_re_reads_use_their_own_http_client(tmp_path: Path, monkeypatch) -> None:
    import httpx

    from decision import sources as source_module

    real_fetcher = source_module.Fetcher
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC))
    seen: list[tuple[int, str, str | None]] = []
    clients: list[int] = []

    def factory():
        index = len(clients)
        clients.append(index)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            seen.append((index, url, request.headers.get("cookie")))
            if url.endswith("/rehomed"):
                # A private response that sets a cookie for the whole host.
                return httpx.Response(200, content=_PAGE, headers={
                    "content-type": "text/plain", "set-cookie": "private=1; Path=/"})
            if url.endswith("/lag"):
                return httpx.Response(200, content=b"", headers={"content-type": "text/plain"})
            return httpx.Response(200, content=_PAGE, headers={"content-type": "text/plain"})

        return real_fetcher(
            httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)

    monkeypatch.setattr(source_module, "Fetcher", factory)

    result = _shell_run(public, private, size)

    assert result.counts["public_image_lag"] == 1, result.summary
    private_clients = {index for index, url, _ in seen if url.endswith("/rehomed")}
    public_clients = {index for index, url, _ in seen if not url.endswith("/rehomed")}
    assert private_clients and public_clients and not private_clients & public_clients
    assert all(cookie is None for index, url, cookie in seen if index in public_clients)


def test_a_private_re_read_that_raises_keeps_the_draw(tmp_path: Path, monkeypatch) -> None:
    from decision import verify as verify_module

    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC))
    real = verify_module.verify

    def flaky(claim, *args, **kwargs):
        if any(source.source_id == "rehomed" for source in claim.sources):
            raise RuntimeError("reader failed")
        return real(claim, *args, **kwargs)

    monkeypatch.setattr(verify_module, "verify", flaky)

    _assert_shell_fails(_shell_run(public, private, size), lag)


@pytest.mark.parametrize("outcome", ["mismatch", "unreachable", None],
                         ids=["mismatch", "unreachable", "never_checked"])
def test_a_draw_not_verified_in_private_data_still_fails_on_a_shell(
    tmp_path: Path, monkeypatch, outcome,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    rehomed = _rehomed(lag, "rehomed")
    if outcome is None:
        Queue(private / "verification").file(rehomed, at=datetime(2026, 10, 10, tzinfo=UTC))
    else:
        _file_checked(private, rehomed, datetime(2026, 10, 10, tzinfo=UTC), outcome)

    _assert_shell_fails(_shell_run(public, private, size), lag)


def test_a_check_that_may_belong_to_an_earlier_filing_does_not_excuse_a_shell(
    tmp_path: Path, monkeypatch,
) -> None:
    # Two filings, then one check: the check may be of the first, still on the shell.
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    queue = Queue(private / "verification")
    queue.file(_rehomed(lag, "lag"), at=datetime(2026, 10, 9, tzinfo=UTC))
    queue.file(_rehomed(lag, "rehomed"), at=datetime(2026, 10, 10, tzinfo=UTC))
    queue.checked(Result(lag.target, "verified"), at=datetime(2026, 10, 10, 1, tzinfo=UTC))

    _assert_shell_fails(_shell_run(public, private, size), lag)


def test_a_re_cite_with_a_changed_value_is_not_a_supersession(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _file_checked(private, replace(_rehomed(lag, "rehomed"), value=20),
                  datetime(2026, 10, 10, tzinfo=UTC))

    result = _shell_run(public, private, size)

    assert result.details["shell_page"] == 1
    assert result.status == "fail"


@pytest.mark.parametrize(("at", "as_of"), [
    ("2026-10-20T00:00:00+00:00", date(2026, 10, 13)),   # after the run date
    ("2026-10-05T00:00:00+00:00", date(2026, 10, 13)),   # older than the frozen record
    ("2026-10-13T20:00:00-05:00", date(2026, 10, 13)),   # the 14th in UTC
], ids=["after_run", "before_frozen_record", "after_run_in_utc"])
def test_a_retirement_outside_the_window_does_not_excuse_a_shell(
    tmp_path: Path, monkeypatch, at, as_of,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _append_retired(private, lag, at)

    _assert_shell_fails(_shell_run(public, private, size, as_of), lag)


def test_a_re_filing_after_the_run_date_does_not_undo_a_retirement(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch)
    _append_retired(private, lag, "2026-10-09T00:00:00+00:00")
    Queue(private / "verification").file(lag, at=datetime(2026, 10, 20, tzinfo=UTC))

    result = _shell_run(public, private, size)

    assert result.status == "pass", result.summary
    assert _lag_row(result, lag)["reason"] == accuracy.SUPERSEDED_RETIRED


def test_an_excused_draw_does_not_hide_a_shell_another_kept_draw_cites(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, lag, size = _shell_fidelity(tmp_path, monkeypatch, kept_on_shell=1)
    _file_checked(private, _rehomed(lag, "rehomed"), datetime(2026, 10, 10, tzinfo=UTC))

    result = _shell_run(public, private, size)

    assert result.status == "fail"
    assert result.counts["public_image_lag"] == 1
    assert result.details["shell_page"] == 1


def test_a_terms_register_refusal_is_never_excused_by_private_data() -> None:
    key = ("fact", "lab/lag#context")
    superseded = {key: (accuracy.SUPERSEDED_RECITED, frozenset({"rehomed"}),
                        date(2026, 10, 6), date(2026, 10, 10))}
    urls = {"rehomed": "https://example.test/rehomed"}

    def excused(category, *, key=key, healthy=("rehomed",)):
        rows = [{"source_id": "lag", "url": "https://example.test/lag",
                 "error_category": category}]
        return accuracy._excused_by_private_data(
            key, rows, superseded, private_urls=urls, healthy=healthy)

    assert excused("shell_page")
    assert not excused("redirect_unclassified")
    assert not excused("terms_register_unreadable")
    assert not excused(None)
    assert not excused("shell_page", healthy=())
    assert not excused("shell_page", key=("fact", "other"))


@pytest.mark.parametrize(("value", "verified_date"), [
    (20, date(2026, 10, 5)), (20, date(2026, 10, 6)),
    (20, date(2026, 10, 14)), (10, date(2026, 10, 10)),
])
def test_private_records_that_do_not_prove_newer_value_lag_leave_mismatches_gating(
    tmp_path: Path, monkeypatch, value, verified_date,
) -> None:
    public, private, _ = _public_and_private_fidelity(
        tmp_path, monkeypatch, corrected_value=value, corrected_date=verified_date
    )
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private,
    )

    assert result.status == "fail"
    assert result.counts["mismatch"] == 1
    assert result.counts["public_image_lag"] == 0


@pytest.mark.parametrize("invalid_proof", [
    "unverified", "other_target", "hash_mismatch", "conditions", "subject", "field", "unit", "base_model",
])
def test_a_private_correction_must_match_the_verified_target_value_and_scope(
    tmp_path: Path, monkeypatch, invalid_proof,
) -> None:
    public, private, lag = _public_and_private_fidelity(tmp_path, monkeypatch)
    log = VerificationLog(private / "verification")
    record = log.latest()[("fact", lag.target.id)]
    if invalid_proof == "unverified":
        log.append(record.model_copy(update={"outcome": "unreachable", "date": date(2026, 10, 11)}))
    elif invalid_proof == "other_target":
        for part in log_files(log.path):  # the whole log: legacy file and segments (MODEL-599)
            part.unlink()
        _file_verified(private, replace(lag, target=TargetRef(kind="fact", id="lab:other"), value=20),
                       date(2026, 10, 10))
    else:
        changes = {
            "hash_mismatch": {"value": 30}, "conditions": {"conditions": {"harness": "other"}},
            "subject": {"subject": "lab/other"}, "field": {"field": "other"},
            "unit": {"unit": "usd"}, "base_model": {"base_model": "lab/base"},
        }
        changed = replace(lag, **{"value": 20, **changes[invalid_proof]})
        Queue(private / "verification").file(changed, at=datetime(2026, 10, 11, tzinfo=UTC))
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private,
    )

    assert result.status == "fail"
    assert result.counts["mismatch"] == 1
    assert result.counts["public_image_lag"] == 0


def test_public_image_lag_does_not_count_towards_the_assessed_floor(tmp_path: Path, monkeypatch) -> None:
    public, private, _ = _public_and_private_fidelity(tmp_path, monkeypatch)
    result = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13),
        config=replace(accuracy.load_config().data_fidelity, max_values_drawn=12),
        seed="model335", private_data_root=private,
    )

    assert result.status == "fail"
    assert result.details["actual_sample_size"] == 11
    assert "Only 11 of 12 values could be assessed" in result.summary


def test_public_image_lag_does_not_dilute_the_undetermined_share() -> None:
    counts = {"verified": 12, "mismatch": 0, "unreachable": 0,
              "undetermined": 20, "public_image_lag": 80}
    status, summary, share = accuracy.fidelity_verdict(
        counts, drawn=112, wanted=12, config=accuracy.load_config().data_fidelity,
    )

    assert (status, share) == ("fail", 0.625)
    assert "20 of 32 draws (62%) were undetermined" in summary
    assert "That is above the 60% limit" in summary


def test_a_missing_private_verification_checkout_cannot_silently_disable_lag_detection(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, _ = _public_and_private_fidelity(tmp_path, monkeypatch)
    for part in log_files(private / "verification" / "log.jsonl"):  # the whole log (MODEL-599)
        part.unlink()

    with pytest.raises(ValueError, match="missing verification records"):
        accuracy.data_fidelity(
            public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
            private_data_root=private,
        )


def test_private_queue_validation_errors_hide_private_claim_content(tmp_path: Path, monkeypatch) -> None:
    public, private, lag = _public_and_private_fidelity(tmp_path, monkeypatch)
    claim = lag.to_dict()
    claim["target"]["id"] = "private-sentinel-target"
    claim["names"] = []
    path = private / "verification" / "queue" / "events.jsonl"
    for part in log_files(path):  # replace the whole queue: legacy file and segments (MODEL-599)
        part.unlink()
    path.write_text(json.dumps({"event": "collected", "claim": claim}) + "\n")

    with pytest.raises(ValueError) as caught:
        accuracy.data_fidelity(
            public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
            private_data_root=private,
        )
    assert "private-sentinel-target" not in str(caught.value)
    assert str(caught.value) == "private correction verification records could not be read"


def test_nightly_checks_out_private_verification_for_the_correction_reader() -> None:
    workflow = yaml.load(
        Path(".github/workflows/accuracy-nightly.yml").read_text(), Loader=yaml.BaseLoader
    )
    steps = workflow["jobs"]["accuracy"]["steps"]
    fetch = next(step for step in steps if step.get("name") == "Read private verification records")
    assert fetch["if"] == "vars.DATA_SPLIT_ENABLED == 'true'"
    assert fetch["env"]["DATA_TOKEN"] == "${{ secrets.MODELSPEC_DATA_TOKEN }}"
    assert "https://github.com/turbobeest/modelspec-data.git" in fetch["run"]
    assert ".accuracy-private" in fetch["run"]
    command = next(step["run"] for step in steps if step.get("name") == "Run network accuracy layers")
    assert "--private-data-root .accuracy-private" in command
    assert '"$DATA_SPLIT_ENABLED" = "true"' in command


def test_a_rendered_source_that_answers_and_contradicts_the_value_is_a_mismatch(
    tmp_path: Path,
) -> None:
    """render_required covers only a refused fetch, never a page that was read."""
    claim = _sourced("lab/answered#context", "rendered")

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"rendered": _text_source("rendered", "rendered")},
        [claim],
        {
            "https://example.test/rendered": FetchResult(
                "ok", 200, body=b"Model: Model\ncontext: 99\n", content_type="text/plain"
            ),
        },
    )

    assert unread[("fact", "lab/answered#context")] == "source_changed"
    assert result.status == "fail"
    assert result.details[0]["outcome"] == "mismatch"
    assert result.counts == {"verified": 0, "mismatch": 1, "unreachable": 0, "undetermined": 0,
                             "public_image_lag": 0}
    assert queue.recrawl_requests() == [(claim.target, "mismatch")]


def test_a_plain_http_source_403_is_still_unreachable(tmp_path: Path) -> None:
    plain = _text_source("plain", "http")
    claim = _sourced("lab/blocked#context", "plain")

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"plain": plain},
        [claim],
        {"https://example.test/plain": _FORBIDDEN},
    )

    assert unread[("fact", "lab/blocked#context")] == "source_changed"
    assert result.status == "fail"
    assert result.details[0]["outcome"] == "unreachable"
    assert result.details[0]["reason"] == "unreachable:plain#table"
    assert result.counts == {"verified": 0, "mismatch": 0, "unreachable": 1, "undetermined": 0,
                             "public_image_lag": 0}
    assert queue.recrawl_requests() == [(claim.target, "unreachable")]
    assert log.latest()[("fact", "lab/blocked#context")].outcome == "unreachable"
    assert queue.pending() == ([], [])


def test_a_200_the_cache_cannot_retain_stays_unreachable(tmp_path: Path) -> None:
    """A text source that answers 200 with a PDF stores nothing. Flag off."""
    plain = _text_source("plain", "http")
    claim = _sourced("lab/pdf#context", "plain")

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"plain": plain},
        [claim],
        {
            "https://example.test/plain": FetchResult(
                "ok", 200, body=b"%PDF-1.4 not retained", content_type="application/pdf",
            ),
        },
    )

    assert unread[("fact", "lab/pdf#context")] == "source_changed"
    assert result.status == "fail"
    assert result.details[0]["outcome"] == "unreachable"
    assert result.details[0]["reason"] == "unreachable:plain#table"
    assert result.counts == {"verified": 0, "mismatch": 0, "unreachable": 1, "undetermined": 0,
                             "public_image_lag": 0}
    assert queue.recrawl_requests() == [(claim.target, "unreachable")]
    assert log.latest()[("fact", "lab/pdf#context")].outcome == "unreachable"
    assert queue.pending() == ([], [])
    assert not (tmp_path / "copies" / "fetch-failures").exists()


def test_a_403_on_a_rendered_source_beside_a_failed_http_source_stays_unreachable(
    tmp_path: Path,
) -> None:
    rendered = _text_source("rendered", "rendered")
    plain = _text_source("plain", "http")
    claim = replace(
        _claim("lab/mixed#context", "context", 10),
        sources=(
            SourceRef(
                source_id="rendered",
                snapshot_ref="sha256:" + "b" * 64,
                cited_regions=["table"],
            ),
            SourceRef(
                source_id="plain",
                snapshot_ref="sha256:" + "c" * 64,
                cited_regions=["table"],
            ),
        ),
    )

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"rendered": rendered, "plain": plain},
        [claim],
        {
            "https://example.test/rendered": _FORBIDDEN,
            "https://example.test/plain": _FORBIDDEN,
        },
    )

    assert unread[("fact", "lab/mixed#context")] == "source_changed"
    assert result.status == "fail"
    assert result.details[0]["outcome"] == "unreachable"
    assert result.details[0]["reason"] == "unreachable:rendered#table; unreachable:plain#table"
    assert result.counts["unreachable"] == 1
    assert queue.recrawl_requests() == [(claim.target, "unreachable")]
    assert log.latest()[("fact", "lab/mixed#context")].outcome == "unreachable"


def test_a_promoted_mismatch_is_queued_as_a_mismatch(tmp_path: Path) -> None:
    claim, result, queue, log = _fidelity(
        tmp_path,
        "no key value pairs here",
        {("fact", "lab/model#model.context_window"): "mismatch"},
    )

    assert result.details[0]["outcome"] == "mismatch"
    assert queue.recrawl_requests() == [(claim.target, "mismatch")]


def test_fidelity_fails_when_too_many_draws_are_undetermined() -> None:
    config = accuracy.load_config(Path("accuracy.yaml")).data_fidelity
    counts = dict.fromkeys(accuracy.FIDELITY_OUTCOMES, 0)

    ok = {**counts, "verified": 12, "undetermined": 6}
    too_many = {**counts, "verified": 12, "undetermined": 20}
    short = {**counts, "verified": 3, "undetermined": 3}

    assert accuracy.fidelity_verdict(ok, drawn=18, wanted=12, config=config)[0] == "pass"
    status, summary, share = accuracy.fidelity_verdict(
        too_many, drawn=32, wanted=12, config=config
    )
    assert (status, round(share, 3)) == ("fail", 0.625)
    assert "20 of 32 draws (62%) were undetermined" in summary
    assert accuracy.fidelity_verdict(short, drawn=6, wanted=12, config=config)[0] == "fail"


def test_fidelity_fails_when_render_required_draws_exceed_the_undetermined_share(
    tmp_path: Path,
) -> None:
    config = accuracy.load_config(Path("accuracy.yaml")).data_fidelity
    rendered = _text_source("rendered", "rendered")
    claims = [_sourced(f"lab/blocked-{i}#context", "rendered") for i in range(20)]

    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path,
        {"rendered": rendered},
        claims,
        {"https://example.test/rendered": _FORBIDDEN},
    )

    assert unread == {("fact", claim.target.id): "render_required" for claim in claims}
    assert result.counts == {"verified": 0, "mismatch": 0, "unreachable": 0, "undetermined": 20,
                             "public_image_lag": 0}
    assert [row["reason"] for row in result.details] == ["render_required"] * 20
    assert log.latest() == {}
    assert queue.recrawl_requests() == []
    assert queue.pending() == ([], [])
    counts = {**result.counts, "verified": 12}
    status, summary, share = accuracy.fidelity_verdict(
        counts, drawn=32, wanted=12, config=config
    )
    assert (status, round(share, 3)) == ("fail", 0.625)
    assert "20 of 32 draws (62%) were undetermined" in summary
    assert "That is above the 60% limit." in summary


def test_a_nightly_reader_that_cannot_reread_its_own_verified_bytes_fails(
    tmp_path: Path,
) -> None:
    claim, result, queue, log = _fidelity(
        tmp_path,
        "Model: Model\nrelease: soon",
        {("fact", "lab/model#model.context_window"): "mismatch"},
    )

    assert result.status == "fail"
    assert result.details[0]["outcome"] == "mismatch"
    assert queue.recrawl_requests() == [(claim.target, "mismatch")]


def test_an_open_llm_leaderboard_projection_is_rebuilt_from_the_fetched_result() -> None:
    from decision.verify import StructuredDataExtractor, verify

    url = (
        "https://huggingface.co/datasets/open-llm-leaderboard-old/results/resolve/"
        "23474373f8874f9057d23b97e5a41e911d2721c5/lab/Model/results_2024-04-16T04-20-00.json"
    )
    raw = json.dumps(
        {
            "config_general": {"model_name": "lab/Model"},
            "results": {"harness|hendrycksTest-us_foreign_policy|5": {"acc": 0.92}},
        }
    ).encode()
    claim = Claim(
        target=TargetRef(kind="evidence", id="lab/model#mmlu_us_foreign_policy#1"),
        subject="lab/model",
        names=("lab/Model",),
        field="mmlu_us_foreign_policy",
        label="mmlu_us_foreign_policy",
        value=92.0,
        unit="percent",
        collector=accuracy_collector("hf-result-projection@1"),
        sources=(SourceRef(source_id="oll", snapshot_ref="sha256:" + "a" * 64,
                           cited_regions=["rows"]),),
    )

    projected = accuracy._PROJECTIONS["hf-result-projection@1"](url, raw)

    assert json.loads(projected)["rows"][0]["mmlu_us_foreign_policy"] == "92.0%"
    result = verify(
        claim,
        DictRegions(projected.decode()),
        [StructuredDataExtractor()],
        today=date(2026, 9, 29),
    )
    assert result.outcome == "verified"


def accuracy_collector(method: str) -> VerificationActor:
    return VerificationActor(agent="openai-codex-model-118", model_family="openai", method=method)


def test_the_coverage_report_watches_the_nightly() -> None:
    # MODEL-421: workflow-health watches every scheduled workflow from its cron.
    from scripts.slo.schedule import scheduled_workflows

    found, _ = scheduled_workflows(Path(".github/workflows"))
    assert {s.file: s.cadence_hours for s in found}["accuracy-nightly.yml"] == 24


def test_reference_disagreement_names_the_engine_evidence_responsible() -> None:
    config = accuracy.load_config(Path("accuracy.yaml")).reference

    comparison = accuracy.compare_rankings(
        domain="software_engineering",
        engine_basis="domain_capability",
        engine_rows=[
            {"model": "lab/a", "value": 90, "record_ids": ["e-a"]},
            {"model": "lab/b", "value": 80, "record_ids": ["e-b"]},
        ],
        reference_board="terminal-bench-4.0",
        reference_rows=[
            {"model": "lab/b", "value": 95},
            {"model": "lab/a", "value": 70},
        ],
        source_url="https://example.test/board",
        read_date=date(2026, 9, 25),
        config=config,
    )

    assert comparison["status"] == "fail"
    assert comparison["rank_correlation"] == -1.0
    assert comparison["responsible_evidence"] == [
        {"model": "lab/a", "value": 90, "record_ids": ["e-a"]},
        {"model": "lab/b", "value": 80, "record_ids": ["e-b"]},
    ]
    assert comparison["source_url"] == "https://example.test/board"
    assert comparison["read_date"] == "2026-09-25"


def test_reference_boards_sharing_too_few_models_are_undetermined_not_disagreeing() -> None:
    config = accuracy.load_config(Path("accuracy.yaml")).reference

    comparison = accuracy.compare_rankings(
        domain="retrieval",
        engine_basis="domain_capability",
        engine_rows=[{"model": "lab/reranker-a"}, {"model": "lab/reranker-b"}],
        reference_board="mteb-eng-v2",
        reference_rows=[{"model": "lab/embedder-a"}, {"model": "lab/reranker-b"}],
        source_url="https://example.test/board",
        read_date=date(2026, 9, 25),
        config=config,
    )

    assert comparison["status"] == "undetermined"
    assert comparison["reason"] == "too_few_common_models"
    assert comparison["common_models"] == 1


def test_a_board_missing_the_engine_leaders_is_judged_on_the_models_it_shares() -> None:
    config = accuracy.load_config(Path("accuracy.yaml")).reference
    newest = [{"model": f"lab/new-{i}"} for i in range(5)]
    shared = [{"model": f"lab/old-{i}"} for i in range(3)]

    comparison = accuracy.compare_rankings(
        domain="software_engineering",
        engine_basis="domain_capability",
        engine_rows=newest + shared,
        reference_board="epoch-swe-bench-verified",
        reference_rows=[{"model": "lab/unrated"}, *shared],
        source_url="https://example.test/board",
        read_date=date(2026, 9, 25),
        config=config,
    )

    assert comparison["status"] == "pass"
    assert comparison["engine_top_k"] == ["lab/old-0", "lab/old-1", "lab/old-2"]
    assert comparison["rank_correlation"] == 1.0


class _Estimate:
    def __init__(self, value: float, width: float):
        self.value, self.low, self.high = value, value - width / 2, value + width / 2


class _CapabilitySnapshot(FakeSnapshot):
    estimates = {"lab/sure": _Estimate(1.0, 1.0), "lab/thin": _Estimate(2.0, 3.4)}

    def candidates(self):
        return tuple(self.estimates)

    def capability_estimate(self, candidate, domain):
        return self.estimates[candidate]

    def capability_drivers(self, candidate, domain):
        return ()


def test_engine_order_leaves_out_models_the_engine_calls_too_thin_to_rank() -> None:
    rows = accuracy._engine_domain_ranking(_CapabilitySnapshot(), "software_engineering")

    assert [row["model"] for row in rows] == ["lab/sure"]


def test_a_gate_that_decided_nothing_fails_the_report() -> None:
    report = accuracy.AccuracyReport(
        generated_at="2026-09-29T06:00:00Z",
        profile="nightly",
        snapshot=None,
        layers=(accuracy.LayerResult("reference_agreement", "undetermined", True, "none"),),
    )

    assert report.status == "fail"


def test_reference_correlation_is_null_when_two_ranks_cannot_be_compared() -> None:
    assert accuracy.spearman({"lab/a": 1}, {"lab/a": 1}, minimum_common=2) is None


def test_accuracy_workflows_split_pr_and_nightly_layers() -> None:
    pr = Path(".github/workflows/accuracy.yml").read_text()
    pr_workflow = yaml.load(pr, Loader=yaml.BaseLoader)
    pr_paths = pr_workflow["on"]["pull_request"]["paths"]
    nightly = Path(".github/workflows/accuracy-nightly.yml").read_text()
    refresh = Path(".github/private-writers/leaderboard-refresh.yml").read_text()

    for path in ("decision/**", "registry/**", "models/**", "offerings/**", "verification/**"):
        assert path in pr
    assert "scripts/accuracy.py --profile pr" in pr
    assert "scripts/accuracy.py --profile nightly" in nightly
    assert accuracy.PROFILES["pr"] == (
        "deterministic_correctness", "frozen_image_engine_recall", "output_parity",
    )
    assert accuracy.PROFILES["nightly"] == (
        "freshness", "data_fidelity", "reference_agreement", "frozen_image_engine_recall",
    )
    assert "cron:" in nightly
    assert "timeout-minutes:" in nightly
    assert "--check-recall-approval" in pr
    assert "labeled" in pr
    assert "unlabeled" in pr
    assert "pulls/${{ github.event.pull_request.number }}" in pr
    assert "github.event.pull_request.labels" not in pr
    assert "git merge-base" in pr
    assert "--approved-recall-baseline" in pr
    assert 'cp tests/recall/baseline.json' not in pr
    assert "scripts/recall_run.py" in pr_paths
    assert "check_score_only" in refresh
    assert "gh pr merge" not in refresh
    assert "continue-on-error" not in pr + nightly


def test_frozen_image_change_requires_recorded_verdict_and_changed_reason() -> None:
    kwargs = dict(gating=True, update_command="unused", approved_baseline={"Q04": "pass"})
    question = (_recall_question("Q04", "fail"),)
    reason = {"Q04": "No offering in the frozen image; private Q04 passes."}
    allowed = accuracy.recall_ratchet(
        {"Q04": "fail"}, question, frozen_image_reason=reason, **kwargs
    )
    assert allowed.status == "pass"
    assert allowed.details == [
        {
            "id": "Q04",
            "change": "frozen_image_baseline_change",
            "transition": "pass -> fail",
            "frozen_image_reason": reason["Q04"],
        }
    ]
    unchanged = accuracy.recall_ratchet(
        {"Q04": "fail"},
        question,
        frozen_image_reason=reason,
        approved_frozen_image_reason=reason,
        **kwargs,
    )
    assert unchanged.status == "fail"
    unrecorded = accuracy.recall_ratchet(
        {"Q04": "partial"}, question, frozen_image_reason=reason, **kwargs
    )
    assert unrecorded.status == "fail"
    assert unrecorded.counts["regressions"] == 1


def test_frozen_image_gate_requires_reasons_for_every_below_pass_baseline() -> None:
    result = accuracy.recall_ratchet(
        {"Q07": "partial"},
        (_recall_question("Q07", "partial"),),
        gating=True,
        update_command="unused",
        frozen_image_reason={},
    )
    assert result.status == "fail"
    assert result.details == [{"id": "Q07", "change": "missing_frozen_image_reason"}]


def test_frozen_image_reason_cannot_hide_a_removed_question() -> None:
    result = accuracy.recall_ratchet(
        {},
        (),
        gating=True,
        update_command="unused",
        approved_baseline={"Q04": "pass"},
        frozen_image_reason={"Q04": "missing frozen data"},
    )
    assert result.status == "fail"


def test_baseline_update_refuses_unexplained_drop_and_preserves_reasons(
    tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    import scripts.recall_run as recall

    baseline_path = tmp_path / "tests/recall/baseline.json"
    baseline_path.parent.mkdir(parents=True)
    baseline_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "as_of": "2026-09-27",
                "snapshot": "before",
                "verdicts": {"Q04": "pass"},
            }
        )
    )
    monkeypatch.setattr(
        recall,
        "run",
        lambda **kwargs: SimpleNamespace(
            snapshot_id="after", questions=(_recall_question("Q04", "fail"),)
        ),
    )
    with pytest.raises(ValueError, match="frozen_image_reason required"):
        accuracy.update_recall_baseline(root=tmp_path, snapshot_file=None, as_of=date(2026, 10, 1))
    result = accuracy.update_recall_baseline(
        root=tmp_path,
        snapshot_file=None,
        as_of=date(2026, 10, 1),
        frozen_image_reason={"Q04": "No frozen offering; private passes."},
    )
    assert result.verdicts == {"Q04": "fail"}
    assert accuracy.load_recall_baseline(baseline_path).frozen_image_reason == {
        "Q04": "No frozen offering; private passes."
    }


def test_update_recall_baseline_refuses_a_linked_tree(tmp_path: Path, monkeypatch) -> None:
    repo = _linked_engine(tmp_path)
    baseline = repo / "tests" / "recall" / "baseline.json"
    baseline.parent.mkdir(parents=True)
    baseline.write_text("sentinel\n", encoding="utf-8")

    def ran(**kwargs):
        raise AssertionError("recall ran on a linked tree")

    monkeypatch.setattr("scripts.recall_run.run", ran)

    with pytest.raises(SystemExit) as raised:
        accuracy.main([
            "--root", str(repo),
            "--update-recall-baseline",
            "--date", "2026-10-01",
        ])

    assert raised.value.code == "models is a symlink; use --profile data-pr"
    assert baseline.read_text(encoding="utf-8") == "sentinel\n"


def test_the_sources_behind_the_october_false_alarms_are_declared_rendered() -> None:
    """MODEL-335: runs 36975426430 (10-02) and 37426044223 (10-06) failed on 403s
    from these pages. Declared rendered, a 403 is render_required, not a failure."""
    from decision.sources import FetchMode
    from decision.verify import load_sources

    sources = load_sources(Path("registry/sources.yaml"))

    assert {
        source_id: sources[source_id].fetch
        for source_id in (
            "model-205-perplexity-pro",
            "model-173-openai-pro",
            "model-173-xai-consumer-pricing",
        )
    } == dict.fromkeys(
        ("model-205-perplexity-pro", "model-173-openai-pro", "model-173-xai-consumer-pricing"),
        FetchMode.RENDERED,
    )


# Sentinels for the nightly public form. None of these may survive into a public sink.
_PRIVATE_MODEL = "lab/private-model-sentinel"
_PRIVATE_FACT = "fact:lab/private-model-sentinel#offering.price"
_PRIVATE_EVIDENCE = "evidence:lab/private-model-sentinel#mmlu#1"
_PRIVATE_SOURCE = "private-source-sentinel"
_PRIVATE_URL = "https://private-sentinel.example/secret"
_PRIVATE_RESOLVED = "https://cdn.private-sentinel.example/a"
_PRIVATE_HASH = "sha256:" + ("ab" * 32)
_PRIVATE_COMMIT = "c0ffee01" * 5
_PRIVATE_VALUE = "private-filed-value"
_PRIVATE_FIELDS = (
    _PRIVATE_MODEL, _PRIVATE_FACT, _PRIVATE_EVIDENCE, _PRIVATE_SOURCE, _PRIVATE_URL,
    _PRIVATE_RESOLVED, _PRIVATE_HASH, _PRIVATE_COMMIT, _PRIVATE_VALUE,
)


def _private_nightly_report() -> accuracy.AccuracyReport:
    """One of each private field, inside details and inside the layer summary."""
    leaked_summary = " ".join(_PRIVATE_FIELDS)
    sample = {
        "sample": [
            {
                "target": _PRIVATE_FACT,
                "model": _PRIVATE_MODEL,
                "outcome": "mismatch",
                "reason": "value_disagreed",
                "diff": [{"field": "value", "expected": _PRIVATE_VALUE, "found": "9"}],
                "source_urls": [_PRIVATE_URL],
                "sources": [{
                    "source_id": _PRIVATE_SOURCE,
                    "url": _PRIVATE_URL,
                    "declared_fetch": "http",
                    "resolved_urls": [_PRIVATE_RESOLVED],
                    "transport": "http",
                    "http_status": 403,
                    "error_category": "http_error",
                    "copy_ref": _PRIVATE_HASH,
                    "cited_copy_ref": _PRIVATE_HASH,
                }],
            },
            {
                "target": _PRIVATE_EVIDENCE,
                "model": _PRIVATE_MODEL,
                "outcome": "unreachable",
                "record_id": _PRIVATE_EVIDENCE,
                "source_urls": [_PRIVATE_URL],
                "sources": [],
            },
        ],
        "commit": _PRIVATE_COMMIT,
    }
    return accuracy.AccuracyReport(
        generated_at="2026-11-12T06:23:00Z",
        profile="nightly",
        snapshot=_PRIVATE_COMMIT,
        layers=(
            accuracy.LayerResult(
                "data_fidelity", "fail", True, leaked_summary,
                {"verified": 12, "mismatch": 1, "unreachable": 1, "undetermined": 2,
                 "public_image_lag": 0},
                sample,
            ),
            accuracy.LayerResult(
                "reference_agreement", "fail", True, leaked_summary,
                {"pass": 0, "fail": 1, "undetermined": 1},
                [{
                    "model": _PRIVATE_MODEL,
                    "source_url": _PRIVATE_URL,
                    "responsible_evidence": [{"record_ids": [_PRIVATE_EVIDENCE]}],
                }],
            ),
            accuracy.LayerResult(
                "freshness", "pass", True, leaked_summary,
                {"lineup_models": 4, "live_readings": 1, "failures": 0},
                [{"model": _PRIVATE_MODEL}],
            ),
        ),
    )


_PUBLIC_NIGHTLY = """\
**Overall: FAIL**

| Layer | Status | Gate | Summary |
| --- | --- | --- | --- |
| data_fidelity | FAIL | yes | failures 2; mismatches 1; unreachable 1; undetermined 2; over the undetermined limit: no. |
| reference_agreement | FAIL | yes | failures 1; mismatches 0; unreachable 0; undetermined 1; over the undetermined limit: no. |
| freshness | PASS | yes | failures 0; mismatches 0; unreachable 0; undetermined 0; over the undetermined limit: no. |
"""


def _assert_public_text(text: str) -> None:
    import re

    assert text == _PUBLIC_NIGHTLY
    for secret in _PRIVATE_FIELDS:
        assert secret not in text
    assert not re.search(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])", text)
    assert not re.search(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])", text)
    assert "sha256:" not in text
    assert "http" not in text.lower()
    assert "fact:" not in text
    assert "evidence:" not in text


def test_an_undetermined_share_failure_names_the_limit() -> None:
    report = accuracy.AccuracyReport(
        generated_at="2026-11-12T06:23:00Z",
        profile="nightly",
        snapshot=None,
        layers=(accuracy.LayerResult(
            "data_fidelity", "fail", True, "private summary share-sentinel",
            {"verified": 4, "mismatch": 0, "unreachable": 0, "undetermined": 20},
            {
                "undetermined_share": 0.8,
                "max_undetermined_share": 0.6,
                "sample": [{"target": "fact:share-sentinel"}],
            },
        ),),
    )

    for text in (
        accuracy.public_nightly_report(report),
        accuracy.public_nightly_report(report.to_dict()),
    ):
        assert "| data_fidelity | FAIL | yes |" in text
        assert "failures 0;" in text
        assert "undetermined 20;" in text
        assert "over the undetermined limit: yes" in text
        assert "0.8" not in text
        assert "0.6" not in text
        assert "fact:share-sentinel" not in text
        assert "share-sentinel" not in text


def test_a_fidelity_fail_with_no_failures_names_its_cause_in_counts() -> None:
    """MODEL-553: shell pages, refused hops and a short sample fail the layer with
    zero failures; the public line says which, in counts only."""
    report = accuracy.AccuracyReport(
        generated_at="2026-11-25T06:23:00Z",
        profile="nightly",
        snapshot=None,
        layers=(accuracy.LayerResult(
            "data_fidelity", "fail", True, "private summary cause-sentinel",
            {"verified": 9, "mismatch": 0, "unreachable": 0, "undetermined": 8},
            {
                "undetermined_share": 0.4,
                "max_undetermined_share": 0.6,
                "shell_page": 4,
                "redirect_unclassified": 2,
                "actual_sample_size": 9,
                "requested_sample_size": 12,
                "sample": [{"target": "fact:cause-sentinel",
                            "sources": [{"url": "https://cause.example/x"}]}],
            },
        ),),
    )

    for text in (
        accuracy.public_nightly_report(report),
        accuracy.public_nightly_report(report.to_dict()),
    ):
        assert (
            "| data_fidelity | FAIL | yes | failures 0; mismatches 0; unreachable 0; "
            "undetermined 8; over the undetermined limit: no; shell pages 4; "
            "refused at the terms register 2; assessed 9 of 12. |"
        ) in text
        assert "cause-sentinel" not in text
        assert "http" not in text


def test_the_public_limit_word_follows_the_gate_not_the_rounded_share(
    tmp_path: Path, monkeypatch,
) -> None:
    """MODEL-553: a raw share of 0.60004 fails a 0.6 limit; the stored share rounds to
    0.6, so the public line must take the gate's own comparison."""
    public, private, _ = _public_and_private_fidelity(tmp_path, monkeypatch)
    raw = 0.60004
    monkeypatch.setattr(accuracy, "fidelity_verdict",
                        lambda counts, **kwargs: ("fail", "boundary", raw))
    layer = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private)

    assert layer.status == "fail"
    assert layer.details["undetermined_share"] == 0.6
    assert layer.details["max_undetermined_share"] == 0.6
    assert layer.details["over_undetermined_limit"] is True
    report = accuracy.AccuracyReport(
        generated_at="2026-11-25T06:23:00Z", profile="nightly", snapshot=None,
        layers=(layer,),
    )
    for text in (accuracy.public_nightly_report(report),
                 accuracy.public_nightly_report(report.to_dict())):
        assert "over the undetermined limit: yes" in text


@pytest.mark.parametrize("over,word", [(True, "yes"), (False, "no")])
def test_the_gate_comparison_wins_at_the_limit(over: bool, word: str) -> None:
    from scripts.accuracy_public import _public_summary

    text = _public_summary(
        "data_fidelity", "fail" if over else "pass", {"undetermined": 6},
        {"undetermined_share": 0.6, "max_undetermined_share": 0.6,
         "over_undetermined_limit": over},
    )

    assert f"over the undetermined limit: {word}." in text


def test_m608_the_public_line_counts_an_unreadable_register() -> None:
    from scripts.accuracy_public import _public_summary

    text = _public_summary(
        "data_fidelity", "fail",
        {"verified": 12, "mismatch": 0, "unreachable": 0, "undetermined": 1},
        {"redirect_unclassified": 0, "terms_register_unreadable": 3,
         "actual_sample_size": 12, "requested_sample_size": 12},
    )

    assert text == (
        "failures 0; mismatches 0; unreachable 0; undetermined 1; "
        "over the undetermined limit: no; terms register unreadable 3."
    )


def test_a_fidelity_line_without_those_causes_is_unchanged() -> None:
    from scripts.accuracy_public import _public_summary

    text = _public_summary(
        "data_fidelity", "pass",
        {"verified": 12, "mismatch": 0, "unreachable": 0, "undetermined": 3},
        {"shell_page": 0, "redirect_unclassified": 0,
         "actual_sample_size": 12, "requested_sample_size": 12},
    )

    assert text == (
        "failures 0; mismatches 0; unreachable 0; undetermined 3; "
        "over the undetermined limit: no."
    )


def test_recall_fail_verdicts_are_not_called_failures() -> None:
    passing = accuracy.AccuracyReport(
        generated_at="2026-11-12T06:23:00Z",
        profile="nightly",
        snapshot=None,
        layers=(accuracy.LayerResult(
            "frozen_image_engine_recall", "pass", False, "All match the baseline",
            {
                "pass": 19, "partial": 0, "fail": 1,
                "baseline_regressions": 0, "regressions": 0, "improvements": 0,
            },
            [{"id": "Q01", "private": "recall-sentinel"}],
        ),),
    )
    differing = accuracy.AccuracyReport(
        generated_at="2026-11-12T06:23:00Z",
        profile="nightly",
        snapshot=None,
        layers=(accuracy.LayerResult(
            "frozen_image_engine_recall", "report", False, "Two regressions",
            {
                "pass": 16, "partial": 1, "fail": 3,
                "baseline_regressions": 0, "regressions": 2, "improvements": 1,
            },
            [{"id": "Q02"}],
        ),),
    )

    passing_text = accuracy.public_nightly_report(passing)
    differing_text = accuracy.public_nightly_report(differing.to_dict())

    assert "| frozen_image_engine_recall | PASS | no |" in passing_text
    assert "failures 1" not in passing_text
    assert "verdicts that differ from the baseline: 0" in passing_text
    assert "Q01" not in passing_text
    assert "recall-sentinel" not in passing_text
    assert "verdicts that differ from the baseline: 3" in differing_text
    assert "failures 3" not in differing_text
    assert "Q02" not in differing_text


def test_a_hex_layer_name_is_printed_as_layer() -> None:
    digest_40 = "ab" * 20
    digest_64 = "cd" * 32
    report = {
        "status": "pass",
        "layers": [
            {"name": digest_40, "status": "pass", "gating": False, "counts": {}},
            {"name": digest_64, "status": "pass", "gating": False, "counts": {}},
            {"name": "data_fidelity", "status": "pass", "gating": True, "counts": {}},
        ],
    }

    text = accuracy.public_nightly_report(report)

    assert digest_40 not in text
    assert digest_64 not in text
    assert "| data_fidelity |" in text
    assert text.count("| layer |") == 2


def test_public_layer_names_are_the_names_the_code_defines() -> None:
    from scripts import accuracy_public

    defined = {name for names in accuracy.PROFILES.values() for name in names}
    defined.update({"output_parity_web", "recall_approval", "staged_failure"})

    assert accuracy_public.PUBLIC_LAYER_NAMES == defined


def test_public_nightly_report_keeps_counts_and_drops_private_fields() -> None:
    report = _private_nightly_report()

    _assert_public_text(accuracy.public_nightly_report(report))
    _assert_public_text(accuracy.public_nightly_report(report.to_dict()))


def test_a_failing_private_nightly_exits_non_zero_with_a_failing_public_form(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    report = _private_nightly_report()
    monkeypatch.setattr(accuracy, "run_profile", lambda **kwargs: report)

    code = accuracy.main([
        "--profile", "nightly",
        "--private-data-root", str(tmp_path / "private"),
        "--output-dir", str(tmp_path / "out"),
        "--date", "2026-11-12",
    ])
    captured = capsys.readouterr()

    assert code == 1
    location = (
        "The full report is on the machine that ran it, in the output directory out.\n"
    )
    assert captured.out == _PUBLIC_NIGHTLY + location
    _assert_public_text(_PUBLIC_NIGHTLY)
    for secret in _PRIVATE_FIELDS:
        assert secret not in captured.out
    assert _PRIVATE_FACT in (tmp_path / "out" / "accuracy.json").read_text()


def test_private_stdout_names_only_the_output_directory(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    report = _private_nightly_report()
    monkeypatch.setattr(accuracy, "run_profile", lambda **kwargs: report)
    output = tmp_path / "private-path-sentinel" / "accuracy-report"

    code = accuracy.main([
        "--profile", "nightly",
        "--private-data-root", str(tmp_path / "private"),
        "--output-dir", str(output),
        "--date", "2026-11-12",
    ])
    text = capsys.readouterr().out

    assert code == 1
    assert "private-path-sentinel" not in text
    assert str(output.parent) not in text
    assert text.endswith(
        "The full report is on the machine that ran it, in the output directory "
        "accuracy-report.\n"
    )
    _assert_public_text(text[: text.index("The full report is")])


_TRACEBACK_SENTINEL = "private-traceback-sentinel-483"
_FIXED_RUN_FAILURE = (
    "accuracy: the run failed before a report was written; details are not published"
)


def _private_main_argv(tmp_path: Path, *, private: bool) -> list[str]:
    argv = [
        "--profile", "nightly",
        "--output-dir", str(tmp_path / "out"),
        "--date", "2026-11-12",
    ]
    if private:
        argv[2:2] = ["--private-data-root", str(tmp_path / "private")]
    return argv


def test_a_private_layer_exception_prints_a_fixed_line(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    def boom(**kwargs):
        raise RuntimeError(_TRACEBACK_SENTINEL)

    monkeypatch.setattr(accuracy, "run_profile", boom)

    code = accuracy.main(_private_main_argv(tmp_path, private=True))
    captured = capsys.readouterr()

    assert code == 1
    assert captured.out == ""
    assert captured.err == f"{_FIXED_RUN_FAILURE} (RuntimeError)\n"
    assert _TRACEBACK_SENTINEL not in captured.out
    assert _TRACEBACK_SENTINEL not in captured.err
    assert "Traceback" not in captured.err


def test_a_private_public_form_exception_prints_a_fixed_line(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    report = _private_nightly_report()
    monkeypatch.setattr(accuracy, "run_profile", lambda **kwargs: report)

    def boom(report):
        raise ValueError(_TRACEBACK_SENTINEL)

    monkeypatch.setattr(accuracy, "public_nightly_report", boom)

    code = accuracy.main(_private_main_argv(tmp_path, private=True))
    captured = capsys.readouterr()

    assert code == 1
    assert captured.out == ""
    assert captured.err == f"{_FIXED_RUN_FAILURE} (ValueError)\n"
    assert _TRACEBACK_SENTINEL not in captured.err
    assert "Traceback" not in captured.err


def test_without_the_private_flag_a_layer_exception_still_prints_a_traceback(
    tmp_path: Path,
) -> None:
    import subprocess

    driver = tmp_path / "driver.py"
    driver.write_text(
        "import scripts.accuracy as accuracy\n"
        "def boom(**kwargs):\n"
        f"    raise RuntimeError({_TRACEBACK_SENTINEL!r})\n"
        "accuracy.run_profile = boom\n"
        f"accuracy.main({_private_main_argv(tmp_path, private=False)!r})\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(driver)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "Traceback (most recent call last):" in result.stderr
    assert _TRACEBACK_SENTINEL in result.stderr


@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
def test_a_private_run_lets_interrupt_and_system_exit_through(
    tmp_path: Path, monkeypatch, exc_type,
) -> None:
    def boom(**kwargs):
        raise exc_type(7)

    monkeypatch.setattr(accuracy, "run_profile", boom)

    with pytest.raises(exc_type) as caught:
        accuracy.main(_private_main_argv(tmp_path, private=True))
    if exc_type is SystemExit:
        assert caught.value.code == 7
    else:
        assert caught.value.args == (7,)


def _approved_ids() -> list[str]:
    return [f"Q{number:02d}" for number in range(1, 21)]


def _approved_verdicts(**overrides: str) -> dict[str, str]:
    verdicts = {question_id: "pass" for question_id in _approved_ids()}
    verdicts.update(overrides)
    return verdicts


def _approved_fixture(
    tmp_path: Path,
    report: dict[str, str],
    baseline: dict[str, str],
    approved: dict[str, str],
    *,
    extra_report: bool = False,
    drop_question: str | None = None,
) -> tuple[Path, Path, Path, Path]:
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    rows = [
        {"id": question_id, "verdict": verdict}
        for question_id, verdict in report.items()
        if question_id != drop_question
    ]
    (report_dir / "recall.json").write_text(
        json.dumps({"questions": rows}), encoding="utf-8",
    )
    if extra_report:
        (report_dir / "second.json").write_text("{}", encoding="utf-8")
    baseline_path = tmp_path / "baseline.json"
    approved_path = tmp_path / "approved.json"
    baseline_path.write_text(
        json.dumps({"schema_version": 1, "verdicts": baseline}), encoding="utf-8",
    )
    approved_path.write_text(
        json.dumps({"schema_version": 1, "verdicts": approved}), encoding="utf-8",
    )
    return report_dir, baseline_path, approved_path, tmp_path / "summary.txt"


def _compare_approved(paths: tuple[Path, Path, Path, Path]) -> int:
    report_dir, baseline, approved, summary = paths
    return accuracy.main([
        "--compare-approved-answers",
        "--report-dir", str(report_dir),
        "--baseline", str(baseline),
        "--approved-baseline", str(approved),
        "--summary", str(summary),
    ])


def test_compare_approved_answers_reports_no_change(tmp_path: Path, capsys) -> None:
    verdicts = _approved_verdicts()
    paths = _approved_fixture(tmp_path, verdicts, verdicts, verdicts)

    code = _compare_approved(paths)

    assert code == 0
    text = capsys.readouterr().out
    assert text.splitlines() == [
        "pass: 20; question ids: " + ", ".join(_approved_ids()),
        "partial: 0; question ids: none",
        "fail: 0; question ids: none",
        "Regression question ids: none",
    ]
    assert paths[3].read_text(encoding="utf-8") == text


def test_compare_approved_answers_allows_an_improvement(tmp_path: Path, capsys) -> None:
    report = _approved_verdicts()
    lower = _approved_verdicts(Q01="partial")
    paths = _approved_fixture(tmp_path, report, lower, lower)

    code = _compare_approved(paths)

    assert code == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Regression question ids: none"


def test_compare_approved_answers_regresses_when_pass_turns_partial(
    tmp_path: Path, capsys,
) -> None:
    report = _approved_verdicts(Q01="partial")
    approved = _approved_verdicts()
    paths = _approved_fixture(tmp_path, report, approved, approved)

    code = _compare_approved(paths)

    assert code == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "partial: 1; question ids: Q01"
    assert lines[-1] == "Regression question ids: Q01"
    assert paths[3].read_text(encoding="utf-8").splitlines()[-1] == lines[-1]


def test_compare_approved_answers_regresses_when_partial_turns_fail(
    tmp_path: Path, capsys,
) -> None:
    report = _approved_verdicts(Q05="fail")
    minimum = _approved_verdicts(Q05="partial")
    paths = _approved_fixture(tmp_path, report, minimum, minimum)

    code = _compare_approved(paths)

    assert code == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[2] == "fail: 1; question ids: Q05"
    assert lines[-1] == "Regression question ids: Q05"


def test_compare_approved_answers_regresses_when_the_proposed_baseline_drops(
    tmp_path: Path, capsys,
) -> None:
    passing = _approved_verdicts()
    proposed = _approved_verdicts(Q03="partial")
    paths = _approved_fixture(tmp_path, passing, proposed, passing)

    code = _compare_approved(paths)

    assert code == 1
    assert capsys.readouterr().out.splitlines()[-1] == "Regression question ids: Q03"


def test_compare_approved_answers_rejects_a_missing_question(
    tmp_path: Path, capsys,
) -> None:
    verdicts = _approved_verdicts()
    paths = _approved_fixture(tmp_path, verdicts, verdicts, verdicts, drop_question="Q12")

    code = _compare_approved(paths)

    assert code == 1
    assert capsys.readouterr().out == "::error::Private recall inputs could not be validated.\n"
    assert not paths[3].exists()


def test_compare_approved_answers_exits_nonzero_without_a_step_output(
    tmp_path: Path, capsys,
) -> None:
    report = _approved_verdicts(Q01="partial")
    approved = _approved_verdicts()
    paths = _approved_fixture(tmp_path, report, approved, approved)

    code = _compare_approved(paths)

    assert code == 1
    assert capsys.readouterr().out.splitlines()[-1] == "Regression question ids: Q01"
    assert not (tmp_path / "step-output").exists()


def test_compare_approved_answers_records_a_regression_and_exits_zero(
    tmp_path: Path, capsys,
) -> None:
    report = _approved_verdicts(Q01="partial", Q05="fail")
    minimum = _approved_verdicts(Q05="partial")
    report_dir, baseline, approved, summary = _approved_fixture(
        tmp_path, report, minimum, minimum,
    )
    step_output = tmp_path / "step-output"

    code = accuracy.main([
        "--compare-approved-answers",
        "--report-dir", str(report_dir),
        "--baseline", str(baseline),
        "--approved-baseline", str(approved),
        "--summary", str(summary),
        "--step-output", str(step_output),
    ])

    assert code == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Regression question ids: Q01, Q05"
    assert step_output.read_text(encoding="utf-8") == (
        "regressed=true\nregression_ids=Q01, Q05\n"
    )


def test_compare_approved_answers_rejects_two_report_files(tmp_path: Path, capsys) -> None:
    verdicts = _approved_verdicts()
    paths = _approved_fixture(tmp_path, verdicts, verdicts, verdicts, extra_report=True)

    code = _compare_approved(paths)

    assert len(list(paths[0].glob("*.json"))) == 2
    assert code != 0
    assert capsys.readouterr().out == (
        "::error::Private recall inputs could not be validated: expected one report.\n"
    )
    assert not paths[3].exists()


def test_m509_a_refused_hop_is_its_own_diagnostic_and_is_undetermined(tmp_path: Path) -> None:
    """MODEL-608: a draw whose every failed source was refused at the terms register is
    undetermined (redirect_unclassified), never unreachable: no request, no reading."""
    result, unread, queue, log = _run_fidelity_fetch(
        tmp_path, {"plain": _text_source("plain", "http")},
        [_sourced("lab/refused#context", "plain")],
        {"https://example.test/plain": FetchResult(
            "unreachable", error="redirect_unclassified:unknown.example")},
    )
    row = result.details[0]
    assert row["sources"][0]["error_category"] == "redirect_unclassified"
    assert row["sources"][0]["copy_ref"] is None
    assert unread == {("fact", "lab/refused#context"): "redirect_unclassified"}
    assert (row["outcome"], row["reason"]) == ("undetermined", "redirect_unclassified")
    assert result.status == "pass"
    assert result.counts["unreachable"] == 0
    assert queue.recrawl_requests() == []
    assert log.latest() == {}


@pytest.mark.parametrize("fetch", ["http", "rendered"])
def test_m608_a_refusal_is_named_before_render_required(tmp_path: Path, fetch: str) -> None:
    """Every failed source refused: the reason is the refusal, even on rendered sources."""
    sources = {sid: _text_source(sid, fetch) for sid in ("one", "two")}
    claim = _sourced("lab/both#context", "one")
    claim = replace(claim, sources=(*claim.sources, *_sourced(
        "lab/both#context", "two").sources))
    refused = FetchResult("unreachable", error="redirect_unclassified:unknown.example")
    result, unread, _queue, _log = _run_fidelity_fetch(
        tmp_path, sources, [claim],
        {"https://example.test/one": refused, "https://example.test/two": refused},
    )
    assert unread == {("fact", "lab/both#context"): "redirect_unclassified"}
    assert (result.details[0]["outcome"], result.details[0]["reason"]) == (
        "undetermined", "redirect_unclassified")


def test_m608_a_refused_source_beside_a_failed_one_still_fails_the_draw(
    tmp_path: Path,
) -> None:
    """A refusal excuses only itself: any other failed source keeps the draw unreachable."""
    sources = {sid: _text_source(sid, "http") for sid in ("refused", "broken")}
    claim = _sourced("lab/mixed#context", "refused")
    claim = replace(claim, sources=(*claim.sources, *_sourced(
        "lab/mixed#context", "broken").sources))
    result, unread, _queue, _log = _run_fidelity_fetch(
        tmp_path, sources, [claim],
        {"https://example.test/refused": FetchResult(
            "unreachable", error="redirect_unclassified:unknown.example"),
         "https://example.test/broken": _FORBIDDEN},
    )
    assert unread[("fact", "lab/mixed#context")] != "redirect_unclassified"
    assert result.details[0]["outcome"] == "unreachable"
    assert result.status == "fail"


def test_m608_a_refused_hop_is_counted_not_failed(tmp_path: Path, monkeypatch) -> None:
    """MODEL-608: a hop to a host with no class is refused before the request. The layer
    counts and reports it and replaces the draw, but the refusal alone does not fail it."""
    public, private, _lag = _public_and_private_fidelity(tmp_path, monkeypatch)
    from decision import sources as source_module

    registry = public / "registry" / "sources.yaml"
    data = yaml.safe_load(registry.read_text())
    data["sources"].append(_text_source("refused", "http").model_dump(mode="json"))
    registry.write_text(yaml.safe_dump(data))
    _file_verified(public, _sourced("lab/refused#context", "refused"), date(2026, 10, 6))
    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/refused": FetchResult(
            "unreachable", error="redirect_unclassified:unknown.example"),
        "https://example.test/lag": FetchResult(
            "ok", 200, body=b"Model: Model\ncontext: 20\n", content_type="text/plain"),
        "https://example.test/plain": FetchResult(
            "ok", 200, body=_PAGE, content_type="text/plain"),
    }))
    layer = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private)
    assert layer.status == "pass", layer.summary
    assert layer.details["redirect_unclassified"] == 1
    assert layer.details["terms_register_unreadable"] == 0
    assert layer.details["undetermined_reasons"]["redirect_unclassified"] == 1
    assert layer.details["actual_sample_size"] == 12
    assert layer.counts["unreachable"] == 0
    assert "1 source(s) were refused at the terms register" in layer.summary
    row = next(row for row in layer.details["sample"]
               if row["target"] == "fact:lab/refused#context")
    assert (row["outcome"], row["reason"]) == ("undetermined", "redirect_unclassified")


def test_m608_an_unreadable_terms_register_still_fails_the_layer(
    tmp_path: Path, monkeypatch,
) -> None:
    public, private, _lag = _public_and_private_fidelity(tmp_path / "layer", monkeypatch)
    from decision import sources as source_module

    monkeypatch.setattr(source_module, "Fetcher", lambda: _FetchResults({
        "https://example.test/lag": FetchResult(
            "unreachable", error="terms_register_unreadable"),
        "https://example.test/plain": FetchResult(
            "ok", 200, body=_PAGE, content_type="text/plain"),
    }))
    layer = accuracy.data_fidelity(
        public, as_of=date(2026, 10, 13), config=accuracy.load_config().data_fidelity,
        seed="model335", private_data_root=private)
    assert layer.status == "fail"
    assert layer.details["terms_register_unreadable"] == 1
    assert layer.details["redirect_unclassified"] == 0
    assert "the terms register could not be read" in layer.summary
