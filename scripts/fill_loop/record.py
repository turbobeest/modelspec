"""The fill loop's search record (MODEL-645): ``verification/fill-searches.jsonl`` in the data
checkout, one append-only JSON-lines file. It is the only thing the loop writes to the data
and the only account of the credits it was charged.

A line is one of five shapes with closed key sets and checked value types, so nothing a search
result carries (title, description, page text) can be written; the only free text is a plain
address. An error names the step and key, never the value, because a refused value may be
such text. The file may be merged by git with the ``union`` rule, so the readers rely on the
lines alone: a line present twice is charged twice, and the newest line is chosen by its
``at`` and then its position.

The file is a log under the append-only guard (``scripts/append_only_guard.py``) and has one
writer, the run. The guard passes a union merge only while main's copy is a prefix of the
branch's: once a second branch has appended and reached main first, it refuses the merge.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

from decision.log_segments import log_lock
from scripts.fill_loop.hosts import DECISIONS, SKIP_REASONS
from scripts.fill_loop.limits import SEARCH_MAX_AGE_DAYS

FILE = "verification/fill-searches.jsonl"
STEPS = ("registered", "search_started", "search_done", "search_failed", "run")
FAILURES = ("missing", "timeout", "exit", "output")
STOPS = ("credits_run", "credits_month", "balance_floor", "time", "search_failed", "error")

_ADDRESS_KEYS = frozenset({"address", "host", "classed", "decision", "reason", "source_id"})
_COMMON = {"schema": "schema", "step": "step", "at": "at", "run": "token"}
_SHAPES = {
    "registered": {"model": "token", "addresses": "entries"},
    "search_started": {"search": "token", "model": "token", "rung": "token",
                       "query": "query", "charged": "count"},
    "search_done": {"search": "token", "model": "token", "rung": "token",
                    "addresses": "entries", "dropped": "count", "credits": "count"},
    "search_failed": {"search": "token", "model": "token", "rung": "token",
                      "failure": "failure", "credits": "count_or_null"},
    "run": {"balance_before": "count", "balance_after": "count_or_null", "charged": "count",
            "searches": "count", "stopped": "stop", "items": "counts"},
}

_URL_CHARACTERS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~:/?#[]@!$&'()*+,;=%")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
_MONTH = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])", re.ASCII)
_HOST = re.compile(r"[a-z0-9.-]{0,253}")
_TOKEN = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]{1,200}")
_SOURCE_ID = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]{0,200}")
_QUERY = re.compile(r"[^\x00-\x1f\x7f-\x9f\u2028\u2029]{1,500}")


class RecordError(ValueError):
    """The record, or a line offered to it, cannot be trusted. The message never carries a
    value from the line."""


def plain_address(value: object) -> bool:
    """Whether ``value`` is a plain http(s) address: 1 to 2,000 URL characters (no space, no
    control character, no quote, nothing outside ASCII) with a dotted host that the record's
    host rule accepts, so the host a verdict reports for it can always be written. Before
    its first ``#`` it holds no escaped ``#``, and nowhere a fragment directive (``:~:``), as
    written or after any number of percent-decodings: either can carry the page's words."""
    try:
        if not isinstance(value, str) or not 1 <= len(value) <= 2000:
            return False
        if not _URL_CHARACTERS.issuperset(value):
            return False
        if "#" in _decoded(value.partition("#")[0]) or ":~:" in _decoded(value):
            return False
        split = urlsplit(value)
        if split.scheme not in ("http", "https") or "@" in split.netloc:
            return False
        if split.netloc.endswith(":"):
            return False
        if split.port is not None and not 1 <= split.port <= 65535:
            return False
        host = (split.hostname or "").removesuffix(".")
        labels = host.split(".")
        return len(labels) >= 2 and all(labels) and _is_text(host, _HOST)
    except ValueError:
        return False


def _decoded(text: str) -> str:
    """``text`` percent-decoded until a pass changes nothing. Each pass that changes it makes
    it shorter, so this ends."""
    while (once := unquote(text)) != text:
        text = once
    return text


def one_line_query(value: object) -> bool:
    """Whether ``value`` is a query the record writes: 1 to 500 characters on one line, with
    no control character and no line or paragraph separator."""
    return _is_text(value, _QUERY)


def plain_id(value: object) -> bool:
    """Whether ``value`` is an id the record writes: 1 to 200 characters, no space and no
    control character."""
    return _is_text(value, _TOKEN)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_utc_time(value: object) -> bool:
    if not _is_text(value, _AT):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _is_text(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _check_value(kind: str, value: object) -> str | None:
    """None when ``value`` suits ``kind``, else what is wrong with it."""
    if kind == "schema":
        ok = isinstance(value, int) and not isinstance(value, bool) and value == 1
        return None if ok else "is not 1"
    if kind == "step":
        return None if value in STEPS else "is not a step"
    if kind == "at":
        return None if _is_utc_time(value) else "is not a UTC time"
    if kind == "token":
        return None if _is_text(value, _TOKEN) else "is not a plain id"
    if kind == "query":
        return None if one_line_query(value) else "is not a one-line query"
    if kind == "count":
        return None if _is_count(value) else "is not a count"
    if kind == "count_or_null":
        return None if value is None or _is_count(value) else "is not a count or null"
    if kind == "failure":
        return None if value in FAILURES else "is not a failure"
    if kind == "stop":
        return None if value is None or value in STOPS else "is not a stop"
    if kind == "counts":
        from scripts.fill_loop.states import STATES  # states imports this module
        ok = isinstance(value, dict) and all(
            key in STATES and _is_count(count) for key, count in value.items())
        return None if ok else "is not a mapping of counts"
    return "is not valid"


def _check_entry(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return " is not an address entry"
    if set(entry) != _ADDRESS_KEYS:
        return " has the wrong keys"
    if not plain_address(entry["address"]):
        return ".address is not a plain address"
    if not _is_text(entry["host"], _HOST):
        return ".host is not a host"
    if not isinstance(entry["classed"], bool):
        return ".classed is not a boolean"
    if entry["decision"] not in DECISIONS:
        return ".decision is not a decision"
    if entry["reason"] is not None and entry["reason"] not in SKIP_REASONS:
        return ".reason is not a reason"
    if (entry["decision"] == "skipped") != (entry["reason"] is not None):
        return ".reason does not suit its decision"
    if entry["source_id"] is not None and not _is_text(entry["source_id"], _SOURCE_ID):
        return ".source_id is not a source id"
    return None


def _check(line: object) -> None:
    if not isinstance(line, Mapping):
        raise RecordError("a line is not an object")
    if not all(isinstance(key, str) for key in line):
        raise RecordError("a line has a key that is not a string")
    step = line.get("step")
    if step not in STEPS:
        raise RecordError("step is not a step")
    shape = {**_COMMON, **_SHAPES[step]}
    if set(line) - set(shape):
        raise RecordError(f"{step}: has a key outside its shape")
    for key in shape:
        if key not in line:
            raise RecordError(f"{step}: {key} is missing")
    for key, kind in shape.items():
        if kind == "entries":
            entries = line[key]
            if not isinstance(entries, (list, tuple)):
                raise RecordError(f"{step}: {key} is not a list")
            for number, entry in enumerate(entries):
                problem = _check_entry(entry)
                if problem:
                    raise RecordError(f"{step}: {key}[{number}]{problem}")
            continue
        problem = _check_value(kind, line[key])
        if problem:
            raise RecordError(f"{step}: {key} {problem}")


def append(data: Path, line: Mapping[str, object]) -> None:
    """Write ``line`` as one JSON line to the record under ``data``, in one ``os.write`` on an
    append descriptor, then ``fsync``, under the data directory's log lock. Raises
    ``RecordError`` for a line outside the shapes, or when the file's last line is torn."""
    _check(line)
    payload = (json.dumps(dict(line), sort_keys=True) + "\n").encode("utf-8")
    path = Path(data) / FILE
    with log_lock(path):
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                raise RecordError("the record does not end in a newline; nothing was appended")
            if os.write(fd, payload) != len(payload):
                raise OSError("short write to the record")
            os.fsync(fd)
        finally:
            os.close(fd)


def _unique(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object whose keys are each given once: ``json.loads`` would keep the last of a
    repeated key and drop the first unchecked."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise RecordError("a key is repeated")
    return out


def read(data: Path) -> tuple[dict, ...]:
    """Every line of the record under ``data``, in file order; empty when the file is absent.
    Raises ``RecordError`` naming the line for one that is not a record ``append`` would have
    accepted or that gives a key twice, and for a file that does not end in a newline."""
    path = Path(data) / FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    if not raw:
        return ()
    pieces = raw.split(b"\n")
    torn = pieces.pop() != b""
    lines = []
    for number, piece in enumerate(pieces, start=1):
        if not (piece.startswith(b"{") and piece.endswith(b"}")):
            raise RecordError(f"line {number}: not a JSON line")
        try:
            line = json.loads(piece.decode("utf-8"), object_pairs_hook=_unique)
        except RecordError as err:
            raise RecordError(f"line {number}: {err}") from None
        except (ValueError, RecursionError):
            raise RecordError(f"line {number}: not a JSON line") from None
        try:
            _check(line)
        except RecordError as err:
            raise RecordError(f"line {number}: {err}") from None
        lines.append(line)
    if torn:
        raise RecordError(f"line {len(pieces) + 1}: no newline at the end of the record")
    return tuple(lines)


def reported(lines: Sequence[dict]) -> dict[tuple[str, str], int]:
    """(run, search) -> the largest ``credits`` of the search's ``search_done`` and
    ``search_failed`` lines. A null ``credits`` counts as nothing; a search with no figure is
    absent."""
    out: dict[tuple[str, str], int] = {}
    for line in lines:
        if line["step"] in ("search_done", "search_failed") and line["credits"] is not None:
            key = (line["run"], line["search"])
            out[key] = max(out.get(key, 0), line["credits"])
    return out


def charged_in_month(lines: Sequence[dict], month: str) -> int:
    """Credits charged in ``month`` (``YYYY-MM``, UTC): for each ``search_started`` of the
    month, the larger of its ``charged`` and what ``reported`` gives for the same search in
    the same run. A search that never ended still counts. Raises ``ValueError`` for a
    ``month`` that is not one: a wrong argument must never read as nothing charged."""
    if not _is_text(month, _MONTH):
        raise ValueError("month is not YYYY-MM")
    credits = reported(lines)
    return sum(max(line["charged"], credits.get((line["run"], line["search"]), 0))
               for line in lines
               if line["step"] == "search_started" and line["at"].startswith(f"{month}-"))


def _fresh(line: dict, today: date) -> bool:
    return date.fromisoformat(line["at"][:10]) >= today - timedelta(days=SEARCH_MAX_AGE_DAYS)


def _newest(lines: Sequence[dict], model: str, step: str, rung: str | None,
            today: date) -> dict | None:
    found = [(line["at"], position, line) for position, line in enumerate(lines)
             if line["step"] == step and line["model"] == model and _fresh(line, today)
             and (rung is None or line["rung"] == rung)]
    return max(found, key=lambda item: item[:2])[2] if found else None


def covered(lines: Sequence[dict], model: str, rung: str, *, today: date) -> bool:
    """Whether ``model`` has a finished search that covers ``rung``: one no older than
    ``SEARCH_MAX_AGE_DAYS``. A started or failed search does not cover. The rung
    ``registered`` asks for the model's ``registered`` line."""
    if rung == "registered":
        return _newest(lines, model, "registered", None, today) is not None
    return _newest(lines, model, "search_done", rung, today) is not None


def addresses(lines: Sequence[dict], model: str, rungs: Collection[str], *,
              today: date) -> tuple[dict, ...]:
    """The address entries of the model's newest ``registered`` line and, for each of
    ``rungs``, of its newest ``search_done`` line, none older than ``SEARCH_MAX_AGE_DAYS``."""
    if isinstance(rungs, str):
        raise TypeError("rungs is a collection of rung ids, not one string")
    picked = [_newest(lines, model, "registered", None, today)]
    picked += [_newest(lines, model, "search_done", rung, today) for rung in sorted(set(rungs))]
    return tuple(entry for line in picked if line for entry in line["addresses"])
