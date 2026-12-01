"""File one card fact as a rule-14 citation of a fresh read of a cite-only page (MODEL-586).

``python -m scripts.fresh_cited_read --data-dir <data checkout> --subject <model id>
--facet <facet> --source <source id> (--quote TEXT | --absent TEXT)... [--region ID] [--write]``

Handoff rule 14 files a fact whose only stating page is on a cite-only host as a cited fact,
with the page and the time it was read, and no machine verification. A fact cited from a
cite-only page beside a retainable one needs a counting verification of its value
(MODEL-422), and a fact whose cite-only reference has no fetch hash or no read time stays
undated (MODEL-411). This tool makes the read that dates it:

- the page is fetched in memory with the rule-15 gate's own fetch
  (``decision.cited_change._fetch``: redirects off, every hop on a cite-only host); no byte
  is written anywhere;
- each ``--quote`` (a span the operator read on the page) must occur in the page's visible
  text and each ``--absent`` phrase must not (case, whitespace and typographic quotes folded).
  The quotes, the phrases and the page text are never written or printed;
- the fact keeps its value and state. Its ``sources`` become the one reference this read
  makes, with the fields ``SourceRef`` has: ``source_id``, ``snapshot_ref`` (the sha256 of
  the page bytes), ``cited_regions`` (the source's registered region ids), ``retrieved_at``
  (the fetch time, UTC) and ``resolved_urls`` (the redirect hops). Every source it cited
  before stays in ``checked_sources``, so the rule-15 gate still counts it as registered;
- the engine's ``decision.verify.verify`` must answer ``cited`` for the claim (no bytes read);
- with ``--write`` the card's one fact block is replaced (every other byte kept) and the claim
  is filed in ``verification/queue/events.jsonl``: ``collected``, then ``checked`` with outcome
  ``cited``. Nothing is written to the verification log; there is no verification record.

It never changes a value (that is the rule-15 gate's work, ``scripts/cited_offering.py``),
and it refuses a fact that carries a ``derivation`` (a cited change, a reconfirmation or an
owner ruling keeps its own re-read path). Without ``--write`` it writes nothing. The output is
one JSON line: the outcome, the refusal reason, counts, the snapshot ref and the read time.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from decision.cited_change import (
    CitedChange,
    LookupFailed,
    _fetch,
    _http_once,
    lookup,
    subject_kind,
)
from decision.cited_reader import normalised_text, sha256
from decision.model import DETERMINISTIC, SourceRef, TargetRef, VerificationActor
from decision.retention import cite_only_status
from decision.verify import Claim, Queue, Result, verify
from scripts.file_owner_ruling import Refused as _ReplaceRefused
from scripts.file_owner_ruling import Snapshot, _same, append_exact, replace_fact
from scripts.refile_mixed_citations import QUEUE, event_target, event_time, write_atomic

AGENT = "fresh-cited-read"
METHOD = "rule-14-fresh-cited-read@1"

#: Every named refusal.
REFUSALS = (
    "not_a_card_fact", "registry_lookup_failed", "fact_has_derivation", "unknown_facet",
    "source_not_registered", "source_kind_not_permitted", "region_not_registered",
    "host_unreadable", "host_not_cite_only", "redirect_to_retaining_host", "page_unreadable",
    "nothing_to_check", "quote_not_found", "absent_phrase_found", "not_cited", "queue_ahead",
    "changed_since_planning",
)


class Refused(Exception):  # noqa: N818  (a named refusal, as the gate's)
    def __init__(self, reason: str, detail: str = "") -> None:
        assert reason in REFUSALS, reason
        super().__init__(reason)
        self.reason, self.detail = reason, detail


@dataclass
class Plan:
    """What a write would do, and the bytes it was planned against."""

    subject: str
    facet: str
    ref: SourceRef
    fact: dict[str, Any]
    claim: Claim
    card: Snapshot
    queue: Snapshot
    new_text: bytes
    queue_lines: bytes
    quotes: int
    absent: int


_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                              "–": "-", "—": "-", " ": " "})


def fold(text: str) -> str:
    """Case, whitespace and typographic quotes and dashes folded, for a span match."""
    return re.sub(r"\s+", " ", text.translate(_TYPOGRAPHIC)).strip().casefold()


class _Urls:
    """The registry's source URLs, the one thing ``verify`` asks before it answers ``cited``."""

    def __init__(self, sources: dict[str, Any]) -> None:
        self._urls = {k: v.get("url") for k, v in sources.items() if isinstance(v, dict)}

    def source_url(self, source_id: str) -> str:
        return str(self._urls.get(source_id) or "")


def _regions(row: dict[str, Any], region: str | None) -> list[str]:
    ids = [r.get("id") for r in row.get("cited_regions") or [] if isinstance(r, dict)]
    ids = [i for i in ids if isinstance(i, str) and i]
    if not ids:
        raise Refused("region_not_registered", "the source registers no cited region")
    if region is None:
        return ids
    if region not in ids:
        raise Refused("region_not_registered", "the region is not one the source registers")
    return [region]


def new_fact(old: dict[str, Any], ref: SourceRef) -> dict[str, Any]:
    """The fact with ``ref`` as its one source; every other key kept in its order. Every source
    it cited or checked before stays in ``checked_sources``."""
    earlier = [r.get("source_id") for r in old.get("sources") or [] if isinstance(r, dict)]
    checked = list(dict.fromkeys(
        s for s in [ref.source_id, *(old.get("checked_sources") or []), *earlier]
        if isinstance(s, str) and s))
    fact = dict(old)
    fact["sources"] = [ref.model_dump(mode="json")]
    fact["checked_sources"] = checked
    # A plain copy: shared objects would dump as YAML anchors and aliases.
    return json.loads(json.dumps(fact))


def _queue_lines(claim: Claim, result: Result, at: datetime) -> bytes:
    """The two lines ``Queue`` itself writes for the claim and its ``cited`` result."""
    with tempfile.TemporaryDirectory() as scratch:
        queue = Queue(scratch)
        queue.file(claim, at=at)
        queue.checked(result, at=at)
        return queue.path.read_bytes()


def _check_queue(snapshot: Snapshot, target: tuple[str, str], at: datetime) -> None:
    try:
        for line in (snapshot.data or b"").decode("utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("event") in {"collected", "checked"} and event_target(event) == target \
                    and event_time(event) > at:
                raise Refused("queue_ahead", "a queue event for this fact is dated after the read")
    except (KeyError, TypeError, ValueError):
        raise Refused("registry_lookup_failed", "the queue does not parse") from None


def plan(*, data_dir: str | Path, subject: str, facet: str, source_id: str,
         quotes: Sequence[str] = (), absent: Sequence[str] = (), region: str | None = None,
         request: Callable[[str], tuple[int, str | None, bytes]] = _http_once,
         now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Plan:
    """Read the page in memory and plan the filing, or raise ``Refused``. Writes nothing."""
    from decision.registry import default

    data_dir = Path(data_dir)
    if subject_kind(subject) != "model":
        raise Refused("not_a_card_fact", "the subject is not a model id")
    checks = [fold(q) for q in quotes], [fold(a) for a in absent]
    if not any(checks) or not all(all(c) for c in checks):
        raise Refused("nothing_to_check", "give at least one non-empty --quote or --absent")
    try:
        found = lookup(subject, facet, data_dir)
    except LookupFailed as error:
        raise Refused("registry_lookup_failed", str(error)) from None
    old = dict(found.fact)
    if "derivation" in old:
        raise Refused("fact_has_derivation", "a derived fact keeps its own re-read path")
    try:
        facet_def = default().facet(facet)
    except KeyError:
        raise Refused("unknown_facet", "the facet is not registered") from None
    row = found.sources.get(source_id)
    if not isinstance(row, dict) or not row.get("url"):
        raise Refused("source_not_registered", "the source id is not in the registry")
    if row.get("kind") not in facet_def.permitted_source_kinds:
        raise Refused("source_kind_not_permitted",
                      f"{row.get('kind')} is not a permitted source kind for {facet}")
    regions = _regions(row, region)
    status = cite_only_status(row["url"])
    if status is None:
        raise Refused("host_unreadable", "the source URL does not parse")
    if not status:
        raise Refused("host_not_cite_only", "the host retains copies, so the verified path applies")

    fetched = _fetch(row["url"], request)
    read_at = now().astimezone(UTC).replace(microsecond=0)
    if isinstance(fetched, CitedChange):
        reason = fetched.reason if fetched.reason in REFUSALS else "page_unreadable"
        raise Refused(reason, fetched.detail)
    page, resolved = fetched
    text = fold(normalised_text(page))
    missing = sum(1 for q in checks[0] if q not in text)
    if missing:
        raise Refused("quote_not_found",
                      f"{missing} of {len(checks[0])} quotes are not on the page")
    present = sum(1 for a in checks[1] if a in text)
    if present:
        raise Refused("absent_phrase_found",
                      f"{present} of {len(checks[1])} absent phrases are on the page")
    page_sha = sha256(page)
    del page, text, fetched

    ref = SourceRef(source_id=source_id, snapshot_ref=f"sha256:{page_sha}",
                    cited_regions=regions, retrieved_at=read_at, resolved_urls=list(resolved))
    target = TargetRef(kind="fact", id=f"{subject}#{facet}")
    claim = Claim(target=target, subject=subject, names=found.names, field=facet,
                  value=old.get("value"),
                  collector=VerificationActor(agent=AGENT, model_family=DETERMINISTIC,
                                              method=METHOD),
                  sources=(ref,), unit=facet_def.unit, label=facet_def.label,
                  state=old.get("state"))
    result = verify(claim, _Urls(dict(found.sources)), [], today=read_at.date())
    if result.outcome != "cited":
        raise Refused("not_cited", f"verify answered {result.outcome}")

    card = Snapshot.read(found.path)
    queue = Snapshot.read(data_dir / QUEUE)
    _check_queue(queue, (target.kind, target.id), read_at)
    fact = new_fact(old, ref)
    try:
        new_text = replace_fact(card.data.decode("utf-8"), card=True, row_id=None, facet=facet,
                                fact=fact, expect=old)
    except _ReplaceRefused as error:
        raise Refused("changed_since_planning", error.detail) from None
    lines = _queue_lines(claim, Result(target, "cited", reason=result.reason), read_at)
    return Plan(subject, facet, ref, fact, claim, card, queue, new_text.encode("utf-8"), lines,
                len(checks[0]), len(checks[1]))


def apply(result: Plan) -> Path:
    """Append the claim to the exact queue planning read, then replace the card."""
    for snapshot in (result.queue, result.card):
        if not _same(snapshot.path, snapshot.data):
            raise Refused("changed_since_planning", f"{snapshot.path.name} changed since planning")
    append_exact(result.queue, result.queue_lines)
    if not _same(result.card.path, result.card.data):
        raise Refused("changed_since_planning", "the card changed since planning")
    write_atomic(result.card.path, result.new_text)
    return result.card.path


def main(argv: list[str] | None = None, *, request=_http_once) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--subject", required=True, help="the model id")
    ap.add_argument("--facet", required=True)
    ap.add_argument("--source", required=True, help="the registered cite-only source id to read")
    ap.add_argument("--quote", action="append", default=[],
                    help="a span read on the page that states the value (never written)")
    ap.add_argument("--absent", action="append", default=[],
                    help="a phrase the page must not contain, for a value read from an "
                         "absence (never written)")
    ap.add_argument("--region", help="one of the source's registered region ids (default: all)")
    ap.add_argument("--write", action="store_true", help="write the card and the queue")
    args = ap.parse_args(argv)
    from decision.retention import use_data_dir

    use_data_dir(args.data_dir)
    out: dict[str, Any] = {"subject": args.subject, "facet": args.facet}
    try:
        planned = plan(data_dir=args.data_dir, subject=args.subject, facet=args.facet,
                       source_id=args.source, quotes=args.quote, absent=args.absent,
                       region=args.region, request=request)
        written = str(apply(planned).relative_to(args.data_dir)) if args.write else None
    except Refused as refusal:
        out.update(outcome="refused", reason=refusal.reason, detail=refusal.detail)
        print(json.dumps(out))
        return 1
    out.update(outcome="cited", quotes_found=planned.quotes, absent_checked=planned.absent,
               snapshot_ref=planned.ref.snapshot_ref,
               retrieved_at=planned.ref.retrieved_at.isoformat(),
               resolved_urls=[str(u) for u in planned.ref.resolved_urls], written=written)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
