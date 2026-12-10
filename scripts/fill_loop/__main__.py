"""python -m scripts.fill_loop worklist|run --data-dir D [--state-dir S] [--dry-run] [--date DAY]

``worklist`` prints the work list as one JSON line; it names models, so it is private.
``run`` makes one bounded run and prints its summary as one JSON line. Exit 0: done, a stop on
a limit and nothing to do included; 2: a person is needed; 4: another run holds the lock.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, date, datetime
from pathlib import Path

from scripts.fill_loop.build import private_build
from scripts.fill_loop.config import load
from scripts.fill_loop.run import Busy, NeedsPerson, run_once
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
        sys.stderr.flush()
        os.dup2(saved, 1)
        os.close(saved)


def _say(text: str) -> None:
    print(f"fill loop: {text}", file=sys.stderr)


def _nothing_run() -> dict:
    return {"run": None, "searches": 0, "charged": 0, "stopped": None,
            "items": {name: 0 for name in STATES}}


def _worklist(args) -> int:
    day = args.date or datetime.now(UTC).date()
    try:
        with _stdout_to_stderr(), private_build(ENGINE, args.data_dir, as_of=day) as built:
            items = work_items(built, load(ENGINE, built.registry))
    except Exception as exc:
        _say(f"needs a person: the data does not build ({type(exc).__name__})")
        return NEEDS_PERSON
    print(json.dumps({"count": len(items),
                      "rows": {row: sum(item.row == row for item in items) for row in ROWS},
                      "items": [dataclasses.asdict(item) for item in items]}))
    return DONE


def _run(args) -> int:
    state = args.state_dir or Path(tempfile.gettempdir()) / "modelspec-fill-loop"
    try:
        with _stdout_to_stderr():
            summary = run_once(ENGINE, args.data_dir, state, runner=cli_runner,
                               dry_run=args.dry_run)
    except Busy:
        _say("another run holds the lock")
        print(json.dumps(_nothing_run()))
        return BUSY
    except NeedsPerson as exc:
        _say(f"needs a person: {exc}")
        print(json.dumps(exc.summary.line() if exc.summary else _nothing_run()))
        return NEEDS_PERSON
    except Exception as exc:  # the message may hold private text: the type only
        _say(f"needs a person: unexpected {type(exc).__name__}")
        print(json.dumps(_nothing_run()))
        return NEEDS_PERSON
    print(json.dumps(summary.line()))
    return NEEDS_PERSON if summary.stopped == "search_failed" or summary.skipped else DONE


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="python -m scripts.fill_loop", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    worklist = commands.add_parser("worklist", help="print the work list")
    worklist.add_argument("--data-dir", type=Path, required=True)
    worklist.add_argument("--date", type=date.fromisoformat,
                          help="the build's as-of day (default: today, UTC)")
    run = commands.add_parser("run", help="make one bounded run")
    run.add_argument("--data-dir", type=Path, required=True)
    run.add_argument("--state-dir", type=Path,
                     help="where the lock lives (default: a directory under the system temp)")
    run.add_argument("--dry-run", action="store_true", help="search nothing, write nothing")
    args = parser.parse_args(argv)
    return _worklist(args) if args.command == "worklist" else _run(args)


if __name__ == "__main__":
    sys.exit(main())
