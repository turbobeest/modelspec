"""Where the curated data comes from: this repository, or the private data repo.

MODEL-246. Shared low-level home for ``DATA_PATHS``, ``PRIVATE_ONLY``,
``LAGGED_PATHS``, ``overlay``, and ``data_split_enabled`` so ``api/`` and
``decision/`` never import ``pipeline``.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DATA_PATHS: tuple[str, ...] = (
    "models",
    "benchmarks",
    "hardware",
    "hosts",
    "offerings",
    "verification",
    "measurements",
    "premier",
    "research",
    "registry/sources.yaml",
    "registry/providers.yaml",
    "registry/harnesses.yaml",
    "registry/labs.yaml",
    "registry/release-watch-baseline.json",
    "registry/source-terms.json",
    "registry/source-redirects.json",
    "registry/rendered-reread-state.json",
    "registry/derived-copies.json",
)

PRIVATE_ONLY: tuple[str, ...] = (
    "registry/source-terms.json",
    "registry/source-redirects.json",
    "registry/rendered-reread-state.json",
    "registry/derived-copies.json",
)

LAGGED_PATHS: tuple[str, ...] = tuple(p for p in DATA_PATHS if p not in PRIVATE_ONLY)

DATA_DIR_ENV = "MODELSPEC_DATA_DIR"
REQUIRE_DATA_ENV = "MODELSPEC_REQUIRE_DATA_DIR"


class DataSourceError(RuntimeError):
    """The data checkout is missing or does not look like a data checkout."""


def is_data_path(path: str) -> bool:
    """True when a repo-relative path is inside one of the `DATA_PATHS`."""
    parts = tuple(p for p in path.replace("\\", "/").split("/") if p not in ("", "."))
    return any(parts[: len(d.split("/"))] == tuple(d.split("/")) for d in DATA_PATHS)


def check_private(private: Path) -> Path:
    """Return the resolved private checkout, or fail naming what is missing."""
    private = private.resolve()
    if not private.is_dir():
        raise DataSourceError(f"data checkout {private} is not a directory")
    missing = [name for name in ("models", "benchmarks") if not (private / name).is_dir()]
    if missing:
        raise DataSourceError(f"data checkout {private} has no {', '.join(missing)}/")
    return private


def overlay(public: Path, private: Path, out: Path) -> Path:
    """Compose `out` from the code in `public` and the data in `private`."""
    public = public.resolve()
    private = check_private(private)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise DataSourceError(f"overlay target {out} is not empty")
    _compose(public, private, out, ())
    return out


def _compose(public: Path, private: Path, out: Path, rel: tuple[str, ...]) -> None:
    """Fill `out` (the directory at `rel`) from the two checkouts."""
    here = "/".join(rel)
    for entry in sorted((public / here).iterdir() if here else public.iterdir()):
        path = "/".join((*rel, entry.name))
        if path in DATA_PATHS:
            continue
        if entry.is_dir() and any(d.startswith(path + "/") for d in DATA_PATHS):
            (out / entry.name).mkdir()
            _compose(public, private, out / entry.name, (*rel, entry.name))
        else:
            (out / entry.name).symlink_to(entry)
    for path in DATA_PATHS:
        parent, _, name = path.rpartition("/")
        if parent == here and (private / path).exists():
            (out / name).symlink_to(private / path)


def data_dir_from_env(env: dict[str, str] | None = None) -> Path | None:
    value = (env if env is not None else os.environ).get(DATA_DIR_ENV, "").strip()
    return Path(value) if value else None


def data_split_enabled() -> bool:
    """The operator-controlled serving switch, read at the build boundary."""
    return os.environ.get("DATA_SPLIT_ENABLED") == "true"
