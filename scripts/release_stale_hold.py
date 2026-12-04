"""Release a stale mismatch hold on a new two-family agreement and file its value (MODEL-603).

``python -m scripts.release_stale_hold --data-dir <data checkout> --subject <model id>
--facet <facet> --source <source id> [--write]``

``decision.stale_hold_release.prepare`` reads the fact, its one held mismatch, the source
registry and the attempt log; it asks no reader and fetches nothing. It finds the latest logged
two-family agreement on a value read from ``--source`` and checks every condition of the rule
(``release_problem``). Without ``--write`` it prints the outcome only. With ``--write`` it
replaces the card fact's one block (``file_owner_ruling.replace_fact``, every other byte kept),
files the claim in ``verification/queue/events.jsonl`` (``collected``, then ``checked`` with
outcome ``cited``) and appends the release row to the verification log's segment of the month
(``decision.log_segments``). When the fact has a held listing, the writer then appends its end
row too (``decision.held_list.end_after_refile``, MODEL-605); exit 3 when a listing stays. The
output is the outcome and the value; never page text.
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
    parser.add_argument("--source", required=True)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    root = args.data_dir.resolve()
    os.environ["MODELSPEC_DATA_DIR"] = str(root)
    from decision import retention

    retention.use_data_dir(root)
    from decision.cited_change import RULE, lookup
    from decision.model import DETERMINISTIC, SourceRef, TargetRef, VerificationActor
    from decision.registry import default
    from decision.stale_hold_release import append_release, prepare
    from decision.verify import Claim, Queue, Result
    from scripts.file_owner_ruling import replace_fact

    now = datetime.now(UTC)
    release = prepare(subject=args.subject, facet=args.facet, source_id=args.source,
                      data_dir=root, now=now)
    out = {"subject": args.subject, "facet": args.facet,
           "outcome": "refused" if release.problem else "released",
           "problem": release.problem,
           "value": (release.fact or {}).get("value"), "written": False}
    if release.problem is not None or not args.write:
        print(json.dumps(out))
        return 0 if release.problem is None else 2
    found = lookup(args.subject, args.facet, root)
    fact = release.fact
    before = found.path.read_text(encoding="utf-8")
    after = replace_fact(before, card=True, row_id=None, facet=args.facet, fact=fact,
                         expect=dict(found.fact))
    registered = default().facet(args.facet)
    ref = SourceRef.model_validate(fact["sources"][0])
    claim = Claim(target=TargetRef(kind="fact", id=f"{args.subject}#{args.facet}"),
                  subject=args.subject, names=found.names, field=args.facet,
                  value=fact["value"],
                  collector=VerificationActor(agent="cited-change-gate",
                                              model_family=DETERMINISTIC, method=RULE),
                  sources=(ref,), unit=registered.unit, label=registered.label,
                  state=fact["state"])
    at = datetime.fromisoformat(str(ref.retrieved_at).replace("Z", "+00:00")) \
        if isinstance(ref.retrieved_at, str) else ref.retrieved_at
    queue = Queue(root / "verification")
    queue.file(claim, at=at)
    queue.checked(Result(claim.target, "cited",
                         reason="two readers of different families agree after a stale "
                         "mismatch; the hold is released (MODEL-603)"), at=at)
    found.path.write_text(after, encoding="utf-8")
    append_release(release.row, root)
    out["written"] = True
    # MODEL-605: end the fact's held listing, if it has one, in the same change: a re-file of a
    # once-listed fact never brings its listing back.
    from decision.held_list import end_listing_after_write

    out["listing"] = end_listing_after_write(root, args.subject, args.facet)
    print(json.dumps(out))
    return 3 if out["listing"]["problem"] else 0


if __name__ == "__main__":
    sys.exit(main())
