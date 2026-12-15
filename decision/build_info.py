"""Build provenance metadata shared by ``pipeline.export`` and ``api/worker/vendor.py``."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import UTC, date, datetime, timezone
from pathlib import Path
from typing import Any

from decision.repo_load import REPO_ROOT, Catalogue

EXPORT_SCHEMA_VERSION = "3.0"


def _commit(root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, cwd=str(root), check=True,
        )
        return out.stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return "unknown"


@dataclass(frozen=True)
class Build:
    commit: str
    built_at: str
    as_of: date

    def to_json(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "built_at": self.built_at,
            "eligibility_as_of": self.as_of.isoformat(),
            "export_schema_version": EXPORT_SCHEMA_VERSION,
        }


def make_build(catalogue: Catalogue, root: Path | None = None) -> Build:
    return Build(
        commit=_commit(root or REPO_ROOT),
        built_at=datetime.now(UTC).isoformat(timespec="seconds"),
        as_of=catalogue.as_of,
    )


def build_day(build: Build) -> date:
    """UTC calendar day of the ``built_at`` instant."""
    stamp = datetime.fromisoformat(build.built_at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).date()
