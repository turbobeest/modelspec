"""MODEL-215: the coverage targets, the daily report and its alerts."""

from __future__ import annotations

import itertools
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from api.ranking.engine import MIN_BENCHMARK_COUNT
from decision.snapshot import EvidenceValue, SnapshotInputs, audit_build, default_registry
from scripts.slo import alerts, render
from scripts.slo.__main__ import STAGED
from scripts.slo.report import (
    Check,
    Finding,
    Inputs,
    Lineup,
    Report,
    Result,
    Target,
    WatchedWorkflow,
    WorkflowRepo,
    check_determinations_freshness,
    check_fact_age,
    check_facts_verified,
    check_lab_feeds,
    check_live_reading_age,
    check_new_model_cards,
    check_plans,
    check_refresh_prs,
    check_unclassified_evidence,
    check_workflows,
    discover_workflows,
    fetch_determinations_health,
    fetch_runs,
    load_config,
    measure,
    report_from_json,
    settle,
)
from scripts.slo.schedule import CronError, cadence_hours, scheduled_workflows

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "method" / "coverage-slo.md"
AS_OF = date(2026, 9, 29)
NOW = datetime(2026, 9, 29, 9, 37, tzinfo=UTC)
CONFIG = load_config()


# ── the written targets and the machine targets agree ──────────────────────


def _doc_table() -> dict[str, tuple[str, str]]:
    rows = {}
    for line in DOC.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\| `([a-z-]+)` \| [^|]+ \| ([^|]+) \| ([^|]+) \|$", line)
        if m:
            rows[m[1]] = (m[2].strip(), m[3].strip())
    return rows


def test_every_target_is_written_down_with_its_threshold_and_state() -> None:
    table = _doc_table()
    assert list(table) == [t.id for t in CONFIG.targets]
    for t in CONFIG.targets:
        threshold, in_force = table[t.id]
        assert in_force.startswith("yes" if t.in_force else "no"), t.id
        for key in ("max_age_days", "min_benchmarks", "max_open_days"):
            if key in t.params:
                assert str(t.params[key]) in threshold, (t.id, key)


def test_the_thin_evidence_floor_is_the_ranking_floor() -> None:
    assert CONFIG.target("thin-evidence").params["min_benchmarks"] == MIN_BENCHMARK_COUNT


def test_every_unscheduled_workflow_exists() -> None:
    for w in CONFIG.unscheduled:
        assert w.repo == "turbobeest/modelspec"
        assert (ROOT / ".github" / "workflows" / w.file).is_file(), w.file


# ── a status is never a false green ────────────────────────────────────────


TARGET = Target("t", "A target", True, {})


def test_a_check_that_measured_nothing_is_not_met() -> None:
    r = settle(TARGET, Check(measured=0))
    assert r.status == "error"
    assert r.errors == ("nothing was measured, so the target cannot be called met",)


def test_an_unreadable_input_is_an_error_even_with_no_findings() -> None:
    assert settle(TARGET, Check(measured=5, errors=("models.dev: 503",))).status == "error"


def test_a_target_not_in_force_is_never_met_or_breached() -> None:
    r = settle(Target("s", "Speed", False, {}), Check(measured=3, findings=(Finding("x", "y"),)))
    assert (r.status, len(r.findings)) == ("not_in_force", 1)


def _report(*statuses: str) -> Report:
    return Report(AS_OF, NOW, None, None, tuple(
        Result(f"t{i}", "T", s, 1, ()) for i, s in enumerate(statuses)))  # type: ignore[arg-type]


@pytest.mark.parametrize(("statuses", "expected"), [
    (("met", "not_in_force"), "met"),
    (("met", "error"), "breach"),
    (("met", "breach"), "breach"),
])
def test_the_report_is_met_only_when_every_in_force_target_is(statuses, expected) -> None:
    assert _report(*statuses).status == expected


# ── workflow health (MODEL-215, MODEL-421) ────────────────────────────────


@pytest.mark.parametrize(("crons", "hours"), [
    (["17 6 * * 1"], 168),
    (["41 */6 * * *"], 6),
    (["23 * * * *"], 1),
    (["0 6 * * *"], 24),
    (["17 6 * * 1", "47 6 * * *"], 24),
    (["0 9 * * MON-FRI"], 72),
    (["0 0 1 * *"], 744),
    (["0 0 13 * 5"], 168),
])
def test_a_cadence_is_the_longest_gap_between_cron_firings(crons, hours) -> None:
    assert cadence_hours(crons) == hours


@pytest.mark.parametrize("line", ["0 6 * *", "61 * * * *", "*/0 * * * *", "0 6 * * funday"])
def test_an_unreadable_cron_line_is_refused(line) -> None:
    with pytest.raises(CronError):
        cadence_hours([line])


def _workflows(base: Path, files: dict[str, str]) -> Path:
    d = base / ".github" / "workflows"
    d.mkdir(parents=True)
    for name, text in files.items():
        (d / name).write_text(text, encoding="utf-8")
    return base


WEEKLY = "on:\n  schedule:\n    - cron: '17 6 * * 1'\n  workflow_dispatch:\njobs: {}\n"
EVERY_6H = "on:\n  schedule:\n    - cron: '41 */6 * * *'\njobs: {}\n"
DAILY_CRON = "on:\n  schedule:\n    - cron: 0 6 * * *\njobs: {}\n"
PUSH_ONLY = "on:\n  push:\n    branches: [main]\njobs: {}\n"
PUBLIC, PRIVATE = "turbobeest/modelspec", "turbobeest/modelspec-data"


def test_the_watched_list_and_cadences_come_from_the_cron_triggers(tmp_path: Path) -> None:
    public = _workflows(tmp_path / "public", {
        "release-watch.yml": EVERY_6H, "accuracy-nightly.yml": DAILY_CRON,
        "deploy-sites.yml": PUSH_ONLY})
    private = _workflows(tmp_path / "private", {
        "private-audit.yml": WEEKLY, "private-reread.yml": WEEKLY,
        "private-daily.yml": DAILY_CRON, "private-dispatched.yml": PUSH_ONLY})
    watched, errors = discover_workflows(tmp_path, CONFIG, {PUBLIC: public, PRIVATE: private})
    assert errors == ()
    assert [(w.key, w.cadence_hours, w.max_age_hours) for w in watched] == [
        ("modelspec/accuracy-nightly.yml", 24, 36),
        ("modelspec/release-watch.yml", 6, 9),
        ("modelspec-data/private-audit.yml", 168, 252),
        ("modelspec-data/private-daily.yml", 24, 36),
        ("modelspec-data/private-reread.yml", 168, 252),
        # Push-triggered, so no cadence: only a red run counts.
        ("modelspec/deploy-sites.yml", None, None),
    ]


def test_the_run_measuring_the_others_leaves_itself_out(tmp_path: Path) -> None:
    public = _workflows(tmp_path / "public", {"coverage-slo.yml": DAILY_CRON,
                                              "release-watch.yml": EVERY_6H})
    watched, _ = discover_workflows(tmp_path, CONFIG, {PUBLIC: public},
                                    skip="modelspec/coverage-slo.yml")
    assert "modelspec/coverage-slo.yml" not in {w.key for w in watched}
    assert "modelspec/release-watch.yml" in {w.key for w in watched}


def test_the_private_workflow_files_are_read_through_the_api() -> None:
    from scripts.slo.report import fetch_workflow_files

    calls: list = []

    def gh(args, stdin=None):
        calls.append(args)
        if args[-1].endswith("workflows?ref=main"):
            return json.dumps([{"name": "a.yml", "path": ".github/workflows/a.yml",
                                "type": "file"},
                               {"name": "notes.md", "path": ".github/workflows/notes.md",
                                "type": "file"}])
        return WEEKLY

    assert fetch_workflow_files(PRIVATE, gh) == {"a.yml": WEEKLY}
    assert calls == [
        ["api", f"repos/{PRIVATE}/contents/.github/workflows?ref=main"],
        ["api", "-H", "Accept: application/vnd.github.raw",
         f"repos/{PRIVATE}/contents/.github/workflows/a.yml?ref=main"]]


def test_unreadable_private_workflow_files_are_an_error_not_an_empty_list(
        tmp_path: Path) -> None:
    public = _workflows(tmp_path / "public", {"release-watch.yml": EVERY_6H})
    watched, errors = discover_workflows(tmp_path, CONFIG, {PUBLIC: public},
                                         clients={PRIVATE: "MODELSPEC_DATA_TOKEN is not set"})
    assert all(w.repo == PUBLIC for w in watched)
    assert [repo for repo, _ in errors] == [PRIVATE]
    check = check_workflows({w.key: [] for w in watched}, watched, NOW, errors,
                            CONFIG.private_repos)
    assert "modelspec-data: could not list its scheduled workflows" in check.errors
    assert settle(CONFIG.target("workflow-health"), check).status == "error"


def test_every_scheduled_workflow_here_is_watched_with_its_cron_cadence() -> None:
    found, errors = scheduled_workflows(ROOT / ".github" / "workflows")
    assert errors == []
    cadences = {s.file: s.cadence_hours for s in found}
    assert cadences["release-watch.yml"] == 6
    assert cadences["coverage-slo.yml"] == 24
    assert "deploy-sites.yml" not in cadences


FIXTURE_RUNS = json.loads(
    (ROOT / "tests" / "fixtures" / "workflow_health" / "runs.json").read_text(encoding="utf-8"))
FIXTURE_WATCHED = (
    WatchedWorkflow(PRIVATE, "private-audit.yml", 168, 252),
    WatchedWorkflow(PRIVATE, "private-reread.yml", 168, 252),
    WatchedWorkflow(PUBLIC, "release-watch.yml", 6, 9),
    WatchedWorkflow(PUBLIC, "accuracy-nightly.yml", 24, 36),
    WatchedWorkflow(PRIVATE, "private-daily.yml", 24, 36),
)


def _fixture_gh(calls: list):
    def gh(args, stdin=None):
        calls.append(args)
        path = args[1].split("?", 1)[0]
        if path not in FIXTURE_RUNS:
            raise ValueError(f"no fixture for {path}")
        return json.dumps(FIXTURE_RUNS[path])
    return gh


def _fixture_check(private: frozenset[str] = frozenset()) -> tuple[Check, list]:
    calls: list = []
    gh = _fixture_gh(calls)
    runs = fetch_runs(FIXTURE_WATCHED, {PUBLIC: gh, PRIVATE: gh})
    return check_workflows(runs, FIXTURE_WATCHED, NOW, (), private), calls


def test_failed_cancelled_and_stale_workflows_are_red_with_their_run_urls() -> None:
    check, calls = _fixture_check()
    assert check.measured == 5 and check.errors == ()
    assert [(f.subject, f.detail) for f in check.findings] == [
        ("modelspec-data/private-audit.yml",
         "latest run concluded failure on 2026-09-29T06:37:00Z; 2 red run(s) in a row: "
         "https://github.com/turbobeest/modelspec-data/actions/runs/1001"),
        ("modelspec-data/private-reread.yml",
         "latest run concluded cancelled on 2026-09-28T07:37:00Z; 1 red run(s) in a row: "
         "https://github.com/turbobeest/modelspec-data/actions/runs/1004"),
        ("modelspec/release-watch.yml",
         "has not run for 20 h; scheduled every 6 h, limit 9 h; last run: "
         "https://github.com/turbobeest/modelspec/actions/runs/1006"),
    ]
    # One call per workflow, each on main.
    assert calls[0] == ["api", "repos/turbobeest/modelspec-data/actions/workflows/"
                               "private-audit.yml/runs?branch=main&per_page=10"
                               "&exclude_pull_requests=true"]
    assert len(calls) == 5


def test_the_public_check_shows_a_private_repository_only_as_counts() -> None:
    check, _ = _fixture_check(CONFIG.private_repos)
    assert check.measured == 5 and check.errors == ()
    assert [(f.subject, f.detail) for f in check.findings] == [
        ("modelspec/release-watch.yml",
         "has not run for 20 h; scheduled every 6 h, limit 9 h; last run: "
         "https://github.com/turbobeest/modelspec/actions/runs/1006"),
        ("modelspec-data", "2 of 3 scheduled workflow(s) red; the names and runs are in "
                           "modelspec-data's own workflow-health issue"),
    ]


def test_a_red_workflow_makes_the_report_red() -> None:
    check, _ = _fixture_check(CONFIG.private_repos)
    assert settle(CONFIG.target("workflow-health"), check).status == "breach"


def test_a_successful_run_and_a_run_in_progress_are_green() -> None:
    check, _ = _fixture_check()
    red = {f.subject for f in check.findings}
    assert {"modelspec/accuracy-nightly.yml", "modelspec-data/private-daily.yml"} & red == set()


_RUN_IDS = itertools.count(1)


def _run(conclusion: str | None, hours_ago: float, status: str = "completed") -> dict:
    created = (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    n = next(_RUN_IDS)
    return {"id": n, "run_number": n, "status": status, "conclusion": conclusion,
            "created_at": created, "html_url": f"https://example.test/{hours_ago}"}


DAILY = WatchedWorkflow(PUBLIC, "daily.yml", 24, 36)


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "startup_failure",
                                        "action_required"])
def test_a_cancelled_or_timed_out_run_is_never_skipped_over(conclusion) -> None:
    check = check_workflows({DAILY.key: [_run(conclusion, 1), _run("success", 25)]},
                            [DAILY], NOW)
    assert [f.detail.split(" on ")[0] for f in check.findings] == [
        f"latest run concluded {conclusion}"]


def test_a_job_switched_off_by_its_own_if_is_not_red() -> None:
    check = check_workflows({DAILY.key: [_run("skipped", 1)]}, [DAILY], NOW)
    assert (check.measured, check.findings) == (1, ())


def test_a_scheduled_workflow_that_never_ran_is_red() -> None:
    check = check_workflows({DAILY.key: []}, [DAILY], NOW)
    assert [f.detail for f in check.findings] == [
        "no run on main; scheduled every 24 h, limit 36 h"]


def test_unreadable_runs_are_an_error_not_a_pass() -> None:
    check = check_workflows({DAILY.key: "could not read run status"}, [DAILY], NOW)
    assert settle(TARGET, check).status == "error"
    assert check.errors == ("modelspec/daily.yml: could not read run status",)


def _without(run: dict, key: str) -> dict:
    return {k: v for k, v in run.items() if k != key}


MALFORMED_RUNS = {
    "status missing": _without(_run("success", 1), "status"),
    "status blank": _run("success", 1, status="  "),
    "status null": _run("success", 1, status=None),  # type: ignore[arg-type]
    "status padded": _run(None, 1, status="completed "),
    "status unknown": _run(None, 1, status="finished"),
    "status a list": _run(None, 1, status=["completed"]),  # type: ignore[arg-type]
    "status an object": _run(None, 1, status={"completed": 1}),  # type: ignore[arg-type]
    "in progress, with a conclusion": _run("failure", 1, status="in_progress"),
    "completed, conclusion missing": _without(_run("success", 1), "conclusion"),
    "completed, conclusion blank": _run("", 1),
    "completed, conclusion null": _run(None, 1),
    "completed, conclusion padded": _run("failure ", 1),
    "completed, conclusion unknown": _run("broken", 1),
    "created_at missing": _without(_run("success", 1), "created_at"),
    "created_at not a time": {**_run("success", 1), "created_at": "yesterday"},
    "created_at without a zone": {**_run("success", 1), "created_at": "2026-09-29T08:00:00"},
    "created_at a date only": {**_run("success", 1), "created_at": "2026-09-29"},
    "created_at offset minutes out of range":
        {**_run("success", 1), "created_at": "2026-09-29T09:30:00+00:60"},
    "created_at offset with seconds":
        {**_run("success", 1), "created_at": "2026-09-29T09:30:00+23:59:59.999999"},
    "created_at with a space": {**_run("success", 1), "created_at": "2026-09-29 09:30:00Z"},
    "created_at in week form": {**_run("success", 1), "created_at": "2026-W40-2T09:30:00Z"},
    "created_at padded": {**_run("success", 1), "created_at": " 2026-09-29T09:30:00Z"},
    "created_at in the future": _run("success", -1),
    "created_at far in the future": {**_run("success", 1), "created_at": "2099-01-01T00:00:00Z"},
    "created_at past the skew allowance":
        {**_run("success", 1), "created_at": "2026-09-29T09:42:01Z"},
    "id missing": _without(_run("success", 1), "id"),
    "id a string": {**_run("success", 1), "id": "7"},
    "id a bool": {**_run("success", 1), "id": True},
    "run_number missing": _without(_run("success", 1), "run_number"),
    "run_number null": {**_run("success", 1), "run_number": None},
    "run_number zero": {**_run("success", 1), "run_number": 0},
    "run_number a float": {**_run("success", 1), "run_number": 3.0},
    "not a mapping": "a run",
}


@pytest.mark.parametrize("bad", MALFORMED_RUNS.values(), ids=MALFORMED_RUNS.keys())
def test_a_malformed_run_record_fails_closed(bad) -> None:
    """MODEL-576: an active workflow with a malformed run never passes."""
    # Newest first, then an older green run that alone would pass.
    runs = [bad, _run("success", 2)]
    check = check_workflows({DAILY.key: runs}, [DAILY], NOW)
    assert settle(TARGET, check).status == "error"
    assert check.errors == ("modelspec/daily.yml: could not read run status",)
    assert (check.measured, check.findings) == (0, ())
    # Behind a newer green run, it still fails closed.
    check = check_workflows({DAILY.key: [_run("success", 0.5), bad]}, [DAILY], NOW)
    assert settle(TARGET, check).status == "error"


def test_a_malformed_run_record_in_a_private_repo_is_counted_unread() -> None:
    private = WatchedWorkflow(PRIVATE, "private-daily.yml", 24, 36)
    runs = {private.key: [_without(_run("success", 1), "status")]}
    check = check_workflows(runs, [private], NOW, (), CONFIG.private_repos)
    assert check.errors == ("modelspec-data: could not read run status of 1 of 1 "
                            "scheduled workflow(s)",)
    assert settle(TARGET, check).status == "error"


def test_a_future_dated_success_hides_neither_a_newer_failure_nor_an_overdue() -> None:
    """MODEL-594: a run dated in the future would sort first; it fails closed."""
    future = {**_run("success", 1), "created_at": "2099-01-01T00:00:00Z"}
    for runs in ([future, _run("failure", 1)], [_run("failure", 1), future],
                 [future, _run("success", 40)]):
        check = check_workflows({DAILY.key: runs}, [DAILY], NOW)
        assert settle(TARGET, check).status == "error"
        assert check.errors == ("modelspec/daily.yml: could not read run status",)
        assert (check.measured, check.findings) == (0, ())


def test_a_run_within_the_clock_skew_allowance_is_readable() -> None:
    from scripts.slo.report import RUN_CLOCK_SKEW

    at = (NOW + RUN_CLOCK_SKEW).isoformat().replace("+00:00", "Z")
    check = check_workflows({DAILY.key: [{**_run("success", 1), "created_at": at}]},
                            [DAILY], NOW)
    assert (check.measured, check.findings, check.errors) == (1, (), ())


def test_a_repeated_run_id_fails_closed() -> None:
    first = _run("success", 1)
    check = check_workflows({DAILY.key: [first, {**_run("failure", 2), "id": first["id"]}]},
                            [DAILY], NOW)
    assert settle(TARGET, check).status == "error"


@pytest.mark.parametrize("tie", ["run_number", "id"])
def test_runs_with_equal_times_are_ordered_by_run_number_then_id(tie) -> None:
    """MODEL-594: input order never decides between runs that started together."""
    at = "2026-09-29T08:37:00Z"
    passed = {**_run("success", 1), "created_at": at}
    failed = {**_run("failure", 1), "created_at": at}
    if tie == "run_number":
        passed["run_number"], failed["run_number"] = 41, 42
    else:
        passed["run_number"] = failed["run_number"] = 42
        passed["id"], failed["id"] = 9001, 9002
    for runs in ([passed, failed], [failed, passed]):
        check = check_workflows({DAILY.key: runs}, [DAILY], NOW)
        assert settle(TARGET, check).status == "breach"
        assert [f.detail.split(" on ")[0] for f in check.findings] == [
            "latest run concluded failure"]
    # The other way round, the newer success is green in either order.
    passed["run_number"], failed["run_number"] = failed["run_number"], passed["run_number"]
    passed["id"], failed["id"] = failed["id"], passed["id"]
    for runs in ([passed, failed], [failed, passed]):
        check = check_workflows({DAILY.key: runs}, [DAILY], NOW)
        assert (check.findings, check.errors) == ((), ())


def test_runs_are_ordered_by_time_not_by_text() -> None:
    # 08:30-01:00 is 09:30Z: the failure is newer than the 09:00Z success.
    failed = {**_run("failure", 1), "created_at": "2026-09-29T08:30:00-01:00"}
    passed = {**_run("success", 1), "created_at": "2026-09-29T09:00:00Z"}
    check = check_workflows({DAILY.key: [passed, failed]}, [DAILY], NOW)
    assert settle(TARGET, check).status == "breach"


@pytest.mark.parametrize("listing", [{"workflow_runs": []}, None, 3],
                         ids=["mapping", "null", "number"])
def test_a_run_listing_that_is_not_a_list_fails_closed(listing) -> None:
    check = check_workflows({DAILY.key: listing}, [DAILY], NOW)
    assert settle(TARGET, check).status == "error"


@pytest.mark.parametrize("status", ["requested", "queued", "pending", "waiting", "in_progress"])
def test_a_run_not_yet_completed_with_no_conclusion_is_readable(status) -> None:
    for conclusion in (None, "missing"):
        run = _run(None, 1, status=status)
        if conclusion == "missing":
            run = _without(run, "conclusion")
        check = check_workflows({DAILY.key: [run, _run("success", 25)]}, [DAILY], NOW)
        assert (check.measured, check.findings, check.errors) == (1, (), ())
        assert settle(TARGET, check).status == "met"
        # Its conclusion is still pending, so an older red run still reads red.
        check = check_workflows({DAILY.key: [run, _run("failure", 25)]}, [DAILY], NOW)
        assert check.errors == () and len(check.findings) == 1


def test_an_unset_private_token_is_an_error_for_its_workflows() -> None:
    from scripts.slo.report import repo_clients

    clients = repo_clients(CONFIG, gh=lambda args, stdin=None: "{}", environ={})
    assert clients[PRIVATE] == "MODELSPEC_DATA_TOKEN is not set"
    private = WatchedWorkflow(PRIVATE, "private-reread.yml", 168, 252)
    check = check_workflows(fetch_runs([private], clients), [private], NOW, (),
                            CONFIG.private_repos)
    assert check.errors == ("modelspec-data: could not read run status of 1 of 1 "
                            "scheduled workflow(s)",)
    assert settle(TARGET, check).status == "error"


def test_the_private_repo_is_read_with_its_own_token_and_no_checkout() -> None:
    from scripts.slo.report import repo_clients

    assert callable(repo_clients(CONFIG, environ={"MODELSPEC_DATA_TOKEN": "t"})[PRIVATE])
    assert WorkflowRepo(PRIVATE, None, "MODELSPEC_DATA_TOKEN", False,
                        "PRIVATE_WORKFLOW_HEALTH") in CONFIG.workflow_repos
    assert CONFIG.private_repos == frozenset({PRIVATE})


def test_public_report_waits_for_private_health_and_validated_counts_without_a_token() -> None:
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "coverage-slo.yml").read_text())
    jobs = workflow["jobs"]
    private, report = jobs["private-health"], jobs["report"]
    counts = jobs["release-counts"]
    # A checkout prints the private repository's commit subject into this public log.
    assert "repository: turbobeest/modelspec-data" not in json.dumps(workflow)
    assert "MODELSPEC_DATA" in json.dumps(private)
    assert "MODELSPEC_DATA" in json.dumps(counts)
    assert "MODELSPEC_DATA" not in json.dumps(report)
    assert "outputs" not in private
    assert private["steps"][-1]["run"].rstrip().endswith(
        "python -m scripts.slo workflows --repo turbobeest/modelspec-data --quiet")
    assert report["needs"] == ["private-health", "release-counts"]
    assert report["if"] == "${{ !cancelled() }}"
    [measure] = [step for step in report["steps"] if step.get("name") == "Measure every target"]
    assert measure["env"]["PRIVATE_WORKFLOW_HEALTH"] == "${{ needs.private-health.result }}"
    assert measure["env"]["PRIVATE_RELEASE_COUNTS"] == "${{ needs.release-counts.outputs.counts }}"
    assert "env" not in report  # MODEL-592: nothing reaches checkout or install
    assert counts["outputs"] == {"counts": "${{ steps.counts.outputs.counts }}"}
    assert counts["permissions"] == {"contents": "read"}
    assert counts["steps"][0]["with"]["persist-credentials"] is False
    [writer] = [step for step in counts["steps"] if step.get("id") == "counts"]
    assert writer["run"] == "python -m scripts.slo release-counts --github-output"
    assert writer["env"] == {"MODELSPEC_DATA_TOKEN": "${{ secrets.MODELSPEC_DATA_TOKEN }}"}
    report_commands = "\n".join(step.get("run", "") for step in report["steps"])
    import_command = "python -m scripts.slo release-counts --from-env --out release-counts.json"
    measure_command = "python -m scripts.slo report --release-report release-counts.json"
    assert report_commands.index(import_command) < report_commands.index(measure_command)


@pytest.mark.parametrize(("result", "status", "text"), [
    ("success", "met", ""),
    ("failure", "breach", "modelspec-data: scheduled workflow(s) red or unreadable; the "
                          "names and runs are in modelspec-data's own workflow-health issue"),
    ("skipped", "error", "modelspec-data: could not read run status (its check: skipped)"),
    ("<b>anything</b>", "error",
     "modelspec-data: could not read run status (its check: no result)"),
])
def test_the_private_job_result_is_the_only_private_input(result, status, text) -> None:
    check = check_workflows({DAILY.key: [_run("success", 1)]}, [DAILY], NOW, (),
                            CONFIG.private_repos, {PRIVATE: result})
    r = settle(CONFIG.target("workflow-health"), check)
    assert r.status == status
    said = [f"{f.subject}: {f.detail}" for f in r.findings] + list(r.errors)
    assert said == ([text] if text else [])


def test_quiet_mode_prints_nothing_and_answers_by_exit_status(monkeypatch, capsys) -> None:
    from scripts.slo import __main__ as cli

    real = cli.read_workflow_health
    monkeypatch.setattr(cli, "read_workflow_health", lambda root, config, **kw: real(
        root, config, gh=_leaky_gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: _leaky_gh, **kw))
    assert cli.main(["workflows", "--repo", PRIVATE, "--quiet", "--now", NOW.isoformat()]) == 1

    def crash(*args, **kw):
        raise KeyError("private-audit.yml")

    monkeypatch.setattr(cli, "read_workflow_health", crash)
    assert cli.main(["workflows", "--repo", PRIVATE, "--quiet"]) == 2
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


# ── MODEL-421: nothing private reaches the public report ───────────────────


SECRET_STDERR = "HTTP 404: secret-stderr names .github/workflows/hidden-writer.yml"
PRIVATE_FILES = {"private-audit.yml": WEEKLY, "private-reread.yml": WEEKLY,
                 "private-daily.yml": DAILY_CRON, "hidden-writer.yml": WEEKLY}


#: Workflow states the fake API serves (MODEL-574); a file not named is active.
STATES: dict[str, str] = {}


def _leaky_gh(args, stdin=None):
    """Serve the fixture; fail the hidden writer with stderr naming it."""
    import subprocess

    target = args[-1]
    if "/actions/workflows?" in target:
        names = [*PRIVATE_FILES] if "modelspec-data/" in target else [
            p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")]
        return json.dumps({"total_count": len(names), "workflows": [
            {"path": f".github/workflows/{n}", "state": STATES.get(n, "active")}
            for n in names]})
    if target.endswith("contents/.github/workflows?ref=main"):
        return json.dumps([{"name": n, "path": f".github/workflows/{n}", "type": "file"}
                           for n in PRIVATE_FILES])
    if "/contents/.github/workflows/" in target:
        return PRIVATE_FILES[target.split("/")[-1].split("?")[0]]
    if "hidden-writer.yml" in target:
        raise subprocess.CalledProcessError(1, ["gh"], output="", stderr=SECRET_STDERR)
    path = target.split("?", 1)[0]
    if path in FIXTURE_RUNS:
        return json.dumps(FIXTURE_RUNS[path])
    return json.dumps({"workflow_runs": [_run("success", 1)]})


def _forbidden() -> list[str]:
    words = [*PRIVATE_FILES, "secret-stderr", "modelspec-data/actions/runs",
             "Private audit", "2026-09-29T06:37", "2026-09-28T07:37"]
    return words


def test_no_private_workflow_name_url_date_or_stderr_reaches_public_output(
        tmp_path: Path, monkeypatch, capsys) -> None:
    from scripts.slo import __main__ as cli
    from scripts.slo.report import read_workflow_health

    watched, errors, runs = read_workflow_health(
        ROOT, CONFIG, gh=_leaky_gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: _leaky_gh)
    assert sum(w.repo == PRIVATE for w in watched) == 4
    report = _measured(tmp_path, watched=watched, runs=runs, watch_errors=errors)
    health = {r.target: r for r in report.results}["workflow-health"]
    assert health.status == "error"
    assert "modelspec-data: could not read run status of 1 of 4 scheduled workflow(s)" \
        in health.errors
    assert Finding("modelspec-data", "2 of 4 scheduled workflow(s) red; the names and runs "
                                     "are in modelspec-data's own workflow-health issue") \
        in health.findings

    outputs = {
        "summary": render.markdown(report, CONFIG.report_url),
        "page": render.page(report, CONFIG.report_url),
        "json": json.dumps(report.to_json()),
        "issues": "\n".join(a.body + a.title for a in alerts.plan(report, CONFIG, [], NOW)),
    }
    real = cli.read_workflow_health
    monkeypatch.setattr(cli, "read_workflow_health", lambda root, config, **kw: real(
        root, config, gh=_leaky_gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: _leaky_gh, **kw))
    assert cli.main(["workflows", "--now", NOW.isoformat()]) == 1
    outputs["cli"] = capsys.readouterr().out
    assert "modelspec-data: 4 scheduled workflow(s), 0 disabled, private; counts only" \
        in outputs["cli"]
    for where, text in outputs.items():
        for word in _forbidden():
            assert word not in text, (where, word)


# ── MODEL-574: a disabled workflow is listed, never red ────────────────────


def test_a_disabled_workflow_is_not_red_even_when_failed_and_overdue() -> None:
    off = WatchedWorkflow(PUBLIC, "off.yml", 24, 36, state="disabled_manually")
    runs = {off.key: [_run("failure", 300)], DAILY.key: [_run("success", 1)]}
    check = check_workflows(runs, [off, DAILY], NOW)
    assert (check.measured, check.findings, check.errors) == (2, (), ())
    assert settle(TARGET, check).status == "met"


def test_a_repository_whose_every_workflow_is_disabled_is_met_not_empty() -> None:
    off = WatchedWorkflow(PRIVATE, "off.yml", 168, 252, state="disabled_manually")
    check = check_workflows({}, [off], NOW, (), CONFIG.private_repos)
    assert (check.measured, check.findings, check.errors) == (1, (), ())
    assert settle(TARGET, check).status == "met"


def test_an_enabled_overdue_or_failed_workflow_is_still_red() -> None:
    on = WatchedWorkflow(PUBLIC, "daily.yml", 24, 36, state="active")
    check = check_workflows({on.key: [_run("failure", 300)]}, [on], NOW)
    assert [f.detail.split(" ")[0:2] for f in check.findings] == [
        ["latest", "run"], ["has", "not"]]
    assert settle(TARGET, check).status == "breach"


def test_a_disabled_private_workflow_leaves_the_private_counts() -> None:
    off = WatchedWorkflow(PRIVATE, "off.yml", 168, 252, state="disabled_inactivity")
    on = WatchedWorkflow(PRIVATE, "on.yml", 168, 252)
    runs = {off.key: [_run("failure", 400)], on.key: [_run("failure", 1)]}
    check = check_workflows(runs, [off, on], NOW, (), CONFIG.private_repos)
    assert [(f.subject, f.detail.split(";")[0]) for f in check.findings] == [
        ("modelspec-data", "1 of 1 scheduled workflow(s) red")]


def test_states_come_from_one_listing_call_and_no_runs_are_read_when_disabled() -> None:
    from scripts.slo.report import read_workflow_health

    calls: list = []

    def gh(args, stdin=None):
        calls.append(args[-1])
        return _leaky_gh(args, stdin)

    STATES["private-reread.yml"] = "disabled_manually"
    try:
        watched, errors, runs = read_workflow_health(
            ROOT, CONFIG, gh=gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
            with_token=lambda token: gh)
    finally:
        STATES.clear()
    assert not any("states" in e for _, e in errors)
    [off] = [w for w in watched if not w.enabled]
    assert (off.key, off.state) == ("modelspec-data/private-reread.yml", "disabled_manually")
    assert off.key not in runs
    listing = [c for c in calls if "/actions/workflows?" in c]
    assert listing == [f"repos/{PUBLIC}/actions/workflows?per_page=100&page=1",
                       f"repos/{PRIVATE}/actions/workflows?per_page=100&page=1"]
    assert not any("private-reread.yml/runs" in c for c in calls)


def test_the_state_listing_pages_past_one_hundred_workflows() -> None:
    from scripts.slo.report import fetch_workflow_states

    pages = {1: [{"path": f".github/workflows/w{i}.yml", "state": "active"}
                 for i in range(100)],
             2: [{"path": ".github/workflows/last.yml", "state": "disabled_manually"},
                 {"path": "dynamic/pages/pages-build-deployment", "state": "active"}]}

    def gh(args, stdin=None):
        page = int(args[-1].rsplit("page=", 1)[1])
        return json.dumps({"total_count": 102, "workflows": pages[page]})

    states = fetch_workflow_states(PUBLIC, gh)
    assert len(states) == 101 and states["last.yml"] == "disabled_manually"


OMITTED = "omitted"


@pytest.mark.parametrize("answer", [
    "raise", "{}", '{"workflows": [{"path": 1}]}', "nope",
    '{"total_count": 0, "workflows": {}}',
    # A blank state is unreadable, not disabled.
    "empty",
    # The listing leaves out a watched workflow (every other one disabled).
    OMITTED,
])
def test_unreadable_workflow_states_fail_closed(answer) -> None:
    import subprocess

    from scripts.slo.report import read_workflow_health

    def gh(args, stdin=None):
        if "/actions/workflows?" in args[-1]:
            if answer == "raise":
                raise subprocess.CalledProcessError(1, ["gh"], stderr=SECRET_STDERR)
            if answer in ("empty", OMITTED):
                body = json.loads(_leaky_gh(args, stdin))
                for w in body["workflows"]:
                    w["state"] = " " if answer == "empty" else "disabled_manually"
                if answer == OMITTED:
                    body["workflows"] = [w for w in body["workflows"] if not w["path"].endswith(
                        ("/release-watch.yml", "/private-audit.yml"))]
                return json.dumps(body)
            return answer
        return _leaky_gh(args, stdin)

    watched, errors, runs = read_workflow_health(
        ROOT, CONFIG, gh=gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: gh)
    # Every workflow stays enabled, so a red one is still red, and the check errors.
    assert all(w.enabled for w in watched)
    assert sorted(repo for repo, e in errors if "states" in e) == [PUBLIC, PRIVATE]
    check = check_workflows(runs, watched, NOW, errors, CONFIG.private_repos)
    assert settle(CONFIG.target("workflow-health"), check).status == "error"
    assert "modelspec-data: could not list its scheduled workflows" in check.errors
    assert SECRET_STDERR not in json.dumps(check.errors)


def test_a_disabled_private_workflow_is_a_count_in_public_output_and_named_in_private(
        monkeypatch, capsys) -> None:
    from scripts.slo import __main__ as cli

    real = cli.read_workflow_health
    monkeypatch.setattr(cli, "read_workflow_health", lambda root, config, **kw: real(
        root, config, gh=_leaky_gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: _leaky_gh, **kw))
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_WORKFLOW_REF", raising=False)
    STATES["private-reread.yml"] = "disabled_manually"
    try:
        cli.main(["workflows", "--now", NOW.isoformat()])
        public = capsys.readouterr().out
        assert cli.main(["workflows", "--repo", PRIVATE, "--quiet",
                         "--now", NOW.isoformat()]) == 1
        quiet = capsys.readouterr()
        cli.main(["workflows", "--repo", PRIVATE, "--private-detail",
                  "--now", NOW.isoformat()])
        private = capsys.readouterr().out
    finally:
        STATES.clear()
    assert "modelspec-data: 3 scheduled workflow(s), 1 disabled, private; counts only" \
        in public
    for word in _forbidden():
        assert word not in public, word
    assert (quiet.out, quiet.err) == ("", "")
    assert "  disabled modelspec-data/private-reread.yml" in private
    assert "RED   modelspec-data/private-reread.yml" not in private
    assert "modelspec-data/private-reread.yml:" not in private


def test_private_detail_is_refused_outside_the_private_repository(monkeypatch) -> None:
    from scripts.slo import __main__ as cli

    monkeypatch.setenv("GITHUB_REPOSITORY", PUBLIC)
    with pytest.raises(SystemExit, match="refused in turbobeest/modelspec"):
        cli.main(["workflows", "--repo", PRIVATE, "--private-detail"])
    with pytest.raises(SystemExit, match="only private repositories"):
        cli.main(["workflows", "--private-detail"])
    with pytest.raises(SystemExit, match="needs --private-detail"):
        cli.main(["workflows", "--repo", PRIVATE, "--issue"])


def test_inside_the_private_repository_the_detail_goes_to_its_own_issue(
        monkeypatch, capsys) -> None:
    from scripts.slo import __main__ as cli

    calls: list = []

    def gh(args, stdin=None):
        calls.append((args, stdin))
        if args[:2] == ["issue", "list"]:
            return "[]"
        return "" if args[0] in ("issue", "label") else _leaky_gh(args)

    real = cli.read_workflow_health
    monkeypatch.setattr(cli, "read_workflow_health", lambda root, config, **kw: real(
        root, config, gh=gh, environ={"MODELSPEC_DATA_TOKEN": "t"},
        with_token=lambda token: gh, **kw))
    monkeypatch.setattr(cli, "gh_cli", gh)
    monkeypatch.setenv("GITHUB_REPOSITORY", PRIVATE)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF",
                       f"{PRIVATE}/.github/workflows/private-daily.yml@refs/heads/main")
    assert cli.main(["workflows", "--repo", PRIVATE, "--private-detail", "--issue",
                     "--now", NOW.isoformat()]) == 1
    out = capsys.readouterr().out
    assert "RED   modelspec-data/private-audit.yml" in out
    assert "https://github.com/turbobeest/modelspec-data/actions/runs/1001" in out
    # The running workflow leaves itself out; stderr is still never echoed.
    assert "private-daily.yml" not in out and "secret-stderr" not in out
    created = [(a, body) for a, body in calls if a[:2] == ["issue", "create"]]
    assert len(created) == 1 and created[0][0][3] == PRIVATE
    assert "modelspec-data/private-reread.yml" in created[0][1]
    assert "modelspec-data/hidden-writer.yml: could not read run status" in created[0][1]


def test_a_green_private_repository_closes_its_issue() -> None:
    from scripts.slo import health_issue
    from scripts.slo.alerts import Issue

    met = Result("workflow-health", "t", "met", 3, ())
    issue = Issue(7, health_issue.TITLE, health_issue.MARKER + "\nold")
    assert [a.kind for a in health_issue.plan(met, [issue], NOW, None)] == [
        "comment", "close"]
    red = Result("workflow-health", "t", "breach", 3, (Finding("x", "y"),))
    body = health_issue.body_for(red, NOW, None)
    same = Issue(7, health_issue.TITLE, body.replace(NOW.isoformat(), "earlier"))
    assert health_issue.plan(red, [same], NOW, None) == []


# ── the evidence and fact checks ───────────────────────────────────────────


LINEUP = Lineup(models=("acme/m1",), offerings={"acme/m1": ("p/acme/m1/global/standard",)},
                claims={"acme/m1": ("software-engineering",)})


def _reading(benchmark: str, record_id: str) -> EvidenceValue:
    # A board run date long ago: a re-read does not move it.
    return EvidenceValue(benchmark, None, None, 0.5, None, None, None, None,
                         date(2026, 2, 1), ("s",), record_id=record_id, date_type="evaluated")


def test_a_live_reading_ages_from_its_last_re_read_not_the_board_run_date() -> None:
    records = {"fresh": {"verification": {"date": "2026-09-20"}},
               "stale": {"verification": {"date": "2026-08-01"}}}
    evidence = {"acme/m1": [_reading("swe", "fresh"), _reading("hle", "stale")]}
    check = check_live_reading_age(LINEUP, evidence, records.__getitem__, AS_OF, 30)
    assert check.measured == 2
    assert [(f.subject, f.detail) for f in check.findings] == [
        ("acme/m1", "hle: last read 59 days ago (2026-08-01)")]


def test_a_stated_unknown_is_honest_but_a_quarantined_fact_is_not() -> None:
    rejected = {("acme/m1", "model.parameters_total"): "unknown",
                ("p/acme/m1/global/standard", "offering.price.input"): "quarantined (mismatch)"}
    authored = {"acme/m1": ["model.parameters_total"],
                "p/acme/m1/global/standard": ["offering.price.input"]}
    check = check_facts_verified(LINEUP, authored, rejected, gaps=())
    assert check.measured == 2
    assert check.findings == (Finding("p/acme/m1/global/standard",
                                      "offering.price.input: quarantined (mismatch)"),)


def test_a_subject_with_no_verified_fact_in_scope_is_a_finding_not_a_skip() -> None:
    records = {"r1": {"verification": {"date": "2026-09-28"}}}
    fact_records = {"plan/a": {"offering.subscription.price": "r1"}, "plan/b": {}}
    check = check_plans([{"id": "plan/a"}, {"id": "plan/b"}], fact_records,
                        records.__getitem__, rejected={}, as_of=AS_OF, max_age_days=7)
    assert check.measured == 2
    assert check.findings == (Finding("plan/b", "no verified plan facts"),)
    prices = check_fact_age(["o/1"], {"o/1": {"offering.data.retention": "r1"}},
                            records.__getitem__, AS_OF, 7,
                            lambda f: f.startswith("offering.price."), "price")
    assert settle(TARGET, prices).status == "breach"


def test_every_lineup_lab_needs_a_release_feed() -> None:
    lineup = Lineup(("openai/gpt-x", "querit/querit"), {}, {})
    check = check_lab_feeds(lineup, absent_pages=("openai",))
    assert [(f.subject, f.detail) for f in check.findings] == [
        ("openai", "models.dev has no 'openai' page"),
        ("querit", "no release feed tracks this lab; lineup models: querit/querit"),
    ]


def _card(models: Path, model_id: str, name: str, released: str) -> None:
    lab, slug = model_id.split("/")
    (models / lab).mkdir(parents=True, exist_ok=True)
    (models / lab / f"{slug}.md").write_text(
        f"---\nmodel_id: {model_id}\ndisplay_name: {name}\nrelease_date: '{released}'\n---\n",
        encoding="utf-8")


def test_a_recent_release_without_a_card_is_a_breach(tmp_path: Path) -> None:
    _card(tmp_path, "anthropic/claude-held-1", "Claude Held 1", "2026-09-20")
    payload = {"anthropic": {"models": {
        "claude-held-1": {"id": "claude-held-1", "name": "Claude Held 1",
                          "release_date": "2026-09-20"},
        "claude-new-2": {"id": "claude-new-2", "name": "Claude New 2",
                         "release_date": "2026-09-27"},
        "claude-today": {"id": "claude-today", "name": "Claude Today",
                         "release_date": "2026-09-29"},
        "claude-old": {"id": "claude-old", "name": "Claude Old", "release_date": "2026-01-02"},
    }}}
    check, absent = check_new_model_cards(payload, None, tmp_path, AS_OF, 1, 30)
    assert check.measured == 1
    assert [f.subject for f in check.findings] == ["anthropic/claude-new-2"]
    assert "openai" in absent


def test_an_unreadable_models_dev_is_an_error(tmp_path: Path) -> None:
    check, _ = check_new_model_cards(None, "ConnectError: boom", tmp_path, AS_OF, 1, 30)
    assert settle(TARGET, check).errors == ("models.dev could not be read: ConnectError: boom",)


# ── refresh pull requests (MODEL-232) ──────────────────────────────────────


REFRESH = "data/weekly-leaderboard-refresh"


def _pr(number: int, days_ago: float, *, state: str = "open", merged: bool = False) -> dict:
    created = NOW - timedelta(days=days_ago)
    closed = None if state == "open" else (created + timedelta(minutes=19)).isoformat()
    return {"number": number, "state": state, "html_url": f"https://example.test/pull/{number}",
            "created_at": created.isoformat().replace("+00:00", "Z"), "closed_at": closed,
            "merged_at": closed if merged else None}


def _refresh(*prs: dict) -> Check:
    return check_refresh_prs({REFRESH: list(prs)}, [REFRESH], NOW, 3)


def test_a_refresh_pr_open_past_the_limit_is_a_breach() -> None:
    check = _refresh(_pr(401, 4))
    assert check.measured == 1
    assert check.findings == (Finding(
        REFRESH, "#401 opened 2026-09-25, still open; 4 days without merging, limit 3: "
                 "https://example.test/pull/401"),)


def test_a_refresh_closed_unmerged_is_a_breach_once_past_the_limit() -> None:
    assert _refresh(_pr(337, 2, state="closed")).findings == ()
    [finding] = _refresh(_pr(337, 3.5, state="closed")).findings
    assert "#337 opened 2026-09-25, closed unmerged on 2026-09-25" in finding.detail


def test_only_the_newest_refresh_pr_counts() -> None:
    assert _refresh(_pr(337, 10, state="closed"), _pr(402, 1)).findings == ()
    assert _refresh(_pr(337, 10, state="closed"),
                    _pr(402, 5, state="closed", merged=True)).findings == ()


def test_a_branch_with_no_refresh_pr_is_measured_and_met() -> None:
    check = _refresh()
    assert (check.measured, check.findings, check.errors) == (1, (), ())


def test_unreadable_refresh_prs_are_an_error_not_a_pass() -> None:
    check = check_refresh_prs({REFRESH: "CalledProcessError: 403"}, [REFRESH], NOW, 3)
    assert settle(CONFIG.target("refresh-pr-merged"), check).status == "error"


def test_the_refresh_pr_fetch_reads_each_branch_once() -> None:
    from scripts.slo.report import fetch_refresh_prs

    calls = []

    def gh(args, stdin=None):
        calls.append(args)
        return json.dumps([_pr(401, 4)])

    got = fetch_refresh_prs([REFRESH], gh)
    assert calls == [["api", "repos/turbobeest/modelspec/pulls?state=all&head=turbobeest:"
                             f"{REFRESH}&sort=created&direction=desc&per_page=5"]]
    assert got[REFRESH][0]["number"] == 401


def test_the_weekly_refresh_branch_is_watched() -> None:
    workflow = (ROOT / ".github" / "private-writers" / "leaderboard-refresh.yml").read_text()
    for branch in CONFIG.target("refresh-pr-merged").params["branches"]:
        assert f"branch: {branch}" in workflow


# ── end to end: a staged breach through measure, render and the alert plan ──


def _measured(tmp_path: Path, staged: dict | None = None,
              refresh_prs: dict | None = None,
              determinations_health: dict | str | None = None,
              **workflow_inputs) -> Report:
    audit = audit_build(
        SnapshotInputs(models=[{"id": "acme/m1", "lifecycle": "active", "facts": []}]),
        registry=default_registry(), premier=["acme/m1"], as_of=AS_OF, guard=None)
    inputs = Inputs(
        audit=audit,
        premier={"models": [{"model_id": "acme/m1", "clauses": []}]},
        authored={},
        models_dev=(None, "offline"),
        runs=workflow_inputs.get("runs", {DAILY.key: [_run("success", 1)]}),
        models_dir=tmp_path,
        refresh_prs=refresh_prs or {
            b: [] for b in CONFIG.target("refresh-pr-merged").params["branches"]},
        extra_findings=staged or {},
        watched=workflow_inputs.get("watched", (DAILY,)),
        watch_errors=workflow_inputs.get("watch_errors", ()),
        determinations_health=determinations_health,
    )
    return measure(inputs, CONFIG, as_of=AS_OF, now=NOW)


def test_measure_states_every_breach_and_round_trips_through_json(tmp_path: Path) -> None:
    report = _measured(tmp_path, {"workflow-health": (STAGED,)})
    by_id = {r.target: r for r in report.results}
    assert report.status == "breach"
    assert by_id["new-model-cards"].status == "error"
    assert by_id["lab-release-feeds"].findings[0].subject == "acme"
    assert by_id["thin-evidence"].status == "breach"
    assert len(by_id["lineup-facts-verified"].findings) == 20  # every guaranteed facet
    assert by_id["workflow-health"].findings == (STAGED,)
    assert by_id["premier-speed-age"].status == "not_in_force"
    assert report_from_json(json.loads(json.dumps(report.to_json()))) == report

    render.write(report, tmp_path / "out", CONFIG.report_url)
    page = (tmp_path / "out" / "index.html").read_text(encoding="utf-8")
    assert "noindex" in page and "staged-breach" in page
    assert "X-Robots-Tag: noindex" in (tmp_path / "out" / "_headers").read_text()


def test_a_stale_refresh_pr_opens_a_coverage_issue(tmp_path: Path) -> None:
    report = _measured(tmp_path, refresh_prs={REFRESH: [_pr(337, 4, state="closed")]})
    [result] = [r for r in report.results if r.target == "refresh-pr-merged"]
    assert result.status == "breach"
    assert [(a.kind, a.target, a.title) for a in
            alerts.plan(report, CONFIG, [], NOW, only=["refresh-pr-merged"])] == [
        ("create", "refresh-pr-merged", "Coverage SLO breach: refresh-pr-merged")]


# ── alerts: one issue per target, updated in place ─────────────────────────


def _one(status: str, *findings: Finding) -> Report:
    return Report(AS_OF, NOW, None, None, (Result("plan-age", "Plans", status, 5, findings),))  # type: ignore[arg-type]


BREACH = _one("breach", Finding("openai/subscription/go", "stale"))


def _issue(report: Report, since: datetime, escalated: bool = False,
           number: int = 7) -> alerts.Issue:
    body = alerts.body_for(report.results[0], report, CONFIG, since, escalated)
    return alerts.Issue(number, alerts.title_for("plan-age"), body)


def test_a_new_breach_opens_one_issue() -> None:
    [action] = alerts.plan(BREACH, CONFIG, [], NOW)
    assert (action.kind, action.title) == ("create", "Coverage SLO breach: plan-age")
    assert alerts.MARKER.search(action.body)["since"] == NOW.isoformat()


def test_an_unchanged_breach_makes_no_change() -> None:
    assert alerts.plan(BREACH, CONFIG, [_issue(BREACH, NOW - timedelta(hours=2))], NOW) == []


def test_changed_findings_edit_the_issue_in_place() -> None:
    later = _one("breach", Finding("openai/subscription/go", "stale"), Finding("x", "y"))
    [action] = alerts.plan(later, CONFIG, [_issue(BREACH, NOW - timedelta(hours=2))], NOW)
    assert (action.kind, action.issue) == ("edit", 7)


def test_a_breach_past_24_hours_escalates_once() -> None:
    since = NOW - timedelta(hours=25)
    edit, comment = alerts.plan(BREACH, CONFIG, [_issue(BREACH, since)], NOW)
    assert (edit.kind, alerts.MARKER.search(edit.body)["escalated"]) == ("edit", "1")
    assert comment.kind == "comment" and comment.body.startswith("@turbobeest ")
    assert alerts.plan(BREACH, CONFIG, [_issue(BREACH, since, escalated=True)], NOW) == []


def test_a_met_target_closes_its_issue_with_a_comment() -> None:
    met = _one("met")
    actions = alerts.plan(met, CONFIG, [_issue(BREACH, NOW - timedelta(hours=30))], NOW)
    assert [(a.kind, a.issue) for a in actions] == [("comment", 7), ("close", 7)]


def test_a_target_not_in_force_never_opens_an_issue() -> None:
    assert alerts.plan(_one("not_in_force", Finding("a", "b")), CONFIG, [], NOW) == []


def test_duplicates_are_closed_and_only_limits_the_targets() -> None:
    since = NOW - timedelta(hours=1)
    issues = [_issue(BREACH, since, number=3), _issue(BREACH, since, number=9)]
    actions = alerts.plan(BREACH, CONFIG, issues, NOW)
    assert [(a.kind, a.issue) for a in actions] == [("comment", 9), ("close", 9)]
    assert alerts.plan(BREACH, CONFIG, [], NOW, only=["workflow-health"]) == []


def test_apply_speaks_gh_and_creates_the_label_before_the_first_issue() -> None:
    calls: list[tuple[list[str], str | None]] = []

    def gh(args, stdin=None):
        calls.append((list(args), stdin))
        return ""

    actions = alerts.plan(BREACH, CONFIG, [], NOW)
    alerts.apply(actions, gh, CONFIG.issue_label, repo="o/r")
    assert [c[0][:2] for c in calls] == [["label", "create"], ["issue", "create"]]
    assert calls[1][0][-2:] == ["--body-file", "-"] and calls[1][1] == actions[0].body


def test_unclassified_evidence_names_each_model_with_a_row_kept_out() -> None:
    excluded = {"acme/m1": {"unclassified": 2, "unsourced": 1}, "acme/m2": {"unsourced": 4},
                None: {"quarantined": 1}}
    check = check_unclassified_evidence(excluded, admitted=10)
    assert check.measured == 12
    assert check.findings == (
        Finding("acme/m1", "2 evidence row(s) kept out: no measured_by"),)
    clean = check_unclassified_evidence({"acme/m2": {"unsourced": 4}}, admitted=10)
    assert clean.findings == () and clean.measured == 10
    assert settle(CONFIG.target("unclassified-evidence"), clean).status == "met"
    assert settle(CONFIG.target("unclassified-evidence"), check).status == "breach"


# ── MODEL-450: one alert per release and late stage ────────────────────────


def _stage_report(*results: Result) -> Report:
    return Report(AS_OF, NOW, None, None, results)


def test_release_stage_alerts_keep_each_release_separate_and_deduplicate() -> None:
    report = _stage_report(
        Result("release-card-lag", "Card lag", "met", 2, ()),
        Result("release-price-lag", "Price lag", "breach", 2, (
            Finding("acme/first", "3 days; limit 2 days"),
            Finding("acme/second", "4 days; limit 2 days"),
            Finding("acme/first", "3 days; limit 2 days"))),
        Result("release-score-lag", "Score lag", "breach", 2, (
            Finding("acme/first", "5 days; limit 2 days"),)),
        Result("release-decidable-lag", "Decidable lag", "met", 2, ()),
    )
    actions = alerts.plan(report, CONFIG, [], NOW)
    assert [(a.kind, a.title) for a in actions] == [
        ("create", "Coverage SLO breach: release-price-lag: acme/first"),
        ("create", "Coverage SLO breach: release-price-lag: acme/second"),
        ("create", "Coverage SLO breach: release-score-lag: acme/first"),
    ]
    issues = [alerts.Issue(i, a.title, a.body) for i, a in enumerate(actions, 1)]
    assert alerts.plan(report, CONFIG, issues, NOW) == []
    calls = []

    def gh(args, stdin=None):
        calls.append((args, stdin))
        return ""

    alerts.apply(actions, gh, CONFIG.issue_label, repo="turbobeest/modelspec-data")
    assert sum(args[:2] == ["issue", "create"] for args, _ in calls) == 3
    assert all(args[args.index("--repo") + 1] == "turbobeest/modelspec-data"
               for args, _ in calls)


def test_release_stage_alerts_close_only_resolved_releases_and_keep_unreadable_ones() -> None:
    report = _stage_report(Result("release-price-lag", "Price lag", "breach", 2, (
        Finding("acme/first", "3 days; limit 2 days"),
        Finding("acme/second", "4 days; limit 2 days"),
    )))
    created = alerts.plan(report, CONFIG, [], NOW)
    issues = [alerts.Issue(i, a.title, a.body) for i, a in enumerate(created, 1)]
    later = _stage_report(Result("release-price-lag", "Price lag", "breach", 2, (
        Finding("acme/second", "4 days; limit 2 days"),
    )))
    assert [(a.kind, a.issue) for a in alerts.plan(later, CONFIG, issues, NOW)] == [
        ("comment", 1), ("close", 1)]
    unreadable = _stage_report(Result("release-price-lag", "Price lag", "error", 0,
                                      (), ("history could not be read",)))
    actions = alerts.plan(unreadable, CONFIG, issues, NOW)
    assert [(a.kind, a.issue, a.title) for a in actions] == [
        ("create", None, "Coverage SLO breach: release-price-lag")]
    assert alerts.plan(_stage_report(), CONFIG, issues, NOW) == []


def test_release_stage_alerts_deduplicate_and_escalate_each_release_once() -> None:
    report = _stage_report(Result("release-price-lag", "Price lag", "breach", 2, (
        Finding("acme/first", "3 days; limit 2 days"),
        Finding("acme/second", "4 days; limit 2 days"),
    )))
    since = NOW - timedelta(hours=25)
    created = alerts.plan(report, CONFIG, [], since)
    issues = [alerts.Issue(i, a.title, a.body) for i, a in enumerate(created, 1)]
    issues.append(alerts.Issue(3, created[0].title, created[0].body))
    actions = alerts.plan(report, CONFIG, issues, NOW)
    assert [(a.kind, a.issue) for a in actions] == [
        ("comment", 3), ("close", 3), ("edit", 1), ("comment", 1),
        ("edit", 2), ("comment", 2)]
    updated = [alerts.Issue(a.issue, "", a.body) for a in actions if a.kind == "edit"]
    assert alerts.plan(report, CONFIG, updated, NOW) == []
    assert alerts.plan(report, CONFIG, [], NOW, only=["release-card-lag"]) == []


def test_release_stage_alerts_refuse_counts_only_reports() -> None:
    from dataclasses import replace

    detailed = _stage_report(Result("release-price-lag", "Price lag", "breach", 1, (
        Finding("acme/first", "3 days; limit 2 days"),
    )))
    created = alerts.plan(detailed, CONFIG, [], NOW)
    issues = [alerts.Issue(i, a.title, a.body) for i, a in enumerate(created, 1)]
    public = replace(detailed, release_coverage={"counts_only": True})
    assert alerts.plan(public, CONFIG, issues, NOW) == []
    assert alerts.plan(public, CONFIG, [], NOW) == []


def test_release_stage_alert_marker_round_trips_reserved_characters() -> None:
    report = _stage_report(Result("release-score-lag", "Score lag", "breach", 1, (
        Finding("acme/model with % unusual -> chars", "3 days; limit 2 days"),
    )))
    [created] = alerts.plan(report, CONFIG, [], NOW)
    assert "release=acme%2Fmodel%20with%20%25%20unusual%20-%3E%20chars" in created.body
    assert alerts.plan(report, CONFIG, [alerts.Issue(1, created.title, created.body)], NOW) == []


def test_release_stage_alerts_refuse_an_incomplete_issue_listing() -> None:
    def gh(args, stdin=None):
        limit = int(args[args.index("--limit") + 1])
        return json.dumps([{"number": i, "title": "Breach", "body": ""}
                           for i in range(limit)])

    with pytest.raises(ValueError, match="issue listing reached its 1000-issue limit"):
        alerts.open_issues(gh, CONFIG.issue_label)


# ── MODEL-676: production determinations freshness ───────────────────────────


def _det_health(
    generated_on: str | None = "2026-09-29",
    *,
    bound: bool = True,
    loaded: bool = True,
    state: str = "loaded",
) -> dict:
    return {
        "bound": bound,
        "loaded": loaded,
        "state": state,
        "bundle_version": "v1",
        "generated_on": generated_on,
        "message": None,
        "last_error": None,
    }


@pytest.mark.parametrize("age_days", [0, 15, 30, -1])
def test_fresh_determinations_bundle_and_utc_boundary_are_met(age_days: int) -> None:
    generated_on = (AS_OF - timedelta(days=age_days)).isoformat()
    check = check_determinations_freshness(_det_health(generated_on), AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert (result.status, result.measured, result.findings, result.errors) == ("met", 1, (), ())


@pytest.mark.parametrize("age_days", [31, 86])
def test_stale_determinations_bundle_is_a_breach(age_days: int) -> None:
    generated_on = (AS_OF - timedelta(days=age_days)).isoformat()
    check = check_determinations_freshness(_det_health(generated_on), AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert result.status == "breach"
    assert result.measured == 1
    assert len(result.findings) == 1
    detail = result.findings[0].detail
    assert generated_on in detail
    assert f"{age_days} days old" in detail
    assert "30" in detail


def test_future_dated_determinations_bundle_past_one_day_is_a_breach() -> None:
    future = (AS_OF + timedelta(days=2)).isoformat()
    check = check_determinations_freshness(_det_health(future), AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert result.status == "breach"
    assert "in the future" in result.findings[0].detail
    assert future in result.findings[0].detail


@pytest.mark.parametrize("kwargs", [
    {"bound": False, "loaded": False, "state": "unbound"},
    {"bound": True, "loaded": False, "state": "error"},
    {"bound": True, "loaded": True, "state": "degraded"},
])
def test_unbound_or_unloaded_determinations_bundle_is_a_breach(kwargs: dict) -> None:
    check = check_determinations_freshness(_det_health("2026-09-29", **kwargs), AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert result.status == "breach"
    detail = result.findings[0].detail
    assert f"state={kwargs['state']!r}" in detail
    assert f"bound={kwargs['bound']!r}" in detail


@pytest.mark.parametrize("bad_date", [
    None, "", "not-a-date", "20260929", "2026-02-30", "2026-09-29T00:00:00Z", 20260929,
])
def test_missing_or_malformed_determinations_date_is_a_breach(bad_date) -> None:
    check = check_determinations_freshness(_det_health(bad_date), AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert result.status == "breach"
    assert "missing or invalid generated_on" in result.findings[0].detail


@pytest.mark.parametrize("health", [None, "HTTP 503", "request timed out"])
def test_unreachable_determinations_health_is_an_error(health) -> None:
    check = check_determinations_freshness(health, AS_OF, 30)
    result = settle(CONFIG.target("determinations-freshness"), check)
    assert result.status == "error"
    assert result.errors and not result.findings


def test_fetch_determinations_health_parses_payload_and_handles_failures(monkeypatch) -> None:
    import io
    import urllib.error
    import urllib.request

    seen: list[tuple[str, str | None, float]] = []

    class FakeResp:
        def __init__(self, body: bytes, status: int = 200) -> None:
            self._buf = io.BytesIO(body)
            self.status = status

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args) -> None:
            return None

    def ok_open(req, timeout=None):
        seen.append((req.full_url, req.get_header("User-agent"), timeout))
        return FakeResp(json.dumps({
            "status": "ok",
            "determinations": _det_health("2026-09-29"),
        }).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", ok_open)
    got = fetch_determinations_health("https://api.modelspec.dev/v1/health", timeout=7.5)
    assert isinstance(got, dict) and got["generated_on"] == "2026-09-29"
    assert seen == [("https://api.modelspec.dev/v1/health", "modelspec-coverage-slo", 7.5)]

    def http_err(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"huge secret body"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", http_err)
    err = fetch_determinations_health("https://api.modelspec.dev/v1/health")
    assert err == "HTTP 503" and "secret" not in err

    def timeout_err(req, timeout=None):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(urllib.request, "urlopen", timeout_err)
    assert fetch_determinations_health("https://api.modelspec.dev/v1/health") == "request timed out"

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResp(b"not json"))
    assert "invalid JSON" in fetch_determinations_health("https://api.modelspec.dev/v1/health")

    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: FakeResp(json.dumps({"status": "ok"}).encode("utf-8")),
    )
    assert "missing determinations" in fetch_determinations_health(
        "https://api.modelspec.dev/v1/health",
    )

    assert "unsupported" in fetch_determinations_health("file:///etc/passwd")


def test_fetch_determinations_health_catches_http_client_exceptions(monkeypatch) -> None:
    import http.client
    import urllib.request

    class TruncatedResp:
        status = 200

        def read(self, n: int = -1) -> bytes:
            raise http.client.IncompleteRead(b"secret partial payload", expected=512)

        def __enter__(self) -> TruncatedResp:
            return self

        def __exit__(self, *args) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: TruncatedResp())
    err = fetch_determinations_health("https://api.modelspec.dev/v1/health")
    assert err == "request failed (IncompleteRead)"
    assert "secret" not in err
    res = settle(
        CONFIG.target("determinations-freshness"),
        check_determinations_freshness(err, AS_OF, 30),
    )
    assert res.status == "error"

    def bad_status(req, timeout=None):
        raise http.client.BadStatusLine("SECRET_BAD_LINE")

    monkeypatch.setattr(urllib.request, "urlopen", bad_status)
    err = fetch_determinations_health("https://api.modelspec.dev/v1/health")
    assert err == "request failed (BadStatusLine)"
    assert "SECRET_BAD_LINE" not in err
    res = settle(
        CONFIG.target("determinations-freshness"),
        check_determinations_freshness(err, AS_OF, 30),
    )
    assert res.status == "error"


def test_determinations_freshness_alert_creates_on_breach_and_closes_when_met(
        tmp_path: Path) -> None:
    stale_report = _measured(
        tmp_path, determinations_health=_det_health((AS_OF - timedelta(days=35)).isoformat()),
    )
    [stale_res] = [r for r in stale_report.results if r.target == "determinations-freshness"]
    assert stale_res.status == "breach"

    [created] = alerts.plan(stale_report, CONFIG, [], NOW, only=["determinations-freshness"])
    assert (created.kind, created.target, created.title) == (
        "create", "determinations-freshness", "Coverage SLO breach: determinations-freshness",
    )
    assert "35 days old" in created.body

    open_issue = alerts.Issue(42, created.title, created.body)
    fresh_report = _measured(
        tmp_path, determinations_health=_det_health(AS_OF.isoformat()),
    )
    [fresh_res] = [r for r in fresh_report.results if r.target == "determinations-freshness"]
    assert fresh_res.status == "met"

    closed = alerts.plan(
        fresh_report, CONFIG, [open_issue], NOW, only=["determinations-freshness"],
    )
    assert [(a.kind, a.issue, a.target) for a in closed] == [
        ("comment", 42, "determinations-freshness"),
        ("close", 42, "determinations-freshness"),
    ]
