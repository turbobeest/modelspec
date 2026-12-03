"""MODEL-225: offline release/recheck replays through the draft PR boundary."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from decision.snapshot import SnapshotInputs, build_snapshot
from release_blog.gates import accuracy, load_signed
from release_blog.model import Breakdown
from release_blog.render import render
from scripts.accuracy import PROFILES
from tests.test_release_blog import (
    NEW, PUBLIC, SIGNER, SOURCES_ALL, TAGS, _model, _new_rows, _offering, _others, _plans,
)

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = date(2026, 9, 26)


def _snapshot(path, *, day=LAUNCH, new=True, price=2.0):
    mids = ["lab/beta", "lab/gamma", *([NEW] if new else [])]
    built = build_snapshot(SnapshotInputs(
        models=[_model(mid) for mid in mids],
        offerings=[_offering(mid, price if mid == NEW else 1.0) for mid in mids],
        evidence=_others() + (_new_rows() if new else []),
        subscriptions=_plans() if new else [], sources=SOURCES_ALL,
        benchmark_domains=TAGS,
        benchmark_metadata={b: {"direction": "higher_is_better"} for b in TAGS},
    ), gate=False, as_of=day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(built.to_bytes(key=None, ed25519_signer=SIGNER))
    return load_signed(path, public_keys=PUBLIC)


def _report(path, snapshot):
    path.write_text(json.dumps({
        "snapshot": snapshot.snapshot_id, "profile": "pr", "status": "pass",
        "layers": [{"name": layer, "status": "pass"} for layer in PROFILES["pr"]],
    }))


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    root = tmp_path_factory.mktemp("pipeline-inputs")
    _snapshot(root / "before.gz", new=False)
    _snapshot(root / "after.gz")
    _snapshot(root / "week.gz", day=LAUNCH + timedelta(days=7), price=3.0)
    return root


@pytest.fixture
def replay(tmp_path, inputs):
    import shutil

    snapshots = tmp_path / "blog" / "snapshots"
    snapshots.mkdir(parents=True)
    refs = {}
    for name in ("before", "after", "week"):
        loaded = load_signed(inputs / f"{name}.gz", public_keys=PUBLIC)
        path = snapshots / f"{loaded.snapshot_id}.json.gz"
        shutil.copy2(inputs / f"{name}.gz", path)
        refs[name] = path.relative_to(tmp_path).as_posix()
    releases = tmp_path / "blog" / "releases"
    releases.mkdir()
    signal = releases / "fixture-release.yaml"
    data = {
        "signal_id": "fixture-release", "model": NEW,
        "announced_at": "2026-09-26T12:00:00Z", "after": refs["after"],
        "before": refs["before"], "accuracy": "blog/releases/fixture-accuracy.json",
    }
    signal.write_text(yaml.safe_dump(data))
    _report(tmp_path / data["accuracy"], load_signed(tmp_path / refs["after"], public_keys=PUBLIC))
    standard = tmp_path / "docs" / "method" / "release-breakdown-standard.md"
    standard.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "docs" / "method" / standard.name, standard)
    return tmp_path, signal, data, refs


def _pipeline():
    return importlib.import_module("release_blog.pipeline")


def _prepare(replay, *, now=None):
    root, signal, _, _ = replay
    return _pipeline().prepare_release(
        root=root, signal_path=signal,
        now=now or datetime(2026, 9, 26, 13, tzinfo=UTC), public_keys=PUBLIC,
    )


def _publish_first(replay, proposal):
    root, _, _, _ = replay
    path = root / "blog" / "posts" / proposal.slug / "post.yaml"
    meta = yaml.safe_load(path.read_text())
    meta["status"] = "published"
    meta["revisions"][0].update(
        published=LAUNCH, approved_by="fixture-reviewer",
        approval="https://github.com/turbobeest/modelspec/pull/0#fixture",
    )
    path.write_text(yaml.safe_dump(meta))


def _week_input(replay):
    root, signal, data, refs = replay
    data["after"] = refs["week"]
    signal.write_text(yaml.safe_dump(data))
    _report(root / data["accuracy"], load_signed(root / refs["week"], public_keys=PUBLIC))


def test_actual_pr_accuracy_report_is_accepted(tmp_path):
    path = tmp_path / "accuracy.json"
    _report(path, type("Snapshot", (), {"snapshot_id": "snap_fixture"})())
    layers = accuracy(path, "snap_fixture")["layers"]
    assert {row["name"]: row["status"] for row in layers} == {
        "deterministic_correctness": "pass",
        "frozen_image_engine_recall": "pass",
        "output_parity": "pass",
    }


@pytest.mark.parametrize("change", ["extra", "duplicate"])
def test_accuracy_report_with_extra_or_duplicate_layer_is_refused(tmp_path, change):
    path = tmp_path / "accuracy.json"
    _report(path, type("Snapshot", (), {"snapshot_id": "snap_fixture"})())
    report = json.loads(path.read_text())
    if change == "extra":
        report["layers"].append({"name": "freshness", "status": "pass"})
    else:
        report["layers"][1] = dict(report["layers"][0])
    path.write_text(json.dumps(report))

    with pytest.raises(ValueError, match="exact pr layers"):
        accuracy(path, "snap_fixture")


def test_replayed_release_produces_gated_draft_pr_within_one_day(replay):
    proposal = _prepare(replay)
    assert proposal is not None
    receipts = []
    _pipeline().review_draft(
        root=replay[0], proposal=proposal, public_keys=PUBLIC,
        run_corpus=lambda: receipts.append("corpus passed"),
        open_pr=lambda draft: receipts.append(draft),
    )
    assert receipts[0] == "corpus passed"
    draft = receipts[1]
    assert draft.draft is True
    assert draft.revision == 1
    assert draft.coverage_hours == 1.0
    assert draft.coverage_hours <= 24
    assert "Pending" in draft.body
    assert "cursorbench" in draft.body
    assert "platform" in draft.body.lower()
    assert "held_back" in draft.body
    assert "check_publishable: pass" in draft.body
    assert draft.decisions and all(ref in draft.body for ref in draft.decisions)
    meta = yaml.safe_load((replay[0] / "blog/posts" / draft.slug / "post.yaml").read_text())
    assert meta["status"] == "draft"
    assert meta["revisions"] == [
        {"revision": 1, "published": None, "approved_by": None, "approval": None}]


def test_replayed_seven_day_check_appends_dated_update_pr(replay):
    first = _prepare(replay)
    assert first is not None
    _publish_first(replay, first)
    root = replay[0]
    r1 = root / "blog/posts" / first.slug / "r1"
    frozen = {p.relative_to(r1): p.read_bytes() for p in r1.rglob("*") if p.is_file()}
    _week_input(replay)
    update = _prepare(replay, now=datetime(2026, 10, 3, 13, tzinfo=UTC))
    assert update is not None and update.revision == 2 and update.recheck_day == 7
    receipts = []
    _pipeline().review_draft(
        root=root, proposal=update, public_keys=PUBLIC,
        run_corpus=lambda: None, open_pr=receipts.append,
    )
    assert len(receipts) == 1 and receipts[0].draft is True
    assert "update" in update.title.lower() and "+7" in update.body
    assert "## Update 2026-10-03" in (r1.parent / "r2/post.md").read_text()
    assert {p.relative_to(r1): p.read_bytes() for p in r1.rglob("*") if p.is_file()} == frozen
    meta = yaml.safe_load((r1.parent / "post.yaml").read_text())
    assert meta["status"] == "published"
    assert meta["revisions"][0]["published"] == LAUNCH
    assert meta["revisions"][1] == {
        "revision": 2, "published": None, "approved_by": None, "approval": None}


@pytest.mark.parametrize("day", [1, 7, 30])
def test_recheck_schedule_uses_first_publication(day):
    pipeline = _pipeline()
    assert pipeline.due_recheck(LAUNCH, LAUNCH + timedelta(days=day), LAUNCH) == day
    assert pipeline.due_recheck(LAUNCH, LAUNCH, LAUNCH) is None
    assert pipeline.due_recheck(LAUNCH, LAUNCH + timedelta(days=day),
                                LAUNCH + timedelta(days=day)) is None


def test_replaying_same_signal_does_not_create_another_revision(replay):
    first = _prepare(replay)
    assert first is not None
    assert _prepare(replay) is None


def test_signal_identity_is_stable_across_midnight(replay, tmp_path):
    import shutil

    root, signal, data, refs = replay
    other = tmp_path / "second-checkout"
    shutil.copytree(root, other)
    first = _prepare(replay)
    second = _prepare((other, other / signal.relative_to(root), data, refs),
                      now=datetime(2026, 9, 27, 1, tzinfo=UTC))
    assert first is not None and second is not None
    assert (first.slug, first.branch) == (second.slug, second.branch)
    relative = f"blog/posts/{first.slug}/r1/breakdown.json"
    assert (root / relative).read_bytes() == (other / relative).read_bytes()


def test_no_recheck_before_publication(replay):
    assert _prepare(replay) is not None
    _week_input(replay)
    assert _prepare(replay, now=datetime(2026, 10, 3, 13, tzinfo=UTC)) is None


def test_delayed_publication_requires_the_readers_actual_schedule(replay):
    from pipeline.blog import _posts
    from release_blog.breakdown import to_bytes

    first = _prepare(replay)
    assert first is not None
    _publish_first(replay, first)
    root = replay[0]
    folder = root / "blog/posts" / first.slug
    meta = yaml.safe_load((folder / "post.yaml").read_text())
    publication = LAUNCH + timedelta(days=3)
    meta["revisions"][0]["published"] = publication
    (folder / "post.yaml").write_text(yaml.safe_dump(meta))
    with pytest.raises(ValueError, match="publication date"):
        _posts(root, public_keys=PUBLIC)
    # Before its first publication, regenerate the draft with the actual date.
    b = Breakdown.model_validate_json((folder / "r1/breakdown.json").read_bytes())
    schedule = [{"day": day, "due": (publication + timedelta(days=day)).isoformat(),
                 "revision": None} for day in (1, 7, 30)]
    b = b.model_copy(update={"recheck": b.recheck.model_copy(update={
        "first_published": publication, "schedule": schedule})})
    (folder / "r1/breakdown.json").write_bytes(to_bytes(b))
    (folder / "r1/post.md").write_text(render(b)[0])
    posts = _posts(root, public_keys=PUBLIC)
    assert len(posts) == 1
    assert "First published 2026-09-29" in posts[0].markdown
    assert "2026-10-06" in posts[0].markdown
    assert _pipeline().due_recheck(publication, date(2026, 10, 6), publication) == 7


def test_snapshot_identity_alone_is_not_material(replay):
    first = _prepare(replay)
    assert first is not None
    path = replay[0] / "blog/posts" / first.slug / "r1/breakdown.json"
    original = Breakdown.model_validate_json(path.read_bytes())
    changed = original.model_copy(update={"revision": 2, "changes_since_r1": []})
    assert _pipeline().material_changes(original, changed) == ()
    standing = original.standing[0]
    changed = original.model_copy(update={"standing": [
        standing.model_copy(update={"band": "rest" if standing.band != "rest" else "best"}),
        *original.standing[1:]]})
    assert _pipeline().material_changes(original, changed) == ("standing",)


@pytest.mark.parametrize("failure", ["corpus", "page"])
def test_failed_quality_gate_opens_no_pr(replay, failure):
    proposal = _prepare(replay)
    assert proposal is not None
    opened = []
    def corpus():
        if failure == "corpus":
            raise ValueError("corpus failed")
    if failure == "page":
        path = replay[0] / "blog/posts" / proposal.slug / "r1/post.md"
        path.write_text(path.read_text() + "An untraced number: 9999.\n")
    with pytest.raises(ValueError):
        _pipeline().review_draft(root=replay[0], proposal=proposal, public_keys=PUBLIC,
                                 run_corpus=corpus, open_pr=opened.append)
    assert opened == []


@pytest.mark.parametrize("layer", [
    "deterministic_correctness", "frozen_image_engine_recall", "output_parity",
])
@pytest.mark.parametrize("failure", ["missing", "fail"])
def test_bad_accuracy_writes_no_post(replay, layer, failure):
    root, _, data, _ = replay
    report = json.loads((root / data["accuracy"]).read_text())
    if failure == "missing":
        report["layers"] = [row for row in report["layers"] if row["name"] != layer]
    else:
        next(row for row in report["layers"] if row["name"] == layer)["status"] = "fail"
    (root / data["accuracy"]).write_text(json.dumps(report))
    message = "exact pr layers" if failure == "missing" else f"did not pass layers: {layer}"
    with pytest.raises(ValueError, match=message):
        _prepare(replay)
    assert not (root / "blog/posts").exists()


def test_unsigned_snapshot_writes_no_post(replay):
    import gzip

    root, _, data, _ = replay
    path = root / data["after"]
    envelope = json.loads(gzip.decompress(path.read_bytes()))
    envelope.pop("signature", None)
    envelope.pop("signatures", None)
    path.write_bytes(gzip.compress(json.dumps(envelope).encode()))
    with pytest.raises(ValueError, match="signature"):
        _prepare(replay)
    assert not (root / "blog/posts").exists()


@pytest.mark.parametrize("path", ["../private.gz", "/tmp/private.gz", "models/private.md"])
def test_release_inputs_cannot_reach_private_or_unrelated_paths(replay, path):
    _, signal, data, _ = replay
    data["after"] = path
    signal.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="public blog"):
        _prepare(replay)


@pytest.mark.parametrize("field", ["signal", "after", "accuracy"])
def test_public_bundle_rejects_symlinks(replay, field):
    root, signal, data, _ = replay
    target = signal if field == "signal" else root / data[field]
    retained = target.with_name(target.name + ".retained")
    target.rename(retained)
    target.symlink_to(retained.name)
    with pytest.raises(ValueError, match="symlink"):
        _prepare(replay)


def test_uncommitted_input_is_refused(replay):
    root, signal, data, _ = replay
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    git("init", "-b", "fixture-base")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "public inputs")
    _pipeline()._committed_inputs(root, signal)
    path = root / data["accuracy"]
    path.write_text(path.read_text() + "\n")
    with pytest.raises(ValueError, match="already be committed"):
        _pipeline()._committed_inputs(root, signal)


def test_optional_platform_import_failure_is_stated(replay, monkeypatch):
    pipeline = _pipeline()
    real = importlib.import_module
    def absent(name):
        if name == "release_blog.platforms":
            raise ModuleNotFoundError(name="release_blog.platforms")
        return real(name)
    monkeypatch.setattr(pipeline.importlib, "import_module", absent)
    proposal = _prepare(replay)
    assert proposal is not None
    assert "release_blog.platforms unavailable" in proposal.body


def test_update_renderer_adds_a_dated_section(replay):
    proposal = _prepare(replay)
    assert proposal is not None
    b = Breakdown.model_validate_json(
        (replay[0] / "blog/posts" / proposal.slug / "r1/breakdown.json").read_bytes())
    b = b.model_copy(update={"revision": 2})
    post, _ = render(b)
    assert "## Update 2026-09-26" in post


def test_workflow_gates_before_draft_and_uses_only_public_inputs():
    path = ROOT / ".github/workflows/release-breakdown.yml"
    assert path.is_file(), "release pipeline workflow is missing"
    workflow = yaml.safe_load(path.read_text())
    job = workflow["jobs"]["draft"]
    assert "turbobeest/modelspec-data" not in yaml.safe_dump(job)
    assert "MODELSPEC_DATA_TOKEN" not in yaml.safe_dump(job)
    scripts = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "release_blog.pipeline" in scripts
    assert "--draft" in scripts
    assert scripts.index("release_blog.pipeline") < scripts.index("gh pr create")
    assert "gh pr merge" not in scripts


def test_transport_recovers_push_success_before_pr_failure(replay, tmp_path):
    """Execute the workflow transport against real git and an offline gh fixture."""
    from dataclasses import asdict

    root, signal, data, refs = replay
    remote = tmp_path / "remote.git"
    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    git(root, "init", "-b", "fixture-base")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "public inputs")
    git(tmp_path, "init", "--bare", str(remote))
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-u", "origin", "fixture-base")
    draft = _prepare(replay)
    assert draft is not None
    scratch = tmp_path / "transport"
    scratch.mkdir()
    (scratch / "review.json").write_text(json.dumps(asdict(draft)))
    binary = tmp_path / "bin"
    binary.mkdir()
    gh = binary / "gh"
    gh.write_text(f"#!{sys.executable}\n" + '''import json, os, pathlib, sys
root = pathlib.Path(os.environ['RUNNER_TEMP'])
args = sys.argv[1:]
if args[:2] == ['pr', 'list']:
    print('[]')
elif args[:2] == ['pr', 'create']:
    if (root / 'fail-create').exists():
        sys.exit(73)
    (root / 'receipt.json').write_text(json.dumps(args))
elif args != ['auth', 'setup-git']:
    sys.exit(74)
''')
    gh.chmod(0o755)
    (scratch / "fail-create").touch()
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-breakdown.yml").read_text())
    script = workflow["jobs"]["draft"]["steps"][-1]["run"]
    env = os.environ | {"PATH": str(binary) + os.pathsep + os.environ["PATH"],
                        "RUNNER_TEMP": str(scratch), "GH_TOKEN": "offline-fixture", "CI_LOCAL_SKIP": "1"}
    failed = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=root,
                            env=env, capture_output=True, text=True)
    assert failed.returncode == 73, failed.stderr
    pushed = git(root, "rev-parse", "HEAD")
    second = tmp_path / "retry"
    git(tmp_path, "clone", "--branch", "fixture-base", str(remote), str(second))
    retry = _prepare((second, second / signal.relative_to(root), data, refs),
                     now=datetime(2026, 9, 26, 14, tzinfo=UTC))
    assert retry is not None
    (scratch / "review.json").write_text(json.dumps(asdict(retry)))
    (scratch / "fail-create").unlink()
    recovered = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=second,
                               env=env, capture_output=True, text=True)
    assert recovered.returncode == 0, recovered.stderr
    receipt = json.loads((scratch / "receipt.json").read_text())
    assert "--draft" in receipt and receipt[receipt.index("--head") + 1] == draft.branch
    assert git(second, "ls-remote", "origin", draft.branch).split()[0] == pushed


@pytest.mark.parametrize(
    ("leg", "selected", "ok"),
    [
        ({"signal": "blog/releases/a.yaml"}, "", True),
        ({"signal": "blog/releases/a.yaml"}, "blog/releases/a.yaml", True),
        ({"signal": "blog/releases/b.yaml"}, "blog/releases/a.yaml", False),
        ({"signal": "blog/releases/missing.yaml"}, "", False),
        ({"signal": "blog/releases/missing.yaml"}, "blog/releases/missing.yaml", False),
        ({"signal": "blog/releases/untracked.yaml"}, "", False),
        ({"signal": "blog/releases/link.yaml"}, "", False),
        ({"signal": "blog/releases/../a.yaml"}, "", False),
        ({"signal": "blog/releases/a.yaml", "extra": "x"}, "", False),
        ({"signal": ["blog/releases/a.yaml"]}, "", False),
        ({}, "", False),
        ({"signal": "blog/releases/a.yaml"}, "blog/releases/$(x).yaml", False),
        ({"signal": "blog/releases/" + "a" * 2000 + ".yaml"}, "", False),
    ],
)
def test_draft_job_validates_its_matrix_leg_before_using_it(tmp_path, leg, selected, ok):
    """MODEL-583: the secret-holding job recomputes the signal list and fails closed."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-breakdown.yml").read_text())
    steps = workflow["jobs"]["draft"]["steps"]
    step = next(s for s in steps if s.get("id") == "validate-job-outputs")
    # The script reads exactly these, from exactly these (MODEL-592).
    assert step["env"] == {"LEG": "${{ toJSON(matrix) }}", "SELECTED": "${{ inputs.signal }}"}
    (tmp_path / "blog/releases").mkdir(parents=True)
    for name in ("a.yaml", "b.yaml"):
        (tmp_path / "blog/releases" / name).write_text("x: 1\n")
    (tmp_path / "blog/releases/link.yaml").symlink_to("a.yaml")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "blog"], cwd=tmp_path, check=True)
    (tmp_path / "blog/releases/untracked.yaml").write_text("x: 1\n")
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    env = {"PATH": path, "LEG": json.dumps(leg), "SELECTED": selected}
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert (result.returncode == 0) is ok, result.stderr
