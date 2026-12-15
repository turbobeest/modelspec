"""AST-enforced package import boundaries and Worker bundle hygiene (MODEL-684)."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_PACKAGES = ("schema", "decision", "api", "pipeline")
LIBRARY_PACKAGES = ("schema", "decision", "api", "pipeline", "release_signals", "cli", "ops_cli")
FORBIDDEN_LIBRARY_TARGETS = frozenset({"scripts", "qa"})

#: Strict downward layer ranking: lower-rank packages may never import higher-rank ones.
#: ``pipeline -> api -> decision -> schema``.
LAYER_RANK = {
    "schema": 0,
    "decision": 1,
    "api": 2,
    "pipeline": 3,
}

#: Dynamic import/loader call names that must never load ``scripts`` or ``qa`` from library code.
_DYNAMIC_LOADER_FUNCS = frozenset({
    "import_module",
    "__import__",
    "spec_from_file_location",
    "run_path",
    "run_module",
})


def _generated_worker_packages() -> set[str]:
    """Directories ``api/worker/vendor.py`` writes beside ``entry.py``."""
    prefix = "api/worker/src/"
    names: set[str] = set()
    for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix) and stripped.endswith("/"):
            names.add(stripped.removeprefix(prefix).split("/", 1)[0])
    return names


def _package_python_files(package: str) -> list[Path]:
    pkg_root = REPO_ROOT / package
    if not pkg_root.is_dir():
        return []
    generated = _generated_worker_packages()
    files: list[Path] = []
    for path in sorted(pkg_root.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).parts
        if (
            len(rel) >= 4
            and rel[:3] == ("api", "worker", "src")
            and rel[3] in generated
        ):
            continue
        files.append(path)
    return files


def _iter_imports(
    path: Path, *, include_function_local: bool = True, include_type_checking: bool = False,
) -> list[tuple[int, str]]:
    """Return ``(lineno, imported_module)`` pairs found by AST inspection."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []

    def visit(statements: list[ast.stmt], *, in_func: bool = False) -> None:
        for node in statements:
            if isinstance(node, ast.Import):
                if not in_func or include_function_local:
                    for alias in node.names:
                        found.append((node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module and (not in_func or include_function_local):
                    found.append((node.lineno, node.module))
                    for alias in node.names:
                        found.append((node.lineno, f"{node.module}.{alias.name}"))
            elif isinstance(node, ast.If):
                is_tc = isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
                if is_tc and not include_type_checking:
                    visit(node.orelse, in_func=in_func)
                else:
                    visit(node.body, in_func=in_func)
                    visit(node.orelse, in_func=in_func)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if include_function_local:
                    visit(node.body, in_func=True)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, in_func=in_func)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                visit(node.body, in_func=in_func)
                visit(node.orelse, in_func=in_func)
                visit(node.finalbody, in_func=in_func)
                for handler in node.handlers:
                    visit(handler.body, in_func=in_func)
            elif isinstance(node, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
                visit(node.body, in_func=in_func)
                if hasattr(node, "orelse"):
                    visit(node.orelse, in_func=in_func)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    visit(case.body, in_func=in_func)

    visit(tree.body)
    return found


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _string_constants(node: ast.AST) -> list[str]:
    return [
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]


def _names_forbidden_script_or_qa(value: str) -> bool:
    normalized = value.replace("\\", "/").lstrip("./")
    for target in FORBIDDEN_LIBRARY_TARGETS:
        if normalized == target or normalized.startswith((f"{target}.", f"{target}/")):
            return True
    return False


def _dynamic_scripts_or_qa_loads(path: Path) -> list[tuple[int, str]]:
    """Detect dynamic module/path loads targeting ``scripts`` or ``qa``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            callee = _call_name(node.func)
            if callee in _DYNAMIC_LOADER_FUNCS:
                for literal in _string_constants(node):
                    if _names_forbidden_script_or_qa(literal):
                        hits.append((node.lineno, f"{callee}({literal!r})"))
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "modules"
            ):
                for literal in _string_constants(node):
                    if _names_forbidden_script_or_qa(literal):
                        hits.append((node.lineno, f"sys.modules.get({literal!r})"))
        elif (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Div)
            and isinstance(node.right, ast.Constant)
            and isinstance(node.right.value, str)
            and node.right.value.endswith(".py")
        ):
            # Catch Path(...) / "scripts" / "foo.py" or Path(...) / "qa" / "foo.py"
            left_literals = _string_constants(node.left)
            if any(lit in FORBIDDEN_LIBRARY_TARGETS for lit in left_literals):
                hits.append((node.lineno, f"path load .../{node.right.value}"))
    return hits


def _has_cycle(graph: dict[str, set[str]]) -> list[str]:
    """Return a cycle path if ``graph`` is cyclic, otherwise an empty list."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str]:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            if state.get(nxt, 0) == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if state.get(nxt, 0) == 0:
                cycle = dfs(nxt)
                if cycle:
                    return cycle
        stack.pop()
        state[node] = 2
        return []

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            cycle = dfs(node)
            if cycle:
                return cycle
    return []


def test_core_packages_have_zero_top_level_circular_imports() -> None:
    """Core packages (schema, decision, api, pipeline) form a strict top-level DAG."""
    graph: dict[str, set[str]] = {pkg: set() for pkg in CORE_PACKAGES}
    upward: list[str] = []
    for pkg in CORE_PACKAGES:
        for path in _package_python_files(pkg):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, mod in _iter_imports(path, include_function_local=False):
                target = mod.split(".", 1)[0]
                if target in graph and target != pkg:
                    graph[pkg].add(target)
                    if LAYER_RANK[pkg] < LAYER_RANK[target]:
                        upward.append(f"{rel}:{lineno} ({pkg} -> {mod})")

    cycle = _has_cycle(graph)
    assert not cycle, f"circular top-level imports between core packages: {' -> '.join(cycle)}"
    assert not upward, "upward top-level core imports:\n" + "\n".join(sorted(set(upward)))


def test_core_packages_have_zero_circular_imports_including_function_local() -> None:
    """All core-package imports (top-level and function-local) obey schema <- decision <- api <- pipeline."""
    graph: dict[str, set[str]] = {pkg: set() for pkg in CORE_PACKAGES}
    upward: list[str] = []
    for pkg in CORE_PACKAGES:
        for path in _package_python_files(pkg):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, mod in _iter_imports(path, include_function_local=True):
                target = mod.split(".", 1)[0]
                if target in graph and target != pkg:
                    graph[pkg].add(target)
                    if LAYER_RANK[pkg] < LAYER_RANK[target]:
                        upward.append(f"{rel}:{lineno} ({pkg} -> {mod})")

    cycle = _has_cycle(graph)
    assert not cycle, f"circular imports between core packages: {' -> '.join(cycle)}"
    assert not upward, "upward core-package imports:\n" + "\n".join(sorted(set(upward)))


def test_library_packages_never_import_scripts_or_qa() -> None:
    """No library package may import or dynamically load modules from ``scripts`` or ``qa``."""
    violations: list[str] = []
    for pkg in LIBRARY_PACKAGES:
        for path in _package_python_files(pkg):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, mod in _iter_imports(path, include_function_local=True):
                top = mod.split(".", 1)[0]
                if top in FORBIDDEN_LIBRARY_TARGETS:
                    violations.append(f"{rel}:{lineno} imports {mod}")
            for lineno, desc in _dynamic_scripts_or_qa_loads(path):
                violations.append(f"{rel}:{lineno} dynamically loads {desc}")
    assert not violations, (
        "library imports or dynamic loads from scripts/ or qa/:\n"
        + "\n".join(sorted(set(violations)))
    )


def test_worker_src_never_imports_snapshot_compiler_or_card_schema() -> None:
    """Hand-written Worker source files never import the offline compiler or full card schema."""
    forbidden = frozenset({
        "decision.snapshot_compiler",
        "decision.snapshot",
        "schema.card",
    })
    generated = _generated_worker_packages()
    worker_src = REPO_ROOT / "api" / "worker" / "src"
    violations: list[str] = []
    for path in sorted(worker_src.rglob("*.py")):
        rel_from_src = path.relative_to(worker_src)
        if rel_from_src.parts[0] in generated:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, mod in _iter_imports(
            path, include_function_local=True, include_type_checking=True,
        ):
            if mod in forbidden or any(mod.startswith(f + ".") for f in forbidden):
                violations.append(f"{rel}:{lineno} imports {mod}")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                fn = node.func
                is_import_mod = (
                    isinstance(fn, ast.Name) and fn.id == "import_module"
                ) or (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "import_module"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "importlib"
                )
                if is_import_mod and node.args[0].value in forbidden:
                    violations.append(f"{rel}:{node.lineno} dynamically imports {node.args[0].value}")
    assert not violations, "forbidden Worker src imports:\n" + "\n".join(sorted(set(violations)))


def test_non_worker_scopes_removed_from_bundle_check() -> None:
    """``NON_WORKER_SCOPES`` is permanently gone from ``api/worker/bundle_check.py``."""
    checker_path = REPO_ROOT / "api" / "worker" / "bundle_check.py"
    source = checker_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(checker_path))
    names = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
    }
    assert "NON_WORKER_SCOPES" not in names
    assert "NON_WORKER_SCOPES" not in source

    spec = importlib.util.spec_from_file_location("import_boundaries_bundle_check", checker_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        assert not hasattr(module, "NON_WORKER_SCOPES")
    finally:
        sys.modules.pop(spec.name, None)


def test_snapshot_loader_has_no_offline_compiler_or_card_dependencies() -> None:
    """``decision/snapshot_loader.py`` stays strictly runtime-only."""
    loader = REPO_ROOT / "decision" / "snapshot_loader.py"
    forbidden_prefixes = (
        "decision.snapshot_compiler",
        "decision.repo_load",
        "decision.labs",
        "decision.sources",
        "decision.owner_ruling",
        "decision.quarantine_clearing",
        "pipeline",
        "api",
        "schema.card",
        "scripts",
        "qa",
    )
    violations: list[str] = []
    for lineno, mod in _iter_imports(loader, include_function_local=True, include_type_checking=True):
        if any(mod == prefix or mod.startswith(prefix + ".") for prefix in forbidden_prefixes):
            violations.append(f"decision/snapshot_loader.py:{lineno} imports {mod}")
    assert not violations, "offline imports in decision/snapshot_loader.py:\n" + "\n".join(violations)


def test_decision_snapshot_wildcard_export_parity() -> None:
    """``from decision.snapshot import *`` preserves pre-split public bindings."""
    import decision.snapshot as snapshot_facade

    exported: dict[str, object] = {}
    exec("from decision.snapshot import *", exported)
    wildcard_names = {name for name in exported if not name.startswith("__")}

    required = {
        "AUTHORED_STATES",
        "DERIVED_FACETS",
        "DERIVED_RECOMPUTE_METHOD",
        "ExcludedSources",
        "FACT_STATES",
        "Fact",
        "FactState",
        "FactValue",
        "JSONStreamReader",
        "LoadedSnapshot",
        "Measurement",
        "NOT_APPLICABLE",
        "Snapshot",
        "SnapshotBuildError",
        "SnapshotError",
        "SnapshotIndex",
        "SnapshotInputs",
        "SnapshotIntegrityError",
        "SourceRef",
        "UNKNOWN",
        "annotations",
        "audit_build",
        "build_from_repo",
        "build_snapshot",
        "collect_repo",
        "content_hash",
        "does_not_apply",
        "excluded_sources",
        "fact_citation",
        "fact_verification_value",
        "has_value",
        "is_state",
        "load_built_snapshot",
        "load_public_keys",
        "load_snapshot",
        "load_snapshot_bytes",
        "sign_vocabulary",
        "value_hash",
        "verify_hmac_signature",
        "verify_vocabulary",
    }
    missing = sorted(required - wildcard_names)
    assert not missing, f"missing from decision.snapshot wildcard export: {missing}"
    assert set(snapshot_facade.__all__) == wildcard_names


def test_thin_cli_imports_no_repo_or_ops_cli_packages() -> None:
    """MODEL-687: published cli/modelspec/ stays strictly self-contained."""
    forbidden = frozenset({"ops_cli", "decision", "pipeline", "scripts", "qa", "schema", "api"})
    violations: list[str] = []
    for path in _package_python_files("cli"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, mod in _iter_imports(
            path, include_function_local=True, include_type_checking=True,
        ):
            top = mod.split(".", 1)[0]
            if top in forbidden:
                violations.append(f"{rel}:{lineno} imports {mod}")
    assert not violations, "forbidden imports in thin CLI:\n" + "\n".join(sorted(set(violations)))


def test_core_packages_never_import_cli_or_ops_cli() -> None:
    """Core packages never depend back on cli/ or ops_cli/, keeping ops_cli acyclic."""
    forbidden = frozenset({"cli", "ops_cli"})
    violations: list[str] = []
    for pkg in CORE_PACKAGES:
        for path in _package_python_files(pkg):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, mod in _iter_imports(
                path, include_function_local=True, include_type_checking=True,
            ):
                top = mod.split(".", 1)[0]
                if top in forbidden:
                    violations.append(f"{rel}:{lineno} imports {mod}")
    assert not violations, "core packages import CLI:\n" + "\n".join(sorted(set(violations)))
