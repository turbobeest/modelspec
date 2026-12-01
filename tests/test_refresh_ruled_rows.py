"""The weekly refresh never rewrites an owner-ruled row (MODEL-478).

A row that carries ``derivation.owner_ruling`` must cite the copy its ruling read
(``decision.board_ruling.row_problem``). While the board shows the ruled value the refresh
leaves the row byte for byte; a board that shows another value, or none, is reported for a
new ruling and the row is still not rewritten. Rows without a ruling refresh as before.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from scripts import refresh_leaderboards as refresh
from tests.test_leaderboard_refresh import (
    FIXTURES,
    _finance_repo,
    _finance_row,
    _replay_finbenchmark,
    evidence,
)

pytestmark = pytest.mark.usefixtures("terms_register_present")

URL = "https://example.test/leaderboard.json"


def _ruled(row: dict, value: object, state: str = "known") -> dict:
    ruled = dict(row)
    ruled["derivation"] = {"owner_ruling": {
        "subject": "lab/model", "facet": row["benchmark_id"], "epoch": "e1",
        "value": value, "state": state, "ruled_by": "owner", "ruled_at": "2026-09-20",
        "ticket": "MODEL-1", "source_ids": ["fixture-source"], "resolves": [],
        "basis": "synthetic",
    }}
    return ruled


def _board(body: bytes | None = None):
    return refresh.json_board(
        key="fixture", source_id="fixture-source", benchmark_ids={"fixture_benchmark"},
        source_url=URL, body=body or (FIXTURES / "board.json").read_bytes(),
        observed_at="2026-09-25", value_field="score",
    )


def _plan(rows):
    kept: list = []
    observations, failures, marks = refresh._plan_observations(
        "lab/model", "models/lab/model.md", rows, _board(), ruled_kept=kept)
    return observations, failures, marks, kept


def test_equal_board_value_keeps_the_ruled_row_and_observes_nothing() -> None:
    row = _ruled(evidence("Stable Model", 72.0), 72.0)
    observations, failures, marks, kept = _plan([row])
    assert (observations, failures, marks) == ([], [], [])
    assert kept == [row]


def test_different_board_value_is_reported_not_rewritten() -> None:
    row = _ruled(evidence("Changed Model", 80.0), 80.0)
    observations, failures, marks, kept = _plan([row])
    assert observations == [] and marks == [] and kept == []
    assert [(f.model_id, f.benchmark, f.reason) for f in failures] == [
        ("lab/model", "fixture_benchmark", refresh.RULED_ROW_DIFFERS)
    ]
    assert refresh._skip_class(failures[0].reason) == "owner-ruling"


@pytest.mark.parametrize("ruled", [
    pytest.param(71.0, id="ruling-differs-from-stored-score"),
    pytest.param(None, id="no-ruled-number"),
    pytest.param("72.0", id="ruled-value-not-a-number"),
    pytest.param(True, id="ruled-value-boolean"),
])
def test_a_ruling_the_board_value_does_not_equal_is_reported(ruled: object) -> None:
    observations, failures, _marks, kept = _plan([_ruled(evidence("Stable Model", 72.0), ruled)])
    assert observations == [] and kept == []
    assert [f.reason for f in failures] == [refresh.RULED_ROW_DIFFERS]


def test_a_value_within_reread_tolerance_is_still_a_changed_value() -> None:
    # 72.04 agrees with 72.0 at one decimal for a reread; a ruling fixed 72.0 exactly.
    body = json.dumps({"source_url": URL, "observed_at": "2026-09-25", "rows": [
        {"model": "Stable Model", "score": 72.04, "observed_at": "2026-09-25"}]}).encode()
    kept: list = []
    observations, failures, _marks = refresh._plan_observations(
        "lab/model", "models/lab/model.md", [_ruled(evidence("Stable Model", 72.0), 72.0)],
        _board(body), ruled_kept=kept)
    assert observations == [] and kept == []
    assert [f.reason for f in failures] == [refresh.RULED_ROW_DIFFERS]


def test_an_empty_cell_on_a_ruled_row_is_reported_not_marked() -> None:
    body = json.dumps({"source_url": URL, "observed_at": "2026-09-25", "rows": [
        {"model": "Stable Model", "score": None, "observed_at": "2026-09-25"}]}).encode()
    kept: list = []
    observations, failures, marks = refresh._plan_observations(
        "lab/model", "models/lab/model.md", [_ruled(evidence("Stable Model", 72.0), 72.0)],
        _board(body), ruled_kept=kept)
    assert observations == [] and marks == [] and kept == []
    assert [f.reason for f in failures] == [refresh.RULED_ROW_EMPTY]


def test_rows_without_a_ruling_refresh_as_before() -> None:
    rows = [evidence("Changed Model", 80.0), evidence("Stable Model", 72.0)]
    # A derivation block without owner_ruling is not a ruling.
    rows[1]["derivation"] = {"cited_change": {"epoch": "e1"}}
    observations, failures, _marks, kept = _plan(rows)
    assert failures == [] and kept == []
    assert [(o.model, o.old_value, o.new_value) for o in observations] == [
        ("Changed Model", 80.0, 81.5), ("Stable Model", 72.0, 72.0)]


_RULING_YAML = """    derivation:
      owner_ruling:
        subject: openai/gpt-5-4
        facet: finance_benchmark_v2
        epoch: e1
        value: {value}
        state: known
        ruled_by: owner
        ruled_at: '2026-09-20'
        ticket: MODEL-1
        source_ids:
        - model-192-finance-benchmark-v2
        resolves: []
        basis: synthetic
"""


def _rule_finance_row(card: Path, stored: str, ruled: str) -> None:
    text = card.read_text(encoding="utf-8")
    anchor = "    model_id_as_evaluated: openai/gpt-5.4\n    score: 63.0137\n"
    assert text.count(anchor) == 1
    text = text.replace(anchor, anchor.replace("63.0137", stored)
                        + _RULING_YAML.format(value=ruled))
    card.write_text(text, encoding="utf-8")


def test_run_leaves_a_ruled_row_byte_identical_and_refreshes_the_rest(
    monkeypatch, tmp_path: Path,
) -> None:
    root = _finance_repo(tmp_path)
    card = root / "models" / "openai" / "gpt-5-4.md"
    _rule_finance_row(card, "63.0137", "63.0137")
    before = card.read_bytes()
    _replay_finbenchmark(monkeypatch)

    report = refresh.run(observed_at="2026-09-29", dry_run=False, root=root,
                         source_cache=tmp_path / "copies")

    assert card.read_bytes() == before
    assert report.ruled_kept == [("openai/gpt-5-4", refresh.evidence_key(_finance_row(card)))]
    assert report.boards["finbenchmark"]["models_reconfirmed"] == 7
    assert report.changes == []
    assert not [f for f in report.failures if f.source == refresh.FINBENCH_URL]
    assert not [f for f in report.left_stale if f.model_id == "openai/gpt-5-4"]
    for other in (root / "models").glob("*/*.md"):
        if other != card:
            assert str(_finance_row(other)["observed_at"]) == "2026-09-29"
    assert "Owner-ruled rows left as ruled: 1" in refresh.render_report(report)


def test_run_reports_a_ruled_row_whose_board_value_changed(monkeypatch, tmp_path: Path) -> None:
    root = _finance_repo(tmp_path)
    card = root / "models" / "openai" / "gpt-5-4.md"
    _rule_finance_row(card, "61.6438", "61.6438")
    before = card.read_bytes()
    _replay_finbenchmark(monkeypatch)

    report = refresh.run(observed_at="2026-09-29", dry_run=False, root=root,
                         source_cache=tmp_path / "copies")

    assert card.read_bytes() == before
    assert report.changes == [] and report.ruled_kept == []
    assert [(f.model_id, f.reason) for f in report.failures
            if f.source == refresh.FINBENCH_URL] == [
        ("openai/gpt-5-4", refresh.RULED_ROW_DIFFERS)]
    assert report.boards["finbenchmark"]["models_reconfirmed"] == 7


def test_an_unruled_twin_with_the_ruled_rows_evidence_key_is_refused() -> None:
    # The card writer finds a row by its evidence key; a twin without a ruling must not
    # lead it to the ruled row.
    ruled = _ruled(evidence("Changed Model", 80.0), 80.0)
    twin = evidence("Changed Model", 80.0)
    observations, failures, marks, kept = _plan([ruled, twin])
    assert observations == [] and marks == [] and kept == []
    assert sorted(f.reason for f in failures) == sorted(
        [refresh.RULED_ROW_DIFFERS, refresh.RULED_ROW_TWIN])


def test_a_distinguishable_unruled_twin_still_refreshes_and_the_lookup_skips_the_ruled_row(
) -> None:
    ruled = _ruled(evidence("Changed Model", 80.0), 80.0)
    other = "https://example.test/other.json"
    twin = {**evidence("Changed Model", 80.0), "source_url": other}
    # The board answers for both card URLs, so both rows are planned against it.
    board = dataclasses.replace(_board(), card_urls=frozenset({URL, other}))
    observations, failures, _marks = refresh._plan_observations(
        "lab/model", "models/lab/model.md", [ruled, twin], board, ruled_kept=[])
    assert [f.reason for f in failures] == [refresh.RULED_ROW_DIFFERS]
    assert [(o.model, o.old_value, o.new_value) for o in observations] == [
        ("Changed Model", 80.0, 81.5)]
    found = refresh._unruled_row([ruled, twin], "fixture_benchmark", "Changed Model", 80.0)
    assert found is twin


ARENA_DATASET = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"


def _arena_board(tmp_path: Path, rating: float):
    url = (f"{ARENA_DATASET}/resolve/0123456789abcdef0123456789abcdef01234567/"
           "text/latest-00000-of-00001.parquet")
    projection = refresh.readers.document(
        [{"model_name": "Example Model", "rating": rating,
          "leaderboard_publish_date": "2026-11-01"}],
        url=url, page_ref="sha256:" + "b" * 64, read_date="2026-11-11", note="test",
    )
    return refresh._reading_from_projection(
        key="arena:text", source_id="arena-source", benchmarks=("arena_elo_overall",),
        source_url=url, projected=projection, observed_at="2026-11-11",
        value_field="rating", store=refresh.CopyStore(tmp_path / "copies"),
        card_urls=(ARENA_DATASET,),
    )


def _arena_row(score: float) -> dict:
    return {"benchmark_id": "arena_elo_overall", "model_id_as_evaluated": "Example Model",
            "score": score, "unit": "elo", "source_url": ARENA_DATASET}


@pytest.mark.parametrize(("rating", "kept_expected"), [
    pytest.param(1234.567, True, id="rounds-to-the-ruled-two-decimals"),
    pytest.param(1234.58, False, id="one-hundredth-higher"),
    pytest.param(1234.56, False, id="one-hundredth-lower"),
])
def test_an_arena_ruled_row_is_kept_only_at_the_value_a_refresh_would_store(
    tmp_path: Path, rating: float, kept_expected: bool,
) -> None:
    row = _ruled(_arena_row(1234.57), 1234.57)
    kept: list = []
    observations, failures, marks = refresh._plan_observations(
        "lab/model", "models/lab/model.md", [row], _arena_board(tmp_path, rating),
        ruled_kept=kept)
    assert observations == [] and marks == []
    if kept_expected:
        assert kept == [row] and failures == []
    else:
        assert kept == [] and [f.reason for f in failures] == [refresh.RULED_ROW_DIFFERS]


def test_a_blocked_arena_revision_gate_still_reports_a_changed_ruled_row(
    monkeypatch, tmp_path: Path,
) -> None:
    from tests import test_arena_revision as arena

    root = tmp_path / "repo"
    premier, other = arena._catalogue(root, cited="aaaaaaaaaaaa")
    text = premier.read_text(encoding="utf-8")
    anchor = "    id: lab/premier#old\n"
    premier.write_text(text.replace(anchor, anchor + """    derivation:
      owner_ruling:
        subject: lab/premier
        facet: arena_elo_overall
        epoch: e1
        value: 1100.0
        state: known
        ruled_by: owner
        ruled_at: '2026-11-01'
        ticket: MODEL-1
        source_ids: [model-160-arena-text]
        resolves: []
        basis: synthetic
"""), encoding="utf-8")
    before = premier.read_bytes()

    report = arena._refresh_catalogue(monkeypatch, root, tmp_path / "copies", latest=True)

    assert premier.read_bytes() == before
    assert any("benchmark_version still names a revision" in f.reason for f in report.failures)
    assert [(f.model_id, f.reason) for f in report.failures
            if f.reason == refresh.RULED_ROW_DIFFERS] == [
        ("lab/premier", refresh.RULED_ROW_DIFFERS)]
