"""Regression checks for the CI failure gates.

The opt-in probe is the reproducible proof that the pytest check can fail:

    MODELSPEC_CI_FAILURE_PROBE=1 .venv/bin/python -m pytest -q \
        tests/test_ci_workflows.py -k ci_failure_probe

That command must exit non-zero. The environment variable is unset during the
normal suite, so the repository never contains a permanently failing test.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _mutable_action_references(workflow: dict) -> list[str]:
    import re

    mutable = []
    for job in workflow["jobs"].values():
        for item in [job, *job.get("steps", [])]:
            uses = item.get("uses", "")
            if uses and not uses.startswith("./") and not re.fullmatch(r"[^@]+@[0-9a-fA-F]{40}", uses):
                mutable.append(uses)
    return mutable


def test_external_workflow_actions_use_full_commit_references() -> None:
    import yaml

    failures = []
    for path in sorted(WORKFLOWS.iterdir()):
        if path.suffix not in {".yml", ".yaml"}:
            continue
        workflow = yaml.safe_load(path.read_text())
        failures.extend(f"{path.name}: {uses}" for uses in _mutable_action_references(workflow))
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("uses,mutable", [
    ("./.github/actions/local", False),
    ("./.github/workflows/reusable.yml", False),
    ("owner/action@" + "a" * 40, False),
    ("owner/repo/.github/workflows/reusable.yml@" + "b" * 40, False),
    ("owner/action@v4", True), ("owner/action@main", True),
    ("owner/action@" + "a" * 39, True), ("owner/action@" + "a" * 41, True),
])
@pytest.mark.parametrize("location", ["job", "step"])
def test_action_reference_guard_accepts_local_actions_and_full_commits(uses, mutable, location):
    job = {"uses": uses} if location == "job" else {"steps": [{"uses": uses}]}
    assert _mutable_action_references({"jobs": {"fixture": job}}) == ([uses] if mutable else [])


def test_ci_failure_probe() -> None:
    """Fail only when the documented probe explicitly requests it."""
    if os.environ.get("MODELSPEC_CI_FAILURE_PROBE") == "1":
        pytest.fail("intentional CI failure probe")


def _on_block(workflow_text: str) -> str:
    """The GitHub `on:` mapping, which is what decides whether a check reports."""
    after_on = workflow_text.split("\non:", 1)[1]
    return after_on.split("\njobs:", 1)[0]


def test_pytest_workflow_runs_the_test_command_without_masking_it() -> None:
    workflow = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")

    assert "python -m pytest -q -n ${{ matrix.workers }} --dist loadfile" in workflow
    assert "continue-on-error" not in workflow
    assert "|| true" not in workflow
    assert "2>/dev/null" not in workflow


def test_pytest_workflow_validates_every_github_workflow() -> None:
    workflow = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")

    assert "rhysd/actionlint:1.7.7" in workflow
    assert "-shellcheck=" in workflow
    assert " -color" in workflow


def test_required_check_job_names_match_branch_protection() -> None:
    """Main requires these exact check names (GitHub Actions app 15368)."""
    test_workflow = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
    deploy_workflow = (WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8")
    assert "    name: Run pytest\n" in test_workflow
    assert "    name: Build both sites\n" in deploy_workflow


def test_a_merge_to_main_never_cancels_an_in_flight_production_deploy() -> None:
    """MODEL-677. Rapid merges queue behind a running deploy; PR builds still supersede."""
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8"))
    concurrency = workflow["concurrency"]
    assert concurrency["group"] == "deploy-sites-${{ github.ref }}"
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert all("concurrency" not in job for job in workflow["jobs"].values()), (
        "a job-level concurrency group could cancel the deploy job on its own")


def test_site_build_requires_both_human_gate_browser_variants() -> None:
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    browser = jobs["decide-browser"]
    assert browser["strategy"]["matrix"]["human_gate"] == ["false", "true"]
    assert browser["env"]["VITE_HUMAN_GATE_ENABLED"] == "${{ matrix.human_gate }}"
    assert browser["strategy"]["matrix"]["visit_gate"] == ["false", "true"]
    assert browser["env"]["VITE_VISIT_GATE_ENABLED"] == "${{ matrix.visit_gate }}"
    assert browser["env"]["VITE_TURNSTILE_SITE_KEY"]
    assert "playwright test --config=playwright.corpus.config.ts" in yaml.safe_dump(browser)
    test_step = next(step for step in browser["steps"]
                     if step.get("name") == "Test the built page with the Worker disabled and enabled")
    assert test_step["env"]["MODELSPEC_CORPUS_REQUIRED"] == "1"
    assert "npx vitest run" in test_step["run"]
    build = jobs["build"]
    assert build["needs"] == "decide-browser"
    assert build["if"] == "always()"
    gate = build["steps"][0]
    assert gate["env"]["BROWSER_RESULT"] == "${{ needs.decide-browser.result }}"
    assert gate["run"] == 'test "$BROWSER_RESULT" = success'
    production = next(step for step in build["steps"] if step.get("name") == "Build the decide app")
    assert production["env"]["VITE_HUMAN_GATE_ENABLED"] == "${{ vars.HUMAN_GATE_ENABLED || 'false' }}"
    assert production["env"]["VITE_VISIT_GATE_ENABLED"] == "${{ vars.VISIT_GATE_ENABLED || 'false' }}"
    assert production["env"]["VITE_TURNSTILE_SITE_KEY"] == "${{ vars.TURNSTILE_SITE_KEY }}"
    assert jobs["deploy"]["needs"] == "build"


def test_pytest_aggregator_preserves_the_required_check_contract() -> None:
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    required = jobs["required-pytest"]
    assert [job.get("name") for job in jobs.values()].count("Run pytest") == 1
    assert required["name"] == "Run pytest"
    assert required["needs"] == ["pytest-shards", "pytest-perf-and-collection", "package-smoke"]
    assert required["if"] == "always()"
    assert "pip install" not in yaml.safe_dump(required)
    gate = required["steps"][0]
    assert gate["name"] == "Require pytest jobs to succeed"
    assert gate["if"] == "always()"
    assert gate["env"]["SHARD_RESULT"] == "${{ needs.pytest-shards.result }}"
    assert gate["env"]["PERF_RESULT"] == \
        "${{ needs.pytest-perf-and-collection.result }}"
    assert gate["env"]["PACKAGE_RESULT"] == "${{ needs.package-smoke.result }}"
    assert 'test "$SHARD_RESULT" = success' in gate["run"]
    assert 'test "$PERF_RESULT" = success' in gate["run"]
    assert 'test "$PACKAGE_RESULT" = success' in gate["run"]


def test_pytest_matrix_matches_the_file_splitter() -> None:
    import yaml

    from scripts.pytest_shards import DEFAULT_SHARD_COUNT

    workflow_text = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    matrix = workflow["jobs"]["pytest-shards"]["strategy"]["matrix"]["include"]
    assert DEFAULT_SHARD_COUNT == 8
    assert len(matrix) == DEFAULT_SHARD_COUNT
    assert [entry["index"] for entry in matrix] == list(range(DEFAULT_SHARD_COUNT))
    assert [entry["label"] for entry in matrix] == [f"{i}/{DEFAULT_SHARD_COUNT}"
                                                     for i in range(1, DEFAULT_SHARD_COUNT + 1)]
    assert [entry["workers"] for entry in matrix] == [0, 0, 0, 0, "auto", "auto", "auto", "auto"]
    assert f"--shard-count {DEFAULT_SHARD_COUNT}" in workflow_text
    assert "--shard-index ${{ matrix.index }}" in workflow_text
    assert '--isolate tests/test_private_serving.py' in workflow_text
    assert '--isolate tests/test_social_cards.py' in workflow_text
    assert '--isolate tests/test_agent_ready.py' in workflow_text
    assert '--isolate tests/test_landing.py' in workflow_text
    assert 'pytest -q -n ${{ matrix.workers }} --dist loadfile' in workflow_text
    assert '--no-loadscope-reorder -m "not perf"' in workflow_text
    assert '--durations=25' in workflow_text
    assert "--junitxml=shard-${{ matrix.index }}-junit.xml" in workflow_text
    shard_steps = workflow["jobs"]["pytest-shards"]["steps"]
    timing_upload = next(step for step in shard_steps
                         if step.get("name") == "Upload test timings")
    assert timing_upload["if"] == "always()"
    assert timing_upload["with"]["name"] == "pytest-shard-${{ matrix.index }}-junit"
    assert timing_upload["with"]["path"] == "shard-${{ matrix.index }}-junit.xml"
    assert (REPO_ROOT / "tests" / "shard_durations.json").is_file()


def test_timing_tests_run_serially_exactly_once() -> None:
    import yaml

    workflow_text = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    perf_job = workflow["jobs"]["pytest-perf-and-collection"]
    perf_command = "python -m pytest -q -p no:xdist -m perf"
    assert workflow_text.count("name: Run timing tests serially") == 1
    assert workflow_text.count(perf_command) == 1
    assert any(step.get("run") == perf_command for step in perf_job["steps"])


@pytest.mark.parametrize("marker,status", [("perf", 0), ("not perf", 5)])
def test_wall_clock_cases_are_collected_only_by_the_serial_perf_job(marker: str, status: int) -> None:
    import subprocess
    import sys

    nodes = [
        "tests/test_decide_worker.py::test_explain_none_p95_is_under_200_ms",
        "tests/test_decide_worker.py::test_fresh_snapshot_load_and_first_domain_decision_stay_under_budget",
        "tests/test_decision_summary.py::test_a_huge_tie_and_objective_keep_the_leaderboard_item_bounded_and_fast",
        "tests/test_speed_harness.py::test_the_live_transport_measures_a_stream_of_known_timing",
    ]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "-p", "no:xdist", "-m", marker, *nodes],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    assert result.returncode == status, result.stdout + result.stderr
    collected = [line for line in result.stdout.splitlines() if line.startswith("tests/")]
    expected = nodes[:3] + [f"{nodes[3]}[{api}]" for api in ("anthropic", "openai", "gemini")]
    assert collected == (expected if marker == "perf" else [])


def test_workflow_shard_selection_covers_the_suite_once() -> None:
    import shlex
    import subprocess
    import sys

    import yaml

    from scripts.pytest_shards import test_files

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["pytest-shards"]
    selection = next(step["run"] for step in job["steps"]
                     if step.get("name") == "Select test files and collect node ids")
    command = selection.split(" > shard-files.txt", 1)[0].replace("\\\n", "")
    shards = []
    for entry in job["strategy"]["matrix"]["include"]:
        argv = shlex.split(command.replace("${{ matrix.index }}", str(entry["index"])))
        completed = subprocess.run(
            [sys.executable, *argv[1:]], cwd=REPO_ROOT, capture_output=True, text=True,
        )
        assert completed.returncode == 0, completed.stderr
        shards.append(completed.stdout.splitlines())
    assert shards[:4] == [[f"tests/test_{name}.py"] for name in (
        "private_serving", "social_cards", "agent_ready", "landing",
    )]
    assigned = [path for shard in shards for path in shard]
    assert len(assigned) == len(set(assigned))
    assert set(assigned) == {path.relative_to(REPO_ROOT).as_posix() for path in test_files(REPO_ROOT)}


def test_shard_timings_cover_the_current_suite_and_browser_modules() -> None:
    from scripts.pytest_shards import DEFAULT_DURATIONS_PATH, load_durations, test_files

    durations = load_durations(REPO_ROOT / DEFAULT_DURATIONS_PATH)
    discovered = {path.relative_to(REPO_ROOT).as_posix() for path in test_files(REPO_ROOT)}
    measured = discovered & durations.keys()
    assert len(measured) >= 0.95 * len(discovered), (
        f"only {len(measured)}/{len(discovered)} test modules have measured timings"
    )
    browser_modules = {
        "tests/test_rendered_interactions.py",
        "tests/test_landing.py",
        "tests/test_social_cards.py",
    }
    assert all(durations.get(path, 0) > 0 for path in browser_modules), (
        "all browser modules need measured timings for shard balancing"
    )


def test_worker_aware_8_shard_balance_stays_within_target() -> None:
    """MODEL-613: predicted slowest/median wall-clock ratio stays <= 1.20 on 4-vCPU runners."""
    import shlex
    import statistics

    from scripts.pytest_shards import (
        DEFAULT_DURATIONS_PATH,
        file_weights,
        load_durations,
        partition_files,
        test_files,
    )

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["pytest-shards"]
    matrix = job["strategy"]["matrix"]["include"]
    selection = next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Select test files and collect node ids"
    )
    command = selection.split(" > shard-files.txt", 1)[0].replace("\\\n", "")
    tokens = shlex.split(command)
    isolated: list[Path] = []
    for index, token in enumerate(tokens):
        if token == "--isolate":
            isolated.append(REPO_ROOT / tokens[index + 1])

    files = test_files(REPO_ROOT)
    durations = load_durations(REPO_ROOT / DEFAULT_DURATIONS_PATH)
    discovered = {path.relative_to(REPO_ROOT).as_posix() for path in files}
    assert discovered <= durations.keys(), (
        f"missing shard durations for: {sorted(discovered - durations.keys())}"
    )

    weights = file_weights(files, REPO_ROOT, durations)
    shards = partition_files(
        files, len(matrix), root=REPO_ROOT, durations=durations, isolated_files=isolated,
    )
    runner_vcpus = 4
    wall_times = []
    for entry, shard in zip(matrix, shards, strict=True):
        workers = runner_vcpus if entry["workers"] == "auto" else max(1, int(entry["workers"]))
        wall_times.append(sum(weights[path] for path in shard) / workers)

    ratio = max(wall_times) / statistics.median(wall_times)
    assert ratio <= 1.20, (
        f"8-shard predicted slowest/median wall ratio {ratio:.3f} exceeds 1.20 "
        f"(wall_times={[round(t, 2) for t in wall_times]})"
    )


def test_legacy_falkordb_scripts_import_cleanly_without_falkordb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MODEL-686: legacy graph scripts do not import falkordb at module import time."""
    import importlib
    import sys

    monkeypatch.setitem(sys.modules, "falkordb", None)
    for module_name in ("scripts.ingest_all", "scripts.compute_competition"):
        sys.modules.pop(module_name, None)
        module = importlib.import_module(module_name)
        with pytest.raises(RuntimeError, match="legacy-graph"):
            module._connect_falkordb()


def test_pytest_shards_have_a_bounded_job_timeout() -> None:
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    timeout = workflow["jobs"]["pytest-shards"].get("timeout-minutes")
    assert timeout == 80, (
        "pytest shards must stop at the adopted 80-minute cap"
    )


@pytest.mark.parametrize("files, python_browser, node_browser, app", [
    (["tests/test_ci_workflows.py"], False, False, False),
    (["tests/test_rendered_interactions.py"], True, False, False),
    (["tests/test_landing.py"], False, True, True),
    (["tests/test_social_cards.py"], False, True, False),
    (["tests/test_rendered_interactions.py", "tests/test_landing.py"], True, True, True),
], ids=["no-browser", "python", "landing", "social-cards", "both"])
def test_browser_dependencies_follow_the_selected_shard_files(
    tmp_path: Path, files: list[str], python_browser: bool, node_browser: bool, app: bool,
) -> None:
    import json
    import subprocess
    import sys

    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["pytest-shards"]["steps"]
    selector = next((step for step in steps if step.get("id") == "browsers"), None)
    assert selector is not None, "the shard must select browser dependencies before installing them"
    (tmp_path / "shard-files.txt").write_text("\n".join(files) + "\n", encoding="utf-8")
    (tmp_path / "web").mkdir()
    lockfile = (REPO_ROOT / "web" / "package-lock.json").read_text(encoding="utf-8")
    (tmp_path / "web" / "package-lock.json").write_text(lockfile, encoding="utf-8")
    output = tmp_path / "github-output.txt"
    completed = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", selector["run"]],
        cwd=tmp_path, env={
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        },
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert output.is_file(), "browser selection did not publish its results"
    selected = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert selected["python"] == str(python_browser).lower()
    assert selected["node"] == str(node_browser).lower()
    assert selected["app"] == str(app).lower()
    expected_version = json.loads(lockfile)["packages"]["node_modules/playwright"]["version"]
    assert selected["node-version"] == expected_version


def test_only_landing_browser_tests_build_the_react_app() -> None:
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "test.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["pytest-shards"]["steps"]
    builds = [step for step in steps if "npm run build" in step.get("run", "")]
    assert len(builds) == 1
    assert builds[0]["if"] == "steps.browsers.outputs.app == 'true'"
    installs = [step for step in steps if "npm ci" in step.get("run", "")]
    assert len(installs) == 1
    assert installs[0]["if"] == "steps.browsers.outputs.node == 'true'"
    assert "playwright install --with-deps chromium" in installs[0]["run"]


def test_file_splitter_uses_pytest_default_patterns_from_the_repo_root(tmp_path: Path) -> None:
    from scripts.pytest_shards import test_files

    expected = {
        tmp_path / "tests" / "feature_test.py",
        tmp_path / "integration" / "test_feature.py",
    }
    for path in expected:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    assert set(test_files(tmp_path)) == expected


def test_file_splitter_excludes_pytest_ignored_directories(tmp_path: Path) -> None:
    from scripts.pytest_shards import test_files

    included = tmp_path / "test_included.py"
    included.write_text("", encoding="utf-8")
    for directory in (tmp_path / "node_modules", tmp_path / ".venv"):
        directory.mkdir()
        (directory / "test_excluded.py").write_text("", encoding="utf-8")
    virtualenv = tmp_path / "custom-environment"
    virtualenv.mkdir()
    (virtualenv / "pyvenv.cfg").write_text("", encoding="utf-8")
    (virtualenv / "test_excluded.py").write_text("", encoding="utf-8")

    assert test_files(tmp_path) == [included]


def test_file_splitter_matches_default_collection_with_cache_ignore(tmp_path: Path) -> None:
    import subprocess
    import sys

    from scripts.pytest_shards import test_files

    (tmp_path / "conftest.py").write_text((REPO_ROOT / "conftest.py").read_text())
    expected = [
        "benchmarks/_census/cache-copy/test_neighbor.py::test_owned",
        "benchmarks/_census/test_census.py::test_owned",
        "integration/test_feature.py::test_owned",
        "test_real.py::test_owned",
    ]
    for node_id in expected:
        path = tmp_path / node_id.split("::")[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_owned(): pass\n")
    ignored = tmp_path / "benchmarks/_census/cache/upstream/test_downloaded.py"
    ignored.parent.mkdir(parents=True)
    ignored.write_text('raise RuntimeError("downloaded tests must remain ignored")\n')
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    selected = [path.relative_to(tmp_path).as_posix() for path in test_files(tmp_path)]

    for files in ([], selected):
        proc = subprocess.run(command + files, cwd=tmp_path, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert sorted(line for line in proc.stdout.splitlines() if "::" in line) == expected
    assert selected == [node_id.split("::")[0] for node_id in expected]


@pytest.mark.parametrize("testpath", [
    "benchmarks/_census/cache",
    "benchmarks/_census/cache/upstream",
    "benchmarks/_census/cache/upstream/test_downloaded.py",
])
def test_file_splitter_excludes_cache_from_configured_testpaths(tmp_path: Path, testpath: str) -> None:
    from scripts.pytest_shards import test_files

    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["' + testpath + '", "integration"]\n'
    )
    ignored = tmp_path / "benchmarks/_census/cache/upstream/test_downloaded.py"
    ignored.parent.mkdir(parents=True)
    ignored.write_text('raise RuntimeError("downloaded tests must remain ignored")\n')
    included = tmp_path / "integration/test_owned.py"
    included.parent.mkdir()
    included.write_text("def test_owned(): pass\n")

    assert test_files(tmp_path) == [included]


def test_file_splitter_honors_pyproject_discovery_options(tmp_path: Path) -> None:
    from scripts.pytest_shards import test_files

    (tmp_path / "pyproject.toml").write_text(
        """[tool.pytest.ini_options]
python_files = ["checks/check_*.py"]
testpaths = ["checks"]
norecursedirs = ["generated"]
""",
        encoding="utf-8",
    )
    expected = tmp_path / "checks" / "check_feature.py"
    expected.parent.mkdir()
    expected.write_text("", encoding="utf-8")
    (tmp_path / "test_outside.py").write_text("", encoding="utf-8")
    generated = tmp_path / "checks" / "generated"
    generated.mkdir()
    (generated / "check_excluded.py").write_text("", encoding="utf-8")

    assert test_files(tmp_path) == [expected]


def test_policy_shape_collection_does_not_parse_catalogue(monkeypatch) -> None:
    import importlib.util

    import schema.card
    import yaml

    def unexpected_parse(*args, **kwargs):
        raise AssertionError("catalogue parsed while importing test definitions")

    monkeypatch.setattr(yaml, "safe_load", unexpected_parse)
    spec = importlib.util.spec_from_file_location(
        "policy_shape_collection_probe", REPO_ROOT / "tests/test_policy_shape.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def test_file_splitter_assigns_discovered_set_once(tmp_path: Path) -> None:
    from scripts.pytest_shards import DEFAULT_SHARD_COUNT, partition_files, test_files

    files = []
    for relative in ("test_one.py", "suite/two_test.py", "suite/test_three.py"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")
        files.append(path)

    discovered = test_files(tmp_path)
    assigned = [
        path
        for shard in partition_files(discovered, DEFAULT_SHARD_COUNT)
        for path in shard
    ]
    assert len(assigned) == len(set(assigned))
    assert set(assigned) == set(discovered) == set(files)


def test_duration_lpt_beats_size_packing(tmp_path: Path) -> None:
    from scripts.pytest_shards import partition_files

    durations_by_size = [8.0, 1.0, 7.0, 2.0, 6.0, 3.0]
    files = []
    durations = {}
    for index, (size, duration) in enumerate(
        zip(range(60, 0, -10), durations_by_size, strict=True)
    ):
        path = tmp_path / f"test_{index}.py"
        path.write_text("x" * size, encoding="utf-8")
        files.append(path)
        durations[path.name] = duration

    duration_shards = partition_files(files, 2, root=tmp_path, durations=durations)
    size_shards = partition_files(
        files,
        2,
        root=tmp_path,
        durations={path.name: float(path.stat().st_size) for path in files},
    )

    def longest(shards: list[list[Path]]) -> float:
        return max(sum(durations[path.name] for path in shard) for shard in shards)

    assert longest(duration_shards) == 14.0
    assert longest(size_shards) == 16.0


def test_file_missing_from_durations_is_still_assigned(tmp_path: Path) -> None:
    from scripts.pytest_shards import partition_files

    known = tmp_path / "test_known.py"
    unknown = tmp_path / "test_new.py"
    known.write_text("known", encoding="utf-8")
    unknown.write_text("new", encoding="utf-8")

    assigned = partition_files(
        [known, unknown], 2, root=tmp_path, durations={known.name: 2.0}
    )

    assert {path for shard in assigned for path in shard} == {known, unknown}


def test_shard_files_start_with_the_longest_measured_module(tmp_path: Path) -> None:
    from scripts.pytest_shards import partition_files

    files = [tmp_path / name for name in ("test_a.py", "test_b.py", "test_c.py")]
    for path in files:
        path.write_text("", encoding="utf-8")
    durations = {"test_a.py": 1.0, "test_b.py": 10.0, "test_c.py": 4.0}

    assert partition_files(files, 1, root=tmp_path, durations=durations) == [
        [files[1], files[2], files[0]]
    ]


def test_expensive_modules_get_dedicated_shards_without_losing_other_files(tmp_path: Path) -> None:
    from scripts.pytest_shards import partition_files

    files = [tmp_path / f"test_{index}.py" for index in range(5)]
    for path in files:
        path.write_text("", encoding="utf-8")
    durations = {path.name: seconds for path, seconds in zip(files, (30, 20, 9, 5, 4))}
    shards = partition_files(
        files, 4, root=tmp_path, durations=durations, isolated_files=files[:2],
    )

    assert shards == [[files[0]], [files[1]], [files[2]], [files[3], files[4]]]
    assert partition_files(
        reversed(files), 4, root=tmp_path, durations=durations, isolated_files=files[:2],
    ) == shards


@pytest.mark.parametrize("isolated, count", [([0, 0], 3), ([3], 3), ([0, 1], 2)])
def test_invalid_isolated_shards_fail_instead_of_dropping_tests(tmp_path: Path, isolated, count) -> None:
    from scripts.pytest_shards import partition_files

    files = [tmp_path / f"test_{index}.py" for index in range(3)]
    for path in files:
        path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        partition_files(
            files, count, root=tmp_path,
            isolated_files=[tmp_path / f"test_{index}.py" for index in isolated],
        )


def test_junit_refresh_sums_testcases_by_file(tmp_path: Path) -> None:
    from scripts.refresh_shard_durations import durations_from_junit

    test_file = tmp_path / "tests" / "test_feature.py"
    test_file.parent.mkdir()
    test_file.write_text("", encoding="utf-8")
    xml_file = tmp_path / "shard.xml"
    xml_file.write_text(
        """<testsuites><testsuite>
<testcase classname="tests.test_feature" name="test_one" time="1.25" />
<testcase classname="tests.test_feature.TestGroup" name="test_two" time="2.5" />
</testsuite></testsuites>
""",
        encoding="utf-8",
    )

    assert durations_from_junit([xml_file], tmp_path) == {
        "tests/test_feature.py": 3.75
    }


def test_junit_refresh_averages_runs_and_keeps_unmeasured_weights(tmp_path: Path) -> None:
    from scripts.refresh_shard_durations import durations_from_junit, refreshed_durations

    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        (tests / name).write_text("", encoding="utf-8")
    runs = []
    for index, (a_time, b_time) in enumerate(((2.0, 1.0), (4.0, None))):
        cases = f'<testcase classname="tests.test_a" name="t" time="{a_time}" />'
        if b_time is not None:
            cases += f'<testcase classname="tests.test_b" name="t" time="{b_time}" />'
        xml_file = tmp_path / f"run-{index}.xml"
        xml_file.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
        runs.append(xml_file)

    measured = durations_from_junit(runs, tmp_path)
    assert measured == {"tests/test_a.py": 3.0, "tests/test_b.py": 1.0}
    previous = {"tests/test_a.py": 9.0, "tests/test_c.py": 5.0, "tests/test_gone.py": 7.0}
    assert refreshed_durations(measured, previous, tmp_path) == {
        "tests/test_a.py": 3.0, "tests/test_b.py": 1.0, "tests/test_c.py": 5.0,
    }


def test_required_workflows_run_on_every_pull_request() -> None:
    """A path filter on a required job leaves the check pending and deadlocks merge."""
    for name in ("test.yml", "deploy-sites.yml"):
        on_block = _on_block((WORKFLOWS / name).read_text(encoding="utf-8"))
        assert "pull_request:" in on_block, f"{name} is not triggered by pull_request"
        assert "paths:" not in on_block, f"{name} still filters pull_request by path"


def test_site_build_guards_pages_limits_before_deploy() -> None:
    workflow = (WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8")
    assert "size +25M" in workflow
    assert "20000" in workflow
    assert "if: github.ref == 'refs/heads/main' && github.event_name != 'pull_request'" in workflow


@pytest.mark.parametrize("builder_status", [42, 0], ids=["failed", "successful"])
def test_site_build_preserves_builder_status_and_summary(tmp_path: Path, builder_status: int) -> None:
    import subprocess

    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "deploy-sites.yml").read_text())
    step = next(s for s in workflow["jobs"]["build"]["steps"] if s.get("name") == "Build")
    summary = tmp_path / "summary.md"
    builder = (
        'python() { mkdir -p dist/modelspec dist/benchgraph; '
        f"printf '%s\\n' '{{\"built\": true}}'; return {builder_status}; }}\n"
    )
    result = subprocess.run(
        ["bash", "-e", "-c", builder + step["run"]], cwd=tmp_path,
        env=os.environ | {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_EVENT_NAME": "pull_request"},
        capture_output=True, text=True,
    )
    assert result.returncode == builder_status, result.stdout + result.stderr
    assert (tmp_path / "summary.json").read_text() == '{"built": true}\n'
    if builder_status:
        assert not summary.exists()
    else:
        assert '```json\n{"built": true}\n```' in summary.read_text()
        assert "modelspec.dev:" in summary.read_text()
        assert "benchgraph.dev:" in summary.read_text()


def test_validation_workflow_checks_status_and_report_shape() -> None:
    workflow = (WORKFLOWS / "validate-cards.yml").read_text(encoding="utf-8")
    masked_validator = (
        "python scripts/validate_pr.py > validation_output.json "
        "2>validation_stderr.txt || true"
    )

    assert masked_validator not in workflow
    assert "validation_status=$?" in workflow
    assert 'VALIDATOR_STATUS="$validation_status"' in workflow
    assert 'required = {' in workflow
    assert 'report.get("mode") != "pr"' in workflow
    assert "data.get('invalid',0)" not in workflow
    assert "continue-on-error" not in workflow
    assert "2>/dev/null" not in workflow


@pytest.mark.parametrize("case,validator_status,passed", [
    ("incomplete", 42, False), ("incomplete", 0, False),
    ("valid", 42, False), ("valid", 0, True), ("empty", 0, True),
    ("invalid", 1, False), ("regression", 1, False),
    ("bad-json", 42, False), ("null", 42, False), ("bad-results", 42, False),
    ("null-row", 42, False), ("bad-fields", 42, False),
    ("bad-error", 42, False), ("bad-regression", 42, False),
    ("incomplete-row", 0, False), ("bad-fields", 0, False),
    ("bad-error", 0, False), ("bad-regression", 0, False),
])
@pytest.mark.parametrize("existing_comment", [False, True], ids=["create", "update"])
def test_validation_comment_agrees_with_gate_and_renders_tables(
    tmp_path: Path, case: str, validator_status: int, passed: bool, existing_comment: bool,
) -> None:
    import json
    import shlex
    import subprocess
    import sys

    import yaml

    data = {
        "mode": "pr", "total": 1, "valid": 1, "invalid": 0, "new_cards": 0,
        "results": [{"status": "valid", "model_id": "fixture/model", "completeness": 90,
                     "completeness_delta": 5, "fields_added": ["model.context"]}],
        "regression_errors": [], "labels": [], "total_fields_added": 1,
    }
    if case == "empty":
        data.update(total=0, valid=0, results=[])
    elif case in {"invalid", "bad-error"}:
        data.update(valid=0, invalid=1, results=[{
            "status": "invalid", "file": "fixture.md", "error": "Invalid fixture",
        }])
        if case == "bad-error":
            data["results"][0]["error"] = 42
    elif case in {"regression", "bad-regression"}:
        data["regression_errors"] = [{"file": "old.md", "error": "Regression fixture"}]
        if case == "bad-regression":
            data["regression_errors"][0]["error"] = 42
    elif case == "bad-results":
        data["results"] = {}
    elif case == "null-row":
        data["results"] = [None]
    elif case == "incomplete-row":
        data["results"] = [{"status": "valid"}]
    elif case == "bad-fields":
        data["results"][0]["fields_added"] = [42]
    elif case == "incomplete":
        data = {}
    elif case == "null":
        data = None
    (tmp_path / "fixture.json").write_text("{" if case == "bad-json" else json.dumps(data))
    workflow = yaml.safe_load((WORKFLOWS / "validate-cards.yml").read_text())
    steps = {s.get("name"): s for s in workflow["jobs"]["validate"]["steps"]}
    stub = (
        'python() { if [ "$1" = scripts/validate_pr.py ]; then cat fixture.json; '
        f'return {validator_status}; else {shlex.quote(sys.executable)} "$@"; fi; }}\n'
    )
    output = tmp_path / "output"
    validated = subprocess.run(
        ["bash", "-e", "-c", stub + steps["Run validation"]["run"]], cwd=tmp_path,
        capture_output=True, text=True, env=os.environ | {"GITHUB_OUTPUT": str(output)},
    )
    assert validated.returncode == 0, validated.stderr
    assert f"passed={str(passed).lower()}" in output.read_text()
    comment = steps["Build and post PR comment"]
    script = '''const posted = [];
const github = {rest: {issues: {
  listComments: async () => ({data: process.env.EXISTING_COMMENT === 'true'
    ? [{id: 7, user: {type: 'Bot'}, body: '## ModelSpec Card Validation'}] : []}),
  createComment: async item => posted.push({method: 'create', ...item}),
  updateComment: async item => posted.push({method: 'update', ...item}),
}}};
const context = {repo: {owner: 'fixture', repo: 'fixture'}, issue: {number: 1}};
(async () => {
''' + comment["with"]["script"] + '''
process.stdout.write(JSON.stringify(posted));
})().catch(e => {console.error(e); process.exit(1);});
'''
    rendered = subprocess.run(
        ["node", "-e", script], cwd=tmp_path, capture_output=True, text=True,
        env=os.environ | {"VALIDATION_PASSED": str(passed).lower(),
                          "EXISTING_COMMENT": str(existing_comment).lower()},
    )
    assert rendered.returncode == 0, rendered.stderr
    posts = json.loads(rendered.stdout)
    assert len(posts) == 1
    assert posts[0]["method"] == ("update" if existing_comment else "create")
    body = posts[0]["body"]
    assert ("All cards valid" in body) is passed
    if not passed:
        assert "fail" in body.lower() or "have errors" in body
        gate = steps["Fail if validation errors"]
        assert gate["if"] == "steps.validate.outputs.passed == 'false'"
        failed = subprocess.run(["bash", "-e", "-c", gate["run"]], cwd=tmp_path,
                                capture_output=True, text=True)
        assert failed.returncode == 1
    if case in {"valid", "invalid", "regression"}:
        assert "| Card | Completeness | Fields Added | Status |" in body
    if case == "valid":
        assert "| fixture/model | 90% (+5%) | context |" in body
    if case == "invalid":
        assert "Invalid fixture" in body
    if case == "regression":
        assert "Regression fixture" in body
    assert comment.get("env", {}).get("VALIDATION_PASSED") == "${{ steps.validate.outputs.passed }}"


# Audited: accuracy-nightly.yml, the two `gh issue list ... 2>/dev/null) || fail` lines
# in the private sink step. Stderr is discarded so nothing private reaches the public
# log; a failure still fails the step through `|| fail`.
def test_workflow_failure_masking_is_explicitly_audited() -> None:
    """Every failed validation step must gate CI."""
    unexpected: list[str] = []
    import yaml
    for workflow_path in sorted(WORKFLOWS.glob("*.yml")):
        doc = yaml.safe_load(workflow_path.read_text())
        for job_name, job in doc.get("jobs", {}).items():
            assert not job.get("continue-on-error"), (workflow_path.name, job_name)
            for step in job.get("steps", []):
                assert not step.get("continue-on-error"), (workflow_path.name, job_name, step.get("id"))
        for line_number, line in enumerate(
            workflow_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if "2>/dev/null" in line and not (
                workflow_path.name == "accuracy-nightly.yml"
                and line.rstrip().endswith("2>/dev/null) || fail")
                and "--label accuracy-nightly" in "\n".join(
                    workflow_path.read_text(encoding="utf-8").splitlines()[line_number - 3:line_number]
                )
            ):
                unexpected.append(f"{workflow_path.name}:{line_number}: {line.strip()}")
            if "|| true" in line:
                unexpected.append(f"{workflow_path.name}:{line_number}: {line.strip()}")

    assert not unexpected, "unexpected workflow failure masking:\n" + "\n".join(unexpected)


# ── the rank API deploy (MODEL-68) ───────────────────────────────────────────
#
# The scar these pin is MODEL-9's: three changes shipped without their
# container-side code ever running, because the smoke test could not tell a new
# deployment from an old instance still answering. A deploy gate that cannot
# fail is worse than no gate, so what is asserted here is that this one can.

RANK_API = WORKFLOWS / "rank-api.yml"


def test_the_rank_worker_deploys_only_from_main() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    assert "    name: Deploy the rank Worker\n" in workflow
    assert ("if: github.event_name == 'push' && github.ref == 'refs/heads/main'"
            in workflow), "the deploy job is not fenced to pushes on main"


def test_staging_rank_worker_deploy_is_manual_and_targets_only_staging() -> None:
    import yaml

    workflow = yaml.safe_load(RANK_API.read_text(encoding="utf-8"))
    staging = workflow["jobs"]["deploy-staging"]
    assert staging["if"] == "github.event_name == 'workflow_dispatch' && (vars.DATA_SPLIT_ENABLED != 'true' || github.ref == 'refs/heads/main')"
    assert staging["needs"] == "bundle"
    staging_text = yaml.safe_dump(staging)
    assert "vendor.py" in staging_text
    assert "uv sync --project api/worker --frozen" in staging_text
    assert "pywrangler deploy --env staging" in staging_text

    production_text = yaml.safe_dump(workflow["jobs"]["deploy"])
    assert "--env staging" not in production_text


def test_deploy_secrets_are_not_in_scope_on_a_pull_request() -> None:
    """The bundle job runs on every PR and must never see a credential."""
    import yaml

    workflow = yaml.safe_load(RANK_API.read_text(encoding="utf-8"))
    bundle = workflow["jobs"]["bundle"]
    assert "secrets." not in yaml.safe_dump(bundle), "the PR job references a secret"
    deploy_env = workflow["jobs"]["deploy"]["env"]
    assert deploy_env["CLOUDFLARE_API_TOKEN"] == \
        "${{ secrets.CLOUDFLARE_API_MODELSPEC_TOKEN }}", (
        "the rank Worker must use its own token, not the Pages or graph one")


def test_the_bundle_is_proven_to_build_on_every_pull_request() -> None:
    """A Python Worker that does not bundle should fail on the PR, not on main."""
    workflow = RANK_API.read_text(encoding="utf-8")
    assert "deploy --dry-run" in workflow
    assert "python -m pytest -q tests/test_rank_worker.py" in workflow
    assert "vendor.py --check" in workflow


def test_the_worker_bundle_resolves_python_dependencies() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    assert "astral-sh/setup-uv@" in workflow
    assert "uv sync --project api/worker --frozen" in workflow
    assert "uv run --project . pywrangler deploy --dry-run" in workflow


def test_deploy_syncs_the_snapshot_verification_secret() -> None:
    import yaml

    workflow = yaml.safe_load(RANK_API.read_text(encoding="utf-8"))
    bundle = workflow["jobs"]["bundle"]
    deploy = workflow["jobs"]["deploy"]
    assert "secrets.MODELSPEC_SNAPSHOT_KEY" not in yaml.safe_dump(bundle)
    assert workflow["jobs"]["memory"]["env"]["MODELSPEC_SNAPSHOT_KEY"] == "model247-ci-fixture-key"
    assert deploy["env"]["MODELSPEC_SNAPSHOT_KEY"] == \
        "${{ secrets.MODELSPEC_SNAPSHOT_KEY }}"
    deploy_text = yaml.safe_dump(deploy)
    assert "pywrangler secret put MODELSPEC_SNAPSHOT_KEY" in deploy_text
    sync = next(step["run"] for step in deploy["steps"]
                if step.get("name") == "Sync the decision snapshot verification key")
    missing_key = sync.split("else", 1)[0]
    assert "::warning::" in missing_key
    assert "exit 1" not in missing_key


def test_deploy_accepts_a_decision_or_the_documented_no_snapshot_response() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    decide = workflow.index("probe /v1/decide")
    openapi = workflow.rindex("python3 api/worker/openapi.py --probe")
    assert decide < openapi
    between = workflow[decide:openapi]
    assert 'snapshot=$(field snapshot)' in between
    assert 'error=$(field error)' in between
    assert '[ "$status" = 503 ] && [ "$error" = "no_snapshot" ]' in between
    assert "signed decision snapshot was not ready" not in between


def test_site_build_only_publishes_a_complete_signed_decision_snapshot() -> None:
    workflow = (WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8")
    assert "github.event_name != 'pull_request' && secrets.MODELSPEC_SNAPSHOT_KEY" in workflow
    assert "--decision-snapshot-if-ready" in workflow
    assert 'if [ "$GITHUB_EVENT_NAME" != "pull_request" ]' in workflow
    assert "::error::MODELSPEC_SNAPSHOT_KEY is not configured" not in workflow


def test_site_build_reads_the_ed25519_private_key_from_the_repo_secret() -> None:
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8"))
    build = workflow["jobs"]["build"]
    step = next(row for row in build["steps"] if row.get("name") == "Build")

    assert step["env"]["MODELSPEC_SNAPSHOT_ED25519_KEY"] == (
        "${{ github.event_name != 'pull_request' && "
        "secrets.MODELSPEC_SNAPSHOT_ED25519_KEY || '' }}"
    )
    install = next(row for row in build["steps"] if row.get("name") == "Install dependencies")
    assert "cryptography" in install["run"]


def test_rank_smoke_failure_rolls_back_before_the_job_fails() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    assert "wrangler rollback --message" in workflow
    assert "fail_rank()" in workflow
    rank_checks = workflow[
        workflow.index("# 3. A ranking") : workflow.index("# 7. The policy-check endpoint")
    ]
    assert rank_checks.count("fail_rank ") >= 5


def test_the_smoke_test_asserts_the_deployed_version_is_the_one_answering() -> None:
    """`build_commit` alone cannot catch a stale instance; `service_commit` can."""
    workflow = RANK_API.read_text(encoding="utf-8")
    assert 'BUILD_COMMIT:${GITHUB_SHA}' in workflow, "the deploy does not stamp a version"
    assert 'commit=$(field service_commit)' in workflow
    assert '[ "$commit" = "${GITHUB_SHA}" ]' in workflow
    assert "never rolled onto" in workflow, "there is no named failure for a stale script"


def test_the_smoke_test_fails_loudly_rather_than_passing_silently() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    import yaml
    jobs = yaml.safe_load(workflow)["jobs"]
    for name in ("deploy", "deploy-staging"):
        assert not any(step.get("continue-on-error") for step in jobs[name]["steps"])
    assert "|| true" not in workflow
    assert "2>/dev/null" not in workflow
    # `fail` annotates with ::error::, prints the body and exits non-zero. Each
    # distinct way the deploy can be wrong has to reach it with its own message.
    assert "::error::" in workflow, "failures are not annotated for the run log"
    assert workflow.count('fail "') >= 5, (
        "too few named failure cases; a smoke test that can only fail one way "
        "hides the others")
    assert "exit 1" in workflow
    # The script is invoked through `$checker`, so what is pinned is that each
    # shape of answer is still checked by the reviewable file rather than by an
    # assertion buried in the shell.
    assert 'checker=".github/scripts/check_rank_response.py"' in workflow
    for mode in ("ranked", "no-match", "not-found"):
        assert f'python3 "$checker" {mode} body.json' in workflow, \
            f"the {mode} response is no longer checked"


def test_the_smoke_test_checks_the_documented_no_match_code() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    assert '[ "$status" != 422 ]' in workflow, "the 422 contract is not exercised live"
    assert '[ "$status" != 400 ]' in workflow, "a refused request is not exercised live"


def test_the_response_checker_rejects_an_empty_ranking() -> None:
    """The check that makes the smoke test worth running, run here too."""
    import importlib.util

    path = REPO_ROOT / ".github" / "scripts" / "check_rank_response.py"
    spec = importlib.util.spec_from_file_location("check_rank_response", path)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)

    good = {
        "build": {"commit": "abc", "export_schema_version": "3.0"},
        "service_commit": "def",
        "policy": {"min_benchmark_coverage": 0.50, "min_benchmark_count": 2},
        "result": [{"model_id": "m", "score": 1.0, "rank": 1, "cost_input": None,
                    "evidence_basis": "mixed"}],
    }
    assert checker.check_ranked(good) == []
    assert checker.check_ranked({**good, "result": []}), "an empty ranking passed"
    assert checker.check_ranked(
        {**good, "policy": {"min_benchmark_coverage": 0.25, "min_benchmark_count": 2}}), \
        "a changed floor passed"
    assert checker.check_ranked(
        {**good, "result": [{**good["result"][0], "evidence_basis": "excellent"}]}), \
        "an invented evidence_basis passed"
    assert checker.check_no_match({**good, "result": []}), "a 422 with no reason passed"


# ── the smoke test must survive a body it cannot parse ───────────────────────
#
# MODEL-68's deploy of e0265a5 went red on a Worker that was live and correct.
# The workflow read every response with an inline `json.loads`, the first thing
# it read was Cloudflare's `error code: 522` page — the route had been published
# 100 ms earlier and had not reached the edge — and the traceback under GitHub's
# default `bash -e` killed the step before the retry loop got a second turn. A
# gate that goes red on a healthy deploy is spent the same way a gate that
# cannot go red at all is: nobody reads the next one.

CHECKER = REPO_ROOT / ".github" / "scripts" / "check_rank_response.py"

#: What Cloudflare serves for a proxied host whose request matched no route.
CLOUDFLARE_522 = b"error code: 522"


def _checker():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_rank_response", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("body", [
    CLOUDFLARE_522,
    b"",
    b"   \n",
    b"<!DOCTYPE html><html><head><title>522</title></head></html>",
    b'{"service_commit": "abc"',          # truncated mid-document
    b"\xff\xfe not utf-8 at all",
    b'"a bare string"',
    b"[1, 2, 3]",
])
def test_no_response_body_can_make_the_smoke_test_raise(body: bytes, tmp_path: Path) -> None:
    """Every one of these is a thing a live host really answers."""
    checker = _checker()
    path = tmp_path / "body.json"
    path.write_bytes(body)

    parsed, raw, problem = checker.read_body(str(path))
    assert raw == body
    # A line for the run log, whatever it read, with no newline to truncate it.
    line = checker.describe("/v1/health", "522", raw, problem)
    assert "\n" not in line
    assert "HTTP 522" in line and "path /v1/health" in line


def test_a_missing_body_file_is_described_rather_than_raised(tmp_path: Path) -> None:
    checker = _checker()
    _, raw, problem = checker.read_body(str(tmp_path / "never-written.json"))
    assert problem and raw == b""
    assert "\n" not in checker.describe("/", "000", raw, problem)


def test_reading_a_field_from_an_unparseable_body_exits_zero(tmp_path: Path) -> None:
    """The poll loop reads this inside `x=$(...)`, where non-zero aborts the step."""
    import subprocess
    import sys

    path = tmp_path / "body.json"
    path.write_bytes(CLOUDFLARE_522)
    done = subprocess.run(
        [sys.executable, str(CHECKER), "field", "service_commit", str(path)],
        capture_output=True, text=True, check=False)
    assert done.returncode == 0, "an unreadable body aborted the field read"
    assert done.stdout.strip() == "", "a 522 page yielded a service_commit"
    assert "522" in done.stderr, "the run log is not told why the field is empty"


def test_an_unreadable_checked_response_is_annotated_not_traced(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "body.json"
    path.write_bytes(CLOUDFLARE_522)
    done = subprocess.run(
        [sys.executable, str(CHECKER), "ranked", str(path), "/v1/rank", "522"],
        capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "Traceback" not in done.stdout + done.stderr
    assert done.stdout.startswith("::error::")
    # Status, requested path and the first bytes: enough to diagnose without
    # opening Cloudflare, and no full URL that could carry a query string.
    assert "HTTP 522" in done.stdout
    assert "path /v1/rank" in done.stdout
    assert "error code: 522" in done.stdout
    assert "https://" not in done.stdout


def test_a_failing_assertion_says_which_one_and_what_it_got(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "body.json"
    path.write_text('{"build": {"commit": "abc", "export_schema_version": "3.0"},'
                    ' "service_commit": "def", "result": [],'
                    ' "policy": {"min_benchmark_coverage": 0.5,'
                    ' "min_benchmark_count": 2}}', encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(CHECKER), "ranked", str(path), "/v1/rank", "200"],
        capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "no rows" in done.stdout, "the failing assertion is not named"
    assert "HTTP 200" in done.stdout and "path /v1/rank" in done.stdout


def test_the_smoke_test_parses_no_response_body_of_its_own() -> None:
    """The parse lives in the reviewable, unit-tested script or nowhere."""
    workflow = RANK_API.read_text(encoding="utf-8")
    assert "json.loads" not in workflow, "a body is parsed inline again"
    assert "python3 -c" not in workflow, "a body is parsed inline again"
    assert 'python3 "$checker"' in workflow


def test_every_path_the_smoke_test_probes_is_one_the_route_serves() -> None:
    """A check aimed outside the route tests Cloudflare, not the Worker."""
    import re

    workflow = RANK_API.read_text(encoding="utf-8")
    probed = set(re.findall(r"^\s*probe (\S+)", workflow, re.MULTILINE))
    assert probed >= {"/", "/v1/health", "/v1/rank"}, f"too few paths probed: {probed}"

    pattern = _route_pattern()
    prefix = pattern.split("*", 1)[0].split("/", 1)[1] if "/" in pattern else ""
    for path in probed:
        assert path.lstrip("/").startswith(prefix), (
            f"the smoke test probes {path}, which the route {pattern!r} does not serve")


# ── the bare root answers, rather than 522-ing like an outage ────────────────

WRANGLER = REPO_ROOT / "api" / "worker" / "wrangler.jsonc"
WORKER_ENTRY = REPO_ROOT / "api" / "worker" / "src" / "entry.py"


def _route_pattern() -> str:
    import re

    match = re.search(r'"pattern"\s*:\s*"([^"]+)"', WRANGLER.read_text(encoding="utf-8"))
    assert match, "the Worker declares no route"
    return match.group(1)


def test_the_route_covers_the_whole_host_including_the_bare_root() -> None:
    """`api.modelspec.dev/` has no origin behind it; only the Worker can answer it."""
    assert _route_pattern() == "api.modelspec.dev/*", (
        "a narrower route leaves every path outside it answering 522, which is "
        "indistinguishable from the endpoint being down")


def test_the_worker_answers_an_unknown_path_itself() -> None:
    source = WORKER_ENTRY.read_text(encoding="utf-8")
    assert "HTTP_NOT_FOUND" in source, "unknown paths are not answered here"
    assert "ACCEPTED_ENDPOINTS = (" in source
    # Membership rather than the literal tuple: an endpoint added to the Worker
    # has to be added here too, but adding one must not fail this test for the
    # endpoints that were already right.
    for endpoint in _checker().ACCEPTED_ENDPOINTS:
        assert f'"{endpoint}"' in source, (
            f"a 404 that does not name {endpoint} is a dead end")


def test_the_worker_refuses_a_verb_on_every_endpoint_it_serves() -> None:
    """`/v1/health` answered PUT and DELETE with a 200 until this was pinned."""
    source = WORKER_ENTRY.read_text(encoding="utf-8")
    assert 'method not in ("GET", "HEAD")' in source, "/v1/health takes any verb"
    assert 'if method != "POST":' in source, "/v1/rank takes any verb"
    assert source.count("_method_not_allowed(") >= 3, (
        "not every endpoint routes its refusal through the shared 405")

    workflow = RANK_API.read_text(encoding="utf-8")
    assert '[ "$status" != 405 ]' in workflow, "no verb is refused live"


def test_the_smoke_test_exercises_the_documented_root() -> None:
    workflow = RANK_API.read_text(encoding="utf-8")
    assert '[ "$status" != 404 ]' in workflow, "the root is not exercised live"
    assert 'python3 "$checker" not-found body.json' in workflow


def test_the_not_found_check_demands_the_versioned_paths() -> None:
    checker = _checker()
    good = {"service_commit": "abc", "result": [],
            "error": {"code": "not_found", "message": "no endpoint at /",
                      "accepted": list(checker.ACCEPTED_ENDPOINTS)}}
    assert checker.check_not_found(good) == []
    assert checker.check_not_found({**good, "error": {**good["error"], "accepted": []}}), \
        "a 404 naming no endpoint passed"
    assert checker.check_not_found({**good, "service_commit": ""}), \
        "a 404 that does not say which version answered passed"
    assert checker.check_not_found({**good, "result": [{"model_id": "m"}]}), \
        "a 404 carrying rows passed"


def test_site_artifact_keeps_hidden_files() -> None:
    """upload-artifact >= 4.4 drops dotfiles unless told otherwise. The built
    sites carry /.well-known/ (api-catalog, mcp.json, agent-skills), so the
    artifact that carries dist/ to the deploy job must include hidden files,
    or those discovery documents 404 in production (MODEL-94)."""
    import yaml

    workflow = yaml.safe_load((WORKFLOWS / "deploy-sites.yml").read_text(encoding="utf-8"))
    uploads = [step["with"] for step in workflow["jobs"]["build"]["steps"]
               if step.get("uses", "").startswith("actions/upload-artifact@")]
    sites = next(upload for upload in uploads if upload["name"] == "sites")
    assert sites["path"] == "dist"
    assert sites["include-hidden-files"] is True


def test_deploys_use_the_production_environment() -> None:
    import yaml

    for name in ("rank-api.yml", "mcp.yml", "deploy-sites.yml"):
        workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
        assert workflow["jobs"]["deploy"]["environment"] == "production", name
        assert workflow[True]["workflow_dispatch"] == {}, name


# ── MODEL-690: a data merge redeploys the Worker through repository_dispatch ──

PRIVATE_WRITERS = REPO_ROOT / ".github" / "private-writers"
NOTIFIER = PRIVATE_WRITERS / "notify-engine-deploy.yml"
DATA_MERGED = "data-merged"
EVENTS = ("push", "pull_request", "workflow_dispatch", "schedule", "repository_dispatch")


def _yaml(path: Path) -> dict:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(document: dict) -> dict:
    return document.get("on", document.get(True))  # PyYAML reads a bare `on` as True


def _expression(condition: str, *, event: str, split: bool, ref: str = "refs/heads/main") -> bool:
    """Evaluate the small GitHub expression subset rank-api.yml uses for its job conditions."""
    import re

    text = condition.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    names = {"github.event_name": repr(event), "github.ref": repr(ref),
             "vars.DATA_SPLIT_ENABLED": repr("true" if split else "")}
    for name, value in names.items():
        text = text.replace(name, value)
    text = text.replace("&&", " and ").replace("||", " or ")
    leftover = re.sub(r"'[^']*'|\band\b|\bor\b|==|!=|[()\s]", "", text)
    assert leftover == "", f"unsupported expression parts: {leftover!r}"
    return bool(eval(text, {"__builtins__": {}}, {}))  # noqa: S307 - literals and operators only


def test_rank_api_listens_for_data_merged_and_keeps_its_six_hour_safety_net() -> None:
    triggers = _triggers(_yaml(RANK_API))
    assert triggers["repository_dispatch"] == {"types": [DATA_MERGED]}
    assert triggers["schedule"] == [{"cron": "17 */6 * * *"}]
    assert triggers["push"] == {"branches": ["main"]}
    assert "pull_request" in triggers and "workflow_dispatch" in triggers


def test_a_data_merged_dispatch_coalesces_with_main_deploys_and_never_cancels_one() -> None:
    workflow = _yaml(RANK_API)
    # repository_dispatch runs on the default branch, so it shares push's and the cron's group.
    assert workflow["concurrency"] == {
        "group": "rank-api-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert workflow["jobs"]["deploy"]["concurrency"] == {
        "group": "rank-api-deploy", "cancel-in-progress": False,
    }


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("event", EVENTS)
def test_the_deploy_runs_on_a_data_merge_exactly_when_the_cron_would(
    event: str, split: bool,
) -> None:
    jobs = _yaml(RANK_API)["jobs"]
    deploys = _expression(jobs["deploy"]["if"], event=event, split=split)
    bundles = _expression(jobs["bundle"]["if"], event=event, split=split)
    expected = {
        "push": True,
        "pull_request": False,
        "workflow_dispatch": split,
        "schedule": split,
        "repository_dispatch": split,
    }[event]
    assert deploys is expected
    assert bundles is (event not in {"schedule", "repository_dispatch"} or split)
    assert not _expression(jobs["deploy"]["if"], event=event, split=split, ref="refs/heads/other")


@pytest.mark.parametrize("event", ["schedule", "repository_dispatch", "workflow_dispatch", "push"])
def test_a_data_merge_deploy_reads_the_private_data_like_the_cron(event: str) -> None:
    for job_name in ("deploy", "deploy-staging"):
        steps = {step.get("name"): step for step in _yaml(RANK_API)["jobs"][job_name]["steps"]}
        for name in ("Require the private checkout credential", "Read the private data"):
            assert _expression(steps[name]["if"], event=event, split=True), (job_name, name)
            assert not _expression(steps[name]["if"], event=event, split=False), (job_name, name)


def test_rank_api_never_reads_the_dispatch_payload() -> None:
    code = "\n".join(line for line in RANK_API.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))
    assert "client_payload" not in code
    assert "github.event.action" not in code


def test_the_notifier_sends_data_merged_from_private_main_and_nothing_else() -> None:
    workflow = _yaml(NOTIFIER)
    triggers = _triggers(workflow)
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    from pipeline.data_source import DATA_PATHS

    ignored = triggers["push"]["paths-ignore"]
    assert ignored == [".engine-pin", ".github/**", "README.md"]
    assert not any(path == pattern.rstrip("*").rstrip("/") or path.startswith(".github")
                   for path in DATA_PATHS for pattern in ignored), "a data path must always notify"
    assert workflow["permissions"] == {"contents": "read"}
    (job,) = workflow["jobs"].values()
    assert job["permissions"] == {}
    (step,) = job["steps"]
    assert "uses" not in step, "the notifier checks out nothing and runs no action"
    run = step["run"]
    assert 'gh api --method POST "repos/$ENGINE_REPO/dispatches"' in run
    assert f"-f event_type={DATA_MERGED}" in run
    assert step["env"] == {
        "GH_TOKEN": "${{ secrets.MODELSPEC_ENGINE_DISPATCH_TOKEN }}",
        "ENGINE_REPO": "turbobeest/modelspec",
    }
    # A5/P4: nothing of the private repository crosses into a public run.
    text = NOTIFIER.read_text(encoding="utf-8")
    for leak in ("client_payload", "github.sha", "github.event.", "head_commit", "python"):
        assert leak not in text.split("\njobs:", 1)[1], leak
    assert _triggers(_yaml(RANK_API))["repository_dispatch"]["types"] == [DATA_MERGED]


@pytest.mark.parametrize("token", ["", "fine-grained-test-token"])
def test_the_notifier_step_fails_loudly_without_its_token_and_sends_one_call_with_it(
    tmp_path: Path, token: str,
) -> None:
    import shutil
    import subprocess

    if shutil.which("bash") is None:
        pytest.skip("bash is missing")
    (step,) = next(iter(_yaml(NOTIFIER)["jobs"].values()))["steps"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "gh-calls"
    fake = bin_dir / "gh"
    fake.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\n'
        f'printf "%s\\n" "$GH_TOKEN" >> "{calls}"\n'
    )
    fake.chmod(0o755)
    summary = tmp_path / "summary.md"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(summary),
           "GH_TOKEN": token, "ENGINE_REPO": step["env"]["ENGINE_REPO"]}
    completed = subprocess.run(["bash", "-e", "-c", step["run"]], env=env,
                               capture_output=True, text=True, check=False)
    if not token:
        assert completed.returncode == 1
        assert "::error::MODELSPEC_ENGINE_DISPATCH_TOKEN is not set" in completed.stdout
        assert not calls.exists()
    else:
        assert completed.returncode == 0, completed.stderr
        assert calls.read_text().splitlines() == [
            "api --method POST repos/turbobeest/modelspec/dispatches -f event_type=data-merged",
            token,
        ]
        assert "Sent data-merged to turbobeest/modelspec." in summary.read_text()


# ── MODEL-690: the daily research writer's composition, held equal to prepare_data_writer ──

DAILY_RESEARCH = PRIVATE_WRITERS / "daily-research.yml"


def test_daily_research_cannot_use_prepare_data_writer_as_writers_run_the_verified_engine(
) -> None:
    """The constraint that keeps two compositions (MODEL-363): a writer may not copy engine code
    into the data checkout. The recall check alone composes with the script."""
    from tests.test_writer_isolation import isolation_problems

    daily = DAILY_RESEARCH.read_text(encoding="utf-8")
    assert "prepare_data_writer" not in daily
    assert isolation_problems(daily, workflow_file="daily-research.yml") == []
    planted = daily.replace("python -I -m scripts.seed_models_dev --new-only --dry-run",
                            "python -I ../engine/scripts/prepare_data_writer.py", 1)
    assert "prepare_data_writer still runs" in isolation_problems(
        planted, workflow_file="daily-research.yml")
    users = sorted(path.name for path in PRIVATE_WRITERS.glob("*.yml")
                   if "prepare_data_writer" in path.read_text(encoding="utf-8"))
    assert users == ["recall-private.yml"]


def test_daily_research_links_exactly_the_paths_prepare_data_writer_leaves_out(capsys) -> None:
    from pipeline import data_source

    assert data_source.main(["paths"]) == 0
    linked = tuple(capsys.readouterr().out.split())
    assert linked == data_source.DATA_PATHS
    # The script skips a tracked engine file by the same rule the link step mounts by.
    assert all(data_source.is_data_path(path) for path in linked)
    assert all(data_source.is_data_path(path + "/x") for path in linked if "." not in path)
    research = _yaml(DAILY_RESEARCH)["jobs"]["research"]["steps"]
    link = next(step for step in research
                if str(step.get("name", "")).startswith("Link the data paths"))
    assert 'paths="$(python -I engine/pipeline/data_source.py paths)"' in link["run"]


def test_daily_research_scratch_files_are_the_ones_prepare_data_writer_ignores() -> None:
    import re

    from scripts.prepare_data_writer import WRITER_SCRATCH

    steps = _yaml(DAILY_RESEARCH)["jobs"]["research"]["steps"]
    runs = "\n".join(str(step.get("run", "")) for step in steps)
    written = set(re.findall(r"(?<![\w./$-])([a-z][a-z-]*\.(?:txt|json|md))\b", runs))
    assert written == set(WRITER_SCRATCH)
    pr = next(step for step in steps
              if str(step.get("uses", "")).startswith("peter-evans/create-pull-request"))
    assert pr["with"]["add-paths"].split() == ["models/**"], \
        "scratch never reaches the pull request"
    assert "rm -f stale-guides.md" in runs and "rm -f attribution.md" in runs


# ── MODEL-697: Grok Bot signals before release watcher discoveries ──────────

LANE_STEP = "Name the lane of each pending signal"
RELEASE_SIGNALS = REPO_ROOT / ".github" / "private-writers" / "release-signals.yml"
LANE_RUN = (
    'python -I -m scripts.release_signal_lanes "$RUNNER_TEMP/pending.json" '
    '"$RUNNER_TEMP/lanes.json"'
)


def _matrix_ids(tmp_path: Path, name: str, pending: dict, limit: str = "10",
                run: str = "0", lanes: dict[str, str] | None = None) -> list[str]:
    from tests.test_release_signals import _run_pending_matrix

    directory = tmp_path / name
    directory.mkdir()
    parsed = _run_pending_matrix(directory, pending, limit, run, lanes=lanes)
    work = json.loads(parsed["matrix"])["work"]
    assert parsed["count"] == str(len(work))
    return [item["signal_id"] for item in work]


def _run_lane_step(directory: Path, pending: dict) -> dict[str, str]:
    """The pending job's lane step, as the workflow runs it, on this checkout's engine."""
    import subprocess
    import sys

    steps = yaml.safe_load(RELEASE_SIGNALS.read_text(encoding="utf-8"))["jobs"]["pending"]["steps"]
    step = next(item for item in steps if item.get("name") == LANE_STEP)
    assert step["run"].strip() == LANE_RUN
    directory.mkdir()
    (directory / "pending.json").write_text(json.dumps(pending), encoding="utf-8")
    # `-I` would import whichever engine is installed; the workflow installs the pinned one.
    # Here the module runs from this checkout with the same two arguments.
    result = subprocess.run(
        [sys.executable, "-m", "scripts.release_signal_lanes",
         str(directory / "pending.json"), str(directory / "lanes.json")],
        cwd=REPO_ROOT, capture_output=True, text=True,
        env=os.environ | {"PYTHONPATH": str(REPO_ROOT)},
    )
    assert result.returncode == 0, result.stderr
    return json.loads((directory / "lanes.json").read_text(encoding="utf-8"))


def _post(signal_id: str, handle: str, provider: str, day: int) -> dict:
    return {
        "signal_id": signal_id, "model_name": "Orbit 2", "provider": provider,
        "first_seen_url": f"https://x.com/{handle}/status/19000000000000000{day:02d}",
        "timestamp": f"2026-12-{day:02d}T00:00:00Z", "confidence": 0.95,
    }


def test_the_lane_step_runs_on_the_verified_engine_before_the_matrix() -> None:
    steps = yaml.safe_load(RELEASE_SIGNALS.read_text(encoding="utf-8"))["jobs"]["pending"]["steps"]
    names = [step.get("name") for step in steps]
    install = names.index("Install lane dependencies")
    lane = names.index(LANE_STEP)
    matrix = next(index for index, step in enumerate(steps) if step.get("id") == "matrix")
    assert install < lane < matrix
    assert names.index("Check out the pinned public engine") < install
    assert '--slurpfile lanes "$RUNNER_TEMP/lanes.json"' in steps[matrix]["run"]
    assert 'startswith("watch:")' not in steps[matrix]["run"]


def test_an_unlisted_or_mismatched_grok_bot_signal_waits_behind_fast_lane_signals(
    tmp_path: Path,
) -> None:
    # Codex review: only `dispatch(...).lane == "fast"` earns priority. A Grok Bot post from
    # an account not on the watchlist, or from a listed account naming another lab, is
    # standard like a watcher discovery. All three are older, so age alone would run them first.
    unlisted = _post("grok-20261201-unlisted", "orbit_leaks", "OpenAI", 1)
    mismatch = _post("grok-20261202-mismatch", "OpenAI", "Anthropic", 2)
    watch = {**_post("watch:openai-news:orbit-2", "OpenAI", "OpenAI", 3),
             "first_seen_url": "https://openai.com/index/orbit-2/"}
    fast = [_post("grok-20261210-openai", "OpenAI", "OpenAI", 10),
            _post("grok-20261211-anthropic", "AnthropicAI", "Anthropic", 11)]
    pending = {"signals": [unlisted, mismatch, watch, *fast], "rechecks": []}

    lanes = _run_lane_step(tmp_path / "lanes", pending)

    assert lanes == {
        "grok-20261210-openai": "fast", "grok-20261211-anthropic": "fast",
        "grok-20261201-unlisted": "standard", "grok-20261202-mismatch": "standard",
        "watch:openai-news:orbit-2": "standard",
    }
    every = _matrix_ids(tmp_path, "all", pending, lanes=lanes)
    assert every == ["grok-20261210-openai", "grok-20261211-anthropic",
                     "grok-20261201-unlisted", "grok-20261202-mismatch",
                     "watch:openai-news:orbit-2"]
    # Three signal slots: both fast signals, then one standard slot for the oldest.
    scarce = _matrix_ids(tmp_path, "scarce", pending, limit="3", lanes=lanes)
    assert scarce == ["grok-20261210-openai", "grok-20261211-anthropic",
                      "grok-20261201-unlisted"]


def test_the_standard_lane_keeps_one_slot_while_fast_signals_fill_the_rest(
    tmp_path: Path,
) -> None:
    fast = [{"signal_id": f"fast-{index:02d}",
             "timestamp": f"2026-12-{10 + index:02d}T00:00:00Z"} for index in range(12)]
    standard = [{"signal_id": f"standard-{index}",
                 "timestamp": f"2026-11-{1 + index:02d}T00:00:00Z"} for index in range(3)]
    lanes = {row["signal_id"]: "fast" for row in fast} | {
        row["signal_id"]: "standard" for row in standard}

    for run in ("0", "1", "7"):
        ids = _matrix_ids(tmp_path, f"run{run}", {"signals": standard + fast, "rechecks": []},
                          run=run, lanes=lanes)
        assert len(ids) == 10
        assert [item for item in ids if item.startswith("standard-")] == ids[-1:]


def test_an_id_the_lane_file_does_not_name_is_standard(tmp_path: Path) -> None:
    # No lane file entry, whatever the ID looks like: age order, as before lanes existed.
    grok = [{"signal_id": f"grok-2026121{index}-{index}",
             "timestamp": f"2026-12-{10 + index:02d}T00:00:00Z"} for index in range(3)]
    watch = [{"signal_id": f"watch:acme-news:orbit-{index}",
              "timestamp": f"2026-11-{1 + index:02d}T00:00:00Z"} for index in range(3)]

    ids = _matrix_ids(tmp_path, "unnamed", {"signals": grok + watch, "rechecks": []})

    assert ids == [row["signal_id"] for row in watch + grok]


@pytest.mark.parametrize("lane", ["standard", "fast"])
def test_with_one_lane_the_selection_is_unchanged(tmp_path: Path, lane: str) -> None:
    rows = [{"signal_id": f"s-{index:02d}", "timestamp": f"2026-11-{1 + index:02d}T00:00:00Z"}
            for index in range(12)]

    ids = _matrix_ids(tmp_path, lane, {"signals": rows, "rechecks": []}, run="1",
                      lanes={row["signal_id"]: lane for row in rows})

    assert ids == [row["signal_id"] for row in rows[1:11]]
