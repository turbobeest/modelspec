"""Every comparison of a fact state goes through decision/fact_state.py (MODEL-637).

A module that writes ``fact.state == "known"`` hard-codes the list of states, so
adding a state means finding every such line. This walks the syntax tree and
fails on any such comparison; use ``has_value`` or ``is_state`` instead.

It also checks every ``is_state(x, ...)`` call names only real fact states.

Known limits: it does not see a state held in a local with another name, a
membership test against a named set, a positional row element such as
``stored[0]``, or a state wrapped in a call or method (``str(x.get("state"))``,
``getattr(x, "state")``, ``x.state.lower()``). Only tracked files are walked.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

from decision.fact_state import FACT_STATES

ROOT = Path(__file__).resolve().parent.parent
WALKED = ("decision", "pipeline", "release_blog", "schema", "api")
# The module itself, which defines the states.
SKIPPED_FILES = {"decision/fact_state.py"}
# The five fact-state names. Written here on purpose: this guard already knows the
# fifth, which arrives after the four in decision/fact_state.py.
STATE_NAMES = frozenset(
    {"known", "unknown", "not_disclosed", "requires_contract", "not_applicable"}
)
# (file, function): a local named ``state`` that is not a fact state.
ALLOWED_FUNCTIONS = {
    # `state` here is the catalogue's evidence_state (unknown/empty/populated).
    ("api/class_fit.py", "_next_step"),
    # `state` in these is the lab registry's own (known / not_disclosed / gap),
    # not a fact state; a method is named Class.method.
    # The lab registry's `state` of one lab, read to decide whether it names countries.
    ("decision/labs.py", "Lab.codes"),
    # The same lab-registry `state`: a sourced absence is `not_disclosed` with a note.
    ("decision/labs.py", "Lab.explicit_null"),
    # Validates a raw registry row's `jurisdiction.state` (known / not_disclosed / gap).
    ("decision/labs.py", "_lab"),
    # Checks each lab's registry `state` against its fetched source copies.
    ("decision/labs.py", "check_lab_copies"),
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

    def visit(node: ast.AST, function: str | None, owner: str | None) -> None:
        child_owner = None
        if isinstance(node, ast.ClassDef):
            child_owner = node.name
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = f"{owner}.{node.name}" if owner else node.name
        if (isinstance(node, ast.Compare) and _compares_a_state(node)
                and (rel, function) not in ALLOWED_FUNCTIONS):
            found.append(f"{rel}:{node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child, function, child_owner)

    visit(ast.parse(source), None, None)
    return found


def _function_names(source: str) -> set[str]:
    """Every function name in the source; a method is ``Class.method``."""
    names: set[str] = set()

    def visit(node: ast.AST, owner: str | None) -> None:
        child_owner = None
        if isinstance(node, ast.ClassDef):
            child_owner = node.name
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(f"{owner}.{node.name}" if owner else node.name)
        for child in ast.iter_child_nodes(node):
            visit(child, child_owner)

    visit(ast.parse(source), None)
    return names


def _is_real_state(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in FACT_STATES


def is_state_problems(source: str, rel: str = "<snippet>") -> list[str]:
    """``file:line`` for each ``is_state`` call whose names are not real fact states."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == "is_state")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "is_state")
        )):
            continue
        names = node.args[1:]
        ok = bool(names) and not node.keywords and all(
            _is_real_state(n)
            or (isinstance(n, ast.IfExp) and _is_real_state(n.body) and _is_real_state(n.orelse))
            for n in names
        )
        if not ok:
            found.append(f"{rel}:{node.lineno}")
    return found


def _walked_files(root: Path = ROOT) -> list[Path]:
    """Tracked Python files under the walked folders (generated copies are untracked)."""
    listed = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", *WALKED], text=True,
    ).split("\0")
    return [
        root / name for name in sorted(listed)
        if name.endswith(".py") and name not in SKIPPED_FILES
    ]


def test_no_module_compares_a_fact_state_with_a_string():
    found: list[str] = []
    for path in _walked_files():
        rel = path.relative_to(ROOT).as_posix()
        found += violations(path.read_text(encoding="utf-8"), rel)
    assert not found, (
        "compare a fact state with has_value / is_state from decision.fact_state:\n"
        + "\n".join(found)
    )


def test_every_is_state_call_names_real_fact_states():
    found: list[str] = []
    for path in _walked_files():
        rel = path.relative_to(ROOT).as_posix()
        found += is_state_problems(path.read_text(encoding="utf-8"), rel)
    assert not found, "is_state names only constants from FACT_STATES:\n" + "\n".join(found)


def test_is_state_check_catches_bad_names_and_accepts_good_ones():
    good = [
        'is_state(x, "unknown")',
        'is_state(x, "known", "not_disclosed")',
        'is_state(x, "not_disclosed" if v is None else "known")',
        'fact_state.is_state(x, "unknown")',
        'is_state(x, "not_applicable")',
    ]
    bad = [
        'is_state(x, "verified")',
        'is_state(x, name)',
        'is_state(x, "known", other)',
        'is_state(x, "known" if v else other)',
        'is_state(x)',
        'is_state(x, *names)',
    ]
    for snippet in good:
        assert is_state_problems(snippet) == [], snippet
    for snippet in bad:
        assert is_state_problems(snippet) == ["<snippet>:1"], snippet


def test_untracked_files_are_not_walked(tmp_path):
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    (tmp_path / "decision").mkdir()
    (tmp_path / "api" / "worker" / "src" / "decision").mkdir(parents=True)
    tracked = tmp_path / "decision" / "a.py"
    tracked.write_text("x = 1\n")
    (tmp_path / "decision" / "notes.txt").write_text("not python\n")
    generated = tmp_path / "api" / "worker" / "src" / "decision" / "fact_state.py"
    generated.write_text('fact.state == "known"\n')
    subprocess.run(["git", "-C", str(tmp_path), "add", "decision/a.py"], check=True)
    assert _walked_files(tmp_path) == [tracked]


def test_every_allowlisted_function_exists():
    stale = []
    for rel, function in sorted(ALLOWED_FUNCTIONS):
        names = _function_names((ROOT / rel).read_text(encoding="utf-8"))
        if function not in names:
            stale.append(f"{rel}:{function}")
    assert not stale, f"allowlist entries that name no function: {stale}"


def test_the_allowlist_names_a_method_as_class_dot_method():
    source = 'class Lab:\n    def codes(self):\n        return self.state == "known"\n'
    assert violations(source, "decision/labs.py") == []
    assert violations(source, "decision/other.py") == ["decision/other.py:3"]
    assert "Lab.codes" in _function_names(source)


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
