"""Private writers verify .engine-pin before any engine code runs."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

if shutil.which("bash") is None or shutil.which("git") is None:
    pytest.skip("bash or git is missing", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[1]
WRITERS = ROOT / ".github" / "private-writers"
NAMES = (
    "recall-private",
    "release-signals",
    "price-reread",
    "leaderboard-refresh",
    "daily-research",
    "curation-benchmarks",
    "speed-probe",
    "data-trust-audit",
    "admission-drafter",
    "rendered-reread",
    "workflow-health",
    "model-week",
    "lineup-proposer",
)
ENGINE_JOBS = {
    "recall-private": 1,
    # MODEL-697: the pending job names each signal's lane with the engine; process drafts.
    "release-signals": 2,
    "price-reread": 3,
    "leaderboard-refresh": 1,
    "daily-research": 1,
    "curation-benchmarks": 4,
    "speed-probe": 1,
    "data-trust-audit": 1,
    "admission-drafter": 1,
    "rendered-reread": 1,
    "workflow-health": 1,
    "model-week": 1,
    "lineup-proposer": 1,
}
ENGINE_REPOSITORY = "turbobeest/modelspec"
PIN_REF = "${{ steps.engine_pin.outputs.sha }}"
HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
CONFIRM = "Confirm the engine checkout is the verified pin"
DOWNGRADE = "Refuse an engine pin older than the base branch pin"
DESCEND = "Refuse an engine pin that does not descend from the default branch pin"
#: MODEL-690: writers that run no code at all, so there is no engine to pin. Each is exempt
#: only while ``_runs_no_code`` holds for it; the file name alone exempts nothing.
NO_CODE_WRITERS = frozenset({"notify-engine-deploy.yml"})


class LocalEngine(NamedTuple):
    url: str
    ancestor: str
    tip: str
    side: str


def _document(name: str) -> dict:
    return yaml.safe_load((WRITERS / f"{name}.yml").read_text(encoding="utf-8"))


def _engine_jobs(document: dict) -> list[dict]:
    matched = [
        job
        for job in document["jobs"].values()
        if any(
            (step.get("with") or {}).get("repository") == ENGINE_REPOSITORY
            for step in job.get("steps") or []
        )
    ]
    assert matched
    return matched


def _engine_job(document: dict) -> dict:
    matched = _engine_jobs(document)
    assert len(matched) == 1
    return matched[0]


def _all_steps(document: dict) -> list[dict]:
    steps: list[dict] = []
    for job in document["jobs"].values():
        steps.extend(job.get("steps") or [])
    return steps


def _index(steps: list[dict], predicate) -> int:
    found = [index for index, step in enumerate(steps) if predicate(step)]
    assert len(found) == 1
    return found[0]


def _pin_step(name: str = NAMES[0]) -> dict:
    steps = _engine_job(_document(name))["steps"]
    return steps[_index(steps, lambda step: step.get("id") == "engine_pin")]


def _runs_no_code(document: dict) -> bool:
    """No action of any kind (so no checkout of either repository) and no Python anywhere."""
    for job in (document.get("jobs") or {}).values():
        if "uses" in job:
            return False
        for step in job.get("steps") or []:
            if "uses" in step or re.search(r"\bpython3?\b|\bpip3?\b", str(step.get("run", ""))):
                return False
    return True


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture(scope="module")
def local_engine(tmp_path_factory: pytest.TempPathFactory) -> LocalEngine:
    root = tmp_path_factory.mktemp("engine-pin")
    repo = root / "modelspec"
    repo.mkdir()
    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "init", str(repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    hooks = root / "hooks"
    hooks.mkdir()
    _git(repo, "config", "user.email", "engine-pin-test@example.com")
    _git(repo, "config", "user.name", "Engine Pin Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    _git(repo, "config", "core.hooksPath", str(hooks))
    for message in ("one", "two", "three"):
        _git(repo, "commit", "--allow-empty", "-m", message)
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    ancestor = _git(repo, "rev-parse", "HEAD~2")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "side")
    _git(repo, "commit", "--allow-empty", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    return LocalEngine(repo.resolve().as_uri(), ancestor, tip, side)


def _run_pin(
    script: str,
    work: Path,
    engine_repo: str,
    pin: str | None,
    lazy_fetch: bool = False,
):
    data = work / "data"
    data.mkdir()
    if pin is not None:
        (data / ".engine-pin").write_text(pin, encoding="utf-8")
    output = work / "github_output"
    output.write_text("", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "ENGINE_REPO": engine_repo,
            "RUNNER_TEMP": str(work / "runner"),
            "GITHUB_OUTPUT": str(output),
            "GIT_NO_LAZY_FETCH": "0" if lazy_fetch else "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    (work / "runner").mkdir()
    completed = subprocess.run(
        ["bash", "-c", script],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    return completed, output.read_text(encoding="utf-8")


def _engine_checkout_and_confirm(job: dict) -> tuple[dict, dict]:
    steps = job["steps"]
    engine = _index(
        steps,
        lambda step: (step.get("with") or {}).get("repository") == ENGINE_REPOSITORY,
    )
    return steps[engine], steps[engine + 1]


def test_the_engine_pin_step_is_identical_in_every_writer() -> None:
    steps = [
        step
        for name in NAMES
        for job in _engine_jobs(_document(name))
        for step in job["steps"]
        if step.get("id") == "engine_pin"
    ]
    assert steps
    assert all(step == steps[0] for step in steps)
    assert steps[0]["name"] == "Verify the engine pin is on modelspec main"
    assert steps[0]["working-directory"] == "."
    assert steps[0]["env"] == {
        "ENGINE_REPO": "https://github.com/turbobeest/modelspec.git",
        "GIT_NO_LAZY_FETCH": "1",
    }
    blocks = [
        _engine_checkout_and_confirm(job)
        for name in NAMES
        for job in _engine_jobs(_document(name))
    ]
    assert all(block == blocks[0] for block in blocks)


@pytest.mark.parametrize(
    "path",
    sorted([*WRITERS.glob("*.yml"), *WRITERS.glob("*.yaml")]),
    ids=lambda path: path.name,
)
def test_every_discovered_writer_checks_out_the_verified_engine_pin(path: Path) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if path.name in NO_CODE_WRITERS and _runs_no_code(document):
        return
    producers = (_pin_step("recall-private"), _pin_step("release-coverage"))
    engine_checkouts = 0
    for job_name, job in document["jobs"].items():
        steps = job.get("steps") or []
        for index, step in enumerate(steps):
            if str(step.get("uses", "")).split("@", 1)[0].lower() != "actions/checkout":
                continue
            checkout = {
                key.lower(): value for key, value in (step.get("with") or {}).items()
            }
            if "repository" not in checkout:
                continue
            repository = checkout["repository"]
            assert isinstance(repository, str) and re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
            ), "checkout must name a literal repository"
            if repository.lower().removesuffix(".git") != ENGINE_REPOSITORY:
                continue
            engine_checkouts += 1
            # MODEL-455 scans current public main as data with the private -I scanner.
            # This named checkout is the only exception to engine-pin enforcement.
            if (
                (path.name, job_name, step.get("name")) == (
                    "public-leak-guard.yml", "scan",
                    "Check out public main for read-only comparison",
                )
                and checkout == {
                    "repository": ENGINE_REPOSITORY, "ref": "main", "path": "engine",
                    "fetch-depth": 0, "persist-credentials": False,
                }
            ):
                continue
            assert checkout.get("ref") == PIN_REF
            pin = _index(steps, lambda item: item.get("id") == "engine_pin")
            assert pin < index
            producer = steps[pin]
            assert "if" not in producer, "validated pin producer must run unconditionally"
            assert producer.get("continue-on-error", False) is False, (
                "validated pin producer must propagate failure"
            )
            assert producer in producers, "checkout requires a validated pin producer"
            defaults = {
                **document.get("defaults", {}).get("run", {}),
                **job.get("defaults", {}).get("run", {}),
            }
            directory = producer.get("working-directory", defaults.get("working-directory", "."))
            assert directory == ".", "validated pin producer must read from the workspace root"
            assert defaults.get("shell", "bash") == "bash", "validated pin producer requires bash"
    assert engine_checkouts, "workflow must check out the public repository"


@pytest.mark.parametrize("change", [
    "none", "filename", "job", "step", "path", "ref", "credentials", "second-checkout",
])
def test_public_leak_guard_has_one_named_data_checkout_exception(
    tmp_path: Path, change: str,
) -> None:
    name = "public-leak-guard.yml"
    document = _document("public-leak-guard")
    job = document["jobs"]["scan"]
    checkout = next(step for step in job["steps"]
                    if (step.get("with") or {}).get("repository") == ENGINE_REPOSITORY)
    if change == "filename":
        name = "another-writer.yml"
    elif change == "job":
        document["jobs"]["another"] = document["jobs"].pop("scan")
    elif change == "step":
        checkout["name"] = "Run the public engine"
    elif change == "path":
        checkout["with"]["path"] = "another-engine"
    elif change == "ref":
        checkout["with"]["ref"] = "a" * 40
    elif change == "credentials":
        checkout["with"]["persist-credentials"] = True
    elif change == "second-checkout":
        job["steps"].append({**checkout, "name": "Another public checkout"})
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    if change == "none":
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)
    else:
        with pytest.raises(AssertionError):
            test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize(
    "repository",
    ["${{ env.ENGINE_REPOSITORY }}", "${{ matrix.repository }}",
     "${{ inputs.repository }}", "$ENGINE_REPOSITORY"],
)
@pytest.mark.parametrize("separate_job", [False, True])
def test_discovered_writer_rejects_indirect_checkout_repositories(
    tmp_path: Path, repository: str, separate_job: bool
) -> None:
    document = _document("daily-research")
    checkout = {
        "uses": "actions/checkout@v4",
        "env": {"ENGINE_REPOSITORY": ENGINE_REPOSITORY},
        "with": {"repository": repository, "ref": "main", "path": "another-engine"},
    }
    job = _engine_job(document)
    if separate_job:
        job = document["jobs"]["second"] = {"steps": []}
    job["strategy"] = {"matrix": {"repository": [ENGINE_REPOSITORY]}}
    job["steps"].append(checkout)
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(AssertionError, match="literal repository"):
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("repository", ["TURBOBEEST/ModelSpec", "turbobeest/modelspec.git"])
def test_discovered_writer_recognizes_engine_repository_aliases(
    tmp_path: Path, repository: str
) -> None:
    document = _document("daily-research")
    _engine_job(document)["steps"].append({
        "uses": "actions/checkout@v4",
        "with": {"repository": repository, "ref": "main"},
    })
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(AssertionError):
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("repository", [None, "example/another-repository"])
def test_discovered_writer_allows_default_and_unrelated_literal_checkouts(
    tmp_path: Path, repository: str | None
) -> None:
    document = _document("daily-research")
    checkout = {"uses": "actions/checkout@v4", "with": {"ref": "main"}}
    if repository is not None:
        checkout["with"]["repository"] = repository
    _engine_job(document)["steps"].append(checkout)
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("action,repository_key,ref_key,path_key", [
    ("actions/checkout@v4", "Repository", "ref", "path"),
    ("Actions/Checkout@v4", "Repository", "Ref", "Path"),
    ("ACTIONS/CHECKOUT@v4", "REPOSITORY", "REF", "PATH"),
    ("actions/checkout@v4", "repository", "REF", "path"),
])
@pytest.mark.parametrize("repository,ref,accepted", [
    (ENGINE_REPOSITORY, "main", False),
    (ENGINE_REPOSITORY, PIN_REF, True),
    ("${{ env.ENGINE_REPOSITORY }}", PIN_REF, False),
])
def test_second_checkout_input_names_are_case_insensitive(
    tmp_path: Path, action: str, repository_key: str, ref_key: str, path_key: str,
    repository: str, ref: str, accepted: bool,
) -> None:
    document = _document("daily-research")
    _engine_job(document)["steps"].append({
        "uses": action,
        "env": {"ENGINE_REPOSITORY": ENGINE_REPOSITORY},
        "with": {repository_key: repository, ref_key: ref, path_key: "another-engine"},
    })
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    if accepted:
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)
    else:
        with pytest.raises(AssertionError):
            test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("writer", ["daily-research", "release-coverage"])
@pytest.mark.parametrize(
    "mutation",
    ["wrong-output", "other-variable", "reassigned-pin", "second-output",
     "skipped-producer", "ignored-failure"],
)
def test_discovered_writer_rejects_an_unbound_pin_producer(
    tmp_path: Path, writer: str, mutation: str
) -> None:
    document = _document(writer)
    steps = _engine_job(document)["steps"]
    producer = steps[_index(steps, lambda step: step.get("id") == "engine_pin")]
    if mutation == "wrong-output":
        producer["run"] = producer["run"].replace('sha=$pin', 'sha=' + 'a' * 40)
    elif mutation == "other-variable":
        producer["run"] = producer["run"].replace('sha=$pin', 'sha=$other')
    elif mutation == "reassigned-pin":
        producer["run"] = producer["run"].replace(
            'echo "sha=$pin"', 'pin=' + 'a' * 40 + '\necho "sha=$pin"'
        )
    elif mutation == "second-output":
        producer["run"] += 'echo "sha=' + 'a' * 40 + '" >> "$GITHUB_OUTPUT"\n'
    elif mutation == "skipped-producer":
        producer["if"] = False
    elif mutation == "ignored-failure":
        producer["continue-on-error"] = True
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(AssertionError, match="validated pin producer"):
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("field,value", [("if", False), ("continue-on-error", True)])
def test_a_canonical_writer_cannot_skip_pin_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: bool
) -> None:
    for writer in ("recall-private", "release-coverage"):
        (tmp_path / f"{writer}.yml").write_bytes((WRITERS / f"{writer}.yml").read_bytes())
    path = tmp_path / "release-coverage.yml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = _engine_job(document)["steps"]
    producer = steps[_index(steps, lambda step: step.get("id") == "engine_pin")]
    producer[field] = value
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setitem(globals(), "WRITERS", tmp_path)
    with pytest.raises(AssertionError, match="validated pin producer"):
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


def test_wrong_output_mutation_emits_a_different_commit(
    tmp_path: Path, local_engine: LocalEngine
) -> None:
    document = _document("daily-research")
    steps = _engine_job(document)["steps"]
    producer = steps[_index(steps, lambda step: step.get("id") == "engine_pin")]
    producer["run"] = producer["run"].replace('sha=$pin', 'sha=' + local_engine.tip)
    completed, output = _run_pin(
        producer["run"], tmp_path, local_engine.url, local_engine.ancestor + "\n"
    )
    assert completed.returncode == 0, completed.stderr
    assert output == f"sha={local_engine.tip}\n"
    assert output != f"sha={local_engine.ancestor}\n"
    path = tmp_path / "future-writer.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(AssertionError, match="validated pin producer"):
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)


@pytest.mark.parametrize("name", NAMES)
def test_the_pin_is_verified_before_the_engine_checkout(name: str) -> None:
    document = _document(name)
    jobs = _engine_jobs(document)
    assert len(jobs) == ENGINE_JOBS[name]
    for job in jobs:
        steps = job["steps"]
        data = _index(
            steps,
            lambda step: (
                str(step.get("uses", "")).startswith("actions/checkout")
                and (step.get("with") or {}).get("path") == "data"
            ),
        )
        pin = _index(steps, lambda step: step.get("id") == "engine_pin")
        engine = _index(
            steps,
            lambda step: (step.get("with") or {}).get("repository") == ENGINE_REPOSITORY,
        )
        if name == "rendered-reread":
            assert [step.get("name") for step in steps[data + 1 : pin]] == [
                "Restore pending report data without executing its branch",
                "Start a new report for this scheduled run",
            ]
        else:
            assert steps[data + 1] is steps[pin]
        between = [step.get("name") for step in steps[pin + 1 : engine]]
        assert between == ([DOWNGRADE] if name == "recall-private" else [])
        assert steps[engine]["with"]["ref"] == PIN_REF
        assert steps[engine]["with"]["path"] == "engine"
        confirm = steps[engine + 1]
        assert confirm["name"] == CONFIRM
        assert confirm["env"]["PIN"] == PIN_REF
        assert confirm["run"] == 'test "$(git -C ../engine rev-parse HEAD)" = "$PIN"'
        assert "working-directory" not in confirm
        assert job["defaults"]["run"]["working-directory"] == "data"
    for step in _all_steps(document):
        ref = (step.get("with") or {}).get("ref")
        repository = (step.get("with") or {}).get("repository")
        if repository == ENGINE_REPOSITORY:
            assert ref == PIN_REF
            assert HEX40.fullmatch(str(ref)) is None


def test_release_coverage_verifies_the_pin_before_running_the_engine() -> None:
    document = _document("release-coverage")
    assert document["permissions"] == {"contents": "read", "issues": "write"}
    job = _engine_job(document)
    steps = job["steps"]
    data = _index(steps, lambda step: (step.get("with") or {}).get("path") == "data")
    pin = _index(steps, lambda step: step.get("id") == "engine_pin")
    engine = _index(steps, lambda step: (step.get("with") or {}).get("repository") ==
                    ENGINE_REPOSITORY)
    assert (data, pin, engine) == (0, 1, 2)
    assert str(steps[data]["uses"]).startswith("actions/checkout@")
    assert steps[data]["with"] == {
        "ref": "main", "path": "data", "fetch-depth": 0, "persist-credentials": False,
    }
    assert steps[pin]["env"] == {
        "ENGINE_REPO": "https://github.com/turbobeest/modelspec.git",
        "GIT_NO_LAZY_FETCH": "1",
    }
    assert str(steps[engine]["uses"]).startswith("actions/checkout@")
    assert steps[engine]["with"] == {
        "repository": ENGINE_REPOSITORY, "ref": PIN_REF,
        "path": "engine", "persist-credentials": False,
    }
    assert not job.get("defaults")
    for step in steps[:engine + 1]:
        assert not step.get("if")
        assert not step.get("continue-on-error")
        assert not step.get("working-directory")


@pytest.mark.parametrize("writer", [NAMES[0], "release-coverage"])
@pytest.mark.parametrize(
    "case",
    [
        "ancestor",
        "tip",
        "side",
        "unknown",
        "short",
        "uppercase",
        "branch",
        "two-lines",
        "empty",
        "missing",
        "leading-space",
        "trailing-space",
        "unreachable",
    ],
)
def test_the_pin_script_accepts_only_a_commit_on_main(
    writer: str, case: str, tmp_path: Path, local_engine: LocalEngine
) -> None:
    script = _pin_step(writer)["run"]
    ancestor = local_engine.ancestor
    tip = local_engine.tip
    url = local_engine.url
    pin: str | None
    expect_sha: str | None
    if case == "ancestor":
        pin, expect_sha = ancestor + "\n", ancestor
    elif case == "tip":
        pin, expect_sha = tip + "\n", tip
    elif case == "side":
        pin, expect_sha = local_engine.side + "\n", None
    elif case == "unknown":
        pin, expect_sha = "ab" * 20 + "\n", None
    elif case == "short":
        pin, expect_sha = ancestor[:12] + "\n", None
    elif case == "uppercase":
        pin, expect_sha = ancestor.upper() + "\n", None
    elif case == "branch":
        pin, expect_sha = "main\n", None
    elif case == "two-lines":
        pin, expect_sha = ancestor + "\n" + tip + "\n", None
    elif case == "empty":
        pin, expect_sha = "", None
    elif case == "missing":
        pin, expect_sha = None, None
    elif case == "leading-space":
        pin, expect_sha = " " + ancestor + "\n", None
    elif case == "trailing-space":
        pin, expect_sha = ancestor + " \n", None
    elif case == "unreachable":
        pin, expect_sha = ancestor + "\n", None
        url = (tmp_path / "missing-engine").resolve().as_uri()
    else:
        raise AssertionError(case)

    completed, output = _run_pin(script, tmp_path, url, pin)
    detail = f"{case}: exit {completed.returncode}\n{completed.stderr}"
    if expect_sha is None:
        assert completed.returncode != 0, detail
        assert output == "", detail
    else:
        assert completed.returncode == 0, detail
        assert output == f"sha={expect_sha}\n"


@pytest.mark.parametrize(("writer", "check_directory", "error"), [
    (NAMES[0], "engine-pin-check", "not a commit on modelspec main"),
    ("release-coverage", "release-engine-pin-check", "must name a commit on modelspec main"),
])
def test_a_fetchable_commit_off_main_is_refused_by_ancestry(
    writer: str, check_directory: str, error: str, tmp_path: Path, local_engine: LocalEngine
) -> None:
    # GitHub serves any commit in the fork network by SHA. Model that with
    # lazy fetch on, so the side commit reaches the clone and only
    # `merge-base --is-ancestor` can refuse it.
    source = Path(local_engine.url.removeprefix("file://"))
    _git(source, "config", "uploadpack.allowAnySHA1InWant", "true")
    try:
        completed, output = _run_pin(
            _pin_step(writer)["run"], tmp_path, local_engine.url, local_engine.side + "\n", True
        )
        clone = tmp_path / "runner" / check_directory
        fetched = subprocess.run(
            ["git", "-C", str(clone), "cat-file", "-e", local_engine.side + "^{commit}"],
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
    finally:
        _git(source, "config", "--unset", "uploadpack.allowAnySHA1InWant")
    assert fetched.returncode == 0, "the side commit never reached the clone"
    assert completed.returncode != 0
    assert error in completed.stdout
    assert output == ""


def _downgrade_step() -> dict:
    steps = _engine_job(_document("recall-private"))["steps"]
    return steps[_index(steps, lambda step: step.get("name") == DOWNGRADE)]


def test_the_downgrade_check_runs_only_on_pull_requests() -> None:
    step = _downgrade_step()
    assert step["if"] == "github.event_name == 'pull_request'"
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert step["env"]["PIN"] == PIN_REF


@pytest.mark.parametrize(
    "case,base_pin,head_pin,passes",
    [
        ("bump", "ancestor", "tip", True),
        ("same", "tip", "tip", True),
        ("downgrade", "tip", "ancestor", False),
        ("first-pin", None, "tip", True),
        ("bad-base-pin", "main", "tip", False),
    ],
)
def test_a_pull_request_cannot_move_the_pin_backwards(
    case: str,
    base_pin: str | None,
    head_pin: str,
    passes: bool,
    tmp_path: Path,
    local_engine: LocalEngine,
) -> None:
    shas = {"ancestor": local_engine.ancestor, "tip": local_engine.tip, "main": "main"}
    data = tmp_path / "data"
    data.mkdir()
    subprocess.run(["git", "init", "-q", str(data)], check=True)
    _git(data, "config", "user.email", "engine-pin-test@example.com")
    _git(data, "config", "user.name", "Engine Pin Test")
    _git(data, "config", "commit.gpgsign", "false")
    if base_pin is not None:
        (data / ".engine-pin").write_text(shas[base_pin] + "\n", encoding="utf-8")
        _git(data, "add", ".engine-pin")
    _git(data, "commit", "-q", "--allow-empty", "-m", "base")
    base_sha = _git(data, "rev-parse", "HEAD")
    (data / ".engine-pin").write_text(shas[head_pin] + "\n", encoding="utf-8")
    runner = tmp_path / "runner"
    runner.mkdir()
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "ENGINE_REPO": local_engine.url,
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(output),
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    verified = subprocess.run(
        ["bash", "-c", _pin_step("recall-private")["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr
    completed = subprocess.run(
        ["bash", "-c", _downgrade_step()["run"]],
        cwd=tmp_path,
        env={**env, "BASE_SHA": base_sha, "PIN": shas[head_pin]},
        capture_output=True,
        text=True,
    )
    assert (completed.returncode == 0) is passes, f"{case}: {completed.stdout}{completed.stderr}"


def _descend_step() -> dict:
    steps = _document("release-signals")["jobs"]["process"]["steps"]
    return steps[_index(steps, lambda step: step.get("name") == DESCEND)]


def test_the_descent_check_runs_only_on_the_release_signals_process_job() -> None:
    for name in NAMES:
        for job_name, job in _document(name)["jobs"].items():
            matched = [
                index
                for index, step in enumerate(job.get("steps") or [])
                if step.get("name") == DESCEND
            ]
            if name == "release-signals" and job_name == "process":
                assert matched == [
                    _index(job["steps"], lambda step: step.get("name") == CONFIRM) + 1
                ]
                step = job["steps"][matched[0]]
                assert str(job["steps"][matched[0] + 1].get("uses") or "").startswith(
                    "actions/setup-python"
                )
                assert step["working-directory"] == "."
                assert "origin/main:.engine-pin" in step["run"]
                assert 'merge-base --is-ancestor "$base" "$pin"' in step["run"]
                assert 'echo "$GH_TOKEN"' not in step["run"]
                assert "echo $GH_TOKEN" not in step["run"]
            else:
                assert matched == []


def test_release_signals_process_pushes_without_persisted_credentials() -> None:
    job = _document("release-signals")["jobs"]["process"]
    checkout = next(
        step
        for step in job["steps"]
        if str(step.get("uses") or "").startswith("actions/checkout")
        and (step.get("with") or {}).get("path") == "data"
    )
    assert checkout["with"]["persist-credentials"] is False
    push = next(step for step in job["steps"] if "git push" in (step.get("run") or ""))
    assert "http.https://github.com/.extraheader" in push["run"]
    assert "--unset-all http.https://github.com/.extraheader" in push["run"]
    assert 'echo "$GH_TOKEN"' not in push["run"]
    assert "echo $GH_TOKEN" not in push["run"]
    assert push["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def _data_checkout(tmp_path: Path, main_pin: str, head_pin: str) -> Path:
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    data = work / "data"
    work.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "init", "-q", str(data)],
        check=True,
    )
    _git(data, "config", "user.email", "engine-pin-test@example.com")
    _git(data, "config", "user.name", "Engine Pin Test")
    _git(data, "config", "commit.gpgsign", "false")
    (data / ".engine-pin").write_text(main_pin + "\n", encoding="utf-8")
    _git(data, "add", ".engine-pin")
    _git(data, "commit", "-q", "-m", "pin")
    _git(data, "remote", "add", "origin", str(bare))
    _git(data, "push", "-q", "origin", "HEAD:main")
    _git(data, "fetch", "-q", "origin", "main")
    if head_pin != main_pin:
        (data / ".engine-pin").write_text(head_pin + "\n", encoding="utf-8")
    return work


@pytest.mark.parametrize(
    ("case", "main_pin", "head_pin", "passes"),
    [
        ("equal", "ancestor", "ancestor", True),
        ("descendant", "ancestor", "tip", True),
        ("downgrade", "tip", "ancestor", False),
        ("side", "tip", "side", False),
    ],
)
def test_a_branch_pin_must_descend_from_the_default_branch_pin(
    case: str,
    main_pin: str,
    head_pin: str,
    passes: bool,
    tmp_path: Path,
    local_engine: LocalEngine,
) -> None:
    shas = {
        "ancestor": local_engine.ancestor,
        "tip": local_engine.tip,
        "side": local_engine.side,
    }
    work = _data_checkout(tmp_path, shas[main_pin], shas[head_pin])
    runner = tmp_path / "runner"
    runner.mkdir()
    env = {
        **os.environ,
        "ENGINE_REPO": local_engine.url,
        "RUNNER_TEMP": str(runner),
        "GH_TOKEN": "not-used",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    completed = subprocess.run(
        ["bash", "-c", _descend_step()["run"]],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    detail = f"{case}: exit {completed.returncode}\n{completed.stdout}{completed.stderr}"
    assert (completed.returncode == 0) is passes, detail
    if not passes:
        assert "does not descend from the default branch pin" in completed.stdout, detail


def _extraheader(data: Path) -> str:
    completed = subprocess.run(
        [
            "git", "-C", str(data), "config", "--local", "--get-all",
            "http.https://github.com/.extraheader",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip()


def _drop_origin_main(data: Path) -> None:
    subprocess.run(
        ["git", "-C", str(data), "update-ref", "-d", "refs/remotes/origin/main"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_the_descent_fetch_unsets_the_extraheader_when_origin_main_is_missing(
    tmp_path: Path, local_engine: LocalEngine
) -> None:
    work = _data_checkout(tmp_path, local_engine.ancestor, local_engine.ancestor)
    data = work / "data"
    _drop_origin_main(data)
    runner = tmp_path / "runner"
    runner.mkdir()
    completed = subprocess.run(
        ["bash", "-c", _descend_step()["run"]],
        cwd=work,
        env={
            **os.environ,
            "ENGINE_REPO": local_engine.url,
            "RUNNER_TEMP": str(runner),
            "GH_TOKEN": "fetch-token",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    detail = f"exit {completed.returncode}\n{completed.stdout}{completed.stderr}"
    assert completed.returncode == 0, detail
    assert _extraheader(data) == "", detail
    present = subprocess.run(
        ["git", "-C", str(data), "rev-parse", "--verify", "refs/remotes/origin/main"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert present.returncode == 0, detail


def test_the_descent_fetch_unsets_the_extraheader_when_the_fetch_fails(
    tmp_path: Path, local_engine: LocalEngine
) -> None:
    work = _data_checkout(tmp_path, local_engine.ancestor, local_engine.ancestor)
    data = work / "data"
    _drop_origin_main(data)
    subprocess.run(
        ["git", "-C", str(data), "remote", "set-url", "origin", str(tmp_path / "missing.git")],
        check=True,
        capture_output=True,
        text=True,
    )
    runner = tmp_path / "runner"
    runner.mkdir()
    completed = subprocess.run(
        ["bash", "-c", _descend_step()["run"]],
        cwd=work,
        env={
            **os.environ,
            "ENGINE_REPO": local_engine.url,
            "RUNNER_TEMP": str(runner),
            "GH_TOKEN": "fetch-token",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    detail = f"exit {completed.returncode}\n{completed.stdout}{completed.stderr}"
    assert completed.returncode != 0, detail
    assert "no token is available" not in completed.stdout, detail
    assert _extraheader(data) == "", detail


@pytest.mark.parametrize("case", ["shallow", "full", "unreachable"])
def test_model_week_completes_main_history_without_moving_the_pin(
    case: str, tmp_path: Path, local_engine: LocalEngine
) -> None:
    engine = tmp_path / "engine"
    data = tmp_path / "data"
    data.mkdir()
    clone = ["git", "clone", "--quiet", "--no-checkout", "--branch", "main"]
    if case != "full":
        clone.extend(["--depth", "1"])
    subprocess.run([*clone, local_engine.url, str(engine)], check=True, capture_output=True)
    if case != "full":
        _git(engine, "fetch", "--depth", "1", "origin", local_engine.ancestor)
    _git(engine, "checkout", "--detach", local_engine.ancestor)
    _git(engine, "update-ref", "-d", "refs/remotes/origin/main")
    assert _git(engine, "rev-parse", "--is-shallow-repository") == (
        "false" if case == "full" else "true"
    )
    if case == "unreachable":
        _git(engine, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    steps = _engine_job(_document("model-week"))["steps"]
    step = steps[_index(steps, lambda item: item.get("name") ==
                        "Complete public catalogue history")]
    completed = subprocess.run(
        ["bash", "-c", step["run"]], cwd=data, capture_output=True, text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, check=False,
    )
    detail = f"{case}: exit {completed.returncode}\n{completed.stdout}{completed.stderr}"
    assert _git(engine, "rev-parse", "HEAD") == local_engine.ancestor
    if case == "unreachable":
        assert completed.returncode != 0, detail
    else:
        assert completed.returncode == 0, detail
        assert _git(engine, "rev-parse", "--is-shallow-repository") == "false"
        assert _git(engine, "rev-parse", "refs/remotes/origin/main") == local_engine.tip
        assert _git(engine, "rev-list", "--count", "refs/remotes/origin/main") == "3"


@pytest.mark.parametrize("change", ["none", "filename", "checkout", "python", "job-uses"])
def test_the_engine_deploy_notifier_is_exempt_only_while_it_runs_no_code(
    tmp_path: Path, change: str,
) -> None:
    """MODEL-690: the data-merge notifier sends one API call and checks out nothing."""
    name = "notify-engine-deploy.yml"
    document = _document("notify-engine-deploy")
    steps = document["jobs"]["dispatch"]["steps"]
    if change == "filename":
        name = "another-writer.yml"
    elif change == "checkout":
        steps.insert(0, {"uses": "actions/checkout@v4", "with": {"path": "data"}})
    elif change == "python":
        steps.append({"name": "Run something", "run": "python -I -m scripts.anything"})
    elif change == "job-uses":
        document["jobs"]["reuse"] = {"uses": "turbobeest/modelspec/.github/workflows/x.yml@main"}
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    if change == "none":
        test_every_discovered_writer_checks_out_the_verified_engine_pin(path)
    else:
        with pytest.raises(AssertionError):
            test_every_discovered_writer_checks_out_the_verified_engine_pin(path)
