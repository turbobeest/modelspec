#!/usr/bin/env python3
"""Count the card rows the not-applicable table replaces (MODEL-640) and hold the count.

    python scripts/not_applicable_ratchet.py --data-dir . [--private-data] [--limits FILE]

Builds the premier snapshot from ``--data-dir`` and prints one JSON line: the rows the table
displaced, by fact, their sum, and the models whose two class signals disagree. The limits file
(default ``verification/not-applicable-overrides.json`` under ``--data-dir``) holds
``max_overridden_rows``. Exit 0: no file, or the sum is within it. 1: the sum is over it.
2: the file is unusable, or the build was refused. The disagreement count is printed, never
gated. Nothing is read but ``--data-dir`` and ``--limits``, and a refused build prints its
exception's class and nothing of its message, so a public log names no card.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from decision.excluded import excluded_sources  # noqa: E402
from decision.registry import default as default_registry  # noqa: E402
from decision.snapshot import (  # noqa: E402
    CompletenessError,
    SnapshotBuildError,
    audit_build,
    collect_repo,
    load_premier,
)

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


def _maximum(limits: Path) -> int | None:
    """The stored maximum, None when there is no file; ValueError when it cannot be used."""
    if not limits.exists():
        return None
    try:
        data = json.loads(limits.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("unreadable") from exc
    value = data.get(KEY) if isinstance(data, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(KEY)
    return value


def verdict(counts: Counts, limits: Path) -> int:
    try:
        maximum = _maximum(limits)
    except ValueError:
        return 2
    return 1 if maximum is not None and counts.overridden_rows > maximum else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat,
                        default=datetime.now(UTC).date())
    parser.add_argument("--limits", type=Path, default=None)
    parser.add_argument("--private-data", action="store_true",
                        help="count the private data under MODEL-491's rules")
    args = parser.parse_args(argv)
    limits = args.limits or args.data_dir / LIMITS
    try:
        counts = count(args.data_dir, as_of=args.date, private=args.private_data)
    except (SnapshotBuildError, CompletenessError) as exc:
        print(f"build refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    try:
        maximum = _maximum(limits)
    except ValueError:
        maximum = None
    print(json.dumps({"overridden_rows": counts.overridden_rows,
                      "by_facet": dict(counts.overrode),
                      "class_signals_disagree": counts.class_signals_disagree,
                      KEY: maximum}))
    return verdict(counts, limits)


if __name__ == "__main__":
    sys.exit(main())
