"""MODEL-646: the gate entry for a proof (docs/design/proof-of-a-value.md, 9.5 to 9.10).

``prove`` reads one page for one fact under template @2 (``cited_reader.read_page_v2``), decides
by the read's outcome and returns the card record (``proof_record.proof_record``), or refuses
with one named reason (``cited_change.REFUSALS``). It writes no card.

The fact, its sources and its page are looked up and fetched here, by the @1 gate's own checks
(``cited_change._preamble``, ``_check_source``, ``_check_retaining``, ``_check_identities``,
``_fetch``, ``_engine_veto``). Every refusal that can be known before a reader is asked is
decided before one is asked, and a call that read nothing logs its refusal line as the @1 gate
does (``cited_change._log_refusal``).

Only a conflict blocks: two proved values that differ, in one read or across reads and pages, in
the fact's epoch and, for a fact with a proof block, the block's epoch (``proof.conflict``; the
scope ``proof_record.proof_problem`` reads). A line of a conflict whose quote is no longer on its
page, by the gate's fresh fetch, is named by a stale line (``proof.STALE_KIND``), and the fact is
read again. Found by one reads the page once more, and on a second found by one of the same value
asks the reader that missed (``cited_reader.confirm_quote``). A page is read at most
``MAX_PAGE_READS`` times for one fact in an epoch, and a fact on at most ``MAX_PAGES`` pages; a
line on which no reader answered is not a read (``counted_reads``).

No line this module writes holds a quote, a support line or page text.

In ``decision/`` and ``pipeline/``, only the rolling re-read (``cited_change.reread``) imports this
module, inside its functions: this module imports ``cited_change`` at module scope.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import JsonValue

from decision import cited_change as gate
from decision.cited_change import CitedChange, Lookup, Request, _refuse
from decision.cited_reader import (
    TEMPLATE_V2,
    ProofAnswer,
    Reader,
    ReaderError,
    _append_line,
    _attempts_path,
    _dumped,
    attempts,
    bound_support,
    confirm_quote,
    read_page_v2,
    sha256,
    template_for,
    text_sha256,
    two_readers_problem,
    upcoming_epoch_root,
)
from decision.fact_state import has_value, is_state
from decision.proof import STALE_KIND, value_key
from decision.retention import cite_only_status

#: The most reads of one page (URL) for one fact in an epoch.
MAX_PAGE_READS = 2
#: The most pages for one fact in an epoch.
MAX_PAGES = 5


def counted_reads(entries: Sequence[Mapping[str, Any]]) -> Mapping[str, int]:
    """The reads of each page among ``entries`` (an epoch's attempt lines), by URL: each line
    whose ``template`` is ``TEMPLATE_V2``, that is not a stale line, and whose ``readers`` holds
    at least one reader entry. ``read_page_v2`` writes a reader's entry only once it answered, so
    a line whose ``readers`` is empty (an incomplete line on which no reader answered) is not a
    read. A confirmation line names ``CONFIRM_TEMPLATE`` and is not one either."""
    out: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("template") != TEMPLATE_V2 \
                or entry.get("kind") == STALE_KIND:
            continue
        url, readers = entry.get("url"), entry.get("readers")
        if isinstance(url, str) and isinstance(readers, list) and readers:
            out[url] = out.get(url, 0) + 1
    return out


def _second(at: datetime) -> str:
    return at.astimezone(UTC).replace(microsecond=0).isoformat()


def _epoch_log(subject: str, facet: str, epoch: str, *more: str
               ) -> tuple[list[str], list[dict[str, Any]]] | CitedChange:
    """The exact attempt lines of the epoch (and of each of ``more``) and their entries, in log
    order, from one read of the log."""
    from decision.quarantine_clearing import AttemptLog

    try:
        log = AttemptLog.read(_attempts_path(None))
    except (OSError, ValueError, ReaderError) as error:
        return _refuse("registry_lookup_failed", f"attempt log: {type(error).__name__}")
    epochs = {epoch, *more}
    pairs = [(raw, entry) for raw, entry in zip(log.lines, log.entries, strict=True)
             if (entry.get("subject"), entry.get("facet")) == (subject, facet)
             and entry.get("epoch") in epochs]
    return [raw for raw, _ in pairs], [entry for _, entry in pairs]


def _scope(fact: Mapping[str, Any], epoch: str) -> tuple[str, ...]:
    """The epochs a conflict is counted in: the fact's ``epoch`` and, for a fact with a proof
    block, the block's ``epoch``, as ``proof_record.proof_problem`` counts them."""
    from decision.proof_record import is_proof

    block = gate.cited_change_block(fact) if is_proof(fact) else None
    other = block.get("epoch") if block is not None else None
    return (epoch, other) if isinstance(other, str) and other and other != epoch else (epoch,)


def _conflict(raws: Sequence[str], entries: Sequence[Mapping[str, Any]], facet: str
              ) -> tuple[str, ...] | None | CitedChange:
    from decision.proof import conflict

    try:
        return conflict(entries, facet, raws=raws)
    except ValueError as error:
        return _refuse("registry_lookup_failed", f"attempt log: {error}")


def _limits(counted: Mapping[str, int], url: str) -> CitedChange | None:
    if counted.get(url, 0) >= MAX_PAGE_READS:
        return _refuse("page_reads_exhausted",
                       f"this page is read {MAX_PAGE_READS} times for this fact in this epoch")
    if url not in counted and len(counted) >= MAX_PAGES:
        return _refuse("pages_exhausted",
                       f"{MAX_PAGES} pages are read for this fact in this epoch")
    return None


def _admitted_rules() -> frozenset[str]:
    """The rules of the cited-change blocks this gate reads: the @1 gate's own
    (``cited_change.RULE``, a reconfirmation's too), a retained-page confirmation
    (``cited_change.RETAINED_RULE``), a retained-page correction
    (``retained_correction.RULE``) and the two proof rules."""
    from decision.proof_record import PROOF_RETAINED_RULE, PROOF_RULE
    from decision.retained_correction import RULE as CORRECTION_RULE

    return frozenset({gate.RULE, gate.RETAINED_RULE, CORRECTION_RULE, PROOF_RULE,
                      PROOF_RETAINED_RULE})


def _admitted(found: Lookup) -> CitedChange | None:
    """The fact is one this gate reads: no owner's ruling, no clearing, no release block, and no
    ``derivation`` but a cited-change block whose rule is one of ``_admitted_rules``. Once a
    facet opens, the @1 gate refuses such a fact ``proof_required``, so this is its one entry."""
    from decision.owner_ruling import has_ruling
    from decision.quarantine_clearing import is_cleared
    from decision.stale_hold_release import release_block

    fact = found.fact
    derivation = fact.get("derivation")
    if has_ruling(fact):
        return _refuse("proof_not_admitted", "the fact carries an owner's ruling")
    if derivation is not None and not (isinstance(derivation, Mapping)
                                       and set(derivation) == {"cited_change"}
                                       and gate.cited_change_block(fact) is not None):
        return _refuse("proof_not_admitted", "the fact's derivation is not a cited-change block")
    block = gate.cited_change_block(fact)
    rule = block.get("rule") if block is not None else None
    if block is not None and not (isinstance(rule, str) and rule in _admitted_rules()):
        return _refuse("proof_not_admitted", "the fact's cited-change block is of a rule this "
                       "gate does not read")
    if is_cleared(fact) or release_block(fact) is not None:
        return _refuse("proof_not_admitted", "the fact carries a clearing or a release block")
    return None


def _on_page(span: Mapping[str, Any], lines: Sequence[str]) -> bool:
    """The quote span is on a line of the page: by its ``sha256`` where it holds one (a page whose
    host lets us keep copies), else by its line number and length. A span that cannot be read is
    taken as on the page."""
    length, at = span.get("length"), span.get("line")
    if type(length) is not int or length < 1:
        return True
    if "sha256" in span:
        return any(sha256(text[i:i + length]) == span["sha256"]
                   for text in lines for i in range(len(text) - length + 1))
    return type(at) is int and 1 <= at <= len(lines) and len(lines[at - 1]) >= length


def _gone(entry: Mapping[str, Any], fresh: bytes) -> bool:
    """Every proved quote span of ``entry`` is on no line of ``fresh``, a page whose visible
    text is not the text the line read."""
    from decision.page_lines import fold, page_lines

    if entry.get("text_sha256") == text_sha256(fresh):
        return False
    readers = entry.get("readers") if isinstance(entry.get("readers"), list) else []
    spans = [s for r in readers if isinstance(r, Mapping) and r.get("proof") == "proved"
             for s in r.get("spans") or () if isinstance(s, Mapping) and s.get("role") == "quote"]
    if not spans:
        return False
    lines = [fold(line.text) for line in page_lines(fresh).lines]
    return not any(_on_page(span, lines) for span in spans)


def _mark_stale(named: Sequence[str], raws: Sequence[str], entries: Sequence[Mapping[str, Any]],
                *, subject: str, facet: str, epoch: str, now: datetime) -> None:
    """Fetch each page the conflicting lines ``named`` read, by the gate's own fetch and never a
    transport its caller passed, and append one stale line per page for those of its lines whose
    quote is no longer on it. A page that cannot be fetched leaves its lines standing."""
    from decision.quarantine_clearing import line_hash

    by_hash = {line_hash(raw): entry for raw, entry in zip(raws, entries, strict=True)}
    for url in dict.fromkeys(str(by_hash[h].get("url")) for h in named):
        fetched = gate._fetch(url, gate._http_once, retaining=cite_only_status(url) is False)
        if isinstance(fetched, CitedChange):
            continue
        fresh = fetched[0]
        gone = [h for h in named if by_hash[h].get("url") == url and _gone(by_hash[h], fresh)]
        if not gone:
            continue
        line = {
            "template": TEMPLATE_V2, "kind": STALE_KIND, "harness": True, "subject": subject,
            "facet": facet, "epoch": epoch, "at": _second(now), "url": url,
            "text_sha256": text_sha256(fresh), "own_fetch": True, "stale": gone}
        _append_line(_dumped(line), _attempts_path(None))


def _lab_names(found: Lookup, own: Sequence[str]) -> tuple[str, ...]:
    """The display names and id parts of the other cards in the subject's lab directory, each
    card's front matter read by ``cited_change._front``, as the gate reads a card; none that is
    one of ``own``. Names are read only from a card: a file with front matter
    (``decision.repo_load.FRONT_MATTER``) that names a ``model_id``, as the site loader reads one."""
    from decision.repo_load import FRONT_MATTER

    mine = {name.casefold() for name in own}
    out: list[str] = []
    for path in sorted(found.path.parent.glob("*.md")):
        if path == found.path or not FRONT_MATTER.match(path.read_text(encoding="utf-8")):
            continue
        front = gate._front(path)
        model_id = front.get("model_id")
        if not (isinstance(model_id, str) and model_id):
            continue
        for name in (front.get("display_name"), model_id.rsplit("/", 1)[-1]):
            if isinstance(name, str) and name and name.casefold() not in mine:
                out.append(name)
    return tuple(dict.fromkeys(out))


def _context(found: Lookup, *, subject: str, facet: str, row: Mapping[str, Any],
             now: datetime, keeps: bool) -> Any:
    """The check's context for this fact (``proof.Context``), or a refusal when the cards cannot
    be read: ``names``, the card's display name and its id's last part; ``others``, the names of
    the lab's other cards (``_lab_names``); ``lab_source``, the source's publisher is the subject's
    lab; ``related``, the card's values, of a state that holds one, of the facts a relation names
    with this one; ``today`` from ``now``; ``keeps_copies``, ``keeps``."""
    from decision.proof import Context
    from decision.registry import default

    if found.kind != "model" or found.path is None:
        return _refuse("registry_lookup_failed", "the subject is not a model card")
    own = tuple(dict.fromkeys(name for name in (found.subject_name, subject.rsplit("/", 1)[-1])
                              if isinstance(name, str) and name))
    try:
        others = _lab_names(found, own)
        facts = gate._front(found.path).get("facts") or []
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        return _refuse("registry_lookup_failed", f"the lab's cards: {type(error).__name__}")
    related: dict[str, JsonValue] = {}
    for relation in default().relations():
        other = relation.right if relation.left == facet else \
            relation.left if relation.right == facet else None
        rows = [f for f in facts if isinstance(f, Mapping) and f.get("facet") == other]
        if other is not None and len(rows) == 1 and has_value(rows[0].get("state")) \
                and rows[0].get("value") is not None:
            related[other] = rows[0]["value"]
    lab = subject.split("/", 1)[0]
    return Context(facet=facet, names=own, others=others, lab_source=row.get("publisher") == lab,
                   related=related, today=now.astimezone(UTC).date(), keeps_copies=keeps)


def _context_problem(ctx: Any, *, facet: str, url: str, page_bytes: bytes) -> str | None:
    """Why ``read_page_v2`` would refuse the context, or ``None``: it is of another fact, the
    check refuses it, or ``keeps_copies`` is not set exactly for a host that lets us keep
    copies."""
    from decision.page_lines import page_lines
    from decision.proof import Answer, Context, check_answer

    if not isinstance(ctx, Context) or ctx.facet != facet:
        return "the check's context is not of the fact read"
    try:
        check_answer(Answer(None, (), None), page_lines(page_bytes), ctx)
    except ValueError as error:
        return f"the check refuses its context: {error}"
    if ctx.keeps_copies is not (gate._classed_retaining(url) is True):
        return "the check's context keeps copies of a page exactly when its host lets us"
    return None


def _filed(fact: Mapping[str, Any]) -> bool:
    """The fact's value and state are filed: a value in a state that holds one, or no value in
    the not-disclosed state."""
    state = fact.get("state")
    return (has_value(state) and fact.get("value") is not None) \
        or (is_state(state, "not_disclosed") and fact.get("value") is None)


def _read(**kw: Any) -> tuple[list[ProofAnswer], str] | None:
    """``read_page_v2``, marked as a read of this call; ``None`` after a ``ReaderError`` (the
    incomplete line is logged). A ``ValueError`` (no line logged, no reader asked) is raised."""
    call = gate._CALL.get()
    was = bool(call and call.get("read"))
    gate._mark("read")
    try:
        return read_page_v2(**kw)
    except ReaderError:
        return None
    except ValueError:
        if call is not None:
            call["read"] = was
        raise


@gate._states_private
def prove(*, subject: str, facet: str, source_id: str, readers: Sequence[Reader],
          request: Request | None = None, page: tuple[bytes, tuple[str, ...]] | None = None,
          now: datetime | None = None, accept_not_disclosed: bool = False,
          own_page: bool = False, upcoming_epoch: bool = False) -> CitedChange:
    """Read one page for one fact under template @2 and return the card record, or refuse with a
    named reason. It writes no card. Reads are not run in parallel: the caller runs one at a time,
    and this takes no lock.

    In order: the @1 gate's preamble, then a facet with no open proof block is
    ``template_not_open``; a fact with an owner's ruling, a clearing, a release block, any other
    ``derivation`` than a cited-change block, or a block of a rule other than those
    ``_admitted_rules`` names is ``proof_not_admitted``, and one a held verdict holds is
    ``quarantined``; the fact's epoch (``cited_change.fact_epoch``) must read under template @2
    (``template_not_open``); the source, its kind of page and the two readers are checked as the
    @1 gate checks them; this page read ``MAX_PAGE_READS`` times is ``page_reads_exhausted``, and
    a new page past ``MAX_PAGES`` is ``pages_exhausted``; a conflict in the epoch (and, for a
    fact with a proof block, the block's epoch: ``_scope``) has its pages
    fetched again by the gate's own fetch, a line whose quote is no longer on its page is named
    by a stale line, and a conflict that stands is ``conflict``; the page is fetched (or ``page``
    taken), and on a page whose host lets us keep copies an engine reader that reads the fact
    vetoes (``engine_reader_reads``); a fact whose proof block names this page and its visible
    text, with its value and state filed, is ``value_unchanged``; a context ``read_page_v2``
    would refuse is ``registry_lookup_failed``; a source whose cited regions cannot be read on the
    page has no region hash for the record (``proof_record_refused``). Each of those comes before
    a reader is asked.

    Then the readers read the page (one retry after a ``ReaderError``; ``reader_failed`` after
    two) and the outcome decides, with a conflict anywhere in that scope, this read included,
    first (``conflict``): ``filed`` gives the record, and a known filed value that differs is a
    change, its previous value recorded; ``silence`` gives a ``not_disclosed`` record only with
    ``accept_not_disclosed``, on a fact filed ``not_disclosed`` with no value whose page can show
    it (``cited_change._check_silence``), else ``silent``; ``found_by_one`` reads the page once
    more while it has a read left, and a second found by one of the same value asks the reader
    that missed whether the proved words state the fact: a yes gives the record with the
    confirmation, a no or no answer is ``found_by_one``; ``not_found`` is ``not_found``. A
    record ``proof_record`` refuses is ``proof_record_refused``.

    ``request`` is the HTTP transport of the page read only (tests inject it), never of a
    conflict's pages; ``own_page`` says ``page`` is the gate module's own fetch."""
    call: dict[str, Any] = {"fetched": False, "read": False, "epoch": None}
    token = gate._CALL.set(call)
    try:
        out = _prove(subject=subject, facet=facet, source_id=source_id, readers=readers,
                     request=request, page=page, now=now or datetime.now(UTC),
                     accept_not_disclosed=accept_not_disclosed, own_page=own_page,
                     upcoming_epoch=upcoming_epoch)
    finally:
        gate._CALL.reset(token)
    if out.outcome == "refused" and (not call["read"] or out.reason in gate.SILENCE_PAGE_REFUSALS):
        gate._log_refusal(out.reason or "", subject=subject, facet=facet, source_id=source_id,
                          fetched=call["fetched"], now=call.get("refusal_at") or now,
                          epoch=call["epoch"])
    return out


def _prove(*, subject: str, facet: str, source_id: str, readers: Sequence[Reader],
           request: Request | None, page: tuple[bytes, tuple[str, ...]] | None, now: datetime,
           accept_not_disclosed: bool, own_page: bool, upcoming_epoch: bool) -> CitedChange:
    from decision.registry import default

    got = gate._preamble(subject=subject, facet=facet)
    if isinstance(got, CitedChange):
        return got
    facet_def, found = got
    if facet_def.proof is None or not default().proof_open(facet):
        return _refuse("template_not_open", f"{facet} has no open proof block")
    refusal = _admitted(found)
    if refusal is not None:
        return refusal
    if upcoming_epoch:
        upcoming = upcoming_epoch_root(facet, now)
        if upcoming is None or gate.cited_change_block(found.fact) is not None:
            return _refuse("template_not_open",
                           f"no upcoming proof epoch is scheduled for {facet}")
        epoch = upcoming
    else:
        epoch = gate.fact_epoch(found.fact, at=now)
    call = gate._CALL.get()
    if call is not None:
        call["epoch"] = epoch
    try:
        held = gate.quarantine_rows(found.fact_ids or (f"{subject}#{facet}",), found.fact)
    except gate.LookupFailed as error:
        return _refuse("registry_lookup_failed", str(error))
    if held:
        released = gate._unreleased(held, found.fact, subject, now=now, sources=found.sources)
        if isinstance(released, CitedChange):
            return released
        held, chains = released
        if held:
            return _refuse("quarantined", f"{len(held)} value(s) of this fact hold an unresolved "
                           f"mismatch or unreachable verdict; {gate.QUARANTINED}")
        if chains:
            return _refuse("proof_not_admitted", "a clearing released a verdict on this fact")

    logged = attempts(subject, facet, epoch)
    # ``read_page_v2`` asks without a day, so both are asked.
    if template_for(facet, epoch, logged, at=now) != TEMPLATE_V2 \
            or template_for(facet, epoch, logged) != TEMPLATE_V2:
        return _refuse("template_not_open", f"epoch {epoch} of {facet} reads under template @1")

    row = found.sources.get(source_id)
    if row is None or not row.get("url"):
        return _refuse("registry_lookup_failed", "the cited source is not in the source registry")
    url = row["url"]
    retaining = cite_only_status(url) is False
    refusal = gate._check_source(row, facet_def, subject, now, retaining=retaining) \
        or (None if retaining else gate._check_retaining(found, facet_def, now))
    if refusal is not None:
        return refusal
    if isinstance(readers, (str, bytes)) or not isinstance(readers, Sequence):
        return _refuse("reader_count", "the readers are not a sequence")
    refusal = gate._check_identities(readers)
    if refusal is not None:
        return refusal
    if not all(isinstance(reader, Reader) for reader in readers):
        return _refuse("reader_count", "the readers are not readers")
    wrong = two_readers_problem(readers)
    if wrong is not None:
        return _refuse("reader_families_not_distinct", wrong)

    scope = _scope(found.fact, epoch)
    got = _epoch_log(subject, facet, *scope)
    if isinstance(got, CitedChange):
        return got
    refusal = _limits(counted_reads([e for e in got[1] if e.get("epoch") == epoch]), url)
    if refusal is not None:
        return refusal
    named = _conflict(*got, facet)
    if isinstance(named, CitedChange):
        return named
    if named:
        _mark_stale(named, *got, subject=subject, facet=facet, epoch=epoch, now=now)
        got = _epoch_log(subject, facet, *scope)
        if isinstance(got, CitedChange):
            return got
        named = _conflict(*got, facet)
        if isinstance(named, CitedChange):
            return named
        if named:
            return _refuse("conflict", f"{len(named)} lines of this fact's epochs prove values "
                           "that differ")

    gate_fetched = page is None
    if page is None:
        fetched = gate._fetch(url, request or gate._http_once, retaining=retaining)
        if isinstance(fetched, CitedChange):
            return fetched
        page = fetched
    page_bytes, resolved = page
    if retaining:
        refusal = gate._engine_veto(found, subject, facet_def, source_id, page_bytes, request)
        if refusal is not None:
            return refusal
    from decision.proof_record import is_proof

    if is_proof(found.fact) and _filed(found.fact):
        block = gate.cited_change_block(found.fact) or {}
        if block.get("url") == url and block.get("text_sha256") == text_sha256(page_bytes):
            return _refuse("value_unchanged",
                           "the fact's proof block names this page and its visible text")
    keeps = gate._classed_retaining(url) is True
    ctx = _context(found, subject=subject, facet=facet, row=row, now=now, keeps=keeps)
    if isinstance(ctx, CitedChange):
        return ctx
    problem = _context_problem(ctx, facet=facet, url=url, page_bytes=page_bytes)
    if problem is not None:
        return _refuse("registry_lookup_failed", problem)
    from decision.ruling_reread import region_sha256

    region = region_sha256(row, page_bytes)
    if region is None:  # ``proof_record`` files no proof without it
        return _refuse("proof_record_refused",
                       "the source's cited regions cannot be read on this page")

    reading = _Reading(subject=subject, facet=facet, facet_def=facet_def, source_id=source_id,
                       found=found, row=row, readers=list(readers), epoch=epoch, scope=scope,
                       ctx=ctx, page_bytes=page_bytes, resolved=tuple(resolved), keeps=keeps,
                       region=region,
                       own_fetch=request is None and (gate_fetched or own_page),
                       accept_not_disclosed=accept_not_disclosed)
    return reading.run()


class _Reading:
    """One fact's reads of one page in one call, and the decision on them."""

    def __init__(self, *, subject: str, facet: str, facet_def: Any, source_id: str,
                 found: Lookup, row: Mapping[str, Any], readers: list[Reader], epoch: str,
                 scope: tuple[str, ...], ctx: Any, page_bytes: bytes, resolved: tuple[str, ...],
                 keeps: bool, region: str, own_fetch: bool, accept_not_disclosed: bool):
        self.subject, self.facet, self.facet_def = subject, facet, facet_def
        self.source_id, self.found, self.row, self.readers = source_id, found, row, readers
        self.epoch, self.ctx, self.page_bytes, self.resolved = epoch, ctx, page_bytes, resolved
        self.scope = scope
        self.keeps, self.region, self.own_fetch = keeps, region, own_fetch
        self.accept_not_disclosed = accept_not_disclosed
        self.url = row["url"]

    def _count(self) -> int | CitedChange:
        got = _epoch_log(self.subject, self.facet, self.epoch)
        if isinstance(got, CitedChange):
            return got
        return counted_reads(got[1]).get(self.url, 0)

    def read(self) -> tuple[list[ProofAnswer], str] | CitedChange:
        """One read, with one retry after a ``ReaderError`` while the page has a read left."""
        for attempt in range(2):
            if attempt:
                count = self._count()
                if isinstance(count, CitedChange):
                    return count
                if count >= MAX_PAGE_READS:
                    break
            try:
                got = _read(subject=self.subject, url=self.url, facet_id=self.facet,
                            subject_name=self.found.subject_name, page_bytes=self.page_bytes,
                            readers=self.readers, epoch=self.epoch, ctx=self.ctx,
                            region_sha256=self.region,
                            own_fetch=self.own_fetch, filed=self.found.fact)
            except ValueError as error:
                return _refuse("registry_lookup_failed", str(error))
            if got is not None:
                return got
        return _refuse("reader_failed", "a reader returned no usable answer")

    def run(self) -> CitedChange:
        got = self.read()
        if isinstance(got, CitedChange):
            return got
        return self.decide(*got, first=None)

    def decide(self, answers: list[ProofAnswer], line: str,
               first: list[ProofAnswer] | None) -> CitedChange:
        """The outcome of the read just logged; ``first`` holds the answers of this call's first
        read when this is its second."""
        logged = _epoch_log(self.subject, self.facet, *self.scope)
        if isinstance(logged, CitedChange):
            return logged
        named = _conflict(*logged, self.facet)
        if isinstance(named, CitedChange):
            return named
        if named:
            return _refuse("conflict", f"{len(named)} lines of this fact's epochs prove values "
                           "that differ")
        outcome = json.loads(line).get("outcome")
        if outcome == "filed":
            return self.record(answers, line, None, "known")
        if outcome == "silence":
            return self.silence(answers, line, [e for e in logged[1]
                                                if e.get("epoch") == self.epoch])
        if outcome == "found_by_one":
            if first is None:
                count = self._count()
                if isinstance(count, CitedChange):
                    return count
                if count >= MAX_PAGE_READS:
                    return _refuse("found_by_one", "one reader proved the value; the page has "
                                   "no read left for a second read")
                again = self.read()
                if isinstance(again, CitedChange):
                    return again
                return self.decide(*again, first=answers)
            return self.confirm(answers, line, first)
        if outcome == "conflict":
            return _refuse("conflict", "the readers proved values that differ")
        return _refuse("not_found", "no value was proved on this page")

    def silence(self, answers: list[ProofAnswer], line: str,
                entries: Sequence[Mapping[str, Any]]) -> CitedChange:
        page_refusal = gate._silence_page_refusal(self.page_bytes, v2=True)
        if page_refusal is not None:
            call = gate._CALL.get()
            if call is not None:
                call["refusal_at"] = datetime.fromisoformat(str(json.loads(line)["at"]))
            return page_refusal
        fact = self.found.fact
        if not self.accept_not_disclosed:
            return _refuse("silent", "both readers found the page silent; that is not a change")
        if not (is_state(fact.get("state"), "not_disclosed") and fact.get("value") is None):
            return _refuse("silent", "the fact is filed with a value; a silence confirms only "
                           "a fact filed not_disclosed")
        refusal = gate._check_silence(self.found, self.facet_def, self.source_id,
                                      self.page_bytes, [e for e in entries if e.get("complete")])
        if refusal is not None:
            return _refuse("silent", f"{refusal.reason}: {refusal.detail}")
        return self.record(answers, line, None, "not_disclosed")

    def confirm(self, answers: list[ProofAnswer], line: str,
                first: list[ProofAnswer]) -> CitedChange:
        """A second found by one: the reader that missed it is asked about the proved words."""
        proved = [a for a in answers if a.checked.status == "proved"]
        before = [a for a in first if a.checked.status == "proved"]
        if len(proved) != 1 or len(before) != 1 \
                or value_key(proved[0].checked.value, self.facet) \
                != value_key(before[0].checked.value, self.facet):
            return _refuse("found_by_one", "the two reads did not prove one value")
        missed = next(a for a in answers if a.checked.status != "proved")
        reader = next(r for r in self.readers if r.reader_id == missed.reader_id)
        confirmed = None
        for _ in range(2):
            gate._mark("read")
            try:
                confirmed = confirm_quote(
                    reader=reader, subject=self.subject, url=self.url, facet_id=self.facet,
                    subject_name=self.found.subject_name, page_bytes=self.page_bytes,
                    epoch=self.epoch, read_line=line, quote=proved[0].answer.quote,
                    support=bound_support(proved[0], self.page_bytes), own_fetch=self.own_fetch)
                break
            except ReaderError:
                continue
            except ValueError as error:
                return _refuse("found_by_one", f"the confirmation is not asked: {error}")
        if confirmed is None:
            return _refuse("found_by_one", "the reader that missed gave no answer")
        states, confirm_line = confirmed
        if states is not True:
            return _refuse("found_by_one", "the reader that missed says the words do not state it")
        return self.record(answers, line, confirm_line, "known")

    def record(self, answers: list[ProofAnswer], line: str, confirm_line: str | None,
               state: str) -> CitedChange:
        from decision.proof_record import proof_record
        from decision.reconfirmation import fact_sha256

        fact = self.found.fact
        proved = next((a.checked.value for a in answers if a.checked.status == "proved"), None)
        # The line is the one ``read_page_v2`` just logged; a time it cannot hold is raised.
        read_at = datetime.fromisoformat(str(json.loads(line)["at"]))
        try:
            record = proof_record(
                subject=self.subject, subject_name=self.found.subject_name, facet_id=self.facet,
                value=proved, state=state, row=self.row, source_id=self.source_id,
                read_at=read_at, page_bytes=self.page_bytes, answers=answers, epoch=self.epoch,
                agreement_line=line, confirm_line=confirm_line, previous=fact.get("value"),
                previous_sources=list(self.found.registered_ids), resolved=list(self.resolved),
                retaining=self.keeps)
        except ValueError as error:
            return _refuse("proof_record_refused", f"the record: {error}")
        record["read_against"] = fact_sha256(fact)
        return CitedChange("cited_change", None, "", record)


@gate._states_private
def prove_not_disclosed(*, subject: str, facet: str, source_ids: Sequence[str],
                        now: datetime | None = None,
                        upcoming_epoch: bool = False) -> CitedChange:
    """Record ``not_disclosed`` for one fact from logged template @2 agreed silences on two or
    more distinct registered first-party permitted pages with distinct content in the fact's epoch.

    Enforces the proof-gate multi-page silence and silence-refusal invariants (fill-loop
    MODEL-645 §8.6 conditions 3, 5, and >= 2 distinct official pages, plus ``other_source_unread``
    for any permitted source the fact already cites). Full §8.6 search-ladder conditions (1,
    first-rung 2, and 4) are checked by the fill-loop evaluator.

    Reads no pages, logs no per-page refusal lines, and writes no card; returns a ``CitedChange``
    whose record cites all named silent pages and passes ``proof_record.proof_problem``."""
    return _prove_not_disclosed(subject=subject, facet=facet, source_ids=source_ids,
                                now=now or datetime.now(UTC), upcoming_epoch=upcoming_epoch)


def _prove_not_disclosed(*, subject: str, facet: str, source_ids: Sequence[str], now: datetime,
                         upcoming_epoch: bool) -> CitedChange:
    from decision.hold_evidence import read_refusals, refusals_path
    from decision.proof import _counted, stale_lines
    from decision.proof_record import (
        _next_url_read_at,
        proof_not_disclosed_record,
        silence_refusal_reason,
    )
    from decision.quarantine_clearing import AttemptLog, _at, line_hash
    from decision.reconfirmation import fact_sha256
    from decision.registry import default

    got = gate._preamble(subject=subject, facet=facet)
    if isinstance(got, CitedChange):
        return got
    facet_def, found = got
    if facet_def.proof is None or not default().proof_open(facet):
        return _refuse("template_not_open", f"{facet} has no open proof block")
    refusal = _admitted(found)
    if refusal is not None:
        return refusal
    if upcoming_epoch:
        upcoming = upcoming_epoch_root(facet, now)
        if upcoming is None or gate.cited_change_block(found.fact) is not None:
            return _refuse("template_not_open",
                           f"no upcoming proof epoch is scheduled for {facet}")
        epoch = upcoming
    else:
        epoch = gate.fact_epoch(found.fact, at=now)
    if has_value(found.fact.get("state")) or found.fact.get("value") is not None:
        return _refuse("silent",
                       "the fact is filed with a value; silences do not overwrite a filed value")
    try:
        held = gate.quarantine_rows(found.fact_ids or (f"{subject}#{facet}",), found.fact)
    except gate.LookupFailed as error:
        return _refuse("registry_lookup_failed", str(error))
    if held:
        released = gate._unreleased(held, found.fact, subject, now=now, sources=found.sources)
        if isinstance(released, CitedChange):
            return released
        held, chains = released
        if held:
            return _refuse("quarantined", f"{len(held)} value(s) of this fact hold an unresolved "
                           f"mismatch or unreachable verdict; {gate.QUARANTINED}")
        if chains:
            return _refuse("proof_not_admitted", "a clearing released a verdict on this fact")
    if isinstance(source_ids, (str, bytes)) or not isinstance(source_ids, Sequence) \
            or len(source_ids) < 2 or not all(isinstance(s, str) and s for s in source_ids):
        return _refuse("silent", "multi-page not_disclosed requires at least two source ids")
    if len(set(source_ids)) != len(source_ids):
        return _refuse("silent", "source ids must be distinct")

    rows: list[tuple[str, Mapping[str, Any], str]] = []
    seen_urls: set[str] = set()
    for sid in source_ids:
        row = found.sources.get(sid)
        if row is None or not row.get("url"):
            return _refuse("registry_lookup_failed", f"source {sid} is not in the source registry")
        url = str(row["url"])
        if url in seen_urls:
            return _refuse("silent", "multi-page not_disclosed requires distinct page addresses")
        seen_urls.add(url)
        status = cite_only_status(url)
        if status is None:
            return _refuse("host_unreadable", f"source {sid} has an unreadable or unclassed URL")
        refusal = gate._check_source(row, facet_def, subject, now, retaining=(status is False))
        if refusal is not None:
            return refusal
        rows.append((sid, row, url))

    covered_ids = set(source_ids)
    others = [
        sid for sid in found.registered_ids
        if isinstance(sid, str) and sid not in covered_ids
        and (found.sources.get(sid) or {}).get("url") not in seen_urls
        and (found.sources.get(sid) or {}).get("kind") in facet_def.permitted_source_kinds
    ]
    if others:
        return _refuse("other_source_unread",
                       f"the fact also cites {others[0]}, which these silences did not cover")

    logged = attempts(subject, facet, epoch)
    if template_for(facet, epoch, logged, at=now) != TEMPLATE_V2 \
            or template_for(facet, epoch, logged) != TEMPLATE_V2:
        return _refuse("template_not_open", f"epoch {epoch} of {facet} reads under template @1")
    scope = _scope(found.fact, epoch)
    epoch_data = _epoch_log(subject, facet, *scope)
    if isinstance(epoch_data, CitedChange):
        return epoch_data
    raws, entries = epoch_data
    named = _conflict(raws, entries, facet)
    if isinstance(named, CitedChange):
        return named
    if named:
        return _refuse("conflict", f"{len(named)} lines of this fact's epochs prove values "
                       "that differ")
    named_stale = stale_lines(entries)
    for raw, entry in zip(raws, entries, strict=True):
        if line_hash(raw) in named_stale or not _counted(entry):
            continue
        outcome = entry.get("outcome")
        if outcome == "found_by_one":
            return _refuse("found_by_one", "a value found by one reader is waiting in this epoch")
        if any(isinstance(r, Mapping) and r.get("proof") == "proved"
               for r in (entry.get("readers") or ())):
            return _refuse("prior_attempt_disagreed",
                           "a proved value is already logged in this epoch")

    try:
        full_log = AttemptLog.read(_attempts_path(None))
    except (OSError, ValueError, ReaderError) as error:
        return _refuse("registry_lookup_failed", f"attempt log: {type(error).__name__}")
    rpath = refusals_path(None)
    refusals = read_refusals(rpath) if rpath is not None else []
    source_urls = {
        str(k): str(v.get("url"))
        for k, v in found.sources.items()
        if isinstance(v, Mapping) and v.get("url")
    }
    selected: list[dict[str, Any]] = []
    seen_page_shas: set[str] = set()
    seen_text_shas: set[str] = set()
    for sid, row, url in rows:
        url_reads = [
            (idx, raw, entry)
            for idx, (raw, entry) in enumerate(zip(full_log.lines, full_log.entries, strict=True))
            if (entry.get("subject"), entry.get("facet"), entry.get("epoch"), entry.get("url"))
            == (subject, facet, epoch, url)
            and line_hash(raw) not in named_stale
            and _counted(entry)
        ]
        if not url_reads:
            return _refuse("silent",
                           f"no agreed silence is logged for {sid} in epoch {epoch}")
        idx, raw, entry = url_reads[-1]
        if entry.get("outcome") != "silence" or entry.get("agreed") is not True \
                or entry.get("kind") != "silent":
            return _refuse(
                "silent",
                f"the latest read of {sid} in epoch {epoch} is not an agreed silence",
            )
        read_at = _at(entry.get("at"))
        if read_at is None:
            return _refuse("proof_record_refused", f"{sid}: silence line has no zoned timestamp")
        next_at = _next_url_read_at(full_log, idx, subject=subject, facet=facet,
                                    epoch=epoch, url=url)
        ref_reason = silence_refusal_reason(refusals, subject=subject, facet=facet,
                                            epoch=epoch, source_id=sid,
                                            read_at=read_at, next_read_at=next_at,
                                            sources=source_urls, url=url)
        if ref_reason is not None:
            return _refuse(ref_reason, f"{sid}: silence was refused as {ref_reason}")
        page_sha = entry.get("page_sha256")
        text_sha = entry.get("text_sha256")
        if (isinstance(page_sha, str) and page_sha in seen_page_shas) \
                or (isinstance(text_sha, str) and text_sha in seen_text_shas):
            return _refuse("silent", "multi-page not_disclosed requires distinct page content")
        if isinstance(page_sha, str):
            seen_page_shas.add(page_sha)
        if isinstance(text_sha, str):
            seen_text_shas.add(text_sha)
        selected.append({"source_id": sid, "row": row, "line": raw, "entry": entry})
    try:
        record = proof_not_disclosed_record(
            subject=subject, facet_id=facet, epoch=epoch, entries=selected,
            previous=found.fact.get("value"), previous_sources=list(found.registered_ids))
    except ValueError as error:
        return _refuse("proof_record_refused", f"the record: {error}")
    record["read_against"] = fact_sha256(found.fact)
    return CitedChange("cited_change", None, "", record)
