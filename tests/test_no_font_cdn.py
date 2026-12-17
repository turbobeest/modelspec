"""Neither site loads fonts from a CDN at runtime (MODEL-92)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipeline import build as builder  # noqa: E402
from pipeline import render as r  # noqa: E402

CDN_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com")

_RUNTIME_DIRS = (ROOT / "site", ROOT / "pipeline", ROOT / "web")
_RUNTIME_SUFFIXES = {".html", ".css", ".js", ".mjs", ".py", ".svg", ".ts", ".mts", ".tsx"}
_SKIP_DIRS = frozenset({
    "node_modules",
    "dist",
    "__tests__",
    "__fixtures__",
    "browser-tests",
    "test-results",
    "playwright-report",
})


def _mentions_cdn(text: str) -> bool:
    return any(host in text for host in CDN_HOSTS)


def _scan_tree(root: Path) -> list[Path]:
    hits: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
        for filename in filenames:
            path = Path(dirpath, filename)
            if path.suffix not in _RUNTIME_SUFFIXES:
                continue
            if _mentions_cdn(path.read_text(encoding="utf-8", errors="replace")):
                hits.append(path.resolve())
    return hits


def test_no_runtime_file_or_built_page_names_a_google_font_host(tmp_path) -> None:
    hits: list[Path] = []
    for directory in _RUNTIME_DIRS:
        hits.extend(_scan_tree(directory))
    fixture = ROOT / "tests" / "fixtures"
    if fixture.is_dir():
        hits.extend(_scan_tree(fixture))

    ms = tmp_path / "modelspec"
    builder._ship_instrument(ROOT, ms)
    hits.extend(_scan_tree(ms))

    assert sorted(hits) == [], [str(p) for p in sorted(hits)]
    assert not _mentions_cdn(r.FONTS)
    assert not _mentions_cdn(r.CSS)
