"""MODEL-246: a public workflow that can read the private data must not leak it.

Actions logs on a public repository are public and any signed-in user can
download an uploaded artifact. A job that holds `MODELSPEC_DATA_TOKEN` (or checks
out `modelspec-data`) therefore never uploads an artifact and never prints data.
"""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from pipeline.data_source import DATA_PATHS

ROOT = Path(__file__).resolve().parent.parent


def workflow_paths(directory):
    return sorted(p for p in directory.iterdir() if p.suffix in {".yml", ".yaml"})


WORKFLOWS = workflow_paths(ROOT / ".github/workflows")
MARKERS = ("MODELSPEC_DATA", "turbobeest/modelspec-data")
# A shell line that prints file content or a diff.
PRINTS = re.compile(
    r"\b(cat|head|tail|less|more|echo|printf|git\s+(?:-C\s+\S+\s+)?(diff|show|log|blame)|python(?:3)?\s+-c|jq|grep|ls|diff|tee|sed|awk|find|base64)\b|::(notice|warning|error)::"
)
DATA_WORDS = tuple(p.split("/")[-1] if "." in p else p for p in DATA_PATHS) + ("modelspec-data",)


def _reaches_data(job: dict, workflow: dict | None = None) -> bool:
    text = yaml.safe_dump({"job": job, "env": (workflow or {}).get("env", {})})
    return (
        any(m in text for m in MARKERS)
        or job.get("secrets") == "inherit"
        or any(
            "modelspec-data" in str(step.get("with", {}))
            for step in job.get("steps", [])
            if "checkout" in step.get("uses", "")
        )
    )


def _expanded_reaches(job, workflow, root, seen=frozenset()):
    if _reaches_data(job, workflow):
        return True
    for item in [job, *job.get("steps", [])]:
        uses = str(item.get("uses", ""))
        if not uses.startswith("./") or uses in seen:
            continue
        path = root / uses[2:]
        if path.is_dir():
            path = next(
                (path / name for name in ("action.yml", "action.yaml") if (path / name).is_file()),
                path,
            )
        if not path.is_file():
            return True
        doc = yaml.safe_load(path.read_text())
        children = (
            doc.get("jobs", {}).values()
            if "jobs" in doc
            else [{"steps": doc.get("runs", {}).get("steps", [])}]
        )
        if any(_expanded_reaches(child, doc, root, seen | {uses}) for child in children):
            return True
    return False


def _path_variables(job, workflow):
    variables = set()
    env = {**(workflow or {}).get("env", {}), **job.get("env", {})}
    for step in job.get("steps", []):
        env.update(step.get("env", {}))
    for key, value in env.items():
        if any(word in str(value) for word in DATA_WORDS):
            variables.add(key)
    # Collect assignments across all steps, including aliases and GITHUB_ENV.
    scripts = "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
    assignments = re.findall(r"\b([A-Za-z_][A-Za-z_0-9]*)=(.*)", scripts)
    changed = True
    while changed:
        changed = False
        for key, value in assignments:
            if key not in variables and (
                any(word in value for word in DATA_WORDS)
                or any(re.search(r"\$\{?" + re.escape(v) + r"\b", value) for v in variables)
            ):
                variables.add(key)
                changed = True
    return variables, env


def _audited_release_counts_output(job, filename):
    """The sole dynamic private output is the bounded counts CLI's exact writer."""
    if filename != "coverage-slo.yml" or job.get("outputs") != {
        "counts": "${{ steps.counts.outputs.counts }}"
    }:
        return False
    writers = [{key: value for key, value in step.items() if key != "name"}
               for step in job.get("steps", []) if step.get("id") == "counts"]
    return writers == [{
        "id": "counts",
        "env": {"MODELSPEC_DATA_TOKEN": "${{ secrets.MODELSPEC_DATA_TOKEN }}"},
        "run": "python -m scripts.slo release-counts --github-output",
    }]


def leaks(
    job: dict,
    workflow: dict | None = None,
    *,
    filename: str = "",
    root: Path = ROOT,
    inherited: bool = False,
    seen: frozenset[str] = frozenset(),
) -> list[str]:
    """Reject log, artifact and cache channels in any job with private access."""
    # Expand repository-local actions and reusable workflows before deciding access.
    children = []
    for item in [job, *job.get("steps", [])]:
        uses = str(item.get("uses", ""))
        if not uses.startswith("./") or uses in seen:
            continue
        path = root / uses[2:]
        if path.is_dir():
            path = next(
                (path / name for name in ("action.yml", "action.yaml") if (path / name).is_file()),
                path,
            )
        if not path.is_file():
            children.append(({"secrets": "inherit"}, {}))
            continue
        doc = yaml.safe_load(path.read_text())
        if "jobs" in doc:
            children.extend((child, doc) for child in doc["jobs"].values())
        else:
            children.append(({"steps": doc.get("runs", {}).get("steps", [])}, doc))
    reaches = (
        inherited
        or _reaches_data(job, workflow)
        or any(_expanded_reaches(child, doc, root, seen) for child, doc in children)
    )
    variables, env = _path_variables(job, workflow)
    inherited_env = {**env, **{key: "modelspec-data" for key in variables}}
    problems = []
    for child, doc in children:
        problems.extend(
            leaks(
                child,
                {**doc, "env": {**inherited_env, **doc.get("env", {})}},
                filename=filename,
                root=root,
                inherited=reaches,
                seen=seen | {str(item.get("uses", "")) for item in [job, *job.get("steps", [])]},
            )
        )
    if not reaches:
        return problems
    if job.get("uses") and job.get("secrets") == "inherit":
        problems.append("delegates private secrets through an inherited reusable workflow")
    if job.get("uses") and not str(job["uses"]).startswith("./"):
        problems.append("delegates private access to an unaudited external workflow")
    for output, value in job.get("outputs", {}).items():
        # Expressions can carry arbitrary rows regardless of the output's name.
        if (not isinstance(value, (bool, int, float)) and str(value) not in {"true", "false"}
                and not _audited_release_counts_output(job, filename)):
            problems.append("exports an unaudited job output from private access")
    for step in job.get("steps", []):
        uses = str(step.get("uses", ""))
        if "upload-artifact" in uses or "upload-pages-artifact" in uses:
            problems.append(f"uploads an artifact ({step.get('name', 'unnamed step')})")
        if "cache" in uses.lower() or step.get("with", {}).get("cache"):
            problems.append("saves a cache in a job with private access")
        if "create-pull-request" in uses and filename != "data-lag.yml":
            problems.append("opens a public data pull request")
        for line in str(step.get("run", "")).splitlines():
            if re.search(r"\bgit\s+(?:-C\s+\S+\s+)?push\b", line) and filename != "data-lag.yml":
                problems.append("pushes private data to the public repository")
            if "GITHUB_STEP_SUMMARY" in line:
                problems.append("writes a public job summary")
            traces = re.search(r"\bset\s+-[a-zA-Z]*x|\bset\s+-o\s+xtrace", line)
            references = any(word in line for word in DATA_WORDS) or any(
                re.search(r"\$\{?" + re.escape(v) + r"\b", line) for v in variables
            )
            if traces or (PRINTS.search(line) and references):
                # Report the step, never the potentially sensitive command itself.
                problems.append(f"prints data ({step.get('name', 'unnamed step')})")
    return problems


def _jobs():
    actions = sorted(
        p for p in (ROOT / ".github/actions").rglob("action.*") if p.suffix in {".yaml", ".yml"}
    )
    for path in [*WORKFLOWS, *actions]:
        doc = yaml.safe_load(path.read_text())
        jobs = doc.get("jobs") or {
            "composite": {"steps": doc.get("runs", {}).get("steps", []), "env": doc.get("env", {})}
        }
        for name, job in jobs.items():
            yield pytest.param(job, doc, path.name, id=f"{path.name}:{name}")


@pytest.mark.parametrize("job,workflow,filename", list(_jobs()))
def test_a_job_that_reaches_the_private_data_does_not_leak_it(job, workflow, filename):
    assert leaks(job, workflow, filename=filename) == []


def test_the_guard_catches_an_artifact_upload():
    job = {
        "steps": [
            {
                "uses": "actions/checkout@v4",
                "with": {
                    "repository": "turbobeest/modelspec-data",
                    "token": "${{ secrets.MODELSPEC_DATA_TOKEN }}",
                },
            },
            {"name": "keep", "uses": "actions/upload-artifact@v4", "with": {"path": "dist"}},
        ]
    }
    assert any("uploads an artifact" in p for p in leaks(job))


def test_the_guard_catches_printed_data():
    job = {
        "steps": [
            {
                "uses": "actions/checkout@v4",
                "with": {"token": "${{ secrets.MODELSPEC_DATA_TOKEN }}"},
            },
            {"run": "cat modelspec-data/models/a.md\necho done"},
        ]
    }
    assert len(leaks(job)) == 1


def test_a_job_that_never_touches_the_data_is_left_alone():
    job = {"steps": [{"uses": "actions/upload-artifact@v4"}, {"run": "cat models/a.md"}]}
    assert leaks(job) == []


@pytest.mark.parametrize(
    "uses", ["actions/cache@v4", "actions/cache/save@v4", "actions/upload-pages-artifact@v3"]
)
def test_guard_rejects_all_storage_channels(uses):
    assert leaks({"env": {"KEY": "${{ secrets.MODELSPEC_DATA_OTHER }}"}, "steps": [{"uses": uses}]})


def test_workflow_environment_reaches_every_job():
    assert leaks(
        {"steps": [{"uses": "actions/upload-artifact@v4"}]},
        {"env": {"KEY": "${{ secrets.MODELSPEC_DATA_READ_ONLY }}"}},
    )


def test_reusable_workflow_inheriting_secrets_reaches_data():
    assert leaks({"uses": "./.github/workflows/build.yml", "secrets": "inherit"})
    assert leaks({"secrets": "inherit", "steps": [{"uses": "actions/cache@v4"}]})


@pytest.mark.parametrize(
    "command",
    [
        "python -c 'print(open(\"models/a.md\").read())'",
        "jq . offerings/a.yaml",
        "grep x verification/log.jsonl",
        "ls models",
        "diff models/a.md models/b.md",
        "set -x",
        "set -eux",
        "set -o xtrace",
        "tee measurements/out",
        'DATA=models/a.md\nALIAS=$DATA\ncat "$ALIAS"',
        'echo "DATA=models/a.md" >> "$GITHUB_ENV"\nhead "${DATA}"',
    ],
)
def test_guard_rejects_additional_print_commands(command):
    assert leaks(
        {"env": {"KEY": "${{ secrets.MODELSPEC_DATA_TOKEN }}"}, "steps": [{"run": command}]}
    )


def test_guard_follows_environment_path_variables():
    assert leaks(
        {
            "env": {"KEY": "${{ secrets.MODELSPEC_DATA_TOKEN }}", "PRIVATE": "modelspec-data"},
            "steps": [{"run": 'ls "$PRIVATE"'}],
        }
    )


@pytest.mark.parametrize(
    "name",
    [
        "daily-research",
        "leaderboard-refresh",
        "price-reread",
        "speed-probe",
        "release-signals",
        "curation-benchmarks",
    ],
)
def test_public_writer_workflows_do_not_exist_in_public_workflows(name):
    assert not (WORKFLOWS[0].parent / (name + ".yml")).exists()
    assert (ROOT / ".github" / "private-writers" / (name + ".yml")).is_file()


def test_public_watchers_dispatch_private_workflows_with_only_dispatch_credentials():
    root = WORKFLOWS[0].parent
    expected_with = {
        "client-id": "${{ vars.MODELSPEC_DATA_DISPATCH_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.MODELSPEC_DATA_DISPATCH_APP_PRIVATE_KEY }}",
        "owner": "turbobeest",
        "repositories": "modelspec-data",
        "permission-actions": "write",
        "permission-metadata": "read",
    }
    for name, job_name in (
        ("release-watch", "dispatch"),
        ("curation-gate", "dispatch"),
        ("release-signals-gate", "pending"),
    ):
        text = (root / (name + ".yml")).read_text()
        workflow = yaml.safe_load(text)
        job = workflow["jobs"][job_name]
        job_steps = job["steps"]
        token_indices = [
            i for i, step in enumerate(job_steps)
            if str(step.get("uses", "")).startswith("actions/create-github-app-token@")
        ]
        assert len(token_indices) == 1, name
        token_step = job_steps[token_indices[0]]
        assert token_step["id"] == "dispatch-token", name
        assert token_step["uses"] == (
            "actions/create-github-app-token@1b10c78c7865c340bc4f6099eb2f838309f1e8c3"
        ), name
        assert token_step["with"] == expected_with, name
        if name == "release-signals-gate":
            assert token_step["if"] == "steps.pending.outputs.count != '0'"
            assert "steps.pending.outputs.count != '0'" in text
        elif name == "curation-gate":
            assert job["if"] == "needs.gate.outputs.run == 'true'"
        elif name == "release-watch":
            assert "needs.watch.outputs.discoveries != '0'" in job["if"]
            assert "vars.DATA_SPLIT_ENABLED == 'true'" in job["if"]
            assert "vars.SIGNALS_ENABLED == 'true'" in job["if"]
        assert all(
            not str(step.get("uses", "")).startswith("actions/upload-artifact")
            for step in job_steps
        ), name
        dispatch_indices = [
            i for i, step in enumerate(job_steps)
            if "gh workflow run" in step.get("run", "")
        ]
        assert len(dispatch_indices) == 1, name
        assert token_indices[0] < dispatch_indices[0], name
        dispatch_step = job_steps[dispatch_indices[0]]
        assert dispatch_step["env"]["GH_TOKEN"] == "${{ steps.dispatch-token.outputs.token }}", name
        assert "--repo turbobeest/modelspec-data --ref main" in dispatch_step["run"], name
        assert "MODELSPEC_DATA_DISPATCH_TOKEN" not in text, name


@pytest.mark.parametrize("body", [
    "{}", '{"error":{"message":"private-fixture-content"}}', "null",
    '{"signals":null,"rechecks":null}', '{"signals":{},"rechecks":{}}',
    '{"signals":[],"rechecks":null}', '{"signals":null,"rechecks":[]}',
    '"private-fixture-content"', "[]", "42", "true", "", "{",
    '{"signals":[],"rechecks":[]}\n{"signals":[],"rechecks":[]}',
])
def test_pending_gate_rejects_malformed_response_without_publishing_body(tmp_path, body):
    import os
    import subprocess

    workflow = yaml.safe_load((ROOT / ".github/workflows/release-signals-gate.yml").read_text())
    step = workflow["jobs"]["pending"]["steps"][0]
    source = step["run"][step["run"].index("count=$(jq "):]
    (tmp_path / "pending.json").write_text(body)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-e", "-c", source], cwd=tmp_path, capture_output=True, text=True,
        env=os.environ | {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output)},
    )
    assert result.returncode != 0, "malformed pending response must fail the step"
    assert not output.exists()
    assert result.stderr
    assert not result.stdout
    assert "private-fixture-content" not in result.stderr


@pytest.mark.parametrize(
    "uses",
    [
        "actions/cache/restore@v4",
        "third-party/python-cache@v1",
        "peter-evans/create-pull-request@v7",
    ],
)
def test_guard_rejects_cache_restores_and_public_data_prs(uses):
    assert leaks({"env": {"REPO": "turbobeest/modelspec-data"}, "steps": [{"uses": uses}]})


@pytest.mark.parametrize(
    "command",
    [
        "git push origin HEAD",
        "sed -n 1p models/a.md",
        "awk '{print}' models/a.md",
        "find models",
        "base64 offerings/a.yaml",
        'echo done >> "$GITHUB_STEP_SUMMARY"',
    ],
)
def test_guard_rejects_more_publication_channels(command):
    assert leaks(
        {"env": {"KEY": "${{ secrets.MODELSPEC_DATA_TOKEN }}"}, "steps": [{"run": command}]}
    )


@pytest.mark.parametrize(
    "access",
    [
        "git clone https://github.com/turbobeest/modelspec-data",
        "gh api repos/turbobeest/modelspec-data/actions/artifacts",
        "${{ vars.PRIVATE_REPO }} turbobeest/modelspec-data",
    ],
)
def test_any_private_repository_reference_marks_access(access):
    assert leaks({"steps": [{"run": access}, {"uses": "actions/upload-artifact@v4"}]})


def test_guard_checks_local_composites_and_yaml_callees(tmp_path):
    actions = tmp_path / ".github/actions/read"
    actions.mkdir(parents=True)
    (actions / "action.yaml").write_text(
        "runs:\n  using: composite\n  steps:\n  - run: cat models/a.md\n    shell: bash\n"
    )
    workflow = tmp_path / ".github/workflows/read.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  read:\n    env:\n      KEY: '${{ secrets.MODELSPEC_DATA_TOKEN }}'\n"
        "    steps:\n    - uses: ./.github/actions/read\n"
    )
    assert leaks({"uses": "./.github/workflows/read.yaml"}, root=tmp_path)
    assert workflow in workflow_paths(workflow.parent)


def test_guard_rejects_data_job_outputs_and_only_lag_can_publish():
    job = {
        "env": {"KEY": "${{ secrets.MODELSPEC_DATA_TOKEN }}"},
        "outputs": {"rows": "${{ steps.read.outputs.rows }}"},
    }
    assert leaks(job)
    writer = {
        "env": job["env"],
        "steps": [{"uses": "peter-evans/create-pull-request@v7"}, {"run": "git push"}],
    }
    assert leaks(writer)
    assert leaks(writer, filename="data-lag.yml") == []


def _release_counts_job():
    return {
        "outputs": {"counts": "${{ steps.counts.outputs.counts }}"},
        "steps": [{
            "id": "counts",
            "env": {"MODELSPEC_DATA_TOKEN": "${{ secrets.MODELSPEC_DATA_TOKEN }}"},
            "run": "python -m scripts.slo release-counts --github-output",
        }],
    }


def test_guard_allows_only_the_audited_release_counts_output():
    job = _release_counts_job()
    assert leaks(job, filename="coverage-slo.yml") == []
    assert leaks(job, filename="another-workflow.yml") == [
        "exports an unaudited job output from private access"]


@pytest.mark.parametrize("command", [
    "python -m scripts.slo release-counts --github-output; echo secret",
    "python -m scripts.slo release-counts --github-output\necho secret",
    "python -m scripts.slo release-counts --github-output --from-env",
    "python -m scripts.slo report --out report",
])
def test_guard_rejects_unaudited_release_counts_writers(command):
    job = _release_counts_job()
    job["steps"][0]["run"] = command
    assert "exports an unaudited job output from private access" in leaks(
        job, filename="coverage-slo.yml")


@pytest.mark.parametrize("change", ["expression", "extra-output", "working-directory",
                                   "duplicate-writer", "environment"])
def test_guard_rejects_release_counts_output_changes(change):
    job = _release_counts_job()
    if change == "expression":
        job["outputs"]["counts"] = "${{ steps.counts.outputs.rows }}"
    elif change == "extra-output":
        job["outputs"]["rows"] = "${{ steps.counts.outputs.rows }}"
    elif change == "working-directory":
        job["steps"][0]["working-directory"] = "modelspec-data"
    elif change == "duplicate-writer":
        job["steps"].append(deepcopy(job["steps"][0]))
    else:
        job["steps"][0]["env"]["PYTHONPATH"] = "modelspec-data"
    assert "exports an unaudited job output from private access" in leaks(
        job, filename="coverage-slo.yml")


@pytest.mark.parametrize("step", [
    {"uses": "actions/upload-artifact@v4", "with": {"path": "report"}},
    {"uses": "actions/cache@v4"},
    {"run": 'echo done >> "$GITHUB_STEP_SUMMARY"'},
    {"run": "cat modelspec-data/report.json"},
])
def test_audited_release_counts_output_does_not_allow_other_publication(step):
    job = _release_counts_job()
    job["steps"].append(step)
    assert leaks(job, filename="coverage-slo.yml")


def test_dispatch_job_holds_no_code_or_install_step():
    workflow = yaml.safe_load((ROOT / ".github/workflows/curation-gate.yml").read_text())
    assert "vars.DATA_SPLIT_ENABLED" in workflow["jobs"]["gate"]["if"]
    dispatch = workflow["jobs"]["dispatch"]
    assert all(
        "checkout" not in step.get("uses", "") and "pip install" not in step.get("run", "")
        for step in dispatch["steps"]
    )


def test_composite_inherits_data_path_variables(tmp_path):
    action = tmp_path / ".github/actions/read"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n  - run: cat $PRIVATE_PATH\n    shell: bash\n"
    )
    job = {
        "env": {"MODELSPEC_DATA_DIR": "modelspec-data", "PRIVATE_PATH": "models/a.md"},
        "steps": [{"uses": "./.github/actions/read"}],
    }
    assert leaks(job, root=tmp_path)


def test_guard_follows_nested_private_access_back_to_the_caller(tmp_path):
    actions = tmp_path / ".github/actions"
    for name in ("outer", "inner"):
        (actions / name).mkdir(parents=True)
    (actions / "outer/action.yaml").write_text(
        "runs:\n  using: composite\n  steps:\n  - uses: ./.github/actions/inner\n"
    )
    (actions / "inner/action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n"
        "  - run: gh api repos/turbobeest/modelspec-data/actions/runs\n    shell: bash\n"
    )
    job = {"steps": [{"uses": "./.github/actions/outer"}, {"uses": "actions/upload-artifact@v4"}]}
    assert any("uploads an artifact" in problem for problem in leaks(job, root=tmp_path))
