"""The listed held facts of the private data (MODEL-491, orchestrator 2026-11-27).

Once ``retained-source-proof@1`` stops counting, a few facts stay held for an honest reason: two
readers disagreed (a split), both found the page silent where a retaining page files no absence,
or the gate refused the fact before any read. Each is listed in the append-only log
``verification/held.jsonl``, one line per listing, with exactly ``FIELDS``:

    {"rule": "held-fact@1", "subject": "<card id>", "facet": "<facet>",
     "fact_id": "<card id>#<facet>", "value_hash": "<value hash of the fact as filed>",
     "reason": "split" | "silent" | "refused",
     "line": "sha256:<hash of the gate-written attempt or refusal line>",
     "verdicts": [], "recorded_at": "<ISO time with zone>"}

A listing stands only when it resolves (``entry_problem``) to one line the gate wrote for this
fact and its current value; verification rows alone never excuse a gap:
- the fact is on its card at its location id, and ``value_hash`` binds its value as filed;
- ``split`` or ``silent``: ``line`` is the hash of exactly one attempt line for this subject and
  facet that shows that hold (``hold_evidence.hold_kind``): the gate tagged it with that reason
  (``kind``, written by ``read_page`` under the line's hash), or it is an untagged read in the
  attempt log's pinned legacy prefix. Never a flag a hand-appended line declares for itself. It
  must be a complete harness attempt with its prompt, page and text hashes. It was read in the
  fact's current epoch (``cited_change.fact_epoch``), or in the clearing epoch opened in that
  epoch for a verdict that holds the fact now on its current value (the gate's read when asked
  to clear that hold). It carries its two readers' answers, from two distinct known families,
  which differ for a split, and are both null, with ``agreed_value`` null, for a silent read.
  Its ``filed_value`` binds the fact's current value hash: a legacy line, or a tagged line of a
  known fact, that logged no filed value, or another one, does not resolve.
- ``refused``: ``line`` is the hash of exactly one line of the gate's refusal log
  (``hold_evidence.REFUSALS_FILE``), written when the gate refused this fact before any read,
  with exactly its fields and rule, for this fact, a value hash that binds its current value
  and its current epoch.

The latest listing of a fact decides. It no longer applies once a clearing cleared after it
releases the fact by the shared test the gate and the build use
(``quarantine_clearing.fact_released``), for that fact and its value. That is how a hold ends:
the log is never rewritten. The build serves a standing listing as held, never cited or
verified, and does not count it as a gap. A listing that does not resolve fails the build, and an
unlisted gap still fails it. The site loader withholds a standing listing too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

HELD_FILE = "verification/held.jsonl"
RULE = "held-fact@1"
FIELDS = ("rule", "subject", "facet", "fact_id", "value_hash", "reason", "line", "verdicts",
          "recorded_at")
REASONS = ("split", "silent", "refused")
_REF = re.compile(r"sha256:[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


#: MODEL-605: a dated price's listing binds the price's dates (``model.fact_verification_value``),
#: which the gate's attempt line does not log (it logs the raw ``filed_value``). Its own evidence
#: is shown after a re-file only through the dates the fact is filed with now: a re-file that
#: keeps the listed dates ends it, one that changes them cannot, with this fixed phrase.
DATED_PRICE = ("a dated price's listing ends only on a re-file that keeps its listed dates "
               "(MODEL-605)")


def dated_price(fact: Mapping[str, Any] | None) -> bool:
    """Whether a fact is a dated price: it carries an ``effective_from`` or ``effective_until``."""
    return isinstance(fact, Mapping) and any(
        fact.get(k) not in (None, "") for k in ("effective_from", "effective_until"))


def read(path: Path) -> list[dict[str, Any]]:
    """The listing lines, parsed by the refusing reader (a repeated key refuses)."""
    from decision.owner_ruling import loads

    if not path.is_file():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            entry = loads(raw)
            if not isinstance(entry, dict):
                raise ValueError("a held line is not a JSON object")
            out.append(entry)
    return out


def _at(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _spelled(attempt: Mapping[str, Any], value: Any, facet: str) -> str:
    """A value of an attempt line in the spelling its comparisons read: ``proof.value_key`` for a
    template @2 line (``proof.is_v2``), ``cited_reader.canonical`` for any other."""
    from decision.cited_reader import canonical
    from decision.proof import is_v2, value_key

    return value_key(value, facet) if is_v2(attempt) else canonical(value, facet)


def _allowed_epochs(fact: Mapping[str, Any], *, at: object = None) -> tuple[str, ...]:
    """The epoch(s) a held listing on ``fact`` resolves in on ``at`` (today when ``None``):
    normally the fact's epoch on ``at`` (``cited_change.fact_epoch``). Before any scheduled
    ``epoch_versions`` transition day (``future_epoch_roots`` is non-empty on ``at``), a plain
    fact's listing resolves in either the epoch in force on ``at`` or any scheduled future epoch,
    so historical ``as_of`` builds spanning multiple epochs and pre-opening data PRs (MODEL-646
    section 9.11) both resolve cleanly while builds on or after the latest ``since`` enforce only
    the opened epoch."""
    from decision.cited_change import cited_change_block, fact_epoch
    from decision.cited_reader import future_epoch_roots
    from decision.owner_ruling import ruling_block

    current = fact_epoch(fact, at=at)
    if cited_change_block(fact) is None and ruling_block(fact) is None:
        future = tuple(
            root for root in future_epoch_roots(str(fact.get("facet")), at)
            if root != current
        )
        if future:
            return (current, *future)
    return (current,)


def entry_problem(entry: Mapping[str, Any], *, fact: Mapping[str, Any] | None, log: Any,
                  verdicts: Mapping[tuple[str, str, str], Any],
                  refusals: Sequence[str] = (), legacy: Sequence[str] = (),
                  at: object = None) -> str | None:
    """Why one listing does not resolve, or ``None``. ``fact`` is the card's fact at the
    listing's location (``None`` when there is none), ``log`` the attempt log
    (``quarantine_clearing.AttemptLog``) and ``verdicts`` the verification log ranked by the
    build's own rule."""
    from decision.cited_change import _check_identities
    from decision.cited_reader import logged_filed_value
    from decision.hold_evidence import hold_kind
    from decision.model import fact_verification_value, matching_value_hashes
    from decision.owner_ruling import loads
    from decision.quarantine_clearing import line_hash
    from decision.retained_correction import _unordered

    if set(entry) != set(FIELDS) or entry.get("rule") != RULE:
        return "a held line has exactly its fields and rule"
    subject, facet = entry.get("subject"), entry.get("facet")
    if not isinstance(subject, str) or not isinstance(facet, str) \
            or entry.get("fact_id") != f"{subject}#{facet}":
        return "the held line names no location id"
    if _at(entry.get("recorded_at")) is None:
        return "the held line has no zoned time"
    if fact is None:
        return "the held line names a fact that is not on its card"
    if fact.get("id") not in (None, entry["fact_id"]):
        return "the fact's stored id is not its location id"
    value = fact_verification_value(fact)
    unordered = _unordered(facet)
    if not _REF.fullmatch(str(entry.get("value_hash") or "")) \
            or not matching_value_hashes(value, [entry["value_hash"]], unordered=unordered):
        return "the held line names another value of the fact"
    reason = entry.get("reason")
    if reason not in REASONS:
        return "the held line names no known reason"
    if entry.get("verdicts") != [] or not isinstance(entry.get("line"), str) \
            or not _REF.fullmatch(entry["line"]):
        return "a split, silent or refused hold names one line and no verdicts"
    if reason == "refused":
        return _refusal_problem(entry, fact, refusals or (), unordered=unordered, at=at)
    raws = [raw for raw in log.lines if line_hash(raw) == entry["line"]]
    if len(raws) != 1:
        return "the held line's attempt is not a line of the attempt log"
    attempt = loads(raws[0])
    if (attempt.get("subject"), attempt.get("facet")) != (subject, facet):
        return "the attempt line is for another fact"
    # Only what the gate wrote into the line, under its hash, or an untagged read inside the
    # attempt log's pinned legacy prefix: never flags a hand-appended line declares for itself.
    if hold_kind(log, raws[0], legacy=legacy) != reason:
        return "the attempt line is not one the gate tagged with this reason, nor a legacy read"
    if attempt.get("complete") is not True or attempt.get("harness") is not True \
            or not all(_HEX64.fullmatch(str(attempt.get(k) or ""))
                       for k in ("prompt_sha256", "page_sha256", "text_sha256")):
        return "the attempt line is not a complete harness attempt with its hashes"
    readers = attempt.get("readers")
    if not isinstance(readers, list) or len(readers) != 2 \
            or not all(isinstance(r, Mapping) and "value" in r for r in readers):
        return "the attempt line does not carry its two readers' answers"
    from types import SimpleNamespace

    if _check_identities([SimpleNamespace(**{k: r.get(k) for k in ("reader_id", "family",
                                                                   "version")})
                          for r in readers]) is not None:
        return "the attempt's readers are not two distinct known families"
    answers = [_spelled(attempt, r["value"], facet) for r in readers]
    if reason == "split" and not (attempt.get("agreed") is False and answers[0] != answers[1]):
        return "a split hold names an attempt whose readers did not disagree"
    if reason == "silent" and not (attempt.get("agreed") is True
                                   and attempt.get("agreed_value") is None
                                   and all(r["value"] is None for r in readers)):
        return "a silent hold names an attempt whose readers did not both find nothing"
    allowed = _allowed_epochs(fact, at=at)
    if attempt.get("epoch") not in allowed and not _clearing_read(attempt, entry, fact, verdicts,
                                                                  at=at):
        return "the attempt was not read in the fact's epoch or a holding verdict's clearing epoch"
    # The value the gate logs for this fact now (``cited_reader.logged_filed_value``, the very
    # function ``read_page`` writes it with): a legacy line is bound to the fact's current value
    # only by the value it logged, and the gate logs one on every read of a known fact.
    logged, current = logged_filed_value(fact)
    if "filed_value" in attempt:
        if not logged or _spelled(attempt, attempt["filed_value"], facet) \
                != _spelled(attempt, current, facet):
            return "the attempt was read against another value of the fact"
    elif "kind" not in attempt or logged:
        return "the attempt was not read against this fact's value"
    return None


def _clearing_read(attempt: Mapping[str, Any], entry: Mapping[str, Any], fact: Mapping[str, Any],
                   verdicts: Mapping[tuple[str, str, str], Any], *, at: object = None) -> bool:
    """Whether the attempt was read in the clearing epoch (``quarantine_clearing.clearing_epoch``)
    of a verdict that holds the fact now on its current value, opened in one of the fact's
    allowed epochs (``_allowed_epochs``): the gate's read when asked to clear that very hold."""
    from decision.cited_change import held_rows
    from decision.model import fact_verification_value, matching_value_hashes
    from decision.quarantine_clearing import base_epoch, verdict_sha256
    from decision.retained_correction import _unordered

    allowed = _allowed_epochs(fact, at=at)
    value = fact_verification_value(fact)
    unordered = _unordered(str(entry["facet"]))
    try:
        holding = [verdict_sha256(row) for key, row in
                   held_rows(verdicts, (entry["fact_id"],), fact)
                   if matching_value_hashes(value, [key[2]], unordered=unordered)]
        # MODEL-603: a key-value "name not found" mismatch no longer holds the fact, but a
        # listing read in its clearing epoch still names a hold the gate read under: it stands,
        # so the fact stays withheld until it is read again.
        holding += [verdict_sha256(row) for key, row in
                    (getattr(verdicts, "abstained", None) or {}).items()
                    if key[0] == "fact" and key[1] == entry["fact_id"]
                    and matching_value_hashes(value, [key[2]], unordered=unordered)]
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    return any(base_epoch(attempt.get("epoch"), h) in allowed for h in holding)


def _refusal_problem(entry: Mapping[str, Any], fact: Mapping[str, Any], refusals: Sequence[str],
                     *, unordered: bool, at: object = None) -> str | None:
    """Why a ``refused`` listing's line is not the gate's refusal of this fact, as filed now."""
    from decision.hold_evidence import REFUSAL_FIELDS, REFUSAL_RULE
    from decision.model import matching_value_hashes
    from decision.owner_ruling import loads
    from decision.quarantine_clearing import line_hash

    raws = [raw for raw in refusals if line_hash(raw) == entry["line"]]
    if len(raws) != 1:
        return "the held line's refusal is not a line of the refusal log"
    try:
        refusal = loads(raws[0])
    except ValueError:
        return "the refusal line cannot be read"
    if not isinstance(refusal, Mapping) or set(refusal) != set(REFUSAL_FIELDS) \
            or refusal.get("rule") != REFUSAL_RULE or refusal.get("kind") != "refusal":
        return "the refusal line is not one the gate wrote"
    if (refusal.get("subject"), refusal.get("facet"), refusal.get("fact_id")) \
            != (entry["subject"], entry["facet"], entry["fact_id"]):
        return "the refusal line is for another fact"
    if not isinstance(refusal.get("reason"), str) or not refusal["reason"] \
            or _at(refusal.get("at")) is None:
        return "the refusal line names no reason or no zoned time"
    from decision.model import fact_verification_value

    if not matching_value_hashes(fact_verification_value(fact), [str(refusal.get("value_hash"))],
                                 unordered=unordered):
        return "the refusal was of another value of the fact"
    if refusal.get("epoch") not in _allowed_epochs(fact, at=at):
        return "the refusal was not in the fact's current epoch"
    return None


def evidence_problem(entry: Mapping[str, Any], *, log: Any, refusals: Sequence[str] = (),
                     legacy: Sequence[str] = (),
                     dates: Mapping[str, Any] | None = None) -> str | None:
    """Why a listing's own evidence is not a hold the gate logged, or ``None`` (MODEL-603): the
    checks of ``entry_problem`` that do not depend on the fact as filed now, so they still hold
    after the fact is re-filed. The line is exactly one gate-written refusal line, or one
    attempt line the gate tagged with the listing's reason (or an untagged legacy read), for the
    listing's fact, on the listing's value, logged no later than the listing."""
    from types import SimpleNamespace

    from decision.cited_change import _check_identities
    from decision.hold_evidence import REFUSAL_FIELDS, REFUSAL_RULE, hold_kind
    from decision.model import fact_verification_value, matching_value_hashes
    from decision.owner_ruling import loads
    from decision.quarantine_clearing import line_hash
    from decision.retained_correction import _unordered

    facet = str(entry.get("facet"))
    listed_at = _at(entry.get("recorded_at"))
    if listed_at is None:
        return "the held line has no zoned time"
    if entry.get("reason") == "refused":
        raws = [raw for raw in refusals if line_hash(raw) == entry.get("line")]
        if len(raws) != 1:
            return "the held line's refusal is not a line of the refusal log"
        try:
            refusal = loads(raws[0])
        except ValueError:
            return "the refusal line cannot be read"
        if not isinstance(refusal, Mapping) or set(refusal) != set(REFUSAL_FIELDS) \
                or refusal.get("rule") != REFUSAL_RULE or refusal.get("kind") != "refusal" \
                or (refusal.get("subject"), refusal.get("facet"), refusal.get("fact_id")) \
                != (entry.get("subject"), entry.get("facet"), entry.get("fact_id")) \
                or refusal.get("value_hash") != entry.get("value_hash"):
            return "the refusal line is not the gate's refusal of the listed fact and value"
        at = _at(refusal.get("at"))
        if not refusal.get("reason") or at is None or at > listed_at:
            return "the refusal line names no reason, or is later than the listing"
        return None
    raws = [raw for raw in log.lines if line_hash(raw) == entry.get("line")]
    if len(raws) != 1:
        return "the held line's attempt is not a line of the attempt log"
    attempt = loads(raws[0])
    if (attempt.get("subject"), attempt.get("facet")) != (entry.get("subject"), facet):
        return "the attempt line is for another fact"
    if hold_kind(log, raws[0], legacy=legacy) != entry.get("reason"):
        return "the attempt line is not one the gate tagged with this reason, nor a legacy read"
    if attempt.get("complete") is not True or attempt.get("harness") is not True \
            or not all(_HEX64.fullmatch(str(attempt.get(k) or ""))
                       for k in ("prompt_sha256", "page_sha256", "text_sha256")):
        return "the attempt line is not a complete harness attempt with its hashes"
    readers = attempt.get("readers")
    if not isinstance(readers, list) or len(readers) != 2 \
            or not all(isinstance(r, Mapping) and "value" in r for r in readers) \
            or _check_identities([SimpleNamespace(**{k: r.get(k) for k in
                                                     ("reader_id", "family", "version")})
                                  for r in readers]) is not None:
        return "the attempt's readers are not two distinct known families"
    answers = [_spelled(attempt, r["value"], facet) for r in readers]
    if entry.get("reason") == "split" and not (attempt.get("agreed") is False
                                                and answers[0] != answers[1]):
        return "a split hold names an attempt whose readers did not disagree"
    if entry.get("reason") == "silent" and not (attempt.get("agreed") is True
                                                 and attempt.get("agreed_value") is None
                                                 and all(r["value"] is None for r in readers)):
        return "a silent hold names an attempt whose readers did not both find nothing"
    at = _at(attempt.get("at"))
    if at is None or at > listed_at:
        return "the attempt line is later than the listing"
    # The value the line was read against: the gate logs ``filed_value`` on every read of a known
    # fact, so a line without it was read against a fact filed with no value. A dated price's
    # listing binds the price's dates, which the line does not log: they are shown only through
    # the dates the fact is filed with now (MODEL-605, ``DATED_PRICE``).
    absent = fact_verification_value({"facet": facet, "value": None, "state": "not_disclosed"})
    listed = str(entry.get("value_hash"))
    if "filed_value" in attempt:
        known = {"facet": facet, "value": attempt["filed_value"], "state": "known"}
        candidates = [fact_verification_value(known)]
        if dated_price(dates):
            # MODEL-605: a dated price's listing binds its dates too; the line logs the raw
            # price. The dates the fact is filed with now (``dates``) are tried: the listed hash
            # matches only when they are the listed ones, so nothing is assumed.
            candidates.append(fact_verification_value(
                {**known, "effective_from": dates.get("effective_from"),
                 "effective_until": dates.get("effective_until")}))
        if not any(matching_value_hashes(c, [listed], unordered=_unordered(facet))
                   for c in candidates):
            return DATED_PRICE if dated_price(dates) else \
                "the attempt was read against another value than the listed one"
    elif "kind" not in attempt or not matching_value_hashes(absent, [listed], unordered=False):
        return "the attempt was not read against the listed value"
    return None


def standing(entries: Sequence[Mapping[str, Any]], *, fact_at: Callable[[str, str], Any],
             log: Any, verdicts: Mapping[tuple[str, str, str], Any],
             clearings: Sequence[Mapping[str, Any]] = (), sources: Mapping[str, str] | None = None,
             history: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
             cutoff: Any = None, refusals: Sequence[str] = (),
             legacy: Sequence[str] = (),
             at: object = None,
             source_kinds: Mapping[str, str] | None = None) -> tuple[set[tuple[str, str]], list[str]]:
    """``(the (subject, facet) pairs a standing listing holds, problems)``. The latest listing
    of a fact decides. It no longer stands once a clearing releases the fact by the same shared
    test the gate and the build use (``quarantine_clearing.fact_released``), for this fact and
    its value, with a clearing line cleared after the listing. Every problem is a fixed phrase
    and a count, never an id or a value."""
    latest: dict[tuple[str, str], Mapping[str, Any]] = {}
    problems: list[str] = []
    for entry in entries:
        latest[(str(entry.get("subject")), str(entry.get("facet")))] = entry
    out: set[tuple[str, str]] = set()
    for key, entry in latest.items():
        fact = fact_at(*key)
        # MODEL-603: a listing whose fact was re-filed after it through an admitted record, with
        # the end recorded in the verification log, has ended: it neither stands nor fails.
        common = dict(log=log, verdicts=verdicts, sources=sources or {}, history=history or {},
                      clearings=clearings, refusals=refusals, legacy=legacy,
                      source_kinds=source_kinds)
        if ended(entry, fact, cutoff=cutoff, **common):
            continue
        # A listing that ends only after this build's cutoff (its admitted re-file, its end row, or
        # both come later) stands as of the cutoff: the fact is withheld as held there, and the
        # build does not fail on a value it cannot know yet. Any other listing is decided below.
        if cutoff is not None and ended(entry, fact, cutoff=_known_now(), **common):
            out.add(key)
            continue
        problem = entry_problem(entry, fact=fact, log=log, verdicts=verdicts, refusals=refusals,
                                legacy=legacy, at=at)
        if problem is not None:
            problems.append(problem)
            continue
        if not _released(entry, fact, key, log=log, verdicts=verdicts, clearings=clearings,
                         sources=sources or {}, history=history or {}, cutoff=cutoff):
            out.add(key)
    return out, problems


END_AGENT = "modelspec-held-list"


def _known_now() -> date:
    """The last day any build may know a row on now: today, in UTC (no clock skew: a build's
    own cutoff, ``owner_ruling.ruling_cutoff``, never reaches past it). ``standing`` asks whether
    a listing ends at all against it, so a future-dated end or release row never turns a listing
    that does not resolve into one that stands (MODEL-605)."""
    from decision.owner_ruling import ruling_cutoff

    return ruling_cutoff(None)
#: An end row's collector method names the listing it ends: this prefix and the listing's id.
END_PREFIX = "held-listing:"


def is_end_row(row: Any) -> bool:
    """Whether a logged row is a held-listing end record (by its method or its verifier's)."""
    from decision.model import HELD_LISTING_END_METHOD

    if not isinstance(row, Mapping):
        return False
    verifier = row.get("verifier")
    return HELD_LISTING_END_METHOD in {
        row.get("method"), verifier.get("method") if isinstance(verifier, Mapping) else None}


def refiled_at(fact: Mapping[str, Any], subject: str, *, log: Any,
               verdicts: Mapping[tuple[str, str, str], Any], sources: Mapping[str, str],
               cutoff: Any, clearings: Sequence[Mapping[str, Any]] = (),
               history: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
               refusals: Sequence[str] = (),
               source_kinds: Mapping[str, str] | None = None,
               ) -> datetime | None:
    """When the fact, as filed now, was filed through an admitted record (MODEL-603): the time of
    the logged two-reader agreement its ``cited_change`` block rests on, by the test the build
    applies to that kind of record, or ``None``. The admitted records:

    - a stale-hold release (``stale_hold_release.release_problem``, with the release inputs the
      caller attached to ``verdicts``);
    - a retained-page correction (``retained_correction.correction_problem``);
    - a retained-page confirmation, a confirmed absence included
      (``retained_correction.confirmation_problem``);
    - a cite-only reconfirmation (``reconfirmation.reconfirmation_problem``);
    - a proof (MODEL-646, ``proof_record.proof_problem``): the time of its confirmation line when
      it has one, else of its agreement line;
    - a cite-only gate filing (rule ``cited_change.RULE``): the first logged complete harness
      agreement by two distinct known families on the filed value, on a cite-only page, whose
      page, text, prompt, readers and copy are the block's (``quarantine_clearing._block_is``);
    - an owner's ruling (MODEL-607, ``ruled_at``): the fact stands on its ruling by the build's
      own test (``owner_ruling.admits`` and ``stands_at``, with the ``RulingInputs`` the caller
      attached to ``verdicts`` as ``ruling_inputs``), and the time is its claim's filing.
    """
    from decision import cited_change
    from decision.owner_ruling import has_ruling
    from decision.proof_record import claims_proof, proof_problem
    from decision.quarantine_clearing import _at as at_of
    from decision.reconfirmation import is_reconfirmation, reconfirmation_problem
    from decision.retained_correction import (
        _agreement_index,
        _confirmation_index,
        confirmation_problem,
        correction_problem,
        is_confirmation,
        is_correction,
    )
    from decision.retention import cite_only_status
    from decision.stale_hold_release import (
        ReleaseInputs,
        _first_index,
        release_block,
        release_problem,
    )

    if has_ruling(fact):
        return ruled_at(fact, subject, getattr(verdicts, "ruling_inputs", None), sources=sources,
                        cutoff=cutoff)
    block = cited_change.cited_change_block(fact)
    if block is None:
        return None
    facet = str(fact.get("facet"))
    ids = tuple(i for i in (fact.get("id"), f"{subject}#{facet}") if isinstance(i, str))
    common = dict(log=log, verdicts=verdicts, sources=sources, cutoff=cutoff, ids=ids)
    index: int | None = None
    try:
        hold = release_block(fact)
        if claims_proof(fact):
            if proof_problem(fact, subject, **common, refusals=refusals,
                             source_kinds=source_kinds) is not None:
                return None
            silences = block.get("silences")
            if isinstance(silences, list) and silences:
                dated = [
                    (ts, i)
                    for item in silences if isinstance(item, Mapping)
                    for i in (_first_index(log, item.get("agreement")),)
                    if i is not None
                    for ts in (at_of(log.entries[i].get("at")),)
                    if ts is not None
                ]
                index = max(dated, default=(None, None))[1]
            else:
                index = _first_index(log, block.get("confirm") or block.get("agreement"))
        elif hold is not None:
            inputs = getattr(verdicts, "release_inputs", None)
            if not isinstance(inputs, ReleaseInputs):
                return None
            from decision.quarantine_clearing import verdict_sha256

            target = hold.get("target") or {}
            key = (str(target.get("kind")), str(target.get("id")), str(target.get("value_hash")))
            if key[1] not in ids:
                return None
            rows = [entry[2] for k, entry in verdicts.items() if k == key] + [
                row for k, row in (getattr(verdicts, "abstained", None) or {}).items()
                if k == key]
            row = next((r for r in rows if verdict_sha256(r) == hold.get("verdict_sha256")),
                       None)
            if row is None or release_problem(
                    fact, subject, key, row, log=log, sources=inputs.sources,
                    releases=tuple(getattr(verdicts, "releases", ()) or ()),
                    cutoff=cutoff) is not None:
                return None
            index = _first_index(log, hold.get("agreement"))
        elif is_correction(fact):
            if correction_problem(fact, subject, history=history, **common) is not None:
                return None
            index = _agreement_index(fact, log)
        elif is_confirmation(fact):
            if confirmation_problem(fact, subject, clearings=clearings, history=history,
                                    **common) is not None:
                return None
            if _confirmation_index(fact, subject, log=log, sources=sources,
                                   history=history) is None:
                return None
            index = _made_on_read_date(fact, block, subject, facet, log, sources,
                                       kind="confirmation")
        elif is_reconfirmation(fact):
            if reconfirmation_problem(fact, subject, **common) is not None:
                return None
            index = _first_index(log, block.get("agreement"))
        elif block.get("rule") == cited_change.RULE and "clearing_epoch" not in block \
                and _gate_shaped(block, facet):
            index = _made_on_read_date(fact, block, subject, facet, log, sources, kind=None)
            if index is not None and cite_only_status(log.entries[index].get("url")) is not True:
                return None
    except (KeyError, TypeError, AttributeError, ValueError):
        return None
    if index is None:
        return None
    at = at_of(log.entries[index].get("at"))
    if at is None or (cutoff is not None and at.astimezone(UTC).date() > cutoff):
        return None
    return at


def ruled_at(fact: Mapping[str, Any], subject: str, inputs: Any, *,
             sources: Mapping[str, str], cutoff: Any) -> datetime | None:
    """When a ruled fact was filed on its ruling (MODEL-607): the time of the latest ``collected``
    event of its ruling's claim, when the fact stands on that ruling by the build's own test
    (``owner_ruling.admits``, and ``stands_at`` the cutoff), else ``None``. ``inputs`` is the
    ``owner_ruling.RulingInputs`` the caller read; without them nothing is admitted."""
    from decision.owner_ruling import (
        RulingInputs,
        _event_time,
        _exact,
        admits,
        ruling_cutoff,
        stands_at,
    )

    if not isinstance(inputs, RulingInputs):
        return None
    day = cutoff if cutoff is not None else ruling_cutoff(None)
    try:
        if not stands_at(fact, subject, day, inputs) or not admits(
                fact, subject, rulings=inputs.rulings, attempts=inputs.attempts, sources=sources,
                verdicts=inputs.verdicts, claims=inputs.claims, reopened=inputs.reopened,
                history=inputs.history, legacy=inputs.legacy):
            return None
        fid = f"{subject}#{fact.get('facet')}"
        claim = inputs.claims.get(fid)
        times = [_event_time(e) for e in inputs.history.get(fid, ())
                 if e.get("event") == "collected" and _exact(e.get("claim")) == _exact(claim)]
    except (KeyError, TypeError, AttributeError, ValueError):
        return None
    return max(times) if times else None


#: The fields of a block the rule-15 gate writes (``cited_change._record``).
_GATE_BLOCK = frozenset({"rule", "decided_by", "read_date", "sha256", "text_sha256", "url",
                         "previous_value", "previous_sources", "resolved_urls", "readers"})
_GATE_READER = frozenset({"reader_id", "family", "version", "value", "prompt_sha256",
                          "manifest", "finding"})


def _gate_shaped(block: Mapping[str, Any], facet: str) -> bool:
    """Whether a cite-only gate block has the whole shape the gate writes: its fields, its rule's
    decider, and each reader's prompt hash and input manifest."""
    from decision import cited_change
    from decision.cited_reader import INPUT_FIELDS, TEMPLATE, sha256

    readers = block.get("readers")
    if set(block) != _GATE_BLOCK or block.get("decided_by") != cited_change.DECIDED_BY \
            or not isinstance(readers, list) or len(readers) != 2:
        return False
    manifests = []
    for r in readers:
        # Exactly the reader fields the gate writes: ``finding`` ("not_stated") on an absence,
        # and only there.
        absent = isinstance(r, Mapping) and "value" in r and r.get("value") is None
        want = _GATE_READER if absent else _GATE_READER - {"finding"}
        if not isinstance(r, Mapping) or set(r) != want \
                or (absent and r.get("finding") != "not_stated") \
                or not _HEX64.fullmatch(str(r.get("prompt_sha256") or "")):
            return False
        manifests.append(r.get("manifest"))
    manifest = manifests[0]
    # The manifest the gate builds (``cited_reader.input_manifest``): the template, the fields,
    # and, of the inputs it can be checked against here, the URL's and the facet's hashes. Both
    # readers got the one prompt, so both carry the same manifest.
    return isinstance(manifest, Mapping) and manifests[1] == manifest \
        and manifest.get("template") == TEMPLATE \
        and manifest.get("fields") == list(INPUT_FIELDS) \
        and isinstance(manifest.get("input_sha256"), Mapping) \
        and set(manifest["input_sha256"]) == set(INPUT_FIELDS) \
        and manifest["input_sha256"].get("url") == sha256(str(block.get("url"))) \
        and manifest["input_sha256"].get("facet") == sha256(facet)


#: How long after its call time a gate filing's agreement may be logged: the two readers'
#: answers, each bounded by the reader harness's own timeouts.
FILING_WINDOW = timedelta(hours=1)


def _made_on_read_date(fact: Mapping[str, Any], block: Mapping[str, Any], subject: str,
                       facet: str, log: Any, sources: Mapping[str, str], *,
                       kind: str | None) -> int | None:
    """The logged harness agreement that made ``block`` (``_block_is``) on the filed value: the
    first one logged within ``FILING_WINDOW`` after the record's own ``retrieved_at`` (the gate's
    call time, which the gate writes before it asks the readers) and on the block's ``read_date``
    (UTC). An identical read logged earlier, or later by another call that filed nothing, is not
    the read the record rests on. ``kind``, when given, is the tag the gate wrote into the line."""
    from decision.quarantine_clearing import _at as at_of
    from decision.quarantine_clearing import _block_is, agreement_problem, line_kind

    refs = [r for r in fact.get("sources") or () if isinstance(r, Mapping)]
    called = at_of(refs[0].get("retrieved_at")) if len(refs) == 1 else None
    if called is None:
        return None
    found = None
    for n, attempt in enumerate(log.entries):
        if (attempt.get("subject"), attempt.get("facet")) != (subject, facet):
            continue
        at = at_of(attempt.get("at"))
        if at is None or at.astimezone(UTC).date().isoformat() != block.get("read_date") \
                or not called <= at <= called + FILING_WINDOW:
            continue
        if kind is not None and line_kind(attempt, facet) != kind:
            continue
        if agreement_problem(attempt, fact.get("value"), facet) is None \
                and _block_is(fact, block, attempt, sources=sources):
            found = n
            break
    return found


def listing_sha256(entry: Mapping[str, Any]) -> str:
    """A listing's id: the sha256 of its canonical JSON. An end row names the listing it ends."""
    import hashlib

    return "sha256:" + hashlib.sha256(json.dumps(
        entry, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _listing_shape(entry: Mapping[str, Any]) -> bool:
    """Whether a listing is well formed: the checks ``entry_problem`` makes that a re-file does
    not move. Its value hash names the value the fact had when it was listed; the re-file may
    change that value, and no field a record states about itself says what it replaced, so the
    value is not compared: the latest listing of the fact ends on a later admitted re-file."""
    return set(entry) == set(FIELDS) and entry.get("rule") == RULE \
        and entry.get("reason") in REASONS and entry.get("verdicts") == [] \
        and bool(_REF.fullmatch(str(entry.get("line") or ""))) \
        and bool(_REF.fullmatch(str(entry.get("value_hash") or "")))


def ended(entry: Mapping[str, Any], fact: Mapping[str, Any] | None, *, log: Any,
          verdicts: Mapping[tuple[str, str, str], Any], sources: Mapping[str, str],
          history: Mapping[str, Sequence[Mapping[str, Any]]], cutoff: Any,
          clearings: Sequence[Mapping[str, Any]] = (), refusals: Sequence[str] = (),
          legacy: Sequence[str] = (),
          source_kinds: Mapping[str, str] | None = None) -> bool:
    """Whether a listing has ended (MODEL-603): its fact, at the listing's location, was
    re-filed through an admitted record (``refiled_at``) whose agreement is later than the
    listing, and the verification log records the end (``end_row``): a row on the listing's
    fact id and the fact's current value, dated on or after that agreement's UTC day and on or
    before the cutoff. Without both, the listing resolves or fails as before."""
    from decision.model import (
        HELD_LISTING_END_METHOD,
        fact_verification_value,
        matching_value_hashes,
    )
    from decision.retained_correction import _unordered

    if fact is None or not _listing_shape(entry) \
            or evidence_problem(entry, log=log, refusals=refusals, legacy=legacy,
                                dates=fact) is not None:
        return False
    subject, facet, fact_id = entry.get("subject"), entry.get("facet"), entry.get("fact_id")
    if not isinstance(subject, str) or fact_id != f"{subject}#{facet}" \
            or fact.get("id") not in (None, fact_id) or str(fact.get("facet")) != facet:
        return False
    listed_at = _at(entry.get("recorded_at"))
    if listed_at is None:
        return False
    at = refiled_at(fact, subject, log=log, verdicts=verdicts, sources=sources, cutoff=cutoff,
                    clearings=clearings, history=history, refusals=refusals,
                    source_kinds=source_kinds)
    if at is None or at <= listed_at:
        return False
    from datetime import date

    value = fact_verification_value(fact)
    for row in getattr(verdicts, "ends", ()) or ():
        if not _end_shaped(row):
            continue
        target, verifier = row.get("target"), row.get("verifier")
        if not isinstance(target, Mapping) or not isinstance(verifier, Mapping):
            continue
        try:
            day = date.fromisoformat(str(row.get("date")))
        except ValueError:
            continue
        collector = row.get("collector")
        if target.get("kind") == "fact" and target.get("id") == fact_id \
                and verifier.get("agent") == END_AGENT \
                and isinstance(collector, Mapping) \
                and collector.get("method") == f"{END_PREFIX}{listing_sha256(entry)}" \
                and row.get("method") == HELD_LISTING_END_METHOD \
                and row.get("outcome") == "verified" \
                and day >= at.astimezone(UTC).date() and day >= listed_at.astimezone(UTC).date() \
                and (cutoff is None or day <= cutoff) \
                and matching_value_hashes(value, [str(target.get("value_hash") or "")],
                                          unordered=_unordered(facet)):
            return True
    return False


def _end_shaped(row: Any) -> bool:
    """Whether a logged end row has the whole shape ``end_row`` writes: a valid ``Verification``
    by deterministic actors, the gate as collector and ``END_AGENT`` as verifier."""
    from decision.model import DETERMINISTIC, HELD_LISTING_END_METHOD, Verification

    try:
        record = Verification.model_validate(dict(row))
    except (ValueError, TypeError):
        return False
    return record.collector.agent == "cited-change-gate" \
        and record.collector.model_family == DETERMINISTIC \
        and record.verifier.agent == END_AGENT and record.verifier.model_family == DETERMINISTIC \
        and record.verifier.method == HELD_LISTING_END_METHOD \
        and record.method == HELD_LISTING_END_METHOD and record.outcome == "verified" \
        and record.diff is None


def end_row(*, entry: Mapping[str, Any], fact: Mapping[str, Any], on: Any) -> Any:
    """The verification-log row that records a listing's end: never a verdict. Append it with
    ``decision.verify.VerificationLog.append`` (the month's segment, ``decision.log_segments``)."""
    from decision.model import (
        DETERMINISTIC,
        HELD_LISTING_END_METHOD,
        Verification,
        VerificationActor,
        VerificationTarget,
        fact_verification_value,
        value_hash,
    )

    return Verification(
        target=VerificationTarget(kind="fact", id=str(entry["fact_id"]),
                                  value_hash=value_hash(fact_verification_value(fact))),
        collector=VerificationActor(agent="cited-change-gate", model_family=DETERMINISTIC,
                                    method=f"{END_PREFIX}{listing_sha256(entry)}"),
        verifier=VerificationActor(agent=END_AGENT, model_family=DETERMINISTIC,
                                   method=HELD_LISTING_END_METHOD),
        method=HELD_LISTING_END_METHOD, outcome="verified", date=on)


def end_after_refile(data_dir: str | Path, subject: str, facet: str, *, write: bool = False,
                     now: datetime | None = None) -> dict[str, Any]:
    """End the latest listing of a fact its writer has just re-filed (MODEL-603, MODEL-605).

    Checks, as the build does, that the fact as filed now rests on an admitted record whose
    agreement is later than the fact's latest listing (``refiled_at``), with the listing's own
    evidence intact. With ``write`` it appends the end row (``end_row``) to the verification
    log's segment of the month and checks that the listing then ends. The gate and release
    writers call this after every re-file, so a re-file of a once-listed fact (whose earlier end
    row is bound to its earlier value) never brings the listing back. Returns ``{"outcome":
    "no_listing" | "ended" | "would_end" | "refused", "problem", "written"}``: fixed phrases,
    never a value or page text. A dated price's listing ends only when the re-file kept its listed
    dates (``DATED_PRICE``)."""
    import os

    from decision.cited_change import VERIFICATION_LOG, lookup
    from decision.cited_reader import ATTEMPTS_FILE
    from decision.hold_evidence import REFUSALS_FILE, read_legacy, read_refusals
    from decision.owner_ruling import read_json_log, read_ruling_inputs, ruling_cutoff
    from decision.quarantine_clearing import AttemptLog
    from decision.retained_correction import clearing_inputs
    from decision.snapshot import _Compiler
    from decision.sources import load_sources
    from decision.stale_hold_release import attach, gate_inputs
    from decision.verify import VerificationLog

    root = Path(data_dir).resolve()
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {"outcome": "refused", "problem": None, "written": False}

    def done(outcome: str, problem: str | None = None) -> dict[str, Any]:
        out["outcome"], out["problem"] = outcome, problem
        return out

    listings = [e for e in read(root / HELD_FILE)
                if (e.get("subject"), e.get("facet")) == (subject, facet)]
    if not listings:
        return done("no_listing")
    entry = listings[-1]
    os.environ.setdefault("MODELSPEC_DATA_DIR", str(root))
    fact = dict(lookup(subject, facet, root).fact)
    cutoff = ruling_cutoff(None)

    def ranked() -> Any:
        log = attach(_Compiler._verification_log(read_json_log(root / VERIFICATION_LOG),
                                                 retire=True), gate_inputs(root, cutoff))
        # MODEL-607: a ruled fact's listing ends on its ruling, by the build's own test.
        log.ruling_inputs = read_ruling_inputs(root, private=True)
        return log

    log = AttemptLog.read(root / ATTEMPTS_FILE)
    loaded_sources = load_sources(root / "registry/sources.yaml")
    sources = {sid: str(s.url) for sid, s in loaded_sources.items()}
    source_kinds = {sid: str(s.kind) for sid, s in loaded_sources.items()}
    clearings, history = clearing_inputs(root)
    refusals = read_refusals(root / REFUSALS_FILE)
    legacy = read_legacy(root)
    problem = evidence_problem(entry, log=log, refusals=refusals, legacy=legacy, dates=fact)
    if problem is not None:
        return done("refused", f"the listing's own evidence: {problem}")
    common = dict(log=log, verdicts=ranked(), sources=sources, cutoff=cutoff,
                  clearings=clearings, history=history, refusals=refusals, legacy=legacy,
                  source_kinds=source_kinds)
    if ended(entry, fact, **common):
        return done("ended")
    at = refiled_at(fact, subject, **{k: v for k, v in common.items()
                                      if k != "legacy"})
    if at is None:
        return done("refused", "the fact as filed rests on no admitted record")
    listed_at = _at(entry.get("recorded_at"))
    if listed_at is None or at <= listed_at:
        return done("refused", "the admitted record is not later than the listing")
    if not write:
        return done("would_end")
    row = end_row(entry=entry, fact=fact,
                  on=max(now.astimezone(UTC).date(), at.astimezone(UTC).date()))
    VerificationLog(root / "verification", private=True).append(row)
    out["written"] = True
    if not ended(entry, fact, **{**common, "verdicts": ranked()}):
        return done("refused", "the end row was written but the listing does not end")
    return done("ended")


def end_listing_after_write(data_dir: str | Path, subject: str, facet: str) -> dict[str, Any]:
    """``end_after_refile`` with ``write``, for a writer that has just re-filed the fact: never
    raises. A failure to read the inputs is reported and writes nothing; the listing then
    resolves or fails as before (fail closed)."""
    try:
        return end_after_refile(data_dir, subject, facet, write=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return {"outcome": "refused", "written": False,
                "problem": f"the listing could not be checked: {type(error).__name__}"}


def _released(entry: Mapping[str, Any], fact: Mapping[str, Any], key: tuple[str, str], *,
              log: Any, verdicts: Mapping[tuple[str, str, str], Any],
              clearings: Sequence[Mapping[str, Any]], sources: Mapping[str, str],
              history: Mapping[str, Sequence[Mapping[str, Any]]], cutoff: Any) -> bool:
    """Whether a clearing cleared after the listing releases the fact, by the gate's and the
    build's own test (``quarantine_clearing.fact_released``) for every verdict that holds it."""
    from decision.cited_change import held_rows
    from decision.quarantine_clearing import _canonical, fact_released, verdict_sha256

    if cutoff is None:
        return False
    listed_at = _at(entry["recorded_at"])
    subject, facet = key
    want = _canonical(fact.get("value"), facet)
    later = [c for c in clearings if (c.get("subject"), c.get("facet")) == key
             and _canonical(c.get("value"), facet) == want
             and (_at(c.get("cleared_at")) or listed_at) > listed_at]
    if not later:
        return False
    try:
        rows = [row for _key, row in held_rows(verdicts, (f"{subject}#{facet}",), fact)]
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    named = {c.get("verdict_sha256") for c in later}
    if not rows or not all(verdict_sha256(r) in named for r in rows):
        return False
    try:
        return all(fact_released(fact, subject, verdict=r, clearings=later, log=log,
                                 sources=sources, history=history, cutoff=cutoff, held=rows)
                   for r in rows)
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def summary(problems: Sequence[str]) -> str:
    """Counts by fixed phrase, for an error that names no fact."""
    from collections import Counter

    return "; ".join(f"{n} x {p}" for p, n in sorted(Counter(problems).items()))


def line(*, subject: str, facet: str, value_hash: str, reason: str, attempt_line: str | None,
         verdicts: Sequence[str] = (), at: datetime) -> dict[str, Any]:
    """A listing as a writer files it (the writer appends ``json.dumps(..., sort_keys=True)``)."""
    from decision.quarantine_clearing import line_hash

    return {"rule": RULE, "subject": subject, "facet": facet, "fact_id": f"{subject}#{facet}",
            "value_hash": value_hash, "reason": reason,
            "line": line_hash(attempt_line) if attempt_line is not None else None,
            "verdicts": list(verdicts), "recorded_at": at.astimezone(UTC).isoformat()}


def dumps(entry: Mapping[str, Any]) -> str:
    return json.dumps(dict(entry), sort_keys=True, ensure_ascii=False)
