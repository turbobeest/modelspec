"""Read one page, prove one card fact's value and write it to the card (MODEL-646).

``python -m scripts.prove_fact --data-dir <data checkout> --subject <model id> --facet <facet>
--source <source id> [--accept-not-disclosed] [--no-write] [--private-data]``

``decision.proof_gate.prove`` reads the page under template @2 and returns the card record or a
named refusal (docs/design/proof-of-a-value.md). A record is written by
``scripts.cited_offering.apply``: the card fact (``file_owner_ruling.replace_fact``, every other
byte kept), then its claim in the queue, then the end row of the fact's held listing, once the
filed fact passes the build's own test (``proof_record.proof_problem``) against the logs on
disk. Only this command writes a proof block.

A fact whose proof names this page and its visible text is ``value_unchanged``, and no reader is
asked. If its latest queue claim is not the one its record makes (the card was written and the
claim was not), the run files that claim, with no read; if that claim is filed and no check
follows it, the run appends its ``checked`` event. Either way it then ends the fact's held
listing, so a listing end that failed on an earlier run is tried again.

``--no-write`` still reads and logs, so it spends a read of the page. With one read of the page
left in the fact's epoch (``proof_gate.MAX_PAGE_READS``) it reads nothing, writes nothing and
says why.

One run per fact at a time: ``prove`` takes no lock, and neither does this.

The output is one JSON line: the outcome, the reason, each reader's ``proof``, ``reason`` and
``check`` from the template @2 read line this run logged last, what was written and the
listing's result. It holds no value and no words of the page. A bad argument is not echoed.

Exit codes: 0 filed, or the gate refused or found nothing to write; 1 the write was refused,
nothing written; 2 bad arguments; 3 the listing stays; 4 the write failed part way
(``write_failed``, an ``OSError`` or a failed lookup), the line saying whether the card was
written.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from decision.cited_change import CitedChange, Lookup, LookupFailed, fact_epoch, lookup
from decision.cited_reader import (
    ATTEMPTS_FILE,
    TEMPLATE_V2,
    Reader,
    attempts,
    upcoming_epoch_root,
)
from decision.proof import STALE_KIND
from decision.proof_gate import MAX_PAGE_READS, counted_reads, prove, prove_not_disclosed
from decision.retention import using_data_dir
from scripts import cited_offering
from scripts.fresh_cited_read import _Parser as _QuietParser

#: The CLI completion's call budget for one run: two reads with one retry each, and a
#: confirmation with one retry.
CLAUDE_CALLS = 6


class _Parser(_QuietParser):
    def error(self, message):  # never echo an argument
        self.exit(2, "prove_fact: bad arguments (see --help)\n")


def default_readers() -> list[Reader]:
    """Two subscription CLIs of different families, as ``cited_offering.default_readers``. No
    vendor API."""
    from decision.verify import ClaudeCLICompletion

    return [Reader("codex-cli", "openai", cited_offering._codex_version(),
                   cited_offering.codex_ask),
            Reader("claude-cli", "anthropic", cited_offering.CLAUDE_VERSION,
                   cited_offering._marked(ClaudeCLICompletion(max_calls=CLAUDE_CALLS)))]


def _parser() -> _Parser:
    ap = _Parser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--subject", required=True, help="the model id")
    ap.add_argument("--facet", required=True)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", help="the registered source id to read")
    mode.add_argument("--not-disclosed-sources", nargs="+", metavar="SOURCE_ID",
                      help="two or more registered source ids with logged agreed silences "
                           "to record not_disclosed; enforces proof-gate multi-page silence, "
                           "silence-refusal, distinct-content and other_source_unread invariants "
                           "(MODEL-645 §8.6 conditions 3, 5, >= 2 official pages; full search-"
                           "ladder conditions 1, first-rung 2, 4 are checked by the fill-loop "
                           "evaluator)")
    ap.add_argument("--accept-not-disclosed", action="store_true",
                    help="two readers finding the page silent confirm a fact filed "
                         "not_disclosed (otherwise silent)")
    ap.add_argument("--no-write", action="store_true",
                    help="read and log, but write nothing; a --no-write run spends a read of "
                         "the page, and with one read left it reads nothing")
    ap.add_argument("--private-data", action="store_true",
                    help="--data-dir is the private data: apply MODEL-491's counting rule")
    ap.add_argument("--upcoming-epoch", action="store_true",
                    help="read in the facet's scheduled future opening epoch before its since day "
                         "(MODEL-646 section 9.11 transition rule)")
    return ap


def _log_length(data_dir: Path) -> int | None:
    from decision.quarantine_clearing import AttemptLog

    try:
        return len(AttemptLog.read(data_dir / ATTEMPTS_FILE).lines)
    except (OSError, ValueError):
        return None


def _readers_read(data_dir: Path, before: int | None, *, subject: str, facet: str,
                  epoch: str | None) -> list[dict[str, Any]]:
    """Each reader's ``proof``, ``reason`` and ``check`` on the last template @2 read line this
    run logged: of the fact's epoch as read before the run, past the log's length then, not a
    stale line. No value and no span."""
    from decision.quarantine_clearing import AttemptLog

    if before is None or epoch is None:
        return []
    try:
        log = AttemptLog.read(data_dir / ATTEMPTS_FILE)
    except (OSError, ValueError):
        return []
    reads = [entry for entry in log.entries[before:]
             if (entry.get("subject"), entry.get("facet"), entry.get("epoch"))
             == (subject, facet, epoch)
             and entry.get("template") == TEMPLATE_V2 and entry.get("kind") != STALE_KIND]
    readers = reads[-1].get("readers") if reads else None
    if not isinstance(readers, list):
        return []
    return [{key: reader.get(key) for key in ("reader_id", "proof", "reason", "check")}
            for reader in readers if isinstance(reader, Mapping)]


def _found(subject: str, facet: str, data_dir: Path) -> Lookup | None:
    try:
        return lookup(subject, facet, data_dir)
    except LookupFailed:
        return None


def _target_epoch(found: Lookup | None, *, facet: str, upcoming_epoch: bool) -> str | None:
    if found is None:
        return None
    if upcoming_epoch:
        return upcoming_epoch_root(facet)
    return fact_epoch(found.fact)


def _last_read_left(found: Lookup | None, *, subject: str, facet: str, source_id: str,
                    data_dir: Path, upcoming_epoch: bool = False) -> bool:
    """The source's page has at most one read left for the fact in its epoch."""
    if found is None:
        return False
    epoch = _target_epoch(found, facet=facet, upcoming_epoch=upcoming_epoch)
    if epoch is None:
        return False
    row = found.sources.get(source_id)
    url = row.get("url") if isinstance(row, Mapping) else None
    if not isinstance(url, str) or not url:
        return False
    try:
        logged = attempts(subject, facet, epoch, data_dir=data_dir)
    except (OSError, ValueError):
        return False  # ``prove`` refuses a log it cannot read before it reads
    return MAX_PAGE_READS - counted_reads(logged).get(url, 0) <= 1


def _record_of(fact: Mapping[str, Any], subject: str, facet: str) -> dict[str, Any]:
    """The record a filed proof fact was written from, as far as its claim reads it."""
    sources = [dict(s) for s in fact["sources"]]
    if not sources:
        raise ValueError("no sources")
    out: dict[str, Any] = {"subject": subject, "facet": facet, "value": fact.get("value"),
                           "state": fact.get("state"), "source": sources[0],
                           "derivation": json.loads(json.dumps(fact["derivation"]))}
    if len(sources) > 1:
        out["sources"] = sources
    return out


def _target_at(queue: Any, target: tuple[str, str]) -> datetime | None:
    """The instant of the target's latest queue event, as ``Queue`` orders events (no time zone
    means UTC)."""
    from decision.log_segments import iter_lines

    latest = None
    for raw in iter_lines(queue.path):
        if not raw.strip():
            continue
        event = json.loads(raw)
        ref = event["claim"]["target"] if event.get("event") == "collected" else event["target"]
        if (ref["kind"], ref["id"]) != target:
            continue
        at = datetime.fromisoformat(event["at"])
        at = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
        latest = at if latest is None else max(latest, at)
    return latest


def _canonical(claim: Any) -> str:
    return json.dumps(claim.to_dict(), sort_keys=True, separators=(",", ":"))


def file_missing_claim(data_dir: Path, subject: str, facet: str, *,
                       private: bool = False) -> bool:
    """For a fact whose proof is filed on the card: file the claim its record makes, when the
    fact's latest queue claim is not that one (none, another, or one retired since). It is filed
    at the read time, or at the target's latest queue event when that is later, so it stands.
    When the latest claim is that one and its ``collected`` event is the target's last (the
    ``checked`` event was not appended), only the ``checked`` event is appended, at the
    ``collected`` event's time. No read. ``True`` when it filed either. Raises
    ``cited_offering.WriteRefused`` for a fact that is not a proof this writer files, one the
    build would not serve, or a queue that cannot be read."""
    from decision.verify import Queue, Result

    try:
        found = lookup(subject, facet, data_dir)
    except LookupFailed as error:
        raise cited_offering.WriteRefused(f"the fact cannot be read: {error}") from None
    fact = dict(found.fact)
    if found.kind != "model" or found.path is None:
        raise cited_offering.WriteRefused("not a card fact")
    try:
        record = _record_of(fact, subject, facet)
    except (KeyError, TypeError, ValueError):
        raise cited_offering.WriteRefused("the fact cites no one source") from None
    if cited_offering.proof_rule(record) is None:
        raise cited_offering.WriteRefused("the fact is not a proof this writer files")
    claim = cited_offering.claim(record, found)
    queue = Queue(data_dir / "verification")
    target = (claim.target.kind, claim.target.id)
    try:
        entry = queue._state().get(target)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise cited_offering.WriteRefused(
            f"the queue cannot be read: {type(error).__name__}") from None
    latest = entry.claim if entry is not None else None
    if latest is not None and _canonical(latest) == _canonical(claim):
        last = entry.last or {}
        if last.get("event") != "collected":
            return False
        cited_offering.proof_stands(fact, subject, found, data_dir, private=private)
        at = datetime.fromisoformat(str(last["at"]))
        queue.checked(Result(claim.target, "cited", reason=cited_offering.checked_reason(record)),
                      at=at if at.tzinfo is not None else at.replace(tzinfo=UTC))
        return True
    cited_offering.proof_stands(fact, subject, found, data_dir, private=private)
    # The queue orders events by instant: a claim filed at the read time would sort before an
    # event logged after it (a ``retired``) and would never stand. Equal instants keep line order.
    at = max(datetime.fromisoformat(s["retrieved_at"])
             for s in (record.get("sources") or [record["source"]]))
    try:
        logged = _target_at(queue, target)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise cited_offering.WriteRefused(
            f"the queue cannot be read: {type(error).__name__}") from None
    cited_offering.file_claim(record, claim, data_dir,
                              at=max(at, logged) if logged is not None else at)
    return True


def _run(args: Any, readers: Sequence[Reader] | None, request: Any) -> int:
    data_dir: Path = args.data_dir
    subject, facet = args.subject, args.facet
    line: dict[str, Any] = {"outcome": None, "reason": None, "readers": [],
                            "written": {"card": None, "claim": False}, "listing": None}

    def done(code: int) -> int:
        print(json.dumps(line))
        return code

    found = _found(subject, facet, data_dir)
    if args.not_disclosed_sources:
        outcome: CitedChange = prove_not_disclosed(
            subject=subject, facet=facet, source_ids=args.not_disclosed_sources,
            private=args.private_data, upcoming_epoch=args.upcoming_epoch)
        line.update(outcome=outcome.outcome, reason=outcome.reason, readers=[])
    else:
        if args.no_write and _last_read_left(found, subject=subject, facet=facet,
                                             source_id=args.source, data_dir=data_dir,
                                             upcoming_epoch=args.upcoming_epoch):
            line.update(outcome="refused", reason="last_read_kept")
            return done(0)
        epoch = _target_epoch(found, facet=facet, upcoming_epoch=args.upcoming_epoch)
        before = _log_length(data_dir)
        outcome = prove(
            subject=subject, facet=facet, source_id=args.source,
            readers=default_readers() if readers is None else readers, request=request,
            accept_not_disclosed=args.accept_not_disclosed, private=args.private_data,
            upcoming_epoch=args.upcoming_epoch)
        line.update(outcome=outcome.outcome, reason=outcome.reason,
                    readers=_readers_read(data_dir, before, subject=subject, facet=facet,
                                          epoch=epoch))
    if args.no_write:
        return done(0)
    report: dict[str, Any] = {}
    card = found.path if found is not None else None
    before_card = _bytes(card)
    try:
        if outcome.changed:
            path = cited_offering.apply(outcome, data_dir=data_dir, private=args.private_data,
                                        report=report)
            line["written"] = {"card": path.relative_to(data_dir).as_posix(), "claim": True}
        elif outcome.reason == "value_unchanged":
            if file_missing_claim(data_dir, subject, facet, private=args.private_data):
                line["written"]["claim"] = True
            from decision.held_list import end_listing_after_write

            report["listing"] = end_listing_after_write(data_dir, subject, facet)
    except cited_offering.WriteRefused as error:
        line.update(outcome="write_refused", reason=str(error))
        return done(1)
    except (OSError, LookupFailed) as error:
        changed = card is not None and _bytes(card) != before_card
        line.update(outcome="write_failed", reason=type(error).__name__)
        line["written"]["card"] = card.relative_to(data_dir).as_posix() if changed else None
        return done(4)
    line["listing"] = report.get("listing")
    return done(3 if (report.get("listing") or {}).get("problem") else 0)


def _bytes(path: Path | None) -> bytes | None:
    """The file's bytes, or ``None`` when there is no file or it cannot be read."""
    try:
        return path.read_bytes() if path is not None else None
    except OSError:
        return None


def main(argv: list[str] | None = None, *, readers: Sequence[Reader] | None = None,
         request: Any = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.not_disclosed_sources and args.accept_not_disclosed:
        parser.exit(
            2,
            "prove_fact: --accept-not-disclosed cannot be combined with --not-disclosed-sources\n",
        )
    with using_data_dir(args.data_dir):
        return _run(args, readers, request)


if __name__ == "__main__":
    sys.exit(main())
