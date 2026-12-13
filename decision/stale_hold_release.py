"""A new two-family agreement releases a stale mismatch hold (MODEL-603, from MODEL-598).

Rule 15 (``decision.cited_change``) holds a fact while the verification log keeps an unresolved
verdict on any value of it (``cited_change.held_rows``). A quarantine clearing (MODEL-552) lifts
one only through a read in that verdict's clearing epoch, with no disagreement in the fact's own
epoch either. The decision (orchestrator, 2026-12-03, J11, MODEL-598): a stale ``mismatch`` hold
is released, and the agreed value filed, on a logged agreement when all of these hold:

1. Two readers of two distinct known families agreed on the value, through the harness, with
   the page, text and prompt hashes logged (``quarantine_clearing.agreement_problem``). The
   agreement is named by the hash of its exact line in the attempt log, at its first
   occurrence; a byte-identical copy is the same line, never a second reading.
2. The agreement is on a later UTC day than the verdict it releases (both readers answered in
   it, so both are later than the hold).
3. It read a permitted, lab-owned source: the source the fact now cites is registered with a
   kind the facet permits and a first-party kind, its publisher is the subject's lab (the
   subject id's first part), and its host has a class (cite-only, or a classed host that
   retains copies). The fact cites that copy, and its ``cited_change`` block is the one that
   agreement made (``quarantine_clearing._block_is``).
4. No disagreement is logged for the subject and facet since the verdict's day, in any epoch:
   no split (but one a later re-read by a changed reader pair set aside, MODEL-603's case 3),
   no agreement on another value, and no answer inside an incomplete attempt that is another
   value. An agreed absence is no reading (MODEL-603's case 2) and does not disagree.
5. Only a ``mismatch``: an ``unreachable`` verdict is not released (the agreement does not show
   the source it could not reach is reachable). Not a licence fact, and not a fact that carries
   an owner's ruling. The fact files a known value.
6. The release is recorded in the verification log: a row by ``AGENT`` with method ``METHOD`` on
   the fact's id and the released value's hash, dated on or after the agreement's day
   (``release_row``; appended to the month's segment, ``decision.log_segments``). That row is
   never a verdict (``decision.model.verification_row_counts``).

The record carries, in its ``cited_change`` block, a ``hold_release`` block (``BLOCK``): the
rule, who decided it, the subject, the released verdict's target and ``verdict_sha256``, and the
agreement's line hash. ``held_rows`` sets a held verdict aside only when ``release_problem`` finds
nothing wrong with it, given the attempt log and the source registry rows the caller attached to
the ranked log (``attach``). A caller that attaches nothing keeps every hold. The gate and the
build attach them; so one test decides for both. Nothing here writes but ``append_release``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from decision.fact_state import has_value
from decision.model import STALE_HOLD_RELEASE_METHOD

RULE = "two-family-stale-hold-release@1"
DECIDED_BY = "orchestrator 2026-12-03 (MODEL-598, MODEL-603, J11)"
METHOD = STALE_HOLD_RELEASE_METHOD
AGENT = "modelspec-stale-hold-release"
#: The key of the release block inside a fact's ``derivation.cited_change`` block.
BLOCK = "hold_release"
#: Exactly the fields of a release block.
FIELDS = ("rule", "decided_by", "subject", "target", "verdict_sha256", "verdict_date",
          "agreement")
#: How far ahead of this host's clock a gate's cutoff reaches (MODEL-605): a release row is dated
#: by its writer's UTC day, so a writer whose clock runs a little ahead is still known here.
CLOCK_SKEW = timedelta(minutes=10)


def gate_cutoff(now: datetime | None = None) -> date:
    """The last UTC day a gate may know a release row on (MODEL-605): now plus ``CLOCK_SKEW``.
    A row dated later (a future-dated row) releases nothing."""
    return ((now or datetime.now(UTC)) + CLOCK_SKEW).astimezone(UTC).date()


@dataclass(frozen=True)
class ReleaseInputs:
    """What ``release_problem`` reads besides the fact: the attempt log (read on first use) and
    the source registry rows (``url``, ``kind``, ``publisher``), and the last day the caller may
    know (``None``: no bound)."""

    log: Callable[[], Any]
    sources: Mapping[str, Mapping[str, Any]]
    cutoff: date | None = None


def attach(ranked: Any, inputs: ReleaseInputs | None) -> Any:
    """Give a ranked verification log (``decision.snapshot.RankedLog``) the inputs a release is
    checked against. Returns it."""
    try:
        ranked.release_inputs = inputs
    except AttributeError:
        pass  # a plain mapping carries none: every hold stands
    return ranked


def is_release_row(row: Any) -> bool:
    """Whether a logged row is a release record (by its method or its verifier's)."""
    if not isinstance(row, Mapping):
        return False
    verifier = row.get("verifier")
    return METHOD in {row.get("method"),
                      verifier.get("method") if isinstance(verifier, Mapping) else None}


def release_block(fact: Mapping[str, Any]) -> Mapping[str, Any] | None:
    from decision.cited_change import cited_change_block

    block = cited_change_block(fact) if isinstance(fact, Mapping) else None
    found = block.get(BLOCK) if isinstance(block, Mapping) else None
    return found if isinstance(found, Mapping) else None


def _target(key: Sequence[str]) -> dict[str, str]:
    return {"kind": str(key[0]), "id": str(key[1]), "value_hash": str(key[2])}


def _first_index(log: Any, digest: Any) -> int | None:
    from decision.quarantine_clearing import line_hash

    if not isinstance(digest, str):
        return None
    for n, raw in enumerate(log.lines):
        if line_hash(raw) == digest:
            return n
    return None


def _source_problem(fact: Mapping[str, Any], subject: str, attempt: Mapping[str, Any],
                    sources: Mapping[str, Mapping[str, Any]]) -> str | None:
    """Condition 3: the copy the fact cites, under a permitted, lab-owned, classed source whose
    registered URL is the one the agreement read."""
    from decision.cited_change import FIRST_PARTY_KINDS, _classed_retaining, _facet
    from decision.retention import cite_only_status

    facet = _facet(str(fact.get("facet")))
    if facet is None:
        return "the facet is not registered"
    refs = [r for r in fact.get("sources") or () if isinstance(r, Mapping)]
    if len(refs) != 1:
        return "a released fact cites exactly the one source its agreement read"
    ref = refs[0]
    row = sources.get(str(ref.get("source_id")))
    if not isinstance(row, Mapping) or row.get("url") != attempt.get("url") \
            or ref.get("snapshot_ref") != f"sha256:{attempt.get('page_sha256')}":
        return "the fact does not cite the copy the agreement read, under its registered source"
    kind = row.get("kind")
    if kind not in facet.permitted_source_kinds or kind not in FIRST_PARTY_KINDS:
        return f"{kind} is not a first-party kind the facet permits"
    if not row.get("publisher") or row.get("publisher") != subject.split("/", 1)[0]:
        return "the source is not the subject's lab's own"
    status = cite_only_status(row.get("url"))
    if status is None:
        return "the source URL does not parse"
    if status is False and not _classed_retaining(row.get("url")):
        return "the source's host has no class in the terms register"
    return None


def since_problem(log: Any, subject: str, facet: str, day: date, value: Any,
                  ) -> str | None:
    """Condition 4: a disagreement logged for ``subject`` and ``facet`` on or after ``day``, in
    any epoch, or ``None``. An entry whose time cannot be read counts as after.

    Of the template @2 lines (``decision.proof.is_v2``), taken epoch by epoch, two proved values
    that differ, in one line or across lines and pages (``decision.proof.conflict``), are a
    conflict, and a value proved other than ``value`` (``decision.proof.proved_values``, exactly)
    is a disagreement; a line a stale line of its epoch names (``decision.proof.stale_lines``)
    proves nothing. A line's ``outcome`` label alone counts for nothing."""
    import json

    from decision.proof import conflict, is_v2, proved_values, stale_lines
    from decision.quarantine_clearing import _at, _canonical, line_hash, stale_splits

    want = _canonical(value, facet)
    entries, raws = [], []
    for raw, entry in zip(log.lines, log.entries, strict=True):
        if (entry.get("subject"), entry.get("facet")) != (subject, facet):
            continue
        at = _at(entry.get("at"))
        if at is None or at.astimezone(UTC).date() >= day:
            entries.append(entry)
            raws.append(raw)
    proofs: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for raw, entry in zip(raws, entries, strict=True):
        if is_v2(entry):
            proofs.setdefault(json.dumps(entry.get("epoch")), []).append((raw, entry))
    for pairs in proofs.values():
        in_epoch = [entry for _, entry in pairs]
        try:
            if conflict(in_epoch, facet, raws=[raw for raw, _ in pairs]):
                return "a conflict since the verdict"
        except ValueError:
            return "the attempt log since the verdict cannot be read"
        named = stale_lines(in_epoch)
        for raw, entry in pairs:
            if line_hash(raw) not in named and any(v != want
                                                   for v in proved_values(entry, facet,
                                                                          exact=True)):
                return "a proof since the verdict is of another value"
    entries = [entry for entry in entries if not is_v2(entry)]
    # A split is set aside only by a later re-read that agreed on the released value: an agreed
    # absence, which is no reading here, never erases a disagreement.
    stale = stale_splits(entries, lambda later: later.get("agreed") is True
                         and _canonical(later.get("agreed_value"), facet) == want)
    for n, entry in enumerate(entries):
        if entry.get("complete") is True:
            if n in stale:
                continue
            if entry.get("agreed") is not True:
                return "a complete attempt since the verdict did not agree"
            agreed = entry.get("agreed_value")
            if agreed is not None and _canonical(agreed, facet) != want:
                return "an agreement since the verdict is on another value"
            continue
        for reader in entry.get("readers") or ():
            if isinstance(reader, Mapping) and reader.get("value") is not None \
                    and _canonical(reader["value"], facet) != want:
                return "an answer in an incomplete attempt since the verdict is another value"
    return None


def _recorded(fact: Mapping[str, Any], fact_id: str, releases: Sequence[Mapping[str, Any]],
              agreed_on: date, cutoff: date | None) -> bool:
    """Condition 6: a release row on the fact's id and value, on or after the agreement's day."""
    from decision.model import fact_verification_value, matching_value_hashes
    from decision.retained_correction import _unordered

    value = fact_verification_value(fact)
    for row in releases:
        target = row.get("target") if isinstance(row, Mapping) else None
        verifier = row.get("verifier") if isinstance(row, Mapping) else None
        if not isinstance(target, Mapping) or not isinstance(verifier, Mapping):
            continue
        try:
            when = date.fromisoformat(str(row.get("date")))
        except ValueError:
            continue
        if target.get("kind") == "fact" and target.get("id") == fact_id \
                and verifier.get("agent") == AGENT and row.get("method") == METHOD \
                and row.get("outcome") == "verified" and when >= agreed_on \
                and (cutoff is None or when <= cutoff) \
                and matching_value_hashes(value, [str(target.get("value_hash") or "")],
                                          unordered=_unordered(fact.get("facet"))):
            return True
    return False


def release_problem(fact: Mapping[str, Any], subject: str, key: Sequence[str],
                    verdict: Mapping[str, Any], *, log: Any,
                    sources: Mapping[str, Mapping[str, Any]],
                    releases: Sequence[Mapping[str, Any]], cutoff: date | None = None,
                    recorded: bool = True) -> str | None:
    """Why the held verdict (``key`` = ``(kind, id, value hash)``, ``verdict`` its winning row) is
    not released for ``fact``, or ``None``. ``recorded=False`` skips condition 6 only, for the
    writer, before it appends the release row."""
    from decision.cited_change import cited_change_block
    from decision.owner_ruling import has_ruling
    from decision.quarantine_clearing import (
        _at,
        _block_is,
        agreement_problem,
        later_than,
        verdict_sha256,
    )

    hold = release_block(fact)
    if hold is None or hold.get("rule") != RULE or sorted(hold) != sorted(FIELDS):
        return "the fact carries no release block"
    facet = fact.get("facet")
    if not isinstance(facet, str) or facet.startswith("licence."):
        return "a licence fact is the owner's"
    if has_ruling(fact):
        return "a ruled fact is not released here"
    if len(key) != 3 or key[0] != "fact" or verdict.get("outcome") != "mismatch":
        return "only a mismatch on a fact is released"
    if hold.get("subject") != subject or str(key[1]).rsplit("#", 1)[-1] != facet:
        return "the release block is not this fact's"
    if hold.get("target") != _target(key) or hold.get("verdict_sha256") != verdict_sha256(verdict) \
            or hold.get("verdict_date") != str(verdict.get("date")):
        return "the release block names another verdict"
    value = fact.get("value")
    if not has_value(fact.get("state")) or value is None:
        return "a release files a known value"
    index = _first_index(log, hold.get("agreement"))
    if index is None:
        return "the agreement is not a line of the attempt log"
    attempt = log.entries[index]
    if (attempt.get("subject"), attempt.get("facet")) != (subject, facet):
        return "the agreement is not this fact's"
    problem = agreement_problem(attempt, value, facet)
    if problem is not None:
        return problem
    at = _at(attempt.get("at"))
    if at is None or not later_than(verdict, at):
        return "the agreement is not on a later day than the verdict"
    agreed_on = at.astimezone(UTC).date()
    if cutoff is not None and agreed_on > cutoff:
        return "the agreement is after this build's cutoff"
    block = cited_change_block(fact) or {}
    urls = {str(k): str(v.get("url")) for k, v in sources.items()
            if isinstance(v, Mapping) and v.get("url")}
    if not _block_is(fact, block, attempt, sources=urls):
        return "the record is not the block that agreement made"
    problem = _source_problem(fact, subject, attempt, sources)
    if problem is not None:
        return problem
    day = date.fromisoformat(str(verdict.get("date")))
    problem = since_problem(log, subject, facet, day, value)
    if problem is not None:
        return problem
    if recorded and not _recorded(fact, str(key[1]), releases, agreed_on, cutoff):
        return "the release is not recorded in the verification log"
    return None


def released(fact: Mapping[str, Any], key: Sequence[str], verdict: Mapping[str, Any],
             ranked: Any) -> bool:
    """Whether ``held_rows`` sets this held verdict aside: the ranked log carries release inputs
    (``attach``) and ``release_problem`` finds nothing. Any error keeps the hold."""
    inputs = getattr(ranked, "release_inputs", None)
    if not isinstance(inputs, ReleaseInputs) or release_block(fact) is None:
        return False
    subject = str(key[1]).rsplit("#", 1)[0] if len(key) == 3 else ""
    try:
        return release_problem(fact, subject, key, verdict, log=inputs.log(),
                               sources=inputs.sources,
                               releases=tuple(getattr(ranked, "releases", ()) or ()),
                               cutoff=inputs.cutoff) is None
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        return False


def unbacked(fact: Mapping[str, Any], ranked: Any,
             held: Sequence[tuple[Sequence[str], Mapping[str, Any]]],
             ids: Any = ()) -> list[tuple[tuple[str, str, str], dict[str, Any]]]:
    """The hold a fact's release block claims to release, when the test does not pass for it: the
    verdict it names, found among the ranked log's verdicts or its set-aside "name not found"
    rows (``RankedLog.abstained``), or the block's own target when none matches. Empty when the
    release stands, or when that verdict is already in ``held``."""
    from decision.quarantine_clearing import verdict_sha256

    hold = release_block(fact) or {}
    target = hold.get("target")
    try:
        key = (str(target["kind"]), str(target["id"]), str(target["value_hash"]))
    except (KeyError, TypeError):
        return [(("fact", "", ""), {"outcome": "mismatch", "target": target})]
    if key[1] not in set(ids):
        # A block that names another fact's verdict releases nothing here: it is this fact's
        # own unbacked claim, and holds it.
        return [(("fact", next(iter(sorted(ids)), ""), key[2]),
                 {"outcome": "mismatch", "target": dict(target)})]
    if any(tuple(k) == key for k, _ in held):
        return []
    want = hold.get("verdict_sha256")
    candidates = [entry[2] for k, entry in ranked.items() if k == key] \
        + [row for k, row in (getattr(ranked, "abstained", None) or {}).items() if k == key]
    row = next((dict(r) for r in candidates if verdict_sha256(r) == want), None)
    if row is not None and released(fact, key, row, ranked):
        return []
    return [(key, row or {"outcome": "mismatch", "target": dict(target)})]


def gate_inputs(root: str | Path, cutoff: date | None = None, *,
                now: datetime | None = None) -> ReleaseInputs | None:
    """The inputs the gate checks a release against, from the data directory: the attempt log
    and the source registry rows, bounded by ``cutoff`` (MODEL-605: ``gate_cutoff(now)`` when
    none is given, so a future-dated release row never releases a hold). ``None`` when either
    cannot be read: every hold then stands."""
    import yaml

    from decision.cited_reader import ATTEMPTS_FILE
    from decision.quarantine_clearing import AttemptLog

    root = Path(root)
    try:
        rows = yaml.safe_load((root / "registry" / "sources.yaml").read_text("utf-8"))["sources"]
        sources = {str(r["id"]): dict(r) for r in rows}
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        return None
    cache: list[Any] = []

    def log() -> Any:
        if not cache:
            cache.append(AttemptLog.read(root / ATTEMPTS_FILE))
        return cache[0]

    return ReleaseInputs(log, sources, cutoff if cutoff is not None else gate_cutoff(now))


# --- the writer ----------------------------------------------------------------------------------


def release_row(*, fact_id: str, fact: Mapping[str, Any], verdict: Mapping[str, Any],
                on: date) -> Any:
    """The verification-log row that records a release (condition 6): never a verdict."""
    from decision.model import (
        DETERMINISTIC,
        Verification,
        VerificationActor,
        VerificationTarget,
        fact_verification_value,
        value_hash,
    )

    collector = VerificationActor.model_validate(verdict["collector"])
    return Verification(
        target=VerificationTarget(kind="fact", id=fact_id,
                                  value_hash=value_hash(fact_verification_value(fact))),
        collector=collector,
        verifier=VerificationActor(agent=AGENT, model_family=DETERMINISTIC, method=METHOD),
        method=METHOD, outcome="verified", date=on)


def append_release(row: Any, data_dir: str | Path) -> None:
    """Append the release row to the verification log's segment of the month
    (``decision.verify.VerificationLog.append``, ``decision.log_segments``)."""
    from decision.verify import VerificationLog

    VerificationLog(Path(data_dir) / "verification", private=True).append(row)


def _latest_abstention(root: Path, ids: Sequence[str]
                       ) -> list[tuple[tuple[str, str, str], dict]]:
    """The latest key-value "name not found" ``mismatch`` row logged on any of ``ids`` (latest
    day, a later line on a tie; ``decision.model.name_not_found_row``), as ``[(key, row)]``;
    empty when there is none."""
    from decision.cited_change import VERIFICATION_LOG
    from decision.model import name_not_found_row
    from decision.owner_ruling import read_json_log

    best: tuple[tuple[str, int], tuple[tuple[str, str, str], dict]] | None = None
    for n, row in enumerate(read_json_log(root / VERIFICATION_LOG)):
        target = row.get("target") if isinstance(row, Mapping) else None
        if not isinstance(target, Mapping) or not name_not_found_row(row) \
                or target.get("kind") != "fact" or target.get("id") not in ids:
            continue
        rank = (str(row.get("date")), n)
        key = ("fact", str(target["id"]), str(target.get("value_hash") or ""))
        if best is None or rank >= best[0]:
            best = (rank, (key, dict(row)))
    return [best[1]] if best is not None else []


@dataclass(frozen=True)
class Release:
    """What ``prepare`` returns: the fact as filed, the release row, or why not."""

    fact: dict[str, Any] | None = None
    row: Any = None
    problem: str | None = None


def prepare(*, subject: str, facet: str, source_id: str, data_dir: str | Path,
            now: datetime | None = None) -> Release:
    """The fact (with its release block) and release row for the one held mismatch on the fact,
    on the latest logged template @1 agreement read from ``source_id``, or the problem. Reads
    only; asks no reader and fetches nothing. The caller writes the fact, its claim and the
    row."""
    import json
    import os

    from decision import cited_change
    from decision.cited_change import LookupFailed, lookup, quarantine_rows, stating_private
    from decision.proof import is_v2
    from decision.quarantine_clearing import agreement_problem, line_hash, verdict_sha256
    from decision.retained_correction import filed_fact

    now = now or datetime.now(UTC)
    root = Path(data_dir)
    os.environ.setdefault("MODELSPEC_DATA_DIR", str(root))
    try:
        with stating_private(True):
            found = lookup(subject, facet, root)
            ids = found.fact_ids or (f"{subject}#{facet}",)
            held = quarantine_rows(ids, found.fact, root)
        if not held:
            # The private rule may already set the stale verdict aside: a key-value reader's
            # "name not found" (MODEL-603 case 1). The release then names the latest such row
            # on the fact's ids, so the record says which mismatch it filed past and every
            # condition is still checked against that verdict's day. No other mismatch is
            # taken: a fact no verdict holds takes the normal gate paths.
            held = _latest_abstention(root, ids)
    except LookupFailed as error:
        return Release(problem=f"lookup failed: {error}")
    except (OSError, ValueError) as error:
        return Release(problem=f"the verification log cannot be read: {type(error).__name__}")
    mismatches = [h for h in held if h[1].get("outcome") == "mismatch"]
    if len(held) != 1 or len(mismatches) != 1:
        return Release(problem=f"{len(held)} held verdict(s); a release takes exactly one mismatch")
    key, verdict = held[0]
    inputs = gate_inputs(root, now=now)
    if inputs is None:
        return Release(problem="the source registry or attempt log cannot be read")
    row = inputs.sources.get(source_id)
    if not isinstance(row, Mapping) or not row.get("url"):
        return Release(problem="the source is not registered")
    log = inputs.log()
    found_at = None
    for n in range(len(log.entries) - 1, -1, -1):
        entry = log.entries[n]
        if (entry.get("subject"), entry.get("facet"), entry.get("url")) \
                == (subject, facet, row["url"]) and not is_v2(entry) \
                and entry.get("agreed") is True \
                and entry.get("agreed_value") is not None \
                and agreement_problem(entry, entry["agreed_value"], facet) is None:
            found_at = n
            break
    if found_at is None:
        return Release(problem="no logged two-family agreement on a value read this source")
    attempt, raw = log.entries[found_at], log.lines[found_at]
    value = attempt["agreed_value"]
    old = json.loads(json.dumps(found.fact, default=str))
    record = {
        "subject": subject, "facet": facet, "value": value, "state": "known",
        "source": {"source_id": source_id, "snapshot_ref": f"sha256:{attempt['page_sha256']}",
                   "retrieved_at": attempt["at"],
                   "cited_regions": [r["id"] for r in row.get("cited_regions") or []]
                   or ["page"]},
        "derivation": {"cited_change": {
            "rule": cited_change.RULE, "decided_by": cited_change.DECIDED_BY,
            "read_date": str(attempt["at"])[:10], "sha256": attempt["page_sha256"],
            "text_sha256": attempt["text_sha256"], "url": attempt["url"],
            "previous_value": old.get("value"),
            "previous_sources": [s.get("source_id") for s in old.get("sources") or []],
            "resolved_urls": [],
            "readers": [{**{k: r.get(k) for k in ("reader_id", "family", "version", "value")},
                         "prompt_sha256": attempt["prompt_sha256"]}
                        for r in attempt["readers"]],
            BLOCK: {"rule": RULE, "decided_by": DECIDED_BY, "subject": subject,
                    "target": _target(key), "verdict_sha256": verdict_sha256(verdict),
                    "verdict_date": str(verdict.get("date")), "agreement": line_hash(raw)},
        }},
    }
    fact = filed_fact(old, record)
    problem = release_problem(fact, subject, key, verdict, log=log, sources=inputs.sources,
                              releases=(), cutoff=now.astimezone(UTC).date(), recorded=False)
    if problem is not None:
        return Release(problem=problem)
    at = datetime.fromisoformat(str(attempt["at"]).replace("Z", "+00:00"))
    on = max(now.astimezone(UTC).date(), at.astimezone(UTC).date())
    release = release_row(fact_id=str(key[1]), fact=fact, verdict=verdict, on=on)
    return Release(fact=fact, row=release)
