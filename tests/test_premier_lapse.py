"""MODEL-670: cited clause-1 scores count, and a removed seat shows why each old clause lapsed."""

import pytest

from scripts import premier_slice1
from tests.snapshot_records import evidence
from tests.test_premier_live import (
    BENCH,
    TODAY,
    add_source,
    catalogue,
    write_card,
    write_yaml,
)

# A synthetic board read from a registered cite-only host: its rows are cited, never verified.
CITE_URL = "https://arena.ai/leaderboard/fixture"
GENERIC = "No current admission clause selects this model."


@pytest.fixture(autouse=True)
def _bare_cards(monkeypatch):
    monkeypatch.setenv("MODELSPEC_ALLOW_INCOMPLETE_CARDS", "1")
    monkeypatch.setattr(premier_slice1, "SKIP_INCOMPLETE_CARDS", False)


def board_id():
    return premier_slice1.SLICE1_BENCHMARK_BOARDS[BENCH]


def cited_row(mid, score, outcome=None, **kwargs):
    return evidence(mid, BENCH, score, source="src-cite-board", source_url=CITE_URL,
                    outcome=outcome, **kwargs)


def cited_catalogue(tmp_path):
    root = catalogue(tmp_path)
    add_source(root, "src-cite-board", CITE_URL)
    return root


def ids(document):
    return [row["model_id"] for row in document["models"]]


def test_a_board_of_only_cited_rows_admits_under_clause_1(tmp_path):
    root = cited_catalogue(tmp_path)
    for number in range(3):
        mid = f"lab/cited-{number}"
        write_card(root, mid, rows=[cited_row(mid, 90 - number)])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert ids(document) == ["lab/cited-0", "lab/cited-1", "lab/cited-2"]
    for row in document["models"]:
        [clause] = row["clauses"]
        assert clause["clause"] == 1 and clause["board"] == board_id()
        assert clause["url"] == CITE_URL


def test_uncited_unverified_rows_still_do_not_admit(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/cited", rows=[cited_row("lab/cited", 80)])
    write_card(root, "lab/verified", rows=[evidence("lab/verified", BENCH, 70)])
    for outcome in (None, "mismatch"):
        mid = f"other/{outcome or 'none'}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 99, outcome=outcome)])
    write_card(root, "other/cited-mismatch",
               rows=[cited_row("other/cited-mismatch", 98, outcome="mismatch")])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert ids(document) == ["lab/cited", "lab/verified"]
    assert document["counts"]["clause_1_cards"] == 2


def removed(tmp_path, root, baseline):
    write_yaml(root / "premier/slice-1.yaml", baseline)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    return {row["model_id"]: row for row in
            premier_slice1.membership_diff(document, baseline)["removed"]}


def clause1(board, rank=3):
    return {"clause": 1, "domain": "software_engineering", "board": board, "rank": rank,
            "score": 50.0, "model_on_board": "x", "url": "https://board.example.org/results",
            "read_date": "2026-08-01"}


def test_a_removed_seat_on_a_board_that_is_not_current_says_so(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/kept", rows=[cited_row("lab/kept", 80)])
    write_card(root, "lab/gone")
    stale_board = "swe-bench-verified-bash"
    assert stale_board != board_id()
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/gone", "clauses": [clause1(stale_board)]},
    ]})
    [clause] = rows["lab/gone"]["clauses"]
    assert clause["now"] == "board not current"
    assert rows["lab/gone"]["reason"] != GENERIC
    assert "board not current" in rows["lab/gone"]["reason"]


def test_a_removed_seat_at_rank_11_shows_its_rank(tmp_path):
    root = cited_catalogue(tmp_path)
    for number in range(11):
        mid = f"lab/model-{number:02}"
        write_card(root, mid, rows=[cited_row(mid, 90 - number)])
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/model-10", "clauses": [clause1(board_id(), rank=10)]},
    ]})
    [clause] = rows["lab/model-10"]["clauses"]
    assert clause["rank"] == 10  # the approved clause stays as it was
    assert clause["now"] == "rank 11 outside the cut"
    assert "rank 11 outside the cut" in rows["lab/model-10"]["reason"]
    assert rows["lab/model-10"]["reason"] != GENERIC


def test_a_reading_older_than_a_year_is_outside_the_window(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/kept", rows=[cited_row("lab/kept", 80)])
    write_card(root, "lab/old", rows=[cited_row("lab/old", 90, day="2025-09-01")])
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/old", "clauses": [clause1(board_id())]},
    ]})
    assert rows["lab/old"]["clauses"][0]["now"] == "outside the window"


def test_clause_2_lapses_name_the_window_or_the_lab(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[cited_row("lab/leader", 80)])
    write_card(root, "lab/older", release="2026-03-01")
    write_card(root, "quiet/new", release="2026-09-20")
    note = {"clause": 2, "release_date": "2026-09-20", "lab": "quiet", "note": "old"}
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/older", "clauses": [{**note, "lab": "lab"}]},
        {"model_id": "quiet/new", "clauses": [note]},
    ]})
    assert rows["lab/older"]["clauses"][0]["now"] == "outside the window"
    assert rows["quiet/new"]["clauses"][0]["now"] == "lab no longer qualifying"
    assert all(row["reason"] != GENERIC for row in rows.values())


def test_clause_3_lapse_names_unverified_facts(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "shelf/wide", availability={
        name: {"available": True} for name in ("aws_bedrock", "google_vertex_ai", "groq")})
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "shelf/wide", "clauses": [{"clause": 3, "providers": [], "note": "x"}]},
    ]})
    assert rows["shelf/wide"]["clauses"][0]["now"] == "clause-3 facts not verified"


def test_clause_5_lapse_names_a_price_that_is_not_verified(tmp_path):
    from tests.test_premier_live import CITE_PRICE_URL, write_priced_model

    root = cited_catalogue(tmp_path)
    add_source(root, "src-cite", CITE_PRICE_URL)
    write_priced_model(root, "lab/unread-price", source="src-cite")
    write_card(root, "lab/unpriced", rows=[evidence("lab/unpriced", BENCH, 70, day="2025-01-01")])
    budget = {"clause": 5, "class": "frontier-generation", "note": "x"}
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/unread-price", "clauses": [budget]},
        {"model_id": "lab/unpriced", "clauses": [budget]},
    ]})
    assert rows["lab/unread-price"]["clauses"][0]["now"] == "price not verified"
    assert rows["lab/unpriced"]["clauses"][0]["now"] == (
        "not among the cheapest verified, benchmarked candidates in its class")


def test_clause_5_lapse_text_follows_how_the_seat_was_priced(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/kept", rows=[cited_row("lab/kept", 80)])
    for mid in ("lab/was-cited", "lab/was-verified"):
        write_card(root, mid, rows=[evidence(mid, BENCH, 70, day="2025-01-01")])
    cited_note = ("Within the cheapest priced, benchmarked candidates in its class "
                  "(price cited; matches its last verified reading).")
    verified_note = "Within the cheapest verified, benchmarked candidates in its class."
    rows = removed(tmp_path, root, {"models": [
        {"model_id": "lab/was-cited", "clauses": [{"clause": 5, "note": cited_note}]},
        {"model_id": "lab/was-verified", "clauses": [{"clause": 5, "note": verified_note}]},
    ]})
    assert rows["lab/was-cited"]["clauses"][0]["now"] == (
        "not among the cheapest priced, benchmarked candidates in its class")
    assert rows["lab/was-verified"]["clauses"][0]["now"] == (
        "not among the cheapest verified, benchmarked candidates in its class")


def test_the_generic_reason_stays_only_when_nothing_specific_is_known(tmp_path):
    root = cited_catalogue(tmp_path)
    write_card(root, "lab/kept", rows=[cited_row("lab/kept", 80)])
    rows = removed(tmp_path, root, {"models": [{"model_id": "lab/bare", "clauses": []}]})
    assert rows["lab/bare"]["reason"] == GENERIC
