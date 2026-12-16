"""Private diagnostic tool: inspect held listings and name any that fail to resolve (MODEL-646).

``python -m scripts.check_held_listings --data-dir <private data checkout>
[--as-of YYYY-MM-DD] [--open-facet <facet> ...] [--json]``

The public build and site loader report unresolved held listings by counts and fixed phrases only
(``docs/design/proof-of-a-value.md``, section 10). This tool runs only on the private data checkout
and names the specific listings that do not resolve today, on a scheduled future opening day
(``--as-of``), or under an in-memory simulation of opening one or more proof facets
(``--open-facet``). It writes nothing and prints no page text or values.

Exit codes: 0 all listings resolve; 1 one or more listings do not resolve; 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from decision import held_list, registry, snapshot_compiler
from decision.cited_change import VERIFICATION_LOG
from decision.cited_reader import ATTEMPTS_FILE
from decision.hold_evidence import REFUSALS_FILE, read_legacy, read_refusals
from decision.labs import load_labs
from decision.owner_ruling import read_json_log, read_ruling_inputs
from decision.quarantine_clearing import AttemptLog, line_hash
from decision.repo_load import NOT_CONTENT, normalize_yaml_dates, split_front_matter
from decision.retained_correction import clearing_inputs
from decision.retention import TermsRegisterUnreadable, require_terms_register, using_data_dir
from decision.snapshot_compiler import _Compiler, _fact_yaml, _offering_id
from decision.sources import load_sources
from decision.stale_hold_release import attach, gate_inputs
from schema.data_source import REPO_ROOT

_PUBLIC_ORIGIN = re.compile(r"[/:]modelspec(?:\.git)?/?$", re.I)


def _require_private_data_dir(data_dir: Path) -> Path:
    """Refuse any public ``modelspec`` checkout or directory lacking private-data markers
    (``registry/source-terms.json`` and ``verification/held.jsonl``). Raises ``ValueError``
    without printing or returning any subject IDs or hashes."""
    resolved = data_dir.resolve()
    if not resolved.is_dir():
        raise ValueError(f"not a directory: {data_dir}")
    if resolved == REPO_ROOT.resolve():
        raise ValueError("refusing public modelspec repository checkout; pass private data dir")
    if (resolved / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(resolved), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, check=False,
        )
        origin = proc.stdout.strip()
        if proc.returncode == 0 and _PUBLIC_ORIGIN.search(origin):
            raise ValueError("refusing public modelspec git checkout; pass private modelspec-data")
    if not (resolved / "registry" / "source-terms.json").is_file():
        raise ValueError("refusing data dir without private registry/source-terms.json")
    if not (resolved / held_list.HELD_FILE).is_file():
        raise ValueError(f"refusing data dir without private {held_list.HELD_FILE}")
    with using_data_dir(resolved):
        try:
            require_terms_register()
        except TermsRegisterUnreadable as error:
            raise ValueError(f"private terms register unreadable: {error}") from None
    return resolved


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not an ISO date YYYY-MM-DD: {raw!r}") from error


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path,
                    help="path to the private modelspec-data checkout")
    ap.add_argument("--as-of", type=_parse_date, default=None,
                    help="UTC day to evaluate against (default: today; pass a future since day "
                         "to preview an epoch opening)")
    ap.add_argument("--open-facet", action="append", default=[],
                    help="simulate opening this facet's proof block on --as-of in memory "
                         "(may be repeated)")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="emit machine-readable JSON instead of a table")
    return ap


def _simulated_registry(open_facets: list[str], on_day: date) -> registry.Registry:
    """Load the current registry, optionally opening the listed proof facets in memory on
    ``on_day`` without modifying any file on disk."""
    base = registry.default()
    if not open_facets:
        return base
    known = {f.id for f in base.facets()}
    unknown = [fid for fid in open_facets
               if fid not in known or base.facet(fid).proof is None]
    if unknown:
        raise ValueError(f"not a facet with a proof block: {', '.join(unknown)}")
    reg_root = registry.REGISTRY_DIR
    repo_root = registry.REPO_ROOT
    with tempfile.TemporaryDirectory() as td:
        copied = Path(td) / "registry"
        shutil.copytree(reg_root, copied)
        facets_path = copied / "facets.yaml"
        doc = yaml.safe_load(facets_path.read_text(encoding="utf-8"))
        want = set(open_facets)
        for entry in doc["facets"]:
            if entry["id"] not in want:
                continue
            opens = entry["proof"]["opens"]
            entry["definition_version"] = opens
            evs = [ev for ev in (entry.get("epoch_versions") or []) if ev.get("version") != opens]
            evs.append({"version": opens, "since": on_day.isoformat()})
            entry["epoch_versions"] = evs
        facets_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        return registry.load(copied, repo_root=repo_root)


def _evidence_epoch(entry: dict[str, Any], log: Any, refusals: list[str]) -> str | None:
    target = entry.get("line")
    if entry.get("reason") == "refused":
        for raw in refusals:
            if line_hash(raw) == target:
                try:
                    return json.loads(raw).get("epoch")
                except ValueError:
                    return None
        return None
    for raw, parsed in zip(log.lines, log.entries, strict=True):
        if line_hash(raw) == target:
            return parsed.get("epoch")
    return None


def _load_facts(data_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Read every card, offering, subscription and lab-level fact from ``data_dir`` without
    failing on unresolved held listings."""
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    models_dir = data_dir / "models"
    if models_dir.is_dir():
        for path in sorted(models_dir.rglob("*.md")):
            if path.name in NOT_CONTENT:
                continue
            front, _ = split_front_matter(path.read_text(encoding="utf-8", errors="replace"),
                                          path=path)
            mid = front.get("model_id")
            if not isinstance(mid, str) or not mid:
                continue
            for f in front.get("facts") or ():
                if isinstance(f, dict):
                    facts[(mid, str(f.get("facet")))] = normalize_yaml_dates({
                        "subject": {"kind": "model", "id": mid},
                        "id": f"{mid}#{f.get('facet')}",
                        **f,
                    })
    offerings_dir = data_dir / "offerings"
    if offerings_dir.is_dir():
        for path in sorted(offerings_dir.glob("*/*/*.yaml")):
            for o in _fact_yaml(path) or ():
                oid = _offering_id(o)
                for f in o.get("facts") or ():
                    if isinstance(f, dict):
                        facts[(oid, str(f.get("facet")))] = {
                            "subject": {"kind": "offering", "id": oid},
                            "id": f"{oid}#{f.get('facet')}",
                            **f,
                        }
        subs_dir = offerings_dir / "subscriptions"
        if subs_dir.is_dir():
            for path in sorted(subs_dir.glob("*.yaml")):
                for sub in _fact_yaml(path) or ():
                    sid = f"{sub['provider']}/subscription/{sub['plan']}"
                    for f in sub.get("facts") or ():
                        if isinstance(f, dict):
                            facts[(sid, str(f.get("facet")))] = {
                                "subject": {"kind": "offering", "id": sid},
                                "id": f"{sid}#{f.get('facet')}",
                                **f,
                            }
    labs_path = data_dir / "registry" / "labs.yaml"
    if labs_path.is_file():
        for lab in load_labs(labs_path).values():
            if lab.codes is None:
                continue
            rec = snapshot_compiler._as_dict(lab.fact())
            subj = (rec.get("subject") or {}).get("id")
            if isinstance(subj, str):
                facts.setdefault((subj, str(rec.get("facet"))), rec)
    return facts


def inspect(data_dir: Path, *, as_of: date | None = None,
            open_facets: list[str] | None = None) -> dict[str, Any]:
    """Evaluate every latest listing in ``verification/held.jsonl`` against ``data_dir`` on
    ``as_of`` (today UTC when ``None``), returning counts and the exact unresolved listings."""
    data_dir = _require_private_data_dir(data_dir)
    day = as_of or datetime.now(UTC).date()
    reg = _simulated_registry(list(open_facets or ()), day)
    orig_default = registry.default
    registry.default = lambda: reg  # type: ignore[assignment]
    try:
        with using_data_dir(data_dir):
            entries = held_list.read(data_dir / held_list.HELD_FILE)
            latest: dict[tuple[str, str], dict[str, Any]] = {}
            for entry in entries:
                latest[(str(entry.get("subject")), str(entry.get("facet")))] = dict(entry)

            facts = _load_facts(data_dir)
            loaded_sources = load_sources(data_dir / "registry" / "sources.yaml")
            sources = {sid: str(source.url) for sid, source in loaded_sources.items()}
            source_kinds = {sid: str(source.kind) for sid, source in loaded_sources.items()}
            log = AttemptLog.read(data_dir / ATTEMPTS_FILE)
            verifications = read_json_log(data_dir / VERIFICATION_LOG)
            verdicts = attach(
                _Compiler._verification_log(verifications, retire=True),
                gate_inputs(data_dir, day),
            )
            verdicts.ruling_inputs = read_ruling_inputs(data_dir, private=True)
            clearings, history = clearing_inputs(data_dir)
            refusals = read_refusals(data_dir / REFUSALS_FILE)
            legacy = read_legacy(data_dir)

            common = dict(
                log=log,
                verdicts=verdicts,
                sources=sources,
                source_kinds=source_kinds,
                history=history,
                clearings=clearings,
                refusals=refusals,
                legacy=legacy,
            )

            standing_count = 0
            ended_count = 0
            released_count = 0
            unresolved: list[dict[str, Any]] = []

            for key, entry in sorted(latest.items()):
                fact = facts.get(key)
                if held_list.ended(entry, fact, cutoff=day, **common):
                    ended_count += 1
                    continue
                if held_list.ended(entry, fact, cutoff=held_list._known_now(), **common):
                    standing_count += 1
                    continue
                problem = held_list.entry_problem(
                    entry,
                    fact=fact,
                    log=log,
                    verdicts=verdicts,
                    refusals=refusals,
                    legacy=legacy,
                    at=day,
                )
                if problem is not None:
                    unresolved.append({
                        "subject": key[0],
                        "facet": key[1],
                        "reason": entry.get("reason"),
                        "line": entry.get("line"),
                        "evidence_epoch": _evidence_epoch(entry, log, refusals),
                        "allowed_epochs": list(held_list._allowed_epochs(fact, at=day))
                        if fact is not None else [],
                        "problem": problem,
                    })
                    continue
                if held_list._released(
                    entry, fact, key, log=log, verdicts=verdicts,
                    clearings=clearings, sources=sources, history=history, cutoff=day,
                ):
                    released_count += 1
                else:
                    standing_count += 1

            return {
                "as_of": day.isoformat(),
                "simulated_open": list(open_facets or ()),
                "total": len(latest),
                "standing": standing_count,
                "ended": ended_count,
                "released": released_count,
                "unresolved_count": len(unresolved),
                "unresolved_by_facet": dict(
                    sorted(Counter(u["facet"] for u in unresolved).items())
                ),
                "summary": held_list.summary([u["problem"] for u in unresolved]),
                "unresolved": unresolved,
            }
    finally:
        registry.default = orig_default


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.data_dir.is_dir():
        print(f"check_held_listings: not a directory: {args.data_dir}", file=sys.stderr)
        return 2
    try:
        report = inspect(args.data_dir, as_of=args.as_of, open_facets=args.open_facet)
    except ValueError as error:
        print(f"check_held_listings: {error}", file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"as_of={report['as_of']} total={report['total']} standing={report['standing']} "
            f"ended={report['ended']} released={report['released']} "
            f"unresolved={report['unresolved_count']}"
        )
        if report["unresolved"]:
            print(f"summary: {report['summary']}")
            for u in report["unresolved"]:
                print(
                    f"  {u['subject']} | {u['facet']} | {u['reason']} | "
                    f"evidence={u['evidence_epoch']} allowed={u['allowed_epochs']} | {u['problem']}"
                )
    return 1 if report["unresolved_count"] else 0


if __name__ == "__main__":
    sys.exit(main())
