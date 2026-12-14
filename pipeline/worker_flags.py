"""Read the production Worker flags used while building static pages.

Re-exports ``api.worker.flags`` and keeps the ``python -m pipeline.worker_flags`` CLI.
"""

from __future__ import annotations

from pathlib import Path

from api.worker.flags import (  # noqa: F401
    OFF_VALUES,
    WRANGLER_REL,
    _strip_jsonc_comments,
    enabled,
    parse_jsonc,
    production_vars,
)

__all__ = [
    "OFF_VALUES",
    "WRANGLER_REL",
    "_strip_jsonc_comments",
    "enabled",
    "parse_jsonc",
    "production_vars",
]

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Print whether a production Worker flag is enabled.")
    parser.add_argument("name")
    args = parser.parse_args()
    print(str(enabled(production_vars(Path(__file__).resolve().parents[1]), args.name)).lower())
