"""Every repository module the Worker bundle imports must be in the bundle.

`api/worker/vendor.py` copies an explicit list of files. An import the list
misses only fails at runtime in the Worker, and only on the path that reaches
it: `decision/capability.py` was imported lazily for domain objectives, so
every other request worked and those returned Cloudflare error 1101. This walks
every import in every vendored module, including imports inside functions.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("modelspec_worker_vendor", ROOT / "api" / "worker" / "vendor.py")
vendor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vendor)

PACKAGES = {"api", "decision", "pipeline", "release_signals", "schema"}

#: Imports that only build-time code reaches, so the Worker never runs them.
BUILD_TIME = {
    # collect_repo() reads the repository to build a snapshot; the Worker
    # only loads the published one.
    ("decision/snapshot.py", "pipeline.load"),
    ("decision/snapshot.py", "decision.sources"),
    # Lab jurisdiction is applied while the snapshot is built. The Worker
    # loads the published snapshot and never reads registry/labs.yaml.
    ("decision/snapshot.py", "decision.labs"),
    # Owner rulings (MODEL-551) are checked while the snapshot is compiled from the data
    # repository; the Worker loads the published snapshot and never reads the rulings or
    # the rule-15 attempt log.
    ("decision/snapshot.py", "decision.owner_ruling"),
    ("decision/snapshot.py", "decision.cited_reader"),
    # Quarantine clearings (MODEL-552) are checked while the snapshot is compiled, against the
    # same attempt log; the Worker never compiles a snapshot.
    ("decision/snapshot.py", "decision.quarantine_clearing"),
    ("decision/snapshot.py", "decision.cited_change"),
    # Retained-page corrections (MODEL-573) are checked while the snapshot is compiled, against
    # the same attempt log; the Worker never compiles a snapshot.
    ("decision/snapshot.py", "decision.retained_correction"),
    # Reconfirmations (MODEL-572) are checked while the snapshot is compiled; the Worker never
    # compiles a snapshot.
    ("decision/snapshot.py", "decision.reconfirmation"),
    # Listed held facts (MODEL-491) are checked while the snapshot is compiled; the Worker never
    # compiles a snapshot.
    ("decision/snapshot.py", "decision.held_list"),
    # Its evidence (the legacy prefix and refusal lines, MODEL-491) is read for the held list
    # while the snapshot is compiled.
    ("decision/snapshot.py", "decision.hold_evidence"),
    # Board-reading rulings (MODEL-569) are checked while the snapshot is compiled, as facts' are.
    ("decision/snapshot.py", "decision.board_ruling"),
    # Stale-hold releases (MODEL-603) are checked while the snapshot is compiled, against the
    # same attempt log; the Worker never compiles a snapshot.
    ("decision/snapshot.py", "decision.stale_hold_release"),
    # Proof blocks (MODEL-646) are bound to their logged lines while the snapshot is compiled;
    # the Worker never compiles a snapshot.
    ("decision/snapshot.py", "decision.proof_record"),
    # The v1 graph export and a type annotation; see the comment at the import.
    ("pipeline/ranking.py", "schema.graph"),
    ("pipeline/ranking.py", "schema.card"),
    # The standalone report CLI reads cards; Worker requests use bundled candidates.
    ("pipeline/ranking.py", "pipeline.load"),
    # Hardware arithmetic is used at runtime; graph is only a type annotation.
    ("pipeline/hardware.py", "schema.graph"),
    # Retained PDF normalization runs only in operator verification. Source
    # schemas stay available in the Worker without importing the PDF parser.
    ("decision/normalise.py", "decision.pdf_sources"),
}


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    for candidate in (Path(*parts).with_suffix(".py"), Path(*parts) / "__init__.py"):
        if (ROOT / candidate).exists():
            return candidate
    return None


def _imports(path: Path) -> set[str]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    package = ".".join(path.with_suffix("").parts[:-1])
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parent, base] if base else parent)
            names.add(base)
            # `from decision import capability` names a module, not an attribute.
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return {n for n in names if n.split(".")[0] in PACKAGES}


def test_every_imported_repository_module_is_vendored():
    vendored = set(vendor.SOURCES)
    worker_modules = {
        path.relative_to(ROOT) for path in (ROOT / "api/worker/src").glob("*.py")
    }
    shipped = vendored | worker_modules
    missing = set()
    for path in sorted(p for p in shipped if p.suffix == ".py"):
        for name in _imports(path):
            module = _module_file(name)
            if module is not None and module not in shipped and (str(path), name) not in BUILD_TIME:
                missing.add(f"{path} imports {name} ({module})")
    assert not missing, "add to SOURCES in api/worker/vendor.py:\n" + "\n".join(sorted(missing))
