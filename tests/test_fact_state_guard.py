"""Every comparison of a fact state goes through decision/fact_state.py (MODEL-637).

A module that writes ``fact.state == "known"`` hard-codes the list of states, so
adding a state means finding every such line. This walks the syntax tree and
fails on any such comparison; use ``has_value`` or ``is_state`` instead.

Known limits: it does not see a state held in a local with another name, a
membership test against a named set, or a positional row element such as
``stored[0]``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WALKED = ("decision", "pipeline", "release_blog", "schema", "api")
# The module itself, and the lab registry whose jurisdiction.state is a different set.
SKIPPED_FILES = {"decision/fact_state.py", "decision/labs.py"}
SKIPPED_DIRS = {"__pycache__", "node_modules", ".venv"}
# The five fact-state names. Written here on purpose: this guard already knows the
# fifth, which arrives after the four in decision/fact_state.py.
STATE_NAMES = frozenset(
    {"known", "unknown", "not_disclosed", "requires_contract", "not_applicable"}
)
# (file, function): a local named ``state`` that is not a fact state.
ALLOWED_FUNCTIONS = {
    # `state` here is the catalogue's evidence_state (unknown/empty/populated).
    ("api/class_fit.py", "_next_step"),
}


def _is_state_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value in STATE_NAMES
    if isinstance(node, ast.Call):
        return (
            isinstance(node.func, ast.Name)
            and node.func.id == "frozenset"
            and len(node.args) == 1
            and not node.keywords
            and _is_state_collection(node.args[0])
        )
    if isinstance(node, ast.IfExp):
        return all(
            isinstance(b, ast.Constant) and isinstance(b.value, str)
            and b.value in STATE_NAMES for b in (node.body, node.orelse)
        )
    return _is_state_collection(node)


def _is_state_collection(node: ast.AST) -> bool:
    if isinstance(node, ast.Set | ast.Tuple | ast.List):
        return bool(node.elts) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str)
            and e.value in STATE_NAMES for e in node.elts
        )
    return False


def _is_state_operand(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "state"
    if isinstance(node, ast.Name):
        return node.id == "state"
    if isinstance(node, ast.Subscript):
        key = node.slice
        return isinstance(key, ast.Constant) and key.value == "state"
    if isinstance(node, ast.Call):
        func = node.func
        return (
            isinstance(func, ast.Attribute) and func.attr == "get"
            and bool(node.args) and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "state"
        )
    return False


def _compares_a_state(node: ast.Compare) -> bool:
    operands = [node.left, *node.comparators]
    return any(_is_state_constant(o) for o in operands) and any(
        _is_state_operand(o) for o in operands
    )


def violations(source: str, rel: str = "<snippet>") -> list[str]:
    """``file:line`` for each comparison of a fact state with a state name."""
    found: list[str] = []

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if (isinstance(node, ast.Compare) and _compares_a_state(node)
                and (rel, function) not in ALLOWED_FUNCTIONS):
            found.append(f"{rel}:{node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def _walked_files() -> list[Path]:
    files = []
    for top in WALKED:
        for path in sorted((ROOT / top).rglob("*.py")):
            if SKIPPED_DIRS & set(path.relative_to(ROOT).parts):
                continue
            if path.relative_to(ROOT).as_posix() in SKIPPED_FILES:
                continue
            files.append(path)
    return files


def test_no_module_compares_a_fact_state_with_a_string():
    found: list[str] = []
    for path in _walked_files():
        rel = path.relative_to(ROOT).as_posix()
        found += violations(path.read_text(encoding="utf-8"), rel)
    assert not found, (
        "compare a fact state with has_value / is_state from decision.fact_state:\n"
        + "\n".join(found)
    )


def test_the_checker_catches_each_operand_shape():
    snippets = [
        'fact.state == "known"',
        'fact["state"] != "known"',
        'fact.get("state") == "unknown"',
        'fact.get("state", None) == "not_disclosed"',
        'state == "requires_contract"',
        '"not_applicable" == fact.state',
        'fact.state in ("known", "unknown")',
        'fact.state not in ["known", "not_disclosed"]',
        'fact.state in {"known"}',
        'fact.state in frozenset({"known", "unknown"})',
        'fact.state in frozenset(("known",))',
        'a and b.state != "known"',
        'fact.get("state") != ("not_disclosed" if v is None else "known")',
        '("unknown" if v else "known") == fact.state',
    ]
    for snippet in snippets:
        assert violations(snippet) == ["<snippet>:1"], snippet


def test_the_checker_leaves_other_comparisons_alone():
    snippets = [
        'plan.covers == "unknown"',
        'fact.state == other',
        'fact.state in states',
        'fact.status == "known"',
        'fact.state in ("known", "verified")',
        'x == "known"',
        'fact.state == ("verified" if v else "known")',
        'fact.state == (a if v else "known")',
        'is_state(fact.state, "unknown")',
    ]
    for snippet in snippets:
        assert violations(snippet) == [], snippet


def test_the_allowlist_is_scoped_to_one_function():
    source = 'def _next_step(c):\n    return state == "unknown"\n'
    assert violations(source, "api/class_fit.py") == []
    assert violations(source, "api/other.py") == ["api/other.py:2"]
    other = 'def _other(c):\n    return state == "unknown"\n'
    assert violations(other, "api/class_fit.py") == ["api/class_fit.py:2"]
