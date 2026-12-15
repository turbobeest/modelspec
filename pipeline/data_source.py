"""Where the curated data comes from: this repository, or the private data repo.

Re-exports ``schema.data_source`` and provides the ``python -m pipeline.data_source`` CLI.
"""

from __future__ import annotations

import argparse
import sys
import types
from pathlib import Path

if __name__ == "__main__":
    # Workflow link steps run `python -I engine/pipeline/data_source.py paths`
    # before writing the engine `.pth` file, so `engine/` is not yet on sys.path.
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from schema import data_source as _impl
from schema.data_source import (
    DATA_DIR_ENV,
    DATA_PATHS,
    LAGGED_PATHS,
    PRIVATE_ONLY,
    REPO_ROOT,
    REQUIRE_DATA_ENV,
    DataSourceError,
    _compose,
    check_private,
    data_dir_from_env,
    is_data_path,
    overlay,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    ov = sub.add_parser("overlay", help="compose a root from public code and private data")
    ov.add_argument("--public", default=str(REPO_ROOT), help="public checkout (default: this repository)")
    ov.add_argument("--private", required=True, help="private data checkout")
    ov.add_argument("--out", required=True, help="empty directory to compose into")
    sub.add_parser("paths", help="print the data paths, one per line")
    args = parser.parse_args(argv)
    if args.command == "paths":
        print("\n".join(DATA_PATHS))
        return 0
    try:
        print(_impl.overlay(Path(args.public), Path(args.private), Path(args.out)))
    except DataSourceError as exc:
        print(f"data_source: {exc}", file=sys.stderr)
        return 2
    return 0


class _DataSourceFacade(types.ModuleType):
    def __getattr__(self, name: str):
        return getattr(_impl, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__") and name not in {"_impl", "main"}:
            setattr(_impl, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not name.startswith("__") and name not in {"_impl", "main"} and hasattr(_impl, name):
            delattr(_impl, name)


sys.modules[__name__].__class__ = _DataSourceFacade


if __name__ == "__main__":
    raise SystemExit(main())
