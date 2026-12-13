"""MODEL-655: the table "The rules by id" in docs/design/proof-of-a-value.md is held to the code.

The code of the check (``decision/proof.py`` and ``decision/page_lines.py``) cites a rule by its
id. Every id it cites has a row in the table, and every row's id is cited in the code, but for
the rules that the tests hold (``ALLOWED``), each cited in the test that holds it.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "design" / "proof-of-a-value.md"
CODE = (ROOT / "decision" / "proof.py", ROOT / "decision" / "page_lines.py")
#: A rule id as the code and the table write it: a letter from A to G and a number.
RULE_ID = re.compile(r"(?<![\w-])([A-G][0-9]{1,2})(?![\w-])")
#: Rows the code does not cite, each with the test that holds the rule, and why.
ALLOWED = {
    "B7": ("tests/test_proof_corpus.py", "step corpus: the first corpus file and its test"),
    "C0": ("tests/test_proof_corpus.py", "step corpus: the second corpus file and its test"),
    "B13": ("tests/test_proof_rules.py", "step tests: the insertion test"),
    "C7": ("tests/test_proof_rules.py", "step tests: the insertion test's wider reach"),
}


def _rows() -> dict[str, str]:
    """The table's rows: by id, the step."""
    text = DOC.read_text(encoding="utf-8")
    start = text.index("### The rules by id")
    section = text[start:text.index("\n### ", start + 1)]
    rows = re.findall(r"^\| ([A-Z][0-9]+) \| ([^|]+) \|", section, re.M)
    ids = [row_id for row_id, _ in rows]
    assert len(ids) == len(set(ids)), "an id has two rows"
    return {row_id: step.strip() for row_id, step in rows}


def _cited(*paths: Path) -> set[str]:
    return {m for path in paths for m in RULE_ID.findall(path.read_text(encoding="utf-8"))}


def test_the_table_is_read() -> None:
    rows = _rows()
    assert len(rows) > 60 and {"A4", "D25", "G6"} <= set(rows)


def test_every_id_the_code_cites_has_a_row() -> None:
    assert sorted(_cited(*CODE) - set(_rows())) == []


def test_every_row_is_cited_in_the_code_or_held_by_a_named_test() -> None:
    rows, cited = _rows(), _cited(*CODE)
    assert sorted(set(rows) - cited - set(ALLOWED)) == []
    for row_id, (test, why) in ALLOWED.items():
        assert row_id in rows, row_id
        assert row_id not in cited, f"{row_id} is cited in the code: take it off the list"
        assert rows[row_id] in ("corpus", "tests"), (row_id, why)
        assert row_id in _cited(ROOT / test), (row_id, test)
