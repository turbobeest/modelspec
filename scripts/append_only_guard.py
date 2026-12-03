"""Every evidence log in the private data is append-only (MODEL-491, orchestrator 2026-11-27).

A log's bytes at the trusted base must be a byte prefix of its bytes at the head: no line edited
(its hash recomputed or not), deleted or reordered, no log removed, its file mode unchanged, and
no symlink at a log path or in any directory above it. A pure append passes, and so does a merge
of main that puts main's lines first. The logs are every JSONL file under ``verification/`` (the
verification log, the queue, the rule-15 attempt log, the clearing, ruling, supersession and
re-read logs) and under ``reports/evidence-reread/``.

Both sides are read as raw git objects (``git ls-tree`` and ``git cat-file``), never through the
filesystem, and the working tree must hold exactly the head's logs. The base is an explicit full
commit SHA, never a branch name (``resolve_base``):

- ``--base`` or ``MODELSPEC_APPEND_ONLY_BASE``;
- in a pull request, the event's ``pull_request.base.sha`` (the trusted base, not a merge base:
  a stale branch cannot drop rows main added after it branched);
- on a push, the event's ``before``;
- otherwise the commit ``refs/remotes/origin/<default branch>`` names, or, when that is the
  head itself, the head's first parent.

Two logs are rotated into monthly segments (MODEL-599, ``decision.log_segments``):
``verification/log.jsonl`` and ``verification/queue/events.jsonl`` are frozen as segment 0,
and appends go to ``<stem>-YYYY-MM.jsonl`` beside them, by the UTC month of the write. Each
segment is a log under the rule above, and three more rules hold:

- a sealed segment (named for a month before the month of the base commit, by its committer
  date in UTC) is byte-identical to the base's, and a sealed segment the base lacks is refused:
  no write lands in a month that had closed when the base was made. Sealing follows the base,
  never the clock, so an append made in the base's month still passes when the check runs
  after midnight (a run that crosses it, a PR merged on the 1st, a writer's prepare step on
  the 1st whose base is the last commit of the month before);
- a segment named for a month after the clock's (UTC, at the check) is refused, as is a name
  of that shape that names no month (the readers would skip it);
- once any segment of a log exists in the head, its legacy file is byte-identical to the
  base's (or absent from both): it may no longer grow.

The head must contain the base, and the base must not be the head: either refuses. The data
workflows run it at the pin through ``scripts/prepare_data_writer.py``; it also runs by hand:

    python scripts/append_only_guard.py --data <private checkout> [--base SHA] [--head SHA]

Output names a log, what broke and counts, never a line's content.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

#: The logs the rule covers: directory prefix, and whether files in subdirectories count.
LOG_ROOTS = (("verification/", True), ("reports/evidence-reread/", False))
NEWLINE = b"\n"
_SHA = re.compile(r"[0-9a-f]{40}")
SYMLINK = "120000"
#: Regular file modes in a git tree.
REGULAR = ("100644", "100755")


#: The rotated logs (MODEL-599). The guard stands alone (no engine import, so a copy of it runs
#: anywhere); ``tests/test_log_rotation.py`` holds these equal to ``decision.log_segments``.
ROTATED = ("verification/log.jsonl", "verification/queue/events.jsonl")
#: ``<stem>-YYYY-MM.jsonl`` with any two digits; ``segment_month`` accepts only months 01-12.
SEGMENT_SHAPE = re.compile(r"(?P<stem>.+)-(?P<month>\d{4}-\d{2})\.jsonl")
_MONTH = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")


def month_of(when: datetime | None = None) -> str:
    """``YYYY-MM`` of an instant in UTC (naive reads as UTC); none is now."""
    when = when or datetime.now(UTC)
    when = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    return f"{when.year:04d}-{when.month:02d}"


def segment_month(legacy_name: str, name: str) -> str | None:
    """The month ``name`` is a segment of ``legacy_name`` for, or ``None``."""
    found = SEGMENT_SHAPE.fullmatch(name)
    if not found or f"{found['stem']}.jsonl" != legacy_name or not _MONTH.fullmatch(
            found["month"]):
        return None
    return found["month"]


class BaseUnresolvedError(ValueError):
    """The trusted base cannot be shown: the check fails closed."""


def is_log(path: str) -> bool:
    """Whether a repository path is one of the append-only evidence logs."""
    if not path.endswith(".jsonl"):
        return False
    for prefix, nested in LOG_ROOTS:
        if path.startswith(prefix) and (nested or "/" not in path[len(prefix):]):
            return True
    return False


def _git(data: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(data), *args], check=True,
                          capture_output=True).stdout


def _commit(data: Path, rev: str) -> str:
    """The full SHA of a commit named by a full SHA or an explicit ``refs/...`` name."""
    try:
        sha = _git(data, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").decode().strip()
    except subprocess.CalledProcessError:
        raise BaseUnresolvedError(f"{rev!r} is not a commit of the checkout") from None
    if not _SHA.fullmatch(sha):
        raise BaseUnresolvedError("the base is not one full commit SHA")
    return sha


def _exact_ref(data: Path, ref: str) -> str:
    """The full SHA the exact ref ``ref`` names (``git show-ref --verify``), never a ref that
    only ends with that name: ``rev-parse`` would also take a local branch called
    ``refs/remotes/origin/main`` (``refs/heads/refs/remotes/origin/main``). Absent refuses."""
    try:
        out = _git(data, "show-ref", "--verify", ref).decode().split()
    except subprocess.CalledProcessError:
        raise BaseUnresolvedError(f"{ref} is not in the checkout") from None
    if len(out) != 2 or out[1] != ref or not _SHA.fullmatch(out[0]):
        raise BaseUnresolvedError(f"{ref} does not name one commit")
    return out[0]


def _event() -> dict:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BaseUnresolvedError("the event payload cannot be read") from None


def resolve_base(data: Path, head: str, explicit: str | None = None) -> str:
    """The trusted base commit, as a full SHA, or ``BaseUnresolvedError``. See the module text."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    explicit = explicit or os.environ.get("MODELSPEC_APPEND_ONLY_BASE")
    if explicit:
        if not _SHA.fullmatch(explicit):
            raise BaseUnresolvedError("an explicit base must be one full lowercase commit SHA")
        base = _commit(data, explicit)
    elif event_name in ("pull_request", "pull_request_target"):
        sha = str(((_event().get("pull_request") or {}).get("base") or {}).get("sha") or "")
        if not _SHA.fullmatch(sha):
            raise BaseUnresolvedError("the pull request event names no base SHA")
        base = _commit(data, sha)
    elif event_name == "push":
        sha = str(_event().get("before") or "")
        if not _SHA.fullmatch(sha) or set(sha) == {"0"}:
            raise BaseUnresolvedError("the push event names no earlier commit")
        base = _commit(data, sha)
    else:
        branch = os.environ.get("GITHUB_BASE_REF") or str(
            (_event().get("repository") or {}).get("default_branch") or "main")
        base = _commit(data, _exact_ref(data, f"refs/remotes/origin/{branch}"))
        if base == head:
            try:
                base = _commit(data, f"{head}^1")
            except BaseUnresolvedError:
                raise BaseUnresolvedError(
                    "the head has no earlier commit to compare with") from None
    if base == head:
        raise BaseUnresolvedError("the base is the head itself; the check would be vacuous")
    try:
        _git(data, "merge-base", "--is-ancestor", base, head)
    except subprocess.CalledProcessError:
        raise BaseUnresolvedError("the checked-out head does not contain the base commit") from None
    return base


def _tree(data: Path, rev: str) -> dict[str, tuple[str, str]]:
    """Path -> (mode, object id) for every entry of the commit's tree, recursively."""
    out: dict[str, tuple[str, str]] = {}
    raw = _git(data, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0")
    for entry in raw:
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        mode, _kind, oid = meta.decode().split(" ")
        out[path.decode()] = (mode, oid)
    return out


def _symlinked(path: str, tree: dict[str, tuple[str, str]]) -> bool:
    """Whether the log path, or any directory above it, is a symlink in the tree."""
    parts = path.split("/")
    return any(tree.get("/".join(parts[:n]), ("", ""))[0] == SYMLINK
               for n in range(1, len(parts) + 1))


def _blob(data: Path, oid: str) -> bytes:
    return _git(data, "cat-file", "blob", oid)


def _kind(old: bytes, new: bytes) -> tuple[str, int]:
    """What broke the prefix, and how many of the base's lines are not in place."""
    before, after = old.splitlines(keepends=True), new.splitlines(keepends=True)
    moved = sum(1 for a, b in zip(before, after) if a != b) + max(0, len(before) - len(after))
    if not Counter(before) - Counter(after):
        return "reordered", moved  # every base line is still there, not in its place
    if old.startswith(new):
        return "truncated", moved
    if len(after) < len(before):
        return "deleted lines", moved
    return "edited", moved


def commit_month(data: Path, rev: str) -> str:
    """``YYYY-MM`` of a commit's committer date, in UTC."""
    stamp = int(_git(data, "show", "-s", "--format=%ct", rev).decode().strip())
    return month_of(datetime.fromtimestamp(stamp, UTC))


def rotation_problems(old_tree: dict[str, tuple[str, str]], new_tree: dict[str, tuple[str, str]],
                      now: datetime | None = None, *, base_month: str | None = None
                      ) -> list[str]:
    """MODEL-599's rules for the rotated logs: a segment named for a month before
    ``base_month`` (the base commit's month, UTC) is sealed and byte-identical; none is named
    for a month after the clock's (``now``, default the clock) or for no month; the legacy file
    is frozen once any segment exists. Without ``base_month`` the clock's month seals. Object
    ids compare bytes: equal ids are equal bytes."""
    current = month_of(now)
    sealed_before = base_month or current
    out: list[str] = []
    for legacy in ROTATED:
        directory, _, name = legacy.rpartition("/")
        stem = name[:-len(".jsonl")]
        # The log's directory and every directory above it are directories in the head: a
        # recursive tree lists only non-tree entries, so any entry at one of them is a symlink,
        # a submodule or a file standing where the readers look for the log.
        parts = directory.split("/")
        for n in range(1, len(parts) + 1):
            above = "/".join(parts[:n])
            if above in new_tree:
                out.append(f"{above}: not a directory in the head, above a rotated log ({legacy})")
        if legacy in new_tree and new_tree[legacy][0] not in REGULAR:
            out.append(f"{legacy}: a rotated log that is not a regular file")
        found = False
        for path in sorted(new_tree):
            head, _, tail = path.rpartition("/")
            if head != directory:
                continue
            shape = SEGMENT_SHAPE.fullmatch(tail)
            if not shape or shape["stem"] != stem:
                continue
            if new_tree[path][0] not in REGULAR:
                out.append(f"{path}: a segment that is not a regular file")
                continue
            month = segment_month(name, tail)
            if month is None:
                out.append(f"{path}: a segment name that names no month")
                continue
            found = True
            if month > current:
                out.append(f"{path}: a segment named for a future month ({current} now)")
            elif month < sealed_before and old_tree.get(path) != new_tree[path]:
                change = "added" if path not in old_tree else "changed"
                out.append(f"{path}: a sealed segment {change} "
                           "(its month ended before the base commit)")
        if found and old_tree.get(legacy, ("", ""))[1] != new_tree.get(legacy, ("", ""))[1]:
            out.append(f"{legacy}: the legacy log is frozen once a segment exists; it changed")
    return out


def problems(data: Path, base: str, head: str, now: datetime | None = None) -> list[str]:
    """Every append-only break between two commits, one line per log: its path, what broke and
    counts. Raw git objects on both sides; a symlink or a mode change is a break. The rotated
    logs' rules (``rotation_problems``) are judged by the UTC month of ``now``."""
    old_tree, new_tree = _tree(data, base), _tree(data, head)
    out: list[str] = rotation_problems(old_tree, new_tree, now,
                                       base_month=commit_month(data, base))
    for path in sorted(p for p in set(old_tree) | set(new_tree) if is_log(p)):
        if _symlinked(path, new_tree) or (path in old_tree and old_tree[path][0] == SYMLINK):
            out.append(f"{path}: a symlink at the log or a directory above it")
            continue
        if path not in old_tree:
            continue  # a new log: nothing to keep
        old_mode, old_oid = old_tree[path]
        old = _blob(data, old_oid)
        lines = old.count(NEWLINE)
        if path not in new_tree:
            out.append(f"{path}: removed ({lines} base line(s))")
            continue
        new_mode, new_oid = new_tree[path]
        if new_mode != old_mode:
            out.append(f"{path}: file mode changed")
            continue
        new = _blob(data, new_oid)
        if not new.startswith(old):
            kind, moved = _kind(old, new)
            out.append(f"{path}: {kind}; {moved} of {lines} base line(s) not in place")
    # A symlink planted above the logs in the head (a directory turned into a link) hides them.
    for path in sorted(p for p, (mode, _o) in new_tree.items() if mode == SYMLINK):
        if any(is_log(o) and (o == path or o.startswith(path + "/")) for o in old_tree):
            out.append(f"{path}: a symlink at the log or a directory above it")
    return sorted(set(out))


def worktree_problems(data: Path, head: str) -> list[str]:
    """The working tree must hold exactly the head's logs, with no symlink on the way: the build
    reads the files, so a local edit or link would bypass the commit check."""
    tree = _tree(data, head)
    out: list[str] = []
    for path, (_mode, oid) in sorted(tree.items()):
        if not is_log(path):
            continue
        target = data
        linked = False
        for part in path.split("/"):
            target = target / part
            if target.is_symlink():
                linked = True
                break
        if linked:
            out.append(f"{path}: a symlink in the working tree")
        elif not target.is_file() or target.read_bytes() != _blob(data, oid):
            out.append(f"{path}: the working tree differs from the head")
    # MODEL-599: the readers take every file of a rotated log on disk, so a legacy file or a
    # segment the head lacks (untracked or ignored) would be read without any check above.
    for legacy in ROTATED:
        directory, _, name = legacy.rpartition("/")
        folder, linked = data, False
        for part in directory.split("/"):
            folder = folder / part
            if folder.is_symlink():
                linked = True
                break
        if linked:  # whether or not the head has any file of this log
            out.append(f"{folder.relative_to(data).as_posix()}: a symlink in the working tree "
                       f"above a rotated log ({legacy})")
            continue
        if not folder.is_dir():
            continue
        stem = name[:-len(".jsonl")]
        for entry in sorted(folder.iterdir(), key=lambda p: p.name):
            shape = SEGMENT_SHAPE.fullmatch(entry.name)
            if entry.name != name and not (shape and shape["stem"] == stem):
                continue
            rel = f"{directory}/{entry.name}"
            if rel not in tree:
                out.append(f"{rel}: a file of a rotated log in the working tree that the head "
                           "lacks")
    return sorted(set(out))


def check(data: Path, base: str | None = None, head: str | None = None,
          now: datetime | None = None) -> list[str]:
    """Resolve the base, then every break: commits and working tree. ``BaseUnresolvedError`` when
    the base cannot be shown."""
    head_sha = _commit(data, head or "HEAD")
    base_sha = resolve_base(data, head_sha, base)
    return problems(data, base_sha, head_sha, now) + (worktree_problems(data, head_sha)
                                                 if head is None else [])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--base", help="the trusted base commit, one full SHA")
    parser.add_argument("--head", help="the head commit (default: HEAD and the working tree)")
    args = parser.parse_args(argv)
    try:
        found = check(args.data, args.base, args.head)
    except BaseUnresolvedError as error:
        print(f"append-only guard: {error}", file=sys.stderr)
        return 2
    for line in found:
        print(f"append-only guard: {line}", file=sys.stderr)
    print(f"append-only guard: {len(found)} log(s) broke the append-only rule")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
