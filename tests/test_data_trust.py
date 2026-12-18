"""MODEL-267 uses synthetic data and HTTP responses, never the private checkout."""

from __future__ import annotations

import copy
import gzip
import json
from datetime import UTC, date, datetime

import httpx
from decision.excluded import REMOVED_HOSTS
import pytest
import yaml

from decision.registry import load as load_registry
from decision.sources import FetchResult
from scripts.data_trust import invariants, sample, trust_line
from scripts.data_trust.catalogue import Catalogue, _records, calibrate, load
from scripts.data_trust.report import append_defects, summary, write
from tests.snapshot_records import fact

pytestmark = pytest.mark.usefixtures("copy_store_terms_register")

TODAY = date(2026, 9, 20)
MID = "test/model"


@pytest.fixture
def registry():
    return load_registry()


@pytest.fixture
def catalogue():
    c = Catalogue(
        models={MID: {"model_id": MID, "display_name": "Test Model", "provider": "test"}},
        sources={
            "src-lab-docs": {
                "id": "src-lab-docs",
                "url": "https://example.test/docs",
                "normaliser": "text-default",
                "cited_regions": [{"id": "r1", "locator": {"kind": "page"}}],
            }
        },
    )
    _records(
        c,
        [
            fact("model", MID, "model.weights_openness", "open_weights"),
            fact("model", MID, "model.context_window", 128000),
        ],
        MID,
        "fact",
        c.models[MID],
    )
    return c


def rules(c, registry):
    return {f["rule"] for f in invariants.run(c, registry, TODAY)["findings"]}


def test_clean_sourced_open_model(catalogue, registry):
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"sources": []}, "source_required"),
        ({"read_date": None}, "read_date_required"),
        ({"read_date": "2026-09-21"}, "read_date_future"),
        ({"value": -1}, "nonnegative"),
        ({"value": 1e12}, "plausible_magnitude"),
        ({"value": float("inf")}, "finite_number"),
        ({"field": "model.missing_facet", "facet": "model.missing_facet"}, "facet_resolves"),
        ({"unit": "usd_per_1m_tokens"}, "unit_matches_facet"),
        ({"state": "INVALID"}, "fact_schema"),
        ({"subject_id": "test/missing"}, "subject_resolves"),
    ],
)
def test_fact_invariants(catalogue, registry, change, expected):
    catalogue.facts[1].update(change)
    assert expected in rules(catalogue, registry)


def test_excluded_and_unresolved_sources(catalogue, registry):
    catalogue.sources["src-lab-docs"]["url"] = f"https://docs.{REMOVED_HOSTS[1]}/models"
    assert "excluded_source" in rules(catalogue, registry)
    catalogue.sources.clear()
    assert {"source_id_resolves", "source_required"} <= rules(catalogue, registry)


@pytest.mark.parametrize(
    "value,outcome,family",
    [
        ("closed_weights", "verified", "family-b"),
        ("open_weights", "mismatch", "family-b"),
        ("open_weights", "verified", "family-a"),
    ],
)
def test_no_route_requires_verified_independent_open_weights(
    catalogue, registry, value, outcome, family
):
    f = catalogue.facts[0]
    f["value"] = value
    f["verification"]["outcome"] = outcome
    f["verification"]["verifier"]["model_family"] = family
    assert "offering_or_verified_open_weights" in rules(catalogue, registry)


def test_unknown_is_not_a_claim(catalogue, registry):
    f = catalogue.facts[1]
    f.update(state="unknown", value=None, sources=[], read_date=None, verification={})
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []


def test_discount_and_freshness(catalogue, registry):
    oid = "test-api/test/model/global/standard"
    catalogue.offerings[oid] = {"provider": "test-api", "model": MID}
    raw = [
        fact("offering", oid, "offering.price.input", 2),
        fact("offering", oid, "offering.price.cached_input", 3),
        fact("offering", oid, "offering.price.batch_input", 4),
        fact("offering", oid, "offering.price.output", 1),
        fact("offering", oid, "offering.price.batch_output", 2),
    ]
    _records(catalogue, raw, oid, "fact", catalogue.offerings[oid])
    for f in catalogue.facts[2:]:
        f["read_date"] = "2026-09-12"
    findings = invariants.run(catalogue, registry, TODAY)["findings"]
    assert sum(f["rule"] == "discount_le_standard" for f in findings) == 3
    assert sum(f["rule"] == "field_slo" and f["severity"] == "warning" for f in findings) == 5


def test_contradictions_and_duplicates(catalogue, registry):
    other = copy.deepcopy(catalogue.facts[1])
    other.update(id="other", value=64000)
    catalogue.sources["other-source"] = {"url": "https://example.test/other"}
    other["sources"][0]["source_id"] = "other-source"
    catalogue.facts.append(other)
    assert "cross_source_contradiction" in rules(catalogue, registry)
    other["id"] = catalogue.facts[1]["id"]
    assert "duplicate_id" in rules(catalogue, registry)


def test_board_range_date_and_id(catalogue, registry):
    catalogue.boards["test_board"] = {"metric": {"max_score": 10}}
    catalogue.facts.append(
        {
            **catalogue.facts[1],
            "id": "evidence-1",
            "kind": "evidence",
            "field": "test_board",
            "value": 11,
            "evidence_date": "",
        }
    )
    assert "benchmark_range" in rules(catalogue, registry)
    assert "benchmark_date_required" not in rules(catalogue, registry)
    catalogue.facts[-1]["evidence_date"] = "not-a-date"
    assert "benchmark_date_valid" in rules(catalogue, registry)
    catalogue.facts[-1]["field"] = "missing_board"
    assert "benchmark_resolves" in rules(catalogue, registry)


def test_snapshot_reference_and_enum(catalogue, registry):
    result = invariants.run(
        catalogue,
        registry,
        TODAY,
        {
            "lineup": {"candidates": [{"kind": "model", "id": "test/missing"}]},
            "facet_subjects": {"model.missing": "model"},
        },
    )
    assert {"snapshot_id_resolves", "facet_resolves"} <= {f["rule"] for f in result["findings"]}
    catalogue.facts[0]["value"] = "invalid_openness"
    assert "fact_schema" in rules(catalogue, registry)


def test_load_legacy_and_invalid_rows(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models/README.md").write_text("Editorial prose")
    (tmp_path / "models/card.md").write_text(
        "---\nmodel_id: test/model\ncost:\n  input: -2\nfacts:\n  - bad-row\n---\n"
    )
    (tmp_path / "models/broken.md").write_text("---\nbad: [\n---\n")
    c = load(tmp_path)
    assert c.models[MID]["cost"]["input"] == -2
    assert any(f["field"] == "cost.input" for f in c.facts)
    assert {f.rule for f in c.findings} == {"parse", "missing_id"}
    assert all(f.id != "models/README.md" for f in c.findings)


def test_stale_verification_cannot_date_changed_value(tmp_path):
    (tmp_path / "models").mkdir()
    raw = fact("model", MID, "model.context_window", 128000)
    raw["value"] = 64000
    (tmp_path / "models/card.md").write_text(
        "---\n" + yaml.safe_dump({"model_id": MID, "facts": [raw]}) + "---\n"
    )
    row = next(f for f in load(tmp_path).facts if f["kind"] == "fact")
    assert row["read_date"] is None
    assert row["verification"] == {}


def test_strata_seed_and_without_replacement(catalogue):
    rows = []
    for provider in ("one", "two", "three"):
        for i in range(20):
            rows.append(
                {
                    **catalogue.facts[i % 2],
                    "id": f"{provider}/{i}",
                    "provider": provider,
                    "field": "offering.price.input" if i % 2 else "model.context_window",
                    "read_date": "2026-08-01" if i % 3 else "2026-09-20",
                }
            )
    a = sample.select(rows, 24, "week-1", TODAY)
    assert a == sample.select(list(reversed(rows)), 24, "week-1", TODAY)
    assert a != sample.select(rows, 24, "week-2", TODAY)
    assert len({r["id"] for r in a}) == 24
    assert {r["provider"] for r in a} == {"one", "two", "three"}
    assert {sample.stratum(r, TODAY)[2] for r in a} == {"0-7d", "31+d"}
    assert len(sample.select(rows, 1000, "week", TODAY)) == 60


def test_wilson():
    assert sample.wilson(0, 0) == {"estimate": None, "low": None, "high": None, "readable": 0}
    assert sample.wilson(0, 60)["high"] == pytest.approx(0.06017185)
    assert sample.wilson(3, 60)["estimate"] == 0.05


@pytest.mark.parametrize(
    "body,expected",
    [
        (b"Model: Test Model\nmodel.context window: 128000 tokens\n", "matched"),
        (b"Model: Test Model\nmodel.context window: 64000 tokens\n", "mismatched"),
        (b"JavaScript required", "shell_page"),
        (b"Model: Sibling Model\nmodel.context window: 128000 tokens\n", "unreadable"),
    ],
)
def test_plain_http_readers(catalogue, registry, body, expected):
    class HTTP:
        def fetch(self, url):
            assert url == "https://example.test/docs"
            return FetchResult("ok", status=200, body=body)

    catalogue.facts = catalogue.facts[1:]
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    if expected == "shell_page":
        assert report["shell_page"] == 1 and sum(report["counts"].values()) == 0
        return
    assert report["counts"][expected] == 1
    assert report["error_rate"]["readable"] == (0 if expected == "unreadable" else 1)


def test_mismatch_records_what_it_read(catalogue, registry):
    body = b"Model: Test Model\nmodel.context window: 64000 tokens\n"

    class HTTP:
        def fetch(self, url):
            return FetchResult("ok", status=200, body=body)

    catalogue.facts = catalogue.facts[1:]
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    (row,) = report["results"]
    assert row["outcome"] == "mismatched"
    assert "64000" in row["read_value"]
    assert row["read_value_truncated"] is False
    assert row["read_field"] == "value"
    assert row["diff_fields"] == ["value"]
    from decision.sources import fingerprint_bytes

    assert list(row["source_snapshots"].values()) == [fingerprint_bytes(body)]


def test_read_detail_truncates_prose():
    from decision.verify import Diff, Result

    long = "x" * (sample.READ_VALUE_LIMIT + 50)
    result = Result(
        target=None, outcome="mismatch",
        diffs=(Diff("conditions", None, None), Diff("value", "stored", long)),
    )
    detail = sample.read_detail(result, {"https://example.test/a": b"page"})
    assert detail["read_value"] == "x" * sample.READ_VALUE_LIMIT
    assert detail["read_value_truncated"] is True
    assert detail["diff_fields"] == ["conditions", "value"]
    empty = sample.read_detail(Result(target=None, outcome="mismatch"), {})
    assert empty["read_value"] is None and empty["read_value_truncated"] is False


def test_read_detail_withholds_a_cite_only_value(monkeypatch):
    from decision import retention
    from decision.verify import Diff, Result

    monkeypatch.setattr(retention, "cite_only_hosts", lambda: frozenset({"cite.example.test"}))
    result = Result(target=None, outcome="mismatch", diffs=(Diff("value", "a", "page text"),))
    held = sample.read_detail(result, {"https://cite.example.test/p": b"page"})
    assert held["read_value"] is None
    assert held["read_value_withheld"] == "cite-only"
    assert len(held["source_snapshots"]) == 1
    open_ = sample.read_detail(result, {"https://open.example.test/p": b"page"})
    assert open_["read_value"] == "page text"
    assert "read_value_withheld" not in open_


def test_matched_and_unreadable_carry_no_read_detail(catalogue, registry):
    catalogue.facts = catalogue.facts[1:]
    for outcome in ("matched", "unreadable"):
        report = sample.run(
            catalogue, registry, n=60, seed="week", as_of=TODAY,
            reader=lambda *a, o=outcome: (o, "r", {"read_value": "x"}),
        )
        assert "read_value" not in report["results"][0]


def test_primary_source_fetch_once(catalogue, registry):
    class HTTP:
        calls = 0

        def fetch(self, url):
            self.calls += 1
            return FetchResult("unreachable", error="secret-that-must-not-be-stored")

    http = HTTP()
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=http)
    assert http.calls == 1
    assert report["counts"] == {"matched": 0, "mismatched": 0, "unreadable": 2}
    assert "secret-that-must-not-be-stored" not in json.dumps(report)


@pytest.mark.parametrize(
    "url",
    [
        f"https://{REMOVED_HOSTS[0]}/test",
        f"https://{REMOVED_HOSTS[1]}/test",
        "https://user:password@example.test/docs",
        "https://example.test/?token=secret",
    ],
)
def test_refused_sources_never_fetched(catalogue, registry, url):
    class HTTP:
        def fetch(self, url):
            pytest.fail("refused source reached HTTP")

    catalogue.sources["src-lab-docs"]["url"] = url
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert report["counts"]["unreadable"] == 2
    assert url not in json.dumps(report)


def test_report_and_append_only_defects(catalogue, registry, tmp_path):
    inv = invariants.run(catalogue, registry, TODAY)
    inv["findings"] = [
        {"id": MID, "field": "model.context_window", "rule": "source_required", "severity": "error"}
    ]
    inv["errors"] = 1

    def reader(f, *args):
        return (
            ("unreadable", "no_reading")
            if f["field"] == "model.weights_openness"
            else ("mismatched", "difference")
        )

    sampled = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, reader=reader)
    report = {
        "as_of": TODAY.isoformat(),
        "engine_commit": "synthetic",
        "invariants": inv,
        "sample": sampled,
    }
    defects = tmp_path / "defects.jsonl"
    assert append_defects(defects, report) == 2
    first = defects.read_bytes()
    assert append_defects(defects, report) == 0
    assert defects.read_bytes() == first
    assert all(row["guard"] is None for row in map(json.loads, defects.read_text().splitlines()))
    md, payload = write(report, tmp_path)
    assert json.loads(payload.read_text())["sample"]["error_rate"]["estimate"] == 1
    assert "source_required" in md.read_text()
    assert MID not in summary(report)
    assert "mismatched: 1; unreadable: 1" in summary(report)
    with gzip.open(tmp_path / f"{TODAY}.findings.jsonl.gz", "rt") as f:
        assert list(map(json.loads, f)) == inv["findings"]


def test_defect_rotation_preserves_all_errors(catalogue, registry, tmp_path, monkeypatch):
    from scripts.data_trust import report as reporting

    monkeypatch.setattr(reporting, "MAX_DEFECT_BYTES", 400)
    findings = [
        {"id": str(i), "field": "field", "rule": "parse", "severity": "error"} for i in range(20)
    ]
    report = {"as_of": str(TODAY), "invariants": {"findings": findings}, "sample": {"results": []}}
    path = tmp_path / "defects.jsonl"
    assert append_defects(path, report) == 20
    logs = sorted(tmp_path.glob("defects*.jsonl"))
    before = {p.name: p.read_bytes() for p in logs}
    assert len(logs) > 1
    assert all(p.stat().st_size <= 400 for p in logs)
    assert append_defects(path, report) == 0
    assert {p.name: p.read_bytes() for p in logs} == before
    entries = [json.loads(line) for p in logs for line in p.read_text().splitlines()]
    assert {e["model/fact id"] for e in entries} == {str(i) for i in range(20)}


def test_redirect_to_excluded_source_never_sent():
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": f"https://{REMOVED_HOSTS[1]}/docs"})

    with httpx.Client(
        transport=httpx.MockTransport(respond), event_hooks={"request": [sample.guard_request]}
    ) as client:
        with pytest.raises(ValueError, match="refused source"):
            client.get("https://example.test/docs", follow_redirects=True)
    assert calls == ["https://example.test/docs"]


def test_command_outputs_report_before_error_exit(tmp_path, registry, monkeypatch, capsys):
    from scripts.data_trust import __main__ as command

    monkeypatch.setattr(command, "load_registry", lambda *a, **kw: registry)
    (tmp_path / "models").mkdir()
    (tmp_path / "benchmarks").mkdir()
    raw = fact("model", MID, "model.context_window", -2)
    (tmp_path / "models/card.md").write_text(
        "---\n"
        + yaml.safe_dump({"model_id": MID, "facts": [raw], "cost": {"input": -999}})
        + "---\n"
    )
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry/sources.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "sources": [
                    {
                        "id": "src-lab-docs",
                        "url": "https://example.test/docs",
                        "cited_regions": [{"id": "r1", "locator": {"kind": "page"}}],
                    }
                ],
            }
        )
    )
    assert (
        command.main(
            [
                "data",
                "--data-dir",
                str(tmp_path),
                "--json",
                "--date",
                str(TODAY),
                "--output-dir",
                str(tmp_path / "reports"),
            ]
        )
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["invariants"]["errors"] > 0
    assert "nonnegative" in {f["rule"] for f in payload["invariants"]["findings"]}
    assert (tmp_path / "reports" / f"{TODAY}.json").exists()
    assert len(payload["audit_code_sha256"]) == 64


def test_sample_mismatch_does_not_fail_command(tmp_path, catalogue, registry, monkeypatch, capsys):
    from scripts.data_trust import __main__ as command

    monkeypatch.setattr(command, "load_registry", lambda *a, **kw: registry)
    monkeypatch.setattr(command, "load", lambda root, *, source_root, **_: catalogue)
    monkeypatch.setattr(command, "calibrate", lambda *a: None)
    original = sample.run

    def fake_run(c, r, **kwargs):
        return original(c, r, **kwargs, reader=lambda *args: ("mismatched", "difference"))

    monkeypatch.setattr(command.sample, "run", fake_run)
    (tmp_path / "models").mkdir()
    (tmp_path / "benchmarks").mkdir()
    assert (
        command.main(["sample", "--data-dir", str(tmp_path), "--json", "--date", str(TODAY)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["sample"]["counts"]["mismatched"] == 2


def test_registry_source_and_board_enums(catalogue, registry):
    catalogue.sources["src-lab-docs"]["fetch"] = "firecrawl"
    catalogue.boards["test_board"] = {"metric": {"direction": "invalid"}}
    catalogue.models[MID]["lifecycle"] = "invalid"
    assert {"source_schema", "benchmark_schema", "model_schema"} <= rules(catalogue, registry)


def test_editorial_card_metadata_is_not_a_research_claim(tmp_path):
    (tmp_path / "models").mkdir()
    raw = {
        "model_id": MID,
        "card_schema_version": "3.0",
        "card_author": "editor",
        "card_created": "2026-09-01",
        "card_updated": "2026-09-20",
        "cost": {"input": 2},
    }
    (tmp_path / "models/card.md").write_text("---\n" + yaml.safe_dump(raw) + "---\n")
    assert [(f["field"], f["value"]) for f in load(tmp_path).facts] == [("cost.input", 2)]


def test_url_only_source_uses_page_reader(catalogue, registry):
    class HTTP:
        def fetch(self, url):
            return FetchResult(
                "ok",
                body=b"Model: Test Model\nmodel.context window: 128000 tokens\n",
                content_type="text/plain",
            )

    catalogue.facts = catalogue.facts[1:]
    catalogue.facts[0]["sources"] = []
    catalogue.facts[0]["source_url"] = "https://example.test/docs"
    assert (
        sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())["counts"][
            "matched"
        ]
        == 1
    )


def test_legacy_is_coverage_only(catalogue, registry):
    from scripts.data_trust.catalogue import _legacy

    _legacy(catalogue, {"cost": {"input": -5}, "benchmarks": {"scores": {"old": 999}}}, MID)
    result = invariants.run(catalogue, registry, TODAY)
    assert result["errors"] == 0
    assert result["facts"] == 2
    assert result["legacy_provenance"]["fields"] == 2
    assert result["legacy_provenance"]["sourced"] == 0
    assert result["legacy_provenance"]["by_family"]["cost"]["share"] == 0
    assert not any("#legacy:" in f["id"] for f in result["findings"])


def test_offering_rule_is_warning_until_model_266(catalogue, registry):
    catalogue.facts = catalogue.facts[1:]
    result = invariants.run(catalogue, registry, TODAY)
    assert result["errors"] == 0
    assert result["findings"] == [
        {
            "id": MID,
            "field": "model.weights_openness",
            "rule": "offering_or_verified_open_weights",
            "severity": "warning",
        }
    ]
    assert "#456" in result["offering_rule_status"]


def test_sample_excludes_legacy_unsourced_and_unknown(catalogue, registry):
    from scripts.data_trust.catalogue import _legacy

    _legacy(catalogue, {"context": 100}, MID)
    catalogue.facts[0]["sources"] = []
    result = sample.run(
        catalogue, registry, n=60, seed="week", as_of=TODAY, reader=lambda *a: ("matched", "read")
    )
    assert result["sampled"] == 1
    assert result["results"][0]["field"] == "model.context_window"


def test_collector_metadata_is_preserved(catalogue, registry):
    from dataclasses import replace

    f = catalogue.facts[1]
    original = replace(
        sample.claim_for(f, catalogue, registry), label="Context window", names=("Published Alias",)
    )
    catalogue.claims[("fact", f["id"])] = original
    assert sample.claim_for(f, catalogue, registry).label == "Context window"
    assert sample.claim_for(f, catalogue, registry).names == ("Published Alias",)
    f["value"] = 256000
    assert sample.claim_for(f, catalogue, registry).value == 256000


def test_reader_coverage_probes_llm_facts(catalogue, registry, monkeypatch, tmp_path):
    from decision.sources import CopyStore
    from scripts.data_trust import sample as sampling

    store = CopyStore(tmp_path)
    ref = store.put(
        b"Model: Test Model\nmodel.context window: 128000 tokens\n"
        b"model.weights openness: open_weights\n",
        source_url="https://fixture.example/")
    for f in catalogue.facts:
        f["sources"][0]["snapshot_ref"] = ref
    monkeypatch.setattr(sampling, "CopyStore", lambda *a: store)
    result = sampling.reader_coverage(catalogue, registry, TODAY)
    assert result["served"] == 2
    assert result["with_reader"] == 2
    assert result["share"] == 1


def test_projections_reuse_existing_extractors(catalogue, registry, monkeypatch):
    from dataclasses import replace

    from scripts.accuracy import _PROJECTIONS

    claim = replace(
        sample.claim_for(catalogue.facts[1], catalogue, registry),
        collector=sample.VerificationActor(
            agent="collector", model_family="family-a", method="hf-result-projection@1"
        ),
    )
    monkeypatch.setitem(_PROJECTIONS, "hf-result-projection@1", lambda url, body: b"projected")
    assert sample.project(claim, "https://example.test/results.json", b"raw", TODAY) == b"projected"


def test_calibration_uses_engine_admission(catalogue, registry, monkeypatch, tmp_path):
    from decision import snapshot
    from scripts.data_trust.catalogue import _legacy

    held = copy.deepcopy(catalogue.facts[1])
    held.update(id="held", field="model.max_output_tokens", facet="model.max_output_tokens")
    held["verification"]["outcome"] = "unreachable"
    catalogue.facts.append(held)
    _legacy(catalogue, {"benchmarks": {"scores": {"old": 999}}}, MID)
    inputs = snapshot.SnapshotInputs(
        models=[
            {
                "id": MID,
                "lifecycle": "active",
                "facts": [
                    {
                        k: f[k]
                        for k in (
                            "id",
                            "subject",
                            "facet",
                            "state",
                            "value",
                            "sources",
                            "verification",
                        )
                    }
                    for f in catalogue.facts
                    if f["kind"] == "fact"
                ],
            }
        ],
        sources={sid: row["url"] for sid, row in catalogue.sources.items()},
    )
    monkeypatch.setattr(snapshot, "collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    assert {f["field"] for f in catalogue.facts} == {
        "model.weights_openness",
        "model.context_window",
    }
    assert {f["id"] for f in catalogue.legacy} == {"held", f"{MID}#legacy:benchmarks.scores.old"}
    result = invariants.run(catalogue, registry, TODAY)
    assert result["errors"] == 0
    assert result["legacy_provenance"]["fields"] == 2
    assert result["legacy_provenance"]["sourced"] == 1


def test_calibration_keeps_vendor_hardware_out_of_verified_facts(
    catalogue, registry, monkeypatch, tmp_path
):
    from decision import snapshot

    inputs = snapshot.SnapshotInputs(
        models=[{
            "id": MID, "lifecycle": "active",
            "facts": [
                fact("model", MID, "model.weights_openness", "open_weights"),
                fact("model", MID, "model.context_window", 128000),
            ],
        }],
        hardware=[{
            "id": "test-device",
            "memory": {"capacity_gb": 128, "bandwidth_gb_s": 273},
            "figures_are": "vendor-specification",
            "verified_at": "2026-09-20",
            "sources": ["https://example.test/docs"],
        }],
        sources={sid: row["url"] for sid, row in catalogue.sources.items()},
    )
    built = snapshot.build_snapshot(inputs, registry=registry, as_of=TODAY)
    index = snapshot.load_built_snapshot(built)
    hardware = index.record("hardware:test-device#memory")
    assert hardware["kind"] == "hardware"
    assert hardware["device"] == "test-device"
    assert hardware["memory"] == {"capacity_gb": 128, "bandwidth_gb_s": 273}
    assert hardware["sources"] == [{"source_id": "src-lab-docs"}]
    assert "verification" not in hardware

    monkeypatch.setattr(snapshot, "collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    assert {f["id"] for f in catalogue.facts} == {
        "test/model#model.weights_openness",
        "test/model#model.context_window",
    }
    assert catalogue.served_counts["facts"] == 2
    assert catalogue.served_counts["evidence"] == 0
    assert invariants.run(catalogue, registry, TODAY)["errors"] == 0


@pytest.fixture
def lab_catalogue(catalogue, registry, monkeypatch, tmp_path):
    from decision.labs import Lab
    from decision.snapshot import SnapshotInputs
    from tests.snapshot_records import offering, verification

    lab = Lab(
        id="test", entity="Synthetic Lab", parent_entity=None,
        note="Synthetic jurisdiction record.", read_date=TODAY.isoformat(),
        state="known", value=("US",),
        sources=tuple(fact("model", "lab:test", "origin.lab_jurisdiction", ["US"])["sources"]),
    )
    catalogue.models["test/second"] = {"model_id": "test/second"}
    inputs = SnapshotInputs(
        models=[{
            "id": mid, "lifecycle": "active",
            "facts": [
                fact("model", mid, "model.weights_openness", "open_weights"),
                fact("model", mid, "model.context_window", 128000),
            ],
        } for mid in (MID, "test/second")],
        offerings=[offering(MID, facts=[
            fact("offering", "sambanova/test/model/global/standard", "offering.price.input", 1),
        ])],
        labs={"test": lab},
        sources={sid: row["url"] for sid, row in catalogue.sources.items()},
        verifications=[verification("fact", "lab:test#origin.lab_jurisdiction", value=["US"])],
    )
    monkeypatch.setattr("decision.snapshot.collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    return catalogue


def test_calibration_resolves_shared_lab_facts_without_adding_candidates(lab_catalogue, registry):
    assert invariants.run(lab_catalogue, registry, TODAY)["findings"] == []
    jurisdiction = [f for f in lab_catalogue.facts if f["field"] == "origin.lab_jurisdiction"]
    assert [(f["id"], f["subject"], f["subject_id"]) for f in jurisdiction] == [
        ("lab:test#origin.lab_jurisdiction", {"kind": "model", "id": "lab:test"}, "lab:test"),
    ]
    assert set(lab_catalogue.labs) == {"lab:test"}
    assert set(lab_catalogue.models) == {"test/model", "test/second"}
    assert set(lab_catalogue.offerings) == {"sambanova/test/model/global/standard"}
    assert lab_catalogue.served_counts["models"] == 2
    assert lab_catalogue.served_counts["offerings"] == 1
    assert lab_catalogue.served_counts["facts"] == 6


@pytest.mark.parametrize("subject", ["lab:missing", "lab:test-suffix", "test"])
def test_unknown_lab_subject_still_errors(lab_catalogue, registry, monkeypatch, tmp_path, subject):
    """A jurisdiction fact on a model must name that model.

    AUD-01-F1 rejects the fact at snapshot build, before the catalogue
    invariant can report ``subject_resolves``. A known lab still inherits
    through ``Lab.fact()`` after the owner check; see
    ``test_calibration_resolves_shared_lab_facts_without_adding_candidates``.
    """
    from dataclasses import replace

    from decision.snapshot import SnapshotBuildError, collect_repo

    inputs = collect_repo(tmp_path)
    lab_catalogue.models["other/model"] = {"model_id": "other/model"}
    inputs = replace(
        inputs,
        models=[*inputs.models, {
            "id": "other/model", "lifecycle": "active",
            "facts": [
                fact("model", "other/model", "model.weights_openness", "open_weights"),
                fact("model", subject, "origin.lab_jurisdiction", ["US"]),
            ],
        }],
    )
    monkeypatch.setattr("decision.snapshot.collect_repo", lambda root, **_: inputs)
    with pytest.raises(SnapshotBuildError, match="must name its actual owner"):
        calibrate(lab_catalogue, tmp_path, registry, TODAY)


def test_fresh_html_uses_html_normaliser(catalogue, registry):
    class HTTP:
        def fetch(self, url):
            return FetchResult(
                "ok",
                content_type="text/html",
                body=b"<html><body><p>Model: Test Model</p>"
                b"<p>model.context window: 128000 tokens</p></body></html>",
            )

    catalogue.facts = catalogue.facts[1:]
    result = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert result["counts"]["matched"] == 1


def test_primary_fallback_and_fetch_cache(catalogue, registry):
    catalogue.sources["fallback"] = {
        **catalogue.sources["src-lab-docs"],
        "id": "fallback",
        "url": "https://example.test/fallback",
    }
    f = catalogue.facts[1]
    f["sources"].append({**f["sources"][0], "source_id": "fallback"})
    catalogue.facts = [f]
    calls = []

    class HTTP:
        def fetch(self, url):
            calls.append(url)
            body = (
                b"Nothing to read"
                if url.endswith("docs")
                else b"Model: Test Model\nmodel.context window: 128000 tokens\n"
            )
            return FetchResult("ok", body=body)

    result = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert result["counts"]["matched"] == 1
    assert len(calls) == 2


def test_ignored_prose_cannot_fail_calibrated_audit(catalogue, registry, monkeypatch, tmp_path):
    from decision import snapshot
    from scripts.data_trust.catalogue import Finding

    catalogue.findings.append(Finding("models/editorial.md", "model_id", "missing_id"))
    inputs = snapshot.SnapshotInputs(models=[{"id": MID, "lifecycle": "active", "facts": []}])
    monkeypatch.setattr(snapshot, "collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    assert invariants.run(catalogue, registry, TODAY)["errors"] == 0


@pytest.mark.parametrize(
    "score,volatility,date_type,outcome",
    [
        (0.9, "live", "evaluated", "matched"),
        (0.9, "live", "published", "matched"),
        (0.8, "live", "evaluated", "mismatched"),
        (0.9, "static", "published", "mismatched"),
    ],
)
def test_live_observation_date_is_not_a_value_error(
    catalogue, registry, score, volatility, date_type, outcome
):
    from dataclasses import replace

    from tests.snapshot_records import evidence

    row = evidence(MID, "mteb_eng_v2", 90, source="src-lab-docs", day="2026-09-01")
    row["date_type"] = date_type
    catalogue.facts = []
    _records(catalogue, [row], MID, "evidence", catalogue.models[MID])
    f = catalogue.facts[0]
    claim = replace(sample.claim_for(f, catalogue, registry), label="mean_task")
    catalogue.claims[("evidence", f["id"])] = claim
    catalogue.sources["src-lab-docs"].update(
        url="https://mteb-leaderboard-backend.hf.space/v1/test", volatility=volatility
    )

    class HTTP:
        def fetch(self, url):
            return FetchResult(
                "ok",
                body=json.dumps(
                    {"rows": [{"model": {"name": "Test Model"}, "meanTask": score}]}
                ).encode(),
            )

    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert report["counts"][outcome] == 1
    if outcome == "matched":
        assert report["results"][0]["reason"] == "observation_date_advanced"


DATED_OFFERING = "sambanova/test/model/global/standard"
DATED_FACET = "offering.price.input"


def dated_price(value, *, start=None, until=None, hash_period=True):
    """A MODEL-394 scheduled price whose verification binds its period, as the verifier does."""
    from tests.snapshot_records import verification

    row = fact("offering", DATED_OFFERING, DATED_FACET, value)
    row["id"] += f"@through-{until}" if until else f"@{start}"
    if start:
        row["effective_from"] = start
    if until:
        row["effective_until"] = until
    hashed = {"value": value, "effective_from": start, "effective_until": until}
    row["verification"] = verification(
        "fact", row["id"], day="2026-09-18", value=hashed if hash_period else value
    )
    return row


def calibrate_dated(catalogue, registry, monkeypatch, tmp_path, rows):
    from decision.snapshot import SnapshotInputs
    from tests.snapshot_records import offering

    inputs = SnapshotInputs(
        models=[{
            "id": MID, "lifecycle": "active",
            "facts": [
                fact("model", MID, "model.weights_openness", "open_weights"),
                fact("model", MID, "model.context_window", 128000),
            ],
        }],
        offerings=[offering(MID, facts=rows)],
        sources={sid: row["url"] for sid, row in catalogue.sources.items()},
    )
    monkeypatch.setattr("decision.snapshot.collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    return [f for f in catalogue.facts if f["field"] == DATED_FACET]


def test_dated_price_verification_dates_the_served_period(
    catalogue, registry, monkeypatch, tmp_path
):
    """MODEL-422: the 2026-10-19 audit flagged verified Vertex price periods as undated."""
    served = calibrate_dated(catalogue, registry, monkeypatch, tmp_path, [
        dated_price(0.75, until="2026-12-31"),
        dated_price(1.5, start="2027-01-01"),
    ])
    assert [(f["id"], f["value"], f["read_date"]) for f in served] == [
        (f"{DATED_OFFERING}#{DATED_FACET}@through-2026-12-31", 0.75, "2026-09-18"),
    ]
    assert served[0]["verification"]["outcome"] == "verified"
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []


def test_dated_price_verification_of_the_bare_value_does_not_count(catalogue, registry):
    catalogue.facts = []
    row = dated_price(0.75, until="2026-12-31", hash_period=False)
    _records(catalogue, [row], DATED_OFFERING, "fact", {})
    assert [(f["read_date"], f["verification"]) for f in catalogue.facts] == [(None, {})]


def test_sampled_dated_price_keeps_its_period(catalogue, registry, monkeypatch, tmp_path):
    from dataclasses import replace

    served = calibrate_dated(catalogue, registry, monkeypatch, tmp_path, [
        dated_price(0.75, until="2026-12-31"),
        dated_price(1.5, start="2027-01-01"),
    ])
    claim = sample.claim_for(served[0], catalogue, registry)
    assert claim.value == 0.75
    assert claim.conditions == {"effective_until": "2026-12-31"}

    collected = replace(claim, label="Input price")
    catalogue.claims[("fact", served[0]["id"])] = collected
    assert sample.claim_for(served[0], catalogue, registry) is collected
    catalogue.claims[("fact", served[0]["id"])] = replace(
        collected, conditions={"effective_from": "2027-01-01"}
    )
    assert sample.claim_for(served[0], catalogue, registry).conditions == {
        "effective_until": "2026-12-31"
    }


def calibrate_row(catalogue, registry, monkeypatch, tmp_path, refs, *, verified=True):
    """Calibrate one context-window fact citing ``refs``: (source_id, retrieved_at, resolved).

    Returns the served record, or None when the snapshot kept the fact out, and the raw row.
    """
    from decision.snapshot import SnapshotInputs

    catalogue.sources["src-xai"] = {
        "id": "src-xai",
        "url": "https://docs.x.ai/docs/models",
        "normaliser": "text-default",
        "cited_regions": [{"id": "r1", "locator": {"kind": "page"}}],
    }
    row = fact("model", MID, "model.context_window", 128000, source=refs[0][0])
    template = row["sources"][0]
    row["sources"] = []
    for source_id, retrieved_at, resolved in refs:
        ref = {**template, "source_id": source_id}
        if retrieved_at is not None:
            ref["retrieved_at"] = retrieved_at
        if resolved:
            ref["resolved_urls"] = list(resolved)
        row["sources"].append(ref)
    if not verified:
        row.pop("verification")
    inputs = SnapshotInputs(
        models=[{
            "id": MID, "lifecycle": "active",
            "facts": [fact("model", MID, "model.weights_openness", "open_weights"), row],
        }],
        sources={sid: source["url"] for sid, source in catalogue.sources.items()},
    )
    monkeypatch.setattr("decision.snapshot.collect_repo", lambda root, **_: inputs)
    calibrate(catalogue, tmp_path, registry, TODAY)
    served = [f for f in catalogue.facts if f["field"] == "model.context_window"]
    assert len(served) <= 1
    return (served[0] if served else None), row


def calibrate_refs(catalogue, registry, monkeypatch, tmp_path, refs, *, verified=True):
    served, _row = calibrate_row(catalogue, registry, monkeypatch, tmp_path, refs,
                                 verified=verified)
    assert served["citation"]["status"] == "cited"
    return served


def audit_as_cited(catalogue, row):
    """Feed ``row`` to the audit cited over every ref, as the snapshot cited it before MODEL-420.

    The audit decides cite-only status from registered URLs itself (MODEL-422),
    so it must still flag such a record if one ever reached it.
    """
    citation = {"status": "cited", "sources": [
        {"source_id": ref["source_id"], "url": catalogue.sources[ref["source_id"]]["url"],
         "snapshot_ref": ref["snapshot_ref"], "retrieved_at": ref.get("retrieved_at"),
         **({"resolved_urls": ref["resolved_urls"]} if ref.get("resolved_urls") else {})}
        for ref in row["sources"]
    ]}
    _records(catalogue, [{**row, "verification": None, "citation": citation}], MID, "fact",
             catalogue.models[MID])
    [audited] = [f for f in catalogue.facts if f["field"] == "model.context_window"]
    return audited


def assert_only_read_date_required(catalogue, registry):
    result = invariants.run(catalogue, registry, TODAY)
    assert result["errors"] == 1
    assert {(f["rule"], f["severity"]) for f in result["findings"]} == {
        ("read_date_required", "error"),
    }


def calibrate_cited(catalogue, registry, monkeypatch, tmp_path, retrieved_at):
    """A MODEL-411 cite-only fact with an old verification left in frozen data."""
    return calibrate_refs(
        catalogue, registry, monkeypatch, tmp_path, [("src-xai", retrieved_at, ())]
    )


def test_cited_fact_is_dated_by_its_retrieval_not_an_old_verification(
    catalogue, registry, monkeypatch, tmp_path
):
    """MODEL-422: engine main serves x.ai and Perplexity facts cite-only (MODEL-411)."""
    served = calibrate_cited(
        catalogue, registry, monkeypatch, tmp_path, "2026-09-19T23:30:00-04:00"
    )
    assert (served["read_date"], served["verification"]) == ("2026-09-20", {})
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []


def test_undated_cited_fact_warns_instead_of_failing_the_audit(
    catalogue, registry, monkeypatch, tmp_path
):
    served = calibrate_cited(catalogue, registry, monkeypatch, tmp_path, None)
    assert (served["read_date"], served["verification"]) == (None, {})
    result = invariants.run(catalogue, registry, TODAY)
    assert result["errors"] == 0
    assert result["findings"] == [{
        "id": f"{MID}#model.context_window",
        "field": "model.context_window",
        "rule": "citation_undated",
        "severity": "warning",
    }]


XAI_REDIRECT = ("https://docs.x.ai/docs/models",)


def test_authored_resolved_url_dates_a_retainable_source_and_drops_its_verification(
    catalogue, registry, monkeypatch, tmp_path
):
    """Review probe: a card's resolved_urls cannot make a retainable source cite-only."""
    served, row = calibrate_row(catalogue, registry, monkeypatch, tmp_path, [
        ("src-lab-docs", "2026-09-19T12:00:00+00:00", XAI_REDIRECT),
    ])
    # MODEL-420: the snapshot serves it only as verified, dated by that verification.
    assert "citation" not in served
    assert (served["read_date"], served["verification"]["outcome"]) == ("2026-09-20", "verified")
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []
    catalogue.facts = [f for f in catalogue.facts if f is not served]
    audited = audit_as_cited(catalogue, row)
    assert (audited["read_date"], audited["verification"]) == (None, {})
    assert_only_read_date_required(catalogue, registry)


def test_authored_resolved_url_without_retrieval_reaches_the_warning(
    catalogue, registry, monkeypatch, tmp_path
):
    """Review probe: citation_undated is only for registered cite-only sources."""
    served, row = calibrate_row(catalogue, registry, monkeypatch, tmp_path, [
        ("src-lab-docs", None, XAI_REDIRECT),
    ], verified=False)
    assert served is None  # MODEL-420: unverified, so the snapshot quarantines it
    audit_as_cited(catalogue, row)
    assert_only_read_date_required(catalogue, registry)


def test_latest_retrieval_can_come_from_the_retainable_source(
    catalogue, registry, monkeypatch, tmp_path
):
    """Review probe: a mixed fact is cited, and a retainable source's retrieval does not date it."""
    served, _row = calibrate_row(catalogue, registry, monkeypatch, tmp_path, [
        ("src-xai", "2026-01-01T00:00:00+00:00", ()),
        ("src-lab-docs", "2026-09-19T12:00:00+00:00", ()),
    ], verified=False)
    # MODEL-439: the snapshot admits a mixed fact as cited, keeping every ref.
    assert served["citation"]["status"] == "cited"
    assert served["verification"] == {}
    assert [ref["source_id"] for ref in served["citation"]["sources"]] == [
        "src-xai", "src-lab-docs"]
    # The newer retrieval (2026-09-19) belongs to the retainable ref, which still
    # needs a verification of this value, so it dates nothing and the audit asks for one.
    assert served["read_date"] is None
    assert_only_read_date_required(catalogue, registry)


def test_mixed_fact_is_dated_by_its_logged_verification(
    catalogue, registry, monkeypatch, tmp_path
):
    """A matching log verification still dates a mixed fact that is served as cited."""
    from tests.snapshot_records import verification

    fid = f"{MID}#model.context_window"
    catalogue.verifications[("fact", fid)] = verification("fact", fid, day="2026-09-17")
    served, _row = calibrate_row(catalogue, registry, monkeypatch, tmp_path, [
        ("src-xai", "2026-09-19T12:00:00+00:00", ()),
        ("src-lab-docs", None, ()),
    ])
    # MODEL-439: served as cited, not machine-verified, with both refs kept.
    assert served["citation"]["status"] == "cited"
    assert served["verification"] == {}
    assert [ref["source_id"] for ref in served["citation"]["sources"]] == [
        "src-xai", "src-lab-docs"]
    # The audit still dates it by the logged verification (2026-09-17), not by the
    # cite-only ref's newer retrieval (2026-09-19), so nothing is flagged.
    assert served["read_date"] == "2026-09-17"
    assert invariants.run(catalogue, registry, TODAY)["findings"] == []


@pytest.fixture
def balance_catalogue(catalogue):
    catalogue.boards['balance'] = {'metric': {'name': 'balance', 'unit': 'USD', 'max_score': None}}
    catalogue.facts = [{**catalogue.facts[1], 'kind': 'evidence', 'id': 'balance-record',
                        'field': 'balance', 'unit': 'USD', 'value': -1.0}]
    return catalogue


@pytest.mark.parametrize('score', [-1.0, -20.0, -300.0])
def test_trust_audit_agrees_with_open_scale_admission(balance_catalogue, registry, score):
    from schema.benchmark_values import validate_value

    c = balance_catalogue
    c.facts[0]['value'] = score
    validate_value(score, 'USD', c.boards['balance']['metric'])
    assert 'benchmark_range' not in rules(c, registry)


def test_trust_range_classes_agree_with_open_scale_admission(balance_catalogue):
    rows = [{**balance_catalogue.facts[0], 'value': score} for score in [-1.0, -20.0, -300.0]]
    assert invariants.range_classes(rows, balance_catalogue) == {}


@pytest.mark.parametrize('metric,score,accepted', [
    ({'unit': 'fraction', 'max_score': 1}, -0.1, False),
    ({'unit': '%', 'max_score': 100}, -1, False),
    ({'unit': 'USD', 'min_score': -2}, -3, False),
    ({'unit': 'USD', 'min_score': -2}, -2, True),
    ({'unit': 'USD', 'max_score': 10}, 11, False),
    ({'unit': 'USD', 'max_score': 10}, -20, True),
    ({'unit': 'USD', 'min_score': None, 'max_score': None}, -20, True),
    ({'unit': 'p-MRR (x100)'}, -100, True),
    ({'unit': 'p-MRR (x100)', 'min_score': -200, 'max_score': 200}, -101, False),
    ({'unit': 'p-MRR (x100)', 'min_score': -5, 'max_score': 5}, -6, False),
    ({'unit': 'p-MRR (x100)', 'min_score': -5, 'max_score': 5}, 6, False),
])
@pytest.mark.parametrize('boundary', ['served', 'classes'])
def test_trust_range_matches_declared_bounds(balance_catalogue, registry, metric, score, accepted, boundary):
    from schema.benchmark_values import validate_value

    c = balance_catalogue
    c.boards['balance']['metric'] = metric
    c.facts[0].update(value=score, unit=metric['unit'])
    if accepted:
        validate_value(score, metric['unit'], metric)
    else:
        with pytest.raises(ValueError, match='range'):
            validate_value(score, metric['unit'], metric)
    if boundary == 'served':
        assert ('benchmark_range' in rules(c, registry)) is not accepted
    else:
        assert invariants.range_classes(c.facts, c) == ({} if accepted else {'balance': 1})


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_trust_open_scale_keeps_nonfinite_diagnostics(balance_catalogue, registry, value):
    balance_catalogue.facts[0]['value'] = value
    assert 'finite_number' in rules(balance_catalogue, registry)


def test_trust_open_scale_keeps_unit_diagnostic(balance_catalogue, registry):
    balance_catalogue.facts[0].update(value=1, unit='fraction')
    assert 'benchmark_unit' in rules(balance_catalogue, registry)


# --- MODEL-509 -----------------------------------------------------------------------------------


@pytest.mark.parametrize("row, reason", [
    ({"field": "terminal_bench_v4_0"}, "board no longer published"),
    ({"field": "frontiercode_v1_1"}, "board no longer published"),
    ({"field": "frontiercode_v1_1", "not_published_since": "2026-12-14"}, "not_published_since"),
    ({"field": "terminal_bench_v4_1", "not_published_since": "2026-10-01"}, "not_published_since"),
    ({"field": "terminal_bench_v4_0", "not_published_since": "2026-10-01"}, "not_published_since"),
    ({"field": "terminal_bench_v3"}, "board version not named by an audited field"),
    ({"field": "terminal_bench_v4_1"}, None),
    ({"field": "terminal_bench_v4_1", "not_published_since": None}, None),
    ({"field": "swe_bench_verified"}, None),
])
def test_unauditable_rows(row, reason):
    assert sample.unauditable(row) == reason


def test_skipped_rows_are_never_fetched_and_are_not_in_sampled(catalogue, registry):
    catalogue.facts[0]["field"] = "terminal_bench_v4_0"

    class HTTP:
        def fetch(self, url):
            return FetchResult("unreachable", error="HTTP 503")

    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert report["skipped"] == {"board no longer published": 1}
    assert report["selected"] == 2 and report["sampled"] == 1
    assert report["counts"] == {"matched": 0, "mismatched": 0, "unreadable": 1}


def test_a_refused_hop_is_its_own_count(catalogue, registry):
    class HTTP:
        def fetch(self, url):
            return FetchResult("unreachable", error="redirect_unclassified:unknown.example")

    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert report["redirect_unclassified"] == 2
    assert report["counts"]["unreadable"] == 0
    assert {r["reason"] for r in report["results"]} == {
        "redirect_unclassified:src-lab-docs:unknown.example"}
    assert "terms register (redirect_unclassified): 2" in summary(
        {"sample": report, "invariants": {"facts": 0, "errors": 0, "warnings": 0, "models": 0,
                                          "offerings": 0}})


ARENA = (
    "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset/resolve/main/"
    "text_style_control/latest-00000-of-00001.parquet"
)
SHA_A, SHA_B = "a" * 40, "b" * 40


def test_arena_revision_helpers():
    assert sample.at_revision(ARENA, SHA_A) == ARENA.replace("/main/", f"/{SHA_A}/")
    assert sample.at_revision("https://example.test/main/", SHA_A) == "https://example.test/main/"
    assert sample.stored_revision({}, [ARENA]) is None
    assert sample.stored_revision({}, [sample.at_revision(ARENA, SHA_A)]) == SHA_A
    assert sample.stored_revision({"benchmark_version": "text, revision 1880DBEBFF5B"}, [ARENA]) == "1880dbebff5b"
    assert sample.stored_revision({"configuration": "x. Revision " + SHA_B}, [ARENA]) == SHA_B
    commits = [("n" * 40, "2026-11-17T04:00:00.000Z"), (SHA_B, "2026-11-16T23:59:59.000Z"),
               (SHA_A, "2026-11-15T04:00:00.000Z")]
    assert sample.revisions_by({"observed_at": "2026-11-16"}, commits) == [SHA_B]
    assert sample.revisions_by({"observed_at": "2026-11-01"}, commits) == []


class Commits:
    def __init__(self, commits):
        self.body = json.dumps([{"id": s, "date": d} for s, d in commits]).encode()

    def fetch(self, url):
        page = self.body if url == sample.ARENA_COMMITS else b"[]"
        return FetchResult("ok", status=200, body=page)


def _arena_reread(monkeypatch, row, outcomes):
    """``outcomes`` maps the pinned revision (None: the latest board) to a read result."""
    seen = []

    def read(f, c, registry, fetcher, store, fetched, today, pin=None):
        seen.append(pin)
        return outcomes[pin]

    monkeypatch.setattr(sample, "_read", read)
    monkeypatch.setattr(sample, "source_urls", lambda f, c: [ARENA])
    fetcher = Commits([(SHA_B, "2026-11-16T10:00:00.000Z"), (SHA_A, "2026-11-10T10:00:00.000Z")])
    out = sample.reread(row, None, None, fetcher, None, {}, TODAY)
    return out, seen


DIFF = ("mismatched", "deterministic_difference", {"read_value": "1"})


def test_arena_row_that_matched_when_read_is_source_moved(monkeypatch):
    row = {"field": "arena_x", "observed_at": "2026-11-16"}
    out, seen = _arena_reread(monkeypatch, row, {None: DIFF, SHA_B: ("matched", "deterministic_read")})
    assert out[:2] == ("source_moved", "board_changed_after_read")
    assert seen == [None, SHA_B]


def test_arena_row_matching_no_revision_is_a_mismatch(monkeypatch):
    row = {"field": "arena_x", "observed_at": "2026-11-16"}
    out, _ = _arena_reread(monkeypatch, row, {None: DIFF, SHA_B: DIFF})
    assert out[0] == "mismatched"


def test_arena_row_with_a_stored_revision_is_compared_at_it(monkeypatch):
    row = {"field": "arena_x", "observed_at": "2026-11-16", "configuration": f"Revision {SHA_A}."}
    out, seen = _arena_reread(monkeypatch, row, {SHA_A: ("matched", "deterministic_read")})
    assert out[0] == "matched" and seen == [SHA_A]
    short = {**row, "configuration": "Revision " + SHA_A[:12]}
    out, seen = _arena_reread(monkeypatch, short, {SHA_A: DIFF})
    assert out[0] == "mismatched" and seen == [SHA_A]


def test_source_moved_is_counted_apart_from_the_error_rate(catalogue, registry):
    catalogue.facts = catalogue.facts[1:]
    answers = iter([("matched", "deterministic_read"), ("source_moved", "board_changed_after_read", {})])

    def reader(*args):
        return next(answers)

    catalogue.facts = [catalogue.facts[0], {**catalogue.facts[0], "id": "other#id"}]
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, reader=reader)
    assert report["source_moved"] == 1
    assert report["counts"] == {"matched": 1, "mismatched": 0, "unreadable": 0}
    assert report["error_rate"]["readable"] == 1
    assert report["sampled"] == 2
    assert {r["outcome"] for r in report["results"]} == {"matched", "source_moved"}


@pytest.mark.parametrize("content_type,recipe", [
    ("application/json", "json-default"), ("application/vnd.api+json; charset=utf-8", "json-default"),
    ("text/html; charset=utf-8", "html-default"), ("", "html-default"),
    ("text/plain", "text-default"), ("text/csv", "text-default"),
])
def test_m519_the_shell_rule_reads_each_reply_with_its_own_recipe(content_type, recipe):
    assert sample._shell_normaliser(content_type) == recipe


@pytest.mark.parametrize("content_type,shell", [("application/json", 0), ("text/html", 1)])
def test_m519_a_short_json_reply_is_read_not_refused_as_a_shell(
        catalogue, registry, content_type, shell):
    class HTTP:
        def fetch(self, url):
            return FetchResult("ok", status=200, body=b'{"context":1}', content_type=content_type)

    catalogue.facts = catalogue.facts[1:]
    report = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY, fetcher=HTTP())
    assert report["shell_page"] == shell


def _verified(group_field, when, kind="fact"):
    return {"kind": kind, "field": group_field, "verification": {"date": when}}


def test_trust_line_counts_stale_by_group_and_change(tmp_path):
    c = Catalogue(
        facts=[
            _verified("model.context_window", "2026-06-01"),  # 111 days: older than 90
            _verified("model.context_window", "2026-09-10"),
            _verified("offering.price.input", "2026-08-01"),  # 50 days: older than 45
            _verified("offering.price.input", "2026-09-01"),
            _verified(None, "2026-09-19", kind="evidence"),
            {"kind": "fact", "field": "model.x", "verification": {}},  # not verified
        ]
    )
    s = trust_line.stale(c, TODAY, 90, 45)
    assert (s["verified"], s["older"]) == (5, 2)
    assert s["by_group"]["offering price"] == {"verified": 2, "older": 1}
    assert s["by_group"]["benchmark evidence"] == {"verified": 1, "older": 0}
    assert trust_line.stale(c, TODAY, 200, 200)["older"] == 0  # the age line is a parameter
    line = trust_line.compute(c, tmp_path, TODAY, 90, 45)
    assert line["moved_hosts"] == {"recorded": False, "moved": 0, "source_ids": []}
    assert "not recorded yet" in trust_line.text(line)
    first = trust_line.with_change(line, tmp_path, TODAY)
    assert first["change"] is None
    (tmp_path / "2026-09-13.json").write_text(
        json.dumps({"trust_line": {**line, "stale": {**line["stale"], "older": 5}}})
    )
    later = trust_line.with_change(line, tmp_path, TODAY)
    assert later["change"]["stale"] == -3 and later["previous"] == "2026-09-13"
    assert "(-3 since 2026-09-13)" in trust_line.text(later)


def test_trust_line_final_host_and_report(catalogue, registry, tmp_path):
    (tmp_path / "verification").mkdir()
    (tmp_path / "verification/final-hosts.json").write_text(
        json.dumps({"src-lab-docs": {"final_url": "https://other.test/docs", "final_host": "other.test", "first_seen": "2026-11-01", "last_seen": "2026-11-20"}, "gone": {"final_host": "x"}})
    )
    line = trust_line.compute(catalogue, tmp_path, TODAY)
    assert line["moved_hosts"] == {"recorded": True, "moved": 1, "source_ids": ["src-lab-docs"]}
    report = {
        "as_of": TODAY.isoformat(),
        "engine_commit": "synthetic",
        "invariants": invariants.run(catalogue, registry, TODAY),
        "sample": sample.run(catalogue, registry, n=1, seed="w", as_of=TODAY,
                             reader=lambda *a: ("matched", "")),
        "trust_line": line,
    }
    assert "final host differs from the registered host: 1" in summary(report)
    md, _ = write(report, tmp_path / "out")
    assert "## Trust line" in md.read_text()


def test_trust_line_failure_does_not_stop_the_audit(tmp_path, registry, monkeypatch, capsys):
    from scripts.data_trust import __main__ as command

    monkeypatch.setattr(command, "load_registry", lambda *a, **kw: registry)

    def broken(*args, **kwargs):
        raise OSError("broken symlink")

    monkeypatch.setattr(command.trust_line, "compute", broken)
    (tmp_path / "models").mkdir()
    (tmp_path / "benchmarks").mkdir()
    raw = fact("model", MID, "model.context_window", -2)
    (tmp_path / "models/card.md").write_text(
        "---\n" + yaml.safe_dump({"model_id": MID, "facts": [raw]}) + "---\n"
    )
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry/sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": [{
            "id": "src-lab-docs", "url": "https://example.test/docs",
            "cited_regions": [{"id": "r1", "locator": {"kind": "page"}}]}]})
    )
    args = ["data", "--data-dir", str(tmp_path), "--date", str(TODAY),
            "--output-dir", str(tmp_path / "reports")]
    status = command.main(args)
    out = capsys.readouterr().out
    assert "trust line unavailable (OSError: broken symlink)" in out
    payload = json.loads((tmp_path / "reports" / f"{TODAY}.json").read_text())
    assert payload["trust_line"] == {"unavailable": "OSError: broken symlink"}
    assert status == (1 if payload["invariants"]["errors"] else 0)


def test_sample_records_each_registered_source_final_host(tmp_path, catalogue, registry):
    """MODEL-525: the audit records where a registered source's fetch ended, and a later
    run that ends on another host reports it by name and in the summary count."""
    body = b"Model: Test Model\nmodel.context window: 128000 tokens\n"

    def http(final):
        class HTTP:
            def fetch(self, url):
                return FetchResult("ok", status=200, body=body, resolved_urls=(url, final))

        return HTTP()

    catalogue.facts = catalogue.facts[1:]
    path = tmp_path / "reports" / "data-trust" / sample.FINAL_HOSTS_FILE
    first = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY,
                       fetcher=http("https://docs.example.test/docs"), final_hosts=path, write=True)
    assert first["final_host_changed"] == []
    assert json.loads(path.read_text())["src-lab-docs"]["final_host"] == "docs.example.test"
    moved = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY,
                       fetcher=http("https://elsewhere.test/docs"), final_hosts=path)
    assert moved["final_host_changed"] == [{
        "source": "src-lab-docs", "status": "final_host_changed",
        "old_host": "docs.example.test", "new_host": "elsewhere.test"}]
    # Without write the record stays as it was.
    assert json.loads(path.read_text())["src-lab-docs"]["final_host"] == "docs.example.test"
    report = {"invariants": invariants.run(catalogue, registry, TODAY), "sample": moved,
              "trust_line": None}
    assert "(final_host_changed): 1" in summary(report)


def test_a_revision_pinned_arena_read_records_its_registered_source(tmp_path, catalogue, registry):
    """MODEL-525: an Arena parquet read at a pinned revision maps back to the registered
    source it was pinned from, so it is recorded and a later move is reported."""
    listed = f"https://huggingface.co/datasets/{sample.ARENA_DATASET}/resolve/main/text/latest.parquet"
    catalogue.sources["src-arena"] = {**catalogue.sources["src-lab-docs"], "id": "src-arena",
                                      "url": listed}
    catalogue.facts = catalogue.facts[1:]
    pinned = sample.at_revision(listed, "a" * 40)
    assert pinned != listed

    def reader(f, c, registry, fetcher, *rest):
        fetcher.fetch(pinned)
        return "matched", "deterministic_read"

    class HTTP:
        def __init__(self, final):
            self.final = final

        def fetch(self, url):
            return FetchResult("ok", status=200, body=b"x", resolved_urls=(url, self.final))

    path = tmp_path / sample.FINAL_HOSTS_FILE
    first = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY,
                       fetcher=HTTP("https://cdn-lfs.hf.co/x"), reader=reader,
                       final_hosts=path, write=True)
    assert first["final_host_changed"] == []
    assert json.loads(path.read_text())["src-arena"]["final_host"] == "cdn-lfs.hf.co"
    moved = sample.run(catalogue, registry, n=60, seed="week", as_of=TODAY,
                       fetcher=HTTP("https://elsewhere.test/x"), reader=reader,
                       final_hosts=path)
    assert [(c["source"], c["new_host"]) for c in moved["final_host_changed"]] == [
        ("src-arena", "elsewhere.test")]


# --- an owner ruling on a retaining page is dated by the retrieval of the copy it cites ---------


@pytest.fixture
def ruled(tmp_path, monkeypatch):
    """Widget 7B by acme: a filed owner ruling on a retaining page, one registered retainable
    source with a retrieval date, and a held-listing end row as its only log row."""
    import tests.test_model603_verify_gate as base
    from decision.held_list import end_row
    from tests import test_model607_retained_ruling as ruling
    from tests.test_model603_held_listing_end import bound, card_fact, listing

    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Network attempted"))
    data = base.Data(tmp_path / "data", monkeypatch)
    data.facts = [dict(id=f"{base.SUBJECT}#{ruling.CW}", facet=ruling.CW, value=262144,
                       state="known", sources=[dict(source_id="readme",
                                                    snapshot_ref="sha256:" + "0" * 64,
                                                    cited_regions=["model-spec"])])]
    data.write()
    data.epoch = ruling.fact_epoch(data.fact)
    data.attempt_lines = [ruling.split_line(data.epoch)]
    data.write()
    ruling.file(data)
    fact = card_fact(data, ruling.CW)
    assert fact["derivation"]["owner_ruling"]["section"]  # a ruling on a retaining page
    entry = listing(ruling.CW, value_hash=bound(262144, ruling.CW))
    row = end_row(entry=entry, fact=fact, on=datetime.now(UTC).date().isoformat())
    (data.root / "verification/log.jsonl").write_text(row.model_dump_json() + "\n")
    return data, fact


def audit_ruled(data, registry):
    c = load(data.root, private=True)
    calibrate(c, data.root, registry, datetime.now(UTC).date())
    return c, [f for f in c.facts if f["field"] == "model.context_window"]


def test_owner_ruling_on_a_retaining_page_is_dated_by_its_sources_retrieval(ruled, registry):
    data, fact = ruled
    read = fact["sources"][0]["retrieved_at"]
    c, [served] = audit_ruled(data, registry)
    assert served["citation"]["status"] == "cited"
    assert served["value"] == 1000000
    assert served["read_date"] == read[:10]
    assert "read_date_required" not in {
        f["rule"] for f in invariants.run(c, registry, datetime.now(UTC).date())["findings"]
    }


def test_owner_ruling_stays_undated_when_its_sources_give_no_retrieval_date(
    ruled, registry, monkeypatch
):
    """When ``retrieved_on`` gives no date for the sources the ruling cites, the fact stays
    undated and the invariant fires (a missing ``retrieved_at`` withholds the ruling itself)."""
    data, _fact = ruled
    monkeypatch.setattr("scripts.data_trust.catalogue.retrieved_on", lambda *_: None)
    c, [served] = audit_ruled(data, registry)
    assert served["read_date"] is None
    assert "read_date_required" in {
        f["rule"] for f in invariants.run(c, registry, datetime.now(UTC).date())["findings"]
    }
