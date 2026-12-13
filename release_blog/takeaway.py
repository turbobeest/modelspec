"""The post-announcement benchmark takeaway draft (MODEL-699).

    python -m release_blog takeaway --model M --after S1 --accuracy report.json \
        [--prior lab/model] [--root .]

Input is a release breakdown and the signed snapshot it was compiled from, so
every number is one a re-run reproduces. The draft lands at
``blog/takeaways/<slug>/takeaway.md``: under ``blog/``, so automerge leaves it
for a person, and outside ``blog/posts/``, so the site never renders it.
Nothing is published or posted.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from decision.computed import COST_PER_TASK, with_computed
from decision.contract import DEFAULT_TASK_TOKENS
from decision.snapshot import LoadedSnapshot
from pipeline.public_data import is_retained_snapshot
from release_blog import policy
from release_blog.gates import BreakdownError, guard_output, load_signed
from release_blog.model import Breakdown, Cited, DomainStanding
from release_blog.pipeline import _public_path
from release_blog.render import (
    MEASURED_BY,
    NEUTRALITY_URL,
    SNAPSHOT_FILE,
    Footnotes,
    _code,
    _estimate,
    _fmt,
    _setup,
    _table,
    untraced_numbers,
)
from release_blog.tone import refused_words

DECIDE_URL = "https://modelspec.dev/decide/details/"
#: Fewer distinct benchmarks than this with an independent reading is sparse.
MIN_INDEPENDENT_BENCHMARKS = 3


@dataclass(frozen=True)
class EvidenceSummary:
    #: Distinct benchmarks with an independent reading.
    independent: int
    #: Lab-reported figures, and those of them nobody else has read.
    lab: int
    unread: int
    #: Why the evidence is thin, in words; empty when it is not.
    reasons: tuple[str, ...]

    @property
    def thin(self) -> bool:
        return bool(self.reasons)


def evidence_summary(b: Breakdown) -> EvidenceSummary:
    claims = b.claims_vs_evidence.claims
    independent = {row.benchmark for row in claims if row.readings}
    independent |= {row.benchmark for row in b.claims_vs_evidence.unreported}
    unread = sum(not row.readings for row in claims)
    reasons = []
    if len(independent) < MIN_INDEPENDENT_BENCHMARKS:
        reasons.append("independent readings cover only a few benchmarks")
    if unread > len(claims) - unread:
        reasons.append("most lab-reported figures have no independent reading")
    thin_domains = [row.domain.name.lower() for row in b.standing if row.band == "thin"]
    if thin_domains:
        reasons.append("the evidence is thin in " + ", ".join(thin_domains))
    return EvidenceSummary(len(independent), len(claims), unread, tuple(reasons))


def frontier(points: Mapping[str, tuple[float, float]]) -> set[str]:
    """The IDs no other point beats: ``{id: (estimate, cost)}``, more and less."""

    def dominates(a: tuple[float, float], b: tuple[float, float]) -> bool:
        return a[0] >= b[0] and a[1] <= b[1] and a != b

    return {name for name, point in points.items()
            if not any(dominates(other, point) for other in points.values())}


def decide_link(row: DomainStanding, model_class: str) -> str:
    """A board permalink asking the domain's question of the live data.

    The board's own encoding (``web/src/decide/state/spec.ts``):
    ``btoa(encodeURIComponent(JSON.stringify(spec)))``.
    """
    spec = {
        "task": "",
        "tokIn": DEFAULT_TASK_TOKENS.input,
        "tokOut": DEFAULT_TASK_TOKENS.output,
        "bench": row.drivers[0].benchmark if row.drivers else "unspecified",
        "w": {"cap": 1, "cost": 0, "speed": 0},
        "conds": [{"f": "facet", "facet": "model.class", "op": "=", "value": model_class},
                  {"f": "active"}],
        "domain": row.domain.id,
        "basis": "estimate",
        "x": "task$",
    }
    raw = quote(json.dumps(spec, separators=(",", ":"), ensure_ascii=False), safe="!*'()")
    return DECIDE_URL + "#s=" + base64.b64encode(raw.encode("ascii")).decode("ascii")


class _Peers:
    """Estimate and cheapest standard-tier cost per task for one class."""

    def __init__(self, after: LoadedSnapshot, model_class: str):
        self.after = after
        self.sources: dict[str, str] = {}
        self.models = sorted(
            mid for mid in {after.model_of(cid) for cid in after.candidates()}
            if after.fact(mid, "model.class").value == model_class)
        priced = with_computed(after, DEFAULT_TASK_TOKENS)
        best: dict[str, object] = {}
        for cid in sorted(after.candidates()):
            if (after.kind(cid) != "offering"
                    or after.fact(cid, "offering.tier").value != "standard"):
                continue
            found = priced.computed(cid, COST_PER_TASK)
            mid = after.model_of(cid)
            if found is not None and (mid not in best or found.value < best[mid].value):
                best[mid] = found
        self.costs = best

    def cost(self, model_id: str) -> Cited | None:
        found = self.costs.get(model_id)
        if found is None:
            return None
        for source_id in found.sources:
            self.sources[source_id] = self.after.source_url(source_id)
        return Cited(value=found.value, unit="USD", computed=COST_PER_TASK,
                     records=sorted(set(found.records)), source_ids=sorted(set(found.sources)),
                     read_date=self.after.as_of)

    def estimate(self, model_id: str, domain_id: str) -> Cited | None:
        found = self.after.capability_estimate(model_id, domain_id)
        if found is None:
            return None
        records = sorted({d.record_id for d in
                          self.after.capability_drivers(model_id, domain_id)})
        return Cited(value=found.value, low=found.low, high=found.high,
                     unit="capability estimate", computed="capability.estimate",
                     records=records, read_date=self.after.as_of)


def _independent(b: Breakdown, n: Footnotes) -> list[str]:
    out = ["## Independent benchmarks"]
    rows = [(row.benchmark, r.value, r.measured_by, r.setup)
            for row in b.claims_vs_evidence.claims for r in row.readings]
    rows += [(u.benchmark, u.reading, u.measured_by, u.setup)
             for u in b.claims_vs_evidence.unreported]
    seen: set[str | None] = set()
    table = []
    for benchmark, value, measured_by, setup in sorted(rows, key=lambda x: (x[0], x[1].record_id)):
        if value.record_id in seen:
            continue
        seen.add(value.record_id)
        table.append([_code(benchmark), _fmt(n, value),
                      MEASURED_BY.get(measured_by, measured_by), _setup(setup)])
    if table:
        out.append("Readings by someone other than the lab.")
        out.append(_table(["Benchmark", "Reading", "Measured by", "Setup"], table))
    else:
        out.append("No independent reading of this model is admitted yet.")
    return out


def _lab_reported(b: Breakdown, n: Footnotes) -> list[str]:
    out = ["## Lab-reported figures (provisional)"]
    rows = b.claims_vs_evidence.claims
    if not rows:
        out.append("No lab-reported figure for this model is admitted.")
        return out
    out.append("The lab's own numbers. They are provisional, and a figure with no independent "
               "reading rests on the lab alone.")
    out.append(_table(["Benchmark", "Lab-reported", "Setup", "Status"], [
        [_code(row.benchmark), _fmt(n, row.claim), _setup(row.setup),
         "independently read, see above" if row.readings else "no independent reading yet"]
        for row in rows]))
    return out


def _cost(b: Breakdown, n: Footnotes) -> list[str]:
    out = ["## Cost per task"]
    rows = [o for o in b.cost.offerings if o.task.basis == "contract_default"]
    if not rows:
        out.append("No priced offering of this model is held.")
        return out
    ref = n.note("Task size: the decision contract's default task (`DEFAULT_TASK_TOKENS`).")
    task = rows[0].task
    out.append(f"List price for a task of {task.input:,}{ref} input tokens and "
               f"{task.output:,}{ref} output tokens.")
    out.append(_table(["Offering", "Input price", "Output price", "Cost per task"], [
        [_code(o.offering), _fmt(n, o.price_input, unit_words=True),
         _fmt(n, o.price_output, unit_words=True), _fmt(n, o.cost_per_task)] for o in rows]))
    return out


def _frontier(b: Breakdown, n: Footnotes, peers: _Peers, prior: str | None) -> list[str]:
    me = b.model.id
    out = ["## Capability against cost",
           "Each model of the same class at its cheapest standard-tier list price. A model is "
           "on the frontier when no other has at least its estimate at no more than its cost, "
           "with one of the two strictly better. Estimates carry intervals, which may overlap."]
    if prior is None:
        out.append("No prior-generation model was named, so this compares class peers only.")
    if not b.standing:
        out.append("The model has no capability estimate yet, so there is no comparison.")
    for row in b.standing:
        domain = row.domain.id
        estimates = {mid: e for mid in peers.models
                     if (e := peers.estimate(mid, domain)) is not None}
        costs = {mid: c for mid in estimates if (c := peers.cost(mid)) is not None}
        points = {mid: (estimates[mid].value, costs[mid].value) for mid in costs}
        front = frontier(points)
        out.append(f"### {row.domain.name}")
        if me not in points:
            out.append(f"{_code(me)} has no standard-tier list price here, "
                       "so its place is unknown.")
        elif me in front:
            out.append(f"{_code(me)} is on the frontier.")
        else:
            better = sorted(mid for mid in front
                            if points[mid][0] >= points[me][0] and points[mid][1] <= points[me][1])
            out.append(f"{_code(me)} is not on the frontier. At least as high an estimate for "
                       "no more cost: " + ", ".join(_code(mid) for mid in better) + ".")
        shown = [me, *([prior] if prior else []),
                 *sorted(front - {me, prior}, key=lambda mid: (-points[mid][0], mid))]
        table = []
        for mid in shown:
            role = ("this model" if mid == me
                    else "prior generation" if mid == prior else "class peer")
            table.append([_code(mid), role, _estimate(n, estimates.get(mid)),
                          _fmt(n, costs.get(mid)),
                          "yes" if mid in front else "no" if mid in points else "unknown"])
        out.append(_table(["Model", "Role", "Estimate", "Cost per task", "On the frontier"], table))
        unpriced = len(estimates) - len(points)
        if unpriced:
            count = Cited(value=unpriced, unit="models", computed="takeaway.unpriced",
                          read_date=peers.after.as_of)
            out.append(f"Class peers with an estimate and no list price, left out: "
                       f"{_fmt(n, count)}.")
    return out


def _reproduce(b: Breakdown) -> list[str]:
    snapshot = b.generated_from.after
    out = ["## Reproduce this",
           f"- Snapshot {_code(snapshot.snapshot_id)}: "
           f"<{SNAPSHOT_FILE.format(id=snapshot.snapshot_id)}>."]
    links = [f"- Ask it yourself, {row.domain.name.lower()}: "
             f"[open in /decide/]({decide_link(row, b.model.class_)})" for row in b.standing]
    if links:
        out[-1] += "\n" + "\n".join(links)
        out.append("The board answers from live data, which may be newer than the snapshot. "
                   "The decisions below reproduce from the snapshot alone.")
    else:
        out[-1] += f"\n- <{DECIDE_URL}>"
    out.append(_table(["Purpose", "Decision", "Snapshot", "Spec hash"], [
        [_code(d.purpose), _code(d.decision_id), _code(d.snapshot_id), _code(d.spec_hash)]
        for d in b.decisions]))
    out.append(f"{b.disclosures.neutrality} See <{NEUTRALITY_URL}>.")
    return out


def render_takeaway(b: Breakdown, after: LoadedSnapshot, *, prior: str | None = None) -> str:
    """The Markdown draft. The same arguments give the same bytes."""
    ref = b.generated_from.after
    if (after.snapshot_id, after.content_hash) != (ref.snapshot_id, ref.content_hash):
        raise BreakdownError("the snapshot is not the one the breakdown was compiled from")
    if not is_retained_snapshot(f"decision/snapshots/{ref.snapshot_id}.json.gz"):
        raise BreakdownError(f"{ref.snapshot_id} is not a public snapshot name")
    peers = _Peers(after, b.model.class_)
    if prior is not None and (prior == b.model.id or prior not in peers.models):
        raise BreakdownError(f"prior model {prior} is not another {b.model.class_} in "
                             f"{after.snapshot_id}")
    n = Footnotes(b)
    summary = evidence_summary(b)
    body = [
        f"# {b.headline.text}",
        f"*Draft only: benchmark takeaway for {b.model.name} ({_code(b.model.id)}), from signed "
        f"snapshot {_code(ref.snapshot_id)}. Jamie decides whether to publish it; nothing here "
        "is posted or rendered on the site.*",
    ]
    if b.disclosures.supplier:
        body.append(f"> **Disclosure.** {b.disclosures.supplier}")
    if b.disclosures.early_access:
        body.append(f"> **Early access.** {b.disclosures.early_access}")
    if summary.thin:
        body.append("> **Thin evidence.** Read this as provisional: "
                    + "; ".join(summary.reasons) + ".")
    body += [*_independent(b, n), *_lab_reported(b, n), *_cost(b, n),
             *_frontier(b, n, peers, prior), *_reproduce(b)]
    post = "\n\n".join(body) + "\n\n" + n.block() + "\n"

    sources = {**b.sources, **peers.sources}
    names = [b.model.name, *b.names.values()]
    if stray := untraced_numbers(post, allowed=names):
        raise BreakdownError(f"numbers without a footnote in the draft: {stray}")
    if words := refused_words(post):
        raise BreakdownError(f"refused words in the draft: {words}")
    if broken := policy.prose_violations(post):
        raise BreakdownError(f"publishing rules broken in the draft: {broken}")
    guard_output(sources, post)
    return post


def _require_retained(
    after: LoadedSnapshot, root: Path, public_keys: Mapping[str, bytes] | None
) -> None:
    """Refuse unless the public repository already holds this very snapshot.

    The draft quotes peers' estimates and prices, so writing one from a snapshot
    that is not already public would disclose it (P4, K6).
    """
    path = _public_path(root, f"blog/snapshots/{after.snapshot_id}.json.gz")
    if not path.is_file():
        raise BreakdownError(f"{after.snapshot_id} is not retained under blog/snapshots/; "
                             "a takeaway is written only from an already-public snapshot")
    held = load_signed(path, public_keys=public_keys, include_archive=True)
    if (held.snapshot_id, held.content_hash) != (after.snapshot_id, after.content_hash):
        raise BreakdownError(f"blog/snapshots/{after.snapshot_id}.json.gz is another snapshot")


def write_takeaway(
    b: Breakdown, after: LoadedSnapshot, *, root: Path, prior: str | None = None,
    public_keys: Mapping[str, bytes] | None = None,
) -> Path:
    """Write the draft under ``root/blog/takeaways/``; never over an earlier one."""
    root = root.resolve()
    _require_retained(after, root, public_keys)
    post = render_takeaway(b, after, prior=prior)
    slug = f"{after.as_of.isoformat()}-{b.model.id.replace('/', '-').replace('.', '-')}"
    path = root / "blog" / "takeaways" / slug / "takeaway.md"
    if path.exists():
        raise BreakdownError(f"refusing to replace the existing draft {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(post, encoding="utf-8")
    return path
