"""Write ``vocabulary.json`` beside a built decision snapshot (MODEL-153).

Lives in ``decision/`` so ``api/worker/vendor.py`` can write the vocabulary
without importing ``pipeline.build``. Re-exported by ``pipeline/build.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

from decision import snapshot_compiler, snapshot_loader
from decision.repo_load import load_benchmarks, load_models
from decision.vocabulary import build_vocabulary

_FROM_ENV = object()


def write_decision_vocabulary(
    root: Path,
    snapshot_path: Path,
    *,
    key: bytes | None,
    ed25519_signer: object = _FROM_ENV,
) -> Path:
    """Write ``vocabulary.json`` beside the snapshot it describes (MODEL-153)."""
    loaded = snapshot_loader.load_snapshot(snapshot_path, key=key, include_archive=True)
    pages = {b.benchmark_id: b.front for b in load_benchmarks(root)}
    cards = {m.model_id: m.front for m in load_models(root)}
    target = snapshot_path.parent / "vocabulary.json"
    vocabulary = build_vocabulary(
        loaded,
        pages=pages,
        cards=cards,
        enforce_frontier_coverage=True,
    )
    signer = (
        snapshot_compiler.env_ed25519_signer()
        if ed25519_signer is _FROM_ENV
        else ed25519_signer
    )
    if signer is not None:
        vocabulary = snapshot_compiler.sign_vocabulary(vocabulary, signer)
    target.write_text(
        json.dumps(
            vocabulary,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )
    return target
