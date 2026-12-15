"""The decision sandbox's synthetic snapshot and vocabulary (MODEL-675).

A `test_` key on `POST /v1/decide` or `GET /v1/vocabulary` is answered by the
shared decision engine over a snapshot of models that do not exist. The
snapshot is not a hand-written fixture: `decision.snapshot.build_snapshot`
compiles it from the five fixtures in `access_sandbox._FIXTURES`, the same ones
the rank sandbox scores, and `decision.vocabulary.build_vocabulary` and
`display_vocabulary.trim` derive its vocabulary exactly as the live export's.
A field added to the engine or the vocabulary appears in the sandbox on the
next deploy without anybody updating a fixture.

The compiler does not run in the isolate (`bundle_check.NON_WORKER_SCOPES`), so
`vendor.py` runs this module when it assembles the bundle and writes the result
as the generated `sandbox_data` module, which `.gitignore` keeps out of the
tree. It reads code and the public vocabulary registry only: no export, no
card, no private data. The output depends on nothing but this repository, so
two builds of one commit embed the same bytes.

    python api/worker/sandbox_build.py --out api/worker/src
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from api.worker.src import access_sandbox, display_vocabulary  # noqa: E402

MODULE_NAME = access_sandbox.DATA_MODULE + ".py"
#: The day the fixtures were "read" and "verified", inside every staleness limit
#: at the snapshot's `as_of`, which is the rank sandbox's `scores_as_of`.
READ_ON = "2025-12-01"
AS_OF = date.fromisoformat(access_sandbox.SCORES_AS_OF)
SOURCE_ID = "modelspec-sandbox"
#: Every fixture is in service, as a fact too: Specs gate on `model.lifecycle`.
LIFECYCLE = "active"
#: Higher than any fixture quality maps to, so no synthetic score is at the
#: ceiling; the baseline and sample size make the capability fit run.
BENCHMARK_METADATA = {"random_baseline": 0.0, "sample_size": 500,
                      "direction": "higher_is_better"}


def _verification(kind: str, target: str, value: Any) -> dict[str, Any]:
    from decision.model import value_hash

    return {
        "target": {"kind": kind, "id": target, "value_hash": value_hash(value)},
        "collector": {"agent": "modelspec-sandbox-collector", "model_family": "sandbox-a",
                      "method": "read"},
        "verifier": {"agent": "modelspec-sandbox-verifier", "model_family": "sandbox-b",
                     "method": "re-read"},
        "method": "synthetic sandbox value; nothing was read",
        "outcome": "verified",
        "date": READ_ON,
    }


def _cited() -> dict[str, Any]:
    return {"source_id": SOURCE_ID, "snapshot_ref": "sha256:" + "0" * 64,
            "cited_regions": ["sandbox"]}


def _fact(kind: str, subject: str, facet: str, value: Any) -> dict[str, Any]:
    fid = f"{subject}#{facet}"
    return {"id": fid, "subject": {"kind": kind, "id": subject}, "facet": facet,
            "value": value, "state": "known", "sources": [_cited()],
            "verification": _verification("fact", fid, value)}


def _evidence(model_id: str, benchmark: str, score: float, *, independent: bool) -> dict[str, Any]:
    from decision.model import evidence_verification_value

    eid = f"{model_id}#{benchmark}"
    row = {
        "id": eid, "subject": {"kind": "model", "id": model_id},
        "benchmark_id": benchmark, "model_id_as_evaluated": model_id,
        "score": score, "unit": "percent",
        "source_url": access_sandbox.SOURCE_URL,
        "source_kind": "independent_evaluator" if independent else "provider",
        "evidence_date": READ_ON, "date_type": "evaluated", "verified_at": "",
        "benchmark_version": "1.0",
        "measured_by": "independent_evaluator" if independent else "provider_self_report",
        "effort": None, "harness": None, "subcategory": None, "interval": None, "n": None,
        "quality_flags": [], "sources": [_cited()],
    }
    row["verification"] = _verification("evidence", eid, evidence_verification_value(row))
    return row


def benchmarks(registry: Any) -> dict[str, list[tuple[str, str]]]:
    """One synthetic benchmark per registered domain, so every domain is answerable."""
    return {
        f"sandbox_{domain.id}": [(domain.id, "proxy" if domain.proxy_only else "direct")]
        for domain in registry.domains()
    }


def inputs(registry: Any):
    """The fixtures as snapshot inputs: facts, one offering each that has a price,
    and scores on the first `coverage` share of the synthetic benchmarks."""
    from decision.not_applicable import class_for_model_type
    from decision.snapshot import SnapshotInputs

    tags = benchmarks(registry)
    names = sorted(tags)
    models, offerings, evidence = [], [], []
    for spec in access_sandbox._FIXTURES:
        mid = str(spec["model_id"])
        model_type = str(spec["model_type"])
        # The class, from the fixture's own model_type, so the guide's worked
        # Specs that gate on `model.class` rank the sandbox. Both signals name
        # one class, as on a real card.
        model_class = class_for_model_type(model_type)
        if model_class is None:
            raise ValueError(f"{mid}: model_type {model_type!r} names no model class")
        facts = [
            _fact("model", mid, "model.class", model_class),
            _fact("model", mid, "model.lifecycle", LIFECYCLE),
            _fact("model", mid, "model.context_window", int(spec["context_window"])),
            _fact("model", mid, "model.weights_openness",
                  "open_weights" if spec["open_weights"] else "closed_weights"),
            _fact("model", mid, "model.input_modalities", ["text"]),
        ]
        if spec["tier"] != "tier-3":
            # The thinnest fixture leaves these unknown, so a spec that needs
            # them shows a `may_qualify` row rather than a silent drop.
            facts += [
                _fact("model", mid, "model.max_output_tokens",
                      32_000 if spec["tier"] == "tier-1" else 8_192),
                _fact("model", mid, "feature.tool_calling", spec["tier"] == "tier-1"),
            ]
        models.append({"id": mid, "lifecycle": LIFECYCLE, "model_type": model_type,
                       "facts": facts})
        if spec["cost_input"] is not None:
            oid = f"{access_sandbox.DECISION_PROVIDER}/{mid}/global/standard"
            price = float(spec["cost_input"])
            offerings.append({
                "model": mid, "provider": access_sandbox.DECISION_PROVIDER,
                "region": "global", "tier": "standard",
                "facts": [_fact("offering", oid, "offering.price.input", price),
                          _fact("offering", oid, "offering.price.output", round(price * 4, 6))],
            })
        covered = names[:max(0, round(len(names) * float(spec["coverage"])))]
        score = round(30.0 + 65.0 * float(spec["quality"]), 1)
        evidence += [_evidence(mid, name, score, independent=bool(spec["verified"]))
                     for name in covered]
    return SnapshotInputs(
        models=models, offerings=offerings, evidence=evidence,
        sources={SOURCE_ID: access_sandbox.SOURCE_URL},
        benchmark_domains=tags,
        benchmark_metadata={name: dict(BENCHMARK_METADATA) for name in names},
    )


def build() -> tuple[bytes, dict[str, Any]]:
    """The gzipped, unsigned snapshot and its trimmed display vocabulary."""
    from decision.registry import default
    from decision.snapshot import build_snapshot, load_snapshot_bytes
    from decision.vocabulary import build_vocabulary

    registry = default()
    raw = build_snapshot(inputs(registry), as_of=AS_OF).to_bytes(key=None, ed25519_signer=None)
    loaded = load_snapshot_bytes(raw, key=None, public_keys={}, include_archive=True,
                                 source="sandbox decision snapshot")
    pages = {name: {"name": "Sandbox " + tag[0][0].replace("_", " "),
                    "metric": {"direction": BENCHMARK_METADATA["direction"]}}
             for name, tag in benchmarks(registry).items()}
    cards = {str(spec["model_id"]): {"display_name": spec["display_name"],
                                     "provider": access_sandbox.DECISION_PROVIDER,
                                     "provider_display": access_sandbox._PROVIDER}
             for spec in access_sandbox._FIXTURES}
    vocabulary = build_vocabulary(loaded, pages=pages, cards=cards,
                                  enforce_frontier_coverage=True)
    trimmed = display_vocabulary.trim(vocabulary, model_ids=set(cards),
                                      facet_values=display_vocabulary.facet_values(registry))
    return raw, trimmed


def encode_vocabulary(vocabulary: dict[str, Any]) -> str:
    """The vocabulary as `sandbox_data.VOCABULARY` holds it: gzipped JSON, base64.

    Encoded like the snapshot. Raw JSON in a Worker module would put numbers
    such as 0.5 on an assignment line, which the ranking-floor scanner
    (`tests/test_rank_worker.py`) rightly refuses, and gzip shrinks the bundle.
    """
    text = json.dumps(vocabulary, ensure_ascii=False, separators=(",", ":"))
    return base64.b64encode(gzip.compress(text.encode("utf-8"), mtime=0)).decode("ascii")


def module_source(raw: bytes, vocabulary: dict[str, Any]) -> str:
    """The generated `sandbox_data` module: two base64 string constants and nothing else."""
    return (
        "# Generated by api/worker/sandbox_build.py (MODEL-675). Do not edit.\n"
        "# Synthetic sandbox data for test_ keys: not the catalogue.\n"
        + "SNAPSHOT = " + repr(base64.b64encode(raw).decode("ascii")) + "\n"
        + "VOCABULARY = " + repr(encode_vocabulary(vocabulary)) + "\n"
    )


def write(out: Path) -> Path:
    """Write `sandbox_data.py` into the bundle directory `out` and return its path."""
    raw, vocabulary = build()
    path = Path(out) / MODULE_NAME
    path.write_text(module_source(raw, vocabulary), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "src")
    args = parser.parse_args(argv)
    print(write(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
