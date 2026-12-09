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


def _closed_values(node: object) -> set[str]:
    """Every enum or constant value in one property schema, not following `$ref`."""
    found: set[str] = set()
    if isinstance(node, dict):
        if "enum" in node:
            found.update(str(v) for v in node["enum"])
        if "const" in node:
            found.add(str(node["const"]))
        for key, child in node.items():
            if key not in ("enum", "const", "properties", "$ref"):
                found |= _closed_values(child)
    elif isinstance(node, list):
        for child in node:
            found |= _closed_values(child)
    return found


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
    enums: dict[str, list[str]] = {}
    for owner, body in owners.items():
        own = _closed_values({k: v for k, v in body.items() if k != "properties"})
        if own:
            enums[owner] = sorted(own)
        for prop, sub in body.get("properties", {}).items():
            path = f"{owner}.{prop}"
            values = _closed_values(sub)
            if values and path not in _VERSION_PATHS:
                enums[path] = sorted(values)
    return dict(sorted(enums.items()))


def output_enums() -> dict[str, dict]:
    """Closed value sets of the three response contracts, with each major version."""
    return {
        key: {"major": int(version.split(".")[0]), "enums": _contract_enums(model)}
        for key, model, version in _OUTPUT_CONTRACTS
    }


def widened(baseline: dict, current: dict) -> list[tuple[str, str, list[str]]]:
    """Output enums that gained values while the contract major stayed the same.

    A different major yields one entry asking for a new baseline. A path only in
    `current`, a path only in `baseline` and a removed value are not widenings.
    """
    found: list[tuple[str, str, list[str]]] = []
    for key, _model, _version in _OUTPUT_CONTRACTS:
        old, new = baseline[key], current[key]
        if old["major"] != new["major"]:
            found.append((key, "major", ["regenerate the baseline"]))
            continue
        for path, values in new["enums"].items():
            if path in old["enums"]:
                added = sorted(set(values) - set(old["enums"][path]))
                if added:
                    found.append((key, path, added))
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
        ENUM_BASELINE_PATH.write_text(
            json.dumps(output_enums(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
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
