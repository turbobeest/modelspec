"""MODEL-599: every private writer's pull request stages exactly the files the run wrote.

``peter-evans/create-pull-request`` runs one ``git add`` over all of ``add-paths``. An
entry that matches no file fails the whole add, so nothing is staged and the step dies with
"nothing added to commit". That happened on the first write after the logs rotated (a log
segment that did not exist yet, an offering the draft did not write). Each writer now lists
the files it changed under its patterns (``git status``), passes only those, and skips the
pull request when there are none. These tests run that listing step against a checkout that a
real writer (``decision.verify.Queue`` / ``VerificationLog``) wrote into, then stage the list
the way the action does. Every repository here is synthetic.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from decision.model import (
    DETERMINISTIC,
    SourceRef,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
)
from decision.verify import Claim, Queue, Result, VerificationLog

ROOT = Path(__file__).resolve().parents[1]
WRITERS = ("admission-drafter", "price-reread", "leaderboard-refresh", "rendered-reread")
MODEL = "lab/model-x"


def _steps(name: str) -> list[tuple[str, dict]]:
    document = yaml.load((ROOT / ".github/private-writers" / f"{name}.yml").read_text(),
                         Loader=yaml.BaseLoader)
    return [(job, step) for job, body in document["jobs"].items()
            for step in body.get("steps", [])]


def _pull_request_steps(name: str) -> list[tuple[dict, dict]]:
    """Each create-pull-request step with the listing step that feeds its add-paths."""
    steps = [step for _job, step in _steps(name)]
    by_id = {step["id"]: step for step in steps if "id" in step}
    pairs = []
    for index, step in enumerate(steps):
        if "peter-evans/create-pull-request@" in step.get("uses", ""):
            source = step["with"]["add-paths"].removeprefix("${{ steps.").split(".")[0]
            listing = by_id[source]
            assert steps.index(listing) < index
            pairs.append((listing, step))
    return pairs


@pytest.mark.parametrize("name", WRITERS)
def test_every_pull_request_stages_only_the_listed_paths(name: str) -> None:
    pairs = _pull_request_steps(name)
    assert pairs
    for listing, pr in pairs:
        assert listing["name"] == "List the paths this run wrote"
        output = f"steps.{listing['id']}.outputs.paths"
        assert pr["with"]["add-paths"] == "${{ " + output + " }}"
        # An empty add-paths would make the action stage every change: never run it then.
        assert f"{output} != ''" in pr["if"]
        if "always()" in pr["if"]:
            assert listing.get("if") == "always()"
        # The listing runs where the pull request's checkout is.
        assert listing["working-directory"] == "${{ github.workspace }}/" + pr["with"]["path"]
        assert "${{" not in listing["run"]  # inputs reach the shell only through env


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True).stdout


def _claim(fact: str) -> Claim:
    return Claim(target=TargetRef(kind="fact", id=fact), subject="m", names=("m",),
                 field="context_window", value=1,
                 collector=VerificationActor(agent="c", model_family="openai", method="t"),
                 sources=(SourceRef(source_id="s", snapshot_ref="sha256:" + "b" * 64,
                                    cited_regions=["r"]),))


def _verification(fact: str) -> Verification:
    return Verification(
        target=VerificationTarget(kind="fact", id=fact, value_hash="sha256:" + "a" * 64),
        collector=VerificationActor(agent="c", model_family="openai", method="t"),
        verifier=VerificationActor(agent="v", model_family=DETERMINISTIC, method="t"),
        method="t", outcome="verified", date=date(2026, 12, 3))


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A data checkout with the frozen legacy logs and every other tracked file a writer may
    touch, committed; no segment yet (the state before the first write)."""
    root = tmp_path / "data"
    (root / "verification" / "queue").mkdir(parents=True)
    git(root.parent, "init", "-q", "-b", "main", str(root))
    for rel in ("verification/log.jsonl", "verification/queue/events.jsonl",
                "registry/sources.yaml", "premier/slice-1.yaml", "offerings/p/lab/other.yaml",
                "models/lab/other.md", "registry/rendered-reread-state.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text('{"n": 0}\n')
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m",
        "base")
    return root


def _listed(root: Path, listing: dict, tmp_path: Path) -> list[str]:
    output = tmp_path / "github-output"
    output.write_text("")
    env = {**os.environ, "GITHUB_OUTPUT": str(output), "MODEL_ID": MODEL}
    for key, value in (listing.get("env") or {}).items():
        if value != "${{ steps.input.outputs.model_id }}":
            env[key] = value
    subprocess.run(["bash", "-c", listing["run"]], cwd=root, env=env, check=True,
                   capture_output=True, text=True)
    text = output.read_text()
    assert text.startswith("paths<<WRITTEN_PATHS_EOF\n") and text.endswith("WRITTEN_PATHS_EOF\n")
    body = text[len("paths<<WRITTEN_PATHS_EOF\n"):-len("WRITTEN_PATHS_EOF\n")]
    return [line for line in body.splitlines() if line]


def _stage_like_the_action(root: Path, paths: list[str]) -> list[str]:
    """``git add -- <add-paths>``, as create-pull-request runs it; the staged names."""
    git(root, "add", "--", *paths)
    return sorted(git(root, "diff", "--cached", "--name-only").splitlines())


def _first_write(root: Path) -> None:
    """The writer's own appends: the first segments of both logs."""
    queue = Queue(root / "verification")
    queue.file(_claim("lab/model-x#context_window"), at=datetime(2026, 12, 3, tzinfo=UTC))
    queue.checked(Result(TargetRef(kind="fact", id="lab/model-x#context_window"), "cited"),
                  at=datetime(2026, 12, 3, tzinfo=UTC))
    VerificationLog(root / "verification").append(_verification("lab/model-x#context_window"))


@pytest.mark.parametrize("name", WRITERS)
def test_the_first_write_after_rotation_is_staged(name: str, checkout: Path,
                                                  tmp_path: Path) -> None:
    """The reviewer's failure: segments that did not exist before, and entries (an offering,
    a card) the run did not write. The listing names exactly what the run wrote, and staging
    it succeeds."""
    _first_write(checkout)
    written = {path.relative_to(checkout).as_posix()
               for path in (checkout / "verification").rglob("*-*.jsonl")}
    assert len(written) == 2
    if name == "admission-drafter":
        for suffix in (".json", ".md", ".manifest.json"):
            report = checkout / f"reports/admission/{MODEL}{suffix}"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("{}\n")
            written.add(report.relative_to(checkout).as_posix())
    for listing, _pr in _pull_request_steps(name):
        listed = _listed(checkout, listing, tmp_path)
        assert set(listed) == written, (listing["id"], listed)
        assert "verification/log.jsonl" not in listed  # the frozen legacy file is untouched
        assert _stage_like_the_action(checkout, listed) == sorted(written)
        git(checkout, "reset", "-q")


@pytest.mark.parametrize("name", WRITERS)
def test_a_run_that_wrote_nothing_lists_nothing(name: str, checkout: Path,
                                                tmp_path: Path) -> None:
    (checkout / "unrelated.txt").write_text("not a writer output\n")
    for listing, _pr in _pull_request_steps(name):
        assert _listed(checkout, listing, tmp_path) == []


def test_later_months_stage_only_the_open_segment(checkout: Path, tmp_path: Path) -> None:
    """With earlier segments committed, a later run lists only the segment it appended to."""
    _first_write(checkout)
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m",
        "first write")
    (checkout / "verification/queue/events-2027-01.jsonl").write_text('{"n": 1}\n')
    listing, _pr = _pull_request_steps("price-reread")[0]
    assert _listed(checkout, listing, tmp_path) == ["verification/queue/events-2027-01.jsonl"]


def _run_listing(root: Path, listing: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    output = tmp_path / "github-output"
    output.write_text("")
    env = {**os.environ, "GITHUB_OUTPUT": str(output), "MODEL_ID": MODEL}
    return subprocess.run(["bash", "-c", listing["run"]], cwd=root, env=env,
                          capture_output=True, text=True)


def test_a_deleted_file_is_listed_and_staged(checkout: Path, tmp_path: Path) -> None:
    (checkout / "offerings/p/lab/other.yaml").unlink()
    listing, _pr = _pull_request_steps("price-reread")[0]
    listed = _listed(checkout, listing, tmp_path)
    assert listed == ["offerings/p/lab/other.yaml"]
    assert _stage_like_the_action(checkout, listed) == ["offerings/p/lab/other.yaml"]


def test_a_moved_file_is_two_plain_records_never_old_arrow_new(checkout: Path,
                                                              tmp_path: Path) -> None:
    git(checkout, "mv", "offerings/p/lab/other.yaml", "offerings/p/lab/moved.yaml")
    listing, _pr = _pull_request_steps("price-reread")[0]
    listed = _listed(checkout, listing, tmp_path)
    assert sorted(listed) == ["offerings/p/lab/moved.yaml", "offerings/p/lab/other.yaml"]


@pytest.mark.parametrize("name", ["model[1].yaml", "a,b.yaml", "with space.yaml", "q*.yaml"])
def test_a_path_add_paths_cannot_pass_literally_fails_the_step(checkout: Path, tmp_path: Path,
                                                               name: str) -> None:
    """A glob character, a comma (the action splits on it) or a space: the step fails loudly
    rather than stage something else or nothing."""
    (checkout / "offerings/p/lab" / name).write_text("x\n")
    listing, _pr = _pull_request_steps("price-reread")[0]
    result = _run_listing(checkout, listing, tmp_path)
    assert result.returncode != 0
    assert "cannot pass to add-paths literally" in result.stdout


def test_a_newline_in_a_name_cannot_forge_a_second_record(checkout: Path,
                                                          tmp_path: Path) -> None:
    (checkout / "unrelated.txt").write_text("x\n")
    (checkout / "offerings/p/lab/first.yaml\n?? unrelated.txt").write_text("x\n")
    listing, _pr = _pull_request_steps("price-reread")[0]
    result = _run_listing(checkout, listing, tmp_path)
    assert result.returncode != 0
    assert "cannot pass to add-paths literally" in result.stdout


def test_a_cite_only_price_run_opens_the_reconfirmation_pull_request(checkout: Path,
                                                                     tmp_path: Path) -> None:
    """The coordinator's case: no value change and no reconfirmation, only cite-only queue
    lines. The written-file list is not empty, so the reconfirmation guard runs on the diff
    and, when it accepts, the pull request stages the queue segment; nothing is left
    unstaged because a count was zero."""
    steps = [step for _job, step in _steps("price-reread")]
    names = [step.get("name") for step in steps]
    listing = next(step for step in steps if step.get("id") == "written_reconfirm")
    guard = next(step for step in steps if step.get("id") == "reconfirm")
    pr = next(step for step in steps if step.get("id") == "pr_reconfirm")
    assert steps.index(listing) < steps.index(guard) < steps.index(pr)
    assert guard["if"] == ("inputs.dry_run != true && steps.result.outputs.changes == '0' && "
                           "steps.written_reconfirm.outputs.paths != ''")
    assert "reconfirmed" not in guard["if"]
    assert "steps.reconfirm.outputs.log_only == 'true'" in pr["if"]
    assert names.count("List the paths this run wrote") == 2
    queue = Queue(checkout / "verification")
    queue.file(_claim("lab/model-x#price"), at=datetime(2026, 12, 3, tzinfo=UTC))
    queue.checked(Result(TargetRef(kind="fact", id="lab/model-x#price"), "cited"),
                  at=datetime(2026, 12, 3, tzinfo=UTC))
    listed = _listed(checkout, listing, tmp_path)
    from decision.log_segments import segment_for_write

    segment = segment_for_write(checkout / "verification/queue/events.jsonl")
    assert listed == [segment.relative_to(checkout).as_posix()]
    assert _stage_like_the_action(checkout, listed) == listed
