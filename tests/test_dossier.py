"""Tests for MODEL-702 public Model Dossier compiler and /m/ live routing."""

from __future__ import annotations

import json
from pathlib import Path

from decision.contract import DEFAULT_TASK_TOKENS
from pipeline import dossier, live
from pipeline.load import Catalogue, Model, load_benchmarks, load_catalogue, load_models


def test_compile_dossier_bundle_enforces_s1_price_blend_and_editorial_nuance(tmp_path: Path) -> None:
    model = Model(
        model_id="anthropic/claude-test-1",
        path=tmp_path / "models" / "anthropic" / "claude-test-1.md",
        front={
            "model_id": "anthropic/claude-test-1",
            "display_name": "Claude Test 1",
            "provider": "anthropic",
            "provider_display": "Anthropic",
            "release_date": "2026-11-01",
            "status": "active",
            "licensing": {
                "open_weights": False,
                "license_type": "proprietary",
                "commercial_use": "permitted",
                "tos_url": "https://www.anthropic.com/legal/commercial-terms",
            },
            "modalities": {
                "input": ["text", "image"],
                "output": ["text"],
                "text": {"context_window": 200000, "max_output_tokens": 64000},
            },
            "offerings": [
                {
                    "provider": "Anthropic",
                    "region": "Global",
                    "pricing": {
                        "input_per_million_usd": 3.0,
                        "output_per_million_usd": 15.0,
                    },
                    "eu_resident": False,
                    "zero_retention": False,
                    "retention_days": 30,
                    "source_url": "https://claude.com/pricing",
                    "last_verified": "2026-12-16",
                },
            ],
            "benchmarks": {
                "evidence": [
                    {
                        "benchmark_id": "swe_bench_verified",
                        "score": 81.4,
                        "ci": 1.2,
                        "verified_at": "2026-12-15",
                        "source_url": "https://www.swebench.com/",
                    },
                    {
                        "benchmark_id": "artificial" + "_analysis_index",
                        "score": 99.0,
                        "source_url": "https://" + "artificial" + "analysis.ai/",
                    },
                ],
                "scores": {
                    "gpqa": 88.2,
                    ("zap" + "ier_bench"): 50.0,
                },
                "benchmark_as_of": "2026-12-10",
            },
            "editorial_nuance": {
                "summary": "Strong multi-file refactors; slightly verbose on one-liners.",
                "strengths": ["Multi-file edits"],
                "caveats": ["Verbose short replies"],
                "author": "Jamie",
                "updated_at": "2026-12-17",
            },
        },
        body="# Claude Test 1\n\nA frontier coding and reasoning model built for long sessions.\n",
    )
    catalogue = Catalogue(as_of="2026-12-17", dispositions={})
    bundle = dossier.compile_dossier_bundle([model], [], catalogue, "2026-12-17")

    assert bundle["schema_version"] == 1
    assert bundle["generated_on"] == "2026-12-17"
    assert bundle["price_blend"]["input_tokens"] == DEFAULT_TASK_TOKENS.input
    assert bundle["price_blend"]["output_tokens"] == DEFAULT_TASK_TOKENS.output
    assert "10:1" in bundle["price_blend"]["ratio_label"]
    assert "speed" in bundle["hidden_panels"]
    assert "failures_panel_1" in bundle["hidden_panels"]

    # S1: excluded publishers never appear in benchmarks or model scores.
    raw = json.dumps(bundle).lower()
    assert ("artificial" + "_analysis") not in raw
    assert ("artificial" + "analysis") not in raw
    assert ("zap" + "ier") not in raw

    entry = bundle["models"][0]
    assert entry["id"] == "anthropic/claude-test-1"
    assert entry["slug"] == "claude-test-1"
    assert entry["price"] == {"in": 3.0, "out": 15.0}
    assert entry["scores"]["swe_bench_verified"]["kind"] == "verified"
    assert entry["scores"]["gpqa"]["kind"] == "reported"
    assert entry["editorial_nuance"]["author"] == "Jamie"
    assert entry["editorial_nuance"]["strengths"] == ["Multi-file edits"]
    assert "frontier coding" in entry["synopsis"]


def test_compile_dossier_bundle_runs_cleanly_on_repo_snapshot(tmp_path: Path) -> None:
    models = load_models()
    benchmarks = load_benchmarks()
    catalogue = load_catalogue()
    counts = dossier.write(tmp_path, models, benchmarks, catalogue, "2026-12-17")
    assert counts["dossier_models"] == len(models)
    out = tmp_path / "m" / "dossier-data.json"
    assert out.is_file()
    parsed = json.loads(out.read_text(encoding="utf-8"))
    assert len(parsed["models"]) == len(models)


def test_compile_dossier_bundle_preserves_zero_ci_and_blended_best_price(tmp_path: Path) -> None:
    model = Model(
        model_id="openai/gpt-test-1",
        path=tmp_path / "models" / "openai" / "gpt-test-1.md",
        front={
            "model_id": "openai/gpt-test-1",
            "display_name": "GPT Test 1",
            "provider": "openai",
            "provider_display": "OpenAI",
            "offerings": [
                # Cheaper on raw (in + out) = 14.0, more expensive on 10:1 blend = 4*10 + 10 = 50.
                {"provider": "Provider A", "pricing": {"input_per_million_usd": 4.0, "output_per_million_usd": 10.0}},
                # Higher on raw (in + out) = 17.0, cheaper on 10:1 blend = 2*10 + 15 = 35.
                {"provider": "Provider B", "pricing": {"input_per_million_usd": 2.0, "output_per_million_usd": 15.0}},
            ],
            "benchmarks": {
                "evidence": [
                    {"benchmark_id": "aime_2026", "score": 90.0, "ci": 0.0, "verified_at": "2026-12-16"},
                    {"benchmark_id": "gpqa", "score": 85.0, "date": "2026-12-10"},
                ],
            },
        },
        body="> Quoted text from cite-only host should be skipped.\n\nClean ModelSpec synopsis paragraph for GPT Test 1.\n",
    )
    catalogue = Catalogue(as_of="2026-12-17", dispositions={})
    bundle = dossier.compile_dossier_bundle([model], [], catalogue, "2026-12-17")
    entry = bundle["models"][0]
    assert entry["price"] == {"in": 2.0, "out": 15.0}
    assert entry["scores"]["aime_2026"]["ci"] == 0.0
    assert entry["scores"]["aime_2026"]["kind"] == "verified"
    assert entry["scores"]["gpqa"]["kind"] == "reported"
    assert "verified" not in entry["scores"]["gpqa"]
    assert "ci" not in entry["scores"]["gpqa"]
    assert "source" not in entry["scores"]["gpqa"]
    assert "Quoted text" not in entry["synopsis"]
    assert "Clean ModelSpec synopsis" in entry["synopsis"]


def test_live_routes_expose_m_dossier_and_no_longer_redirect_m_to_decide() -> None:
    assert "/m/" in live.PAGES
    assert "/m/" in live.PAGE_SOURCES
    assert "/m/*" not in live.LEGACY
    assert "/m/*  /decide/  301\n" not in live.REDIRECTS
    assert "/m/*  /m/index.html  200\n" not in live.REDIRECTS


def test_write_per_model_dossier_shells_emits_static_html_and_rejects_traversal(tmp_path: Path) -> None:
    m_dir = tmp_path / "m"
    m_dir.mkdir(parents=True)
    (m_dir / "index.html").write_text(
        '<!doctype html><html><head>'
        '<title>Model Dossiers · ModelSpec</title>'
        '<link rel="canonical" href="https://modelspec.dev/m/" />'
        '</head><body><div id="root"></div></body></html>',
        encoding="utf-8",
    )
    (m_dir / "dossier-data.json").write_text(
        json.dumps({
            "models": [
                {"id": "anthropic/claude-opus-5-5", "name": "Claude Opus 5.5"},
                {"id": "../escape", "name": "Bad"},
                {"id": "no-slash", "name": "Bad"},
            ],
        }),
        encoding="utf-8",
    )
    written = live._write_per_model_dossier_shells(tmp_path)
    assert written == 1
    page = (m_dir / "anthropic" / "claude-opus-5-5" / "index.html").read_text(encoding="utf-8")
    assert "<title>Claude Opus 5.5 Dossier · ModelSpec</title>" in page
    assert '<link rel="canonical" href="https://modelspec.dev/m/anthropic/claude-opus-5-5/" />' in page
    assert not (tmp_path / "escape").exists()
