"""Live premier proposals use private records and the existing admission clauses."""

import dataclasses
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

from scripts import premier_live, premier_slice1
from scripts.premier_slice1 import rank_board
from tests.snapshot_records import SOURCES, evidence, fact

TODAY = date(2026, 10, 4)
BENCH = "terminal_bench_v4_0"
ARENA_ROOT = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"
ARENA_BENCH = "arena_elo_style_control"


@pytest.fixture(autouse=True)
def _fixtures_are_incomplete_cards(monkeypatch, request):
    """Most fixtures here are bare cards; the MODEL-495 tests opt back in to the gate."""
    if "completeness_gate" not in request.fixturenames:
        monkeypatch.setenv("MODELSPEC_ALLOW_INCOMPLETE_CARDS", "1")
        monkeypatch.setattr(premier_slice1, "SKIP_INCOMPLETE_CARDS", False)


def write_yaml(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, sort_keys=False))


def write_card(root, model_id, *, release="2026-01-01", rows=(), status="active", facts=(),
               availability=None):
    path = root / "models" / f"{model_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "model_id": model_id, "display_name": model_id, "provider": model_id.split("/")[0],
        "model_type": "llm-chat", "release_date": release, "status": status,
        "licensing": {"open_weights": False},
        "facts": [fact("model", model_id, "model.weights_openness", "closed_weights"), *facts],
        "benchmarks": {"evidence": list(rows)},
    }
    if availability:
        payload = {
            **{key: value for key, value in payload.items() if key != "benchmarks"},
            "availability": availability,
            "benchmarks": payload["benchmarks"],
        }
    path.write_text("---\n" + yaml.safe_dump(payload, sort_keys=False) + "---\nFixture.\n")
    return path


def write_benchmark(root, bench_id, *, domain="software_engineering", direction="higher_is_better"):
    path = root / "benchmarks" / f"{bench_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + yaml.safe_dump({
        "id": bench_id, "domains": [{"id": domain, "directness": "direct"}],
        "metric": {"unit": "percent", "min_score": 0, "max_score": 100, "direction": direction},
    }) + "---\nFixture board.\n")


def catalogue(tmp_path):
    root = tmp_path / "data"
    write_yaml(root / "registry/sources.yaml", {
        "schema_version": 1, "sources": [{"id": k, "url": v} for k, v in SOURCES.items()],
    })
    (root / "verification").mkdir()
    (root / "verification/log.jsonl").write_text("")
    write_yaml(root / "premier/inputs/slice-2.yaml", {
        "budget": {"quota_per_class": 3},
        "widely_offered": {"minimum_major_providers": 3},
        "local": {"max_memory_gb": 24, "candidates": []},
    })
    write_yaml(root / "premier/slice-1.yaml", {"models": []})
    write_benchmark(root, BENCH)
    return root


GUARANTEED_VALUES = {
    "model.class": "text-generator",
    "model.input_modalities": ["text"],
    "model.output_modalities": ["text"],
    "model.context_window": 128000,
    "model.max_output_tokens": 8192,
    "model.weights_openness": "closed_weights",
    "licence.commercial_use": "permitted",
    "licence.user_cap": "unbounded",
    "licence.output_training": "prohibited",
    "licence.fine_tuning": "prohibited",
    "origin.lab_jurisdiction": ["US"],
    "origin.base_lineage": [],
    "origin.weights_hosting": ["US"],
    "model.release_date": "2026-01-01",
    "model.lifecycle": "active",
    "feature.tool_calling": True,
    "feature.structured_output": True,
    "feature.effort_controls": False,
    "feature.batch": False,
    "feature.streaming": True,
}


def major_availability(*names, lab_api=False):
    block = {}
    if lab_api:
        block["primary_provider"] = {
            "api_endpoint": "https://lab.example/v1",
            "model_id_on_platform": "wide",
        }
    for name in names:
        block[name] = {"available": True}
    return block


def guaranteed_facts(model_id, *, source="src-lab-docs"):
    return [
        fact("model", model_id, facet, value, source=source)
        for facet, value in GUARANTEED_VALUES.items()
        if facet != "model.weights_openness"
    ]


def log_guaranteed(root, model_id):
    from decision.model import value_hash

    path = root / "verification/log.jsonl"
    lines = []
    for facet, value in GUARANTEED_VALUES.items():
        lines.append(json.dumps({
            "outcome": "verified",
            "date": "2026-09-20",
            "collector": {"agent": "collector-a", "model_family": "family-a", "method": "read"},
            "verifier": {"agent": "verifier-b", "model_family": "family-b", "method": "re-read"},
            "method": "re-read the cited region",
            "target": {
                "kind": "fact",
                "id": f"{model_id}#{facet}",
                "value_hash": value_hash(value),
            },
        }))
    path.write_text(path.read_text() + "\n".join(lines) + "\n")


def add_source(root, source_id, url):
    path = root / "registry/sources.yaml"
    data = yaml.safe_load(path.read_text())
    data["sources"].append({"id": source_id, "url": url})
    write_yaml(path, data)


def write_clause3_card(root, model_id, *, availability, source="src-lab-docs"):
    write_card(
        root, model_id, availability=availability,
        facts=guaranteed_facts(model_id, source=source),
    )
    log_guaranteed(root, model_id)


def clause_numbers(document, model_id):
    row = next(row for row in document["models"] if row["model_id"] == model_id)
    return {clause["clause"] for clause in row["clauses"]}


def pad_board(root, count=10, *, bench=BENCH, status="sunset", lab="pad", base=1):
    """Extra rows so a named board is long enough for a top 10 to exclude someone."""
    for number in range(count):
        mid = f"{lab}/pad-{number:02d}"
        write_card(
            root, mid, status=status,
            rows=[evidence(mid, bench, base + number)],
        )


def test_live_cli_proposes_recent_lab_release_with_clause_2_and_noop(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90)])
    pad_board(root)
    write_card(root, "lab/new-release", release="2026-09-29")
    output, diff = tmp_path / "proposal.yaml", tmp_path / "diff.json"
    command = [sys.executable, str(Path(premier_slice1.__file__)), "--data-dir", str(root),
               "--as-of", TODAY.isoformat(), "--output", str(output), "--diff", str(diff)]
    before = (root / "premier/slice-1.yaml").read_bytes()
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    changes = json.loads(diff.read_text())
    added = {row["model_id"]: row for row in changes["added"]}
    assert set(added) == {"lab/leader", "lab/new-release"}
    assert [c["clause"] for c in added["lab/new-release"]["clauses"]] == [2]
    assert changes["removed"] == []
    assert changes["changed"] is True
    assert (root / "premier/slice-1.yaml").read_bytes() == before
    (root / "premier/slice-1.yaml").write_bytes(output.read_bytes())
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(diff.read_text()) == {
        "added": [], "removed": [], "changed": False, "completeness_audit": "full",
    }


@pytest.mark.parametrize("flag", ["--output", "--diff"])
def test_live_cli_cannot_overwrite_the_reviewed_input(tmp_path, flag):
    root = catalogue(tmp_path)
    target = root / "premier/slice-1.yaml"
    before = target.read_bytes()
    result = subprocess.run([
        sys.executable, str(Path(premier_slice1.__file__)), "--data-dir", str(root),
        flag, str(target),
    ], capture_output=True, text=True)
    assert result.returncode == 2
    assert target.read_bytes() == before


def test_live_score_change_moves_a_seat_and_keeps_cutoff_ties(tmp_path):
    root = catalogue(tmp_path)
    for number in range(11):
        mid = f"lab/model-{number:02}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 90 - number)])
    before = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert len(before["models"]) == 10
    write_card(root, "lab/model-10", rows=[evidence("lab/model-10", BENCH, 95)])
    after = premier_slice1.build(data_dir=root, as_of=TODAY)
    changes = premier_slice1.membership_diff(after, before)
    assert [r["model_id"] for r in changes["added"]] == ["lab/model-10"]
    assert [r["model_id"] for r in changes["removed"]] == ["lab/model-09"]
    assert changes["added"][0]["clauses"][0]["clause"] == 1
    write_card(root, "lab/model-09", rows=[evidence("lab/model-09", BENCH, 82)])
    tied = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert len(tied["models"]) == 11


@pytest.mark.parametrize("bad", [
    {"outcome": None}, {"outcome": "mismatch"}, {"day": "2025-10-03"},
    {"day": "2026-10-05"}, {"source": "unregistered"},
    {"source_url": "https://zap" "ier.com/x"},
])
def test_live_ignores_unverified_stale_future_or_excluded_scores(tmp_path, bad):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 80)])
    pad_board(root)
    write_card(root, "other/unqualified", rows=[
        evidence("other/unqualified", BENCH, 99, **bad),
    ])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == ["lab/leader"]


def test_live_retires_models_and_preserves_only_explicit_reviewer_additions(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/retired", status="sunset", rows=[
        evidence("lab/retired", BENCH, 90),
    ])
    write_card(root, "lab/reviewed")
    write_card(root, "lab/packet")
    baseline = {"models": [
        {"model_id": "lab/reviewed", "clauses": [{"clause": 4, "reason": "Reviewer addition. Jamie added it."}]},
        {"model_id": "lab/packet", "clauses": [
            {"clause": 4, "reason": "Admission packet for human review"},
        ]},
        {"model_id": "lab/retired", "clauses": [{"clause": 1}]},
    ]}
    write_yaml(root / "premier/slice-1.yaml", baseline)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == ["lab/reviewed"]
    changes = premier_slice1.membership_diff(document, baseline)
    assert [row["model_id"] for row in changes["removed"]] == ["lab/packet", "lab/retired"]
    assert all(row["clauses"] and row["reason"] for row in changes["removed"])


def test_recent_release_qualifies_through_a_retired_labs_past_year_leader(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/old-leader", status="sunset", rows=[
        evidence("lab/old-leader", BENCH, 90),
    ])
    pad_board(root)
    write_card(root, "lab/new-release", release="2026-09-29")
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == ["lab/new-release"]
    assert [clause["clause"] for clause in document["models"][0]["clauses"]] == [2]


def test_unregistered_offering_tier_cannot_block_other_admission_clauses(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90)])
    pad_board(root)
    write_card(root, "lab/new-release", release="2026-09-29")
    write_yaml(root / "offerings/sambanova/lab/leader.yaml", [{
        "model": "lab/leader", "provider": "sambanova", "region": "global",
        "tier": "Tier0", "facts": [],
    }])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert {row["model_id"] for row in document["models"]} == {"lab/leader", "lab/new-release"}


def test_live_uses_current_verified_prices_for_budget_seats(tmp_path):
    root = catalogue(tmp_path)
    for number in range(14):
        mid = f"lab/model-{number:02}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 90 - number)])
        oid = f"sambanova/{mid}/global/standard"
        write_yaml(root / "offerings/sambanova" / f"{mid}.yaml", [{
            "model": mid, "provider": "sambanova", "region": "global", "tier": "standard",
            "facts": [fact("offering", oid, f"offering.price.{kind}", float(number + 1))
                      for kind in ("input", "output")],
        }])
    before = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert "lab/model-13" not in {row["model_id"] for row in before["models"]}
    mid = "lab/model-13"
    oid = f"sambanova/{mid}/global/standard"
    path = root / "offerings/sambanova" / f"{mid}.yaml"
    offers = yaml.safe_load(path.read_text())
    offers[0]["facts"] = [fact("offering", oid, f"offering.price.{kind}", 0.01)
                          for kind in ("input", "output")]
    write_yaml(path, offers)
    after = premier_slice1.build(data_dir=root, as_of=TODAY)
    added = premier_slice1.membership_diff(after, before)["added"]
    assert [row["model_id"] for row in added] == [mid]
    assert [clause["clause"] for clause in added[0]["clauses"]] == [5]


def test_budget_clause_does_not_add_the_frontier_one_year_cutoff(tmp_path):
    root = catalogue(tmp_path)
    mid = "lab/budget-model"
    write_card(root, mid, rows=[evidence(mid, BENCH, 80, day="2025-01-01")])
    oid = f"sambanova/{mid}/global/standard"
    write_yaml(root / "offerings/sambanova" / f"{mid}.yaml", [{
        "model": mid, "provider": "sambanova", "region": "global", "tier": "standard",
        "facts": [fact("offering", oid, f"offering.price.{kind}", 0.1)
                  for kind in ("input", "output")],
    }])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == [mid]
    assert [clause["clause"] for clause in document["models"][0]["clauses"]] == [5]


def test_live_board_respects_direction_versions_and_model_identity(tmp_path):
    root = catalogue(tmp_path)
    benchmark = root / "benchmarks" / f"{BENCH}.md"
    benchmark.write_text(benchmark.read_text().replace("higher_is_better", "lower_is_better"))
    for number in range(11):
        mid = f"lab/model-{number:02}"
        write_card(root, mid, rows=[evidence(mid, BENCH, number + 1)])
    # Same slug, different model, different recorded version: one named board.
    row = evidence("other/model-00", BENCH, 0)
    row["benchmark_version"] = "2.0"
    write_card(root, "other/model-00", rows=[row])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    ids = {row["model_id"] for row in document["models"]}
    assert "other/model-00" in ids and "lab/model-00" in ids
    assert "lab/model-09" not in ids and "lab/model-10" not in ids
    assert len(ids) == 10
    boards = {
        clause["board"]
        for row in document["models"]
        for clause in row["clauses"]
        if clause["clause"] == 1
    }
    assert boards == {"terminal-bench-4.0"}


def test_live_vision_domain_keeps_the_existing_vision_quota(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, "arena_sc_vision")
    write_card(
        root, "lab/vision-leader",
        rows=[evidence("lab/vision-leader", "arena_sc_vision", 90)],
    )
    pad_board(root, bench="arena_sc_vision")
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["models"][0]["slice1_group"] == "vision"
    assert document["models"][0]["clauses"][0]["domain"] == "vision"
    assert document["models"][0]["clauses"][0]["board"] == "arena-vision"


def _rows(board_id, count, *, score_of):
    return {
        "id": board_id,
        "domain": "software-engineering",
        "url": "https://board.example.org/results",
        "rows": [
            {
                "name": f"model-{number:02d}",
                "model_id": f"lab/model-{number:02d}",
                "score": score_of(number),
                "date": "2026-08-01",
                "org": "lab",
            }
            for number in range(count)
        ],
    }


def test_board_shorter_than_the_top_10_admits_nobody(monkeypatch):
    monkeypatch.setattr(premier_slice1, "STRICT_BOARD_ROWS", True)
    ranked = rank_board(_rows("terminal-bench-4.0", 10, score_of=lambda n: 100 - n))
    assert len(ranked) == 10
    assert [row["top10"] for row in ranked] == [False] * 10
    approved = rank_board(
        _rows("mteb-eng-v2-rerank", 2, score_of=lambda n: 50 - n),
        minimum_rows=premier_slice1.APPROVED_LINEUP_MINIMUM_ROWS,
    )
    assert [row["top10"] for row in approved] == [True, True]


def test_five_row_board_admits_its_five_by_default():
    ranked = rank_board(_rows("terminal-bench-4.0", 5, score_of=lambda n: 100 - n))
    assert len(ranked) == 5
    assert [row["top10"] for row in ranked] == [True] * 5


def test_live_five_row_board_selects_its_five_by_default(tmp_path):
    root = catalogue(tmp_path)
    for number in range(5):
        mid = f"lab/model-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 100 - number)])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == [
        f"lab/model-{number:02d}" for number in range(5)
    ]
    assert document["counts"]["clause_1_cards"] == 5


def test_eleven_rows_keep_the_top_10_and_a_tie_at_the_cutoff():
    ranked = rank_board(_rows("terminal-bench-4.0", 11, score_of=lambda n: 100 - n))
    assert [row["top10"] for row in ranked] == [True] * 10 + [False]
    tied = _rows("terminal-bench-4.0", 11, score_of=lambda n: 80 if n >= 9 else 100 - n)
    ranked = rank_board(tied)
    assert sum(row["top10"] for row in ranked) == 11


def test_unmapped_benchmark_does_not_open_a_board(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, "side-quest")
    for number in range(11):
        mid = f"lab/side-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, "side-quest", 100 - number)])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["models"] == []
    assert document["counts"]["clause_1_cards"] == 0


def test_named_board_with_ten_rows_selects_nobody(tmp_path, monkeypatch):
    monkeypatch.setattr(premier_slice1, "STRICT_BOARD_ROWS", True)
    root = catalogue(tmp_path)
    for number in range(10):
        mid = f"lab/model-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 100 - number)])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["models"] == []
    assert document["counts"]["clause_1_cards"] == 0


def test_mapped_boards_are_the_named_slice1_set():
    named = {board["id"] for board in premier_slice1.leaderboards()}
    mapped = set(premier_slice1.SLICE1_BENCHMARK_BOARDS.values()) | {
        "epoch-swe-bench-verified",
        "swe-bench-verified-bash",
    }
    assert mapped <= named
    assert named - mapped == {"matharena-expected", "mteb-multilingual-v2-rerank"}
    assert premier_slice1.slice1_board_id(
        "swe_bench_verified",
        source_url="https://epoch.ai/benchmarks/swe-bench-verified",
    ) == "epoch-swe-bench-verified"
    assert premier_slice1.slice1_board_id(
        "swe_bench_verified",
        source_url="https://www.swebench.com/verified",
        harness="unregistered",
        version="SWE-bench Verified, bash-only (mini-SWE-agent), official leaderboard",
    ) == "swe-bench-verified-bash"
    assert premier_slice1.slice1_board_id(
        "swe_bench_verified",
        source_url="https://www.swebench.com/verified",
        harness="unregistered",
    ) is None
    assert premier_slice1.slice1_board_id(
        "swe_bench_verified",
        source_url="https://www.anthropic.com/news",
    ) is None
    assert premier_slice1.slice1_board_id("aime_2026") is None


def test_card_recorded_providers_satisfy_clause_3(tmp_path):
    root = catalogue(tmp_path)
    write_clause3_card(root, "shelf/wide-model", availability=major_availability(
        "aws_bedrock", "google_vertex_ai", lab_api=True,
    ))
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert clause_numbers(document, "shelf/wide-model") == {3}


def test_lab_api_switch_drops_a_card_that_reaches_three_only_through_it(tmp_path, monkeypatch):
    root = catalogue(tmp_path)
    write_clause3_card(root, "shelf/wide-model", availability=major_availability(
        "aws_bedrock", "google_vertex_ai", lab_api=True,
    ))
    monkeypatch.setattr(premier_live, "COUNT_LAB_API", False)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["models"] == []
    assert document["counts"]["clause_3_pool"] == 0


def test_an_offering_fills_out_the_card_providers(tmp_path):
    root = catalogue(tmp_path)
    mid = "shelf/wide-model"
    write_clause3_card(root, mid, availability=major_availability(
        "aws_bedrock", "google_vertex_ai",
    ))
    write_yaml(root / "offerings/sambanova/shelf/wide-model.yaml", [{
        "model": mid, "provider": "sambanova", "region": "global", "tier": "standard",
        "facts": [],
    }])
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert clause_numbers(document, mid) == {3}


def test_cite_only_guaranteed_facts_follow_the_approved_switch(tmp_path, monkeypatch):
    root = catalogue(tmp_path)
    add_source(root, "src-cite", "https://www.anthropic.com/docs/models")
    mid = "shelf/cited-model"
    write_clause3_card(
        root, mid, source="src-cite",
        availability=major_availability("aws_bedrock", "google_vertex_ai", "groq"),
    )
    admitted = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert clause_numbers(admitted, mid) == {3}
    monkeypatch.setattr(premier_live, "CITE_ONLY_FACTS_COUNT_AS_VERIFIED", False)
    refused = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert refused["models"] == []
    assert refused["counts"]["clause_3_pool"] == 0


def test_snapshot_cited_fact_without_log_verification_does_not_count(tmp_path):
    root = catalogue(tmp_path)
    add_source(root, "src-cite", "https://www.anthropic.com/docs/models")
    mid = "shelf/unlogged-cited"
    write_card(
        root, mid,
        availability=major_availability("aws_bedrock", "google_vertex_ai", "groq"),
        facts=guaranteed_facts(mid, source="src-cite"),
    )
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["models"] == []
    assert document["counts"]["clause_3_pool"] == 0


# MODEL-673: clause 5 counts a cited price whose last verified log reading has the same value.
CITE_PRICE_URL = "https://www.anthropic.com/docs/models"
PRICES = {"input": 0.25, "output": 1.0}


def write_priced_model(root, mid, *, source="src-lab-docs", prices=PRICES):
    """A benchmarked card with one offering whose two price facts cite ``source``. Its reading
    is older than a year, so only clause 5 can admit it."""
    write_card(root, mid, rows=[evidence(mid, BENCH, 80, day="2025-01-01")])
    oid = f"sambanova/{mid}/global/standard"
    cited = source != "src-lab-docs"
    write_yaml(root / "offerings/sambanova" / f"{mid}.yaml", [{
        "model": mid, "provider": "sambanova", "region": "global", "tier": "standard",
        "facts": [fact("offering", oid, f"offering.price.{kind}", value, source=source,
                       outcome=None if cited else "verified")
                  for kind, value in prices.items()],
    }])
    return oid


def log_price(root, oid, kind, value, *, day="2026-09-21", outcome="verified"):
    from tests.snapshot_records import verification

    row = verification("fact", f"{oid}#offering.price.{kind}", outcome, day, value=value)
    path = root / "verification/log.jsonl"
    path.write_text(path.read_text() + json.dumps(row) + "\n")


def cited_price_catalogue(tmp_path):
    root = catalogue(tmp_path)
    add_source(root, "src-cite", CITE_PRICE_URL)
    return root


def budget_rows(root):
    return premier_live.load_inputs(root, TODAY)["budget_candidates"]


@pytest.mark.parametrize("logged", [PRICES, {"input": 0.25, "output": 1}])
def test_cited_price_matching_its_last_verified_reading_counts_for_clause_5(tmp_path, logged):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/cited-price"
    oid = write_priced_model(root, mid, source="src-cite")
    for kind, value in logged.items():  # an integer and a float of one value match
        log_price(root, oid, kind, value)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == [mid]
    [clause] = document["models"][0]["clauses"]
    assert clause["clause"] == 5
    assert clause["read_date"] == "2026-09-21"
    [row] = budget_rows(root)
    assert row["prices_verified"] is False and row["prices_cited"] is True


@pytest.mark.parametrize("outcome", [None, "mismatch"])
def test_cited_price_without_a_verified_log_reading_does_not_count(tmp_path, outcome):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/unread-price"
    oid = write_priced_model(root, mid, source="src-cite")
    if outcome:
        for kind, value in PRICES.items():
            log_price(root, oid, kind, value, outcome=outcome)
    assert budget_rows(root) == []
    assert premier_slice1.build(data_dir=root, as_of=TODAY)["models"] == []


@pytest.mark.parametrize("readings,counts", [
    ([{"input": 0.25, "output": 2.0}], False),
    ([PRICES, {"input": 0.3, "output": 1.0}], False),
    ([{"input": 0.3, "output": 1.0}, PRICES], True),
])
def test_cited_price_counts_only_when_the_latest_verified_reading_matches(
        tmp_path, readings, counts):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/reread-price"
    oid = write_priced_model(root, mid, source="src-cite")
    for day, reading in zip(("2026-09-10", "2026-09-21"), readings, strict=False):
        for kind, value in reading.items():
            log_price(root, oid, kind, value, day=day)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert [row["model_id"] for row in document["models"]] == ([mid] if counts else [])


def test_cited_prices_never_count_with_the_switch_off(tmp_path, monkeypatch):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/cited-price"
    oid = write_priced_model(root, mid, source="src-cite")
    for kind, value in PRICES.items():
        log_price(root, oid, kind, value)
    monkeypatch.setattr(premier_live, "CITE_ONLY_PRICES_COUNT_AS_VERIFIED", False)
    assert budget_rows(root) == []
    assert premier_slice1.build(data_dir=root, as_of=TODAY)["models"] == []


def test_a_verified_uncited_price_counts_as_before(tmp_path, monkeypatch):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/verified-price"
    write_priced_model(root, mid)
    for switch in (True, False):
        monkeypatch.setattr(premier_live, "CITE_ONLY_PRICES_COUNT_AS_VERIFIED", switch)
        [row] = budget_rows(root)
        assert row["prices_verified"] is True and "prices_cited" not in row
        assert row["read_date"] == "2026-09-20"
        document = premier_slice1.build(data_dir=root, as_of=TODAY)
        assert clause_numbers(document, mid) == {5}


@pytest.mark.parametrize("outcome", ["mismatch", "unreachable"])
@pytest.mark.parametrize("spelled", [1.0, 1], ids=["same-spelling", "equal-number"])
def test_a_later_verdict_on_the_same_value_revokes_a_cited_price(tmp_path, outcome, spelled):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/revoked-price"
    oid = write_priced_model(root, mid, source="src-cite")
    for kind, value in PRICES.items():
        log_price(root, oid, kind, value, day="2026-09-10")
    log_price(root, oid, "output", spelled, day="2026-09-21", outcome=outcome)
    assert budget_rows(root) == []
    assert premier_slice1.build(data_dir=root, as_of=TODAY)["models"] == []


@pytest.mark.parametrize("order,counts", [((PRICES, {"input": 0.3, "output": 1.0}), False),
                                          (({"input": 0.3, "output": 1.0}, PRICES), True)])
def test_same_date_readings_resolve_by_line_order(tmp_path, order, counts):
    root = cited_price_catalogue(tmp_path)
    mid = "lab/same-day-price"
    oid = write_priced_model(root, mid, source="src-cite")
    for reading in order:
        for kind, value in reading.items():
            log_price(root, oid, kind, value, day="2026-09-21")
    assert [row["model_id"] for row in budget_rows(root)] == ([mid] if counts else [])


def _log_rows(*readings):
    from tests.snapshot_records import verification

    return {("fact", "x#offering.price.input"): [
        (day, line, verification("fact", "x#offering.price.input", outcome, day, value=value))
        for line, (day, value, outcome) in enumerate(readings, 1)
    ]}


def test_price_spellings_treat_equal_numbers_as_one_value():
    from decision.model import value_hash

    spell = premier_live.price_spellings
    assert spell(2.0) == spell(2) == {value_hash(2), value_hash(2.0)}
    assert spell(0) == spell(-0.0) == spell(0.0) == {
        value_hash(0), value_hash(0.0), value_hash(-0.0)}
    big = 2 ** 60  # exactly representable as a float, past 2**53
    assert spell(big) == spell(float(big)) == {value_hash(big), value_hash(float(big))}
    assert spell(2 ** 53 + 1) == {value_hash(2 ** 53 + 1)}  # no exactly equal float
    assert spell(0.25) == {value_hash(0.25)}
    assert spell(10 ** 400) == {value_hash(10 ** 400)}


@pytest.mark.parametrize("value", [True, False])
def test_a_boolean_price_never_counts(value):
    assert premier_live.price_spellings(value) == frozenset()
    rows = _log_rows(("2026-09-21", value, "verified"))
    assert premier_live.cited_price_reading("x#offering.price.input", value, rows) is None
    number = int(value)
    rows = _log_rows(("2026-09-21", number, "verified"))
    assert premier_live.cited_price_reading("x#offering.price.input", value, rows) is None


def test_equal_number_readings_revoke_and_admit_as_one_value():
    read = premier_live.cited_price_reading
    fid = "x#offering.price.input"
    assert read(fid, 1.0, _log_rows(("2026-09-10", 1, "verified")))["date"] == "2026-09-10"
    assert read(fid, -0.0, _log_rows(("2026-09-10", 0, "verified"))) is not None
    assert read(fid, 1.0, _log_rows(("2026-09-10", 1.0, "verified"),
                                ("2026-09-21", 1, "mismatch"))) is None
    assert read(fid, 0.0, _log_rows(("2026-09-10", 0.0, "verified"),
                                ("2026-09-21", -0.0, "unreachable"))) is None


def _default_universe_catalogue(tmp_path):
    """Two benchmarked cards in one class, filed the way the default build reads them: the
    verified one dearer, the cited one cheaper with a matching verified reading."""
    from decision.model import value_hash

    from tests.snapshot_records import verification

    root = cited_price_catalogue(tmp_path)
    rows = []
    for mid, source, price in (("lab/dear-verified", "src-lab-docs", 2.0),
                               ("lab/cheap-cited", "src-cite", 0.5)):
        oid = write_priced_model(root, mid, source=source,
                                 prices={"input": price, "output": price})
        row = evidence(mid, BENCH, 80, day="2025-01-01")
        rows.append(verification("evidence", row["id"], value=row["score"]))
        for kind in ("input", "output"):
            rows.append(verification("fact", f"{oid}#offering.price.{kind}", value=price))
    assert value_hash(0.5) != value_hash(2.0)
    path = root / "verification/log.jsonl"
    path.write_text(path.read_text() + "".join(json.dumps(row) + "\n" for row in rows))
    return root


def test_the_default_universe_ranks_a_cited_matching_price_with_the_verified_ones(tmp_path):
    root = _default_universe_catalogue(tmp_path)
    universe = premier_slice1.budget_candidate_universe(premier_slice1.load_cards(root), root)
    by_model = {row["model_id"]: row for row in universe}
    assert by_model["lab/dear-verified"]["prices_verified"] is True
    assert "prices_cited" not in by_model["lab/dear-verified"]
    assert by_model["lab/cheap-cited"]["prices_cited"] is True
    assert by_model["lab/cheap-cited"]["prices_verified"] is False
    [seat] = premier_slice1.select_budget_candidates(universe, quota_per_class=1)
    assert seat["model_id"] == "lab/cheap-cited"


def test_the_default_universe_with_the_switch_off_is_the_approved_one(tmp_path, monkeypatch):
    """Off, no price is labelled cited: the approved rule admits the cited price by its exact
    verified reading and calls it verified, as origin/main did."""
    root = _default_universe_catalogue(tmp_path)
    monkeypatch.setattr(premier_live, "CITE_ONLY_PRICES_COUNT_AS_VERIFIED", False)
    universe = premier_slice1.budget_candidate_universe(premier_slice1.load_cards(root), root)
    assert sorted(row["model_id"] for row in universe) == ["lab/cheap-cited", "lab/dear-verified"]
    assert all(row["prices_verified"] is True and "prices_cited" not in row for row in universe)


def test_the_default_universe_never_counts_a_boolean_price(tmp_path):
    from tests.snapshot_records import verification

    root = cited_price_catalogue(tmp_path)
    mid = "lab/boolean-price"
    oid = write_priced_model(root, mid, prices={"input": True, "output": True})
    row = evidence(mid, BENCH, 80, day="2025-01-01")
    lines = [verification("evidence", row["id"], value=row["score"])] + [
        verification("fact", f"{oid}#offering.price.{kind}", value=True)
        for kind in ("input", "output")]
    (root / "verification/log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    assert premier_slice1.budget_candidate_universe(premier_slice1.load_cards(root), root) == []


def _equivalence_catalogue(tmp_path):
    """Four benchmarked cards: a verified price, a cited price whose last verified reading
    matches, a cited price with an exact verified reading a later reading of another value
    superseded, and a cited price with an exact verified reading a later mismatch spelled as
    an equal integer follows. The log holds every reading the default build reads."""
    from tests.snapshot_records import verification

    root = cited_price_catalogue(tmp_path)
    lines = []
    plan = {
        "lab/p-verified": ("src-lab-docs", 1.0, [("2026-09-21", 1.0, "verified")]),
        "lab/p-cited-match": ("src-cite", 0.5, [("2026-09-21", 0.5, "verified")]),
        "lab/p-cited-old": ("src-cite", 0.25, [("2026-09-10", 0.25, "verified"),
                                               ("2026-09-21", 0.3, "verified")]),
        "lab/p-cited-spelled": ("src-cite", 2.0, [("2026-09-10", 2.0, "verified"),
                                                  ("2026-09-21", 2, "mismatch")]),
    }
    for mid, (source, price, readings) in plan.items():
        oid = write_priced_model(root, mid, source=source,
                                 prices={"input": price, "output": price})
        row = evidence(mid, BENCH, 80, day="2025-01-01")
        lines.append(verification("evidence", row["id"], value=row["score"]))
        for day, value, outcome in readings:
            for kind in ("input", "output"):
                lines.append(verification("fact", f"{oid}#offering.price.{kind}", outcome,
                                          day, value=value))
    path = root / "verification/log.jsonl"
    path.write_text(path.read_text() + "".join(json.dumps(line) + "\n" for line in lines))
    return root, {mid: price for mid, (_, price, _) in plan.items()}


def _approved_row(mid, price, read_date):
    """A clause-5 candidate exactly as origin/main's builders wrote one (frozen)."""
    return {
        "model_id": mid, "class": "text-generator",
        "input_price_per_million": price, "output_price_per_million": price,
        "benchmark_id": BENCH, "source_url": SOURCES["src-lab-docs"] if mid == "lab/p-verified"
        else CITE_PRICE_URL, "read_date": read_date,
        "prices_verified": True, "has_admitted_evidence": True,
    }


def _universes(root):
    default = premier_slice1.budget_candidate_universe(premier_slice1.load_cards(root), root)
    return ({row["model_id"]: row for row in default},
            {row["model_id"]: row for row in budget_rows(root)})


def test_with_the_switch_off_every_clause_5_path_is_the_approved_one(tmp_path, monkeypatch):
    root, prices = _equivalence_catalogue(tmp_path)
    monkeypatch.setattr(premier_live, "CITE_ONLY_PRICES_COUNT_AS_VERIFIED", False)
    default, live = _universes(root)
    # origin/main's default universe admits any price whose exact value the log verifies,
    # cited or not, and labels it verified; its live path admits only an uncited verified one.
    assert default == {mid: _approved_row(mid, price, "2026-09-26")
                       for mid, price in prices.items()}
    assert live == {"lab/p-verified": _approved_row("lab/p-verified", 1.0, "2026-09-21")}
    labelled = {**_approved_row("lab/p-cited-match", 0.5, "2026-09-21"),
                "prices_verified": False, "prices_cited": True}
    assert premier_slice1.select_budget_candidates([labelled], quota_per_class=3) == []


def test_with_the_switch_on_nothing_the_approved_rule_admitted_stops_counting(tmp_path):
    root, prices = _equivalence_catalogue(tmp_path)
    default, live = _universes(root)
    assert set(default) == set(prices)
    for mid in ("lab/p-verified", "lab/p-cited-old", "lab/p-cited-spelled"):
        assert default[mid] == _approved_row(mid, prices[mid], "2026-09-26")
    assert default["lab/p-cited-match"] == {
        **_approved_row("lab/p-cited-match", 0.5, "2026-09-21"),
        "prices_verified": False, "prices_cited": True}
    assert set(live) == {"lab/p-verified", "lab/p-cited-match"}
    assert live["lab/p-verified"] == _approved_row("lab/p-verified", 1.0, "2026-09-21")
    assert live["lab/p-cited-match"]["prices_cited"] is True


def test_a_cited_price_seat_says_so_and_a_verified_one_keeps_the_approved_text(tmp_path):
    root = cited_price_catalogue(tmp_path)
    write_priced_model(root, "lab/verified-price")
    verified_only = premier_slice1.build(data_dir=root, as_of=TODAY)
    [clause] = verified_only["models"][0]["clauses"]
    assert clause["note"] == "Within the cheapest verified, benchmarked candidates in its class."
    assert verified_only["rule"][4] == (
        "Among the cheapest verified candidates in its class with admitted benchmark evidence.")
    oid = write_priced_model(root, "lab/cited-price", source="src-cite")
    for kind, value in PRICES.items():
        log_price(root, oid, kind, value)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    notes = {row["model_id"]: row["clauses"][0]["note"] for row in document["models"]}
    assert notes == {
        "lab/verified-price": "Within the cheapest verified, benchmarked candidates in its class.",
        "lab/cited-price": "Within the cheapest priced, benchmarked candidates in its class "
                           "(price cited; matches its last verified reading).",
    }
    assert "cheapest verified" not in document["rule"][4]
    assert "cited and matching their last verified reading" in document["rule"][4]


def test_fixture_follows_the_approved_rule(tmp_path):
    root = catalogue(tmp_path)
    for number in range(11):
        mid = f"lab/seat-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 100 - number)])
    write_benchmark(root, "side-quest")
    for number in range(11):
        mid = f"quest/side-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, "side-quest", 100 - number)])
    write_card(root, "lab/fresh", release="2026-09-29")
    write_clause3_card(root, "shelf/wide-model", availability=major_availability(
        "aws_bedrock", "google_vertex_ai", lab_api=True,
    ))
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    expected = {f"lab/seat-{number:02d}" for number in range(10)} | {
        "lab/fresh", "shelf/wide-model",
    }
    assert {row["model_id"] for row in document["models"]} == expected
    for number in range(10):
        assert 1 in clause_numbers(document, f"lab/seat-{number:02d}")
    assert 2 in clause_numbers(document, "lab/fresh")
    assert 3 in clause_numbers(document, "shelf/wide-model")


# Frontier quota is 12. Fifteen active clause-1 cards is quota + 3.
# The three the quota cuts are the worst sort_key: ranks 8, 9 and 10 on
# the terminal-bench board. Arena ranks 1-5 sort ahead of those.
_TOP10 = {f"lab/seat-{number:02d}" for number in range(15)}
_QUOTA_CUT = {"lab/seat-07", "lab/seat-08", "lab/seat-09"}
_QUOTA_WHY = "clause 1 on frontier-generation; outside that group's slice-1 quota"
_CLAUSE2_WHY = (
    "clause 2; among the three newest lab releases in the "
    "window and not needed to fill a quota"
)
_APPROVED_RULE = (
    "Top 10 of its class on a slice-1 board, after collapsing effort "
    "settings of the same model."
)
_LIVE_RULE = (
    _APPROVED_RULE
    + " A current top 10 stays when its group quota is full."
    + " The quota limits only seats with no board row."
)


def _overfull_frontier(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, "arena_elo_style_control")
    write_benchmark(root, "swe_bench_pro")
    for number in range(10):
        mid = f"lab/seat-{number:02d}"
        write_card(root, mid, rows=[evidence(mid, BENCH, 100 - number)])
    for number in range(10, 15):
        mid = f"lab/seat-{number:02d}"
        write_card(
            root, mid,
            rows=[evidence(mid, "arena_elo_style_control", 110 - number)],
        )
    write_card(
        root, "lab/retired", status="sunset",
        rows=[evidence("lab/retired", "swe_bench_pro", 99)],
    )
    # 2026-08-15 is inside the 90-day clause 2 window and outside the five-day
    # protection, so a full frontier quota leaves this card a near-miss.
    write_card(root, "lab/recent", release="2026-08-15")
    return root


def _ids(document):
    return {row["model_id"] for row in document["models"]}


def test_live_keeps_every_current_top_10_past_a_full_quota(tmp_path):
    document = premier_slice1.build(data_dir=_overfull_frontier(tmp_path), as_of=TODAY)
    assert _ids(document) == _TOP10
    assert "lab/recent" not in _ids(document)
    assert "lab/retired" not in _ids(document)
    assert {row["model_id"] for row in document["archived"]} == {"lab/retired"}
    assert document["counts"]["over_quota_top10"] == 3
    assert document["counts"]["over_quota_top10_by_group"] == {"frontier-generation": 3}
    assert document["rule"][0] == _LIVE_RULE
    assert [row["why"] for row in document["near_misses"]] == [_CLAUSE2_WHY]
    assert all(_QUOTA_WHY not in row["why"] for row in document["near_misses"])
    recent = next(row for row in document["near_misses"] if row["model_id"] == "lab/recent")
    assert recent["why"] == _CLAUSE2_WHY
    assert recent["slice1_group"] == "frontier-generation"


def test_quota_cuts_top10_reproduces_the_approval_time_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(premier_slice1, "KEEP_EVERY_CURRENT_TOP10", False)
    root = _overfull_frontier(tmp_path)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(document) == _TOP10 - _QUOTA_CUT
    reasons = {row["model_id"]: row["why"] for row in document["near_misses"]}
    assert set(reasons) == _QUOTA_CUT | {"lab/recent"}
    for model_id in _QUOTA_CUT:
        assert reasons[model_id] == _QUOTA_WHY
    assert reasons["lab/recent"] == _CLAUSE2_WHY
    assert document["counts"]["over_quota_top10"] == 0
    assert document["counts"]["over_quota_top10_by_group"] == {}
    assert document["rule"][0] == _APPROVED_RULE
    assert "lab/retired" not in _ids(document)

    output = tmp_path / "proposal.yaml"
    diff = tmp_path / "diff.json"
    result = subprocess.run([
        sys.executable, str(Path(premier_slice1.__file__)),
        "--data-dir", str(root),
        "--as-of", TODAY.isoformat(),
        "--quota-cuts-top10",
        "--output", str(output),
        "--diff", str(diff),
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    proposed = yaml.safe_load(output.read_text())
    assert {row["model_id"] for row in proposed["models"]} == _TOP10 - _QUOTA_CUT
    assert proposed["counts"]["over_quota_top10"] == 0
    assert proposed["rule"][0] == _APPROVED_RULE


def test_over_quota_count_skips_a_top10_another_clause_keeps(tmp_path, monkeypatch):
    """The count is seats this rule keeps. The time window already keeps the new one."""
    monkeypatch.setitem(premier_slice1.QUOTA, "frontier-generation", 1)
    root = catalogue(tmp_path)
    write_card(root, "lab/best", rows=[evidence("lab/best", BENCH, 90)])
    write_card(root, "lab/old-extra", rows=[evidence("lab/old-extra", BENCH, 80)])
    write_card(
        root, "lab/new-top", release="2026-09-20",
        rows=[evidence("lab/new-top", BENCH, 70)],
    )
    kept = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(kept) == {"lab/best", "lab/old-extra", "lab/new-top"}
    assert kept["counts"]["over_quota_top10"] == 1
    assert kept["counts"]["over_quota_top10_by_group"] == {"frontier-generation": 1}
    monkeypatch.setattr(premier_slice1, "KEEP_EVERY_CURRENT_TOP10", False)
    cut = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(cut) == {"lab/best", "lab/new-top"}
    assert cut["counts"]["over_quota_top10"] == 0
    reasons = {row["model_id"]: row["why"] for row in cut["near_misses"]}
    assert reasons["lab/old-extra"] == _QUOTA_WHY


def arena_evidence(mid, score, day, *, bench=ARENA_BENCH):
    """One Arena dataset-root reading on a slice-1 Arena board."""
    return evidence(mid, bench, score, day=day, source_url=ARENA_ROOT)


def _arena_board_row(model_id, score, day, *, name=None):
    return {
        "model_id": model_id,
        "name": name or model_id,
        "score": score,
        "date": day,
        "benchmark_id": ARENA_BENCH,
        "source_url": ARENA_ROOT,
    }


def _propose(root, *extra):
    output, diff = root.parent / "proposal.yaml", root.parent / "diff.json"
    command = [
        sys.executable, str(Path(premier_slice1.__file__)),
        "--data-dir", str(root), "--as-of", TODAY.isoformat(),
        "--output", str(output), "--diff", str(diff), *extra,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    return result, output, diff


def test_the_proposer_refuses_an_arena_mixed_top_10(tmp_path):
    """Arena rows that mix in the top 10 exit 3 and name that board's counts."""
    root = catalogue(tmp_path)
    write_benchmark(root, ARENA_BENCH)
    write_card(root, "lab/arena-a", rows=[arena_evidence("lab/arena-a", 90, "2026-09-13")])
    write_card(root, "lab/arena-b", rows=[arena_evidence("lab/arena-b", 80, "2026-10-01")])
    for number in range(10):
        mid = f"lab/eval-{number:02d}"
        write_card(
            root, mid,
            rows=[evidence(mid, BENCH, 70 - number, day=f"2026-01-{number + 1:02d}")],
        )
    result, output, diff = _propose(root)

    assert result.returncode == 3
    assert "refusing a mixed top 10" in result.stderr
    assert "arena-text: 1 at 2026-09-13, 1 at 2026-10-01" in result.stderr
    assert "terminal-bench-4.0" not in result.stderr
    for board_id in (
        "epoch-frontiermath-tiers-1-3-v2",
        "epoch-gpqa-diamond",
        "epoch-swe-bench-verified",
        "scale-hle",
        "swe-bench-pro",
    ):
        assert board_id not in result.stderr
    assert "90" not in result.stderr
    assert "80" not in result.stderr
    assert not output.exists()
    assert not diff.exists()


def test_a_non_arena_board_with_ten_evaluation_dates_does_not_block(tmp_path):
    root = catalogue(tmp_path)
    for number in range(10):
        mid = f"lab/eval-{number:02d}"
        write_card(
            root, mid,
            rows=[evidence(mid, BENCH, 100 - number, day=f"2026-01-{number + 1:02d}")],
        )

    document = premier_slice1.build(data_dir=root, as_of=TODAY)

    assert "lab/eval-00" in {row["model_id"] for row in document["models"]}
    result, output, diff = _propose(root)
    assert result.returncode == 0, result.stderr
    assert "refusing" not in result.stderr
    assert "terminal-bench-4.0" not in result.stderr
    assert output.exists()
    assert diff.exists()


def test_a_changed_membership_check_still_exits_1(tmp_path):
    """``--check`` keeps exit 1 for a membership change. Mixed boards use 3."""
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90, day="2026-09-13")])
    result, _output, _diff = _propose(root, "--check")

    assert result.returncode == 1
    assert "refusing" not in result.stderr


def test_the_proposer_accepts_a_uniform_top_10(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90, day="2026-09-13")])
    write_card(root, "lab/other", rows=[evidence("lab/other", BENCH, 80, day="2026-09-13")])

    document = premier_slice1.build(data_dir=root, as_of=TODAY)

    assert {row["model_id"] for row in document["models"]} >= {"lab/leader", "lab/other"}


def test_allow_mixed_boards_still_proposes(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, ARENA_BENCH)
    write_card(root, "lab/arena-a", rows=[arena_evidence("lab/arena-a", 90, "2026-09-13")])
    write_card(root, "lab/arena-b", rows=[arena_evidence("lab/arena-b", 80, "2026-10-01")])
    result, output, diff = _propose(root, "--allow-mixed-boards")

    assert result.returncode == 0, result.stderr
    assert output.exists()
    assert diff.exists()
    assert "90" not in result.stderr
    assert "80" not in result.stderr


def test_an_arena_board_with_older_dates_only_below_the_top_10_does_not_block(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, ARENA_BENCH)
    for number in range(10):
        mid = f"lab/top-{number:02d}"
        write_card(root, mid, rows=[arena_evidence(mid, 100 - number, "2026-09-13")])
    for number in range(2):
        mid = f"lab/tail-{number:02d}"
        write_card(root, mid, rows=[arena_evidence(mid, number, "2026-10-01")])

    document = premier_slice1.build(data_dir=root, as_of=TODAY)

    assert "lab/top-00" in {row["model_id"] for row in document["models"]}
    assert "lab/tail-00" not in {row["model_id"] for row in document["models"]}


def test_a_mixed_date_inside_the_top_10_refuses(tmp_path):
    root = catalogue(tmp_path)
    write_benchmark(root, ARENA_BENCH)
    for number in range(10):
        mid = f"lab/top-{number:02d}"
        day = "2026-10-01" if number == 0 else "2026-09-13"
        write_card(root, mid, rows=[arena_evidence(mid, 100 - number, day)])
    write_card(root, "lab/tail", rows=[arena_evidence("lab/tail", 1, "2026-09-13")])

    with pytest.raises(premier_slice1.MixedBoards, match="arena-text"):
        premier_slice1.build(data_dir=root, as_of=TODAY)


def test_a_lower_is_better_top_10_uses_the_low_scores(tmp_path):
    """The ten highest scores share a date. The ten lowest do not."""
    root = catalogue(tmp_path)
    write_benchmark(root, ARENA_BENCH, direction="lower_is_better")
    for number in range(10):
        mid = f"lab/high-{number:02d}"
        write_card(root, mid, rows=[arena_evidence(mid, 100 - number, "2026-09-13")])
    write_card(root, "lab/low-a", rows=[arena_evidence("lab/low-a", 1, "2026-09-13")])
    write_card(root, "lab/low-b", rows=[arena_evidence("lab/low-b", 2, "2026-10-01")])

    with pytest.raises(premier_slice1.MixedBoards, match="arena-text"):
        premier_slice1.build(data_dir=root, as_of=TODAY)


def test_a_dateless_seat_does_not_count_as_a_second_publish_date():
    rows = [
        _arena_board_row(f"lab/{number:02d}", 100 - number, "2026-09-13")
        for number in range(9)
    ]
    rows.append(_arena_board_row("lab/blank", 50, ""))
    rows.append(_arena_board_row("lab/tail", 1, "2026-10-01"))
    board = {"id": "arena-text", "direction": "higher_is_better", "rows": rows}

    assert premier_slice1.mixed_publish_dates(board) is None


def test_mixed_publish_dates_names_the_arena_board_and_the_counts():
    board = {
        "id": "arena-text",
        "direction": "higher_is_better",
        "rows": [
            _arena_board_row("lab/a", 3, "2026-09-13"),
            _arena_board_row("lab/b", 2, "2026-09-13"),
            _arena_board_row("lab/c", 1, "2026-10-01"),
        ],
    }
    other = {
        "id": "terminal-bench-4.0",
        "direction": "higher_is_better",
        "rows": [
            {"model_id": "lab/a", "score": 3, "date": "2026-09-13"},
            {"model_id": "lab/b", "score": 2, "date": "2026-09-13"},
            {"model_id": "lab/c", "score": 1, "date": "2026-10-01"},
        ],
    }

    assert premier_slice1.mixed_publish_dates(board) == (
        "arena-text: 2 at 2026-09-13, 1 at 2026-10-01"
    )
    assert premier_slice1.mixed_publish_dates(other) is None


# MODEL-488: a reviewer's clause-4 note keeps a member past a full group quota.
_REVIEWER_NOTE = "Reviewer addition. Decided on 2026-11-14: named in an approved answer."


def _with_reviewer_note(root, model_id, note=_REVIEWER_NOTE):
    write_yaml(root / "premier/slice-1.yaml", {"models": [
        {"model_id": model_id, "clauses": [{"clause": 4, "note": note}]},
    ]})


def _overfull_with_reviewed(tmp_path, note=_REVIEWER_NOTE, **card):
    root = _overfull_frontier(tmp_path)
    write_card(root, "lab/reviewed", release="2026-08-10", **card)
    if note is not None:
        _with_reviewer_note(root, "lab/reviewed", note)
    return root


def test_a_reviewer_addition_is_kept_past_a_full_quota(tmp_path):
    document = premier_slice1.build(data_dir=_overfull_with_reviewed(tmp_path), as_of=TODAY)
    assert _ids(document) == _TOP10 | {"lab/reviewed"}
    row = next(r for r in document["models"] if r["model_id"] == "lab/reviewed")
    assert row["slice1_group"] == "frontier-generation"
    assert {"clause": 4, "note": _REVIEWER_NOTE} in row["clauses"]
    assert document["counts"]["reviewer_additions_past_quota"] == 1
    assert document["counts"]["reviewer_additions_past_quota_by_group"] == {
        "frontier-generation": 1}
    assert document["counts"]["over_quota_top10"] == 3
    assert "lab/reviewed" not in {r["model_id"] for r in document["near_misses"]}
    changes = premier_slice1.membership_diff(document, {"models": []})
    reviewed = next(r for r in changes["added"] if r["model_id"] == "lab/reviewed")
    assert any(c["clause"] == 4 and c["note"] == _REVIEWER_NOTE for c in reviewed["clauses"])


def test_a_reviewer_addition_takes_no_seat_from_another_model(tmp_path, monkeypatch):
    monkeypatch.setattr(premier_slice1, "KEEP_EVERY_CURRENT_TOP10", False)
    without = premier_slice1.build(
        data_dir=_overfull_with_reviewed(tmp_path / "a", note=None), as_of=TODAY)
    with_note = premier_slice1.build(
        data_dir=_overfull_with_reviewed(tmp_path / "b"), as_of=TODAY)
    assert _ids(with_note) == _ids(without) | {"lab/reviewed"}
    assert with_note["counts"]["reviewer_additions_past_quota"] == 1


def test_the_same_model_without_the_note_is_cut(tmp_path):
    document = premier_slice1.build(
        data_dir=_overfull_with_reviewed(tmp_path, note=None), as_of=TODAY)
    assert "lab/reviewed" not in _ids(document)
    assert document["counts"]["reviewer_additions_past_quota"] == 0
    reasons = {r["model_id"]: r["why"] for r in document["near_misses"]}
    assert "not needed to fill a quota" in reasons["lab/reviewed"]


@pytest.mark.parametrize("note", ["", "   ", "Admission packet for human review"])
def test_an_empty_or_placeholder_note_does_not_protect(tmp_path, note):
    document = premier_slice1.build(
        data_dir=_overfull_with_reviewed(tmp_path, note=note), as_of=TODAY)
    assert "lab/reviewed" not in _ids(document)
    assert document["counts"]["reviewer_additions_past_quota"] == 0


def test_a_retired_model_with_a_note_stays_retired(tmp_path):
    root = _overfull_with_reviewed(tmp_path, status="sunset")
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert "lab/reviewed" not in _ids(document)
    assert document["counts"]["reviewer_additions_past_quota"] == 0


def test_a_reviewer_addition_under_quota_is_not_counted_past_quota(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/reviewed")
    _with_reviewer_note(root, "lab/reviewed")
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(document) == {"lab/reviewed"}
    assert document["counts"]["reviewer_additions_past_quota"] == 0


def test_the_regenerated_proposal_carries_the_note_forward(tmp_path):
    root = _overfull_with_reviewed(tmp_path)
    result, output, diff = _propose(root)
    assert result.returncode in (0, 1), result.stderr
    proposed = yaml.safe_load(output.read_text())
    row = next(r for r in proposed["models"] if r["model_id"] == "lab/reviewed")
    assert {"clause": 4, "note": _REVIEWER_NOTE} in row["clauses"]
    assert proposed["counts"]["reviewer_additions_past_quota"] == 1
    write_yaml(root / "premier/slice-1.yaml", proposed)
    again = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert "lab/reviewed" in _ids(again)


# MODEL-488 fix round: a positive marker, and seats counted as before.
@pytest.mark.parametrize("note,kept", [
    ("Reviewer addition. Decided on 2026-11-14.", True),
    ("   Reviewer addition. Decided on 2026-11-14.", True),
    ("Admission packet for human review", False),
    ("Kept by reviewer", False),
    ("Decided on 2026-11-14. Reviewer addition. Kept.", False),
    ("reviewer addition. lower case", False),
])
def test_only_a_note_starting_with_the_marker_protects(tmp_path, note, kept):
    document = premier_slice1.build(
        data_dir=_overfull_with_reviewed(tmp_path, note=note), as_of=TODAY)
    assert ("lab/reviewed" in _ids(document)) is kept
    assert document["counts"]["reviewer_additions_past_quota"] == int(kept)


def test_the_marker_is_read_from_a_reason_too(tmp_path):
    root = _overfull_with_reviewed(tmp_path, note=None)
    write_yaml(root / "premier/slice-1.yaml", {"models": [{
        "model_id": "lab/reviewed",
        "clauses": [{"clause": 4, "reason": "Reviewer addition. By reason field."}]}]})
    assert "lab/reviewed" in _ids(premier_slice1.build(data_dir=root, as_of=TODAY))


def _under_quota_with_competitor(tmp_path, monkeypatch, note):
    monkeypatch.setitem(premier_slice1.QUOTA, "frontier-generation", 2)
    root = catalogue(tmp_path)
    write_card(root, "lab/top", rows=[evidence("lab/top", BENCH, 90)])
    write_card(root, "lab/reviewed", release="2026-08-10")
    write_card(root, "lab/recent", release="2026-08-15")
    if note:
        _with_reviewer_note(root, "lab/reviewed", note)
    return root


def test_a_noted_model_still_takes_its_seat_inside_the_quota(tmp_path, monkeypatch):
    # Hand-built expectation, checked once against origin/main's script: a
    # noted model competes for the last seat as before, so the newer clause 2
    # model does not get one more seat than before.
    root = _under_quota_with_competitor(tmp_path, monkeypatch, _REVIEWER_NOTE)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(document) == {"lab/top", "lab/reviewed"}
    assert document["counts"]["reviewer_additions_past_quota"] == 0
    assert document["counts"]["reviewer_additions_past_quota_by_group"] == {}


def test_without_a_note_the_same_group_is_unchanged(tmp_path, monkeypatch):
    root = _under_quota_with_competitor(tmp_path / "x", monkeypatch, None)
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert _ids(document) == {"lab/top", "lab/recent"}


# MODEL-495: incomplete cards are not proposed, and a proposal says how to approve it.

@pytest.fixture
def completeness_gate():
    """Naming this fixture keeps the MODEL-495 gate on for a test."""


def test_an_incomplete_card_is_listed_apart_and_not_proposed(tmp_path, completeness_gate):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90)],
               facts=guaranteed_facts("lab/leader"))
    log_guaranteed(root, "lab/leader")
    pad_board(root)
    write_card(root, "lab/complete", release="2026-09-29",
               facts=guaranteed_facts("lab/complete"))
    log_guaranteed(root, "lab/complete")
    write_card(root, "lab/incomplete", release="2026-09-29")
    result, output, diff = _propose(root)
    assert result.returncode == 0, result.stderr
    changes = json.loads(diff.read_text())
    added = {row["model_id"] for row in changes["added"]}
    assert added == {"lab/complete", "lab/leader"}
    (row,) = changes["not_proposed"]
    assert row["model_id"] == "lab/incomplete"
    assert "model.context_window" in row["facets"]
    line = f"not proposed: card incomplete ({', '.join(row['facets'])}): lab/incomplete"
    assert line in result.stderr
    proposal = yaml.safe_load(output.read_text())
    assert "not_proposed" not in proposal
    assert "lab/incomplete" not in {m["model_id"] for m in proposal["models"]}


def test_a_reviewed_seat_is_not_dropped_by_the_gate(tmp_path, completeness_gate):
    root = catalogue(tmp_path)
    write_card(root, "lab/incumbent", rows=[evidence("lab/incumbent", BENCH, 90)])
    pad_board(root)
    write_yaml(root / "premier/slice-1.yaml",
               {"models": [{"model_id": "lab/incumbent", "clauses": []}]})
    result, output, diff = _propose(root)
    assert result.returncode == 0, result.stderr
    changes = json.loads(diff.read_text())
    assert changes["changed"] is False and "not_proposed" not in changes
    assert "lab/incumbent" in {m["model_id"] for m in yaml.safe_load(output.read_text())["models"]}


def test_a_changed_proposal_carries_the_owner_stamp_line_and_a_noop_does_not(tmp_path):
    root = catalogue(tmp_path)
    write_card(root, "lab/leader", rows=[evidence("lab/leader", BENCH, 90)])
    pad_board(root)
    write_card(root, "lab/new-release", release="2026-09-29")
    result, output, diff = _propose(root)
    assert result.returncode == 0, result.stderr
    document = yaml.safe_load(output.read_text())
    assert (document["status"], document["approved_date"]) == ("proposed", None)
    stamp = json.loads(diff.read_text())["approval_stamp"]
    assert "status: proposed" in stamp and "status: approved" in stamp
    assert "approved_date: null" in stamp and "2026-10-04" in stamp
    (root / "premier/slice-1.yaml").write_bytes(output.read_bytes())
    result, output, diff = _propose(root)
    assert "approval_stamp" not in json.loads(diff.read_text())


def test_the_gate_audits_the_unfiltered_inputs(tmp_path, monkeypatch):
    """MODEL-520: the completeness audit sees the same inputs as production."""
    root = catalogue(tmp_path)
    write_card(root, "lab/one", release="2026-09-29")
    seen = []
    real = premier_live.audit_build

    def spy(inputs, **kwargs):
        seen.append(inputs)
        return real(inputs, **kwargs)

    monkeypatch.setattr(premier_live, "audit_build", spy)
    premier_live.load_inputs(root, TODAY)
    full = premier_live.collect_repo(root)
    assert len(seen) == 1
    assert seen[0].offerings == full.offerings
    assert seen[0].subscriptions == full.subscriptions
    assert seen[0].hardware == full.hardware
    assert seen[0].hardware_fit_records == full.hardware_fit_records


def test_the_fallback_audit_is_flagged_with_its_offerings(tmp_path, monkeypatch):
    """MODEL-520: a fallback to filtered inputs reaches the diff, with the causes."""
    root = catalogue(tmp_path)
    write_card(root, "lab/one", release="2026-09-29")
    real = premier_live.audit_build
    calls = []

    def spy(inputs, **kwargs):
        calls.append(inputs)
        if len(calls) == 1:
            raise premier_live.SnapshotBuildError("unregistered identity")
        return real(inputs, **kwargs)

    bad = {"model": "lab/one", "provider": "nowhere", "region": "US", "tier": "t"}
    real_collect = premier_live.collect_repo
    monkeypatch.setattr(premier_live, "audit_build", spy)
    monkeypatch.setattr(
        premier_live, "collect_repo",
        lambda r, **kw: (lambda i: dataclasses.replace(i, offerings=[*i.offerings, bad]))(real_collect(r, **kw)),
    )
    live = premier_live.load_inputs(root, TODAY)
    assert live["completeness_audit"] == "filtered-fallback"
    assert live["unregistered_offerings"] == [bad]
    document = premier_slice1.build(data_dir=root, as_of=TODAY)
    assert document["audit_note"]["completeness_audit"] == "filtered-fallback"
