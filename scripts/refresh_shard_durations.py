"""Refresh test-file duration weights from pytest JUnit XML files.

Pass a directory holding the per-shard JUnit files of one or more CI runs.
Each file's weight is the mean of its runs, and discovered files that the
XML does not measure keep their previous weight.
"""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

try:
    from scripts.pytest_shards import DEFAULT_DURATIONS_PATH, load_durations, test_files
except ModuleNotFoundError:
    from pytest_shards import DEFAULT_DURATIONS_PATH, load_durations, test_files


def _test_file(classname: str, modules: dict[str, str]) -> str | None:
    matches = [
        path
        for module, path in modules.items()
        if classname == module or classname.startswith(f"{module}.")
    ]
    return max(matches, key=len) if matches else None


def durations_from_junit(xml_files: list[Path], root: Path) -> dict[str, float]:
    """Sum testcase times by test file in each XML file, then average across files.

    A test file runs in one shard per CI run, so the XML files that measure
    it are its runs, and the mean is its typical duration.
    """
    modules = {
        path.relative_to(root).with_suffix("").as_posix().replace("/", "."): path.relative_to(
            root
        ).as_posix()
        for path in test_files(root)
    }
    totals: defaultdict[str, float] = defaultdict(float)
    runs: defaultdict[str, int] = defaultdict(int)
    for xml_file in xml_files:
        per_file: defaultdict[str, float] = defaultdict(float)
        for testcase in ET.parse(xml_file).iter("testcase"):
            path = _test_file(testcase.attrib.get("classname", ""), modules)
            if path is not None:
                per_file[path] += float(testcase.attrib.get("time", "0"))
        for path, seconds in per_file.items():
            totals[path] += seconds
            runs[path] += 1
    return {path: round(totals[path] / runs[path], 3) for path in sorted(totals)}


def refreshed_durations(
    measured: dict[str, float], previous: dict[str, float], root: Path
) -> dict[str, float]:
    """Keep previous weights for discovered files the new XML did not measure."""
    discovered = {path.relative_to(root).as_posix() for path in test_files(root)}
    kept = {path: seconds for path, seconds in previous.items()
            if path in discovered and path not in measured}
    return dict(sorted({**kept, **measured}.items()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit_directory", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    xml_files = sorted(args.junit_directory.rglob("*.xml"))
    if not xml_files:
        parser.error(f"no XML files found under {args.junit_directory}")
    output = root / DEFAULT_DURATIONS_PATH
    previous = load_durations(output) if output.is_file() else {}
    measured = durations_from_junit(xml_files, root)
    durations = refreshed_durations(measured, previous, root)
    output.write_text(json.dumps(durations, indent=2) + "\n", encoding="utf-8")
    print(
        f"wrote {len(durations)} test-file durations ({len(measured)} measured) "
        f"from {len(xml_files)} XML files"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
