"""Name the dispatch lane of each queued release signal (MODEL-697).

The release-signal writer runs this in its pending job, before it builds the work matrix, so
the matrix can run `fast` signals (a watchlisted lab account announcing its own model) ahead of
`standard` ones. The lane is `release_signals.watchlist.dispatch`, the rule the processor
records on each result. It is routing only: it decides no fact.

    python -I -m scripts.release_signal_lanes PENDING OUT

PENDING is a `/v1/signals/pending` body. OUT gets `{signal_id: "fast" | "standard"}`. Only the
counts are printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from release_signals.watchlist import WatchlistError, lanes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pending", type=Path, help="a /v1/signals/pending body")
    parser.add_argument("out", type=Path, help="where to write the {signal_id: lane} object")
    args = parser.parse_args(argv)
    try:
        found = lanes(json.loads(args.pending.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, RecursionError, WatchlistError) as exc:
        # Fixed text only: the body is private queue data.
        print(f"the pending work is malformed ({type(exc).__name__})", file=sys.stderr)
        return 1
    args.out.write_text(json.dumps(found, sort_keys=True) + "\n", encoding="utf-8")
    fast = sum(1 for lane in found.values() if lane == "fast")
    print(f"{fast} fast, {len(found) - fast} standard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
