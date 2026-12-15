"""Monthly segments of the two large append-only logs (MODEL-599).

``verification/log.jsonl`` and ``verification/queue/events.jsonl`` are frozen as segment 0
(the legacy file). Every new append goes to a segment named for the UTC month of the write,
``<stem>-YYYY-MM.jsonl`` beside the legacy file (``verification/log-2026-12.jsonl``,
``verification/queue/events-2026-12.jsonl``), chosen by ``segment_for_write``. Readers read
one log through ``read_log`` (or ``iter_lines`` / ``log_files``): the legacy file first, then
the segments in name order, which is month order. Line order is therefore the order the lines
were written in, so every latest-wins and tie-on-later-line rule reads as it did on one file.

``scripts/append_only_guard.py`` keeps each file a byte prefix of itself, keeps a sealed
(past-month) segment byte-identical, refuses a segment named for a future month, and freezes
the legacy file once any segment exists.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

#: ``<stem>-YYYY-MM.jsonl``: the month is a real one (01-12).
_SEGMENT = re.compile(r"(?P<stem>.+)-(?P<month>\d{4}-(?:0[1-9]|1[0-2]))\.jsonl")
#: The same shape with any two digits: a name that looks like a segment but names no month.
SEGMENT_SHAPE = re.compile(r"(?P<stem>.+)-(?P<month>\d{4}-\d{2})\.jsonl")
#: The rotated logs, as repository paths of their legacy files.
ROTATED = ("verification/log.jsonl", "verification/queue/events.jsonl")


def _now() -> datetime:
    """The clock a write is dated by (a test replaces it)."""
    return datetime.now(UTC)


def month_of(when: datetime | None = None) -> str:
    """``YYYY-MM`` of an instant, in UTC; a naive instant is read as UTC; none is now."""
    when = when or _now()
    when = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
    return f"{when.year:04d}-{when.month:02d}"


def segment_name(legacy_name: str, month: str) -> str:
    """The segment file name of the legacy file name ``legacy_name`` for ``month``."""
    if not legacy_name.endswith(".jsonl"):
        raise ValueError("a rotated log is a .jsonl file")
    return f"{legacy_name[:-len('.jsonl')]}-{month}.jsonl"


def segment_month(legacy_name: str, name: str) -> str | None:
    """The month a file name is a segment of ``legacy_name`` for, or ``None``."""
    found = _SEGMENT.fullmatch(name)
    if not found or f"{found['stem']}.jsonl" != legacy_name:
        return None
    return found["month"]


def segment_for_write(legacy: str | Path, now: datetime | None = None) -> Path:
    """Where an append to the log whose legacy file is ``legacy`` goes: the segment of the UTC
    month of the write (``now``, default the clock). Never the legacy file, which is frozen."""
    legacy = Path(legacy)
    return legacy.with_name(segment_name(legacy.name, month_of(now)))


def segments(legacy: str | Path) -> list[Path]:
    """The segments of a log present on disk, in name (month) order."""
    legacy = Path(legacy)
    if not legacy.parent.is_dir():
        return []
    found = [p for p in legacy.parent.iterdir()
             if segment_month(legacy.name, p.name) is not None and p.is_file()]
    return sorted(found, key=lambda p: p.name)


def log_files(legacy: str | Path) -> list[Path]:
    """Every file of the log, in read order: the legacy file (when present), then the segments."""
    legacy = Path(legacy)
    return ([legacy] if legacy.is_file() else []) + segments(legacy)


def log_exists(legacy: str | Path) -> bool:
    """Whether the log has any file on disk."""
    return bool(log_files(legacy))


def iter_lines(legacy: str | Path) -> Iterator[str]:
    """Every line of the log, in read order, each ending in a newline (a file whose last line
    has none gets one, so two files never run together)."""
    for path in log_files(legacy):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                yield line if line.endswith("\n") else line + "\n"


def read_log(legacy: str | Path) -> str:
    """The whole log as one text: the legacy file, then the segments in name order. An absent
    log reads as empty. With only the legacy file present this is its text (plus a final
    newline when it lacked one)."""
    return "".join(iter_lines(legacy))


def read_log_bytes(legacy: str | Path) -> bytes:
    """``read_log`` as bytes, files joined as they are on disk (a missing final newline gets
    one), for callers that compare or hash the log."""
    parts = []
    for path in log_files(legacy):
        data = path.read_bytes()
        parts.append(data if not data or data.endswith(b"\n") else data + b"\n")
    return b"".join(parts)


class LogChangedError(ValueError):
    """The log no longer reads as the bytes a plan was made from; nothing was appended."""


class LogBytes(bytes):
    """The whole log as readers see it (``read_log_bytes``), with ``parts``: each file's name
    and exact bytes, in read order. A write's precondition compares ``parts``, so a newline
    added to an unterminated file, or a new empty segment, is a change."""

    parts: tuple[tuple[str, bytes], ...] = ()


def _parts(legacy: str | Path) -> tuple[tuple[str, bytes], ...]:
    return tuple((path.name, path.read_bytes()) for path in log_files(legacy))


def snapshot(legacy: str | Path) -> LogBytes | None:
    """The whole log as ``read_log_bytes`` reads it, with each file's exact bytes
    (``LogBytes.parts``), or ``None`` when it has no file."""
    parts = _parts(legacy)
    if not parts:
        return None
    joined = LogBytes(b"".join(data if not data or data.endswith(b"\n") else data + b"\n"
                               for _name, data in parts))
    joined.parts = parts
    return joined


def unchanged(legacy: str | Path, planned: bytes | None) -> bool:
    """Whether the log still holds exactly what ``planned`` (a ``snapshot``) read: the same
    files, in the same order, with the same bytes. ``None``: no file at all (an empty segment
    that appeared since is a change). Plain bytes (not a ``snapshot``) compare as
    ``read_log_bytes``."""
    current = _parts(legacy)
    if planned is None:
        return current == ()
    if isinstance(planned, LogBytes):
        return current == planned.parts
    return read_log_bytes(legacy) == planned


#: Per directory: a thread lock (``RLock``: re-entrant for its owning thread only) and how
#: deep this process holds the directory's ``flock``.
_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_HELD: dict[str, int] = {}


@contextmanager
def log_lock(legacy: str | Path) -> Iterator[None]:
    """An exclusive lock on the log's directory: one lock for the legacy file and every
    segment, taken without creating any file. Across processes an ``flock`` on the directory;
    within a process a per-directory ``RLock``, so it is re-entrant for the thread that holds
    it and excludes every other thread. Every write through this module takes it
    (``append_planned``, ``append_lines``), so a writer that compares and then appends cannot
    interleave with another; a writer outside this module is caught by the byte checks."""
    import fcntl  # POSIX only; the Worker never writes a log

    directory = Path(legacy).parent
    directory.mkdir(parents=True, exist_ok=True)
    key = str(directory.resolve())
    with _GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    with thread_lock:
        if _HELD.get(key):
            _HELD[key] += 1
            try:
                yield
            finally:
                _HELD[key] -= 1
            return
        fd = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            _HELD[key] = 1
            try:
                yield
            finally:
                _HELD.pop(key, None)
        finally:
            os.close(fd)


@contextmanager
def log_locks(*legacies: str | Path) -> Iterator[None]:
    """``log_lock`` on several logs' directories at once, always taken in path order, so two
    writers that hold more than one never wait on each other in a cycle."""
    keys = sorted({str(Path(legacy).parent.resolve()): Path(legacy) for legacy in legacies}
                  .items())
    with ExitStack() as stack:
        for _key, legacy in keys:
            stack.enter_context(log_lock(legacy))
        yield


def _read_all(fd: int) -> bytes:
    size = os.fstat(fd).st_size
    return os.pread(fd, size, 0) if size else b""


def _write(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    os.fsync(fd)


def _append_segment(legacy: str | Path, data: bytes, now: datetime | None) -> Path:
    """Append ``data`` to the segment of the month, chosen now (the caller holds the lock).
    The segment's own bytes must end in a newline. If the write itself fails, the segment is
    cut back to its bytes before it, and only when what follows them is a strict prefix of
    ``data``. A segment this call created and left empty is removed again."""
    target = segment_for_write(legacy, now)
    if not data:
        return target
    existed = target.exists()
    fd = os.open(target, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        own = _read_all(fd)
        if own and not own.endswith(b"\n"):
            raise LogChangedError(f"{target.name} lacks a final newline")
        try:
            _write(fd, data)
        except BaseException:
            current = _read_all(fd)
            extra = current[len(own):]
            if current[:len(own)] == own and extra and len(extra) < len(data) \
                    and data.startswith(extra):
                os.ftruncate(fd, len(own))
                os.fsync(fd)
            raise
    finally:
        os.close(fd)
        # A segment this call created and left empty (failed or cut back) goes again.
        if not existed and target.exists() and target.stat().st_size == 0:
            target.unlink()
    return target


def append_lines(legacy: str | Path, data: bytes, *, now: datetime | None = None) -> Path:
    """Append ``data`` (whole lines) to the segment of the month, under ``log_lock``, with no
    precondition on the rest of the log (only the open segment is read): ``Queue`` and
    ``VerificationLog`` write through this. Raises ``LogChangedError`` when the segment lacks a
    final newline."""
    with log_lock(legacy):
        return _append_segment(legacy, data, now)


def append_planned(legacy: str | Path, planned: bytes | None, ours: bytes, *,
                   now: datetime | None = None) -> Path:
    """Append ``ours`` to the segment of the month, only while the log still holds exactly
    what ``planned`` (a ``snapshot`` at planning) read (``unchanged``). The check, the choice
    of segment and the append run under ``log_lock``; a caller that also writes a card holds
    the lock around both. Unbuffered and fsynced; see ``_append_segment`` for the cut-back.
    Returns the segment. Raises ``LogChangedError``."""
    with log_lock(legacy):
        if not unchanged(legacy, planned):
            raise LogChangedError(f"{Path(legacy).name} changed since planning")
        return _append_segment(legacy, ours, now)


def rotated_log_of(rel: str) -> str | None:
    """The legacy path (one of ``ROTATED``) a repository path belongs to: the legacy file
    itself or one of its monthly segments; ``None`` for any other path."""
    for legacy in ROTATED:
        directory, _, name = legacy.rpartition("/")
        head, _, tail = rel.rpartition("/")
        if head == directory and (tail == name or segment_month(name, tail) is not None):
            return legacy
    return None
