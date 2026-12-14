"""Verification log, work queue, and batch verification runner."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from decision.model import TargetRef, Verification, VerificationTarget
from decision.sources import RecheckReport
from schema import private_errors
from .dispatch import Result
from .engine import verify
from .models import Claim, DEFAULT_DIRECTORY, Extractor, _key, target_ref
from .regions import Regions

# --- the log -------------------------------------------------------------------------------------


class VerificationLog:
    """``verification/log.jsonl``: append-only; the latest outcome per target wins.

    ``path`` is the frozen legacy file; appends go to ``log-YYYY-MM.jsonl`` and reads see the
    legacy file then the segments, in order (MODEL-599, ``decision.log_segments``).
    Only this log is read, as ``decision.snapshot.collect_repo`` reads it. Other
    streams in the directory, such as ``supersessions.jsonl`` (MODEL-415), are not
    verifications.
    """

    def __init__(self, directory: str | Path = DEFAULT_DIRECTORY, *,
                 private: bool = False) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "log.jsonl"
        #: MODEL-491: the caller states the log is the private data's, so its rows count by the
        #: private rule (``verification_row_counts(..., retire=True)``); the public rule else.
        self.private = private

    def _counts(self, record: Verification) -> bool:
        from decision.model import verification_row_counts

        return verification_row_counts(record, retire=self.private)

    def append(self, verification: Verification) -> None:
        """Append to the segment of the UTC month, under the log's lock (MODEL-599,
        ``decision.log_segments.append_lines``); ``log.jsonl`` is frozen."""
        from decision.log_segments import append_lines

        append_lines(self.path, (verification.model_dump_json() + "\n").encode("utf-8"))

    def records(self) -> list[Verification]:
        """Every record. A line that repeats a key, in any spelling, is refused as the build
        refuses it (MODEL-554), never read as its last value."""
        from decision.log_segments import log_files
        from decision.owner_ruling import RepeatedKeyError, loads

        records = []
        # The legacy file, then the monthly segments in name order (MODEL-599).
        for path in log_files(self.path):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    with private_errors(path, line=number):
                        try:
                            loads(line)
                        except RepeatedKeyError:
                            raise RepeatedKeyError(f"{path}: line {number}: a JSON object "
                                                   "repeats a key") from None
                        records.append(Verification.model_validate_json(line))
        return records

    def latest(self) -> dict[tuple[str, str], Verification]:
        """Latest ``date`` wins; on a tie, the later line (as ``decision.snapshot`` reads it).

        A record that does not count (a same-family ``verified``) is skipped.
        """
        latest: dict[tuple[str, str], Verification] = {}
        for record in self.records():
            if not self._counts(record):
                continue
            key = _key(record.target)
            if key not in latest or record.date >= latest[key].date:
                latest[key] = record
        return latest

    def requarantined(self) -> list[VerificationTarget]:
        """Values a same-family ``verified`` vouches for that no counting record admits.

        Keyed by target and checked value, as ``decision.snapshot`` admits them:
        what MODEL-159's family rule keeps out until another family verifies it.
        """
        vouched: dict[tuple[str, str, str], VerificationTarget] = {}
        counting: dict[tuple[str, str, str], Verification] = {}
        for record in self.records():
            key = (record.target.kind, record.target.id, record.target.value_hash)
            if not self._counts(record):
                vouched[key] = record.target
            elif key not in counting or record.date >= counting[key].date:
                counting[key] = record
        return [target for key, target in sorted(vouched.items())
                if key not in counting or counting[key].outcome != "verified"]

    def is_quarantined(self, target: TargetRef | str) -> bool:
        record = self.latest().get(_key(target_ref(target)))
        return record is None or record.quarantined

    def quarantined_values(self, targets: Iterable[TargetRef | str] | None = None
                           ) -> list[TargetRef | VerificationTarget]:
        """Quarantined targets: of ``targets`` (never-verified ones included), else of the log."""
        latest = self.latest()
        if targets is None:
            return [r.target for key, r in sorted(latest.items()) if r.quarantined]
        refs = [target_ref(t) for t in targets]
        return [t for t in refs if _key(t) not in latest or latest[_key(t)].quarantined]


def is_quarantined(target: TargetRef | str, *, directory: str | Path = DEFAULT_DIRECTORY) -> bool:
    return VerificationLog(directory).is_quarantined(target)


def quarantined_values(targets: Iterable[TargetRef | str] | None = None, *,
                       directory: str | Path = DEFAULT_DIRECTORY
                       ) -> list[TargetRef | VerificationTarget]:
    return VerificationLog(directory).quarantined_values(targets)


# --- the queue -----------------------------------------------------------------------------------


@dataclass
class _Pending:
    claim: Claim | None = None
    trigger: Literal["new", "changed"] | None = None
    copies: dict[str, str] = field(default_factory=dict)
    last: dict[str, Any] | None = None


def data_row_targets(root: str | Path) -> set[tuple[str, str]]:
    """Every ``(kind, id)`` a card fact, an offering fact or an evidence row in ``root``
    holds, keyed as ``decision.snapshot.collect_repo`` keys them (MODEL-557)."""
    from decision.snapshot import collect_repo

    inputs = collect_repo(Path(root))
    rows: set[tuple[str, str]] = set()
    for record in (*inputs.models, *inputs.offerings, *inputs.subscriptions):
        for fact in record.get("facts") or []:
            if fact.get("id"):
                rows.add(("fact", str(fact["id"])))
    for row in inputs.evidence:
        if row.get("id"):
            rows.add(("evidence", str(row["id"])))
    return rows


#: Why ``Queue.retire`` retires a claim. ``no_data_row``: no card, offering or evidence row
#: holds the target any more, so nothing the claim describes is published (MODEL-557).
RETIRE_REASONS = frozenset({"no_data_row"})


class Queue:
    """``verification/queue/events.jsonl``: what to verify, and what to re-crawl.

    ``path`` is the frozen legacy file; appends go to ``events-YYYY-MM.jsonl`` and reads see
    the legacy file then the segments, in order (MODEL-599, ``decision.log_segments``).

    Events: ``collected`` (a claim filed), ``changed`` (a cited source changed),
    ``checked`` (a verification ran) and ``retired`` (the target's claim no longer
    stands; a later ``collected`` files it again).
    """

    def __init__(self, directory: str | Path = DEFAULT_DIRECTORY) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "queue" / "events.jsonl"

    def _append(self, events: Iterable[dict[str, Any]]) -> None:
        """Append to the segment of the UTC month, under the queue's lock (MODEL-599,
        ``decision.log_segments.append_lines``); ``events.jsonl`` is frozen."""
        from decision.log_segments import append_lines

        data = "".join(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n"
                       for event in events)
        if data:
            append_lines(self.path, data.encode("utf-8"))

    def file(self, claim: Claim, *, at: datetime) -> None:
        """A collector files a new or re-collected value: verify it before first use."""
        self._append([{"event": "collected", "at": at.isoformat(), "claim": claim.to_dict()}])

    def requeue(self, changed: RecheckReport | Iterable[str | TargetRef], *, at: datetime) -> None:
        """Re-verify what change detection re-queued, against each source's new copy."""
        copies: dict[str, str] = {}
        if isinstance(changed, RecheckReport):
            copies = {sid: st.snapshot.copy_ref for sid, st in changed.states.items()
                      if st.snapshot is not None}
            changed = changed.requeue
        self._append({"event": "changed", "at": at.isoformat(),
                      "target": target_ref(ref).model_dump(), "copies": copies}
                     for ref in changed)

    def checked(self, result: Result, *, at: datetime) -> None:
        self._append([{"event": "checked", "at": at.isoformat(),
                       "target": result.target.model_dump(), "outcome": result.outcome,
                       "diff": [d.to_dict() for d in result.diffs]}])

    def retire(self, targets: str | TargetRef | Iterable[str | TargetRef], *, at: datetime,
               reason: str, root: str | Path | None = None) -> None:
        """Retire filed claims whose data row is gone (MODEL-557): nothing is pending, filed
        or drawn for a target until a collector files it again.

        ``reason`` is one of ``RETIRE_REASONS``, a fixed code, never page text. The data
        checkout is always the parent of this queue's ``verification`` directory, so the
        rows checked are the rows of the checkout the event is written to; a ``root`` that
        names another directory is refused. The whole call is refused, and nothing is
        appended, when the queue is not at ``<root>/verification``, when the root holds no
        ``models`` directory, when a target has no filed claim, or when a card fact,
        offering fact or evidence row in the root still holds it (``data_row_targets``).
        No line is edited: the claim lines stay as history.
        """
        if reason not in RETIRE_REASONS:
            raise ValueError(f"retire reason must be one of {sorted(RETIRE_REASONS)}")
        refs = [target_ref(t) for t in ([targets] if isinstance(targets, (str, TargetRef))
                                        else targets)]
        keys = [_key(ref) for ref in refs]
        if not refs or len(set(keys)) != len(keys):
            raise ValueError("retire needs at least one target, each named once")
        if self.directory.name != "verification":
            raise ValueError("retire needs a queue at <data root>/verification")
        derived = self.directory.resolve().parent
        if root is not None and Path(root).resolve() != derived:
            raise ValueError("retire refused: root is not the checkout of this queue")
        root = derived
        if not (root / "models").is_dir():
            raise ValueError("retire needs the data checkout: no models directory at its root")
        filed, rows = self.filed(), data_row_targets(root)
        unfiled = sum(key not in filed for key in keys)
        live = sum(key in rows for key in keys)
        if unfiled or live:
            raise ValueError(f"retire refused: {unfiled} targets have no filed claim, "
                             f"{live} still have a data row; nothing appended")
        self._append([{"event": "retired", "at": at.isoformat(), "target": ref.model_dump(),
                       "reason": reason} for ref in refs])

    def _state(self) -> dict[tuple[str, str], _Pending]:
        from decision.log_segments import iter_lines

        state: dict[tuple[str, str], _Pending] = {}
        # The legacy file, then the monthly segments in name order (MODEL-599).
        events = [json.loads(line) for line in iter_lines(self.path) if line.strip()]

        def event_time(event: dict[str, Any]) -> datetime:
            at = datetime.fromisoformat(event["at"])
            return at if at.tzinfo is not None else at.replace(tzinfo=UTC)

        # Appended history can predate current state; equal instants keep line order.
        events.sort(key=event_time)
        for event in events:
            if event["event"] == "collected":
                claim = Claim.from_dict(event["claim"])
                state[_key(claim.target)] = _Pending(claim, "new", {}, event)
                continue
            if event["event"] == "retired":
                # The claim filed before is retired: no claim, no trigger, no recrawl.
                state[_key(TargetRef.model_validate(event["target"]))] = _Pending(last=event)
                continue
            entry = state.setdefault(_key(TargetRef.model_validate(event["target"])), _Pending())
            entry.last = event
            if event["event"] == "changed":
                entry.trigger = entry.trigger or "changed"
                entry.copies.update(event.get("copies") or {})
            elif event["event"] == "checked":
                entry.trigger, entry.copies = None, {}
        return state

    def pending(self, *, changed_only: bool = False) -> tuple[list[Claim], list[TargetRef]]:
        """Claims to verify (each source pinned to its newest copy), and re-queued refs
        no collector has filed a claim for."""
        claims, unknown = [], []
        for key, entry in self._state().items():
            if entry.trigger is None or (changed_only and entry.trigger != "changed"):
                continue
            if entry.claim is None:
                unknown.append(TargetRef(kind=key[0], id=key[1]))
                continue
            sources = tuple(
                s.model_copy(update={"snapshot_ref": entry.copies[s.source_id]})
                if s.source_id in entry.copies else s
                for s in entry.claim.sources
            )
            claims.append(replace(entry.claim, sources=sources))
        return claims, unknown

    def filed(self) -> dict[tuple[str, str], Claim]:
        """The latest claim a collector filed for each target, keyed ``(kind, id)``."""
        return {key: entry.claim for key, entry in self._state().items()
                if entry.claim is not None}

    def recrawl_requests(self) -> list[tuple[TargetRef, str]]:
        """Targets whose last check failed and that no collector has filed again."""
        return [
            (TargetRef(kind=key[0], id=key[1]), entry.last["outcome"])
            for key, entry in self._state().items()
            if entry.last and entry.last["event"] == "checked"
            and entry.last["outcome"] not in {"verified", "cited"}
        ]


# --- a run ---------------------------------------------------------------------------------------


@dataclass
class RunReport:
    changed_only: bool
    results: list[Result] = field(default_factory=list)
    #: Re-queued refs with no filed claim: nothing to verify them against.
    unknown: list[TargetRef] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("verified", "mismatch", "unreachable", "skipped"), 0)
        skipped_no_copy = 0
        for r in self.results:
            if r.outcome == "cited":
                counts.setdefault("cited", 0)
            counts[r.outcome] += 1
            if r.outcome == "skipped" and _only_no_copy(r.reason):
                skipped_no_copy += 1
        counts["skipped_no_copy"] = skipped_no_copy
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_only": self.changed_only,
            "counts": self.counts,
            "results": [
                {"target": ref_str(r.target), "outcome": r.outcome,
                 "diff": [d.to_dict() for d in r.diffs], "reason": r.reason,
                 "verifier": r.verification.verifier.model_dump() if r.verification else None}
                for r in self.results
            ],
            "unknown": [ref_str(t) for t in self.unknown],
        }


def _only_no_copy(reason: str | None) -> bool:
    """True when every segment of ``reason`` is an absent-copy skip."""
    if not reason:
        return False
    parts = [part.strip() for part in reason.split(";")]
    return all(part.startswith("no retained copy in this cache:") for part in parts)


def ref_str(target: TargetRef) -> str:
    return f"{target.kind}:{target.id}"


def run(queue: Queue, log: VerificationLog, regions: Regions, extractors: Sequence[Extractor],
        *, today: date, changed_only: bool = False, at: datetime | None = None,
        only: str | None = None) -> RunReport:
    """Verify queued claims and log checks. Cited claims are checked without a
    Verification record; skipped claims stay queued and unlogged.

    ``only`` keeps claims whose target id starts with that prefix. Other pending
    claims are not checked and not logged.
    """
    at = at or datetime.now(UTC)
    claims, unknown = queue.pending(changed_only=changed_only)
    if only:
        claims = [claim for claim in claims if claim.target.id.startswith(only)]
        unknown = [target for target in unknown if target.id.startswith(only)]
    report = RunReport(changed_only, unknown=unknown)
    for claim in claims:
        result = verify(claim, regions, extractors, today=today)
        report.results.append(result)
        if result.verification is not None:
            log.append(result.verification)
            queue.checked(result, at=at)
        elif result.outcome == "cited":
            queue.checked(result, at=at)
    return report
