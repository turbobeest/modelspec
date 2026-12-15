"""Snapshot input records in MODEL-134's serialised shape, shared by the tests.

``tests/test_decision_snapshot.py`` builds snapshots from these; the filter's
speed test (``tests/test_decision_filter.py``) loads the 30-model one.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from datetime import date
from pathlib import Path

import yaml

from decision import registry as registry_module
from decision.model import evidence_verification_value, value_hash
from decision.snapshot import (
    EvidenceValue,
    FactValue,
    LoadedSnapshot,
    SnapshotInputs,
    build_snapshot,
)


def verification(kind, id_, outcome="verified", day="2026-09-20", *, value=128000):
    v = {
        "target": {"kind": kind, "id": id_, "value_hash": value_hash(value)},
        "collector": {"agent": "collector-a", "model_family": "family-a", "method": "read"},
        "verifier": {"agent": "verifier-b", "model_family": "family-b", "method": "re-read"},
        "method": "re-read the cited region",
        "outcome": outcome,
        "date": day,
    }
    if outcome == "mismatch":
        v["diff"] = "value differs"
    return v


def source_ref(source_id="src-lab-docs"):
    return {"source_id": source_id, "snapshot_ref": "sha256:" + "0" * 64, "cited_regions": ["r1"]}


def fact(subject_kind, subject_id, facet, value, *, state="known", source="src-lab-docs",
         outcome="verified"):
    fid = f"{subject_id}#{facet}"
    out = {
        "id": fid,
        "subject": {"kind": subject_kind, "id": subject_id},
        "facet": facet,
        "value": value if state == "known" else None,
        "state": state,
        "sources": [source_ref(source)] if source else [],
    }
    if outcome:
        out["verification"] = verification("fact", fid, outcome, value=out["value"])
    return out


def model(mid, *, lifecycle="active", facts=None, context=128000):
    """A synthetic model with a verified self-host route unless facts override it."""
    base = [
        fact("model", mid, "model.context_window", context),
        fact("model", mid, "model.weights_openness", "open_weights"),
        fact("model", mid, "model.input_modalities", ["image", "text"]),
        fact("model", mid, "licence.user_cap", "unbounded"),
    ]
    records = base if facts is None else list(facts)
    if not any(row["facet"] == "model.weights_openness" for row in records):
        records.append(fact("model", mid, "model.weights_openness", "open_weights"))
    return {"id": mid, "lifecycle": lifecycle, "facts": records}


def embedding_model(mid, *rows, model_type="embedding-text", class_state="known"):
    """A synthetic embedding card: a ``model.class`` fact naming ``vectoriser`` (unless
    ``class_state`` says otherwise, or is ``None`` for no row), a ``model_type``, and ``rows``."""
    klass = [] if class_state is None else [fact(
        "model", mid, "model.class", "vectoriser" if class_state == "known" else None,
        state=class_state)]
    card = model(mid, facts=[*model(mid)["facts"], *klass, *rows])
    return {**card, "model_type": model_type}


def registry_with_not_applicable(root: Path, rules: Mapping[str, Mapping[str, str]]):
    """A copy of the shipped registry, under ``root``, whose table is exactly ``rules`` (facet
    id to class id to sentence): the shipped ``not_applicable_to`` entries are dropped first,
    so ``{}`` names no pair. Loaded the way the build loads one."""
    repo = Path(__file__).resolve().parents[1]
    copy = root / "registry"
    shutil.copytree(repo / "registry", copy)
    path = copy / "facets.yaml"
    data = yaml.safe_load(path.read_text())
    for entry in data["facets"]:
        entry.pop("not_applicable_to", None)
        if entry["id"] in rules:
            entry["not_applicable_to"] = dict(rules[entry["id"]])
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return registry_module.load(copy, repo_root=repo)


#: The sentence the not-applicable fixtures give a vectoriser (MODEL-639).
NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"
#: The facts ``not_applicable_registry`` says cannot exist for a vectoriser.
NA_FACTS = ("feature.tool_calling", "model.max_output_tokens", "model.parameters_active")


def not_applicable_registry(root: Path):
    """The shipped registry with one rule for each of ``NA_FACTS``: none applies to a vectoriser."""
    return registry_with_not_applicable(root, {facet: {"vectoriser": NA_SENTENCE}
                                               for facet in NA_FACTS})


def not_applicable_inputs() -> SnapshotInputs:
    """Two text models and the embedding model ``lab/embed``, each sold through one offering
    and scored on ``swe_bench_pro``. ``lab/embed`` is the cheapest and records none of
    ``NA_FACTS``; built with ``not_applicable_registry`` it holds each as ``not_applicable``."""
    def text(mid, tools, output, active):
        return model(mid, facts=[
            *model(mid)["facts"],
            fact("model", mid, "feature.tool_calling", tools),
            fact("model", mid, "model.max_output_tokens", output),
            fact("model", mid, "model.parameters_active", active),
        ])

    return SnapshotInputs(
        models=[text("lab/alpha", True, 8000, 20), text("lab/beta", False, 4000, 10),
                embedding_model("lab/embed")],
        offerings=[offering("lab/alpha", price=3.0), offering("lab/beta", price=2.0),
                   offering("lab/embed", price=1.0)],
        evidence=[evidence("lab/alpha", "swe_bench_pro", 70),
                  evidence("lab/beta", "swe_bench_pro", 60),
                  evidence("lab/embed", "swe_bench_pro", 50)],
        sources=SOURCES,
        benchmark_domains={"swe_bench_pro": [("software_engineering", "direct")]},
    )


def offering(mid, provider="sambanova", *, price=3.0, batch="not_offered", facts=None):
    oid = f"{provider}/{mid}/global/standard"
    base = [
        fact("offering", oid, "offering.price.input", price, source="src-pricing"),
        fact("offering", oid, "offering.price.batch_input", batch, source="src-pricing"),
    ]
    return {"model": mid, "provider": provider, "region": "global", "tier": "standard",
            "facts": base if facts is None else facts}


def subscription(provider="sambanova", plan="pro", *, facts=None):
    sid = f"{provider}/subscription/{plan}"
    base = [
        fact("offering", sid, "offering.subscription.price", 20, source="src-pricing"),
        fact("offering", sid, "offering.subscription.billing_period", "monthly",
             source="src-pricing"),
        fact("offering", sid, "offering.subscription.models_covered", ["lab/alpha"],
             source="src-pricing"),
        fact("offering", sid, "offering.subscription.usage_allowance",
             "5x standard usage per five-hour session", source="src-pricing"),
        fact("offering", sid, "offering.subscription.programmatic_or_agent_use",
             "Coding harness included", source="src-pricing"),
    ]
    return {
        "kind": "subscription",
        "provider": provider,
        "plan": plan,
        "name": "Pro",
        "facts": base if facts is None else facts,
    }


def evidence(mid, benchmark, score, *, eid=None, measured_by="independent_evaluator",
             effort=None, harness=None, day="2026-08-01", outcome="verified",
             source="src-board", source_url="https://board.example.org/results", subject_kind="model",
             interval=None, n=None, quality_flags=None):
    eid = eid or f"{mid}#{benchmark}#{score}"
    row = {
        "id": eid,
        "subject": {"kind": subject_kind, "id": mid},
        "benchmark_id": benchmark,
        "model_id_as_evaluated": mid,
        "score": score,
        "unit": "percent",
        "source_url": source_url,
        "source_kind": "independent_evaluator",
        "evidence_date": day,
        "date_type": "evaluated",
        "verified_at": "",
        "benchmark_version": "1.0",
        "measured_by": measured_by,
        "effort": effort,
        "harness": harness,
        "subcategory": None,
        "interval": interval,
        "n": n,
        "quality_flags": quality_flags or [],
        "sources": [source_ref(source)],
    }
    if outcome:
        row["verification"] = verification(
            "evidence", eid, outcome, value=evidence_verification_value(row)
        )
    return row


SOURCES = {
    "src-lab-docs": "https://lab.example.com/docs/models",
    "src-pricing": "https://lab.example.com/pricing",
    "src-board": "https://board.example.org/results",
}


def loaded_index(
    rows: dict[str, dict[str, object]],
    *,
    lifecycle: dict[str, str] | None = None,
    evidence_rows: dict[tuple[str, str], tuple[EvidenceValue, ...]] | None = None,
    extras: dict[str, dict[str, object]] | None = None,
    benchmark_domains: dict[str, list[tuple[str, str]]] | None = None,
    hosted: bool = False,
) -> LoadedSnapshot:
    """Build compact test rows with open weights unless the row specifies otherwise."""
    lifecycle = lifecycle or {}
    all_rows = {**rows, **(extras or {})}
    models = []
    for mid, values in all_rows.items():
        records = []
        for facet_id, raw in {"model.weights_openness": "open_weights", **values}.items():
            value = raw if isinstance(raw, FactValue) else FactValue("known", raw)
            stored = value.value.isoformat() if isinstance(value.value, date) else value.value
            records.append(fact(
                "model",
                mid,
                facet_id,
                stored,
                state=value.state,
            ))
        models.append({
            "id": mid,
            "lifecycle": lifecycle.get(
                mid, "retired" if extras is not None and mid in extras else "active"
            ),
            "facts": records,
        })

    evidence_records = []
    for (mid, benchmark), values in (evidence_rows or {}).items():
        for position, value in enumerate(values):
            actual_benchmark = value.benchmark_id or benchmark
            row = evidence(
                mid,
                actual_benchmark,
                value.value,
                eid=f"{mid}#{actual_benchmark}#{position}",
                measured_by=value.measured_by,
                effort=value.effort,
                harness=value.harness,
                day=value.date.isoformat() if value.date else "",
                outcome="verified" if value.verified else "mismatch",
                interval=value.interval,
                n=value.n,
                quality_flags=value.quality_flags,
            )
            row["benchmark_version"] = value.version
            row["subcategory"] = value.subcategory
            row["unit"] = value.unit
            evidence_records.append(row)

    inputs = SnapshotInputs(
        models=models,
        offerings=[offering(mid) for mid in all_rows] if hosted else [],
        evidence=evidence_records,
        sources=SOURCES,
        benchmark_domains=benchmark_domains or {},
    )
    built = build_snapshot(inputs)
    return LoadedSnapshot(built.envelope(None), include_archive=True, signature_verified=False)


def loaded_inputs(inputs: SnapshotInputs, *, registry=None) -> LoadedSnapshot:
    """``inputs`` built with ``registry`` and loaded, unsigned. With ``None`` the build has no
    registry, so nothing is derived ``not_applicable``."""
    built = build_snapshot(inputs, registry=registry)
    return LoadedSnapshot(built.envelope(None), include_archive=True, signature_verified=False)


def thirty_models(*, include_offerings=True) -> SnapshotInputs:
    """30 models, 3 offerings each, 40 benchmarks at two efforts.

    The first synthetic benchmark uses the registered evidence facet ID; each
    model's low-effort row is independent and its high-effort row self-reported.
    """
    models, offerings, rows = [], [], []
    benchmarks = ["evidence.benchmark"] + [f"bench_{i:02d}" for i in range(1, 40)]
    for i in range(30):
        mid = f"lab{i % 6}/model-{i:02d}"
        facts = [fact("model", mid, "model.context_window", 8000 * (i + 1)),
                 fact("model", mid, "model.weights_openness",
                      "open_weights" if i % 2 else "closed_weights"),
                 fact("model", mid, "model.input_modalities", ["text", "image"][: 1 + i % 2]),
                 fact("model", mid, "licence.user_cap", "unbounded")]
        models.append(model(mid, facts=facts))
        for p in (("sambanova", "fireworks-ai", "nvidia-nim") if include_offerings else ()):
            offerings.append(offering(mid, p, price=0.1 * (i + 1)))
        for b in benchmarks:
            for effort, by in (("low", "independent"), ("high", "provider_self_report")):
                rows.append(evidence(mid, b, float(i + len(b) + (50 if effort == "high" else 0)),
                                     effort=effort, measured_by=by,
                                     eid=f"{mid}#{b}#{effort}"))
    return SnapshotInputs(models=models, offerings=offerings, evidence=rows, sources=SOURCES,
                          benchmark_domains={b: [("software_engineering", "direct")]
                                             for b in benchmarks})


# ── the page fixtures' four-model lineup (MODEL-163; the corpus, MODEL-203) ──

# model, context, openness, quality, price in, price out, throughput, ttft, retention
LINEUP = [
    ("lab/alpha", 200_000, "closed_weights", 92.0, 3.0, 12.0, 95, 420, 0),
    ("lab/beta", 128_000, "open_weights", 72.0, 1.0, 4.0, 55, 780, 30),
    ("lab/gamma", 256_000, "open_weights", 88.0, 2.0, 8.0, 80, 510, 30),
    ("lab/delta", 64_000, "closed_weights", 36.0, 0.5, 2.0, 30, 1200, 30),
]


# Measurement intervals wide enough that gamma's score is at least alpha's with
# probability 0.25 or more, so the engine answers "tied" (MODEL-206).
TIED_INTERVALS = {"lab/alpha": [80.0, 104.0], "lab/gamma": [76.0, 100.0]}


def build_lineup_snapshot(intervals=None):
    """The four-model lineup the page fixtures and the corpus decide over, unsigned."""
    intervals = intervals or {}
    models, offerings, rows = [], [], []
    for mid, context, openness, quality, price_in, price_out, tps, ttft, days in LINEUP:
        models.append(model(mid, facts=[
            fact("model", mid, "model.class", "text-generator"),
            fact("model", mid, "model.lifecycle", "active"),
            fact("model", mid, "model.context_window", context),
            fact("model", mid, "model.weights_openness", openness),
            fact("model", mid, "licence.user_cap", "unbounded"),
        ]))
        oid = f"cloud/{mid}/global/standard"
        offerings.append(offering(mid, "cloud", facts=[
            fact("offering", oid, "offering.price.input", price_in, source="src-pricing"),
            fact("offering", oid, "offering.price.output", price_out, source="src-pricing"),
            fact("offering", oid, "offering.speed.throughput", tps),
            fact("offering", oid, "offering.speed.time_to_first_token", ttft),
            fact("offering", oid, "offering.data.retention", days),
        ]))
        rows.append(evidence(mid, "quality", quality, interval=intervals.get(mid)))
    return build_snapshot(
        SnapshotInputs(models=models, offerings=offerings, evidence=rows, sources=SOURCES,
                       benchmark_domains={"quality": [("software_engineering", "direct")]}),
        gate=False,
        as_of=date(2026, 9, 25),
    )
