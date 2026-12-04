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
ended. The output is the outcome only; never page text or values.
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
    from decision.cited_change import VERIFICATION_LOG, lookup
    from decision.held_list import HELD_FILE, _at, end_row, ended, refiled_at
    from decision.held_list import read as read_held
    from decision.owner_ruling import read_json_log, ruling_cutoff
    from decision.quarantine_clearing import AttemptLog
    from decision.retained_correction import clearing_inputs
    from decision.snapshot import _Compiler
    from decision.sources import load_sources
    from decision.stale_hold_release import attach, gate_inputs
    from decision.verify import VerificationLog

    out = {"subject": args.subject, "facet": args.facet, "outcome": "refused", "problem": None,
           "written": False}

    def done(problem: str | None) -> int:
        out["problem"] = problem
        print(json.dumps(out))
        return 2 if problem else 0

    listings = [e for e in read_held(root / HELD_FILE)
                if (e.get("subject"), e.get("facet")) == (args.subject, args.facet)]
    if not listings:
        return done("the fact has no listing")
    entry = listings[-1]
    found = lookup(args.subject, args.facet, root)
    fact = dict(found.fact)
    from decision.cited_reader import ATTEMPTS_FILE

    log = AttemptLog.read(root / ATTEMPTS_FILE)
    verdicts = attach(_Compiler._verification_log(read_json_log(root / VERIFICATION_LOG),
                                                  retire=True), gate_inputs(root))
    sources = {sid: str(s.url) for sid, s in load_sources(root / "registry/sources.yaml").items()}
    clearings, history = clearing_inputs(root)
    cutoff = ruling_cutoff(None)
    from decision.hold_evidence import REFUSALS_FILE, read_legacy, read_refusals

    refusals = read_refusals(root / REFUSALS_FILE) if (root / REFUSALS_FILE).is_file() else []
    legacy = read_legacy(root)
    from decision.held_list import evidence_problem

    problem = evidence_problem(entry, log=log, refusals=refusals, legacy=legacy)
    if problem is not None:
        return done(f"the listing's own evidence: {problem}")
    common = dict(log=log, verdicts=verdicts, sources=sources, cutoff=cutoff,
                  clearings=clearings, history=history, refusals=refusals, legacy=legacy)
    if ended(entry, fact, **common):
        out["outcome"] = "ended"
        return done(None)
    at = refiled_at(fact, args.subject, **{k: v for k, v in common.items()
                                           if k not in ("refusals", "legacy")})
    if at is None:
        return done("the fact as filed rests on no admitted record")
    if at <= (_at(entry["recorded_at"]) or at):
        return done("the admitted record is not later than the listing")
    row = end_row(entry=entry, fact=fact,
                  on=max(datetime.now(UTC).date(), at.astimezone(UTC).date()))
    if args.write:
        VerificationLog(root / "verification", private=True).append(row)
        out["written"] = True
        verdicts = attach(_Compiler._verification_log(read_json_log(root / VERIFICATION_LOG),
                                                      retire=True), gate_inputs(root))
        if not ended(entry, fact, **{**common, "verdicts": verdicts}):
            return done("the end row was written but the listing does not end")
    out["outcome"] = "ended" if args.write else "would_end"
    return done(None)


if __name__ == "__main__":
    sys.exit(main())
