"""The post-announcement benchmark takeaway draft (MODEL-699).

Every test builds real signed snapshots and runs the real decision engine,
with the fixtures of ``tests/test_release_blog.py``.
"""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import unquote

import pytest

from pipeline import surface_lint
from release_blog import policy, takeaway
from release_blog.__main__ import main
from release_blog.gates import BreakdownError, load_signed
from release_blog.render import untraced_numbers
from release_blog.tone import refused_words
from tests import test_release_blog as sample

_SNAPSHOT_URL = re.compile(
    r"https://modelspec\.dev/api/decision/snapshots/snap_[0-9a-f]{16}\.json\.gz")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("takeaway")
    after = load_signed(sample._write(root / "after.json.gz", with_new=True),
                        public_keys=sample.PUBLIC)
    before = load_signed(sample._write(root / "before.json.gz", with_new=False),
                         public_keys=sample.PUBLIC)
    return after, sample._build(after, before)


def _draft(built, **kw) -> str:
    after, breakdown = built
    return takeaway.render_takeaway(breakdown, after, **kw)


def _section(text: str, heading: str) -> str:
    return text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]


def test_same_inputs_give_the_same_bytes(built) -> None:
    assert _draft(built) == _draft(built)


def test_draft_separates_independent_readings_from_lab_figures(built) -> None:
    post = _draft(built)
    independent = _section(post, "Independent benchmarks")
    lab = _section(post, "Lab-reported figures (provisional)")
    assert "`livecodebench`" in independent and "`livecodebench`" not in lab
    assert "`cursorbench`" in lab and "`cursorbench`" not in independent
    assert "no independent reading yet" in lab
    assert "55%" not in independent


def test_sparse_independent_coverage_is_flagged(built) -> None:
    after, breakdown = built
    claims = breakdown.claims_vs_evidence
    thin = breakdown.model_copy(update={"claims_vs_evidence": claims.model_copy(update={
        "claims": [row for row in claims.claims if row.benchmark == "cursorbench"],
        "unreported": []})})
    summary = takeaway.evidence_summary(thin)
    assert summary.thin and summary.independent == 0 and summary.unread == 1
    post = takeaway.render_takeaway(thin, after)
    assert "**Thin evidence.**" in post
    assert "No independent reading" in _section(post, "Independent benchmarks")


def test_broad_independent_coverage_is_not_flagged(built) -> None:
    _, breakdown = built
    claims = breakdown.claims_vs_evidence
    covered = breakdown.model_copy(update={
        "claims_vs_evidence": claims.model_copy(update={
            "claims": [row for row in claims.claims if row.status == "read"]}),
        "standing": [row for row in breakdown.standing if row.band != "thin"]})
    summary = takeaway.evidence_summary(covered)
    assert summary.independent >= takeaway.MIN_INDEPENDENT_BENCHMARKS
    assert not summary.thin and summary.reasons == ()


def test_draft_shows_cost_per_task_and_the_pareto_comparison(built) -> None:
    post = _draft(built, prior="lab/beta")
    cost = _section(post, "Cost per task")
    assert "sambanova/lab/alpha/global/standard" in cost
    front = _section(post, "Capability against cost")
    assert "`lab/alpha`" in front and "`lab/beta`" in front and "`lab/gamma`" in front
    assert "prior generation" in front


def test_pareto_frontier_keeps_only_undominated_points() -> None:
    points = {"a": (3.0, 2.0), "b": (2.0, 1.0), "c": (1.0, 3.0), "d": (3.0, 2.0)}
    assert takeaway.frontier(points) == {"a", "b", "d"}


@pytest.mark.parametrize("prior", ["lab/nobody", "lab/alpha"])
def test_an_unusable_prior_model_is_refused(built, prior) -> None:
    with pytest.raises(BreakdownError):
        _draft(built, prior=prior)


def test_snapshot_and_decide_links_are_public_and_reproducible(built) -> None:
    after, breakdown = built
    post = _draft(built)
    assert _SNAPSHOT_URL.search(post).group(0).endswith(f"/{after.snapshot_id}.json.gz")
    links = re.findall(r"https://modelspec\.dev/decide/details/#s=([A-Za-z0-9+/=]+)", post)
    assert links
    spec = json.loads(unquote(base64.b64decode(links[0]).decode("ascii")))
    assert spec["basis"] == "estimate" and spec["domain"] in {
        row.domain.id for row in breakdown.standing}
    assert {"f": "facet", "facet": "model.class", "op": "=",
            "value": "text-generator"} in spec["conds"]
    for ref in breakdown.decisions:
        if ref.purpose.startswith("standing."):
            assert ref.decision_id in post and ref.spec_hash in post


def test_a_snapshot_other_than_the_breakdowns_is_refused(built, tmp_path) -> None:
    _, breakdown = built
    other = load_signed(sample._write(tmp_path / "other.json.gz", with_new=False),
                        public_keys=sample.PUBLIC)
    with pytest.raises(BreakdownError):
        takeaway.render_takeaway(breakdown, other)


def test_draft_passes_the_blog_and_surface_lint_gates(built) -> None:
    _, breakdown = built
    post = _draft(built)
    names = [breakdown.model.name, *breakdown.names.values()]
    assert untraced_numbers(post, allowed=names) == []
    assert refused_words(post) == []
    assert not [name for name in surface_lint.COMPETITORS if name.lower() in post.lower()]
    assert policy.prose_violations(post) == []


def _retain(root, snapshot_id: str, *, with_new: bool = True):
    """A file under ``root/blog/snapshots/`` carrying ``snapshot_id``'s name."""
    path = root / "blog" / "snapshots" / f"{snapshot_id}.json.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    return sample._write(path, with_new=with_new)


def test_write_takeaway_lands_under_blog_once_the_snapshot_is_retained(built, tmp_path) -> None:
    after, breakdown = built
    _retain(tmp_path, after.snapshot_id)
    path = takeaway.write_takeaway(breakdown, after, root=tmp_path, public_keys=sample.PUBLIC)
    assert path.relative_to(tmp_path).parts[:2] == ("blog", "takeaways")
    assert "Draft only" in path.read_text(encoding="utf-8")
    with pytest.raises(BreakdownError, match="replace"):
        takeaway.write_takeaway(breakdown, after, root=tmp_path, public_keys=sample.PUBLIC)


@pytest.mark.parametrize("retained", ["nothing", "another snapshot", "not a snapshot", "symlink"])
def test_write_takeaway_refuses_an_unretained_snapshot(built, tmp_path, retained) -> None:
    after, breakdown = built
    root = tmp_path / "repo"
    root.mkdir()
    if retained == "another snapshot":
        _retain(root, after.snapshot_id, with_new=False)
    elif retained == "not a snapshot":
        _retain(root, after.snapshot_id).write_bytes(b"junk")
    elif retained == "symlink":
        outside = sample._write(tmp_path / "private.json.gz", with_new=True)
        link = root / "blog" / "snapshots" / f"{after.snapshot_id}.json.gz"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
    with pytest.raises((BreakdownError, ValueError)):
        takeaway.write_takeaway(breakdown, after, root=root, public_keys=sample.PUBLIC)
    assert not (root / "blog" / "takeaways").exists()


def test_cli_writes_the_takeaway_from_signed_snapshots(tmp_path, monkeypatch) -> None:
    after = sample._write(tmp_path / "after.json.gz", with_new=True)
    loaded = load_signed(after, public_keys=sample.PUBLIC)
    report = tmp_path / "accuracy.json"
    report.write_text(json.dumps({
        "profile": "pr", "status": "pass", "snapshot": loaded.snapshot_id,
        "layers": [{"name": name, "status": "pass"} for name in (
            "deterministic_correctness", "frozen_image_engine_recall", "output_parity")]}))
    monkeypatch.setattr("release_blog.gates.load_public_keys", lambda: sample.PUBLIC)
    args = ["takeaway", "--model", sample.NEW, "--after", str(after),
            "--accuracy", str(report), "--root", str(tmp_path)]
    assert main(args) == 2
    assert not (tmp_path / "blog" / "takeaways").exists()
    _retain(tmp_path, loaded.snapshot_id)
    assert main(args) == 0
    assert list((tmp_path / "blog" / "takeaways").glob("*/takeaway.md"))
