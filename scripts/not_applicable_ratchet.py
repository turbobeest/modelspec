#!/usr/bin/env python3
"""Count the card rows the not-applicable table replaces (MODEL-640) and hold the count.

    python scripts/not_applicable_ratchet.py --data-dir . [--private-data] [--limits FILE]

Builds the premier snapshot from ``--data-dir`` and prints one JSON line: the rows the table
displaced, by fact, their sum, and the models whose two class signals disagree. The limits file
(default ``verification/not-applicable-overrides.json`` under ``--data-dir``) holds
``max_overridden_rows``. Exit 0: no file, or the sum is within it. 1: the sum is over it, and
nothing else. 2: the file is unusable, or the build did not finish. The disagreement count is
printed, never gated. The data and its private registers are read from ``--data-dir`` alone:
the build runs with ``MODELSPEC_DATA_DIR`` naming it, whatever the environment held. The
engine's own registry is this checkout's, and the limits are ``--limits``. Whatever stops the
build is reported by its exception's class with nothing of its message, and the build's log is
not passed on, so a public log names no card and no path.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from decision import retention  # noqa: E402
from decision.excluded import excluded_sources  # noqa: E402
from decision.registry import default as default_registry  # noqa: E402
from decision.snapshot import audit_build, collect_repo, load_premier  # noqa: E402

LIMITS = Path("verification/not-applicable-overrides.json")
KEY = "max_overridden_rows"


@dataclass(frozen=True)
class Counts:
    overrode: Mapping[str, int]
    class_signals_disagree: int

    @property
    def overridden_rows(self) -> int:
        return sum(self.overrode.values())


def count(data_dir: Path, *, as_of: date, private: bool) -> Counts:
    audit = audit_build(collect_repo(data_dir, private=private), registry=default_registry(),
                        premier=load_premier(data_dir / "premier/slice-1.yaml"), as_of=as_of,
                        guard=excluded_sources())
    return Counts(dict(audit.not_applicable_overrode), audit.class_signals_disagree)


def _under_a_dead_link(path: Path) -> bool:
    """Whether the nearest visible ancestor of a missing path is a link that leads nowhere."""
    for parent in path.parents:
        try:
            parent.lstat()
        except FileNotFoundError:
            continue
        try:
            parent.stat()
        except FileNotFoundError:
            return True
        return False
    return False


def _maximum(limits: Path) -> int | None:
    """The stored maximum, None when there is no file; ValueError when it cannot be used."""
    try:
        try:
            limits.lstat()
        except FileNotFoundError:
            if _under_a_dead_link(limits):
                raise ValueError("unreadable") from None
            return None
        data = json.loads(limits.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError("unreadable") from exc
    value = data.get(KEY) if isinstance(data, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(KEY)
    return value


def _over(counts: Counts, maximum: int | None) -> int:
    """1 when the sum is over the stored maximum, else 0."""
    return 1 if maximum is not None and counts.overridden_rows > maximum else 0


def verdict(counts: Counts, limits: Path) -> int:
    try:
        return _over(counts, _maximum(limits))
    except ValueError:
        return 2


@contextmanager
def _build_log_withheld() -> Iterator[None]:
    """Nothing is logged inside the block. The build warns about a card by its model id and
    about a page by its path, and with no handler set a warning goes to stderr."""
    held = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(held)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat,
                        default=datetime.now(UTC).date())
    parser.add_argument("--limits", type=Path, default=None)
    parser.add_argument("--private-data", action="store_true",
                        help="count the private data under MODEL-491's rules")
    args = parser.parse_args(argv)
    try:
        data_dir = args.data_dir.resolve(strict=True)
        with _build_log_withheld(), retention.using_data_dir(data_dir):
            counts = count(data_dir, as_of=args.date, private=args.private_data)
    except Exception as exc:
        # A loader error's message holds a card's path, and a traceback would exit 1, the
        # code that means only "over the stored maximum".
        print(f"build refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    limits = args.limits or data_dir / LIMITS
    try:
        maximum = _maximum(limits)
        code = _over(counts, maximum)
    except ValueError:
        print(f"limits file unusable: {limits.name}", file=sys.stderr)
        maximum, code = None, 2
    print(json.dumps({"overridden_rows": counts.overridden_rows,
                      "by_facet": dict(counts.overrode),
                      "class_signals_disagree": counts.class_signals_disagree,
                      KEY: maximum}))
    return code


if __name__ == "__main__":
    sys.exit(main())
