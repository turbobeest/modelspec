"""Generate the decision JSON Schema and the MCP current-contract constant.

    python -m decision.schema
    python -m decision.schema --check
    python -m decision.schema --enum-baseline
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from decision.contract import (
    BOUNDED_VERSION,
    CONTRACT_VERSION,
    MODEL_COMPARISON_VERSION,
    BoundedDecision,
    Decision,
    ModelComparison,
    render_json_schema,
)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "docs" / "decision-contract.schema.json"
MCP_VERSION_PATH = ROOT / "mcp" / "src" / "contract-version.ts"
ENUM_BASELINE_PATH = ROOT / "tests" / "fixtures" / "contract-output-enums.json"

#: The three published response contracts, in the order `widened` reports them.
_OUTPUT_CONTRACTS = (
    ("decision", Decision, CONTRACT_VERSION),
    ("comparison", ModelComparison, MODEL_COMPARISON_VERSION),
    ("bounded", BoundedDecision, BOUNDED_VERSION),
)

#: Left out of `enums`: the fields that carry a contract's own version
#: (`contract_version`, `comparison_version`, `bounded_version`, and
#: `projects_contract`, whose only value is the current contract version). They
#: change on every minor release by design; the recorded `major` covers them.
_VERSION_PATHS = frozenset({
    "Decision.contract_version",
    "ModelComparison.comparison_version",
    "BoundedDecision.bounded_version",
    "BoundedDecision.projects_contract",
})


def _collect_enums(node: object, path: str, out: dict[str, set[str]]) -> None:
    """Add every enum or constant under ``node`` to ``out``, keyed by schema path.

    Does not follow ``$ref`` (a definition is its own owner). An inline object's
    own ``properties`` extend the path with the property name.
    """
    if isinstance(node, dict):
        if "enum" in node:
            out.setdefault(path, set()).update(str(v) for v in node["enum"])
        if "const" in node:
            out.setdefault(path, set()).add(str(node["const"]))
        for key, child in node.items():
            if key == "properties":
                for name, sub in child.items():
                    _collect_enums(sub, f"{path}.{name}", out)
            elif key not in ("enum", "const", "$ref", "$defs"):
                _collect_enums(child, path, out)
    elif isinstance(node, list):
        for child in node:
            _collect_enums(child, path, out)


def _refs(node: object) -> set[str]:
    """The definition names a schema node points at, at any depth."""
    if isinstance(node, dict):
        names = {node["$ref"].rsplit("/", 1)[-1]} if "$ref" in node else set()
        for child in node.values():
            names |= _refs(child)
        return names
    if isinstance(node, list):
        return set().union(*(_refs(child) for child in node)) if node else set()
    return set()


def _contract_enums(model: type) -> dict[str, list[str]]:
    """Closed value sets reachable from a response type, by schema path."""
    schema = model.model_json_schema(mode="serialization")
    defs = schema.get("$defs", {})
    owners = {model.__name__: schema}
    pending = _refs(schema)
    while pending:
        name = pending.pop()
        if f"$defs/{name}" not in owners:
            owners[f"$defs/{name}"] = defs[name]
            pending |= _refs(defs[name]) - {n.removeprefix("$defs/") for n in owners}
    found: dict[str, set[str]] = {}
    for owner, body in owners.items():
        _collect_enums(body, owner, found)
    return {
        path: sorted(values)
        for path, values in sorted(found.items())
        if path not in _VERSION_PATHS
    }


def output_enums() -> dict[str, dict]:
    """Closed value sets of the three response contracts, with each major version."""
    return {
        key: {"major": int(version.split(".")[0]), "enums": _contract_enums(model)}
        for key, model, version in _OUTPUT_CONTRACTS
    }


_REGENERATE = ["regenerate the baseline"]


def widened(baseline: dict, current: dict) -> list[tuple[str, str, list[str]]]:
    """How the current output enums differ from the baseline, per contract.

    A different major yields one entry asking for a new baseline and nothing else
    for that contract. Otherwise a path whose values grew is a widening
    `(contract, path, [new values])`; a path only on one side, or whose values
    only shrank, asks for a new baseline `(contract, path, ["regenerate the baseline"])`.
    The baseline mirrors the contract exactly. Paths are in sorted order.
    """
    found: list[tuple[str, str, list[str]]] = []
    for key, _model, _version in _OUTPUT_CONTRACTS:
        old, new = baseline[key], current[key]
        if old["major"] != new["major"]:
            found.append((key, "major", list(_REGENERATE)))
            continue
        for path in sorted(set(old["enums"]) | set(new["enums"])):
            if path not in old["enums"] or path not in new["enums"]:
                found.append((key, path, list(_REGENERATE)))
                continue
            added = sorted(set(new["enums"][path]) - set(old["enums"][path]))
            if added:
                found.append((key, path, added))
            elif set(new["enums"][path]) != set(old["enums"][path]):
                found.append((key, path, list(_REGENERATE)))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if generated artifacts are stale")
    parser.add_argument(
        "--enum-baseline",
        action="store_true",
        help="write tests/fixtures/contract-output-enums.json from the current contract types",
    )
    args = parser.parse_args(argv)
    if args.enum_baseline:
        current = output_enums()
        if ENUM_BASELINE_PATH.is_file():
            grown = [
                entry
                for entry in widened(json.loads(ENUM_BASELINE_PATH.read_text(encoding="utf-8")), current)
                if entry[2] != _REGENERATE
            ]
            if grown:
                print(
                    f"refusing to write {ENUM_BASELINE_PATH}: an output enum widened without a "
                    f"contract major: {grown}. A major is Jamie's decision; bump it first."
                )
                return 1
        ENUM_BASELINE_PATH.write_text(
            json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"wrote {ENUM_BASELINE_PATH}")
        return 0
    artifacts = {
        SCHEMA_PATH: render_json_schema(),
        MCP_VERSION_PATH: (
            "// Generated by python -m decision.schema. Do not edit.\n"
            f"export const CURRENT_CONTRACT_VERSION = {json.dumps(CONTRACT_VERSION)};\n"
        ),
    }
    stale = False
    for path, expected in artifacts.items():
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != expected:
                print(f"stale {path}; run python -m decision.schema")
                stale = True
        else:
            path.write_text(expected, encoding="utf-8")
            print(f"wrote {path}")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
