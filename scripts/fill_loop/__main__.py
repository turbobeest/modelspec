"""python -m scripts.fill_loop worklist|run|digest --data-dir D, then each command's options.

``worklist [--date DAY]`` prints the work list as one JSON line; it names models, so it is
private.
``run --state-dir S [--dry-run]`` makes one bounded run and prints its summary as one JSON
line. ``--state-dir`` is required and holds the lock: a directory of the caller's that no one
else may write, made 0700 when absent. Exit 0: done, a stop on a limit and nothing to do
included; 2: a person is needed; 4: another run holds the lock.
``digest --out FILE [--date DAY]`` writes the weekly page to ``--out``, a 0600 file outside
the engine and the data, and prints the items' counts by state as one JSON line; it searches
nothing and writes no record.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout, suppress
from datetime import UTC, date, datetime
from pathlib import Path

from scripts.fill_loop import record
from scripts.fill_loop.build import private_build
from scripts.fill_loop.config import load
from scripts.fill_loop.digest import digest, placed_items
from scripts.fill_loop.run import Busy, NeedsPerson, Summary, run_once, say
from scripts.fill_loop.search import cli_runner
from scripts.fill_loop.states import STATES
from scripts.fill_loop.worklist import ROWS, work_items

ENGINE = Path(__file__).resolve().parents[2]
DONE, NEEDS_PERSON, BUSY = 0, 2, 4


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never echo an argument
        self.exit(NEEDS_PERSON, "fill_loop: bad arguments (see --help)\n")


@contextmanager
def _stdout_to_stderr() -> Iterator[None]:
    """Anything printed meanwhile, by Python or by a child on descriptor 1, goes to stderr, so
    the command's one JSON line is all stdout holds."""
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        with redirect_stdout(sys.stderr):
            yield
    finally:
        # A stream a module kept from before holds text for descriptor 1 in its buffer: it
        # must leave while descriptor 1 is still stderr.
        with suppress(Exception):
            sys.stdout.flush()
        with suppress(Exception):
            sys.stderr.flush()
        os.dup2(saved, 1)
        os.close(saved)


def _emit(line: dict, code: int) -> int:
    """Print the command's one JSON line and return ``code``. A stdout that cannot be written
    is exit 2: descriptor 1 then points at the null device, so the interpreter's own flush at
    exit cannot fail a second time."""
    try:
        print(json.dumps(line))
        sys.stdout.flush()
    except Exception as exc:
        with suppress(OSError):
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 1)
            os.close(null)
        say(f"needs a person: the output could not be written ({type(exc).__name__})")
        return NEEDS_PERSON
    return code


def _worklist(args) -> int:
    day = args.date or datetime.now(UTC).date()
    try:
        with _stdout_to_stderr(), private_build(ENGINE, args.data_dir, as_of=day) as built:
            items = work_items(built, load(ENGINE, built.registry))
    except Exception as exc:
        say(f"needs a person: the data does not build ({type(exc).__name__})")
        return NEEDS_PERSON
    return _emit({"count": len(items),
                  "rows": {row: sum(item.row == row for item in items) for row in ROWS},
                  "items": [dataclasses.asdict(item) for item in items]}, DONE)


def _terminated(signum: int, frame: object) -> None:
    raise SystemExit(NEEDS_PERSON)


@contextmanager
def _sigterm_raises() -> Iterator[None]:
    """Meanwhile SIGTERM raises ``SystemExit`` where the code is, so a run that is told to end
    still records what it charged. Only in the main thread, the one that may set a handler,
    and only when the signal had its default action: a handler or an ignore that someone set
    stays. The default action is put back on every way out."""
    ours = (threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL)
    try:
        if ours:
            signal.signal(signal.SIGTERM, _terminated)
        yield
    finally:
        if ours:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _run(args) -> int:
    try:
        with _stdout_to_stderr(), _sigterm_raises():
            summary = run_once(ENGINE, args.data_dir, args.state_dir, runner=cli_runner,
                               dry_run=args.dry_run)
    except Busy:
        say("another run holds the lock")
        return _emit(Summary.empty().line(), BUSY)
    except NeedsPerson as exc:
        say(f"needs a person: {exc}")
        return _emit((exc.summary or Summary.empty()).line(), NEEDS_PERSON)
    except Exception as exc:  # the message may hold private text: the type only
        say(f"needs a person: unexpected {type(exc).__name__}")
        return _emit(Summary.empty().line(), NEEDS_PERSON)
    return _emit(summary.line(), NEEDS_PERSON if summary.stopped == "search_failed"
                 or summary.skipped else DONE)


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path``: a file created 0600 beside it, then renamed over it."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _digest(args) -> int:
    day = args.date or datetime.now(UTC).date()
    data, out = args.data_dir.resolve(), args.out.resolve()
    if out.is_relative_to(ENGINE) or out.is_relative_to(data):
        say("needs a person: --out is inside the engine or the data directory; nothing written")
        return NEEDS_PERSON
    try:
        lines = record.read(data)
    except record.RecordError as err:
        say(f"needs a person: the record cannot be read: {err}")
        return NEEDS_PERSON
    try:
        with _stdout_to_stderr(), private_build(ENGINE, data, as_of=day) as built:
            config = load(ENGINE, built.registry)
            try:
                page = digest(built, config, lines, today=day)
                placed = placed_items(built, config, lines, today=day)
            except Exception as exc:  # the message may hold private text: the type only
                say(f"needs a person: the page could not be made ({type(exc).__name__})")
                return NEEDS_PERSON
    except Exception as exc:
        say(f"needs a person: the data does not build ({type(exc).__name__})")
        return NEEDS_PERSON
    try:
        _write_private(out, page)
    except OSError as exc:
        say(f"needs a person: the page could not be written ({type(exc).__name__})")
        return NEEDS_PERSON
    return _emit({"items": {name: sum(p.state == name for p in placed) for name in STATES}},
                 DONE)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="python -m scripts.fill_loop", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    worklist = commands.add_parser("worklist", help="print the work list")
    worklist.add_argument("--data-dir", type=Path, required=True)
    worklist.add_argument("--date", type=date.fromisoformat,
                          help="the build's as-of day (default: today, UTC)")
    run = commands.add_parser("run", help="make one bounded run")
    run.add_argument("--data-dir", type=Path, required=True)
    run.add_argument("--state-dir", type=Path, required=True,
                     help="where the lock lives: a directory only this user may write")
    run.add_argument("--dry-run", action="store_true", help="search nothing, write nothing")
    page = commands.add_parser("digest", help="write the weekly page")
    page.add_argument("--data-dir", type=Path, required=True)
    page.add_argument("--out", type=Path, required=True,
                      help="the page's file, outside the engine and the data")
    page.add_argument("--date", type=date.fromisoformat,
                      help="the page's day (default: today, UTC)")
    args = parser.parse_args(argv)  # its own exits, 0 and 2, pass unchanged
    commands_by_name = {"worklist": _worklist, "run": _run, "digest": _digest}
    try:
        return commands_by_name[args.command](args)
    except BaseException as exc:  # noqa: BLE001  (every way out is 0, 2 or 4; the type only)
        say(f"needs a person: unexpected {type(exc).__name__}")
        return NEEDS_PERSON


if __name__ == "__main__":
    sys.exit(main())
