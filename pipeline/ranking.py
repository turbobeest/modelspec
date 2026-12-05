"""Rank models against a use-case profile, without a database.

`api/ranking/engine.py` holds the profiles, the benchmark normalisation ranges
and the scoring constants. That module imports cleanly with no FalkorDB
dependency, so this reuses its tables and helpers directly rather than
transcribing them — a transcribed copy of 51 profiles and 170 benchmark ranges
would drift on the first edit.

What is reimplemented here is only the scoring itself, against a model built
from a card rather than from a Cypher row. The formulas follow
`RankingEngine._score` exactly: benchmarks to 40 points, capabilities to 20,
cost and context scaled by the profile's weights, a type-match bonus to 15.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from decision.credit import credit_record, is_epoch_url
from api.ranking.engine import (
    BENCHMARK_RANGES,
    USE_CASE_PROFILES,
    RANKING_POLICY,
    WIZARD_BENCHMARK_COVERAGE,
    _benchmark_evidence,
    _ranking_status,
    _tier_points,
    _tier_rank,
    ranking_policy,
)

if TYPE_CHECKING:  # pragma: no cover - annotations only
    # Only `build_candidates` and `write_export` take a sink, and neither runs
    # on a serving path. `from __future__ import annotations` already makes the
    # annotation a string, so deferring the import costs nothing here and buys
    # a great deal: this module, and therefore the whole scorer, imports with
    # nothing but the standard library and `api.ranking.engine`. The Cloudflare
    # rank Worker (MODEL-68) runs this exact file, and pydantic is not
    # available to it. See docs/rank-api.md.
    from schema.graph import CollectingSink

#: Profiles offered in the wizard. All 51 are exported for the API, but a
#: dropdown of 51 is a worse experience than a short list. speech_to_text
#: currently ranks nothing (MODEL-30); offered-and-empty is worse than hiding
#: it. image_generation stays out until clip_score's range is sourced.
FEATURED_PROFILES = (
    "general", "coding", "reasoning", "chat", "agentic", "rag",
    "vision", "multilingual", "math_competition", "writing_technical",
    "summarization", "embedding", "text_to_speech",
)


#: Slots, not a per-instance dict: the Worker keeps one `Candidate` per card for
#: the life of the isolate (MODEL-531). Fields are read and never added.
@dataclass(slots=True)
class Candidate:
    model_id: str
    display_name: str
    provider: str
    model_type: str | None
    model_subtypes: list[str] = field(default_factory=list)
    benchmark_scores: dict[str, float] = field(default_factory=dict)
    capability_tiers: dict[str, str] = field(default_factory=dict)
    cost_input: float | None = None
    context_window: int | None = None
    open_weights: bool = False
    scores_as_of: str | None = None
    #: hardware id -> predicted decode tok/s, or None when the weights fit
    #: but the model does not decode tokens (or, rarely, geometry is missing).
    fits: dict[str, float | None] = field(default_factory=dict)
    #: Benchmarks whose score came from a reviewed evidence record rather than
    #: the card's undated flat block. A ranking is only as good as the weakest
    #: evidence under it, so this is tracked per benchmark, not per model.
    verified_benchmarks: set[str] = field(default_factory=set)
    #: Canonical model id when this card re-hosts the same weights
    #: (`lineage.base_model_relation: repackaged`). Default fit pools and the
    #: featured rankings leave these out so one weight set has one id (MODEL-54).
    rehost_of: str | None = None
    #: Parameter counts, so a consumer can size a model that does not fit an
    #: accelerator (offload fit, MODEL-26). Additive to candidates.json.
    total_parameters: float | None = None
    active_parameters: float | None = None
    #: `identity.release_date` as the card has it, or None. Orders the
    #: `unranked_candidates` disclosure (MODEL-110); never scored. Additive to
    #: candidates.json: an export without it reads as None everywhere.
    release_date: str | None = None
    cited_facts: list[dict[str, Any]] = field(default_factory=list)
    cited_benchmarks: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id, "display_name": self.display_name,
            "provider": self.provider, "model_type": self.model_type,
            "model_subtypes": self.model_subtypes,
            "benchmark_scores": self.benchmark_scores,
            "capability_tiers": self.capability_tiers,
            "cost_input": self.cost_input, "context_window": self.context_window,
            "open_weights": self.open_weights, "scores_as_of": self.scores_as_of,
            "fits": self.fits, "verified_benchmarks": sorted(self.verified_benchmarks),
            "rehost_of": self.rehost_of,
            "total_parameters": self.total_parameters,
            "active_parameters": self.active_parameters,
            "release_date": self.release_date,
            **({"cited_facts": self.cited_facts} if self.cited_facts else {}),
            **({"cited_benchmarks": self.cited_benchmarks} if self.cited_benchmarks else {}),
        }


def rehost_of(card: Any) -> str | None:
    """The canonical id a repackaged card re-hosts, or None.

    Only `repackaged` counts. A quantised or finetuned derivative has different
    weights, fits differently, and stays in the pool.
    """
    lineage = card.lineage
    relation = lineage.base_model_relation
    value = getattr(relation, "value", relation)
    if value == "repackaged" and lineage.base_model:
        return lineage.base_model
    return None


def reduce_readings(readings: list[tuple[Any, bool]]) -> tuple[Any, bool]:
    """The one reading that stands for a benchmark: (record, is_cited).

    Same like-with-like rule as the decide path: a cited reading is dropped only
    beside a verified reading from the same measurer (`source_kind`). A cited
    reading from another measurer survives, so an independent cited number is
    not hidden by a provider's own verified one.

    Ranking needs one scalar, so the survivors reduce by a fixed order that does
    not depend on input order: independent measurer over `provider_self_report`;
    then verified over cited; then the most recent `evidence_date`; then, only to
    break a full tie, source_url, then (model_id_as_evaluated, configuration)
    compared lexically, and score only as the very last resort. Score is kept out
    of the tie-break so that two configurations of one row (same URL and date) are
    not settled by whichever number is higher. Independence leads because the
    ranker should not let a lab's own claim outrank a third party's, and a
    reading that is not machine-verified is still a reading of the right kind.

    `source_kind` is the measurer field here, because `BenchmarkEvidence` drops
    `measured_by`; the two agree on all 3,857 rows that carry both. Rows with
    only `source_kind` are kept by the ranker, while the decide path excludes
    them as unclassified.
    """
    verified_kinds = {r.source_kind for r, cited in readings if not cited}
    live = [(r, cited) for r, cited in readings
            if not (cited and r.source_kind in verified_kinds)]

    def key(item: tuple[Any, bool]) -> tuple[Any, ...]:
        r, cited = item
        return (r.source_kind != "provider_self_report", not cited,
                str(r.evidence_date), r.source_url,
                r.model_id_as_evaluated or "", r.configuration or "", float(r.score))

    return max(live, key=key)


def build_candidates(cards: list[Any], sink: CollectingSink, *,
                     cited_facts: dict[str, list[dict[str, Any]]] | None = None) -> list[Candidate]:
    """One ranking record per card, with capability tiers and hardware fit attached."""
    from decision.retention import is_cite_only_restrictive

    tiers: dict[str, dict[str, str]] = {}
    fits: dict[str, dict[str, float]] = {}
    for edge in sink.edges:
        if edge["type"] == "HAS_CAPABILITY":
            props = edge.get("props") or {}
            if props.get("tier"):
                tiers.setdefault(edge["from"], {})[edge["to"]] = str(props["tier"])
        elif edge["type"] == "FITS_ON":
            # The capacity fit is meaningful even when there is no decode
            # speed (a non-token model, or a token model still missing
            # geometry): record the edge either way, with tps as None rather
            # than dropping the row. `--fits <device>` and the fit ranking
            # both need to see "this model fits" separately from "at this
            # speed" (MODEL-53).
            props = edge.get("props") or {}
            tps = props.get("fastest_predicted_decode_tps")
            fits.setdefault(edge["from"], {})[edge["to"]] = float(tps) if tps else None

    out = []
    for card in cards:
        ident = card.identity
        # Reviewed evidence takes precedence over the flat block for the same
        # benchmark: it is the same measurement, checked.
        scores = {k: float(v) for k, v in card.benchmarks.scores.items()
                  if isinstance(v, (int, float))}
        verified: set[str] = set()
        source = card.benchmarks.benchmark_source
        cited_benchmarks = ({key: {"status": "cited", "url": source} for key in scores}
                            if is_cite_only_restrictive(source) else {})
        by_benchmark: dict[str, list[tuple[Any, bool]]] = {}
        for record in card.benchmarks.evidence:
            by_benchmark.setdefault(record.benchmark_id, []).append(
                (record, is_cite_only_restrictive(record.source_url)))
        for benchmark_id, readings in by_benchmark.items():
            record, cited = reduce_readings(readings)
            scores[benchmark_id] = float(record.score)
            if cited:
                cited_benchmarks[benchmark_id] = {"status": "cited", "url": record.source_url}
            else:
                verified.add(benchmark_id)
                cited_benchmarks.pop(benchmark_id, None)
        out.append(Candidate(
            model_id=ident.model_id,
            display_name=ident.display_name or ident.model_id,
            provider=ident.provider_display or ident.provider or "",
            model_type=ident.model_type.value if ident.model_type else None,
            model_subtypes=[s.value for s in ident.model_subtypes] if ident.model_subtypes else [],
            benchmark_scores=scores,
            verified_benchmarks=verified,
            capability_tiers=tiers.get(ident.model_id, {}),
            cost_input=card.cost.input,
            context_window=card.modalities.text.context_window,
            open_weights=bool(card.licensing.open_weights),
            scores_as_of=str(card.benchmarks.benchmark_as_of or "") or None,
            fits=fits.get(ident.model_id, {}),
            rehost_of=rehost_of(card),
            total_parameters=card.architecture.total_parameters,
            active_parameters=card.architecture.active_parameters,
            release_date=str(ident.release_date or "").strip() or None,
            cited_facts=(cited_facts or {}).get(ident.model_id, []),
            cited_benchmarks=cited_benchmarks,
        ))
    return out


def score(candidate: Candidate, profile: dict[str, Any],
          cost_weight: float | None = None,
          min_coverage: float | None = None) -> dict[str, Any]:
    """Score one candidate. Mirrors RankingEngine._score.

    `cost_weight` overrides the profile's own. Every shipped profile carries
    0.0, so price contributes nothing unless a caller asks for it — and how much
    quality someone will trade for price is a property of the person, not of the
    use case, so it belongs in the query rather than in the table. See MODEL-30.
    """
    return _score_with_total(candidate, profile, cost_weight, min_coverage)[0]


def _score_with_total(candidate: Candidate, profile: dict[str, Any],
                      cost_weight: float | None = None,
                      min_coverage: float | None = None) -> tuple[dict[str, Any], float]:
    """The published row and the unrounded total it rounds (MODEL-620).

    Ordering reads the unrounded total; the row carries only rounded values.
    """
    evidence = _benchmark_evidence(candidate.benchmark_scores, profile,
                                  min_coverage=min_coverage)
    contributions = evidence["benchmark_contributions"]
    contributing_verified = len(contributions.keys() & candidate.verified_benchmarks)
    weights = profile.get("benchmark_weights", {})
    total_weight = sum(weights.values())
    verified_weight = sum(weights[b] for b in contributions if b in candidate.verified_benchmarks)
    bench = evidence["benchmark_lower_bound"]

    cap_weights = profile.get("capability_weights", {})
    total_cap_weight = sum(cap_weights.values()) if cap_weights else 1.0
    cap_raw = 0.0
    for name, weight in cap_weights.items():
        tier = candidate.capability_tiers.get(name)
        if tier:
            cap_raw += _tier_points(tier) * (weight / total_cap_weight)
        else:
            subs = [t for cid, t in candidate.capability_tiers.items()
                    if cid.startswith(f"{name}:")]
            if subs:
                best = min(subs, key=_tier_rank)
                cap_raw += _tier_points(best) * 0.7 * (weight / total_cap_weight)
    cap = cap_raw * 2.0

    if cost_weight is None:
        cost_weight = profile.get("cost_weight", 0.0)
    # MODEL-48: None is unknown and must not take the free branch. A sourced
    # 0.0 stays legal as "vendor published $0 / million tokens" and scores as
    # free (cost_raw = 10.0). Cards must not store 0.0 for missing research.
    cost_raw = 0.0
    if candidate.cost_input is not None:
        if candidate.cost_input == 0:
            cost_raw = 10.0
        else:
            clamped = max(candidate.cost_input, 0.10)
            cost_raw = max(0.0, min(9.5, 9.0 + 2.0 * math.log10(0.10 / clamped)))
    cost = cost_raw * cost_weight * 10

    ctx_weight = profile.get("context_weight", 0.10)
    ctx_raw = 0.0
    if candidate.context_window and candidate.context_window > 0:
        ctx_raw = min(10.0, max(0.0, (math.log10(candidate.context_window) - 3.5) * 3.0))
    ctx = ctx_raw * ctx_weight * 10

    preferred = profile.get("preferred_types", [])
    type_bonus = 0.0
    if candidate.model_type:
        best_idx = None
        for t in [candidate.model_type] + candidate.model_subtypes:
            if t in preferred:
                idx = preferred.index(t)
                best_idx = idx if best_idx is None else min(best_idx, idx)
        if best_idx is not None:
            type_bonus = max(5.0, 15.0 - best_idx * 3.0)

    other = cap + cost + ctx + type_bonus
    total = max(0.0, min(100.0, bench + other))
    upper = max(0.0, min(100.0, evidence["benchmark_upper_bound"] + other))
    return ({
        "model_id": candidate.model_id,
        "display_name": candidate.display_name,
        "provider": candidate.provider,
        "score": round(total, 2) if evidence["rank_status"] == "ranked" else None,
        "rank": None,
        "score_lower_bound": round(total, 2),
        "score_upper_bound": round(upper, 2),
        "score_kind": RANKING_POLICY["ordering"],
        "benchmark_score": round(bench, 2),
        "capability_score": round(cap, 2),
        "cost_score": round(cost, 2),
        "context_score": round(ctx, 2),
        "type_bonus": round(type_bonus, 2),
        **evidence,
        "context_window": candidate.context_window,
        "cost_input": candidate.cost_input,
        "open_weights": candidate.open_weights,
        # A ranking is only as good as the evidence under it. Say which kind
        # rather than averaging the two into a single reassuring label.
        "evidence_basis": _basis(len(contributions), contributing_verified,
                                 evidence["benchmark_coverage"]),
        "verified_contributions": contributing_verified,
        "verified_benchmark_coverage": verified_weight / total_weight if total_weight else 0.0,
        "scores_as_of": candidate.scores_as_of,
        **({"warnings": ["cite_only_not_machine_verified"],
            "cited_facts": candidate.cited_facts,
            "cited_benchmarks": candidate.cited_benchmarks}
           if candidate.cited_facts or candidate.cited_benchmarks else {}),
    }, total)


def _basis(contributing: int, verified: int, coverage: float) -> str:
    """Provenance of benchmark inputs, never a certification of the composite."""
    if not contributing:
        return "none"
    if verified == contributing:
        return "verified" if coverage >= 1.0 - 1e-12 else "partial-verified"
    if verified:
        return "mixed"
    return "unverified-legacy"


def rank(candidates: list[Candidate], profile_key: str, limit: int = 25,
         open_weights_only: bool = False, hardware_id: str | None = None,
         cost_weight: float | None = None,
         min_benchmark_coverage: float | None = None) -> list[dict[str, Any]]:
    """Return the models that can honestly be ordered for this profile.

    Unrankable models are the normal catalogue state, not an error. This
    returns the ranked shortlist, which may be empty when nothing has enough
    evidence. Use rank_report() to see withheld models and ranking_status.
    Default coverage floor is the CLI floor (0.50).
    """
    return rank_report(candidates, profile_key, limit, open_weights_only,
                       hardware_id, cost_weight,
                       min_benchmark_coverage)["ranked"]


def rank_report(candidates: list[Candidate], profile_key: str, limit: int = 25,
                open_weights_only: bool = False, hardware_id: str | None = None,
                cost_weight: float | None = None,
                min_benchmark_coverage: float | None = None,
                include_rehosts: bool = False) -> dict[str, Any]:
    """Rank sufficiently covered models and retain all others as unranked.

    `limit` caps the ranked shortlist only. Unranked entries are alphabetical,
    have null rank/score, and are never truncated or presented as ranked last.
    `unranked_candidates` names, newest first and capped, the unranked models
    whose type the profile prefers — the disclosure every rank surface carries
    (MODEL-110); see `unranked_candidates()`. Default coverage floor is the CLI floor (0.50). Pass
    `WIZARD_BENCHMARK_COVERAGE` for the browser surface.
    """
    if limit < 0:
        raise ValueError("limit must be nonnegative")
    profile = USE_CASE_PROFILES[profile_key]
    pool = candidates
    if not include_rehosts:
        pool = [c for c in pool if not c.rehost_of]
    if open_weights_only:
        pool = [c for c in pool if c.open_weights]
    if hardware_id:
        pool = [c for c in pool if hardware_id in c.fits]
    pairs = [_score_with_total(c, profile, cost_weight, min_benchmark_coverage)
             for c in pool]
    scored = [row for row, _ in pairs]
    disclosure = unranked_candidates(pool, scored, profile)
    # MODEL-620: order on the unrounded total, so two rows that print the same
    # 2 dp score keep their true order; only exactly equal totals fall through
    # to display name, then model id.
    ranked_pairs = [(row, total) for row, total in pairs if row["rank_status"] == "ranked"]
    ranked_pairs.sort(key=lambda p: (-p[1], p[0]["display_name"].lower(), p[0]["model_id"]))
    ranked = [row for row, _ in ranked_pairs]
    unranked = [r for r in scored if r["rank_status"] == "unranked"]
    unranked.sort(key=lambda r: (r["display_name"].lower(), r["model_id"]))
    for position, result in enumerate(ranked, 1):
        result["rank"] = position
    return {
        "ranking_status": _ranking_status(ranked, unranked),
        "profile": profile_key,
        "policy": ranking_policy(min_benchmark_coverage=min_benchmark_coverage),
        "ranked_count": len(ranked), "unranked_count": len(unranked),
        "ranked": ranked[:limit], "unranked": unranked,
        "unranked_candidates": disclosure,
    }


#: How many `unranked_candidates` are named. The count beside them is never capped.
UNRANKED_CANDIDATES_CAP = 10

#: Why a candidate could not be ordered, in the order they are checked: a model
#: that fails both floors is named for the count floor, the more basic one.
UNRANKED_REASONS = ("no_scores", "below_count_floor", "below_coverage_floor")

#: What the ordering accepts as a date: `YYYY`, `YYYY-MM` or `YYYY-MM-DD`. These
#: sort correctly as strings. Anything else is published verbatim but ordered
#: with the undated, so prose in a card cannot jump the queue.
_ORDERABLE_DATE = re.compile(r"\d{4}(-\d{2}(-\d{2})?)?")


def _unranked_reason(row: dict[str, Any]) -> str:
    """Which floor withheld this row. Reads the evidence `score` already computed."""
    if row["benchmark_count"] == 0:
        return "no_scores"
    if row["benchmark_count"] < row["required_benchmark_count"]:
        return "below_count_floor"
    return "below_coverage_floor"


def _matches_profile_type(candidate: Candidate, profile: dict[str, Any]) -> bool:
    """The type test `score` uses for its type bonus, as a membership test."""
    preferred = set(profile.get("preferred_types", []))
    return bool(candidate.model_type) and bool(
        preferred & {candidate.model_type, *candidate.model_subtypes})


def unranked_candidates(pool: list[Candidate], scored: list[dict[str, Any]],
                        profile: dict[str, Any]) -> dict[str, Any]:
    """Name the models that would have been candidates but lack the evidence (MODEL-110).

    `pool` is what survived the request's filters, `scored` its rows in the same
    order. A model is named when it is unranked *and* its type is one the
    profile prefers: an embedding model with no coding scores is not a coding
    candidate waiting for evidence, and listing it would bury the ones that are.
    Newest `release_date` first, undated last, then by id. Disclosure only:
    nothing here reads or changes a ranked row.
    """
    rows = []
    for candidate, row in zip(pool, scored):
        if row["rank_status"] != "unranked" or not _matches_profile_type(candidate, profile):
            continue
        released = (candidate.release_date or "").strip() or None
        rows.append({
            "model_id": candidate.model_id,
            "display_name": candidate.display_name,
            "release_date": released,
            "reason": _unranked_reason(row),
            "missing_benchmarks": list(row["missing_benchmarks"]),
        })
    rows.sort(key=lambda r: r["model_id"])
    # Stable, so equal dates keep id order; "" (undated or unparseable) sorts last.
    rows.sort(key=lambda r: r["release_date"]
              if r["release_date"] and _ORDERABLE_DATE.fullmatch(r["release_date"]) else "",
              reverse=True)
    return {"count": len(rows), "cap": UNRANKED_CANDIDATES_CAP,
            "models": rows[:UNRANKED_CANDIDATES_CAP]}


#: Guide `status` values the export will carry. Anything else is dropped rather
#: than published as current: MODEL-65 marks version drift `stale`, and a
#: missing status is not a guide.
_EXPORTED_GUIDE_STATUSES = frozenset({"current", "stale"})


def authoring_guides_from_cards(cards: list[Any]) -> dict[str, dict[str, Any]]:
    """Card authoring guides as JSON, keyed by `model_id`.

    Cards with no guide are omitted — never an empty string, never invented
    text. The dump is what the card already holds (MODEL-8 sources and dates);
    this function does not generate claims. Build-time only: the Worker reads
    the map from `candidates.json` and must not import pydantic to do it.
    """
    out: dict[str, dict[str, Any]] = {}
    for card in cards:
        ident = getattr(card, "identity", None)
        model_id = getattr(ident, "model_id", None) if ident is not None else None
        if not model_id:
            continue
        guide = getattr(card, "authoring_guide", None)
        if guide is None:
            continue
        dump = getattr(guide, "model_dump", None)
        payload = dump(mode="json") if callable(dump) else None
        if isinstance(payload, dict) and payload.get("status") in _EXPORTED_GUIDE_STATUSES:
            out[str(model_id)] = payload
    return out


def write_export(out_dir: Any, cards: list[Any], sink: CollectingSink,
                 build_json: dict[str, Any], *,
                 cited_facts: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Emit the tables the browser needs, plus precomputed rankings."""
    import json
    from pathlib import Path

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    def dump(rel: str, payload: Any) -> None:
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")

    candidates = build_candidates(cards, sink, cited_facts=cited_facts)
    # Epoch AI's CC BY 4.0 asks for credit where its data is shown (MODEL-508).
    # Additive and absent when no score here came from Epoch, as `authoring_guides` was.
    credits = ([credit_record()] if any(
        is_epoch_url(record.source_url)
        for card in cards for record in card.benchmarks.evidence) else [])
    dump("profiles.json", {
        "build": build_json,
        "featured": list(FEATURED_PROFILES),
        "profiles": USE_CASE_PROFILES,
        "benchmark_ranges": {k: list(v) for k, v in BENCHMARK_RANGES.items()},
        "ranking_policy": RANKING_POLICY,
    })
    # `authoring_guides` is additive on this file (MODEL-81). Scoring rows stay
    # the shape they were; a consumer that does not read the new key is unchanged.
    # No `export_schema_version` bump: new optional map, not a widened field.
    dump("candidates.json", {
        "build": build_json,
        "count": len(candidates),
        "candidates": [c.to_json() for c in candidates],
        "authoring_guides": authoring_guides_from_cards(cards),
        **({"credits": credits} if credits else {}),
    })

    # The device vocabulary, without the 7 MB of FITS_ON edges that the graph
    # view carries. `offline rank --fits` refuses an unknown device id rather
    # than answering "nothing fits your GPU", because those are different
    # answers and a caller would act on them differently. The rank Worker
    # (MODEL-68) has to make the same distinction and cannot afford the graph
    # view per request, so the ids ship on their own. Additive: no consumer
    # pinning `export_schema_version` mis-parses a new file.
    devices = sorted(
        (props for (label, _id), props in sink.nodes.items() if label == "Hardware"),
        key=lambda d: str(d.get("id", "")),
    )
    dump("hardware.json", {
        "build": build_json,
        "count": len(devices),
        "hardware": devices,
    })

    precomputed = {}
    for key in FEATURED_PROFILES:
        precomputed[key] = rank_report(
            candidates, key, limit=25,
            min_benchmark_coverage=WIZARD_BENCHMARK_COVERAGE,
        )
    dump("rankings.json", {"schema_version": "2.0", "build": build_json, "rankings": precomputed,
                            **({"credits": credits} if credits else {})})

    return {
        "candidates": len(candidates),
        "hardware": len(devices),
        "profiles": len(USE_CASE_PROFILES),
        "featured": len(FEATURED_PROFILES),
        "precomputed": {k: len(v["ranked"]) for k, v in precomputed.items()},
    }


def format_report(report: dict[str, Any]) -> str:
    """Human-readable contract shared by the report CLI and its tests."""
    policy = report['policy']
    lines = [
        f"{report['profile']}: {report['ranking_status']} ordering; "
        f"{report['ranked_count']} ranked, {report['unranked_count']} unranked.",
        "Ranked by conservative composite lower bound; observed benchmark averages "
        "do not predict missing results.",
        f"Eligibility: at least {policy['min_benchmark_coverage']:.0%} weighted benchmark coverage "
        f"and {policy['min_benchmark_count']} benchmarks (or all for a smaller profile). "
        "Bounds describe missing evidence, not statistical confidence.",
    ]
    for row in report["ranked"]:
        lines.append(
            f"{row['rank']:>3}. {row['score']:.2f}  {row['display_name']}  "
            f"coverage {row['benchmark_coverage']:.0%}, "
            f"bounds [{row['score_lower_bound']:.2f}, {row['score_upper_bound']:.2f}], "
            f"benchmark basis: {row['evidence_basis']}"
        )
        if "cite_only_not_machine_verified" in row.get("warnings", ()):
            lines.append("     Cited, not machine-verified.")
    if report["unranked"]:
        lines.append("Unranked for insufficient benchmark evidence (alphabetical; not ranked low):")
        for row in report["unranked"]:
            estimate = row["benchmark_estimate"]
            observed = "none" if estimate is None else f"{estimate:.2f}/100"
            lines.append(
                f"  UNRANKED  {row['display_name']}  coverage {row['benchmark_coverage']:.0%}, "
                f"observed benchmark average {observed}, benchmark basis: {row['evidence_basis']}"
            )
            if "cite_only_not_machine_verified" in row.get("warnings", ()):
                lines.append("     Cited, not machine-verified.")
    return "\n".join(lines)


def main() -> None:
    """Report CLI, usable without changes to the legacy list-only CLI."""
    import argparse
    import json
    from pathlib import Path
    from schema.card import ModelCard
    from schema.graph import derive_graph
    from pipeline.load import load_models

    parser = argparse.ArgumentParser(description="Rank models with explicit incomplete evidence.")
    parser.add_argument("profile", choices=sorted(USE_CASE_PROFILES))
    parser.add_argument("--limit", type=int, default=10, help="Maximum ranked rows; all unranked models remain visible.")
    parser.add_argument("--json", action="store_true", help="Emit the version 2 ranking report.")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be nonnegative")
    root = Path(__file__).resolve().parents[1]
    models = load_models(root)
    cards = [ModelCard.from_yaml_file(model.path) for model in models]
    candidates = build_candidates(
        cards, derive_graph(cards),
        cited_facts={model.model_id: model.cited_facts for model in models if model.cited_facts},
    )
    report = rank_report(candidates, args.profile, args.limit)
    if args.json:
        print(json.dumps({"schema_version": "2.0", **report}, indent=2))
    else:
        print(format_report(report))


if __name__ == "__main__":
    main()
