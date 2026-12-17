"""MODEL-140: two-key verification and quarantine (design §5, "Two keys").

The agent that collects a value never verifies it. These tests run the seeded
error fixture in ``tests/fixtures/verification`` end to end: every correct value
must end ``verified`` and every seeded error ``mismatch``, ``unreachable`` or
unverified, so quarantined. No network and no model call: the LLM extractor is
exercised with a fake completion.
"""

from __future__ import annotations

import json
import shutil
import re
import shlex
import socket
import subprocess
import tomllib
from dataclasses import replace
from datetime import UTC, date, datetime
from importlib import import_module
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from decision import verify
from decision.log_segments import log_exists, read_log, read_log_bytes
from decision.model import (
    CitedRegion,
    Source,
    SourceRef,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
    value_hash,
)
from decision.normalise import NORMALISERS, Locator, normalise_document, select_region
from decision.sources import CopyStore, RecheckReport, SourceSnapshot, SourceState

pytestmark = pytest.mark.usefixtures("copy_store_terms_register")

FIXTURES = Path(__file__).parent / "fixtures" / "verification"
TODAY = date(2026, 9, 24)
NOW = datetime(2026, 9, 24, 12, tzinfo=UTC)
SPEC = yaml.safe_load((FIXTURES / "claims.yaml").read_text())
COLLECTOR = VerificationActor(**SPEC["collector"])


def _claim(entry: dict, store: CopyStore) -> verify.Claim:
    src = entry["source"]
    copy = src["copy"]
    ref = store.put((FIXTURES / copy).read_bytes(), source_url="https://fixture.example/") if copy else "sha256:" + "0" * 64
    return verify.Claim(
        target=TargetRef(kind=entry.get("kind", "evidence"), id=entry["id"]),
        subject=entry["subject"],
        names=tuple(entry["names"]),
        field=entry["field"],
        label=entry.get("label"),
        value=entry["value"],
        unit=entry.get("unit"),
        conditions=entry.get("conditions", {}),
        collector=COLLECTOR,
        sources=(SourceRef(source_id=src["id"], snapshot_ref=ref, cited_regions=src["regions"]),),
    )


@pytest.fixture
def store(tmp_path) -> CopyStore:
    return CopyStore(tmp_path / "copies")


@pytest.fixture
def regions(store) -> verify.StoredRegions:
    return verify.StoredRegions(store, verify.load_sources(FIXTURES / "sources.yaml"))


def test_cached_documents_keep_normaliser_rules_and_verifier_dates(store, monkeypatch) -> None:
    ref = store.put(
        b'<main><p>Last updated: October 6, 2026 07:41 UTC</p>'
        b'<p>Plan <svg role="img" aria-label="Yes"></svg></p></main>',
        source_url="https://fixture.example/")
    sources = {name: Source(
        id=name, url=f"https://{name}.example/pricing", normaliser=normaliser,
        cited_regions=[CitedRegion(id="page", locator={"kind": "page", "value": ""})],
    ) for name, normaliser in [("plain", "html-default"), ("icons", "html-icon-labels")]}
    calls = []

    def counted(body, rules):
        calls.append(rules)
        return normalise_document(body, rules)

    monkeypatch.setattr(verify, "normalise_document", counted)
    cached = verify.StoredRegions(store, sources, cache_documents=True)
    for _ in range(2):
        assert cached.text("plain", ref, "page") == (
            "Last updated: October 6, 2026 07:41 UTC\nPlan"
        )
        assert cached.text("icons", ref, "page") == (
            "Last updated: October 6, 2026 07:41 UTC\nPlan Yes"
        )
    assert len(calls) == 2
    assert all(not rules.strip_volatile for rules in calls)


def test_cached_document_reuses_regions_after_a_missing_locator(store, monkeypatch) -> None:
    ref = store.put(
        b'<main><h2 id="coverage">Coverage</h2><p id="limits">Usage limit</p>'
        b'<table><tr><th>Plan</th><th>Quota</th></tr>'
        b'<tr><td>Pro</td><td>20</td></tr></table></main>',
        source_url="https://fixture.example/")
    expected = {
        "missing": None,
        "limits": "Usage limit",
        "table": "Plan | Quota\nPro | 20",
        "heading": "Coverage\nUsage limit\nPlan | Quota\nPro | 20",
        "page": "Coverage\nUsage limit\nPlan | Quota\nPro | 20",
    }
    source = Source(id="plans", url="https://plans.example/pricing", normaliser="html-default",
                    cited_regions=[CitedRegion(id=name, locator={"kind": kind, "value": value})
                                   for name, kind, value in [
                                       ("missing", "css", "#missing"),
                                       ("limits", "css", "#limits"),
                                       ("table", "table", "0"),
                                       ("heading", "heading_anchor", "coverage"),
                                       ("page", "page", ""),
                                   ]])
    uncached = verify.StoredRegions(store, {source.id: source})
    assert {rid: uncached.text(source.id, ref, rid) for rid in expected} == expected
    calls = []

    def counted(body, rules):
        calls.append(rules)
        return normalise_document(body, rules)

    monkeypatch.setattr(verify, "normalise_document", counted)
    cached = verify.StoredRegions(store, {source.id: source}, cache_documents=True)
    for _ in range(2):
        assert {rid: cached.text(source.id, ref, rid) for rid in expected} == expected
    assert len(calls) == 1


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
def test_cached_document_rechecks_retained_copy_integrity(store, damage) -> None:
    ref = store.put(b"<p>Example Pro $20/month</p>", source_url="https://fixture.example/")
    source = Source(id="plans", url="https://plans.example/pricing", normaliser="html-default",
                    cited_regions=[CitedRegion(id="page", locator={"kind": "page", "value": ""})])
    cached = verify.StoredRegions(store, {source.id: source}, cache_documents=True)
    assert cached.text(source.id, ref, "page") == "Example Pro $20/month"
    if damage == "delete":
        store.path(ref).unlink()
    else:
        store.path(ref).write_bytes(b"<p>Different content</p>")
    assert cached.text(source.id, ref, "page") is None


@pytest.fixture
def log(tmp_path) -> verify.VerificationLog:
    return verify.VerificationLog(tmp_path / "verification")


def _seeded_run(store, regions, log, **kwargs) -> verify.RunReport:
    queue = verify.Queue(log.directory)
    for entry in SPEC["claims"]:
        queue.file(_claim(entry, store), at=NOW)
    return verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                      at=NOW, **kwargs)


# --- the seeded error fixture ------------------------------------------------------------------


def test_every_seeded_claim_ends_as_expected(store, regions, log) -> None:
    report = _seeded_run(store, regions, log)
    got = {r.target.id: r for r in report.results}
    assert set(got) == {e["id"] for e in SPEC["claims"]}
    for entry in SPEC["claims"]:
        result = got[entry["id"]]
        assert result.outcome == entry["expect"], (entry["id"], result)
        if "expect_diff" in entry:
            assert sorted(d.field for d in result.diffs) == sorted(entry["expect_diff"]), (
                entry["id"], result.diffs)


def test_seeded_errors_are_quarantined_and_correct_values_are_not(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    for entry in SPEC["claims"]:
        target = TargetRef(kind=entry.get("kind", "evidence"), id=entry["id"])
        assert log.is_quarantined(target) is (entry["expect"] != "verified"), entry["id"]
    quarantined = {t.id for t in log.quarantined_values()}
    assert quarantined == {e["id"] for e in SPEC["claims"]
                           if e["expect"] in ("mismatch", "unreachable")}


def test_the_log_shows_collector_and_verifier_differ_on_every_record(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    lines = read_log(log.path).splitlines()
    assert len(lines) == sum(e["expect"] != "skipped" for e in SPEC["claims"])
    for line in lines:
        record = Verification.model_validate_json(line)
        assert (record.collector.agent, record.collector.model_family) != (
            record.verifier.agent, record.verifier.model_family)
        assert record.method == record.verifier.method


@pytest.mark.parametrize(
    ("registered", "published"),
    [("type_2", "Type 2"), ("not_offered", "not offered"), ("not_offered", "N/A")],
)
def test_registered_enum_spelling_matches_provider_prose(registered, published) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#attestation"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field="offering.attestation.soc2",
        value=registered,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="provider-doc",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["governance"],
        ),),
    )

    assert verify.compare(claim, [verify.Reading("Provider API", published)]) == []


def test_empty_set_matches_an_explicit_none_reading() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="model#fits_hardware"),
        subject="lab/model",
        names=("Model",),
        field="model.fits_hardware",
        value=[],
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="hardware-fit",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["fit"],
        ),),
    )

    assert verify.compare(claim, [verify.Reading("Model", "none")]) == []


def test_currency_with_mtok_header_is_a_per_million_token_price() -> None:
    quantity = verify.parse_quantity("$4", "MTok")
    assert quantity is not None
    assert (quantity.number, quantity.unit) == (4, "usd_per_1m_tokens")


def _price_claim(field: str, value: float, *, name: str = "Claude Opus 4.6",
                 aliases: tuple[str, ...] = ()) -> verify.Claim:
    return verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"offering#{field}"),
        subject="provider/lab/model/global/standard",
        names=(name, *aliases),
        field=f"offering.price.{field}",
        label=field.replace("_", " ").title(),
        value=value,
        unit="usd_per_1m_tokens",
        collector=COLLECTOR,
        sources=(verify.SourceRef(source_id="pricing", snapshot_ref="sha256:" + "0" * 64,
                                  cited_regions=["prices"]),),
    )


def _attribution_price_table(subject: str, *, grouped: bool) -> str:
    header = ("Model | Base tokens\nName | Input | Output" if grouped
              else "Model | Input tokens | Output tokens")
    return f"{header}\n{subject} | $5 | $9\n"


@pytest.mark.parametrize("grouped", [False, True], ids=["single-header", "grouped-header"])
@pytest.mark.parametrize("subject", ["Fixture Model Ultra", "Ultra Fixture Model",
                                    "Fixture Model Global", "Fixture Model context caching discount"])
def test_offering_price_rows_require_an_exact_registered_name(grouped, subject):
    claim = _price_claim("input", 5, name="Fixture Model")
    assert verify.OfferingPriceExtractor().extract(
        claim, _attribution_price_table(subject, grouped=grouped)) == []


@pytest.mark.parametrize("grouped", [False, True], ids=["single-header", "grouped-header"])
def test_offering_price_row_preserves_its_normalized_exact_subject(grouped):
    claim = _price_claim("input", 5, name="Fixture Model")
    readings = verify.OfferingPriceExtractor().extract(
        claim, _attribution_price_table("FIXTURE--Model", grouped=grouped))
    assert readings == [verify.Reading("FIXTURE--Model", "$5", "usd_per_1m_tokens")]
    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize("grouped", [False, True], ids=["single-header", "grouped-header"])
def test_offering_price_row_uses_an_explicit_alias_without_rewriting_it(grouped):
    claim = replace(_price_claim("input", 5, name="Fixture Model"),
                    names=("Fixture Model", "Fixture Model Global"))
    readings = verify.OfferingPriceExtractor().extract(
        claim, _attribution_price_table("Fixture Model Global", grouped=grouped))
    assert readings == [verify.Reading("Fixture Model Global", "$5", "usd_per_1m_tokens")]
    assert verify.compare(claim, readings) == []


def _verify_scoped_price(store, text, field, value, *, aliases=()):
    source = Source(
        id="scoped-pricing", url="https://fixture.example/pricing",
        kind="provider_documentation", normaliser="text-default",
        cited_regions=[CitedRegion(id="prices", locator={"kind": "page"})],
    )
    ref = store.put(text.encode(), source_url=str(source.url))
    claim = replace(_price_claim(field, value, name="Fixture Model", aliases=aliases), sources=(
        SourceRef(source_id=source.id, snapshot_ref=ref, cited_regions=["prices"]),
    ))
    return verify.verify(claim, verify.StoredRegions(store, {source.id: source}),
                         verify.deterministic_extractors(), today=TODAY)


@pytest.mark.parametrize("subject", ["Fixture Model Ultra", "Ultra Fixture Model"])
def test_full_verifier_cannot_fall_through_to_a_sibling_price(store, subject):
    text = (f"Model | Input | Output\n{subject} | $5 | $9\n"
            "Prices are listed per million tokens.\n")
    result = _verify_scoped_price(store, text, "input", 5)
    assert result.outcome == "skipped"
    assert result.verification is None


@pytest.mark.parametrize("exact_first", [False, True])
@pytest.mark.parametrize(("published", "aliases"), [
    ("FIXTURE--Model", ()), ("Fixture Model Global", ("Fixture Model Global",)),
])
def test_full_verifier_keeps_exact_rows_when_a_sibling_is_on_the_same_page(
        store, exact_first, published, aliases):
    rows = [f"{published} | $2 | $8", "Fixture Model Ultra | $5 | $9"]
    if not exact_first:
        rows.reverse()
    text = "Model | Input | Output\n" + "\n".join(rows) + "\nPrices per million tokens.\n"
    for field, expected, sibling in [("input", 2, 5), ("output", 8, 9)]:
        assert _verify_scoped_price(store, text, field, expected, aliases=aliases).outcome == "verified"
        assert _verify_scoped_price(store, text, field, sibling, aliases=aliases).outcome == "mismatch"


@pytest.mark.parametrize("text", [
    "# Fixture Model\n# Fixture Model Ultra\nInput\n$5\nOutput\n$9\n",
    "# Fixture Model\n# Fixture Model Ultra\nInput: $5\nOutput: $9\n",
])
def test_full_verifier_keeps_model_headings_with_their_own_prices(store, text):
    assert _verify_scoped_price(store, text, "input", 5).outcome == "mismatch"


def _verify_subject_fact(store, text, field, value, *, name="Fixture Model", aliases=(),
                         label=None, unit=None):
    source = Source(id="subject-page", url="https://fixture.example/model",
                    kind="lab_documentation", normaliser="text-default",
                    cited_regions=[CitedRegion(id="page", locator={"kind": "page"})])
    ref = store.put(text.encode(), source_url=str(source.url))
    claim = replace(_price_claim("input", 0, name=name, aliases=aliases),
                    field=field, value=value, label=label, unit=unit,
                    sources=(SourceRef(source_id=source.id, snapshot_ref=ref, cited_regions=["page"]),))
    return verify.verify(claim, verify.StoredRegions(store, {source.id: source}),
                         verify.deterministic_extractors(), today=TODAY)


@pytest.mark.parametrize("subject", ["Fixture Model Ultra", "Ultra Fixture Model"])
@pytest.mark.parametrize(("field", "value", "label", "body"), [
    ("model.context_window", 5000, "context window", "Context window\n5000"),
    ("model.lifecycle", "active", None, "This model is available.\nDetails follow."),
    ("feature.tool_calling", "supported", "Function calling", "Function calling\nSupported"),
    ("model.context_window", 5000, "context window", "Context window: 5000\nUnit: tokens"),
])
def test_full_verifier_does_not_attribute_other_facets_to_a_sibling(
        store, subject, field, value, label, body):
    result = _verify_subject_fact(store, f"# {subject}\n{body}\n", field, value, label=label)
    assert result.verification is None
    assert result.outcome == "skipped"


@pytest.mark.parametrize("published", ["Fixture Model Ultra", "Ultra Fixture Model"])
def test_full_verifier_retention_scope_names_the_whole_model(store, published):
    text = (f"For models requiring review (currently {published}): "
            "prompts are retained for 30 days.\n")
    result = _verify_subject_fact(store, text, "offering.data.retention", 30, unit="days")
    assert result.verification is None
    assert result.outcome == "skipped"


@pytest.mark.parametrize("missing_value", [False, True])
def test_full_verifier_never_supplies_a_missing_llm_subject(missing_value):
    page = "Fixture Model Ultra costs $5 per million input tokens."
    reply = [] if missing_value else [{"value": "$5", "unit": "usd_per_1m_tokens",
                                      "quoted_sentence": page}]
    reader = verify.LLMExtractor(lambda _: json.dumps(reply), agent="fixture-reader",
                                model="fixture", model_family="independent-fixture")
    claim = _price_claim("input", None if missing_value else 5, name="Fixture Model")

    class Regions:
        def text(self, *_args):
            return page

    result = verify.verify(claim, Regions(), [reader], today=TODAY)
    assert result.verification is None
    assert result.outcome == "skipped"


@pytest.mark.parametrize(("field", "value"), [("input", 5), ("output", 0)])
@pytest.mark.parametrize("heading", ["Fixture Model Ultra", "Ultra Fixture Model",
                                      "# Fixture Model\n\n# Fixture Model Ultra"])
def test_scoped_btok_price_never_verifies_another_models_heading(store, field, value, heading):
    text = f"{heading}\nPrice (per Btok / per Mtok) | $5000 / $5\nOutput tokens are free.\n"
    assert _verify_scoped_price(store, text, field, value).outcome != "verified"


@pytest.mark.parametrize(("field", "value"), [("input", 5), ("output", 0)])
@pytest.mark.parametrize(("heading", "aliases"), [
    ("FIXTURE--Model", ()), ("Fixture Model Global", ("Fixture Model Global",)),
])
def test_scoped_btok_price_verifies_its_exact_name_or_explicit_alias(
        store, field, value, heading, aliases):
    text = f"{heading}\nPrice (per Btok / per Mtok) | $5000 / $5\nOutput tokens are free.\n"
    result = _verify_scoped_price(store, text, field, value, aliases=aliases)
    assert result.outcome == "verified"
    assert result.verification.method == "offering-price-table@1"


@pytest.mark.parametrize("published", ["Fixture Model Ultra", "Ultra Fixture Model"])
def test_cached_price_prose_never_verifies_an_extended_model_name(store, published):
    text = (f"{published} caching is billed at a lower rate ($0.20 USD per million tokens).\n"
            "Usage | Price\nInput | $9\n")
    assert _verify_scoped_price(store, text, "cached_input", .2).outcome != "verified"


@pytest.mark.parametrize(("published", "aliases"), [
    ("FIXTURE--Model", ()), ("Fixture Model Global", ("Fixture Model Global",)),
])
def test_cached_price_prose_verifies_its_exact_name_or_explicit_alias(store, published, aliases):
    text = (f"{published} caching is billed at a lower rate ($0.20 USD per million tokens).\n"
            "Usage | Price\nInput | $9\n")
    result = _verify_scoped_price(store, text, "cached_input", .2, aliases=aliases)
    assert result.outcome == "verified"
    assert result.verification.method == "offering-price-table@1"


def test_offering_price_reader_carries_models_across_continuation_rows() -> None:
    text = """\
Model | Type | Region | Price (/1M tokens) | Cached price (/1M tokens)
Claude Opus 4.6 | Input | Global | $5.00 | $0.50
| Output | Global | $25.00 | N/A
| Batch Input | Global | $2.50 | N/A
| Batch Output | Global | $12.50 | N/A
"""
    extractor = verify.OfferingPriceExtractor()
    for field, value in (("input", 5), ("output", 25), ("cached_input", .5),
                         ("batch_input", 2.5), ("batch_output", 12.5)):
        assert verify.compare(_price_claim(field, value),
                              extractor.extract(_price_claim(field, value), text)) == []


def test_offering_price_reader_reads_labeled_prices_inside_one_cell() -> None:
    text = """\
Model | Pricing (1M Tokens) | Pricing with Batch API (1M Tokens)
GPT-5.4 Global | Input: $2.50 Cached Input: $0.25 Output: $15 | Input: $1.25 Output: $7.50
"""
    extractor = verify.OfferingPriceExtractor()
    for field, value in (("input", 2.5), ("output", 15), ("cached_input", .25),
                         ("batch_input", 1.25), ("batch_output", 7.5)):
        claim = _price_claim(field, value, name="GPT-5.4", aliases=("GPT-5.4 Global",))
        readings = extractor.extract(claim, text)
        assert all(reading.subject == "GPT-5.4 Global" for reading in readings)
        assert verify.compare(claim, readings) == []


def _deepseek_price_text(layout: str) -> str:
    body = (FIXTURES / f"deepseek_pricing_{layout}.html").read_bytes()
    return normalise_document(body, NORMALISERS["html-default"]).text


@pytest.mark.parametrize("layout", ["standard", "bands"])
@pytest.mark.parametrize(("name", "field", "value", "published"), [
    ("DeepSeek-V4.1-Flash", "input", .3, "$0.3"),
    ("DeepSeek-V4.1-Flash", "output", 1.2, "$1.2"),
    ("DeepSeek-V4.1-Flash", "cached_input", .006, "$0.006"),
    ("DeepSeek-V4-Pro-0813", "input", 1.32, "$1.32"),
    ("DeepSeek-V4-Pro-0813", "output", 3.96, "$3.96"),
    ("DeepSeek-V4-Pro-0813", "cached_input", .044, "$0.044"),
])
def test_deepseek_price_tables_read_each_models_standard_price(
        layout: str, name: str, field: str, value: float, published: str) -> None:
    claim = _price_claim(field, value, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, _deepseek_price_text(layout))
    assert readings == [verify.Reading(name, published, "usd_per_1m_tokens")]
    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize("layout", ["standard", "bands"])
@pytest.mark.parametrize(("name", "field", "sibling_value"), [
    ("DeepSeek-V4.1-Flash", "input", 1.32),
    ("DeepSeek-V4.1-Flash", "output", 3.96),
    ("DeepSeek-V4.1-Flash", "cached_input", .044),
    ("DeepSeek-V4-Pro-0813", "input", .3),
    ("DeepSeek-V4-Pro-0813", "output", 1.2),
    ("DeepSeek-V4-Pro-0813", "cached_input", .006),
])
def test_deepseek_price_tables_never_verify_a_siblings_price(
        layout: str, name: str, field: str, sibling_value: float) -> None:
    claim = _price_claim(field, sibling_value, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, _deepseek_price_text(layout))
    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(("name", "field", "discount"), [
    ("DeepSeek-V4.1-Flash", "input", .15),
    ("DeepSeek-V4.1-Flash", "output", .6),
    ("DeepSeek-V4.1-Flash", "cached_input", .003),
    ("DeepSeek-V4-Pro-0813", "input", .66),
    ("DeepSeek-V4-Pro-0813", "output", 1.98),
    ("DeepSeek-V4-Pro-0813", "cached_input", .022),
])
def test_deepseek_off_peak_discounts_never_verify_as_standard_prices(
        name: str, field: str, discount: float) -> None:
    claim = _price_claim(field, discount, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, _deepseek_price_text("bands"))
    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(("field", "value"), [
    ("input", .3), ("output", 1.2), ("cached_input", .006),
])
def test_deepseek_missing_peak_rows_never_fall_back_to_off_peak(
        field: str, value: float) -> None:
    text = "\n".join(line for line in _deepseek_price_text("bands").splitlines()
                     if not line.startswith("PEAK |"))
    claim = _price_claim(field, value, name="DeepSeek-V4.1-Flash")
    assert verify.OfferingPriceExtractor().extract(claim, text) == []


@pytest.mark.parametrize(("field", "value", "published"), [
    ("input", .3, "$0.3"), ("output", 1.2, "$1.2"),
    ("cached_input", .006, "$0.006"),
])
def test_deepseek_missing_peak_cells_never_fall_back_to_a_sibling(
        field: str, value: float, published: str) -> None:
    body = (FIXTURES / "deepseek_pricing_bands.html").read_text()
    body = body.replace(f"<td>{published}</td>", "<td></td>")
    text = normalise_document(body.encode(), NORMALISERS["html-default"]).text
    claim = _price_claim(field, value, name="DeepSeek-V4.1-Flash")
    assert verify.OfferingPriceExtractor().extract(claim, text) == []


@pytest.mark.parametrize("field", ["input", "output", "cached_input", "batch_input",
                                   "batch_output"])
def test_deepseek_price_bands_require_the_exact_model_and_price_kind(field: str) -> None:
    name = "DeepSeek-V4.1-Flash" if field.startswith("batch_") else "DeepSeek-V4"
    claim = _price_claim(field, .3, name=name)
    assert verify.OfferingPriceExtractor().extract(claim, _deepseek_price_text("bands")) == []


def test_model_page_price_reader_applies_explicit_batch_discount() -> None:
    text = """\
GPT-6 Astra
Text tokens
Per 1M tokens
Input
$10.00
Cached input
$1.00
Output
$50.00
Batch and Flex are priced at 50% of Standard rates.
"""
    extractor = verify.ModelPageExtractor()
    for field, value in (("input", 10), ("output", 50), ("cached_input", 1),
                         ("batch_input", 5), ("batch_output", 25)):
        claim = _price_claim(field, value, name="GPT-6 Astra")
        assert verify.compare(claim, extractor.extract(claim, text)) == []


def test_offering_price_reader_reads_named_standard_and_batch_sections() -> None:
    text = """\
Gemini 3.8 Flash
gemini-3.8-flash
Standard
| Free Tier | Paid Tier, per 1M tokens in USD
Input price | Free of charge | $0.75 through December 31, 2026.
Output price (including thinking tokens) | Free of charge | $3.75 through December 31, 2026.
Context caching price | Free of charge | $0.075 through December 31, 2026.
Batch
| Free Tier | Paid Tier, per 1M tokens in USD
Input price | Not available | $0.375 through December 31, 2026.
Output price (including thinking tokens) | Not available | $1.875 through December 31, 2026.
Gemini 3.7 Flash
"""
    extractor = verify.OfferingPriceExtractor()
    for field, value in (("input", .75), ("output", 3.75), ("cached_input", .075),
                         ("batch_input", .375), ("batch_output", 1.875)):
        claim = _price_claim(field, value, name="Gemini 3.8 Flash")
        assert verify.compare(claim, extractor.extract(claim, text)) == []


ANTHROPIC_TABLES = """\
Model | Base tokens | Prompt caching
Name | Input | Output | 5m writes | 1h writes | Hits and refreshes
Claude Opus 5.5 For agentic coding | $4 / MTok | $20 / MTok | $5 / MTok | $8 / MTok | $0.40 / MTok
Claude Sonnet 5.5 The best mix | $2 / MTok | $10 / MTok | $2.50 / MTok | $4 / MTok | $0.20 / MTok
Claude Haiku 5.5 | $0.10 / MTok | $0.50 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok
$1 / MTok | $5 / MTok | $1.25 / MTok | $2 / MTok | $0.10 / MTok
 Additional models
Claude Opus 5 | $5 / MTok | $25 / MTok | $6.25 / MTok | $10 / MTok | $0.50 / MTok
Claude Sonnet 5 | / MTok | / MTok | $2.50 / MTok | $4 / MTok | $0.30 / MTok
Batch processing
Model | Batch tokens
Name | Input | Output
Claude Opus 5.5 For agentic coding | $2 / MTok | $10 / MTok
Claude Opus 5 | $2.50 / MTok | $12.50 / MTok
"""


@pytest.mark.parametrize(("filename", "normaliser", "locator", "name", "value"), [
    ("anthropic_cache_button.html", "html-header-buttons", "table", "Claude Sonnet 5.5", .1),
    ("anthropic_continuation_section.txt", "text-default", "page", "Claude Opus 5", .5),
])
def test_anthropic_price_fixtures_verify(
        filename: str, normaliser: str, locator: str, name: str, value: float, store) -> None:
    """MODEL-369: price buttons and a section after a narrower continuation row."""
    source = Source(
        id="pricing", url="https://pricing.example.com", normaliser=normaliser,
        cited_regions=[CitedRegion(id="prices", locator={
            "kind": locator, "value": "0" if locator == "table" else "",
        })],
    )
    ref = store.put((FIXTURES / filename).read_bytes(), source_url="https://fixture.example/")
    claim = replace(_price_claim("cached_input", value, name=name), sources=(
        SourceRef(source_id="pricing", snapshot_ref=ref, cited_regions=["prices"]),
    ))
    regions = verify.StoredRegions(store, {source.id: source})
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)

    assert result.outcome == "verified"
    assert result.verification is not None
    assert result.verification.method == "offering-price-table@1"


@pytest.mark.parametrize(("name", "value"), [
    ("Claude Opus 5", .01), ("Claude Opus 5", .05), ("Claude Haiku 5.5", .05),
])
def test_grouped_header_section_never_reads_a_sibling_or_continuation_price(
        name: str, value: float) -> None:
    text = (FIXTURES / "anthropic_continuation_section.txt").read_text()
    claim = _price_claim("cached_input", value, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, text)
    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(("name", "value", "published", "wrong_value"), [
    ("Claude Sonnet 5.5", .1, "$0.10", .2),
    ("Claude Opus 5.5", .2, "$0.20", .1),
])
def test_data_cell_button_prices_keep_their_model_row(
        name: str, value: float, published: str, wrong_value: float) -> None:
    body = (FIXTURES / "anthropic_cache_button.html").read_bytes().replace(
        b"</table>", b"<tr><td>Claude Opus 5.5</td><td>$4</td>"
        b"<td><button>$0.20</button></td></tr></table>",
    )
    text = normalise_document(body, NORMALISERS["html-header-buttons"]).text
    claim = _price_claim("cached_input", value, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, text)
    assert [(reading.subject, reading.value) for reading in readings] == [(name, published)]
    assert verify.compare(claim, readings) == []
    assert verify.compare(replace(claim, value=wrong_value), readings) != []


@pytest.mark.parametrize(("field", "wrong_value", "published"), [
    ("input", 2.5, "$5"), ("output", 12.5, "$25"),
    ("batch_input", 5, "$2.50"), ("batch_output", 25, "$12.50"),
])
def test_grouped_header_section_keeps_standard_and_batch_prices_separate(
        field: str, wrong_value: float, published: str) -> None:
    claim = _price_claim(field, wrong_value, name="Claude Opus 5")
    readings = verify.OfferingPriceExtractor().extract(claim, ANTHROPIC_TABLES)
    assert [(reading.subject, reading.value) for reading in readings] == [
        ("Claude Opus 5", published),
    ]
    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(("name", "field", "value"), [
    ("Claude Opus 5.5", "input", 4), ("Claude Opus 5.5", "cached_input", .4),
    ("Claude Opus 5.5", "batch_input", 2), ("Claude Opus 5.5", "batch_output", 10),
    ("Claude Sonnet 5.5", "output", 10), ("Claude Sonnet 5.5", "cached_input", .2),
    # Below the "Additional models" label, in the same table.
    ("Claude Opus 5", "input", 5), ("Claude Opus 5", "cached_input", .5),
    ("Claude Opus 5", "batch_output", 12.5), ("Claude Sonnet 5", "cached_input", .3),
])
def test_grouped_header_price_tables_are_read(name: str, field: str, value: float) -> None:
    """MODEL-235: Anthropic's two-row headers, read table by table."""
    published = {
        "Claude Opus 5.5": "Claude Opus 5.5 For agentic coding",
        "Claude Sonnet 5.5": "Claude Sonnet 5.5 The best mix",
    }.get(name, name)
    claim = _price_claim(field, value, name=name, aliases=(published,))
    readings = verify.OfferingPriceExtractor().extract(claim, ANTHROPIC_TABLES)
    assert [reading.subject for reading in readings] == [published]
    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(("name", "field", "sibling_value"), [
    ("Claude Opus 5", "input", 4), ("Claude Opus 5", "batch_output", 10),
    ("Claude Sonnet 5", "cached_input", .2), ("Claude Opus 5.5", "input", 5),
    # Sonnet 5 publishes no input price: a sibling's must not stand in for it.
    ("Claude Sonnet 5", "input", 2),
])
def test_grouped_header_tables_never_read_a_sibling_row(
        name: str, field: str, sibling_value: float) -> None:
    claim = _price_claim(field, sibling_value, name=name)
    readings = verify.OfferingPriceExtractor().extract(claim, ANTHROPIC_TABLES)
    assert verify.compare(claim, readings) != []


def test_a_continuation_row_is_never_another_models_scoped_price() -> None:
    """MODEL-235: "| Output | $10.00" under Sonnet 5.5 is not Opus 5.5's output."""
    text = """\
Model | Type | Price (/1M tokens) | Price (/1M tokens) > 200K
Sonnet 5.5 | Input | $2.00 | $2.00
| Output | $10.00 | $10.00
| Batch Output | $5.00 |
Opus 5.5 | Input | $4.00 | $4.00
| Output | $20.00 | $20.00
| Batch Output | $12.50 |
"""
    extractor = verify.OfferingPriceExtractor()
    right = _price_claim("output", 20, name="Opus 5.5")
    assert verify.compare(right, extractor.extract(right, text)) == []
    sibling = _price_claim("output", 10, name="Opus 5.5")
    assert verify.compare(sibling, extractor.extract(sibling, text)) != []


def test_a_usd_per_million_caching_price_needs_the_whole_name() -> None:
    text = "Claude Opus 5.5 caching is billed at a lower rate ($0.20 USD per million tokens)."
    claim = _price_claim("cached_input", .2, name="Claude Opus 5")
    with pytest.raises(verify.ExtractorError):
        verify.OfferingPriceExtractor().extract(claim, text)
    own = _price_claim("cached_input", .2, name="Claude Opus 5.5")
    assert verify.compare(own, verify.OfferingPriceExtractor().extract(own, text)) == []


def test_band_tiered_table_reads_the_price_column_of_the_lowest_band() -> None:
    """MODEL-341: the token-range cell is not the price.

    Shaped like Alibaba Model Studio's Singapore Qwen-Max table. The model's
    first row is the lowest band, and that row's price column is the base price.
    """

    def row(*cells: str) -> str:
        return " | ".join(cells)

    text = "\n".join([
        row("Model ID", "Deployment scope", "Mode", "Input tokens per request",
            "Input price (per 1 million tokens)",
            "Output price (per 1 million tokens) Chain of thought + answer",
            "Free quota (Note)"),
        row("qwen3.8-max-0902 context caching discount", "International",
            "Non-Thinking and Thinking modes", "0<Token≤1M", "$2", "$6",
            "1 million tokens"),
        row("qwen3-max context caching discount", "International",
            "Non-Thinking and Thinking modes", "0<Token≤32K", "$1.2", "$6",
            "1 million tokens"),
        row("32K<Token≤128K", "$2.4", "$12"),
        row("128K<Token≤256K", "$3", "$15"),
    ])
    extractor = verify.OfferingPriceExtractor()
    cases = (
        ("qwen3.8-max-0902", "input", 2, "$2"),
        ("qwen3.8-max-0902", "output", 6, "$6"),
        ("qwen3-max", "input", 1.2, "$1.2"),
        ("qwen3-max", "output", 6, "$6"),
    )
    for name, field, number, published in cases:
        alias = f"{name} context caching discount"
        claim = _price_claim(field, number, name=name, aliases=(alias,))
        readings = extractor.extract(claim, text)
        assert [reading.subject for reading in readings] == [alias]
        assert [reading.value for reading in readings] == [published]
        assert verify.compare(claim, readings) == []

    higher = _price_claim("input", 2.4, name="qwen3-max",
                          aliases=("qwen3-max context caching discount",))
    assert verify.compare(higher, extractor.extract(higher, text)) != []
    for field in ("cached_input", "batch_input", "batch_output"):
        claim = _price_claim(field, 2, name="qwen3.8-max-0902",
                             aliases=("qwen3.8-max-0902 context caching discount",))
        assert extractor.extract(claim, text) == []


def test_retained_alibaba_singapore_table_reads_the_price_column() -> None:
    """MODEL-329: the price column is $2 when the request-size band sits beside it.

    The HTML fixture is synthetic. It is not a copy of the vendor page.
    Column "Input tokens per request" is the band 0<Token≤1M. The input price
    is the next column. The stored value stays 2.0.
    """
    body = (FIXTURES / "alibaba-singapore-band-price.html").read_bytes()
    assert len(body) < 1000
    assert b"://" not in body
    rules = replace(NORMALISERS["html-default"], strip_volatile=False)
    text = select_region(normalise_document(body, rules), Locator("table", "0"))
    assert text is not None
    headers = [cell.strip() for cell in text.splitlines()[0].split("|")]
    band_i = headers.index("Input tokens per request")
    price_i = next(i for i, header in enumerate(headers) if header.startswith("Input price"))
    assert price_i == band_i + 1
    row = next(line for line in text.splitlines() if line.startswith("qwen3.8-max-0902"))
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[band_i] == "0<Token≤1M"
    assert cells[price_i] == "$2"
    claim = _price_claim("input", 2.0, name="qwen3.8-max-0902")
    readings = verify.OfferingPriceExtractor().extract(claim, text)
    assert [reading.value for reading in readings] == [cells[price_i]]
    assert readings[0].value != cells[band_i]
    assert verify.compare(claim, readings) == []
    band = _price_claim("input", 0, name="qwen3.8-max-0902")
    assert verify.compare(band, readings) != []


def test_scoped_provider_price_table_and_free_output_are_read() -> None:
    meta = """Models: muse-spark-1.3, muse-spark-1.1.
Usage | Price per 1M tokens
Input | $1.25
"""
    claim = _price_claim("input", 1.25, name="Muse Spark 1.3")
    assert verify.compare(claim, verify.OfferingPriceExtractor().extract(claim, meta)) == []

    jev = """Jev 1.13\nPrice (per Btok / per Mtok) | $42 / $0.042\nOutput tokens are free.\n"""
    for field, value in (("input", .042), ("output", 0)):
        claim = _price_claim(field, value, name="Jev 1.13")
        assert verify.compare(claim, verify.OfferingPriceExtractor().extract(claim, jev)) == []


def test_governance_prose_reader_handles_provider_wide_statements() -> None:
    extractor = verify.GovernanceProseExtractor()
    cases = [
        ("offering.data.trains_on_customer_data", False,
         "For Paid Services, Google does not use your prompts or responses "
         "to improve our products."),
        ("offering.data.zero_retention", False,
         "Customer data is typically retained for limited periods. "
         "For guaranteed zero data retention, use Vertex AI."),
        ("offering.data.retention", 30,
         "By default, all API requests and responses are stored for 30 days."),
        ("offering.data.zero_retention", True,
         "ZDR ensures that API request inputs and outputs are never persisted to disk."),
        ("offering.attestation.soc2", "type_2", "We are SOC 2 Type 2 compliant."),
        ("offering.attestation.baa", True,
         "Customers must review and accept Google's Business Associate Agreement (BAA)."),
    ]
    for facet, value, text in cases:
        claim = verify.Claim(
            target=TargetRef(kind="fact", id=f"offering#{facet}"),
            subject="provider/lab/model/global/standard", names=("Provider API",),
            field=facet, value=value,
            unit="days" if facet == "offering.data.retention" else None,
            collector=COLLECTOR,
            sources=(SourceRef(source_id="provider", snapshot_ref="sha256:" + "0" * 64,
                               cited_regions=["page"]),),
        )
        assert verify.compare(claim, extractor.extract(claim, text)) == []


# Bedrock states 30 days only for models it names. Sonnet 5.5 is default mode.
_BEDROCK_RETENTION = (
    "For models requiring aws_review (currently Claude Fable 5 and Claude Fable 5.1): "
    "user prompts and completions are retained within the AWS boundary for up to 30 days "
    "and may be reviewed by AWS to meet the human review requirement the model provider "
    "imposes as a condition of access. Your content is not shared with the model provider. "
    "For the legacy provider_data_share mode: Amazon Bedrock does not share your content "
    "with model providers today, so this mode results in the same handling as aws_review "
    "— retained within the AWS boundary for up to 30 days, and reviewed by AWS only where "
    "the model requires it. For models under default mode: data may be retained for abuse "
    "detection purposes — see Amazon Bedrock abuse detection for required retention details. "
    "For retention beyond abuse detection (for example, Responses API with store=true ), "
    "consult the documentation for that feature."
)
# The nightly region is this HTML, not the prose above. Block tags are the clause breaks.
_BEDROCK_RETENTION_HTML = """\
"Condition": <span>{</span>
"ForAnyValue:StringEquals": <span>{</span>
"bedrock-mantle:DataRetentionMode": [
"aws_review",
"provider_data_share"
}</code></pre>
<p>Use this when your organization accepts retention for abuse detection but cannot permit human review of its content. Models that require human review will appear as <code class="code">status: "unavailable"</code> on the bedrock-mantle endpoint, and requests to them on the bedrock-runtime endpoint will fail with a <code class="code">ValidationException</code> error.</p>
<h2 id="data-retention-what-is-retained">What data is retained and for how long</h2>
<p>For models requiring <code class="code">aws_review</code> (currently Claude Fable 5 and Claude Fable 5.1): user prompts and completions are retained within the AWS boundary for up to 30 days and may be reviewed by AWS to meet the human review requirement the model provider imposes as a condition of access. Your content is not shared with the model provider.</p>
<p>For the legacy <code class="code">provider_data_share</code> mode: Amazon Bedrock does not share your content with model providers today, so this mode results in the same handling as <code class="code">aws_review</code> — retained within the AWS boundary for up to 30 days, and reviewed by AWS only where the model requires it.</p>
<p>For models under <code class="code">default</code> mode: data may be retained for abuse detection purposes — see <a href="abuse-detection.html" rel="noopener noreferrer" target="_blank">Amazon Bedrock abuse detection</a> for required retention details. For retention beyond abuse detection (for example, Responses API with <code class="code">store=true</code>), consult the model's documentation and terms.</p>
<p>If cross-region inference is enabled for these models, retained inputs and outputs are stored in destination Regions (that is, the Region where your inference request is processed).</p>
<p>See <a href="https://aws.amazon.com/legal/bedrock/third-party-models/" rel="noopener noreferrer" target="_blank"><span>Anthropic Terms of Service</span><awsui-icon class="awsdocs-link-icon" name="external"></awsui-icon></a> for model-specific data handling details.</p>
<h2 id="data-retention-iam-reference">IAM actions reference</h2>
<div class="table-container"><div class="table-contents"><table id="w639aac20c13b8c21c23b3"><thead>
<tr>
"""


def _retention_claim(subject: str, names: tuple[str, ...]) -> verify.Claim:
    return verify.Claim(
        target=TargetRef(kind="fact", id=f"{subject}#offering.data.retention"),
        subject=subject,
        names=names,
        field="offering.data.retention",
        value=None,
        unit="days",
        collector=COLLECTOR,
        sources=(SourceRef(source_id="model-s55-aws-retention-rendered",
                           snapshot_ref="sha256:" + "0" * 64,
                           cited_regions=["bedrock-policy"]),),
    )


def test_governance_prose_retention_period_follows_the_models_the_clause_names() -> None:
    extractor = verify.GovernanceProseExtractor()
    sonnet = _retention_claim(
        "aws-bedrock/anthropic/claude-sonnet-5-5/global-cross-region/standard",
        ("Claude Sonnet 5.5",),
    )
    fable = _retention_claim(
        "aws-bedrock/anthropic/claude-fable-5-1/global/standard",
        ("Claude Fable 5.1",),
    )

    for text in (_BEDROCK_RETENTION, _BEDROCK_RETENTION_HTML):
        assert extractor.extract(sonnet, text) == []
        assert extractor.extract(fable, text) == [
            verify.Reading("Claude Fable 5.1", "30", "days"),
        ]
    assert extractor.extract(sonnet, "Prompts are retained for 30 days.") == [
        verify.Reading("Claude Sonnet 5.5", "30", "days"),
    ]


def test_retention_day_count_uses_its_own_clause_after_a_retained_heading() -> None:
    text = (
        "<h2>What data is retained and for how long</h2>"
        "<p>For models requiring aws_review (currently Claude Fable 5): retained for up to 30 days.</p>"
    )
    extractor = verify.GovernanceProseExtractor()
    sonnet = _retention_claim(
        "aws-bedrock/anthropic/claude-sonnet-5-5/global-cross-region/standard",
        ("Claude Sonnet 5.5",),
    )
    fable = _retention_claim(
        "aws-bedrock/anthropic/claude-fable-5/global/standard",
        ("Claude Fable 5",),
    )
    assert extractor.extract(sonnet, text) == []
    assert extractor.extract(fable, text) == [
        verify.Reading("Claude Fable 5", "30", "days"),
    ]


def test_retention_scope_alias_rejects_a_following_version_digit() -> None:
    text = "Prompts are retained for up to 30 days (currently Claude Fable 5.1)."
    extractor = verify.GovernanceProseExtractor()
    fable = _retention_claim(
        "aws-bedrock/anthropic/claude-fable-5/global/standard",
        ("Claude Fable 5",),
    )
    fable_point = _retention_claim(
        "aws-bedrock/anthropic/claude-fable-5-1/global/standard",
        ("Claude Fable 5.1",),
    )
    assert extractor.extract(fable, text) == []
    assert extractor.extract(fable_point, text) == [
        verify.Reading("Claude Fable 5.1", "30", "days"),
    ]


def test_retention_for_the_sentence_that_mentions_mode_later_stays_unscoped() -> None:
    text = "For the API, data is retained for 30 days in standard mode."
    claim = _retention_claim(
        "provider/lab/model/global/standard",
        ("Provider API",),
    )
    assert verify.GovernanceProseExtractor().extract(claim, text) == [
        verify.Reading("Provider API", "30", "days"),
    ]


def _eu_resident_claim(subject: str, value: bool = False) -> verify.Claim:
    return verify.Claim(
        target=TargetRef(kind="fact", id=f"{subject}#offering.eu_resident"),
        subject=subject,
        names=("Acme Model 1",),
        field="offering.eu_resident",
        value=value,
        collector=COLLECTOR,
        sources=(SourceRef(source_id="provider-data", snapshot_ref="sha256:" + "0" * 64,
                           cited_regions=["page"]),),
    )


def test_governance_prose_eu_resident_global_deployments() -> None:
    extractor = verify.GovernanceProseExtractor()
    html_doc = (
        "<p>In addition to standard deployments, Acme offers options labeled as "
        "&#39;Global&#39; and &#39;DataZone.&#39; "
        "For any deployment type labeled &#39;Global,&#39; prompts and responses may be "
        "processed in any geography where the relevant model is deployed. "
        "For any deployment type labeled &#39;DataZone,&#39; prompts and responses may be "
        "processed in any geography within the specified data zone.</p>"
    )
    assert extractor.accepts(html_doc)
    for subject in (
        "acme-cloud/acme/model-1/global/standard",
        "acme-cloud/acme/model-1/global-short-context/standard",
        "acme-cloud/acme/model-1/global-cross-region/standard",
    ):
        claim = _eu_resident_claim(subject, value=False)
        readings = extractor.extract(claim, html_doc)
        assert readings == [verify.Reading("Acme Model 1", "false")], subject
        assert verify.compare(claim, readings) == []
        # Wrongly claiming eu_resident=True on a global offering mismatches.
        wrong_claim = _eu_resident_claim(subject, value=True)
        assert verify.compare(wrong_claim, readings) != []

    # Active voice, passive "are processed", multi-word provider name, and link note all match.
    for positive in (
        "Global endpoints may process prompts and responses in any available region.",
        "Global deployments are processed in any geography.",
        "Global inference may occur in any region.",
        "For Global deployments, customer data may be processed in any geography.",
        "Prompts and responses for Global deployments may be processed in any region.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the relevant model sold by Acme is deployed "
        "(learn more about region availability of models).",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the relevant model sold by Acme Cloud is available.",
    ):
        assert extractor.accepts(positive), positive
        assert extractor.extract(
            _eu_resident_claim("acme-cloud/acme/model-1/global/standard"), positive
        ) == [verify.Reading("Acme Model 1", "false")], positive

    # End-to-end verify() with deterministic extractors admits provider_documentation
    # and logs governance-prose@1 as verified for false, mismatch for true.
    regions = _KindRegions(
        {("provider-data", "page"): html_doc},
        {"provider-data": "provider_documentation"},
    )
    ok = verify.verify(
        _eu_resident_claim("acme-cloud/acme/model-1/global-short-context/standard", value=False),
        regions,
        verify.deterministic_extractors(),
        today=TODAY,
    )
    assert ok.outcome == "verified", ok
    assert ok.verification is not None and ok.verification.verifier.method == "governance-prose@1"
    bad = verify.verify(
        _eu_resident_claim("acme-cloud/acme/model-1/global-short-context/standard", value=True),
        regions,
        verify.deterministic_extractors(),
        today=TODAY,
    )
    assert bad.outcome == "mismatch", bad


def test_governance_prose_eu_resident_refuses_regional_and_bounded_prose() -> None:
    extractor = verify.GovernanceProseExtractor()
    global_page = (
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model is deployed."
    )
    # Non-global offerings, unknown global-* names, and subscriptions never take the reading.
    for non_global in (
        "acme-cloud/acme/model-1/eu-multi-region/standard",
        "acme-cloud/acme/model-1/eu-data-zone/standard",
        "acme-cloud/acme/model-1/global-eu/standard",
        "acme-cloud/acme/model-1/us-east-1/standard",
        "acme-cloud/subscription/pro",
    ):
        assert extractor.extract(_eu_resident_claim(non_global), global_page) == [], non_global

    # Generic "data residency" text must not trigger accepts() for unrelated rules.
    assert not extractor.accepts(
        "Data residency is available in the EU. Acme does not use your prompts for advertising."
    )

    # Bounded, negated, contrasted, conditional, or non-global-deployment sentences never match.
    global_claim = _eu_resident_claim("acme-cloud/acme/model-1/global/standard")
    for non_matching in (
        "For any deployment type labeled 'DataZone,' prompts and responses may be "
        "processed in any geography within the specified data zone.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography within the specified data zone.",
        "Global endpoints may process prompts in any region (within the EU).",
        "Global deployments may be processed in any region of the European Union.",
        "Global deployments may be processed in any region across the EU.",
        "Global deployments may be processed in any region located in the EU.",
        "Global deployments may be processed in any region, all within the EU.",
        "Global deployments may be processed in any region — within the EU Data Boundary.",
        "Global deployments may be processed in any region where EU data residency applies.",
        "Global deployments may be processed in any region, i.e. any EU region.",
        "Global deployments may be processed in any geography, within the EU.",
        "Global deployments may be processed in any geography in the EU.",
        "Global deployments may be processed in any European region.",
        "Global deployments may be processed in any designated region.",
        "Global deployments may not be processed in any geography outside the EU.",
        "Global deployments cannot be processed in any region outside the EEA.",
        "Neither Global deployments nor Standard deployments may be processed in any "
        "geography outside the EU.",
        "Standard deployments may be processed in any region, while Global deployments "
        "remain in the EU.",
        "Standard deployments may be processed in any region, and Global deployments are separate.",
        "Whereas Global deployments stay local, Standard deployments may be processed "
        "in any region.",
        "In contrast to Global deployments, Standard deployments may be processed in any region.",
        "Compared with Global deployments, Standard deployments may be processed in any region.",
        "If EU residency is disabled, Global endpoints may process data in any region.",
        "When you opt out of residency, Global endpoints may process data in any region.",
        "Global deployments may be processed in any geography except EU accounts.",
        "Global deployments may be processed in any geography unless EU residency is enabled.",
        "Unlike Global deployments, DataZone prompts may be processed in any geography.",
        "Globally, prompts are processed in the region selected by the customer.",
        "Prompts may be processed in any geography where the service operates.",
        # F1: contrast words, additional negations (ASCII and curly apostrophe), and semicolons.
        "Global deployments are restricted, but Standard deployments may be processed "
        "in any region.",
        "However, Global deployments stay local while Standard endpoints may process "
        "prompts in any region.",
        "Although Global deployments stay local, prompts may be processed in any region.",
        "Though Global deployments stay local, prompts may be processed in any region.",
        "Global deployments don't process prompts in any region.",
        "Global routing doesn't process prompts in any region.",
        "Global inference isn't processed in any region.",
        "Global deployments aren't processed in any region.",
        "Global deployments aren’t processed in any region.",
        "No Global deployments are processed in any region.",
        "Global deployments are restricted; Standard deployments may be processed in any region.",
        # F2: hyphenated non-Global cues and suffixed Global-* labels.
        "Non-Global deployments may be processed in any region.",
        "Sub-global deployments may be processed in any region.",
        "For any deployment type labeled 'Non-Global,' prompts and responses may be "
        "processed in any geography.",
        "For any deployment type labeled 'Global-US,' prompts and responses may be "
        "processed in any geography.",
        # F3: prepositions or >3 words inside "sold by ...".
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme in Germany is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme for Germany is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme from Frankfurt is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme at Frankfurt is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme within Germany is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme across Germany is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme of Germany is available.",
        "For any deployment type labeled 'Global,' prompts and responses may be "
        "processed in any geography where the model sold by Acme One Two Three Four is available.",
        # F4: non-inference artifact subjects (logs, telemetry, billing, metadata), bare "occur",
        # and questions ending with "?".
        "Global deployments' logs are processed in any region.",
        "Global deployments' telemetry may be processed in any region.",
        "Global deployments' billing data may be processed in any region.",
        "Global deployments' metadata is processed in any region.",
        "Global deployment logs may be processed in any region.",
        "Logs for Global deployments may be processed in any region.",
        "Telemetry for Global deployments may be processed in any region.",
        "Billing for Global deployments may be processed in any region.",
        "Metadata for Global deployments may be processed in any region.",
        "Global deployments may occur in any region.",
        "Is it true that Global deployments may be processed in any geography?",
        "Can Global endpoints process prompts and responses in any available region?",
        "Global deployments are processed in any geography?",
        "Global endpoints may process prompts in any region? Yes, with customer consent.",
    ):
        assert extractor.extract(global_claim, non_matching) == [], non_matching


def test_markdown_escaped_currency_is_a_price() -> None:
    quantity = verify.parse_quantity(r"\$0.26", "usd_per_1m_tokens")
    assert quantity is not None
    assert (quantity.number, quantity.unit) == (0.26, "usd_per_1m_tokens")


def test_explicit_no_training_sentence_matches_false() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#training"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field="offering.data.trains_on_customer_data",
        value=False,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="provider-doc",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["governance"],
        ),),
    )
    reading = verify.Reading(
        "Provider API",
        "does not use your inputs or outputs to train models or improve the service",
    )
    assert verify.compare(claim, [reading]) == []


def test_explicit_never_training_sentence_matches_false() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#training-never"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field="offering.data.trains_on_customer_data",
        value=False,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="provider-doc",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["governance"],
        ),),
    )
    reading = verify.Reading("Provider API", "will never use your data for model training")
    assert verify.compare(claim, [reading]) == []


@pytest.mark.parametrize(
    ("field", "published"),
    [
        ("offering.data.zero_retention", "Zero data retention"),
        ("offering.attestation.baa", "BAA available"),
    ],
)
def test_explicit_availability_phrases_match_true(field, published) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#available"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field=field,
        value=True,
        collector=COLLECTOR,
        sources=(verify.SourceRef(source_id="provider-doc",
                                  snapshot_ref="sha256:" + "0" * 64,
                                  cited_regions=["governance"]),),
    )
    assert verify.compare(claim, [verify.Reading("Provider API", published)]) == []


def test_soc2_type_2_phrase_matches_registered_enum() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#soc2"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field="offering.attestation.soc2",
        value="type_2",
        collector=COLLECTOR,
        sources=(verify.SourceRef(source_id="provider-doc",
                                  snapshot_ref="sha256:" + "0" * 64,
                                  cited_regions=["governance"]),),
    )
    assert verify.compare(claim, [verify.Reading("Provider API", "SOC 2 Type 2")]) == []


def test_canonical_model_ids_match_published_model_names() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="xai/subscription/supergrok#models"),
        subject="xai/subscription/supergrok",
        names=("SuperGrok",),
        field="offering.subscription.models_covered",
        value=["xai/grok-4-6"],
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="model-173-xai-consumer-pricing",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    assert verify.compare(claim, [verify.Reading("SuperGrok", "Grok 4.6 model")]) == []


def test_canonical_model_ids_reject_the_same_slug_from_the_wrong_lab() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="xai/subscription/supergrok#models"),
        subject="xai/subscription/supergrok",
        names=("SuperGrok",),
        field="offering.subscription.models_covered",
        value=["wrong-lab/grok-4-6"],
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="model-173-xai-consumer-pricing",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    assert verify.compare(
        claim, [verify.Reading("SuperGrok", "Grok 4.6 model")]
    ) == [verify.Diff("value", ["wrong-lab/grok-4-6"], "Grok 4.6 model")]


@pytest.mark.parametrize("plan", ["SuperGrok", "SuperGrok Plus"])
def test_subscription_page_models_include_inherited_plan_features(plan) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"xai/subscription/{plan}#models"),
        subject=f"xai/subscription/{plan}",
        names=(plan,),
        field="offering.subscription.models_covered",
        value=["xai/grok-4-6"],
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="model-173-xai-consumer-pricing",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )
    page = """Free
$0/month
SuperGrok
$30/month
Grok 4.6 model
SuperGrok Plus
$100/month
Everything in SuperGrok, plus:
Create 1080p videos
"""

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(
    ("field", "value", "names", "page"),
    [
        (
            "offering.subscription.billing_period",
            "monthly",
            ("SuperGrok",),
            "SuperGrok\n$30/month\nGrok 4.6 model\n",
        ),
        (
            "offering.subscription.billing_period",
            "monthly",
            ("Claude Max 5x", "Max 5x"),
            """Features | Free | Pro | Max 5x | Max 20x
Billing cycle | n/a | Monthly and annual | Monthly | Monthly
""",
        ),
        (
            "offering.subscription.usage_allowance",
            "4x higher than standard limits",
            ("Google AI Pro", "AI Pro"),
            """Plan | Limit
Without an AI plan | Standard limits
AI Plus | 2x higher than standard limits
AI Pro | 4x higher than standard limits
AI Ultra | 5x or 20x higher than AI Pro limits depending on your subscription
""",
        ),
        (
            "offering.subscription.usage_allowance",
            "5x more usage than Pro",
            ("Claude Max 5x", "Max 5x", "5x"),
            "Choose 5x or 20x more usage than Pro\n",
        ),
        (
            "offering.subscription.price",
            100,
            ("ChatGPT Pro 5x", "Pro $100"),
            "Pro $200 unlocks 20x usage, while Pro $100 unlocks 5x higher usage than Plus.\n",
        ),
        (
            "offering.subscription.programmatic_or_agent_use",
            "Codex",
            ("ChatGPT Plus", "Plus plans"),
            "Plus plans include GPT-6 Astra in ChatGPT Work and Codex.\n",
        ),
        (
            "offering.subscription.programmatic_or_agent_use",
            "Expanded Google AI Studio, Google Antigravity, and Jules limits",
            ("Google AI Pro", "AI Pro"),
            """Features | Google AI Plus /mo | Google AI Pro /mo | Google AI Ultra 5x /mo
Google Antigravity
Agent requests | Limited | Expanded | Higher
Google AI Studio 6
Access to our most capable models | Limited | Expanded | Higher
Jules 7
Task limits | Limited | Expanded | Higher
""",
        ),
        (
            "offering.subscription.programmatic_or_agent_use",
            "Grok Bot access",
            ("SuperGrok Plus",),
            """SuperGrok
$30/month
Grok Bot access
SuperGrok Plus
$100/month
Everything in SuperGrok, plus:
Create 1080p videos
""",
        ),
    ],
)
def test_subscription_page_extracts_supported_plan_facts(field, value, names, page) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"plan#{field}"),
        subject="provider/subscription/plan",
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


CHATGPT_MODELS = """Models
GPT-6 Astra
Plan: Go, Feature: GPT-6 Astra, No
Plan: Plus, Feature: GPT-6 Astra, Yes
Plan: Pro, Feature: GPT-6 Astra, Expanded
GPT-5.6 Sol Pro
Plan: Go, Feature: GPT-5.6 Sol Pro, No
Plan: Plus, Feature: GPT-5.6 Sol Pro, No
Plan: Pro, Feature: GPT-5.6 Sol Pro, Yes
GPT-5.6 Terra
Plan: Go, Feature: GPT-5.6 Terra, Limited access in Work and Codex on desktop
Plan: Plus, Feature: GPT-5.6 Terra, Yes
Plan: Pro, Feature: GPT-5.6 Terra, Unlimited*
GPT-5 Thinking Mini
Plan: Go, Feature: GPT-5 Thinking Mini, Yes
Plan: Plus, Feature: GPT-5 Thinking Mini, Expanded
Plan: Pro, Feature: GPT-5 Thinking Mini, Unlimited*
GPT Instant total context window
Plan: Plus, Feature: GPT Instant total context window, 54K
Codex
Plan: Plus, Feature: Codex, Yes
"""


def _chatgpt_models_claim(names, value):
    return verify.Claim(
        target=verify.TargetRef(kind="fact", id="openai/subscription/plan#models"),
        subject="openai/subscription/plan",
        names=names,
        field="offering.subscription.models_covered",
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="model-201-openai-pricing",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )


@pytest.mark.parametrize(
    ("names", "value"),
    [
        (("ChatGPT Plus", "Plus"), ["openai/gpt-6-astra", "openai/gpt-5-6-terra"]),
        (("ChatGPT Pro 20x", "Pro"), ["openai/gpt-6-astra", "openai/gpt-5-6-terra"]),
        (("ChatGPT Go", "Go"), ["openai/gpt-5-6-terra"]),
    ],
)
def test_subscription_page_reads_a_chatgpt_plan_column(names, value) -> None:
    # GPT-5.6 Sol Pro and GPT-5 Thinking Mini have no catalogue ID: the facet
    # holds catalogue IDs only, so they cannot be claimed and are not required.
    claim = _chatgpt_models_claim(names, value)

    readings = verify.SubscriptionPageExtractor().extract(claim, CHATGPT_MODELS)

    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(
    ("names", "value"),
    [
        # Go's GPT-6 Astra cell is "No".
        (("ChatGPT Go", "Go"), ["openai/gpt-6-astra", "openai/gpt-5-6-terra"]),
        # A catalogued model the column lists is missing from the claim.
        (("ChatGPT Plus", "Plus"), ["openai/gpt-6-astra"]),
    ],
)
def test_subscription_page_chatgpt_column_rejects_a_wrong_model_set(names, value) -> None:
    claim = _chatgpt_models_claim(names, value)

    readings = verify.SubscriptionPageExtractor().extract(claim, CHATGPT_MODELS)

    assert [d.field for d in verify.compare(claim, readings)] == ["value"]


TEAM_CARD = """Pricing varies by seat type and billing interval:
Standard seats
$25 per member per month, billed monthly
$20 per member per month, billed annually
Premium seats
$125 per member per month, billed monthly
$100 per member per month, billed annually
"""
MISTRAL_CARD = """Popular
Pro
Education plan
Full access to Vibe for all-day coding and long-running tasks.
$14.99
/mo
Excluding taxes
"""
ZAI_CARD = """## Max
Max Usage
Power use
$117.6/month$168/month
Subscribe
- 14× Lite usage
"""
MINIMAX_TABLE = """| Plus | Max | Ultra
Price | $22 /month | $55 /month | $132 /month
Best for | Personal projects | Daily coding | Heavy Agent workflows
"""
GEMINI_TIERS = """Starting at:
$99.99/ month
$99.99/ month: 5x higher usage limits vs. AI Pro
$199.99 / month: 20x higher usage limits vs. AI Pro
"""
SEAT_TABLE = """Seat type | Price per seat | Included access | Billing model
Standard seat | Monthly plan: $25 per user per month Annual plan: $20 per user per month, billed annually | ChatGPT, ChatGPT Work, and Codex | Fixed per-user cost
Premium seat | Monthly plan: $125 per user per month Annual plan: $100 per user per month, billed annually | ChatGPT, ChatGPT Work, and Codex with higher usage limits | Fixed per-user cost
"""
MODEL_LIST_TABLE = """| Pro
Supported models | Only the following exact model versions are supported: Recommended models: qwen3.7-plus (vision), glm-5 , and MiniMax-M2.5 More models: qwen3-max-2026-01-23 , and glm-4.7 Models not listed above are not supported.
Price | $ 50 /month
"""


@pytest.mark.parametrize(
    ("field", "value", "names", "page"),
    [
        ("offering.subscription.price", 25, ("Standard seats",), TEAM_CARD),
        ("offering.subscription.billing_period", "monthly", ("Standard seats",), TEAM_CARD),
        ("offering.subscription.price", 125, ("Premium seats",), TEAM_CARD),
        ("offering.subscription.price", 14.99, ("Pro",), MISTRAL_CARD),
        ("offering.subscription.billing_period", "monthly", ("Pro",), MISTRAL_CARD),
        ("offering.subscription.price", 168, ("Max",), ZAI_CARD),
        ("offering.subscription.billing_period", "monthly", ("Max",), ZAI_CARD),
        ("offering.subscription.price", 55, ("Max",), MINIMAX_TABLE),
        ("offering.subscription.billing_period", "monthly", ("Ultra",), MINIMAX_TABLE),
        ("offering.subscription.price", 199.99, ("Google AI Ultra 20x", "Ultra 20x", "20x"),
         GEMINI_TIERS),
        ("offering.subscription.usage_allowance", "5x higher usage limits vs. AI Pro",
         ("Google AI Ultra 5x", "Ultra 5x", "5x"), GEMINI_TIERS),
        ("offering.subscription.price", 125, ("Premium seat",), SEAT_TABLE),
        ("offering.subscription.programmatic_or_agent_use",
         "ChatGPT, ChatGPT Work, and Codex", ("Standard seat",), SEAT_TABLE),
        ("offering.subscription.models_covered",
         ["qwen/qwen3-7-plus", "zhipu/glm-5", "minimax/minimax-m2-5", "zhipu/glm-4-7"],
         ("Pro",), MODEL_LIST_TABLE),
        ("offering.subscription.models_covered", ["zhipu/glm-5-3", "zhipu/glm-5-3-flash"],
         ("Lite",), "Supported Models\nAll plans support GLM-5.3, GLM-5.3-Flash.\n"),
        ("offering.subscription.models_covered", ["xai/grok-4-6"], ("Business",),
         "### Models\nImagine\nVoice\nGrok 4.6\n### Security & compliance\n"),
    ],
)
def test_subscription_page_reads_plan_cards_and_tables(field, value, names, page) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"plan#{field}"),
        subject="provider/subscription/plan",
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


PLAN_ARTICLE = """Skip to main content
What is the Enterprise plan?
Updated over
Enterprise uses a single seat type, priced per user per month and billed annually.
All usage is billed at API rates. There are no per-seat usage limits and no included token allowance.
"""


@pytest.mark.parametrize(
    ("field", "value", "names", "page"),
    [
        ("offering.subscription.usage_allowance",
         "There are no per-seat usage limits and no included token allowance.",
         ("Claude Enterprise", "Enterprise plan"), PLAN_ARTICLE),
        ("offering.subscription.billing_period", "annual",
         ("Claude Enterprise", "Enterprise plan"), PLAN_ARTICLE),
        ("offering.subscription.usage_allowance", "Up to 6,000 requests per 5 hours",
         ("Pro",), "| Pro\nQuota | Up to 6,000 requests per 5 hours\n"),
    ],
)
def test_subscription_page_reads_plan_articles_and_quota_rows(field, value, names, page) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"plan#{field}"),
        subject="provider/subscription/plan",
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


def test_a_plan_article_does_not_speak_for_another_plan() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="plan#allowance"),
        subject="provider/subscription/plan",
        names=("Claude Team", "Team plan"),
        field="offering.subscription.usage_allowance",
        value="There are no per-seat usage limits and no included token allowance.",
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, PLAN_ARTICLE)

    assert verify.compare(claim, readings) != []


#: An abridged Team plan help article (support.claude.com, read 2026-09-29): a skip
#: link, title, "Updated" stamp, one labelled line per seat, then the help
#: centre's footer (MODEL-240).
TEAM_HELP_PAGE = """Skip to main content
What is the Team plan?
Updated over a week ago
The Team plan is a paid plan for our Claude chat experience built for ambitious teams.
Usage limits differ between Standard and Premium seats in the following ways:
Standard seats: Team plan Standard seats include 1.25x the Pro plan's per-session usage \
allowance and have a weekly usage limit that applies across all models.
Premium seats: Team plan Premium seats include 6.25x the Pro plan's per-session usage \
allowance and have a weekly usage limit that applies across all models.
Did this answer your question?
Related Articles
What is the Enterprise plan?
"""

_CHROME = {"Skip to main content", "Updated over a week ago", "Did this answer your question?",
           "Related Articles", "What is the Enterprise plan?"}


#: The names MODEL-201 filed for the Premium seat, as the verification queue has them.
_PREMIUM = ("Claude Team (Premium seat)", "Premium seats", "Team plan", "Team", "team-premium")


def _seat_claim(names, value, field="offering.subscription.usage_allowance"):
    return verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"anthropic/subscription/team#{field}"),
        subject="anthropic/subscription/team",
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )


@pytest.mark.parametrize(
    ("names", "value"),
    [
        (_PREMIUM, "6.25x the Pro plan's per-session usage allowance"),
        (("Claude Team (Standard seat)", "Standard seats", "Team plan", "Team", "team-standard"),
         "1.25x the Pro plan's per-session usage allowance"),
    ],
)
def test_a_plan_article_reads_the_allowance_its_seat_line_states(names, value) -> None:
    claim = _seat_claim(names, value)

    readings = verify.SubscriptionPageExtractor().extract(claim, TEAM_HELP_PAGE)

    assert verify.compare(claim, readings) == []


def test_a_seat_line_does_not_speak_for_another_seat() -> None:
    claim = _seat_claim(_PREMIUM, "1.25x the Pro plan's per-session usage allowance")

    readings = verify.SubscriptionPageExtractor().extract(claim, TEAM_HELP_PAGE)

    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(
    "field",
    ["offering.subscription.usage_allowance", "offering.subscription.coverage_quote",
     "offering.subscription.programmatic_or_agent_use"],
)
def test_no_subscription_reading_is_page_chrome(field) -> None:
    claim = _seat_claim(_PREMIUM, "a value this page does not state", field)

    readings = verify.SubscriptionPageExtractor().extract(claim, TEAM_HELP_PAGE)
    diffs = verify.compare(claim, readings)

    assert not {r.value for r in readings} & _CHROME
    assert not {d.found for d in diffs} & _CHROME


@pytest.mark.parametrize(
    ("field", "value", "names", "page"),
    [
        # Another seat's price, and a seat's annual rate when a monthly one is published.
        ("offering.subscription.price", 125, ("Standard seats",), TEAM_CARD),
        ("offering.subscription.price", 20, ("Standard seats",), TEAM_CARD),
        # Another tier's column and another tier's line.
        ("offering.subscription.price", 22, ("Max",), MINIMAX_TABLE),
        ("offering.subscription.price", 99.99, ("Google AI Ultra 20x", "Ultra 20x", "20x"),
         GEMINI_TIERS),
        # A price published only as billed annually is not a monthly plan.
        ("offering.subscription.billing_period", "monthly", ("Pro",),
         "Pro\nAdvanced answers\n$17\n/month when billed annually\n"),
    ],
)
def test_subscription_page_plan_cards_reject_a_sibling_value(field, value, names, page) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"plan#{field}"),
        subject="provider/subscription/plan",
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(
    "page",
    [
        "Plus plans do not include Codex.",
        "Plus plans don't include Codex.",
        "Plus plans include no Codex.",
        "Plus plans no longer include Codex.",
        "Plus plans never include Codex.",
        "Plus plans will not include Codex.",
        "Codex is not included with Plus plans.",
    ],
)
def test_subscription_page_preserves_codex_restrictions(page) -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="openai/subscription/plus#agent-use"),
        subject="openai/subscription/plus",
        names=("ChatGPT Plus", "Plus plans"),
        field="offering.subscription.programmatic_or_agent_use",
        value="Codex",
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert readings == [verify.Reading("Plus plans", page)]
    assert verify.compare(claim, readings) == [verify.Diff("value", "Codex", page)]


def test_zero_retention_phrase_means_zero_retention_days() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="offering#retention"),
        subject="provider/model/global/standard",
        names=("Provider API",),
        field="offering.data.retention",
        value=0,
        unit="days",
        collector=COLLECTOR,
        sources=(verify.SourceRef(source_id="provider-doc",
                                  snapshot_ref="sha256:" + "0" * 64,
                                  cited_regions=["governance"]),),
    )
    assert verify.compare(claim, [verify.Reading("Provider API", "zero data retention")]) == []


def test_a_mismatch_records_a_structured_diff(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    record = log.latest()[("evidence", "sol-max-filed-as-default")]
    assert record.outcome == "mismatch"
    assert json.loads(record.diff) == [
        {"field": "effort", "expected": "default", "found": "max"}]
    sibling = log.latest()[("evidence", "sol-copied-from-sibling")]
    diff = {d["field"]: d for d in json.loads(sibling.diff)}
    assert diff["model"] == {"field": "model", "expected": "GPT-6 Sol", "found": "GPT-6 Astra"}
    assert diff["value"]["expected"] == "58.3 percent"
    assert diff["value"]["found"] == "64.0 percent"


def test_mismatches_and_unreachables_are_requeued_for_recrawl(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    recrawl = {t.id: outcome for t, outcome in verify.Queue(log.directory).recrawl_requests()}
    assert recrawl == {e["id"]: e["expect"] for e in SPEC["claims"]
                       if e["expect"] in ("mismatch", "unreachable")}


def test_a_second_run_has_nothing_left_to_do(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    before = read_log(log.path)
    report = verify.run(verify.Queue(log.directory), log, regions,
                        verify.deterministic_extractors(), today=TODAY)
    # Unreadable and unbound claims remain pending, with no fabricated receipt.
    assert [r.target.id for r in report.results] == ["orion-absent", "sol-prose-no-extractor"]
    assert read_log(log.path) == before


def test_a_fetch_that_failed_in_this_run_is_unreachable_and_logged(store, log) -> None:
    from decision.sources import FetchResult, recheck

    source = Source(
        id="seeded-missing",
        url="https://gone.example.test/page",
        normaliser="html-default",
        cited_regions=[CitedRegion(id="results", locator={"kind": "table", "value": "0"})],
    )

    class _Down:
        def fetch(self, url, **kwargs):
            return FetchResult("unreachable", 503, error="HTTP 503")

    fetched = recheck([source], {}, [], fetcher=_Down(), store=store, now=NOW)
    state = fetched.states["seeded-missing"]
    assert state.consecutive_failures == 1
    assert state.quarantined is False
    assert not (store.root / "fetch-failures").exists()
    entry = next(row for row in SPEC["claims"] if row["id"] == "sol-copy-missing")
    src = entry["source"]
    claim = verify.Claim(
        target=TargetRef(kind=entry.get("kind", "evidence"), id=entry["id"]),
        subject=entry["subject"],
        names=tuple(entry["names"]),
        field=entry["field"],
        label=entry.get("label"),
        value=entry["value"],
        unit=entry.get("unit"),
        conditions=entry.get("conditions", {}),
        collector=COLLECTOR,
        sources=(SourceRef(source_id=src["id"], snapshot_ref="sha256:" + "0" * 64,
                           cited_regions=src["regions"]),),
    )
    queue = verify.Queue(log.directory)
    queue.file(claim, at=NOW)
    regions = verify.StoredRegions(store, {source.id: source})
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    assert [(r.target.id, r.outcome) for r in report.results] == [
        ("sol-copy-missing", "unreachable")]
    assert report.results[0].reason == "unreachable:seeded-missing#results"
    assert report.results[0].verification is not None
    assert log.latest()[("evidence", "sol-copy-missing")].outcome == "unreachable"
    assert queue.pending() == ([], [])


def _unretained(entry: dict) -> verify.Claim:
    src = entry["source"]
    return verify.Claim(
        target=TargetRef(kind=entry.get("kind", "evidence"), id=entry["id"]),
        subject=entry["subject"],
        names=tuple(entry["names"]),
        field=entry["field"],
        label=entry.get("label"),
        value=entry["value"],
        unit=entry.get("unit"),
        conditions=entry.get("conditions", {}),
        collector=COLLECTOR,
        sources=(SourceRef(source_id=src["id"], snapshot_ref="sha256:" + "0" * 64,
                           cited_regions=src["regions"]),),
    )


def _queue_unretained(log, *wanted: str) -> verify.Queue:
    queue = verify.Queue(log.directory)
    for entry in SPEC["claims"]:
        if entry["id"] in wanted:
            queue.file(_unretained(entry), at=NOW)
    return queue


def test_an_empty_cache_is_unreachable_and_logged(store, log) -> None:
    regions = verify.StoredRegions(store, verify.load_sources(FIXTURES / "sources.yaml"))
    queue = _queue_unretained(log, "sol-default", "sol-context")
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    assert [(r.target.id, r.outcome) for r in report.results] == [
        ("sol-default", "unreachable"),
        ("sol-context", "unreachable"),
    ]
    assert [r.reason for r in report.results] == [
        "unreachable:seeded-leaderboard#results",
        "unreachable:seeded-model-page#specs",
    ]
    assert all(r.verification is not None for r in report.results)
    assert [record.outcome for record in log.records()] == ["unreachable", "unreachable"]
    assert report.counts["unreachable"] == 2
    assert report.counts["skipped_no_copy"] == 0
    assert queue.pending() == ([], [])


def test_an_empty_cache_skips_claims_when_asked_and_leaves_them_queued(store, log) -> None:
    regions = verify.StoredRegions(
        store, verify.load_sources(FIXTURES / "sources.yaml"), skip_absent_copies=True,
    )
    queue = _queue_unretained(log, "sol-default", "sol-context")
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    assert [(r.target.id, r.outcome, r.verification) for r in report.results] == [
        ("sol-default", "skipped", None),
        ("sol-context", "skipped", None),
    ]
    assert [r.reason for r in report.results] == [
        "no retained copy in this cache: seeded-leaderboard#results",
        "no retained copy in this cache: seeded-model-page#specs",
    ]
    assert log.records() == []
    assert report.counts["skipped"] == 2
    assert report.counts["skipped_no_copy"] == 2
    pending, unknown = queue.pending()
    assert unknown == []
    assert [claim.target.id for claim in pending] == ["sol-default", "sol-context"]


def test_opt_in_keeps_a_corrupt_copy_unreachable_and_logged(store, log) -> None:
    entry = next(row for row in SPEC["claims"] if row["id"] == "sol-default")
    claim = _claim(entry, store)
    store.path(claim.sources[0].snapshot_ref).write_bytes(b"not the retained copy")
    regions = verify.StoredRegions(
        store, verify.load_sources(FIXTURES / "sources.yaml"), skip_absent_copies=True,
    )
    queue = verify.Queue(log.directory)
    queue.file(claim, at=NOW)
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    assert [(r.target.id, r.outcome) for r in report.results] == [("sol-default", "unreachable")]
    assert report.results[0].verification is not None
    assert report.results[0].reason == "unreachable:seeded-leaderboard#results"
    assert log.latest()[("evidence", "sol-default")].outcome == "unreachable"
    assert queue.pending() == ([], [])


def test_opt_in_keeps_an_unregistered_source_and_a_bad_citation_fail_closed(
    store, log,
) -> None:
    sources = verify.load_sources(FIXTURES / "sources.yaml")
    regions = verify.StoredRegions(store, sources, skip_absent_copies=True)
    missing = "sha256:" + "0" * 64
    slot = store.path(missing)
    slot.parent.mkdir(parents=True, exist_ok=True)
    slot.with_suffix(".citation.json").write_text("{", encoding="utf-8")

    def claim_for(source_id: str, region: str, ref: str) -> verify.Claim:
        entry = next(row for row in SPEC["claims"] if row["id"] == "sol-default")
        return verify.Claim(
            target=TargetRef(kind="evidence", id=f"{source_id}-{region}"),
            subject=entry["subject"],
            names=tuple(entry["names"]),
            field=entry["field"],
            label=entry.get("label"),
            value=entry["value"],
            unit=entry.get("unit"),
            conditions=entry.get("conditions", {}),
            collector=COLLECTOR,
            sources=(SourceRef(source_id=source_id, snapshot_ref=ref, cited_regions=[region]),),
        )

    queue = verify.Queue(log.directory)
    filed = [
        claim_for("not-a-source", "results", "sha256:" + "ab" * 32),
        claim_for("seeded-leaderboard", "no-such-region", "sha256:" + "cd" * 32),
        claim_for("seeded-leaderboard", "results", missing),
    ]
    for claim in filed:
        queue.file(claim, at=NOW)
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    # An unreadable citation is refused by the cite-only door before the
    # absent-copy rule. The opt-in must not reclassify it as a missing copy.
    assert [(r.target.id, r.outcome) for r in report.results] == [
        ("not-a-source-results", "unreachable"),
        ("seeded-leaderboard-no-such-region", "unreachable"),
        ("seeded-leaderboard-results", "skipped"),
    ]
    assert [r.reason for r in report.results] == [
        "unreachable:not-a-source#results",
        "unreachable:seeded-leaderboard#no-such-region",
        "malformed source URL or citation record; not verified",
    ]
    assert report.results[2].verification is None
    assert "no retained copy" not in (report.results[2].reason or "")
    closed = verify.StoredRegions(store, sources)
    same = verify.verify(filed[2], closed, verify.deterministic_extractors(), today=TODAY)
    assert (same.outcome, same.reason, same.verification) == (
        report.results[2].outcome, report.results[2].reason, None)
    assert [r.verification is not None for r in report.results] == [True, True, False]
    assert len(log.records()) == 2


def test_an_evidence_reading_with_no_sources_stays_unreachable(store) -> None:
    entry = next(row for row in SPEC["claims"] if row["id"] == "sol-default")
    claim = verify.Claim(
        target=TargetRef(kind="evidence", id="no-sources"),
        subject=entry["subject"],
        names=tuple(entry["names"]),
        field=entry["field"],
        value={"score": entry["value"]},
        unit=entry.get("unit"),
        collector=COLLECTOR,
        sources=(SourceRef(
            source_id="seeded-leaderboard",
            snapshot_ref="sha256:" + "a" * 64,
            cited_regions=["results"],
        ),),
    )
    object.__setattr__(claim, "sources", ())
    regions = verify.StoredRegions(store, verify.load_sources(FIXTURES / "sources.yaml"))
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "unreachable"
    assert result.verification is not None
    assert result.reason == ""


def test_a_stored_regions_subclass_with_an_all_zero_ref_stays_unreachable(store) -> None:
    """A failed rendered re-read pins the fetch to an all-zero ref. Flag off."""
    missing = "sha256:" + "0" * 64
    source = Source(
        id="page",
        url="https://example.test/page",
        normaliser="html-default",
        cited_regions=[CitedRegion(id="body", locator={"kind": "page", "value": ""})],
    )
    sources = {source.id: source}

    class CurrentSourceRegions(verify.StoredRegions):
        def __init__(self, source_id: str) -> None:
            super().__init__(store, sources)
            self.current = source_id

        def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
            if source_id != self.current:
                return None
            return super().text(source_id, copy_ref, region_id)

    claim = verify.Claim(
        target=TargetRef(kind="fact", id="lab/alpha#model.context_window"),
        subject="lab/alpha",
        names=("Alpha",),
        field="model.context_window",
        value=128000,
        unit="tokens",
        collector=VerificationActor(agent="collector", model_family="grok", method="read"),
        sources=(SourceRef(source_id="page", snapshot_ref=missing, cited_regions=["body"]),),
    )
    result = verify.verify(
        claim, CurrentSourceRegions("page"), verify.deterministic_extractors(), today=TODAY,
    )
    assert result.outcome == "unreachable"
    assert result.verification is not None
    assert result.reason == "unreachable:page#body"
    assert CurrentSourceRegions("page").skip_absent_copies is False


def test_a_retained_copy_that_matches_is_verified(store, regions, log) -> None:
    entry = next(row for row in SPEC["claims"] if row["id"] == "sol-default")
    queue = verify.Queue(log.directory)
    queue.file(_claim(entry, store), at=NOW)
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        at=NOW)
    assert [(r.target.id, r.outcome) for r in report.results] == [("sol-default", "verified")]
    assert log.latest()[("evidence", "sol-default")].outcome == "verified"
    assert queue.pending() == ([], [])


# --- two keys ----------------------------------------------------------------------------------


class _FakeLLM:
    def __init__(self, reply: str, *, family: str = "claude",
                 agent: str = "verify-llm") -> None:
        self.reply = reply
        self.calls: list[str] = []
        self.extractor = verify.LLMExtractor(
            self, agent=agent, model="claude-sonnet-5", model_family=family)

    def __call__(self, prompt: str) -> str:
        self.calls.append(prompt)
        return self.reply


def _prose_claim(store, collector=COLLECTOR) -> verify.Claim:
    entry = next(e for e in SPEC["claims"] if e["id"] == "sol-prose-no-extractor")
    claim = _claim(entry, store)
    return verify.Claim(**{**claim.__dict__, "collector": collector})


def test_the_llm_extractor_verifies_prose_and_records_its_model(store, regions) -> None:
    llm = _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol",
        "value": "400,000",
        "unit": "tokens",
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }]))
    extractors = [*verify.deterministic_extractors(), llm.extractor]
    result = verify.verify(_prose_claim(store), regions, extractors, today=TODAY)
    assert result.outcome == "verified"
    assert result.verification.verifier == VerificationActor(
        agent="verify-llm", model_family="claude", method="llm-extract:claude-sonnet-5")
    assert "400,000 tokens of context" in llm.calls[0]
    assert '"quoted_sentence"' in llm.calls[0]


def test_deterministic_extractors_are_used_before_the_llm(store, regions) -> None:
    llm = _FakeLLM("[]")
    entry = next(e for e in SPEC["claims"] if e["id"] == "sol-default")
    result = verify.verify(_claim(entry, store), regions,
                           [llm.extractor, *verify.deterministic_extractors()], today=TODAY)
    assert result.outcome == "verified"
    assert result.verification.verifier.model_family == "deterministic"
    assert llm.calls == []


def test_an_unparseable_llm_reply_is_not_evidence_of_absence(store, regions) -> None:
    llm = _FakeLLM("I think it is about 400k?")
    result = verify.verify(_prose_claim(store), regions,
                           [*verify.deterministic_extractors(), llm.extractor], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "extractor_error" in result.reason


def test_llm_reader_accepts_cli_markdown_fence_and_scoped_absence(store, regions) -> None:
    prose = _prose_claim(store)
    present = _FakeLLM("""```json
[{"subject":"GPT-6 Sol","value":"400,000","unit":"tokens",
  "quoted_sentence":"It accepts up to 400,000 tokens of context."}]
```""")
    assert verify.verify(prose, regions, [present.extractor], today=TODAY).outcome == "verified"

    absent_claim = verify.Claim(**{**prose.__dict__, "value": None})
    absent = _FakeLLM("[]")
    result = verify.verify(absent_claim, regions, [absent.extractor], today=TODAY)
    assert result.outcome == "verified"


# --- conditions stated once for a region (MODEL-233) -------------------------------------------

READER_REPLIES = yaml.safe_load((FIXTURES / "captioned-results.reader.yaml").read_text())
READER_CLAIMS = {e["id"]: e for e in SPEC["reader_claims"]}


def _replay(replies: dict) -> verify.LLMExtractor:
    """A reader that answers from recorded replies, by the label the prompt asks about."""

    def complete(prompt: str) -> str:
        label = re.search(r'gives for "([^"]+)"', prompt).group(1)
        return json.dumps(replies.get(label, []))

    return verify.LLMExtractor(complete, agent="verify-llm", model="claude-sonnet-5",
                               model_family="claude")


@pytest.mark.parametrize("claim_id", list(READER_CLAIMS))
def test_every_reader_claim_ends_as_expected(claim_id, store, regions) -> None:
    entry = READER_CLAIMS[claim_id]
    claim = _claim(entry, store)
    reader = _replay(READER_REPLIES["replies"])

    result = verify.verify(claim, regions, [*verify.deterministic_extractors(), reader],
                           today=TODAY)
    assert result.outcome == entry["expect"], result
    if "expect_reader_diff" in entry:
        alone = verify.verify(claim, regions, [reader], today=TODAY)
        assert sorted(d.field for d in alone.diffs) == entry["expect_reader_diff"], alone.diffs


def test_a_caption_effort_the_reader_leaves_null_is_the_model_233_mismatch(store, regions) -> None:
    claim = _claim(READER_CLAIMS["nimbus-caption-max"], store)
    result = verify.verify(claim, regions, [_replay(READER_REPLIES["before_model_233"])],
                           today=TODAY)
    assert result.outcome == "mismatch"
    assert [d.to_dict() for d in result.diffs] == [
        {"field": "effort", "expected": "max", "found": None}]


@pytest.mark.parametrize("effort, condition_sentence", [
    ("xhigh", None),
    ("xhigh", "Unless otherwise noted, all Nimbus 3 results use extended thinking at max effort"),
    ("max", "All Nimbus 3 results use max effort."),
], ids=["level-not-in-region", "level-not-in-sentence-or-region", "sentence-not-in-region"])
def test_an_effort_the_region_does_not_state_is_not_evidence(
        effort, condition_sentence, store, regions) -> None:
    # Told to carry a caption's condition to every value, a reader can attach one the
    # region never states, or quote a caption the region does not have.
    claim = _claim({**READER_CLAIMS["nimbus-caption-max"], "conditions": {"effort": effort}},
                   store)
    reader = _replay({"Coding": [{
        "subject": "Nimbus 3", "value": "71.2", "effort": effort,
        "quoted_sentence": "Coding | 71.2 | 64.0", "condition_sentence": condition_sentence,
    }]})
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "skipped"
    assert "extractor_error" in result.reason


CAPTION = ("Unless otherwise noted, all Nimbus 3 results use extended thinking at max effort, "
           "default sampling settings, averaged over five trials.")


@pytest.mark.parametrize("subject, value, effort", [
    ("GPT-6 Sol", "64.0", "max"),
    ("Nimbus 3", "71.2", "default"),
], ids=["caption-for-another-model", "caption-word-that-is-not-an-effort"])
def test_a_caption_does_not_lend_an_effort_it_does_not_state_for_the_value(
        subject, value, effort, store, regions) -> None:
    # The caption states max for Nimbus 3 only, and "default" only for sampling.
    claim = _claim({**READER_CLAIMS["nimbus-caption-max"], "names": [subject],
                    "value": float(value), "conditions": {"effort": effort}}, store)
    reader = _replay({"Coding": [{
        "subject": subject, "value": value, "effort": effort,
        "quoted_sentence": "Coding | 71.2 | 64.0", "condition_sentence": CAPTION,
    }]})
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "skipped"
    assert "extractor_error" in result.reason


@pytest.mark.parametrize("sibling_in_reply", [True, False], ids=["sibling-row", "no-sibling-row"])
def test_a_caption_for_a_longer_name_does_not_lend_its_effort_to_a_sibling(
        sibling_in_reply, store) -> None:
    # The Opus 5.5 system card caption names "Claude Opus 5.5"; the Claude Opus 5
    # column beside it has no stated effort (MODEL-233 review).
    caption = ("Unless otherwise noted, all Claude Opus 5.5 results use the following "
               "standard configuration: adaptive thinking at max effort.")
    regions = _InlineRegions("Evaluation | Claude Opus 5.5 | Claude Opus 5\n"
                             f"SWE-bench Pro | 89.9 | 79.2\n{caption}\n")
    claim = _claim({**READER_CLAIMS["nimbus-caption-max"], "names": ["Claude Opus 5"],
                    "label": "SWE-bench Pro", "value": 79.2}, store)
    rows = [{"subject": "Claude Opus 5", "value": "79.2", "effort": "max",
             "quoted_sentence": "SWE-bench Pro | 89.9 | 79.2", "condition_sentence": caption}]
    if sibling_in_reply:
        rows.append({**rows[0], "subject": "Claude Opus 5.5", "value": "89.9"})
    result = verify.verify(claim, regions, [_replay({"SWE-bench Pro": rows})], today=TODAY)
    assert result.outcome == "skipped"
    assert "extractor_error" in result.reason


OPUS_TABLE = "Evaluation | Claude Opus 5.5 | Claude Opus 5\nSWE-bench Pro | 89.9 | 79.2\n"


@pytest.mark.parametrize("region, effort, quote, condition_sentence", [
    (OPUS_TABLE + "Default sampling settings were used.\n", "default",
     "SWE-bench Pro | 89.9 | 79.2\nDefault sampling settings were used.", None),
    (OPUS_TABLE + "Claude Opus 5.5 SWE-bench Pro results use max effort.\n", "max",
     "SWE-bench Pro | 89.9 | 79.2", "Claude Opus 5.5 SWE-bench Pro results use max effort."),
    ("Claude Opus 5.5 uses max effort.\n" + OPUS_TABLE, "max",
     "SWE-bench Pro | 89.9 | 79.2", None),
    (OPUS_TABLE, "max", "SWE-bench Pro | 89.9 | 79.2", None),
    (OPUS_TABLE + "Claude Opus 5.5 uses max effort.\n", "max",
     "SWE-bench Pro | 89.9 | 79.2\nClaude Opus 5.5 uses max effort.", None),
], ids=["row-word-that-is-not-an-effort", "benchmark-sentence-about-another-model",
        "first-line-about-another-model", "qualifier-the-source-does-not-have",
        "quote-line-without-the-value"])
def test_the_region_must_state_the_effort_for_this_model(
        region, effort, quote, condition_sentence, store) -> None:
    # Independent review (codex) of the MODEL-233 fix: each of these verified a
    # Claude Opus 5 value at an effort the region states for no Opus 5 value.
    claim = _claim({**READER_CLAIMS["nimbus-caption-max"], "names": ["Claude Opus 5"],
                    "label": "SWE-bench Pro", "value": 79.2,
                    "conditions": {"effort": effort}}, store)
    subject = "Claude Opus 5 (max effort)" if region == OPUS_TABLE else "Claude Opus 5"
    rows = [{"subject": subject, "value": "79.2", "effort": effort,
             "quoted_sentence": quote, "condition_sentence": condition_sentence},
            {"subject": "Claude Opus 5.5", "value": "89.9", "effort": None,
             "quoted_sentence": quote}]
    result = verify.verify(claim, _InlineRegions(region), [_replay({"SWE-bench Pro": rows})],
                           today=TODAY)
    assert result.outcome == "skipped"
    assert "extractor_error" in result.reason


def test_an_effort_column_with_a_standard_cell_reads_as_default(store) -> None:
    claim = _claim({**READER_CLAIMS["nimbus-caption-max"], "value": 1.0,
                    "conditions": {"effort": "default"}}, store)
    reader = _replay({"Coding": [{"subject": "Nimbus 3", "value": "1", "effort": "default",
                                  "quoted_sentence": "Nimbus 3 | standard | 1"}]})
    regions = _InlineRegions("Model | Effort | Coding\nNimbus 3 | standard | 1\n")
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"


def test_a_heading_effort_needs_no_condition_sentence(store, regions) -> None:
    # Mistral's reply for DeepSeek-V4.1-Flash's HLE w/ tools row (MODEL-233): the
    # heading's effort, with no condition sentence quoted. A caption is not a
    # heading, so the same reply against the captioned region is refused.
    claim = _claim(READER_CLAIMS["nimbus-caption-max"], store)
    reader = _replay({"Coding": [{
        "subject": "Nimbus 3", "value": "71.2", "effort": "max", "condition_sentence": None,
        "quoted_sentence": "Coding | 71.2 | 64.0",
    }]})
    headed = _InlineRegions("Comparison with frontier models (Max reasoning effort)\n"
                            "Benchmark | Nimbus 3 | GPT-6 Sol\nCoding | 71.2 | 64.0\n")
    assert verify.verify(claim, headed, [reader], today=TODAY).outcome == "verified"
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "skipped"
    row_first = _InlineRegions("GPT-6 Sol (max effort) | 64.0\nNimbus 3 | 71.2\n")
    reader = _replay({"Coding": [{"subject": "Nimbus 3", "value": "71.2", "effort": "max",
                                  "quoted_sentence": "Nimbus 3 | 71.2"}]})
    assert verify.verify(claim, row_first, [reader], today=TODAY).outcome == "skipped"


class _InlineRegions:
    """Every cited region is ``text``."""

    def __init__(self, text: str) -> None:
        self.body = text

    def text(self, source_id, copy_ref, region_id):
        return self.body


def _offering_identifier_claim(facet: str, label: str) -> verify.Claim:
    return verify.Claim(
        target=TargetRef(kind="fact", id=f"offering#{facet}"),
        subject="provider/lab/nimbus/global/standard",
        names=("Nimbus 3",),
        field=facet,
        label=label,
        value="acme/model-v1:beta",
        collector=VerificationActor(agent="collector", model_family="openai", method="read"),
        sources=(SourceRef(source_id="provider-models", snapshot_ref="sha256:" + "0" * 64,
                           cited_regions=["models"]),),
    )


@pytest.mark.parametrize("facet,label", [
    ("offering.api_model_id", "API model ID"),
    ("offering.router_slug", "Router slug"),
])
@pytest.mark.parametrize("published,outcome", [
    ("acme/model-v1:beta", "verified"),
    ("Acme/model-v1:beta", "mismatch"),
    ("acme.model_v1.beta", "mismatch"),
    ("acme/model-v1/beta", "mismatch"),
])
def test_offering_identifiers_require_literal_source_values(
    facet, label, published, outcome,
) -> None:
    claim = _offering_identifier_claim(facet, label)
    regions = _InlineRegions(f"Model | {label}\nNimbus 3 | {published}\n")

    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)

    assert result.outcome == outcome
    assert result.verification is not None
    assert result.verification.target.value_hash == value_hash("acme/model-v1:beta")
    assert [d.to_dict() for d in result.diffs] == (
        [{"field": "value", "expected": "acme/model-v1:beta", "found": published}]
        if outcome == "mismatch" else []
    )


@pytest.mark.parametrize("facet,label", [
    ("offering.api_model_id", "API model ID"),
    ("offering.router_slug", "Router slug"),
])
def test_offering_identifiers_need_an_independent_verification_family(facet, label) -> None:
    claim = _offering_identifier_claim(facet, label)
    text = f"Nimbus 3 uses {label} acme/model-v1:beta."
    reply = json.dumps([{
        "subject": "Nimbus 3", "value": "acme/model-v1:beta", "quoted_sentence": text,
    }])
    regions = _InlineRegions(text)
    same_family = verify.LLMExtractor(
        lambda prompt: reply, agent="another-agent", model="gpt-reader", model_family="openai",
    )
    independent = verify.LLMExtractor(
        lambda prompt: reply, agent="another-agent", model="mistral-reader", model_family="mistral",
    )

    skipped = verify.verify(claim, regions, [same_family], today=TODAY)
    admitted = verify.verify(claim, regions, [independent], today=TODAY)

    assert skipped.outcome == "skipped"
    assert skipped.reason == "no_independent_extractor"
    assert skipped.verification is None
    assert admitted.outcome == "verified"
    assert admitted.verification is not None
    assert admitted.verification.target.value_hash == value_hash("acme/model-v1:beta")


@pytest.mark.parametrize("facet,label", [
    ("offering.api_model_id", "API model ID"),
    ("offering.router_slug", "Router slug"),
])
@pytest.mark.parametrize("published,quoted", [
    ("acme.model_v1.beta", "acme/model-v1:beta"),
    ("Acme/model-v1:beta", "acme/model-v1:beta"),
    ("acme.model_v1.beta", "acme.model_v1.beta"),
    ("acme/model-v1:beta-extended", "acme/model-v1:beta-extended"),
])
def test_offering_identifiers_reject_prose_values_missing_from_exact_source(
    facet, label, published, quoted,
) -> None:
    claim = _offering_identifier_claim(facet, label)
    source = f"Nimbus 3 uses {label} {published}."
    reader = verify.LLMExtractor(
        lambda prompt: json.dumps([{
            "subject": "Nimbus 3", "value": "acme/model-v1:beta",
            "quoted_sentence": f"Nimbus 3 uses {label} {quoted}.",
        }]),
        agent="another-agent", model="mistral-reader", model_family="mistral",
    )

    result = verify.verify(claim, _InlineRegions(source), [reader], today=TODAY)

    assert result.outcome == "skipped"
    assert result.verification is None
    assert "unparseable reply" in result.reason


@pytest.mark.parametrize("facet,label", [
    ("offering.api_model_id", "API model ID"),
    ("offering.router_slug", "Router slug"),
])
def test_offering_identifiers_accept_exact_prose_with_layout_whitespace(facet, label) -> None:
    claim = _offering_identifier_claim(facet, label)
    source = f"Nimbus 3  uses\n{label}\tacme/model-v1:beta."
    reader = verify.LLMExtractor(
        lambda prompt: json.dumps([{
            "subject": "Nimbus 3", "value": "acme/model-v1:beta",
            "quoted_sentence": f"Nimbus 3 uses {label} acme/model-v1:beta.",
        }]),
        agent="another-agent", model="mistral-reader", model_family="mistral",
    )

    result = verify.verify(claim, _InlineRegions(source), [reader], today=TODAY)

    assert result.outcome == "verified"
    assert result.verification is not None
    assert result.verification.target.value_hash == value_hash("acme/model-v1:beta")


def test_an_effort_named_in_the_model_cell_needs_no_condition_sentence(store) -> None:
    claim = _claim(READER_CLAIMS["nimbus-caption-max"], store)
    claim = verify.Claim(**{**claim.__dict__, "value": 66.6})
    reader = _replay({"Coding": [{
        "subject": "Nimbus 3 (max effort)", "value": "66.6", "effort": "max",
        "quoted_sentence": "Nimbus 3 (max effort) | 66.6",
    }]})
    regions = _InlineRegions("Model | Score\nNimbus 3 (max effort) | 66.6\n")
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"


def test_a_prompt_change_does_not_reuse_cached_replies(tmp_path, store, regions,
                                                        monkeypatch) -> None:
    calls: list[str] = []
    replies = READER_REPLIES["replies"]

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return json.dumps(replies["Coding"])

    reader = verify.LLMExtractor(complete, agent="verify-llm", model="claude-sonnet-5",
                                 model_family="claude",
                                 cache=verify.LLMCache(tmp_path / "llm-cache"))
    claim = _claim(READER_CLAIMS["nimbus-caption-max"], store)
    verify.verify(claim, regions, [reader], today=TODAY)
    verify.verify(claim, regions, [reader], today=TODAY)
    monkeypatch.setattr(verify, "LLM_PROMPT", verify.LLM_PROMPT + "\nOne more rule.\n")
    verify.verify(claim, regions, [reader], today=TODAY)
    assert len(calls) == 2


def test_a_scoped_key_value_region_can_verify_not_disclosed(store) -> None:
    from decision.model import Fact

    body = b"Model: Nimbus 3\nContext Window: 128K tokens\n"
    ref = store.put(body, source_url="https://fixture.example/")
    fact = Fact(
        id="lab/nimbus-3#model.max_output_tokens",
        subject={"kind": "model", "id": "lab/nimbus-3"},
        facet="model.max_output_tokens",
        state="not_disclosed",
        sources=[{
            "source_id": "nimbus-spec",
            "snapshot_ref": ref,
            "cited_regions": ["spec"],
        }],
    )
    claim = verify.Claim.from_fact(fact, names=["Nimbus 3"], collector=COLLECTOR)

    class Regions:
        def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
            return body.decode()

    result = verify.verify(claim, Regions(), verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "verified"


@pytest.mark.parametrize(
    ("label", "value", "unit"),
    [
        ("context window", 1_050_000, "tokens"),
        ("function calling", True, None),
        ("input", ["text", "image"], None),
    ],
)
def test_model_page_labels_are_read_deterministically(label, value, unit) -> None:
    text = """\
GPT-6 Astra
1,050,000 context window
Modalities
Input
Text, Image
Features
Function calling
Supported
"""
    claim = verify.Claim(
        target=TargetRef(kind="fact", id=f"astra-{label}"),
        subject="openai/gpt-6-astra",
        names=("GPT-6 Astra",),
        field=label,
        label=label,
        value=value,
        unit=unit,
        collector=COLLECTOR,
        sources=(SourceRef(
            source_id="astra-model-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["spec"],
        ),),
    )

    readings = verify.ModelPageExtractor().extract(claim, text)
    assert verify.compare(claim, readings) == []


def test_an_unrelated_table_does_not_block_a_later_deterministic_reader() -> None:
    text = """\
Model | Price
GPT-6 Astra | $10
GPT-6 Astra
1,050,000 context window
"""
    claim = verify.Claim(
        target=TargetRef(kind="fact", id="astra-context"),
        subject="openai/gpt-6-astra",
        names=("GPT-6 Astra",),
        field="model.context_window",
        label="context window",
        value=1_050_000,
        unit="tokens",
        collector=COLLECTOR,
        sources=(SourceRef(
            source_id="astra-model-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["spec"],
        ),),
    )

    class Regions:
        def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
            return text

    result = verify.verify(claim, Regions(), verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "verified"


def test_structured_snapshot_rows_are_read_by_subject_and_label() -> None:
    text = json.dumps({
        "source_url": "https://board.example.test/results",
        "rows": [{"model_name": "GPT-6 Astra", "rating": 1498.47,
                  "leaderboard_publish_date": "2026-09-13"}],
    })
    claim = verify.Claim(
        target=TargetRef(kind="evidence", id="astra-arena"),
        subject="openai/gpt-6-astra",
        names=("GPT-6 Astra",),
        field="arena_elo_style_control",
        label="rating",
        value=1498.47,
        unit="Arena score (Elo scale)",
        conditions={"date": "2026-09-13"},
        collector=COLLECTOR,
        sources=(SourceRef(
            source_id="arena-snapshot",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["rows"],
        ),),
    )

    readings = verify.StructuredDataExtractor().extract(claim, text)
    assert verify.compare(claim, readings) == []


def test_structured_reader_verifies_evidence_uncertainty_and_quality_metadata() -> None:
    sources = {
        "arena": json.dumps({"rows": [{
            "model_name": "GPT-6 Astra",
            "rating": 1507.5817,
            "rating_lower": 1499.4288,
            "rating_upper": 1515.7347,
            "vote_count": 5783.0,
            "leaderboard_publish_date": "2026-09-13",
        }]}),
        "math": json.dumps({"rows": [{
            "model": "GPT-6 Astra",
            "accuracy": 95.83,
            "release_warning": True,
        }]}),
        "math-quality": json.dumps({"rows": [{
            "model": "AIME 2026",
            "deprecated": True,
        }]}),
    }

    class Regions:
        def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
            return sources[source_id]

    def ref(source_id: str) -> SourceRef:
        return SourceRef(
            source_id=source_id,
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["rows"],
        )

    arena = verify.Claim(
        target=TargetRef(kind="evidence", id="astra-arena"),
        subject="openai/gpt-6-astra",
        names=("GPT-6 Astra",),
        field="arena_elo_overall",
        label="rating",
        value={
            "score": 1507.58,
            "interval": [1499.43, 1515.73],
            "n": 5783,
            "quality_flags": [],
        },
        unit="Arena score (Elo scale)",
        conditions={"date": "2026-09-13"},
        collector=COLLECTOR,
        sources=(ref("arena"),),
    )
    quality = verify.Claim(
        target=TargetRef(kind="evidence", id="astra-aime"),
        subject="openai/gpt-6-astra",
        names=("GPT-6 Astra",),
        field="aime_2026",
        label="accuracy",
        value={
            "score": 95.83,
            "interval": None,
            "n": None,
            "quality_flags": ["contamination_warning", "deprecated"],
        },
        unit="percent",
        collector=COLLECTOR,
        sources=(ref("math"), ref("math-quality")),
    )

    for claim in (arena, quality):
        result = verify.verify(
            claim, Regions(), verify.deterministic_extractors(), today=TODAY
        )
        assert result.outcome == "verified"
        assert result.verification.target.value_hash == value_hash(claim.value)


def test_the_collector_never_verifies_its_own_value(store, regions) -> None:
    # The collector is the same agent and model family as the only extractor that accepts
    # prose: model validation refuses the pair, so nothing is verified.
    llm = _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol", "value": "400000", "unit": "tokens",
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }]),
                   family="grok")
    same = VerificationActor(agent="verify-llm", model_family="grok", method="anything")
    result = verify.verify(_prose_claim(store, same), regions,
                           [*verify.deterministic_extractors(), llm.extractor], today=TODAY)
    assert result.outcome == "skipped"
    assert result.reason == "no_independent_extractor"
    assert llm.calls == []


def test_same_agent_different_model_family_is_independent(store, regions) -> None:
    llm = _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol", "value": "400000", "unit": "tokens",
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }]))
    same_agent = VerificationActor(agent="verify-llm", model_family="grok", method="scrape")
    result = verify.verify(_prose_claim(store, same_agent), regions,
                           [*verify.deterministic_extractors(), llm.extractor], today=TODAY)
    assert result.outcome == "verified"


# --- comparison rules --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hint", "number", "unit"),
    [
        ("71.2", "%", 71.2, "percent"),
        ("71.2%", None, 71.2, "percent"),
        ("400K tokens", None, 400, "k_tokens"),
        ("400,000 tokens", None, 400000, "tokens"),
        ("$2.50 / 1M tokens", None, 2.5, "usd_per_1m_tokens"),
        ("400K", "tokens", 400, "k_tokens"),
        ("n/a", None, None, None),
    ],
)
def test_quantities_parse_with_their_units(text, hint, number, unit) -> None:
    q = verify.parse_quantity(text, hint)
    if number is None:
        assert q is None
    else:
        assert (q.number, q.unit) == (number, unit)


@pytest.mark.parametrize(
    ("claimed", "unit", "found", "ok"),
    [
        (71.2, "percent", "71.2%", True),
        (71.24, "percent", "71.2%", True),   # the claim carries more digits than the source
        (71, "percent", "71.2%", True),      # the claim is the source rounded
        (71.3, "percent", "71.2%", False),
        (0.712, "fraction", "71.2%", True),
        (5.388066666666667, "p-MRR (x100)", "0.05388066666666667 fraction", True),
        (-2.9, "p-MRR (x100)", "-0.029 fraction", True),
        (5.388066666666667, "p-MRR (x100)", "0.5388066666666667 fraction", False),
        (400000, "tokens", "400K tokens", True),
        (401000, "tokens", "400,000 tokens", False),
    ],
)
def test_the_rounding_tolerance(claimed, unit, found, ok) -> None:
    assert verify.numbers_agree(claimed, unit, verify.parse_quantity(found)) is ok


def test_the_tolerance_rule_is_recorded() -> None:
    assert "0.5" in verify.TOLERANCE_RULE


@pytest.mark.parametrize(
    ("cell", "name", "effort"),
    [
        ("GPT-6 Sol", "gpt 6 sol", None),
        ("GPT-6 Sol (max effort)", "gpt 6 sol", "max"),
        ("GPT-6 Sol [high]", "gpt 6 sol", "high"),
        ("GPT-6 Sol (thinking)", "gpt 6 sol thinking", None),
        ("GPT-6 Astra", "gpt 6 astra", None),
    ],
)
def test_model_cells_split_into_identity_and_effort(cell, name, effort) -> None:
    assert verify.split_model_cell(cell) == (name, effort)


# --- the log -----------------------------------------------------------------------------------


def _record(target_id: str, outcome: str, day: date) -> Verification:
    return Verification(
        target=VerificationTarget(kind="fact", id=target_id, value_hash=value_hash(1)),
        collector=COLLECTOR,
        verifier=VerificationActor(agent="v", model_family="deterministic", method="m"),
        method="m",
        outcome=outcome,
        date=day,
        diff='[{"field": "value"}]' if outcome == "mismatch" else None,
    )


def test_the_log_is_append_only_and_the_latest_outcome_wins(log) -> None:
    target = TargetRef(kind="fact", id="x")
    assert log.is_quarantined(target)  # never verified
    log.append(_record("x", "verified", date(2026, 9, 1)))
    assert not log.is_quarantined(target)
    log.append(_record("x", "mismatch", date(2026, 9, 1)))  # same day, later line
    assert log.is_quarantined(target)
    log.append(_record("x", "verified", date(2026, 9, 2)))
    assert not log.is_quarantined(target)
    log.append(_record("x", "unreachable", date(2026, 8, 30)))  # an older record, appended late
    assert not log.is_quarantined(target)
    assert len(read_log(log.path).splitlines()) == 4
    assert log.path.parent.name == "verification" and log.path.suffix == ".jsonl"


def test_quarantined_values_include_values_never_verified(log) -> None:
    log.append(_record("ok", "verified", TODAY))
    log.append(_record("bad", "mismatch", TODAY))
    never = TargetRef(kind="fact", id="never")
    ids = {t.id for t in log.quarantined_values([never, TargetRef(kind="fact", id="ok")])}
    assert ids == {"never"}
    assert {t.id for t in log.quarantined_values()} == {"bad"}


def test_module_level_quarantine_helpers_read_a_directory(log) -> None:
    log.append(_record("bad", "unreachable", TODAY))
    target = TargetRef(kind="fact", id="bad")
    assert verify.is_quarantined(target, directory=log.directory)
    [quarantined] = verify.quarantined_values(directory=log.directory)
    assert quarantined == VerificationTarget(
        kind="fact", id="bad", value_hash=value_hash(1)
    )


# --- triggers: change detection re-queues, --changed-only ---------------------------------------


def test_queue_stale_append_preserves_newer_claim_and_success(store, log) -> None:
    queue = verify.Queue(log.directory)
    old = _claim(SPEC["claims"][0], store)
    current = replace(old, value=123)
    newer = datetime(2026, 10, 20, tzinfo=UTC)
    queue.file(current, at=newer)
    queue.checked(verify.Result(current.target, "verified"), at=newer)
    queue.file(old, at=NOW)
    queue.checked(verify.Result(old.target, "mismatch"), at=NOW)
    before = read_log_bytes(queue.path)

    assert queue.filed() == {(current.target.kind, current.target.id): current}
    assert queue.pending() == ([], [])
    assert queue.recrawl_requests() == []
    assert read_log_bytes(queue.path) == before


def test_queue_stale_check_does_not_clear_a_newer_pending_claim(store, log) -> None:
    queue = verify.Queue(log.directory)
    claim = _claim(SPEC["claims"][0], store)
    queue.file(claim, at=datetime(2026, 10, 20, tzinfo=UTC))
    queue.checked(verify.Result(claim.target, "verified"), at=NOW)

    assert queue.pending() == ([claim], [])
    assert queue.recrawl_requests() == []


def test_queue_replays_copy_changes_in_time_order(store, log) -> None:
    queue = verify.Queue(log.directory)
    original = _claim(SPEC["claims"][0], store)
    first = original.sources[0]
    second = first.model_copy(update={"source_id": "second-source"})
    claim = replace(original, sources=(first, second))
    queue.file(claim, at=NOW)
    queue.checked(verify.Result(claim.target, "verified"), at=NOW)

    def changed(source_id, copy_digit, day):
        at = datetime(2026, 10, day, tzinfo=UTC)
        state = SourceState(source_id, SourceSnapshot(
            source_id=source_id, retrieved_at=at,
            page_fingerprint="sha256:" + copy_digit * 64,
            region_fingerprints={}, copy_ref="sha256:" + copy_digit * 64,
        ))
        queue.requeue(RecheckReport(
            requeue=[f"{claim.target.kind}:{claim.target.id}"], states={source_id: state},
        ), at=at)

    changed(first.source_id, "a", 20)
    changed(second.source_id, "b", 18)
    changed(first.source_id, "c", 19)

    [pending], unknown = queue.pending(changed_only=True)
    assert unknown == []
    assert [source.snapshot_ref for source in pending.sources] == [
        "sha256:" + "a" * 64, "sha256:" + "b" * 64,
    ]


def test_queue_compares_event_instants_across_offsets(store, log) -> None:
    queue = verify.Queue(log.directory)
    old = _claim(SPEC["claims"][0], store)
    current = replace(old, value=123)
    queue.file(current, at=datetime.fromisoformat("2026-10-19T23:30:00-04:00"))
    queue.file(old, at=datetime.fromisoformat("2026-10-20T02:00:00+00:00"))

    assert queue.pending() == ([current], [])


def test_queue_treats_legacy_naive_event_times_as_utc(store, log) -> None:
    queue = verify.Queue(log.directory)
    old = _claim(SPEC["claims"][0], store)
    current = replace(old, value=123)
    queue.file(current, at=datetime.fromisoformat("2026-10-19T23:30:00-04:00"))
    queue.file(old, at=datetime(2026, 10, 20, 2))

    assert queue.pending() == ([current], [])


def test_queue_same_time_preserves_append_order(store, log) -> None:
    queue = verify.Queue(log.directory)
    claim = _claim(SPEC["claims"][0], store)
    queue.file(claim, at=NOW)
    queue.checked(verify.Result(claim.target, "mismatch"), at=NOW)
    assert queue.pending() == ([], [])
    assert queue.recrawl_requests() == [(claim.target, "mismatch")]

    queue.file(claim, at=NOW)
    assert queue.pending() == ([claim], [])
    assert queue.recrawl_requests() == []


def test_changed_regions_are_reverified_against_the_new_copy(store, regions, log) -> None:
    _seeded_run(store, regions, log)
    queue = verify.Queue(log.directory)
    # The leaderboard changed: Sol's default score is now 65.0.
    page = (FIXTURES / "leaderboard.html").read_text().replace(
        "<td>64.0</td>", "<td>65.0</td>")
    new_ref = store.put(page.encode(), source_url="https://fixture.example/")
    state = SourceState("seeded-leaderboard", SourceSnapshot(
        source_id="seeded-leaderboard",
        retrieved_at=NOW,
        page_fingerprint="sha256:" + "1" * 64,
        region_fingerprints={},
        copy_ref=new_ref,
    ))
    report = RecheckReport(requeue=["evidence:sol-default", "evidence:sol-max"],
                           states={"seeded-leaderboard": state})
    queue.requeue(report, at=NOW)
    later = date(2026, 9, 25)
    result = verify.run(queue, log, regions, verify.deterministic_extractors(), today=later,
                        changed_only=True)
    assert {r.target.id: r.outcome for r in result.results} == {
        "sol-default": "mismatch", "sol-max": "verified"}
    assert log.is_quarantined(TargetRef(kind="evidence", id="sol-default"))
    assert not log.is_quarantined(TargetRef(kind="evidence", id="sol-max"))


def test_changed_only_skips_new_values(store, regions, log) -> None:
    queue = verify.Queue(log.directory)
    entry = next(e for e in SPEC["claims"] if e["id"] == "sol-default")
    queue.file(_claim(entry, store), at=NOW)
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY,
                        changed_only=True)
    assert report.results == []
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY)
    assert [r.outcome for r in report.results] == ["verified"]


def test_a_requeued_ref_with_no_filed_claim_is_reported(log) -> None:
    queue = verify.Queue(log.directory)
    queue.requeue(RecheckReport(requeue=["fact:nobody-filed-this"]), at=NOW)
    report = verify.run(queue, log, verify.StoredRegions(CopyStore(log.directory / "c"), {}),
                        verify.deterministic_extractors(), today=TODAY)
    assert report.results == []
    assert report.unknown == [TargetRef(kind="fact", id="nobody-filed-this")]


def test_refs_parse_as_kind_and_id() -> None:
    assert verify.target_ref("fact:openai/gpt-6#context_window") == TargetRef(
        kind="fact", id="openai/gpt-6#context_window")
    with pytest.raises(ValueError):
        verify.target_ref("openai/gpt-6")


# --- the CLI -----------------------------------------------------------------------------------


def _repo(tmp_path, store) -> Path:
    root = tmp_path / "repo"
    (root / "registry").mkdir(parents=True)
    (root / "registry" / "sources.yaml").write_text((FIXTURES / "sources.yaml").read_text())
    queue = verify.Queue(root / "verification")
    for entry in SPEC["claims"]:
        queue.file(_claim(entry, store), at=NOW)
    return root


def test_the_verify_flag_is_off_unless_the_job_asks(tmp_path, store, monkeypatch) -> None:
    from ops_cli import legacy as cli_mod

    seen = []
    real = verify.StoredRegions

    class RecordingRegions(real):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("skip_absent_copies", False))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(verify, "StoredRegions", RecordingRegions)
    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", str(store.root))
    root = _repo(tmp_path, store)
    help_text = CliRunner().invoke(
        cli_mod.app, ["verify", "--help"],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160"})
    assert help_text.exit_code == 0, help_text.output
    help_plain = " ".join(help_text.output.replace("│", " ").split())
    assert "cache that holds only the copies it fetched itself" in help_plain
    plain = CliRunner().invoke(cli_mod.app, ["verify", "--root", str(root), "--json"])
    assert plain.exit_code == 0, plain.output
    opted = CliRunner().invoke(
        cli_mod.app, ["verify", "--root", str(root), "--skip-absent-copies", "--json"])
    assert opted.exit_code == 0, opted.output
    assert seen == [False, True]


def test_cli_verifies_what_is_queued_and_prints_a_summary(tmp_path, store, monkeypatch) -> None:
    from ops_cli import legacy as cli_mod

    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", str(store.root))
    root = _repo(tmp_path, store)
    result = CliRunner().invoke(cli_mod.app, ["verify", "--root", str(root)])
    assert result.exit_code == 0, result.output
    counts = {k: sum(e["expect"] == k for e in SPEC["claims"])
              for k in ("verified", "mismatch", "unreachable", "skipped")}
    for outcome, n in counts.items():
        assert f"{outcome}: {n}" in result.output
    assert "no copy:" in result.output
    assert "skipped_no_copy" not in result.output
    assert "sol-max-filed-as-default" in result.output
    assert log_exists(root / "verification" / "log.jsonl")

    again = CliRunner().invoke(cli_mod.app, ["verify", "--root", str(root), "--changed-only",
                                             "--json"])
    assert again.exit_code == 0, again.output
    payload = json.loads(again.output)
    assert payload["changed_only"] is True
    assert payload["counts"] == {
        "verified": 0, "mismatch": 0, "unreachable": 0, "skipped": 0, "skipped_no_copy": 0}


def test_cli_claude_reader_uses_an_injected_extractor(tmp_path, store, monkeypatch) -> None:
    from ops_cli import legacy as cli_mod

    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", str(store.root))
    root = _repo(tmp_path, store)
    fake = _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens",
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }]), family="anthropic", agent="claude-cli")
    monkeypatch.setattr(verify, "claude_extractor", lambda **kwargs: fake.extractor)

    result = CliRunner().invoke(
        cli_mod.app, ["verify", "--root", str(root), "--llm-reader", "claude", "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    prose = next(row for row in payload["results"] if "sol-prose-no-extractor" in row["target"])
    assert prose["outcome"] == "verified"
    assert prose["verifier"] == {
        "agent": "claude-cli",
        "model_family": "anthropic",
        "method": "llm-extract:claude-sonnet-5",
    }
    assert any("400,000 tokens of context" in prompt for prompt in fake.calls)


def test_claude_reader_uses_the_requested_cli_and_unwraps_json(monkeypatch) -> None:
    seen = []

    def fake_run(command, **kwargs):
        seen.append((command, kwargs))
        answer = json.dumps([{
            "subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens",
            "quoted_sentence": "GPT-6 Sol has 400,000 tokens of context.",
        }])
        return subprocess.CompletedProcess(command, 0, json.dumps({"result": answer}), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    complete = verify.ClaudeCLICompletion()
    assert json.loads(complete("read this"))[0]["value"] == "400,000"
    command, kwargs = seen[0]
    assert command == [
        "claude", "-p", "read this", "--model", "claude-sonnet-5", "--effort", "low",
        "--output-format", "json", "--no-session-persistence",
    ]
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_llm_cache_key_is_copy_region_facet_and_names(tmp_path, store, regions) -> None:
    reply = json.dumps([{
        "subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens",
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }])
    llm = _FakeLLM(reply)
    extractor = verify.LLMExtractor(
        llm,
        agent="claude-cli",
        model="claude-sonnet-5",
        model_family="anthropic",
        cache=verify.LLMCache(tmp_path / "llm-cache"),
    )
    claim = _prose_claim(store)

    first = verify.verify(claim, regions, [extractor], today=TODAY)
    second = verify.verify(claim, regions, [extractor], today=TODAY)
    other_facet = verify.Claim(**{**claim.__dict__, "field": "model.max_output_tokens"})
    verify.verify(other_facet, regions, [extractor], today=TODAY)

    assert first.outcome == second.outcome == "verified"
    assert len(llm.calls) == 2


def test_sibling_claims_on_one_region_each_get_their_own_reading(tmp_path, store, regions) -> None:
    # A reply cached for one named subject must not answer for another, or it can
    # confirm a value the source never gave that sibling.
    replies = iter([
        json.dumps([{"subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens",
                     "quoted_sentence": "It accepts up to 400,000 tokens of context."}]),
        json.dumps([]),
    ])
    seen: list[str] = []

    def complete(prompt: str) -> str:
        seen.append(prompt)
        return next(replies)

    extractor = verify.LLMExtractor(
        complete, agent="claude-cli", model="claude-sonnet-5", model_family="anthropic",
        cache=verify.LLMCache(tmp_path / "llm-cache"),
    )
    claim = _prose_claim(store)
    sibling = verify.Claim(**{**claim.__dict__, "names": ("GPT-6 Luna",),
                              "target": verify.TargetRef(kind="fact", id="luna#context")})

    assert verify.verify(claim, regions, [extractor], today=TODAY).outcome == "verified"
    unbound = verify.verify(sibling, regions, [extractor], today=TODAY)
    assert unbound.outcome == "skipped"
    assert unbound.verification is None
    assert len(seen) == 2 and "GPT-6 Luna" in seen[1]


def test_claude_reader_stops_before_call_401(monkeypatch) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, '{"result":"[]"}', ""),
    )
    complete = verify.ClaudeCLICompletion(max_calls=1)
    assert complete("first") == "[]"
    with pytest.raises(verify.LLMCallBudgetExceededError, match="400-call budget|1-call budget"):
        complete("second")


def test_claims_build_from_model_evidence(store, regions) -> None:
    from decision.model import Evidence

    ref = store.put((FIXTURES / "leaderboard.html").read_bytes(), source_url="https://fixture.example/")
    evidence = Evidence(
        id="sol-default-from-model", subject={"kind": "model", "id": "openai/gpt-6-sol"},
        benchmark_id="seeded-coding", model_id_as_evaluated="GPT-6 Sol", score=64.0,
        unit="percent", source_url="https://leaderboard.example.test/coding",
        source_kind="independent_evaluator", evidence_date="2026-08-14",
        date_type="evaluated", verified_at="2026-08-20", effort="default",
        sources=[{"source_id": "seeded-leaderboard", "snapshot_ref": ref,
                  "cited_regions": ["results"]}],
    )
    claim = verify.Claim.from_evidence(evidence, names=["GPT-6 Sol"], collector=COLLECTOR,
                                       label="Score")
    # The harness is not on the evidence, so the source's harness column is a mismatch:
    # the claim dropped a qualifier the source attaches to the value.
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert [d.field for d in result.diffs] == ["harness"]


def test_claim_from_evidence_binds_decision_affecting_metadata() -> None:
    from decision.model import Evidence

    evidence = Evidence(
        id="alpha-composite",
        subject={"kind": "model", "id": "lab/alpha"},
        benchmark_id="seeded-coding",
        model_id_as_evaluated="Alpha",
        score=55.0,
        interval=[51.0, 59.0],
        n=500,
        quality_flags=["deprecated"],
        unit="percent",
        source_url="https://leaderboard.example.test/coding",
        source_kind="independent_evaluator",
        evidence_date="2026-08-14",
        date_type="evaluated",
        verified_at="2026-08-20",
        sources=[{
            "source_id": "seeded-leaderboard",
            "snapshot_ref": "sha256:" + "0" * 64,
            "cited_regions": ["results"],
        }],
    )

    claim = verify.Claim.from_evidence(
        evidence,
        names=["Alpha"],
        collector=COLLECTOR,
    )

    assert claim.value == {
        "score": 55.0,
        "interval": [51.0, 59.0],
        "n": 500,
        "quality_flags": ["deprecated"],
    }
    assert value_hash(claim.value) == (
        "sha256:671b0003430ee71833ba940afc9cf532504e4743f68e90afbbcc8977d81bbd9f"
    )


def _harness_reading(harness: str | None) -> _FakeLLM:
    return _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens", "harness": harness,
        "quoted_sentence": "It accepts up to 400,000 tokens of context.",
    }]))


@pytest.mark.parametrize(("found", "outcome"), [
    ("Claude Code in --bare mode", "verified"),  # named, but no registered version
    ("claude-code@2.1.282", "mismatch"),  # a registered harness is not `unregistered`
    (None, "mismatch"),  # the source names no harness at all
])
def test_an_unregistered_harness_claim_matches_a_named_unregistered_harness(
        store, regions, found, outcome) -> None:
    claim = _prose_claim(store)
    claim = verify.Claim(**{**claim.__dict__, "conditions": {"harness": "unregistered"}})
    result = verify.verify(claim, regions, [_harness_reading(found).extractor], today=TODAY)
    assert result.outcome == outcome
    if outcome == "mismatch":
        assert [d.field for d in result.diffs] == ["harness"]


@pytest.mark.parametrize(("found", "outcome"), [
    ("maximum thinking effort", "verified"),
    ("max reasoning effort", "verified"),
    ("high thinking effort", "mismatch"),
    # Mistral's reading of the Opus 5.5 system card caption (MODEL-233).
    ("adaptive thinking at max effort", "verified"),
    ("max effort, xhigh effort for one benchmark", "mismatch"),
    ("no max effort", "mismatch"),
    ("without max reasoning effort", "mismatch"),
    ("without adaptive thinking at max effort", "mismatch"),
    ("low effort rather than max effort", "mismatch"),
])
def test_an_effort_written_as_prose_is_read_as_its_level(store, found, outcome) -> None:
    claim = _prose_claim(store)
    claim = verify.Claim(**{**claim.__dict__, "conditions": {"effort": "max"}})
    sentence = f"At {found}, it accepts up to 400,000 tokens of context."
    reading = _FakeLLM(json.dumps([{
        "subject": "GPT-6 Sol", "value": "400,000", "unit": "tokens", "effort": found,
        "quoted_sentence": sentence,
    }]))
    regions = _InlineRegions(f"GPT-6 Sol is our most capable model. {sentence}")
    assert verify.verify(claim, regions, [reading.extractor], today=TODAY).outcome == outcome


# --- MODEL-201: plan facts (surfaces, families, quotes, allowance, CNY price) ----

CLAUDE_MODELS_TABLE = """Models and usage
Features | Free | Pro | Max 5x | Max 20x
Fable | No | Usage credits | 50% of weekly limits* | 50% of weekly limits*
Opus | No | Yes | Yes | Yes
Sonnet | Yes | Yes | Yes | Yes
Haiku | Yes | Yes | Yes | Yes
Context window | Up to 1M | Up to 1M | Up to 1M | Up to 1M
"""
CLAUDE_CODE_ARTICLE = """Use Claude Code with your Pro or Max plan
With Pro and Max plans, you now have access to both Claude on the web, desktop, and mobile apps and Claude Code in your terminal with one unified subscription.
Your Pro or Max plan also covers Claude Code in supported IDEs, including VS Code, Cursor and other VS Code forks.
"""
MAX_ARTICLE = """What is the Max plan?
Max 5x includes five times the Pro plan's per-session usage allowance. This tier is ideal for frequent users.
Max 20x includes 20 times the Pro plan's per-session usage allowance.
Your session-based usage limit will reset every five hours.
"""
PRO_TIERS = """General FAQ
Both Pro tiers include the same core capabilities. The main difference is usage allowance: Pro $100 unlocks 5x higher usage than Plus, while Pro $200 unlocks 20x usage than Plus.
"""
KIMI_PAGE = """Plan | Best for | Auto-renewing monthly | Auto-renewing annual
Andante | Everyday use | ¥49/month | Better value annually
Moderato | Productivity upgrade | ¥99/month | Better value annually
Plan Benefits
Andante — ¥49/month
About 30 Agent uses
Kimi Code available
Moderato — ¥99/month
Everything in Andante, plus:
About 60 Agent uses
Kimi Code available
Kimi Code also has a separate limit of 5 hours per week, which applies only to Kimi Code.
"""


def _plan_claim(field, value, names, subject="provider/subscription/plan"):
    return verify.Claim(
        target=verify.TargetRef(kind="fact", id=f"{subject}#{field}"),
        subject=subject,
        names=names,
        field=field,
        value=value,
        collector=COLLECTOR,
        sources=(verify.SourceRef(
            source_id="subscription-page",
            snapshot_ref="sha256:" + "0" * 64,
            cited_regions=["page"],
        ),),
    )


@pytest.mark.parametrize(
    ("field", "value", "names", "subject", "page"),
    [
        ("offering.subscription.families_covered",
         ["anthropic/claude-opus", "anthropic/claude-sonnet", "anthropic/claude-haiku"],
         ("Claude Pro", "Pro"), "anthropic/subscription/pro", CLAUDE_MODELS_TABLE),
        ("offering.subscription.families_covered",
         ["anthropic/claude-fable", "anthropic/claude-opus", "anthropic/claude-sonnet",
          "anthropic/claude-haiku"],
         ("Claude Max 5x", "Max 5x"), "anthropic/subscription/max-5x", CLAUDE_MODELS_TABLE),
        ("offering.subscription.coverage_quote",
         "Opus | No | Yes | Yes | Yes\nSonnet | Yes | Yes | Yes | Yes",
         ("Claude Pro", "Pro"), "anthropic/subscription/pro", CLAUDE_MODELS_TABLE),
        ("offering.subscription.surfaces",
         ["chat_app", "coding_tool:claude-code", "desktop_app", "mobile_app"],
         ("Claude Pro", "Pro"), "anthropic/subscription/pro", CLAUDE_CODE_ARTICLE),
        ("offering.subscription.allowance.multiplier", 20,
         ("Claude Max 20x", "Max 20x", "Max plan"), "anthropic/subscription/max-20x", MAX_ARTICLE),
        ("offering.subscription.allowance.relative_to", "anthropic/subscription/pro",
         ("Claude Max 5x", "Max 5x", "Max plan"), "anthropic/subscription/max-5x", MAX_ARTICLE),
        ("offering.subscription.allowance.window", "five hours",
         ("Claude Max 5x", "Max 5x", "Max plan"), "anthropic/subscription/max-5x", MAX_ARTICLE),
        ("offering.subscription.allowance.multiplier", 20,
         ("ChatGPT Pro 20x", "Pro $200", "Pro"), "openai/subscription/pro-20x", PRO_TIERS),
        ("offering.subscription.allowance.relative_to", "openai/subscription/plus",
         ("ChatGPT Pro 5x", "Pro $100", "Pro"), "openai/subscription/pro-5x", PRO_TIERS),
        ("offering.subscription.allowance.multiplier", 20,
         ("Google AI Ultra 20x", "Ultra 20x", "20x"), "google-gemini-api/subscription/ai-ultra-20x",
         GEMINI_TIERS),
        ("offering.subscription.allowance.relative_to", "google-gemini-api/subscription/ai-pro",
         ("Google AI Ultra 5x", "Ultra 5x", "5x"), "google-gemini-api/subscription/ai-ultra-5x",
         GEMINI_TIERS),
        ("offering.subscription.allowance.window", "five hours", ("Lite",),
         "zai/subscription/glm-coding-lite",
         "Each plan is subject to both a 5-hour usage limit and a weekly usage limit.\n"),
        ("offering.subscription.allowance.window", "five hours", ("Max",),
         "minimax/subscription/token-max",
         "| Plus | Max\nQuota windows | 5-hour rolling and weekly windows | 5-hour rolling and weekly windows\n"),
        ("offering.subscription.price_cny", 99, ("Moderato",), "moonshot/subscription/moderato",
         KIMI_PAGE),
        ("offering.subscription.billing_period", "monthly", ("Moderato",),
         "moonshot/subscription/moderato", KIMI_PAGE),
        ("offering.subscription.usage_allowance", "About 60 Agent uses", ("Moderato",),
         "moonshot/subscription/moderato", KIMI_PAGE),
        ("offering.subscription.programmatic_or_agent_use", "Kimi Code available",
         ("Moderato",), "moonshot/subscription/moderato", KIMI_PAGE),
        ("offering.subscription.usage_allowance", "More messages and web searches.", ("Pro",),
         "mistral/subscription/pro",
         MISTRAL_CARD + "More access and usage.\nMore messages and web searches.\nTeam\nSecure.\n$24.99\n"),
    ],
)
def test_plan_facts_are_read_from_plan_scoped_text(field, value, names, subject, page) -> None:
    claim = _plan_claim(field, value, names, subject)

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(
    ("field", "value", "names", "subject", "page"),
    [
        # Pro's Fable cell is "Usage credits": paid per use, not covered.
        ("offering.subscription.families_covered",
         ["anthropic/claude-fable", "anthropic/claude-opus", "anthropic/claude-sonnet",
          "anthropic/claude-haiku"],
         ("Claude Pro", "Pro"), "anthropic/subscription/pro", CLAUDE_MODELS_TABLE),
        # The sibling tier's multiplier, and a plan named in its own alias.
        ("offering.subscription.allowance.multiplier", 20,
         ("ChatGPT Pro 5x", "Pro $100", "Pro"), "openai/subscription/pro-5x", PRO_TIERS),
        ("offering.subscription.allowance.multiplier", 5,
         ("Claude Max 20x", "Max 20x", "Max plan"), "anthropic/subscription/max-20x", MAX_ARTICLE),
        # "no 5-hour usage limit" and "5 hours per week" are not a five-hour window.
        ("offering.subscription.allowance.window", "five hours", ("Premium seat", "Premium"),
         "openai/subscription/business-premium",
         "Premium includes 5x more usage than Standard seats, no 5-hour usage limit.\n"),
        ("offering.subscription.allowance.window", "five hours", ("Moderato",),
         "moonshot/subscription/moderato", KIMI_PAGE),
        # A yuan amount is not a dollar price.
        ("offering.subscription.price", 99, ("Moderato",), "moonshot/subscription/moderato",
         KIMI_PAGE),
        # A quote that is not on the page.
        ("offering.subscription.coverage_quote", "Opus | Yes | Yes | Yes | Yes",
         ("Claude Pro", "Pro"), "anthropic/subscription/pro", CLAUDE_MODELS_TABLE),
        # The IDE sentence names Cursor, but not the web, desktop or mobile apps.
        ("offering.subscription.surfaces", ["coding_tool:claude-code"],
         ("Claude Pro", "Pro"), "anthropic/subscription/pro",
         "Your Pro or Max plan also covers Claude Code in supported IDEs.\n"
         "With Pro and Max plans you get Claude on the web.\n"),
    ],
)
def test_plan_facts_reject_what_the_page_does_not_say(field, value, names, subject, page) -> None:
    claim = _plan_claim(field, value, names, subject)

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) != []


# Counterexamples from MODEL-201's independent review, on real page wording.
TEAM_ARTICLE = """What is the Team plan?
Standard seats: Team plan Standard seats include 1.25x the Pro plan's per-session usage allowance and have a weekly usage limit that applies across all models.
Premium seats: Team plan Premium seats include 6.25x the Pro plan's per-session usage allowance and have a weekly usage limit that applies across all models.
"""
BUSINESS_INTRO = """ChatGPT Business - Overview
Introducing Premium seats for ChatGPT Business. Premium seats cost $100 per user per month when billed annually, or $125 per user per month when billed monthly. Premium includes 5x more usage than Standard seats, no 5-hour usage limit.
"""
ENTERPRISE_ARTICLE = """What is the Enterprise plan?
Enterprise uses a single seat type, priced per user per month and billed annually.
Usage billing | Credits purchased upfront | Billed monthly in arrears
"""
XAI_CARD = """SuperGrok Plus
$100/month
Go further with significantly higher usage.
Everything in SuperGrok, plus:
Early access to new features
Compare features across plans
Free
SuperGrok Heavy
Grok Build
Grok Bot
"""


@pytest.mark.parametrize(
    ("field", "value", "names", "subject", "page"),
    [
        ("offering.subscription.allowance.multiplier", 20,
         ("Claude Max 5x", "Max 5x", "Max plan"), "anthropic/subscription/max-5x",
         MAX_ARTICLE + "We do not offer standard discounted pricing any of our paid plans, "
         "including Max 5x and 20x plans.\n"),
        ("offering.subscription.allowance.multiplier", 20,
         ("ChatGPT Pro 5x", "Pro $100", "Pro"), "openai/subscription/pro-5x",
         "We're temporarily pausing new sign-ups and upgrades to the ChatGPT Pro $200 plan (Pro 20X).\n"),
        ("offering.subscription.allowance.multiplier", 6.25,
         ("Claude Team (Standard seat)", "Standard seats", "Team plan", "Team"),
         "anthropic/subscription/team-standard", TEAM_ARTICLE),
        ("offering.subscription.allowance.multiplier", 1.25,
         ("Claude Team (Premium seat)", "Premium seats", "Team plan", "Team"),
         "anthropic/subscription/team-premium", TEAM_ARTICLE),
        ("offering.subscription.billing_period", "monthly",
         ("Claude Enterprise", "Enterprise plan"), "anthropic/subscription/enterprise",
         ENTERPRISE_ARTICLE),
        ("offering.subscription.billing_period", "annual", ("Moderato",),
         "moonshot/subscription/moderato", KIMI_PAGE),
        ("offering.subscription.billing_period", "annual", ("Standard seats",),
         "anthropic/subscription/team-standard", TEAM_CARD),
        ("offering.subscription.price", 100, ("ChatGPT Business (Standard seat)", "Standard seat"),
         "openai/subscription/business-standard", BUSINESS_INTRO),
        ("offering.subscription.price", 99.99, ("Google AI Pro", "AI Pro"),
         "google-gemini-api/subscription/ai-pro", GEMINI_TIERS),
        ("offering.subscription.price", 20, ("Google AI Pro", "AI Pro"),
         "google-gemini-api/subscription/ai-pro", "Google AI Pro\n$19.99/ month\n"),
        ("offering.subscription.programmatic_or_agent_use", "Grok Build",
         ("SuperGrok Plus",), "xai/subscription/supergrok-plus", XAI_CARD),
    ],
)
def test_review_counterexamples_do_not_verify(field, value, names, subject, page) -> None:
    claim = _plan_claim(field, value, names, subject)

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) != []


@pytest.mark.parametrize(
    ("field", "value", "names", "subject", "page"),
    [
        ("offering.subscription.allowance.multiplier", 1.25,
         ("Claude Team (Standard seat)", "Standard seats", "Team plan", "Team"),
         "anthropic/subscription/team-standard", TEAM_ARTICLE),
        ("offering.subscription.billing_period", "annual",
         ("Claude Enterprise", "Enterprise plan"), "anthropic/subscription/enterprise",
         ENTERPRISE_ARTICLE),
        ("offering.subscription.billing_period", "monthly", ("Moderato",),
         "moonshot/subscription/moderato", KIMI_PAGE),
        ("offering.subscription.surfaces",
         ["chat_app", "coding_tool:claude-code", "desktop_app", "mobile_app"],
         ("Claude Max 5x", "Max 5x", "Max plan", "Max"), "anthropic/subscription/max-5x",
         CLAUDE_CODE_ARTICLE),
    ],
)
def test_review_fixes_keep_the_true_value(field, value, names, subject, page) -> None:
    claim = _plan_claim(field, value, names, subject)

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) == []


def test_a_subscription_price_must_match_exactly() -> None:
    claim = _plan_claim("offering.subscription.price", 20, ("Google AI Pro",))
    assert verify.compare(claim, [verify.Reading("Google AI Pro", "$19.99/ month")]) != []


def test_unknown_model_names_are_dropped_only_for_models_covered() -> None:
    claim = verify.Claim(
        target=verify.TargetRef(kind="fact", id="m#base"), subject="lab/m",
        names=("M",), field="origin.base_models", value=["openai/gpt-6-sol"],
        collector=COLLECTOR,
        sources=(verify.SourceRef(source_id="s", snapshot_ref="sha256:" + "0" * 64,
                                  cited_regions=["page"]),),
    )
    assert verify.compare(claim, [verify.Reading("M", "GPT-6 Sol, Not A Catalogued Model")]) != []


# ── MODEL-205: the subscription-only vendors' plan pages ──────────────────

VENDOR_POOLS = """Models & Pricing
Cursor supports frontier models from OpenAI and more. Pro, Pro Plus, and Ultra include two usage pools so you can pick.
There are two separate usage pools, each resetting with your monthly billing cycle:
Cursor Models
The Cursor Models pool includes Grok 4.7, Grok 4.6, and Composer 2.5.
Name | | | |
Grok 4.7 (Fast) | $ 4 | - | $ 1 | $ 12
Other Models
When you select a specific third-party model, usage is drawn from the Other Models pool.
Name | | | |
Claude Opus 5.5 | $ 4 | $ 5 | $ 0.2 | $ 20
Gemini 3.1 Pro | $ 2 | - | $ 0.2 | $ 12
Plans
Pro, Pro Plus, and Ultra include unlimited tab completions and access to Cloud Agents. Start covers the Cursor Models pool.
Plan | Price | Cursor Models | Other Models
Start (India only) | ₹649/mo | Included | Not included
Pro | $20/mo | Included | Included
"""
POOL_MODELS = ["anthropic/claude-opus-5-5", "xai/grok-4-6", "xai/grok-4-7"]


@pytest.mark.parametrize(("field", "value", "names"), [
    ("offering.subscription.models_covered", POOL_MODELS, ("Cursor Pro", "Pro")),
    ("offering.subscription.usage_allowance",
     "There are two separate usage pools, each resetting with your monthly billing cycle",
     ("Cursor Pro", "Pro")),
    ("offering.subscription.programmatic_or_agent_use",
     "Pro, Pro Plus, and Ultra include unlimited tab completions and access to Cloud Agents.",
     ("Cursor Ultra", "Ultra")),
    ("offering.subscription.surfaces", ["coding_tool:cursor"], ("Cursor Pro", "Pro")),
])
def test_subscription_page_reads_a_vendors_pools_and_plan_list(field, value, names) -> None:
    claim = _plan_claim(field, value, names, subject="cursor/subscription/pro")

    readings = verify.SubscriptionPageExtractor().extract(claim, VENDOR_POOLS)

    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(("field", "value", "names"), [
    # Start's "Other Models" cell is "Not included".
    ("offering.subscription.models_covered", POOL_MODELS, ("Cursor Start", "Start")),
    # A pool model missing from the claim.
    ("offering.subscription.models_covered", POOL_MODELS[1:], ("Cursor Pro", "Pro")),
    # "Cursor Models" names a pool, not the editor; the Plans paragraph says nothing
    # about where Ultra works, and Start is in no plan list.
    ("offering.subscription.surfaces", ["coding_tool:cursor"], ("Cursor Start", "Start")),
])
def test_subscription_page_vendor_layouts_reject_a_sibling_or_a_wrong_set(
        field, value, names) -> None:
    claim = _plan_claim(field, value, names, subject="cursor/subscription/start")

    readings = verify.SubscriptionPageExtractor().extract(claim, VENDOR_POOLS)

    assert verify.compare(claim, readings) != []


COPILOT_PLANS = """GitHub Copilot plans
Copilot plans overview
The table below provides an overview of differences between plans. All plans include Copilot CLI and Copilot app.
Plan | Price per month | Base credits | Flex allotment | Total monthly AI credits
Copilot Pro | $10 USD | 1,000 | 500 | 1,500
Copilot Pro+ | $39 USD | 3,900 | 3,100 | 7,000
Models
Available models | Copilot Pro | Copilot Pro+
Claude Haiku 4.5 | Included | Included
Claude Opus 5.5 | Not included | Included
GPT-6 Sol | Not included | Included
"""


@pytest.mark.parametrize(("field", "value", "names"), [
    ("offering.subscription.models_covered", ["anthropic/claude-haiku-4-5-20251001"],
     ("GitHub Copilot Pro", "Copilot Pro")),
    ("offering.subscription.models_covered",
     ["anthropic/claude-haiku-4-5-20251001", "anthropic/claude-opus-5-5", "openai/gpt-6-sol"],
     ("GitHub Copilot Pro+", "Copilot Pro+")),
    ("offering.subscription.usage_allowance", "Total monthly AI credits: 1,500",
     ("GitHub Copilot Pro", "Copilot Pro")),
    ("offering.subscription.billing_period", "monthly", ("GitHub Copilot Pro", "Copilot Pro")),
    ("offering.subscription.programmatic_or_agent_use",
     "All plans include Copilot CLI and Copilot app.", ("GitHub Copilot Pro", "Copilot Pro")),
    ("offering.subscription.surfaces", ["coding_tool:copilot-cli"],
     ("GitHub Copilot Pro", "Copilot Pro")),
])
def test_subscription_page_reads_an_icon_column_and_a_plan_row(field, value, names) -> None:
    claim = _plan_claim(field, value, names, subject="github-copilot/subscription/pro")

    readings = verify.SubscriptionPageExtractor().extract(claim, COPILOT_PLANS)

    assert verify.compare(claim, readings) == []


@pytest.mark.parametrize(("field", "value"), [
    # Pro+'s models and credits never confirm Pro: "Copilot Pro+" is not "Copilot Pro".
    ("offering.subscription.models_covered",
     ["anthropic/claude-haiku-4-5-20251001", "anthropic/claude-opus-5-5", "openai/gpt-6-sol"]),
    ("offering.subscription.usage_allowance", "Total monthly AI credits: 7,000"),
])
def test_subscription_page_icon_column_rejects_a_siblings_values(field, value) -> None:
    claim = _plan_claim(field, value, ("GitHub Copilot Pro", "Copilot Pro"),
                        subject="github-copilot/subscription/pro")

    readings = verify.SubscriptionPageExtractor().extract(claim, COPILOT_PLANS)

    assert verify.compare(claim, readings) != []


PLAN_CARDS = """Choose your plan
Advanced answers and top AI models
$17
/month when billed annually
Expanded Computer access
4,000 bonus credits
Get Pro
Unlimited usage and top performance
$167
/month when billed annually
10,000 monthly credits
Get Max
What models do I get access to?
Pro includes GPT-5.6 Terra, Claude Sonnet 5, Grok 4.1, and Perplexity's in-house Sonar 2 model.
"""


def test_subscription_page_reads_a_card_ending_in_get_plan_and_a_plan_includes_sentence():
    pro = ("Perplexity Pro", "Pro")
    allowance = _plan_claim("offering.subscription.usage_allowance", "4,000 bonus credits", pro)
    sibling = _plan_claim("offering.subscription.usage_allowance", "10,000 monthly credits", pro)
    models = _plan_claim("offering.subscription.models_covered",
                         ["anthropic/claude-sonnet-5", "openai/gpt-5-6-terra"], pro)
    extractor = verify.SubscriptionPageExtractor()

    assert verify.compare(allowance, extractor.extract(allowance, PLAN_CARDS)) == []
    assert verify.compare(sibling, extractor.extract(sibling, PLAN_CARDS)) != []
    assert verify.compare(models, extractor.extract(models, PLAN_CARDS)) == []


def test_a_card_without_its_own_price_never_borrows_the_card_before_it() -> None:
    page = PLAN_CARDS.replace("What models do I get access to?",
                              "For your organisation\nContact us for pricing\nGet Team\n"
                              "What models do I get access to?")
    claim = _plan_claim("offering.subscription.usage_allowance", "10,000 monthly credits",
                        ("Perplexity Team", "Team"))

    readings = verify.SubscriptionPageExtractor().extract(claim, page)

    assert verify.compare(claim, readings) != []


def test_a_name_on_two_cards_is_the_card_so_named_and_a_literal_id_is_that_id() -> None:
    # "Claude Haiku 4.5" is the dated card's display name and the alias card's ID stem.
    assert verify._catalogue_model_matches("Claude Haiku 4.5") == {
        "anthropic/claude-haiku-4-5-20251001"}
    assert verify._catalogue_model_matches("claude-haiku-4-5") == {"anthropic/claude-haiku-4-5"}


@pytest.mark.parametrize(("claimed", "published", "agrees"), [
    (0.2, "$0.20 / MTok", True), (0.2, "$0.25 / MTok", False),
    (2.0, "$2 / MTok", True), (2.0, "$2.50 / MTok", False), (0.075, "$0.075", True),
])
def test_a_pay_per_use_list_price_is_exact(claimed: float, published: str, agrees: bool) -> None:
    """MODEL-235: the rounding tolerance let 0.2 agree with $0.25, so the weekly
    re-read would have missed that price change."""
    claim = _price_claim("cached_input", claimed, name="Claude Opus 5")
    reading = verify.Reading("Claude Opus 5", published, "usd_per_1m_tokens")
    assert (verify.compare(claim, [reading]) == []) is agrees


def test_model_price_page_reads_amount_after_tokens_category():
    text = 'Example Model\nPricing\nInput\nTokens\n$4.00/ 1M tokens\nOutput\nTokens\n$12.00/ 1M tokens\n'
    for field, amount in [('input', 4), ('output', 12)]:
        claim = _price_claim(field, amount, name='Example Model')
        readings = verify.ModelPageExtractor().extract(claim, text)
        assert verify.compare(claim, readings) == []


def test_model_price_page_without_numeric_amount_has_no_price_reading():
    claim = _price_claim('input', 4, name='Example Model')
    readings = verify.ModelPageExtractor().extract(claim, 'Example Model\nInput\nTokens\nOutput\nTokens\n')
    assert not any(reading.value is not None for reading in readings)


def test_transposed_benchmark_table_converts_percent_to_fraction_and_selects_exact_column(store):
    claim = verify.Claim(target=TargetRef(kind='evidence', id='fixture-score'),
                         subject='lab/model', names=('Example Model',), field='fixture',
                         label='8 needle average', value=.42, unit='fraction',
                         collector=COLLECTOR, sources=(SourceRef(source_id='fixture',
                             snapshot_ref='sha256:' + '0' * 64, cited_regions=['rows']),))
    text = '| Example Model | Example Model Small\n8 needle average | 42% | 24%\n4 needle average | 84% | 48%\n'
    extractor = verify.TransposedTableExtractor()
    assert verify.compare(claim, extractor.extract(claim, text)) == []
    from dataclasses import replace
    assert verify.compare(replace(claim, value=.24), extractor.extract(claim, text))


# --- licence terms (MODEL-345) -----------------------------------------------------------------


MIT_TEXT = """\
MIT License

Copyright (c) 2023 DeepSeek

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
MIT_QUOTE = (
    "Permission is hereby granted, free of charge, to any person obtaining a copy"
)
CAP_TEXT = """\
Fabricated weights licence.

Use of the weights is permitted.
If the licensee serves more than 100 million monthly active users, a separate agreement is required.
Redistribution of the weights is permitted.
"""
CAP_QUOTE = (
    "If the licensee serves more than 100 million monthly active users, "
    "a separate agreement is required."
)
_LICENCE = SourceRef(source_id="nimbus-licence", snapshot_ref="sha256:" + "a" * 64,
                     cited_regions=["page"])
_README = SourceRef(source_id="nimbus-readme", snapshot_ref="sha256:" + "b" * 64,
                    cited_regions=["page"])


class _KindRegions:
    """Per-region text, plus the source kind and URL a licence binding needs."""

    def __init__(self, texts: dict[tuple[str, str], str], kinds: dict[str, str | None],
                 urls: dict[str, str] | None = None) -> None:
        self.texts = texts
        self.kinds = kinds
        self.urls = urls or {}

    def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
        return self.texts.get((source_id, region_id))

    def source_kind(self, source_id: str) -> str | None:
        return self.kinds.get(source_id)

    def source_url(self, source_id: str) -> str | None:
        return self.urls.get(source_id)


def _licence_reader(complete, *, family: str = "anthropic") -> verify.LicenceExtractor:
    return verify.LicenceExtractor(
        complete, agent="claude-cli", model="claude-sonnet-5", model_family=family,
    )


def _licence_claim(field: str, value, sources, *, unit: str | None = None,
                   label: str | None = None) -> verify.Claim:
    return verify.Claim(
        target=TargetRef(kind="fact", id=f"lab/nimbus-3#{field}"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field=field,
        label=label,
        value=value,
        unit=unit,
        collector=COLLECTOR,
        sources=sources,
    )


def _reply(value, clauses) -> str:
    return json.dumps({"value": value, "clauses": clauses})


def _cached_reader(complete, tmp_path) -> verify.LicenceExtractor:
    return verify.LicenceExtractor(
        complete, agent="claude-cli", model="claude-sonnet-5", model_family="anthropic",
        cache=verify.LLMCache(tmp_path),
    )


def _change_reading_rule(monkeypatch, marker: str) -> None:
    original = verify.licence_reading_rule

    def rule(facet_id: str, _original=original) -> str:
        return _original(facet_id) + "\n" + marker

    monkeypatch.setattr(verify, "licence_reading_rule", rule)


_MIT_URL = "https://opensource.org/license/mit"
_APACHE_URL = "https://www.apache.org/licenses/LICENSE-2.0"


def test_mit_text_permits_use_and_tuning_silent_on_output_training() -> None:
    readme = "license: mit\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": _MIT_URL},
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        facet = re.search(r"Facet: (\S+)", prompt).group(1)
        value = {
            "licence.user_cap": "unbounded",
            "licence.output_training": "not_disclosed",
        }.get(facet, "permitted")
        return _reply(value, [MIT_QUOTE])

    reader = _licence_reader(complete)
    expected = {
        "licence.commercial_use": "permitted",
        "licence.user_cap": "unbounded",
        "licence.output_training": None,
        "licence.fine_tuning": "permitted",
    }
    for field, value in expected.items():
        unit = "monthly_active_users" if field == "licence.user_cap" else None
        claim = _licence_claim(field, value, (_LICENCE, _README), unit=unit)
        result = verify.verify(claim, regions, [reader], today=TODAY)
        assert result.outcome == "verified", (field, result)
    cap_prompt = next(prompt for prompt in calls if "licence.user_cap" in prompt)
    assert "unbounded" in cap_prompt
    assert "no such cap" in cap_prompt
    assert "Nimbus 3" not in cap_prompt


def test_a_mau_cap_is_read_as_the_number_and_the_claim_is_not_in_the_prompt() -> None:
    readme = "license: other\nlicense_link: https://example.test/CAP\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): CAP_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/CAP"},
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply(100000000, [CAP_QUOTE])

    claim = _licence_claim("licence.user_cap", 100_000_000, (_LICENCE, _README),
                           unit="monthly_active_users")
    result = verify.verify(claim, regions, [_licence_reader(complete)], today=TODAY)
    assert result.outcome == "verified", result
    assert "100000000" not in calls[0]
    assert "unbounded" in calls[0]


def test_a_non_verbatim_licence_quote_is_not_evidence() -> None:
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): "license: mit\nNimbus 3\n"},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", ["this sentence is not in the licence"]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "extractor_error" in result.reason


def test_not_disclosed_on_a_readme_is_not_verified() -> None:
    regions = _KindRegions(
        {("nimbus-readme", "page"): "Model: Nimbus 3\nLicense: mit\n"},
        {"nimbus-readme": "weights_repository"},
    )
    claim = _licence_claim("licence.commercial_use", None, (_README,))
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "mismatch"
    assert [d.field for d in result.diffs] == ["source_kind"]
    assert result.diffs[0].found == "weights_repository"


def test_not_disclosed_on_a_kindless_licence_source_is_not_verified() -> None:
    regions = _KindRegions(
        {("nimbus-readme", "page"): "Model: Nimbus 3\nLicense: mit\n"},
        {"nimbus-readme": None},
    )
    claim = _licence_claim("licence.commercial_use", None, (_README,))
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "mismatch"
    assert result.diffs[0].found == "unknown"


def _absence_with_readme() -> tuple[_KindRegions, verify.Claim]:
    readme = "license: mit\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": _MIT_URL},
    )
    claim = _licence_claim("licence.output_training", None, (_LICENCE, _README))
    return regions, claim


def test_a_deterministic_licence_absence_with_a_readme_stays_queued(tmp_path) -> None:
    regions, claim = _absence_with_readme()
    # A canonical MIT text is read by CanonicalLicenceExtractor. This one is not.
    regions.texts[("nimbus-licence", "page")] = CAP_TEXT
    log = verify.VerificationLog(tmp_path / "verification")
    queue = verify.Queue(log.directory)
    queue.file(claim, at=NOW)
    report = verify.run(queue, log, regions, verify.deterministic_extractors(), today=TODAY)
    assert [result.outcome for result in report.results] == ["skipped"]
    assert report.results[0].verification is None
    assert report.results[0].diffs == ()
    assert "no_extractor" in report.results[0].reason
    assert "source_kind" not in report.results[0].reason
    assert not log_exists(log.path)  # neither the legacy file nor a segment
    pending, unknown = queue.pending()
    assert unknown == []
    assert [item.target.id for item in pending] == [claim.target.id]


def test_a_licence_reader_error_on_an_absence_with_a_readme_is_skipped() -> None:
    regions, claim = _absence_with_readme()

    def complete(prompt: str) -> str:
        raise verify.ExtractorError("ollama at http://127.0.0.1:11434 failed: down")

    reader = verify.LicenceExtractor(
        complete, agent="ollama", model="mistral-large", model_family="mistral",
    )
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "extractor_error" in result.reason
    assert "source_kind" not in result.reason


def test_silence_on_output_training_verifies_not_disclosed() -> None:
    readme = "license: mit\nlicense_link: https://example.test/LICENSE\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    reader = _licence_reader(lambda prompt: _reply("not_disclosed", [MIT_QUOTE]))
    claim = _licence_claim("licence.output_training", None, (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "verified", result


def test_a_licence_cited_without_a_binding_page_does_not_verify() -> None:
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE,))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "mismatch"
    assert result.diffs[0].field == "model"

    cited = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    named_only = "Nimbus 3 weights are in this repository.\n"
    unbound = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): named_only},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    result = verify.verify(cited, unbound, [reader], today=TODAY)
    assert result.outcome == "mismatch"
    assert result.diffs[0].field == "model"

    linked = "license_link: https://example.test/LICENSE\nNimbus 3\n"
    bound = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): linked},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    result = verify.verify(cited, bound, [reader], today=TODAY)
    assert result.outcome == "verified", result


def test_a_raw_page_url_does_not_bind_a_licence() -> None:
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT,
         ("nimbus-readme", "page"): "Nimbus 3\nhttps://example.test/LICENSE\n"},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "mismatch", result
    assert [(diff.field, diff.found) for diff in result.diffs] == [("model", None)]


def test_deterministic_extractors_do_not_claim_a_licence_region() -> None:
    text = "Model: Nimbus 3\nCommercial use: permitted\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): text,
         ("nimbus-readme", "page"): (
             "license: mit\nlicense_link: https://example.test/LICENSE\nNimbus 3\n")},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": "https://example.test/LICENSE"},
    )
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README),
                           label="Commercial use")
    alone = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert alone.outcome == "skipped"
    assert alone.verification is None

    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply("prohibited", ["Commercial use: permitted"])

    result = verify.verify(
        claim, regions,
        [*verify.deterministic_extractors(), _licence_reader(complete)],
        today=TODAY,
    )
    assert calls
    assert result.outcome == "mismatch"
    assert result.diffs[0].field == "value"


DISPLAY_TEXT = """\
Modified MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

If the Software (or any derivative works thereof) is used for any of your
commercial products or services that have more than 100 million monthly active
users, you shall prominently display "Kimi K2.6" on the user interface of such
product or service.
"""
DISPLAY_QUOTE = (
    'more than 100 million monthly active users, you shall prominently display "Kimi K2.6"'
)
MAU_700_TEXT = """\
Fabricated weights licence.

Use of the weights is permitted.
If the licensee serves more than 700 million monthly active users, a separate licence is required.
Redistribution of the weights is permitted.
"""
MAU_700_QUOTE = (
    "If the licensee serves more than 700 million monthly active users, "
    "a separate licence is required."
)
TUNE_ONLY_TEXT = """\
Permission is hereby granted to run, deploy, fine-tune, or otherwise modify the Software
and create derivative works from it.
The above copyright notice and this permission notice shall be included in all copies
or substantial portions of the Software.
"""
TUNE_ONLY_QUOTE = (
    "to run, deploy, fine-tune, or otherwise modify the Software and create derivative works"
)


def _bound_mismatch(tmp_path, monkeypatch, *, text: str, quote: str, readme: str,
                    url: str, field: str, claimed, replied, phrases: tuple[str, ...],
                    absent: str | None = None, unit: str | None = None) -> None:
    """The rule is in the prompt, a reply that contradicts the claim mismatches,
    and a changed rule asks the reader again."""
    regions = _KindRegions(
        {("nimbus-licence", "page"): text, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": url},
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply(replied, [quote])

    claim = _licence_claim(field, claimed, (_LICENCE, _README), unit=unit)
    reader = _cached_reader(complete, tmp_path)
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "value"
    for phrase in phrases:
        assert phrase in calls[0]
    if absent is not None:
        assert absent not in calls[0]
    verify.verify(claim, regions, [reader], today=TODAY)
    assert len(calls) == 1
    _change_reading_rule(monkeypatch, "RULE-CHANGED")
    verify.verify(claim, regions, [reader], today=TODAY)
    assert len(calls) == 2
    assert "RULE-CHANGED" in calls[-1]


def test_a_display_threshold_is_not_a_user_cap(tmp_path, monkeypatch) -> None:
    _bound_mismatch(
        tmp_path, monkeypatch,
        text=DISPLAY_TEXT, quote=DISPLAY_QUOTE,
        readme="license: other\nlicense_link: https://example.test/LICENSE\nNimbus 3\n",
        url="https://example.test/LICENSE",
        field="licence.user_cap", claimed="unbounded", replied=100_000_000,
        unit="monthly_active_users", absent="100000000",
        phrases=("is not a cap", "Never use not_disclosed for user_cap"),
    )


def test_fine_tuning_and_user_cap_rules_are_in_the_prompt(tmp_path, monkeypatch) -> None:
    readme = "license: mit\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": _MIT_URL},
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        facet = re.search(r"Facet: (\S+)", prompt).group(1)
        value = 1 if facet == "licence.user_cap" else "prohibited"
        return _reply(value, [MIT_QUOTE])

    reader = _cached_reader(complete, tmp_path)
    claims = (
        _licence_claim("licence.fine_tuning", "permitted", (_LICENCE, _README)),
        _licence_claim("licence.user_cap", "unbounded", (_LICENCE, _README),
                       unit="monthly_active_users"),
    )
    for claim in claims:
        result = verify.verify(claim, regions, [reader], today=TODAY)
        assert result.outcome == "mismatch", (claim.field, result)
        assert result.diffs[0].field == "value"
    tune = next(prompt for prompt in calls if "licence.fine_tuning" in prompt)
    cap = next(prompt for prompt in calls if "licence.user_cap" in prompt)
    assert "covers fine-tuning" in tune
    assert "only notice retention applies" in tune
    assert "value is unbounded" in cap
    held = len(calls)
    for claim in claims:
        verify.verify(claim, regions, [reader], today=TODAY)
    assert len(calls) == held
    _change_reading_rule(monkeypatch, "RULE-CHANGED")
    verify.verify(claims[0], regions, [reader], today=TODAY)
    assert len(calls) == held + 1
    assert "RULE-CHANGED" in calls[-1]


def test_a_separate_licence_above_700_million_mau_is_the_user_cap(tmp_path, monkeypatch) -> None:
    _bound_mismatch(
        tmp_path, monkeypatch,
        text=MAU_700_TEXT, quote=MAU_700_QUOTE,
        readme="license: other\nlicense_link: https://example.test/CAP\nNimbus 3\n",
        url="https://example.test/CAP",
        field="licence.user_cap", claimed=700_000_000, replied="not_disclosed",
        unit="monthly_active_users", absent="700000000",
        phrases=("separate agreement or licence",),
    )


def test_a_fine_tune_grant_does_not_address_output_training(tmp_path, monkeypatch) -> None:
    _bound_mismatch(
        tmp_path, monkeypatch,
        text=TUNE_ONLY_TEXT, quote=TUNE_ONLY_QUOTE,
        readme="license: other\nlicense_link: https://example.test/LICENSE\nNimbus 3\n",
        url="https://example.test/LICENSE",
        field="licence.output_training", claimed=None, replied="permitted",
        phrases=("says nothing about it", "not_disclosed when the text is silent"),
    )


def test_license_other_does_not_bind_the_apache_text() -> None:
    readme = "license: other\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": _APACHE_URL},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_a_sibling_readme_does_not_bind_the_licence() -> None:
    page = "license: apache-2.0\nGemma 4 31B IT\nGemma\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): page},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": _APACHE_URL},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = verify.Claim(
        target=TargetRef(kind="fact", id="google/gemma-4-e2b-it#licence.commercial_use"),
        subject="google/gemma-4-e2b-it",
        names=("gemma 4 E2B it", "Gemma", "gemma-4-e2b-it"),
        field="licence.commercial_use",
        value="permitted",
        collector=COLLECTOR,
        sources=(_LICENCE, _README),
    )
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_license_apache_2_0_binds_the_apache_org_text() -> None:
    readme = "license: apache-2.0\nNimbus 3\n"
    assert "apache.org" not in readme
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": _APACHE_URL + ".txt"},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "verified", result


def test_a_license_link_equal_to_the_source_url_binds() -> None:
    readme = "license_link: https://example.test/LICENSE\nNimbus 3\n"
    source = "https://www.example.test/LICENSE"
    assert source not in readme
    assert "www.example.test" not in readme
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": source},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader], today=TODAY)
    assert result.outcome == "verified", result


APACHE_TEXT = """\
Apache License
Version 2.0, January 2004
http://www.apache.org/licenses/

TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

Licensed under the Apache License, Version 2.0.
"""
APACHE_QUOTE = "Licensed under the Apache License, Version 2.0."


def _bound_readme(readme: str, licence_url: str, *, page_url: str,
                  names: tuple[str, ...] = ("Nimbus 3",),
                  subject: str = "lab/nimbus-3",
                  licence_text: str = MIT_TEXT,
                  quote: str = MIT_QUOTE):
    """The binding rule, and what ``verify`` decides when the readme URL is known."""
    rule = verify.licence_is_bound(
        names, [readme], licence_url, subject=subject, page_urls=(page_url,),
        licence_text=licence_text,
    )
    regions = _KindRegions(
        {("nimbus-licence", "page"): licence_text, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": licence_url, "nimbus-readme": page_url},
    )
    reader = _licence_reader(lambda prompt: _reply("permitted", [quote]))
    claim = verify.Claim(
        target=TargetRef(kind="fact", id=f"{subject}#licence.commercial_use"),
        subject=subject,
        names=names,
        field="licence.commercial_use",
        value="permitted",
        collector=COLLECTOR,
        sources=(_LICENCE, _README),
    )
    return rule, verify.verify(claim, regions, [reader], today=TODAY)


def test_phi4_raw_and_resolve_urls_name_the_same_file() -> None:
    readme = (
        "license: mit\n"
        "license_link: https://huggingface.co/microsoft/phi-4/resolve/main/LICENSE\n"
        "phi 4\n"
    )
    rule, result = _bound_readme(
        readme,
        "https://huggingface.co/microsoft/phi-4/raw/main/LICENSE",
        page_url="https://huggingface.co/microsoft/phi-4/raw/main/README.md",
        names=("phi 4", "phi", "phi-4"),
        subject="microsoft/phi-4",
    )
    assert rule == "license_link"
    assert result.outcome == "verified", result


def test_a_repo_local_licence_binds_when_the_page_has_a_license_field() -> None:
    rule, result = _bound_readme(
        "license: mit\nNimbus 3\n",
        "https://huggingface.co/lab/nimbus-3/raw/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/resolve/main/README.md",
    )
    assert rule == "repo-location"
    assert result.outcome == "verified", result


def test_license_other_binds_the_repos_own_licence_file() -> None:
    rule, result = _bound_readme(
        'license: other\nlicense_name: "kimi-k3"\nKimi K3\n',
        "https://huggingface.co/moonshotai/Kimi-K3/raw/main/LICENSE",
        page_url="https://huggingface.co/moonshotai/Kimi-K3/blob/main/README.md",
        names=("Kimi K3", "kimi-k3", "kimi-k3"),
        subject="moonshot/kimi-k3",
    )
    assert rule == "repo-location"
    assert result.outcome == "verified", result


def test_a_relative_license_link_resolves_against_the_readme_repo() -> None:
    rule, result = _bound_readme(
        "license: other\nlicense_link: LICENSE\nNimbus 3\n",
        "https://huggingface.co/Qwen/Qwen3.8-Flash-Next/raw/main/LICENSE",
        page_url="https://huggingface.co/Qwen/Qwen3.8-Flash-Next/resolve/main/README.md",
    )
    assert rule == "license_link"
    assert result.outcome == "verified", result


def test_a_conflicting_license_link_does_not_bind_the_local_mit_file() -> None:
    rule, result = _bound_readme(
        "license: other\n"
        "license_link: https://huggingface.co/meta-llama/Llama-3.1-8B/blob/main/LICENSE\n"
        "Nimbus 3\n",
        "https://huggingface.co/lab/nimbus-3/raw/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_a_matching_license_link_binds_across_raw_and_blob() -> None:
    rule, result = _bound_readme(
        "license: other\n"
        "license_link: https://huggingface.co/meta-llama/Llama-3.1-8B/blob/main/LICENSE\n"
        "Nimbus 3\n",
        "https://huggingface.co/meta-llama/Llama-3.1-8B/raw/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/resolve/main/README.md",
    )
    assert rule == "license_link"
    assert result.outcome == "verified", result


def test_license_mit_does_not_bind_a_local_file_whose_text_is_apache() -> None:
    rule, result = _bound_readme(
        "license: mit\nNimbus 3\n",
        "https://huggingface.co/lab/nimbus-3/raw/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
        licence_text=APACHE_TEXT,
        quote=APACHE_QUOTE,
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_license_mit_binds_a_local_mit_file() -> None:
    rule, result = _bound_readme(
        "license: mit\nNimbus 3\n",
        "https://huggingface.co/lab/nimbus-3/resolve/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/blob/main/README.md",
    )
    assert rule == "repo-location"
    assert result.outcome == "verified", result


def test_license_other_binds_a_root_licence_file() -> None:
    for name in ("LICENSE", "LICENCE", "COPYING.txt", "License.md"):
        rule, result = _bound_readme(
            "license: other\nNimbus 3\n",
            f"https://huggingface.co/lab/nimbus-3/raw/main/{name}",
            page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
        )
        assert rule == "repo-location", name
        assert result.outcome == "verified", (name, result)


def test_a_readme_or_config_registered_as_licence_text_does_not_bind_by_location() -> None:
    page = "license: other\nNimbus 3\n"
    page_url = "https://huggingface.co/lab/nimbus-3/raw/main/README.md"
    for name in ("README.md", "config.json"):
        rule, result = _bound_readme(
            page,
            f"https://huggingface.co/lab/nimbus-3/raw/main/{name}",
            page_url=page_url,
        )
        assert rule is None, name
        assert result.outcome == "mismatch", (name, result)
        assert result.diffs[0].field == "model"


def test_a_licence_in_a_subdirectory_does_not_bind_by_location() -> None:
    rule, result = _bound_readme(
        "license: other\nNimbus 3\n",
        "https://huggingface.co/lab/nimbus-3/raw/main/adapter/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


_GEMMA_TERMS = (
    '"Model Derivatives" means any model trained on synthetic data Outputs of '
    "Gemma, including by distillation. Model Derivatives are subject to these Terms."
)
_GEMMA_QUOTE = "Model Derivatives are subject to these Terms."
# Retained Gemma Terms of Use, last modified March 24, 2025, quoted from the
# KaLM LICENSE.txt copy. The duty is the use-restrictions sentence and the next
# sentence, which gives recipients a copy of this Agreement.
_GEMMA_RETAINED = (
    '(e) "Model Derivatives" means all (i) modifications to Gemma, (ii) works based on '
    "Gemma, or (iii) any other machine learning model which is created by transfer of "
    "patterns of the weights, parameters, operations, or Output of Gemma, to that model "
    "in order to cause that model to perform similarly to Gemma, including distillation "
    "methods that use intermediate data representations or methods based on the generation "
    "of synthetic data Outputs by Gemma for training that model. For clarity, Outputs are "
    "not deemed Model Derivatives.\n"
    "You must include the use restrictions referenced in Section 3.2 as an enforceable "
    "provision in any agreement (e.g., license agreement, terms of use, etc.) governing "
    "the use and/or distribution of Gemma or Model Derivatives and you must provide notice "
    "to subsequent users you Distribute to that Gemma or Model Derivatives are subject to "
    "the use restrictions in Section 3.2.\n"
    "You must provide all third party recipients of Gemma or Model Derivatives a copy of "
    "this Agreement."
)
_GEMMA_PAGE = (
    "---\n"
    "base_model: google/gemma-3-12b-pt\n"
    "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
    "---\n"
    "https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
)
_GEMMA_URL = "https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE"
_KALM = "tencent/kalm-embedding-gemma3-12b-2511"
_GEMMA_BASE = "google/gemma-3-12b-pt"
_GRANT_ONLY = (
    "You may use, copy, modify, and prepare derivative works of the Software."
)


def _gemma_bound(base_model: str | None, text: str = _GEMMA_TERMS,
                 subject: str = _KALM) -> str | None:
    return verify.licence_is_bound(
        ("KaLM Embedding Gemma3 12B 2511",),
        [_GEMMA_PAGE],
        _GEMMA_URL,
        subject=subject,
        licence_text=text,
        base_model=base_model,
    )


def test_a_base_licence_binds_the_fine_tune_that_names_it() -> None:
    """The base licence binds the fine-tune, and nobody else."""
    assert _gemma_bound(_GEMMA_BASE) == "base-model"
    assert _gemma_bound(None) is None
    assert _gemma_bound("meta/llama-3", subject="lab/unrelated") is None
    assert _gemma_bound(None, subject="lab/unrelated") is None
    assert _gemma_bound(_GEMMA_BASE, text=MIT_TEXT) is None
    assert _gemma_bound(_GEMMA_BASE, text=_GRANT_ONLY) is None
    assert verify.licence_requires_derivative_terms(_GEMMA_TERMS) is True
    assert verify.licence_requires_derivative_terms(MIT_TEXT) is False
    assert verify.licence_requires_derivative_terms(_GRANT_ONLY) is False
    assert verify.licence_requires_derivative_terms(
        "Derivative works must be distributed under this licence."
    ) is True
    apache = (Path(__file__).parent / "fixtures" / "licences" / "apache-2.0.txt").read_text()
    assert verify.licence_requires_derivative_terms(apache) is False

    # A page that names the subject still binds by the old rule.
    assert verify.licence_is_bound(
        ("Nimbus 3",),
        ["license: mit\nNimbus 3\n"],
        "https://huggingface.co/lab/nimbus-3/raw/main/LICENSE",
        subject="lab/nimbus-3",
        page_urls=("https://huggingface.co/lab/nimbus-3/raw/main/README.md",),
        licence_text=MIT_TEXT,
        base_model=_GEMMA_BASE,
    ) == "repo-location"


def test_verify_uses_base_model_and_ignores_an_unrelated_model() -> None:
    regions = _KindRegions(
        {("nimbus-licence", "page"): _GEMMA_TERMS, ("nimbus-readme", "page"): _GEMMA_PAGE},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": _GEMMA_URL},
    )
    reader = _licence_reader(lambda prompt: _reply("restricted", [_GEMMA_QUOTE]))

    def claim(base_model: str | None, subject: str = _KALM) -> verify.Claim:
        return verify.Claim(
            target=TargetRef(kind="fact", id=f"{subject}#licence.output_training"),
            subject=subject,
            names=("KaLM Embedding Gemma3 12B 2511",),
            field="licence.output_training",
            value="restricted",
            collector=COLLECTOR,
            sources=(_LICENCE, _README),
            base_model=base_model,
        )

    bound = verify.verify(claim(_GEMMA_BASE), regions, [reader], today=TODAY)
    assert bound.outcome == "verified", bound
    missing = verify.verify(claim(None), regions, [reader], today=TODAY)
    assert missing.outcome == "mismatch", missing
    assert missing.diffs[0].field == "model"
    other = verify.verify(claim("meta/llama-3", subject="lab/unrelated"), regions, [reader], today=TODAY)
    assert other.outcome == "mismatch", other
    assert other.diffs[0].field == "model"


def _bound_gemma_page(page: str, text: str = _GEMMA_TERMS) -> str | None:
    return verify.licence_is_bound(
        ("KaLM Embedding Gemma3 12B 2511",),
        [page],
        _GEMMA_URL,
        subject=_KALM,
        licence_text=text,
        base_model=_GEMMA_BASE,
    )


def test_base_model_binding_requires_front_matter() -> None:
    """The page's YAML front matter has to list the base. Prose does not."""
    prose = (
        "---\n"
        "license: other\n"
        "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
        "---\n"
        "unlike Gemma 3 12B (see https://ai.google.dev/gemma/terms). "
        "The weights follow google/gemma-3-12b-pt.\n"
        + _GEMMA_URL
        + "\n"
    )
    assert _bound_gemma_page(prose) is None
    unfenced = (
        "base_model: google/gemma-3-12b-pt\n"
        "license_link: " + _GEMMA_URL + "\n"
    )
    assert _bound_gemma_page(unfenced) == "base-model"
    assert _bound_gemma_page(_GEMMA_PAGE) == "base-model"
    listed = (
        "---\n"
        "base_model:\n"
        "  - Google/Gemma-3-12B-PT\n"
        "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
        "---\n"
        + _GEMMA_URL
        + "\n"
    )
    assert _bound_gemma_page(listed) == "base-model"


def test_a_normalised_readme_still_declares_its_base_model(tmp_path) -> None:
    """The verifier reads a StoredRegions copy. text-default has dropped the fences."""
    readme = (
        "---\n"
        "license: other\n"
        "base_model: google/gemma-3-12b-pt\n"
        "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
        "---\n"
        "# KaLM\n"
        + _GEMMA_URL
        + "\n"
    )
    listed = (
        "---\n"
        "license: other\n"
        "base_model:\n"
        "  - google/gemma-3-12b-pt\n"
        "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
        "---\n"
        "# KaLM\n"
        + _GEMMA_URL
        + "\n"
    )
    prose = (
        "---\n"
        "license: other\n"
        "license_link: https://huggingface.co/google/gemma-3-12b-pt/raw/main/LICENSE\n"
        "---\n"
        "unlike Gemma 3 12B (see https://ai.google.dev/gemma/terms). "
        "The weights follow google/gemma-3-12b-pt.\n"
        + _GEMMA_URL
        + "\n"
    )

    def region(body: str) -> str:
        raw = b"\xef\xbb\xbf" + body.replace("\n", "\r\n").encode()
        store = CopyStore(tmp_path)
        source = Source(
            id="kalm-readme",
            url="https://huggingface.co/tencent/KaLM-Embedding-Gemma3-12B-2511/raw/main/README.md",
            normaliser="text-default",
            kind="weights_repository",
            cited_regions=[
                CitedRegion(id="model-spec", locator={"kind": "page", "value": ""}),
            ],
        )
        ref = store.put(raw, source_url="https://fixture.example/")
        text = verify.StoredRegions(store, {source.id: source}).text(
            source.id, ref, "model-spec",
        )
        assert text is not None
        assert text == normalise_document(raw, NORMALISERS["text-default"]).text
        assert not text.startswith("---")
        return text

    bound = region(readme)
    assert bound.startswith("license: other\nbase_model: google/gemma-3-12b-pt\n")
    assert _bound_gemma_page(bound) == "base-model"
    listed_text = region(listed)
    assert "base_model:\n- google/gemma-3-12b-pt\n" in listed_text
    assert _bound_gemma_page(listed_text) == "base-model"
    prose_text = region(prose)
    assert "base_model:" not in prose_text
    assert _bound_gemma_page(prose_text) is None


def test_derivative_terms_match_one_sentence_and_the_gemma_pair() -> None:
    assert verify.licence_requires_derivative_terms(
        "Model Derivatives are not subject to the terms of this License."
    ) is False
    assert verify.licence_requires_derivative_terms(
        '"Model Derivatives" means all modifications to the model and any model '
        "trained on its outputs. Subject to the terms and conditions of this License, "
        "Licensor grants you a non-exclusive license to use the model."
    ) is False
    assert verify.licence_requires_derivative_terms(
        "Derivatives need not be distributed under this licence; "
        "they shall remain subject to your own license."
    ) is False
    assert verify.licence_requires_derivative_terms(
        "Derivatives are subject to none of these terms."
    ) is False
    assert verify.licence_requires_derivative_terms(
        "Non-derivatives are subject to this licence."
    ) is False
    assert verify.licence_requires_derivative_terms(_GEMMA_RETAINED) is True
    assert verify.licence_requires_derivative_terms(
        "You must provide all third party recipients of the model a copy of this Agreement."
    ) is False
    assert verify.licence_requires_derivative_terms(
        "Model Derivatives are subject to the use restrictions in Section 3.2."
    ) is False
    assert verify.licence_requires_derivative_terms(MIT_TEXT) is False
    apache = (Path(__file__).parent / "fixtures" / "licences" / "apache-2.0.txt").read_text()
    assert verify.licence_requires_derivative_terms(apache) is False


def test_a_claim_without_base_model_omits_the_key() -> None:
    filed = verify.Claim(
        target=TargetRef(kind="fact", id="lab/nimbus-3#licence.output_training"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field="licence.output_training",
        value="restricted",
        collector=COLLECTOR,
        sources=(_LICENCE,),
        base_model=_GEMMA_BASE,
    )
    data = filed.to_dict()
    del data["base_model"]
    claim = verify.Claim.from_dict(data)
    assert claim.base_model is None
    assert "base_model" not in claim.to_dict()


def test_a_licence_in_another_repo_does_not_bind_without_a_link() -> None:
    rule, result = _bound_readme(
        "license: mit\nNimbus 3\n",
        "https://huggingface.co/meta/base-model/raw/main/LICENSE",
        page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_license_other_and_the_apache_text_still_do_not_bind() -> None:
    rule, result = _bound_readme(
        "license: other\nNimbus 3\n",
        _APACHE_URL,
        page_url="https://huggingface.co/lab/nimbus-3/raw/main/README.md",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_a_sibling_repo_readme_still_does_not_bind() -> None:
    rule, result = _bound_readme(
        "license: apache-2.0\nGemma 4 31B IT\nGemma\n",
        _APACHE_URL,
        page_url="https://huggingface.co/google/gemma-4-31b-it/raw/main/README.md",
        names=("gemma 4 E2B it", "Gemma", "gemma-4-e2b-it"),
        subject="google/gemma-4-e2b-it",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_the_readme_repo_name_names_querit_4b() -> None:
    readme = "license: apache-2.0\nWeights are in this repository.\n"
    assert "querit" not in readme.casefold()
    rule, result = _bound_readme(
        readme,
        _APACHE_URL + ".txt",
        page_url="https://huggingface.co/Querit/Querit-4B/resolve/main/README.md",
        names=("Querit-4B", "querit", "querit-4b"),
        subject="querit/querit-4b",
    )
    assert rule == "SPDX"
    assert result.outcome == "verified", result


def test_querit_does_not_match_querit_4b() -> None:
    rule, result = _bound_readme(
        "license: apache-2.0\nQuerit-4B\n",
        _APACHE_URL,
        page_url="https://huggingface.co/Querit/Querit-4B/raw/main/README.md",
        names=("Querit", "querit"),
        subject="querit/querit",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"

    bare = "license: apache-2.0\nWeights are in this repository.\n"
    assert "querit" not in bare.casefold()
    rule, result = _bound_readme(
        bare,
        _APACHE_URL,
        page_url="https://huggingface.co/Querit/Querit-4B/resolve/main/README.md",
        names=("Querit", "querit"),
        subject="querit/querit",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_querit_4b_does_not_match_querit_4b_pro() -> None:
    rule, result = _bound_readme(
        "license: apache-2.0\nQuerit-4B-Pro\n",
        _APACHE_URL,
        page_url="https://huggingface.co/Querit/Querit-4B-Pro/raw/main/README.md",
        names=("Querit-4B", "querit-4b"),
        subject="querit/querit-4b",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"

    bare = "license: apache-2.0\nWeights are in this repository.\n"
    rule, result = _bound_readme(
        bare,
        _APACHE_URL,
        page_url="https://huggingface.co/Querit/Querit-4B-Pro/raw/main/README.md",
        names=("Querit-4B", "querit-4b"),
        subject="querit/querit-4b",
    )
    assert rule is None
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_querit_and_querit_4b_still_match_their_own_names() -> None:
    rule, result = _bound_readme(
        "license: apache-2.0\nQuerit\n",
        _APACHE_URL,
        page_url="https://example.test/not-a-hub/README.md",
        names=("Querit", "querit"),
        subject="querit/querit",
    )
    assert rule == "SPDX"
    assert result.outcome == "verified", result

    rule, result = _bound_readme(
        "license: apache-2.0\nQuerit-4B\n",
        _APACHE_URL,
        page_url="https://example.test/not-a-hub/README.md",
        names=("Querit-4B", "querit-4b"),
        subject="querit/querit-4b",
    )
    assert rule == "SPDX"
    assert result.outcome == "verified", result


class _ReadmeStub:
    """A generic reader that would verify a licence from a README if asked."""

    actor = VerificationActor(agent="stub", model_family="mistral", method="stub-readme")

    def __init__(self) -> None:
        self.seen: list[str] = []

    def accepts(self, text: str) -> bool:
        return "README-STUB" in text

    def extract(self, claim: verify.Claim, text: str) -> list[verify.Reading]:
        self.seen.append(text)
        return [verify.Reading(subject="Nimbus 3", value="permitted")]


def test_a_readme_cannot_verify_a_licence_the_licence_text_contradicts() -> None:
    readme = "README-STUB\nlicense: mit\nNimbus 3\n" + _MIT_URL + "\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": _MIT_URL},
    )
    stub = _ReadmeStub()
    reader = _licence_reader(lambda prompt: _reply("prohibited", [MIT_QUOTE]))
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, [reader, stub], today=TODAY)
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "value"
    assert result.diffs[0].found == "prohibited"
    assert stub.seen == []


def test_user_cap_cited_to_lab_documentation_does_not_verify() -> None:
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply("unbounded", [MIT_QUOTE])

    readme = "Nimbus 3\nhttps://example.test/TERMS\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "lab_documentation", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": "https://example.test/TERMS"},
    )
    claim = _licence_claim("licence.user_cap", "unbounded", (_LICENCE, _README),
                           unit="monthly_active_users")
    result = verify.verify(claim, regions, [_licence_reader(complete)], today=TODAY)
    assert result.outcome == "skipped", result
    assert calls == []


def test_licence_cache_key_includes_the_rule_the_definition_and_the_allowed_values(
        tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    readme = "license: mit\nNimbus 3\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": _MIT_URL},
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply("permitted", [MIT_QUOTE])

    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    reader = _cached_reader(complete, tmp_path)
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"
    assert len(calls) == 1

    _change_reading_rule(monkeypatch, "RULE-CHANGED")
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"
    assert len(calls) == 2
    assert "RULE-CHANGED" in calls[-1]

    registry = verify.default_registry()
    original_facet = registry.facet

    def facet(facet_id: str):
        found = original_facet(facet_id)
        if facet_id == claim.field:
            return replace(found, definition=found.definition + " DEFINITION-CHANGED")
        return found

    monkeypatch.setattr(registry, "facet", facet)
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"
    assert len(calls) == 3
    assert "DEFINITION-CHANGED" in calls[-1]

    original_allowed = verify._licence_allowed
    monkeypatch.setattr(
        verify, "_licence_allowed",
        lambda facet, _original=original_allowed: [*_original(facet), "extra-allowed"],
    )
    assert verify.verify(claim, regions, [reader], today=TODAY).outcome == "verified"
    assert len(calls) == 4
    assert "extra-allowed" in calls[-1]


_CANONICAL_VALUES = {
    "licence.commercial_use": "permitted",
    "licence.user_cap": "unbounded",
    "licence.output_training": None,
    "licence.fine_tuning": "permitted",
}
_APACHE_FIXTURE = Path(__file__).parent / "fixtures" / "licences" / "apache-2.0.txt"


def _curly_quotes(text: str) -> str:
    out = []
    opening = True
    for char in text:
        if char == '"':
            out.append("\u201c" if opening else "\u201d")
            opening = not opening
        else:
            out.append(char)
    return "".join(out)


def _canonical_regions(text: str, url: str, readme: str) -> _KindRegions:
    return _KindRegions(
        {("nimbus-licence", "page"): text, ("nimbus-readme", "page"): readme},
        {"nimbus-licence": "licence_text", "nimbus-readme": "weights_repository"},
        {"nimbus-licence": url},
    )


def test_canonical_mit_and_apache_texts_give_the_four_readings() -> None:
    """Canonical MIT and Apache-2.0 texts verify without an LLM reader."""
    from decision.licence_rules import LICENCE_READING_RULES

    apache = _APACHE_FIXTURE.read_text(encoding="utf-8")
    qwen = apache.replace(
        "Copyright [yyyy] [name of copyright owner]",
        "Copyright 2024 Alibaba Cloud",
    )
    texts = {
        "mit": (MIT_TEXT, _MIT_URL, "license: mit\nNimbus 3\n"),
        "mit-curly": (_curly_quotes(MIT_TEXT), _MIT_URL, "license: mit\nNimbus 3\n"),
        "mit-asterisk": (
            MIT_TEXT.replace('"AS IS"', "*AS IS*"),
            _MIT_URL,
            "license: mit\nNimbus 3\n",
        ),
        "apache-2.0": (apache, _APACHE_URL + ".txt", "license: apache-2.0\nNimbus 3\n"),
        "apache-repo": (qwen, _APACHE_URL + ".txt", "license: apache-2.0\nNimbus 3\n"),
    }
    expected_clauses = {
        "mit": {
            "licence.commercial_use": "sell copies of the Software",
            "licence.fine_tuning": (
                "modify, merge, publish, distribute, sublicense, and/or sell "
                "copies of the Software"
            ),
        },
        "apache-2.0": {
            "licence.commercial_use": "make, have made, use, offer to sell, sell",
            "licence.fine_tuning": "prepare Derivative Works",
        },
    }
    for spdx, clauses in expected_clauses.items():
        rows = verify.CANONICAL_LICENCE_READINGS[spdx]
        assert set(rows) == set(_CANONICAL_VALUES)
        for field, clause in clauses.items():
            assert rows[field].value == _CANONICAL_VALUES[field]
            assert rows[field].clause == clause
            assert rows[field].rule == field
            assert field in LICENCE_READING_RULES
        assert rows["licence.user_cap"].value == "unbounded"
        assert rows["licence.user_cap"].rule == "licence.user_cap"
        assert rows["licence.output_training"].value is None
        assert rows["licence.output_training"].rule == "licence.output_training"
    for name, (text, url, readme) in texts.items():
        regions = _canonical_regions(text, url, readme)
        for field, value in _CANONICAL_VALUES.items():
            unit = "monthly_active_users" if field == "licence.user_cap" else None
            claim = _licence_claim(field, value, (_LICENCE, _README), unit=unit)
            result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
            assert result.outcome == "verified", (name, field, result)
            assert result.verification.verifier.method == "canonical-licence@1"


def test_a_modified_mit_is_not_accepted() -> None:
    """Kimi, an added agreement, and MIT plus Gemma terms produce no reading."""
    kalm = MIT_TEXT + (
        "\nGemma Terms of Use\n\n"
        "KaLM-Embedding IS NOT INTENDED FOR USE WITHIN THE EUROPEAN UNION.\n\n"
        "The Gemma acceptable use policy and the prohibited use policy apply "
        "to every use of the model and of its derivatives.\n"
        + ("Distribution of a Gemma derivative requires these same terms. " * 40)
    )
    long_addition = MIT_TEXT + ("\nThe licensee may also use the Software under extra terms. " * 40)
    rejected = {
        "kimi": DISPLAY_TEXT,
        "separate-agreement": MIT_TEXT + (
            "\nCommercial deployment requires a separate agreement with the licensor.\n"
        ),
        "kalm": kalm,
        "long-addition": long_addition,
    }
    extractor = verify.CanonicalLicenceExtractor()
    readme = "license: mit\nNimbus 3\n"
    for name, text in rejected.items():
        assert not extractor.accepts(text), name
        regions = _canonical_regions(text, _MIT_URL, readme)
        claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
        result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
        assert result.outcome == "skipped", (name, result)
        assert result.verification is None
        calls: list[str] = []

        def complete(prompt: str, _calls: list[str] = calls) -> str:
            _calls.append(prompt)
            return _reply("permitted", ["Permission is hereby granted, free of charge"])

        followed = verify.verify(
            claim, regions,
            [*verify.deterministic_extractors(), _licence_reader(complete)],
            today=TODAY,
        )
        assert calls, name
        assert followed.outcome == "verified", (name, followed)


# Measured from the retained copies, after ``_canonical_form`` and stripping.
# DeepSeek-V4-Pro and DeepSeek-V4.1-Flash are the same bytes as V3.1.
_RETAINED_RESIDUALS = (
    ("complete-apache-operative-terms", "apache-2.0", "", ""),
    (
        "apache.org/LICENSE-2.0.txt",
        "apache-2.0",
        "",
        "Copyright [yyyy] [name of copyright owner]",
    ),
    (
        "Qwen/Qwen3-Embedding-8B",
        "apache-2.0",
        "",
        "Copyright 2024 Alibaba Cloud",
    ),
    (
        "opensource.org/license/mit",
        "mit",
        "Popular / Strong Community The MIT License Version N/A "
        "SPDX short identifier: MIT Copyright <YEAR> <COPYRIGHT HOLDER>",
        "",
    ),
    (
        "microsoft/phi-4",
        "mit",
        "Microsoft. Copyright (c) Microsoft Corporation. MIT License",
        "",
    ),
    (
        "deepseek-ai/DeepSeek-V3.1",
        "mit",
        "MIT License Copyright (c) 2023 DeepSeek",
        "",
    ),
    (
        "zai-org/GLM-5.2",
        "mit",
        "MIT License Copyright (c) 2026 Zhipu AI",
        "",
    ),
)
_COMMONS_CLAUSE = (
    '"Commons Clause" License Condition v1.0\n\n'
    "The Software is provided to you by the Licensor under the License, as defined below, "
    "subject to the following condition.\n\n"
    "Without limiting other conditions in the License, the grant of rights under the License "
    "will not include, and the License does not grant to you, the right to Sell the Software.\n\n"
    "For purposes of the foregoing, \"Sell\" means practicing any or all of the rights granted "
    "to you under the License to provide to third parties, for a fee or other consideration, "
    "a product or service whose value derives, entirely or substantially, from the "
    "functionality of the Software.\n"
)


def _around(before: str, body: str, after: str) -> str:
    return " ".join(part for part in (before, body, after) if part)


def test_retained_canonical_residuals_are_accepted() -> None:
    """Each recorded residual plus the canonical body is that licence.

    Apache ``after`` is the copyright line. The retained file wraps that line
    in the canonical appendix, and that file is accepted too.
    """
    recorded = {
        spdx: frozenset((before, after) for _name, kind, before, after in _RETAINED_RESIDUALS
                        if kind == spdx)
        for spdx in ("mit", "apache-2.0")
    }
    assert verify.CANONICAL_LICENCE_RESIDUALS == recorded
    extractor = verify.CanonicalLicenceExtractor()
    head, tail = verify._APPENDIX_HEAD, verify._APPENDIX_TAIL
    for name, spdx, before, after in _RETAINED_RESIDUALS:
        body = verify.CANONICAL_LICENCE_BODIES[spdx]
        texts = [_around(before, body, after)]
        if spdx == "apache-2.0" and after:
            texts.append(_around(before, body, f"{head}{after}{tail}"))
        for text in texts:
            assert extractor.accepts(text), name
            assert verify._canonical_licence_id(text) == spdx
            url = _APACHE_URL + ".txt" if spdx == "apache-2.0" else _MIT_URL
            regions = _canonical_regions(text, url, f"license: {spdx}\nNimbus 3\n")
            claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
            result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
            assert result.outcome == "verified", (name, result)
            assert result.verification.verifier.method == "canonical-licence@1"


def _reader_is_asked(name: str, text: str, spdx: str) -> None:
    form = verify._canonical_form(text)
    body = verify.CANONICAL_LICENCE_BODIES[spdx]
    assert body in form, name
    assert len(form) - len(body) <= verify.CANONICAL_LICENCE_OUTSIDE_LIMIT, name
    assert not any(
        flag in form.casefold() for flag in verify.CANONICAL_LICENCE_RED_FLAGS
    ), name
    assert verify._canonical_licence_id(text) is None, name
    assert not verify.CanonicalLicenceExtractor().accepts(text), name
    url = _APACHE_URL + ".txt" if spdx == "apache-2.0" else _MIT_URL
    regions = _canonical_regions(text, url, f"license: {spdx}\nNimbus 3\n")
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "skipped", (name, result)
    assert result.verification is None
    quote = (
        "make, have made, use, offer to sell, sell" if spdx == "apache-2.0"
        else "sell copies of the Software"
    )
    calls: list[str] = []

    def complete(prompt: str, _calls: list[str] = calls) -> str:
        _calls.append(prompt)
        return _reply("permitted", [quote])

    followed = verify.verify(
        claim, regions,
        [*verify.deterministic_extractors(), _licence_reader(complete)],
        today=TODAY,
    )
    assert calls, name
    assert followed.outcome == "verified", (name, followed)


def test_holder_names_and_copyright_lines_outside_the_residuals_are_not_canonical() -> None:
    """The round-2 grammar accepted each of these. The residual list does not.

    Each string returned a canonical id on 47d725b5. The licence reader is asked.
    """
    mit = verify.CANONICAL_LICENCE_BODIES["mit"]
    apache = verify.CANONICAL_LICENCE_BODIES["apache-2.0"]
    prefix = "MIT License Copyright (c) 2023 DeepSeek"
    head, tail = verify._APPENDIX_HEAD, verify._APPENDIX_TAIL
    rejected = {
        "no-commercial-use": (f"{prefix} {mit} No Commercial Use.", "mit"),
        "research-use-only": (f"{prefix} {mit} Research Use Only.", "mit"),
        "mit-license-research-use-only": (
            f"{prefix} {mit} MIT License Research Use Only.",
            "mit",
        ),
        "research-and-evaluation": (
            f"{prefix} {mit} Copyright 2024 Acme\nFor research and evaluation use only",
            "mit",
        ),
        "noncommercial-use-only": (
            f"{prefix} {mit} Copyright (c) 2024 Acme, noncommercial use only",
            "mit",
        ),
        "apache-holder-use-only": (
            f"{apache} {head}Copyright [yyyy] [name of copyright owner] use only{tail}",
            "apache-2.0",
        ),
    }
    for name, (text, spdx) in rejected.items():
        _reader_is_asked(name, text, spdx)


def test_an_unrecorded_mit_copyright_line_is_not_canonical() -> None:
    """``Copyright (c) 2025 Someone Else`` is not one of the recorded residuals."""
    mit = verify.CANONICAL_LICENCE_BODIES["mit"]
    _reader_is_asked(
        "someone-else",
        f"Copyright (c) 2025 Someone Else {mit}",
        "mit",
    )


def test_a_short_restriction_without_a_red_flag_is_not_canonical() -> None:
    """A short restriction with none of the red-flag phrases is not canonical.

    Each addition is inside the length bound, so the allow-list is what
    rejects it. The licence reader is then asked.
    """
    apache = _APACHE_FIXTURE.read_text(encoding="utf-8")
    rejected = {
        "commons-clause": (
            MIT_TEXT + _COMMONS_CLAUSE,
            "the right to Sell the Software",
        ),
        "noncommercial": (
            MIT_TEXT + "\nThe Software may be used for non-commercial research purposes only.\n",
            "non-commercial research purposes only",
        ),
        "military": (
            apache + "\nThe Work may not be used for military applications.\n",
            "may not be used for military applications",
        ),
        "territory": (
            MIT_TEXT + "\nThis Software is not licensed for use in the European Union.\n",
            "not licensed for use in the European Union",
        ),
        "display-duty": (
            MIT_TEXT + (
                "\nIf your product has more than 100 million users, you must prominently "
                "display the model name.\n"
            ),
            "prominently display the model name",
        ),
    }
    extractor = verify.CanonicalLicenceExtractor()
    for name, (text, quote) in rejected.items():
        form = verify._canonical_form(text)
        spdx = "apache-2.0" if name == "military" else "mit"
        body = verify.CANONICAL_LICENCE_BODIES[spdx]
        assert body in form, name
        assert len(form) - len(body) <= verify.CANONICAL_LICENCE_OUTSIDE_LIMIT, name
        assert not any(
            flag in form.casefold() for flag in verify.CANONICAL_LICENCE_RED_FLAGS
        ), name
        assert not extractor.accepts(text), name
        url = _APACHE_URL + ".txt" if spdx == "apache-2.0" else _MIT_URL
        readme = f"license: {spdx}\nNimbus 3\n"
        regions = _canonical_regions(text, url, readme)
        claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE, _README))
        result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
        assert result.outcome == "skipped", (name, result)
        assert result.verification is None
        calls: list[str] = []

        def complete(prompt: str, _calls: list[str] = calls) -> str:
            _calls.append(prompt)
            return _reply("permitted", [quote])

        followed = verify.verify(
            claim, regions,
            [*verify.deterministic_extractors(), _licence_reader(complete)],
            today=TODAY,
        )
        assert calls, name
        assert followed.outcome == "verified", (name, followed)


def test_canonical_mit_without_a_binding_page_does_not_verify() -> None:
    regions = _KindRegions(
        {("nimbus-licence", "page"): MIT_TEXT},
        {"nimbus-licence": "licence_text"},
        {"nimbus-licence": _MIT_URL},
    )
    claim = _licence_claim("licence.commercial_use", "permitted", (_LICENCE,))
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "model"


def test_permitted_with_conditions_on_canonical_mit_is_a_mismatch() -> None:
    regions = _canonical_regions(MIT_TEXT, _MIT_URL, "license: mit\nNimbus 3\n")
    claim = _licence_claim(
        "licence.commercial_use", "permitted_with_conditions", (_LICENCE, _README),
    )
    calls: list[str] = []

    def complete(prompt: str) -> str:
        calls.append(prompt)
        return _reply("permitted_with_conditions", [MIT_QUOTE])

    result = verify.verify(
        claim, regions,
        [*verify.deterministic_extractors(), _licence_reader(complete)],
        today=TODAY,
    )
    assert calls == []
    assert result.outcome == "mismatch", result
    assert result.diffs[0].field == "value"
    assert result.diffs[0].found == "permitted"
    assert result.verification.verifier.method == "canonical-licence@1"


def test_canonical_licence_extractor_leaves_non_licence_claims() -> None:
    assert any(
        isinstance(item, verify.CanonicalLicenceExtractor)
        for item in verify.deterministic_extractors()
    )
    weights = "Nimbus 3\nlicense: apache-2.0\nYou can download the model weights.\n"
    assert not verify.CanonicalLicenceExtractor().accepts(weights)
    regions = _KindRegions(
        {("nimbus-licence", "page"): weights},
        {"nimbus-licence": "licence_text"},
    )
    claim = verify.Claim(
        target=TargetRef(kind="fact", id="lab/nimbus-3#model.weights_openness"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field="model.weights_openness",
        value="open_weights",
        collector=COLLECTOR,
        sources=(_LICENCE,),
    )
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "verified", result
    assert result.verification.verifier.method == "model-page-label-match@1"

    # MODEL-344: a jurisdiction counts only from a phrase that states incorporation.
    origin = ("Model: Nimbus 3\nNimbus Labs, Inc. is incorporated in the State of Delaware.\n"
              "license: apache-2.0\n")
    origin_regions = _KindRegions(
        {("nimbus-licence", "page"): origin},
        {"nimbus-licence": "licence_text"},
    )
    origin_claim = verify.Claim(
        target=TargetRef(kind="fact", id="lab/nimbus-3#origin.lab_jurisdiction"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field="origin.lab_jurisdiction",
        label="Lab jurisdiction",
        value=["US"],
        collector=COLLECTOR,
        sources=(_LICENCE,),
    )
    result = verify.verify(
        origin_claim, origin_regions, verify.deterministic_extractors(), today=TODAY,
    )
    assert result.outcome == "verified", result
    assert result.verification.verifier.method == "lab-jurisdiction@1"


def test_weights_openness_and_origin_on_licence_text_keep_deterministic_extractors() -> None:
    weights = "Nimbus 3\nlicense: apache-2.0\nYou can download the model weights.\n"
    regions = _KindRegions(
        {("nimbus-licence", "page"): weights},
        {"nimbus-licence": "licence_text"},
    )
    claim = verify.Claim(
        target=TargetRef(kind="fact", id="lab/nimbus-3#model.weights_openness"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field="model.weights_openness",
        value="open_weights",
        collector=COLLECTOR,
        sources=(_LICENCE,),
    )
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "verified", result

    # MODEL-344: a jurisdiction counts only from a phrase that states incorporation.
    origin = ("Model: Nimbus 3\nNimbus Labs, Inc. is incorporated in the State of Delaware.\n"
              "license: apache-2.0\n")
    origin_regions = _KindRegions(
        {("nimbus-licence", "page"): origin},
        {"nimbus-licence": "licence_text"},
    )
    origin_claim = verify.Claim(
        target=TargetRef(kind="fact", id="lab/nimbus-3#origin.lab_jurisdiction"),
        subject="lab/nimbus-3",
        names=("Nimbus 3",),
        field="origin.lab_jurisdiction",
        label="Lab jurisdiction",
        value=["US"],
        collector=COLLECTOR,
        sources=(_LICENCE,),
    )
    result = verify.verify(origin_claim, origin_regions, verify.deterministic_extractors(),
                           today=TODAY)
    assert result.outcome == "verified", result


def test_a_non_licence_absence_on_a_kindless_source_still_verifies() -> None:
    from decision.model import Fact

    body = "Model: Nimbus 3\nContext Window: 128K tokens\n"
    fact = Fact(
        id="lab/nimbus-3#model.max_output_tokens",
        subject={"kind": "model", "id": "lab/nimbus-3"},
        facet="model.max_output_tokens",
        state="not_disclosed",
        sources=[{"source_id": "nimbus-readme", "snapshot_ref": "sha256:" + "b" * 64,
                  "cited_regions": ["page"]}],
    )
    claim = verify.Claim.from_fact(fact, names=["Nimbus 3"], collector=COLLECTOR)
    regions = _KindRegions({("nimbus-readme", "page"): body}, {"nimbus-readme": None})
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "verified", result


def test_an_absence_from_a_disallowed_source_kind_does_not_verify() -> None:
    from decision.model import Fact

    body = "Model: Nimbus 3\nContext Window: 128K tokens\n"
    fact = Fact(
        id="lab/nimbus-3#model.max_output_tokens",
        subject={"kind": "model", "id": "lab/nimbus-3"},
        facet="model.max_output_tokens",
        state="not_disclosed",
        sources=[{"source_id": "nimbus-spec", "snapshot_ref": "sha256:" + "c" * 64,
                  "cited_regions": ["spec"]}],
    )
    claim = verify.Claim.from_fact(fact, names=["Nimbus 3"], collector=COLLECTOR)
    regions = _KindRegions({("nimbus-spec", "spec"): body}, {"nimbus-spec": "weights_repository"})
    result = verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)
    assert result.outcome == "mismatch"
    assert result.diffs[0].field == "source_kind"

    allowed = _KindRegions({("nimbus-spec", "spec"): body}, {"nimbus-spec": "lab_documentation"})
    assert verify.verify(claim, allowed, verify.deterministic_extractors(), today=TODAY).outcome \
        == "verified"


@pytest.mark.parametrize("header", ["Name", "Model", "Model name", "Modèle", "モデル名"])
def test_a_column_header_after_a_section_label_starts_a_new_table(header: str) -> None:
    """MODEL-369 review: a same-width header row is never read as continued data."""
    text = ("Model | Prompt caching\n"
            "Name | Input | Hits\n"
            "Claude Haiku 5.5 | $0.10 | $0.01\n"
            "$0.50 | $0.05\n"
            "Batch processing\n"
            f"{header} | Input | Output\n"
            "Claude Opus 5 | $2.50 | $12.50\n")
    claim = _price_claim("cached_input", 12.5, name="Claude Opus 5")
    assert verify.OfferingPriceExtractor().extract(claim, text) == []



def test_documented_maintenance_entry_point_has_verification_help(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    text = (root / "docs/decision-verification.md").read_text()
    examples = re.findall(r"`((?:python -m ops_cli\.legacy|modelspec) verify[^`]*)`", text)
    assert examples

    def forbidden(*args, **kwargs):
        raise AssertionError("Verification help must not run readers, commands or network calls")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(verify, "run", forbidden)
    metadata = tomllib.loads((root / "pyproject.toml").read_text())
    for example in examples:
        words = shlex.split(re.sub(r"\[.*?\]", "", example))
        if words[0] == "modelspec":
            module, attribute = metadata["project"]["scripts"]["modelspec"].split(":")
            args = words[1:]
        else:
            assert words[:2] == ["python", "-m"]
            module, attribute = words[2], "app"
            args = words[3:]
        args = [str(tmp_path / "data") if arg == "<modelspec-data-root>" else arg for arg in args]
        result = CliRunner().invoke(getattr(import_module(module), attribute), [*args, "--help"],
                                    env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160"})
        assert result.exit_code == 0, result.output
        options = {"--root", "--changed-only", "--llm-reader"}
        for option in options | set(re.findall(r"--[a-z-]+", example)):
            assert option in result.output
        assert "--root" in args
        assert args[args.index("--root") + 1] == str(tmp_path / "data")
    assert not (tmp_path / "data").exists()


# --- MODEL-530: a source's publisher lets a lab's own pages back lab and seller facts ---

class _PublisherRegions(_KindRegions):
    def __init__(self, texts, kinds, publishers) -> None:
        super().__init__(texts, kinds)
        self.publishers = publishers

    def source_publisher(self, source_id: str) -> str | None:
        return self.publishers.get(source_id)


def _absence_claim(subject: str, facet: str, source_id: str) -> verify.Claim:
    from decision.model import Fact

    kind = "offering" if facet.startswith("offering.") else "model"
    fact = Fact(
        id=f"{subject}#{facet}", subject={"kind": kind, "id": subject}, facet=facet,
        state="not_disclosed",
        sources=[{"source_id": source_id, "snapshot_ref": "sha256:" + "d" * 64,
                  "cited_regions": ["page"]}],
    )
    return verify.Claim.from_fact(fact, names=["Nimbus 3"], collector=COLLECTOR)


_SILENT = "Model: Nimbus 3\nContext Window: 128K tokens\n"


def _outcome(claim, kind, publisher) -> verify.Result:
    sid = claim.sources[0].source_id
    regions = _PublisherRegions({(sid, "page"): _SILENT}, {sid: kind}, {sid: publisher})
    return verify.verify(claim, regions, verify.deterministic_extractors(), today=TODAY)


@pytest.mark.parametrize("publisher, passes", [
    ("lab", True), ("reseller", False), (None, False),
])
def test_a_lab_kind_facet_takes_a_provider_page_only_from_the_lab(publisher, passes) -> None:
    claim = _absence_claim("lab/nimbus-3", "model.max_output_tokens", "nimbus-pricing")
    result = _outcome(claim, "provider_documentation", publisher)
    if passes:
        assert result.outcome == "verified", result
    else:
        assert result.outcome == "mismatch" and result.diffs[0].field == "source_kind"


@pytest.mark.parametrize("subject, publisher, passes", [
    ("lab-api/lab/nimbus-3/global/standard", "lab-api", True),
    ("reseller/lab/nimbus-3/global/standard", "reseller", False),
    ("lab-api/lab/nimbus-3/global/standard", "reseller", False),
    ("lab-api/lab/nimbus-3/global/standard", None, False),
])
def test_a_seller_facet_takes_a_lab_page_only_from_the_labs_own_provider(
        monkeypatch, subject, publisher, passes) -> None:
    monkeypatch.setattr(verify, "_provider_of_lab",
                        lambda provider, lab: (provider, lab) == ("lab-api", "lab"))
    claim = _absence_claim(subject, "offering.price.batch_input", "nimbus-model-page")
    result = _outcome(claim, "lab_documentation", publisher)
    assert (result.outcome == "verified") is passes, result
    if not passes:
        assert result.outcome == "mismatch" and result.diffs[0].field == "source_kind"


def test_a_publisher_never_widens_a_kind_that_matches_neither_rule() -> None:
    claim = _absence_claim("lab/nimbus-3", "model.max_output_tokens", "nimbus-spec")
    assert _outcome(claim, "weights_repository", "lab").outcome == "mismatch"
    assert _outcome(claim, "lab_documentation", None).outcome == "verified"


def test_the_publisher_is_optional_on_a_source_and_never_serialised_when_absent() -> None:
    from decision.model import Source

    base = {"id": "s", "url": "https://example.com/p", "kind": "lab_documentation"}
    assert Source.model_validate(base).publisher is None
    assert "publisher" not in Source.model_validate(base).model_dump(mode="json")
    assert Source.model_validate({**base, "publisher": "lab"}).publisher == "lab"


def test_base_lineage_checks_are_unchanged_without_a_publisher() -> None:
    from decision.model import Fact

    fact = Fact(
        id="lab/nimbus-3#origin.base_lineage", subject={"kind": "model", "id": "lab/nimbus-3"},
        facet="origin.base_lineage", state="known", value=[],
        sources=[{"source_id": "nimbus-spec", "snapshot_ref": "sha256:" + "e" * 64,
                  "cited_regions": ["page"]}],
    )
    claim = verify.Claim.from_fact(fact, names=["Nimbus 3"], collector=COLLECTOR)
    for kind in ("lab_documentation", "weights_repository", "licence_text"):
        assert verify._kind_admitted(claim, verify.default_registry().facet(claim.field), kind, None)
    for kind in ("provider_documentation", "provider_terms", None):
        assert not verify._kind_admitted(
            claim, verify.default_registry().facet(claim.field), kind, None)


def test_a_reseller_never_passes_the_seller_rule_even_with_the_labs_page() -> None:
    claim = _absence_claim("aws-bedrock/anthropic/nimbus-3/global/standard",
                           "offering.price.batch_input", "nimbus-model-page")
    facet = verify.default_registry().facet("offering.price.batch_input")
    for publisher in ("aws-bedrock", "anthropic", None):
        assert not verify._kind_admitted(claim, facet, "lab_documentation", publisher)


# --- MODEL-531: provider terms back an attestation absence only without a trust page ---

_ATT = "zai/zhipu/glm-5-2/global/standard"


def _no_trust_centre(monkeypatch, *providers: str) -> None:
    monkeypatch.setattr(verify, "_provider_has_no_trust_centre", lambda p: p in providers)


def test_an_attestation_absence_on_terms_passes_with_trust_centre_none(monkeypatch) -> None:
    _no_trust_centre(monkeypatch, "zai")
    claim = _absence_claim(_ATT, "offering.attestation.soc2", "zai-terms")
    assert _outcome(claim, "provider_terms", "zai").outcome == "verified"


def test_an_attestation_absence_on_terms_is_refused_without_trust_centre_none(monkeypatch) -> None:
    _no_trust_centre(monkeypatch)
    claim = _absence_claim(_ATT, "offering.attestation.soc2", "zai-terms")
    result = _outcome(claim, "provider_terms", "zai")
    assert result.outcome == "mismatch" and result.diffs[0].field == "source_kind"


def test_an_attestation_value_on_terms_is_refused_even_with_trust_centre_none(monkeypatch) -> None:
    _no_trust_centre(monkeypatch, "zai")
    claim = replace(_absence_claim(_ATT, "offering.attestation.soc2", "zai-terms"), value="type_2")
    facet = verify.default_registry().facet("offering.attestation.soc2")
    assert not verify._kind_admitted(claim, facet, "provider_terms", "zai")


def test_another_providers_terms_are_refused_for_an_attestation_absence(monkeypatch) -> None:
    _no_trust_centre(monkeypatch, "zai")
    claim = _absence_claim(_ATT, "offering.attestation.soc2", "other-terms")
    for publisher in ("other", None):
        result = _outcome(claim, "provider_terms", publisher)
        assert result.outcome == "mismatch" and result.diffs[0].field == "source_kind"


def test_trust_centre_none_does_not_widen_other_facets(monkeypatch) -> None:
    _no_trust_centre(monkeypatch, "zai")
    claim = _absence_claim(_ATT, "offering.price.batch_input", "zai-terms")
    facet = verify.default_registry().facet("offering.price.batch_input")
    assert not verify._kind_admitted(claim, facet, "provider_terms", "zai")


def test_a_requires_contract_attestation_on_terms_is_refused_with_trust_centre_none(monkeypatch) -> None:
    _no_trust_centre(monkeypatch, "zai")
    claim = replace(_absence_claim(_ATT, "offering.attestation.soc2", "zai-terms"),
                    state="requires_contract")
    result = _outcome(claim, "provider_terms", "zai")
    assert result.outcome == "mismatch" and result.diffs[0].field == "source_kind"


def _registry_with_zai(tmp_path, none: bool):
    from decision import registry as reg

    root = tmp_path / "registry"
    shutil.copytree(Path(__file__).resolve().parent.parent / "registry", root)
    path = root / "providers.yaml"
    data = yaml.safe_load(path.read_text())
    entry = next(p for p in data["providers"] if p["id"] == "zai")
    if none:
        entry.update(trust_centre="none", trust_centre_checked="2026-11-20",
                     trust_centre_searched=["https://z.ai/trust-center"])
    else:
        for key in ("trust_centre", "trust_centre_checked", "trust_centre_searched"):
            entry.pop(key, None)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return reg.load(root, repo_root=Path(__file__).resolve().parent.parent)


@pytest.mark.parametrize("none, passes", [(True, True), (False, False)])
def test_end_to_end_attestation_absence_on_terms_follows_the_registry(
        monkeypatch, tmp_path, none, passes) -> None:
    registry = _registry_with_zai(tmp_path, none)
    monkeypatch.setattr(verify, "default_registry", lambda: registry)
    claim = _absence_claim(_ATT, "offering.attestation.soc2", "zai-terms")
    result = _outcome(claim, "provider_terms", "zai")
    assert (result.outcome == "verified") is passes, result


def test_same_claim_ignores_state_so_old_queued_claims_match_fresh_ones() -> None:
    fresh = _absence_claim(_ATT, "offering.attestation.soc2", "zai-terms")
    old = replace(fresh, state=None)
    assert fresh.state == "not_disclosed" and fresh != old
    assert fresh.same_as(old) and old.same_as(fresh) and not fresh.same_as(None)
    assert not fresh.same_as(replace(old, value="type_2"))
