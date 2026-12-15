#!/usr/bin/env python3
"""Independently verify MODEL-174 facts from retained primary inputs.

The hardware-fit facts are recomputed from in-repo data by
``decision.derived_recompute`` (MODEL-577): the card's inputs and ``hardware/``
under ``--root``. The parameter input is bound to the copy the derivation names
itself (``model_snapshot_ref``), not to the parameter fact's own copy. The
parameter fact is never recorded here: a recompute is not a reading of a page.

    python -m scripts.model_174_verify_derived --root DATA --as-of YYYY-MM-DD [--only ID ...]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from pathlib import Path

import yaml

from decision import derived_recompute
from decision.hardware import DeviceInput
from decision.model import (
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
    value_hash,
)
from decision.sources import CopyStore, load_sources
from decision.verify import Queue, Result, VerificationLog

ROOT = Path(__file__).resolve().parents[1]
COLLECTOR = VerificationActor(
    agent="codex-model-174",
    model_family="openai",
    method="retained-primary-inputs@2",
)
#: The private-deployment reader; the hardware-fit facts use ``derived_recompute.RECOMPUTE``.
VERIFIER = VerificationActor(
    agent="model-174-derived-verifier",
    model_family="deterministic",
    method="independent-derived-recompute@1",
)


def parameter_count_from_primary(body: bytes) -> int:
    """Read the tensor census from a retained Hugging Face API response."""
    raw = json.loads(body)
    parameters = raw.get("safetensors", {}).get("parameters")
    if not isinstance(parameters, dict) or not parameters:
        raise ValueError("primary source has no safetensors parameter census")
    return sum(int(value) for value in parameters.values())


def recompute_hardware(
    weights_openness: str | None,
    parameters_total: int | None,
    devices: Iterable[DeviceInput],
) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    """Recompute membership without calling the collector's fit implementation."""
    return derived_recompute.recompute_fit(weights_openness, parameters_total, devices)


def verify_private_source(body: bytes, *, expected: bool, proof: str) -> None:
    """Check a positive statement or an exhaustive-table absence in retained content."""
    corpus = re.sub(r"[^a-z0-9]+", " ", body.decode("utf-8", errors="replace").casefold())
    needle = re.sub(r"[^a-z0-9]+", " ", proof.casefold()).strip()
    if expected and needle not in corpus:
        raise ValueError(f"retained source does not state {proof!r}")
    if not expected and needle in corpus:
        raise ValueError(f"retained source still names {proof!r}")


def hardware_registry_hash(root: Path = ROOT) -> str:
    return derived_recompute.hardware_registry_hash(root)


def _front(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---", 2)[1])


def _record(
    log: VerificationLog,
    queue: Queue,
    fact: dict,
    *,
    today: date,
    verifier: VerificationActor = VERIFIER,
    collector: VerificationActor = COLLECTOR,
) -> None:
    target = TargetRef(kind="fact", id=fact["id"])
    verification = Verification(
        target=VerificationTarget(
            kind="fact", id=fact["id"], value_hash=value_hash(fact["value"])
        ),
        collector=collector,
        verifier=verifier,
        method=verifier.method,
        outcome="verified",
        date=today,
    )
    log.append(verification)
    checked_at = datetime.combine(today, time(23, 0), tzinfo=UTC)
    queue.checked(Result(target, "verified", verification), at=checked_at)


def bound_parameters(store: CopyStore, sources: dict, inputs: dict, parameter_fact: dict) -> int:
    """The parameter input, bound to the copy the derivation itself names.

    The derivation's ``model_snapshot_ref`` is the copy its count was taken
    from. The parameter fact may cite a later copy of the same source, so the
    binding reads the derivation's own copy and requires its census to equal
    both the derivation's input and the card's value.
    """
    value = parameter_fact["value"]
    source_id = parameter_fact["sources"][0]["source_id"]
    census = parameter_count_from_primary(store.get(
        inputs["model_snapshot_ref"], source_url=str(sources[source_id].url)))
    if not census == inputs.get("parameters_total") == value:
        raise ValueError("parameter input is not bound to the derivation's own copy")
    return int(value)


def _skip(skipped: list[str] | None, target: str, exc: Exception) -> None:
    """A refused recompute skips that fact (nothing is recorded); the run goes on."""
    if skipped is not None:
        skipped.append(target)
    print(f"skipped {target}: {exc}", file=sys.stderr)


def verify_hardware(store: CopyStore, log: VerificationLog, queue: Queue,
                    only: frozenset[str] | None = None, *, root: Path = ROOT,
                    today: date, skipped: list[str] | None = None) -> int:
    """Record each derived fact the recompute verifies. A fact the reader refuses
    (RecomputeRefusedError, such as a card nested too deeply to parse) is skipped
    and listed in skipped; a recomputed value that differs still stops the run."""
    sources = load_sources(root / "registry/sources.yaml")
    count = 0
    lineup = yaml.safe_load((root / "premier/slice-1.yaml").read_text())["models"]
    for row in lineup:
        model_id = row["model_id"]
        if only is not None and model_id not in only:
            continue
        try:
            facts = derived_recompute.card_facts(root, model_id)
        except derived_recompute.RecomputeRefusedError as exc:
            _skip(skipped, model_id, exc)
            continue
        fit_fact = facts["model.fits_hardware"]
        inputs = (fit_fact.get("derivation") or {}).get("inputs") or {}
        if facts["model.weights_openness"]["value"] == "open_weights":
            bound_parameters(store, sources, inputs, facts["model.parameters_total"])
        for facet in sorted(derived_recompute.DERIVED_FACETS):
            fact = facts.get(facet)
            if fact is None or fact.get("state") != "known":
                continue
            try:
                expected = derived_recompute.recompute(
                    root, subject=model_id, facet=facet,
                    sources=[(ref["source_id"], ref["snapshot_ref"]) for ref in fact["sources"]],
                    source_kind=lambda source_id: getattr(sources.get(source_id), "kind", None),
                )
            except derived_recompute.RecomputeRefusedError as exc:
                _skip(skipped, f"{model_id}#{facet}", exc)
                continue
            if tuple(sorted(fact["value"])) != expected:
                raise ValueError(f"{model_id}: {facet} differs from independent recomputation")
            _record(log, queue, {**fact, "id": f"{model_id}#{facet}"}, today=today,
                    verifier=derived_recompute.RECOMPUTE)
            count += 1
    return count


def verify_private(store: CopyStore, log: VerificationLog, queue: Queue,
                   only: frozenset[str] | None = None, *, root: Path = ROOT,
                   today: date) -> int:
    count = 0
    for path in sorted((root / "offerings").glob("*/*/*.yaml")):
        for offering in yaml.safe_load(path.read_text(encoding="utf-8")):
            if only is not None and offering["model"] not in only:
                continue
            for fact in offering.get("facts", []):
                if fact["facet"] != "offering.private_deployment" or fact["state"] != "known":
                    continue
                ref = fact["sources"][0]
                body = store.get(ref["snapshot_ref"], source_url=str(
                    load_sources(root / "registry/sources.yaml")[ref["source_id"]].url))
                provider = offering["provider"]
                if fact["value"]:
                    proof = {
                        "azure-ai-foundry": "provisioned throughput",
                        "openai": "scale tier" if offering["model"].endswith("gpt-5-4")
                        else "reserved tier",
                        "google-vertex-ai": "provisioned throughput",
                    }[provider]
                else:
                    proof = offering["model"].rsplit("/", 1)[-1]
                verify_private_source(body, expected=fact["value"], proof=proof)
                _record(log, queue, fact, today=today)
                count += 1
    return count


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="data repository root")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--only", nargs="*", default=None, help="model ids")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    only = frozenset(args.only) if args.only is not None else None
    store = CopyStore()
    log = VerificationLog(root / "verification")
    queue = Queue(root / "verification")
    skipped: list[str] = []
    hardware = verify_hardware(store, log, queue, only, root=root, today=args.as_of,
                               skipped=skipped)
    private = verify_private(store, log, queue, only, root=root, today=args.as_of)
    print(f"verified {hardware} hardware facts and {private} private-deployment facts; "
          f"skipped {len(skipped)} refused hardware facts")


if __name__ == "__main__":
    main()
