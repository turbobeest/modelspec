"""End a held listing whose fact was re-filed through an admitted record (MODEL-603).

``python -m scripts.end_held_listing --data-dir <data checkout> --subject <model id>
--facet <facet> [--write]``

A listing in ``verification/held.jsonl`` holds a fact until its fact is re-filed. After the
re-file (a gate filing, a stale-hold release, a confirmed absence, a confirmation or a
correction), this script checks, as the build does (``decision.held_list.refiled_at``), that the
fact as filed now rests on an admitted record whose agreement is later than the fact's latest
listing. Without ``--write`` it prints the outcome only. With ``--write`` it appends the end row
(``held_list.end_row``) to the verification log's segment of the month
(``decision.log_segments``); the build and the held-list check then agree that the listing has
ended. The logic is ``decision.held_list.end_after_refile``, which the gate and release writers
also run after each re-file (MODEL-605). A dated price is refused: it is never listed. The output
is the outcome only; never page text or values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--facet", required=True)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    root = args.data_dir.resolve()
    os.environ["MODELSPEC_DATA_DIR"] = str(root)
    from decision import retention

    retention.use_data_dir(root)
    from decision.held_list import end_after_refile

    result = end_after_refile(root, args.subject, args.facet, write=args.write,
                              now=datetime.now(UTC))
    if result["outcome"] == "no_listing":
        result = {**result, "outcome": "refused", "problem": "the fact has no listing"}
    print(json.dumps({"subject": args.subject, "facet": args.facet, **result}))
    return 2 if result["problem"] else 0


if __name__ == "__main__":
    sys.exit(main())
