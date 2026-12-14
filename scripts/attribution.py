#!/usr/bin/env python3
"""Backward-compatible CLI wrapper and re-export of ``release_signals.attribution``."""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from release_signals.attribution import *  # noqa: E402, F401, F403
from release_signals.attribution import (  # noqa: E402, F401
    _FRONT_LINE,
    _LLM_JSON_BLOCK,
    _LLM_REFUSAL,
    _UNSAFE,
)
from scripts.seed_models_dev import PROVIDER_MAP, fetch_models_dev  # noqa: E402



def main() -> None:
    """``python scripts/attribution.py sweep [--api-json FILE]``: report, change nothing."""
    import argparse
    import sys

    sys.path.insert(0, str(PROJECT_ROOT))
    from scripts.seed_models_dev import PROVIDER_MAP, fetch_models_dev

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("command", choices=["sweep"])
    parser.add_argument("--api-json", type=Path, help="a saved models.dev api.json")
    args = parser.parse_args()
    api = json.loads(args.api_json.read_text()) if args.api_json else fetch_models_dev()
    models_dir = PROJECT_ROOT / "models"
    hits = sweep_corpus(
        models_dir,
        api,
        load_registry(models_dir, PROVIDER_MAP),
        {pid: cfg["slug"] for pid, cfg in PROVIDER_MAP.items()},
    )
    print(f"{len(hits)} cards whose provider is contradicted by the evidence:")
    for h in hits:
        print(
            f"  {h.path}: provider {h.provider}, seeded from models.dev/{h.found_on} "
            f"`{h.listed_id}`; evidence says {h.evidence_says} ({h.basis})"
        )


if __name__ == "__main__":
    main()
