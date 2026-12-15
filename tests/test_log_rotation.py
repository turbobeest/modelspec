"""MODEL-599: the queue and the verification log rotate into monthly segments.

``verification/log.jsonl`` and ``verification/queue/events.jsonl`` are frozen as segment 0;
appends go to ``<stem>-YYYY-MM.jsonl`` by the UTC month of the write, and readers see the legacy
file, then the segments in name order, as one log. The append-only guard keeps a sealed segment
byte-identical, refuses a future segment and freezes the legacy file once a segment exists.
Every repository and log here is synthetic.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import scripts.append_only_guard as guard
from decision import log_segments
from decision.log_segments import (
    LogChangedError,
    append_planned,
    iter_lines,
    log_files,
    read_log,
    read_log_bytes,
    rotated_log_of,
    segment_for_write,
    snapshot,
)
from decision.model import (
    DETERMINISTIC,
    SourceRef,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
)
from decision.verify import Claim, Queue, Result, VerificationLog

NOV = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
DEC = datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch):
    """Set the clock writes are dated by."""
    def set_to(when: datetime) -> None:
        monkeypatch.setattr(log_segments, "_now", lambda: when)
    return set_to


def claim(fact_id: str, value: object = 1) -> Claim:
    return Claim(target=TargetRef(kind="fact", id=fact_id), subject="m", names=("m",),
                 field="context_window", value=value,
                 collector=VerificationActor(agent="t", model_family=DETERMINISTIC, method="t"),
                 sources=(SourceRef(source_id="s", snapshot_ref="sha256:" + "b" * 64,
                                    cited_regions=["r"]),))


def verification(fact_id: str, outcome: str, day: date) -> Verification:
    return Verification(
        target=VerificationTarget(kind="fact", id=fact_id, value_hash="sha256:" + "a" * 64),
        collector=VerificationActor(agent="collector", model_family="openai", method="t"),
        verifier=VerificationActor(agent="verifier", model_family=DETERMINISTIC, method="t"),
        method="t", outcome=outcome, date=day,
        diff="value differs" if outcome == "mismatch" else None)


# --- segment_for_write and readers -----------------------------------------------------------


def test_segment_for_write_names_the_utc_month(tmp_path):
    legacy = tmp_path / "verification" / "queue" / "events.jsonl"
    assert segment_for_write(legacy, NOV).name == "events-2026-11.jsonl"
    assert segment_for_write(legacy, DEC).name == "events-2026-12.jsonl"
    # 01:00 on 1 December at +05:00 is still November in UTC; a naive time reads as UTC.
    east = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=5)))
    assert segment_for_write(legacy, east).name == "events-2026-11.jsonl"
    assert segment_for_write(legacy, DEC.replace(tzinfo=None)).name == "events-2026-12.jsonl"
    assert segment_for_write(tmp_path / "log.jsonl", DEC).parent == tmp_path


def test_rotation_across_a_month_boundary(tmp_path, clock):
    """Writes before and after midnight UTC land in two segments; the legacy file never
    grows; the queue reads one log, in order."""
    directory = tmp_path / "verification"
    legacy = directory / "queue" / "events.jsonl"
    legacy.parent.mkdir(parents=True)
    queue = Queue(directory)
    old = json.dumps({"event": "collected", "at": "2026-10-01T00:00:00+00:00",
                      "claim": claim("a").to_dict()}, sort_keys=True) + "\n"
    legacy.write_text(old)
    clock(NOV)
    queue.file(claim("b"), at=NOV)
    clock(DEC)
    queue.checked(Result(TargetRef(kind="fact", id="b"), "cited"), at=DEC)
    assert legacy.read_text() == old
    assert [p.name for p in log_files(legacy)] == [
        "events.jsonl", "events-2026-11.jsonl", "events-2026-12.jsonl"]
    claims, _unknown = queue.pending()
    assert [c.target.id for c in claims] == ["a"]  # b was checked in December's segment
    assert queue.filed().keys() >= {("fact", "a"), ("fact", "b")}

    log = VerificationLog(directory)
    clock(NOV)
    log.append(verification("b", "verified", NOV.date()))
    clock(DEC)
    log.append(verification("b", "mismatch", NOV.date()))  # same date: the later line wins
    assert not (directory / "log.jsonl").exists()
    assert [p.name for p in log_files(directory / "log.jsonl")] == [
        "log-2026-11.jsonl", "log-2026-12.jsonl"]
    assert log.latest()[("fact", "b")].outcome == "mismatch"


def test_readers_see_the_legacy_file_then_segments_in_name_order(tmp_path):
    directory = tmp_path / "verification"
    directory.mkdir()
    lines = [verification("x", outcome, date(2026, 11, 1)).model_dump_json() + "\n"
             for outcome in ("verified", "mismatch", "verified", "unreachable")]
    # Written out of name order on purpose: the order is the name order, never the disk's.
    (directory / "log-2027-01.jsonl").write_text(lines[3])
    (directory / "log-2026-12.jsonl").write_text(lines[2])
    (directory / "log.jsonl").write_text(lines[0] + lines[1])
    (directory / "log-2026-13.jsonl").write_text("not a month: never read\n")
    (directory / "log-notes.jsonl").write_text("another stream: never read\n")
    legacy = directory / "log.jsonl"
    assert read_log(legacy) == "".join(lines)
    assert list(iter_lines(legacy)) == lines
    assert VerificationLog(directory).latest()[("fact", "x")].outcome == "unreachable"

    from decision.owner_ruling import read_json_log
    from decision.snapshot import _Compiler

    rows = read_json_log(legacy)
    assert [r["outcome"] for r in rows] == ["verified", "mismatch", "verified", "unreachable"]
    ranked = _Compiler._verification_log(rows, retire=False)
    assert [row["outcome"] for _date, _line, row in ranked.values()] == ["unreachable"]


def test_a_file_without_a_final_newline_never_runs_into_the_next(tmp_path):
    legacy = tmp_path / "events.jsonl"
    legacy.write_bytes(b'{"n": 1}')
    (tmp_path / "events-2026-12.jsonl").write_bytes(b'{"n": 2}\n')
    assert read_log(legacy) == '{"n": 1}\n{"n": 2}\n'
    assert read_log_bytes(legacy) == b'{"n": 1}\n{"n": 2}\n'


def test_queue_order_ties_keep_line_order_across_files(tmp_path):
    """Equal instants: the later line wins, and a segment's line is later than the legacy's."""
    from decision.owner_ruling import ruling_claim_events
    from decision.quarantine_clearing import queue_history
    from scripts.accuracy import _latest_collected_claims

    legacy = tmp_path / "verification" / "queue" / "events.jsonl"
    legacy.parent.mkdir(parents=True)
    at = "2026-11-20T00:00:00+00:00"
    first, second = claim("f", 1).to_dict(), claim("f", 2).to_dict()
    legacy.write_text(json.dumps({"event": "collected", "at": at, "claim": first}) + "\n")
    (legacy.parent / "events-2026-12.jsonl").write_text(
        json.dumps({"event": "collected", "at": at, "claim": second}) + "\n")
    history = queue_history(legacy, {"f"})["f"]
    assert [e["claim"]["value"] for e in history] == [1, 2]
    assert [c.value for c in _latest_collected_claims(legacy)] == [2]
    _claims, ruling_history = ruling_claim_events(legacy)
    assert ruling_history == {}  # not the ruling filer's claims; it still reads both files
    assert Queue(tmp_path / "verification").filed()[("fact", "f")].value == 2


def test_only_the_legacy_file_reads_as_before(tmp_path):
    legacy = tmp_path / "log.jsonl"
    text = verification("x", "verified", date(2026, 11, 1)).model_dump_json() + "\n"
    legacy.write_text(text)
    assert read_log(legacy) == text
    assert snapshot(legacy) == text.encode()
    assert snapshot(tmp_path / "absent.jsonl") is None
    assert read_log(tmp_path / "absent.jsonl") == ""


def test_rotated_log_of_names_only_the_two_logs_and_their_segments():
    assert rotated_log_of("verification/log.jsonl") == "verification/log.jsonl"
    assert rotated_log_of("verification/log-2026-12.jsonl") == "verification/log.jsonl"
    assert rotated_log_of("verification/queue/events-2027-01.jsonl") == \
        "verification/queue/events.jsonl"
    for other in ("verification/log-2026-13.jsonl", "verification/supersessions.jsonl",
                  "verification/queue/log-2026-12.jsonl", "models/log-2026-12.jsonl"):
        assert rotated_log_of(other) is None


# --- writes that check what was planned ----------------------------------------------------


def test_append_planned_writes_the_month_segment_only_while_the_log_is_unchanged(tmp_path):
    legacy = tmp_path / "events.jsonl"
    legacy.write_text('{"n": 1}\n')
    planned = snapshot(legacy)
    target = append_planned(legacy, planned, b'{"n": 2}\n', now=DEC)
    assert target.name == "events-2026-12.jsonl"
    assert legacy.read_text() == '{"n": 1}\n'
    assert read_log(legacy) == '{"n": 1}\n{"n": 2}\n'
    with pytest.raises(LogChangedError):  # the log moved on since ``planned``
        append_planned(legacy, planned, b'{"n": 3}\n', now=DEC)
    assert read_log(legacy) == '{"n": 1}\n{"n": 2}\n'


def test_append_planned_refuses_without_leaving_a_new_segment(tmp_path):
    legacy = tmp_path / "events.jsonl"
    legacy.write_text('{"n": 1}\n')
    with pytest.raises(LogChangedError):
        append_planned(legacy, b"", b'{"n": 2}\n', now=DEC)
    assert log_files(legacy) == [legacy]
    (tmp_path / "events-2026-12.jsonl").write_bytes(b'{"n": 2}')  # unterminated
    with pytest.raises(LogChangedError, match="final newline"):
        append_planned(legacy, snapshot(legacy), b'{"n": 3}\n', now=DEC)


def test_refile_appends_to_the_segment_against_the_whole_queue(tmp_path, clock):
    from scripts.refile_mixed_citations import Plan, append_queue

    legacy = tmp_path / "verification" / "queue" / "events.jsonl"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"n": 1}\n')
    (legacy.parent / "events-2026-11.jsonl").write_text('{"n": 2}\n')
    clock(DEC)
    plan = Plan([], legacy, snapshot(legacy), append=b'{"n": 3}\n')
    append_queue(plan)
    assert legacy.read_text() == '{"n": 1}\n'
    assert (legacy.parent / "events-2026-11.jsonl").read_text() == '{"n": 2}\n'
    assert (legacy.parent / "events-2026-12.jsonl").read_text() == '{"n": 3}\n'
    with pytest.raises(ValueError, match="changed since planning"):
        append_queue(plan)


def test_owner_ruling_snapshots_read_and_check_the_whole_log(tmp_path, clock):
    from scripts.file_owner_ruling import Snapshot, append_exact

    legacy = tmp_path / "events.jsonl"
    legacy.write_text('{"n": 1}\n')
    snap = Snapshot.read_log(legacy)
    assert snap.same()
    clock(DEC)
    append_exact(snap, b'{"n": 2}\n')
    assert legacy.read_text() == '{"n": 1}\n'
    assert not snap.same()
    assert Snapshot.read_log(legacy).lines() == [{"n": 1}, {"n": 2}]


def test_leaderboard_refresh_reads_appended_lines_across_segments(tmp_path):
    from scripts.refresh_leaderboards import _appended_log_lines

    before, after = tmp_path / "before", tmp_path / "after"
    for root in (before, after):
        (root / "verification").mkdir(parents=True)
        (root / "verification" / "log.jsonl").write_text('{"n": 1}\n')
    (after / "verification" / "log-2026-12.jsonl").write_text('{"n": 2}\n')
    assert _appended_log_lines(before, after) == [{"n": 2}]


# --- the guard ---------------------------------------------------------------------------------


def git(root: Path, *args: str, when: datetime | None = None) -> str:
    import os

    env = dict(os.environ)
    if when is not None:  # the commit's dates: the guard seals by the base commit's month
        env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = when.isoformat()
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def commit(root: Path, files: dict[str, str], when: datetime = DEC) -> str:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
        "--allow-empty", "-m", "c", when=when)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    base = commit(root, {
        "verification/log.jsonl": '{"n": 1}\n',
        "verification/queue/events.jsonl": '{"n": 1}\n',
        "verification/queue/events-2026-11.jsonl": '{"n": 2}\n',
    })
    return root, base


def found(root: Path, base: str, head: str, now: datetime = DEC) -> list[str]:
    return guard.problems(root, base, head, now)


def test_the_guard_takes_appends_to_the_current_segment(data):
    root, base = data
    head = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 3}\n',
                         "verification/log-2026-12.jsonl": '{"n": 2}\n'})
    assert found(root, base, head) == []
    later = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 3}\n{"n": 4}\n'})
    assert found(root, head, later) == []


def test_the_guard_refuses_an_edited_or_grown_sealed_segment(data):
    root, base = data
    head = commit(root, {"verification/queue/events-2026-11.jsonl": '{"n": 2}\n{"n": 3}\n'})
    assert found(root, base, head) == [
        "verification/queue/events-2026-11.jsonl: a sealed segment changed (its month ended "
        "before the base commit)"]
    edited = commit(root, {"verification/queue/events-2026-11.jsonl": '{"n": 9}\n{"n": 3}\n'})
    assert any("a sealed segment changed" in p for p in found(root, base, edited))
    assert any("edited" in p for p in found(root, base, edited))


def test_the_guard_refuses_a_new_sealed_segment(data):
    root, base = data
    head = commit(root, {"verification/log-2026-10.jsonl": '{"n": 2}\n'})
    assert found(root, base, head) == [
        "verification/log-2026-10.jsonl: a sealed segment added (its month ended before the "
        "base commit)"]


def test_the_guard_refuses_a_future_or_malformed_segment(data):
    root, base = data
    head = commit(root, {"verification/queue/events-2027-01.jsonl": '{"n": 3}\n'})
    assert found(root, base, head) == [
        "verification/queue/events-2027-01.jsonl: a segment named for a future month "
        "(2026-12 now)"]
    bad = commit(root, {"verification/log-2026-13.jsonl": '{"n": 3}\n'})
    assert "verification/log-2026-13.jsonl: a segment name that names no month" in \
        found(root, head, bad)


def test_the_guard_freezes_the_legacy_file_once_a_segment_exists(data):
    root, base = data
    grown = commit(root, {"verification/queue/events.jsonl": '{"n": 1}\n{"n": 5}\n'})
    assert found(root, base, grown) == [
        "verification/queue/events.jsonl: the legacy log is frozen once a segment exists; "
        "it changed"]
    # The verification log has no segment yet: its legacy file may still grow.
    log_grown = commit(root, {"verification/log.jsonl": '{"n": 1}\n{"n": 2}\n'})
    assert found(root, grown, log_grown) == []
    both = commit(root, {"verification/log.jsonl": '{"n": 1}\n{"n": 2}\n{"n": 3}\n',
                         "verification/log-2026-12.jsonl": '{"n": 4}\n'})
    assert found(root, log_grown, both) == [
        "verification/log.jsonl: the legacy log is frozen once a segment exists; it changed"]


def test_the_guard_still_holds_every_segment_to_the_prefix_rule(data):
    root, base = data
    head = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 3}\n{"n": 4}\n'})
    cut = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 3}\n'})
    assert found(root, head, cut) == [
        "verification/queue/events-2026-12.jsonl: truncated; 1 of 2 base line(s) not in place"]
    (root / "verification/queue/events-2026-12.jsonl").unlink()
    gone = commit(root, {})
    assert found(root, cut, gone) == [
        "verification/queue/events-2026-12.jsonl: removed (1 base line(s))"]


def test_the_guard_and_the_readers_agree_on_the_rotated_logs():
    assert guard.ROTATED == log_segments.ROTATED
    assert guard.SEGMENT_SHAPE.pattern == log_segments.SEGMENT_SHAPE.pattern
    for name in ("log-2026-12.jsonl", "log-2026-00.jsonl", "log-2026-13.jsonl", "log.jsonl",
                 "events-2026-01.jsonl", "log-x-2026-12.jsonl"):
        for legacy in ("log.jsonl", "events.jsonl"):
            assert guard.segment_month(legacy, name) == log_segments.segment_month(legacy, name)
    assert guard.month_of(NOV) == log_segments.month_of(NOV) == "2026-11"


# --- the rendered re-read restore step (a private-writer workflow) -----------------------------


def _restore_script() -> str:
    """The restore step's Python, as the workflow runs it (the YAML block's indent removed)."""
    import textwrap

    text = (Path(__file__).resolve().parents[1] / ".github/private-writers/rendered-reread.yml"
            ).read_text(encoding="utf-8")
    marker = 'python -I - "$path" "${streams[@]}" <<\'PY\'\n'
    start = text.index(marker) + len(marker)
    end = text.index("\n          PY\n", start)
    return textwrap.dedent(text[start:end])


def _run_restore(root: Path, destination: str, *pending: bytes, check: bool = True) -> int:
    """Run the step's Python with one stream per branch file, as the shell passes them."""
    import sys

    streams = []
    for number, data in enumerate(pending, 1):
        stream = root.parent / f"pending-{number}.jsonl"
        stream.write_bytes(data)
        streams.append(str(stream))
    script = root.parent / "restore.py"
    script.write_text(_restore_script())
    return subprocess.run([sys.executable, "-I", str(script), destination, *streams], cwd=root,
                          check=check, capture_output=True).returncode


def test_the_restore_step_appends_only_to_the_month_segment(tmp_path):
    root = tmp_path / "data"
    (root / "verification").mkdir(parents=True)
    legacy = root / "verification" / "log.jsonl"
    kept = verification("x", "verified", date(2026, 11, 1)).model_dump_json() + "\n"
    legacy.write_text(kept)
    new = verification("y", "verified", date(2026, 12, 2)).model_dump_json() + "\n"
    # The branch's whole log: its legacy file, then its segment.
    _run_restore(root, "verification/log.jsonl", kept.encode(), new.encode())
    assert legacy.read_text() == kept
    assert read_log(legacy) == kept + new
    # The segment of the month of the run, by segment_for_write's rule.
    assert [p.name for p in log_files(legacy)] == ["log.jsonl", segment_for_write(legacy).name]
    _run_restore(root, "verification/log.jsonl", kept.encode(), new.encode())  # idempotent
    assert read_log(legacy) == kept + new
    # A branch file without a final newline never runs into the next one: refused.
    assert _run_restore(root, "verification/log.jsonl", kept.encode().rstrip(b"\n"),
                        new.encode(), check=False) != 0
    assert read_log(legacy) == kept + new


def test_the_restore_step_still_writes_an_unrotated_stream_in_place(tmp_path):
    root = tmp_path / "data"
    (root / "verification").mkdir(parents=True)
    path = root / "verification" / "rendered-reread-attempts.jsonl"
    path.write_text('{"n": 1}\n')
    _run_restore(root, "verification/rendered-reread-attempts.jsonl", b'{"n": 1}\n{"n": 2}\n')
    assert path.read_text() == '{"n": 1}\n{"n": 2}\n'
    assert log_files(path) == [path]


# --- review round 1 ---------------------------------------------------------------------------


def test_the_precondition_compares_each_files_exact_bytes(tmp_path):
    legacy = tmp_path / "events.jsonl"
    legacy.write_bytes(b'{"n": 1}')  # unterminated: readers see it with a newline
    planned = snapshot(legacy)
    legacy.write_bytes(b'{"n": 1}\n')  # reads the same, but the bytes changed
    assert read_log_bytes(legacy) == planned
    with pytest.raises(LogChangedError):
        append_planned(legacy, planned, b'{"n": 2}\n', now=DEC)
    planned = snapshot(legacy)
    (tmp_path / "events-2026-11.jsonl").write_bytes(b"")  # a new empty segment is a change
    with pytest.raises(LogChangedError):
        append_planned(legacy, planned, b'{"n": 2}\n', now=DEC)


def test_the_lock_is_reentrant_and_every_write_takes_it(tmp_path, clock):
    from decision.log_segments import _HELD, log_lock

    legacy = tmp_path / "verification" / "queue" / "events.jsonl"
    clock(DEC)
    seen = []
    original = log_segments._append_segment

    def spy(*args, **kwargs):
        seen.append(dict(_HELD))
        return original(*args, **kwargs)

    with log_lock(legacy):
        log_segments._append_segment = spy
        try:
            Queue(tmp_path / "verification").file(claim("a"), at=DEC)  # re-enters the lock
        finally:
            log_segments._append_segment = original
    assert seen and all(count >= 2 for held in seen for count in held.values())
    assert _HELD == {}
    assert len(read_log(legacy).splitlines()) == 1


def test_the_site_loader_reads_the_segments(tmp_path):
    from pipeline.load import _correction_inputs

    directory = tmp_path / "verification"
    directory.mkdir()
    (directory / "log.jsonl").write_text(
        verification("x", "verified", date(2026, 11, 1)).model_dump_json() + "\n")
    (directory / "log-2026-12.jsonl").write_text(
        verification("x", "unreachable", date(2026, 11, 1)).model_dump_json() + "\n")
    _log, verdicts, _cutoff = _correction_inputs(tmp_path, None)
    assert [row["outcome"] for _d, _l, row in verdicts.values()] == ["unreachable"]


def test_the_guard_refuses_a_rotated_log_file_the_head_lacks(data):
    root, base = data
    head = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 3}\n'})
    assert guard.worktree_problems(root, head) == []
    (root / "verification/log-2026-11.jsonl").write_text('{"n": 9}\n')  # untracked
    (root / "verification/queue/events-2027-01.jsonl").write_text('{"n": 9}\n')
    (root / "verification/other.jsonl").write_text('{"n": 9}\n')  # not a rotated log's file
    assert guard.worktree_problems(root, head) == [
        "verification/log-2026-11.jsonl: a file of a rotated log in the working tree that the "
        "head lacks",
        "verification/queue/events-2027-01.jsonl: a file of a rotated log in the working tree "
        "that the head lacks",
    ]


# --- review round 2 ---------------------------------------------------------------------------


def test_the_lock_excludes_another_thread(tmp_path):
    import threading

    from decision.log_segments import log_lock

    legacy = tmp_path / "events.jsonl"
    order: list[str] = []
    held, release = threading.Event(), threading.Event()

    def first() -> None:
        with log_lock(legacy):
            order.append("first in")
            held.set()
            release.wait(5)
            order.append("first out")

    def second() -> None:
        held.wait(5)
        with log_lock(legacy):
            order.append("second in")

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    held.wait(5)
    threads[1].join(0.3)  # the second thread must still be waiting
    assert order == ["first in"]
    release.set()
    for thread in threads:
        thread.join(5)
    assert order == ["first in", "first out", "second in"]


def test_an_absent_log_is_not_an_empty_segment(tmp_path):
    legacy = tmp_path / "events.jsonl"
    planned = snapshot(legacy)
    assert planned is None
    (tmp_path / "events-2026-11.jsonl").write_bytes(b"")
    with pytest.raises(LogChangedError):
        append_planned(legacy, planned, b'{"n": 1}\n', now=DEC)


def test_an_append_reads_only_the_open_segment(tmp_path, clock, monkeypatch):
    legacy = tmp_path / "verification" / "queue" / "events.jsonl"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"n": 1}\n')
    clock(DEC)
    read = []
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: read.append(self.name) or original(self))
    Queue(tmp_path / "verification").file(claim("a"), at=DEC)
    assert "events.jsonl" not in read  # the frozen history is not reread to append
    assert legacy.read_text() == '{"n": 1}\n'


def test_log_locks_take_directories_in_path_order(tmp_path):
    from decision.log_segments import _HELD, log_locks

    queue = tmp_path / "verification" / "queue" / "events.jsonl"
    log = tmp_path / "verification" / "log.jsonl"
    with log_locks(queue, log, queue):
        assert sorted(_HELD) == sorted({str(queue.parent.resolve()), str(log.parent.resolve())})
    assert _HELD == {}


def test_the_guard_refuses_a_symlink_above_a_rotated_log_the_head_lacks(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    head = commit(root, {"verification/log.jsonl": '{"n": 1}\n'})  # no queue in the head
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "events-2026-10.jsonl").write_text('{"n": 9}\n')
    (root / "verification" / "queue").symlink_to(elsewhere)
    assert guard.worktree_problems(root, head) == [
        "verification/queue: a symlink in the working tree above a rotated log "
        "(verification/queue/events.jsonl)"]


# --- review round 3 ---------------------------------------------------------------------------


def test_the_guard_requires_regular_files_and_real_directories_in_the_head(data):
    root, base = data
    sha = git(root, "rev-parse", "HEAD")
    # A submodule where the open segment would be, and a symlink where the queue's directory is.
    git(root, "update-index", "--add", "--cacheinfo",
        f"160000,{sha},verification/log-2026-12.jsonl")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "s",
        when=DEC)
    head = git(root, "rev-parse", "HEAD")
    assert found(root, base, head) == [
        "verification/log-2026-12.jsonl: a segment that is not a regular file"]
    other = root.parent / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    first = commit(other, {"verification/log.jsonl": '{"n": 1}\n'})
    (other / "verification" / "queue").symlink_to(root.parent)
    second = commit(other, {})
    assert "verification/queue: not a directory in the head, above a rotated log " \
        "(verification/queue/events.jsonl)" in found(other, first, second)


def test_refile_refuses_when_the_verification_log_changed_since_planning(tmp_path, clock):
    from scripts.refile_mixed_citations import Plan, apply

    queue = tmp_path / "verification" / "queue" / "events.jsonl"
    log = tmp_path / "verification" / "log.jsonl"
    queue.parent.mkdir(parents=True)
    queue.write_text('{"n": 1}\n')
    log.write_text('{"v": 1}\n')
    clock(DEC)
    plan = Plan([], queue, snapshot(queue), append=b'{"n": 2}\n', log_path=log,
                log_bytes=snapshot(log))
    VerificationLog(tmp_path / "verification").append(
        verification("x", "verified", date(2026, 12, 1)))
    with pytest.raises(ValueError, match="verification log changed"):
        apply(plan)
    assert read_log(queue) == '{"n": 1}\n'


# --- sealing follows the base commit's month (independent review) -----------------------------

NOV_30_NOON = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
NOV_30_2359 = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
DEC_31 = datetime(2026, 12, 31, 18, 0, tzinfo=UTC)
JAN_1 = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)


@pytest.fixture
def november(tmp_path):
    """A data checkout whose main was last written in November."""
    root = tmp_path / "data"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"verification/queue/events.jsonl": '{"n": 0}\n',
                  "verification/queue/events-2026-10.jsonl": '{"n": 1}\n'},
           datetime(2026, 10, 20, tzinfo=UTC))
    commit(root, {"verification/queue/events-2026-11.jsonl": '{"n": 2}\n'},
           datetime(2026, 11, 25, tzinfo=UTC))
    return root


def edit_october(root: Path, base: str, when: datetime) -> list[str]:
    """Edit the October segment on top of ``base``: sealed relative to a November base."""
    return edit_segment(root, base, "verification/queue/events-2026-10.jsonl", when)


def test_main_appended_in_november_passes_on_the_1st(november, monkeypatch):
    """The reviewer's replay: two November commits append to November's segment. A writer's
    prepare step (no base: main against its parent) passes on 30 November and on 1 December."""
    root = november
    head = commit(root, {"verification/queue/events-2026-11.jsonl": '{"n": 2}\n{"n": 3}\n'},
                  NOV_30_NOON)
    git(root, "update-ref", "refs/remotes/origin/main", head)
    for name in ("GITHUB_EVENT_NAME", "GITHUB_EVENT_PATH", "GITHUB_BASE_REF",
                 "MODELSPEC_APPEND_ONLY_BASE"):
        monkeypatch.delenv(name, raising=False)
    assert guard.check(root, head=head, now=NOV_30_NOON) == []
    assert guard.check(root, head=head, now=DEC) == []
    parent = git(root, "rev-parse", f"{head}^1")
    assert any("a sealed segment changed" in p
               for p in edit_october(root, parent, DEC))


def test_a_run_that_crosses_midnight(november):
    """A run starts at 23:59 on 30 November (its base is main then) and writes on both sides of
    midnight: an append to November's segment and December's first lines. Checked before and
    after midnight, it passes; December's segment before midnight is a future month."""
    root = november
    base = git(root, "rev-parse", "HEAD")
    head = commit(root, {"verification/queue/events-2026-11.jsonl": '{"n": 2}\n{"n": 3}\n'},
                  NOV_30_2359)
    assert guard.problems(root, base, head, NOV_30_2359) == []
    assert guard.problems(root, base, head, DEC) == []
    later = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 4}\n'}, DEC)
    assert guard.problems(root, base, later, DEC) == []
    assert guard.problems(root, base, later, NOV_30_2359) == [
        "verification/queue/events-2026-12.jsonl: a segment named for a future month "
        "(2026-11 now)"]
    assert any("a sealed segment changed" in p for p in edit_october(root, base, DEC))


def test_a_pull_request_green_on_the_31st_and_merged_on_the_1st(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"verification/queue/events.jsonl": '{"n": 0}\n',
                  "verification/queue/events-2026-11.jsonl": '{"n": 1}\n'},
           datetime(2026, 11, 20, tzinfo=UTC))
    base = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 2}\n'},
                  datetime(2026, 12, 30, tzinfo=UTC))
    git(root, "checkout", "-q", "-b", "pr")
    pr = commit(root, {"verification/queue/events-2026-12.jsonl": '{"n": 2}\n{"n": 3}\n'},
                DEC_31)
    assert guard.problems(root, base, pr, DEC_31) == []  # green on the 31st
    git(root, "checkout", "-q", "main")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "--no-ff",
        "-m", "merge", "pr", when=JAN_1)
    merged = git(root, "rev-parse", "HEAD")
    assert guard.problems(root, base, merged, JAN_1) == []  # the push: before -> after
    assert guard.problems(root, base, pr, JAN_1) == []  # the PR re-checked on the 1st
    # The 1st's own prepare step: the merge against its first parent.
    assert guard.problems(root, git(root, "rev-parse", f"{merged}^1"), merged, JAN_1) == []
    # Still refused: November's segment is sealed relative to the December base.
    assert any("a sealed segment changed" in p
               for p in edit_segment(root, base, "verification/queue/events-2026-11.jsonl", JAN_1))


def edit_segment(root: Path, base: str, path: str, when: datetime) -> list[str]:
    """Rewrite a segment's line on top of ``base``, committed at ``when``; the guard's lines."""
    git(root, "checkout", "-q", "-B", "edit", base)
    head = commit(root, {path: '{"n": 9}\n'}, when)
    git(root, "checkout", "-q", "main")
    return guard.problems(root, base, head, when)
