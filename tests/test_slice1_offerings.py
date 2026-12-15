"""MODEL-144's slice-1 offering data invariants."""

from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

from decision.model import load_offerings
from decision.sources import load_sources
from tests.snapshot_records import fact, offering

ROOT = Path(__file__).parents[1]
GUARANTEED = {
    "offering.price.input",
    "offering.price.output",
    "offering.price.cached_input",
    "offering.price.batch_input",
    "offering.price.batch_output",
    "offering.data.retention",
    "offering.data.trains_on_customer_data",
    "offering.data.zero_retention",
    "offering.attestation.soc2",
    "offering.attestation.baa",
}
GOVERNANCE_DOMAINS = {
    "alibaba-model-studio": ("alibabacloud.com",),
    "anthropic": ("claude.com",),
    "aws-bedrock": ("aws.amazon.com",),
    "deepseek": ("deepseek.com",),
    "google-gemini-api": ("google.dev", "google.com"),
    "google-vertex-ai": ("google.com",),
    # Meta publishes its developer platform terms on its own domain, meta.ai.
    "meta-model-api": ("meta.com", "meta.ai"),
    "mistral": ("mistral.ai",),
    "moonshot": ("kimi.ai",),
    "openai": ("openai.com",),
    "typesafe": ("typesafe.ai",),
    # xAI's legal pages on x.ai redirect to spacexsi.com, where it now publishes its terms.
    "xai": ("x.ai", "spacexsi.com"),
    "azure-ai-foundry": ("microsoft.com",),
    "zai": ("z.ai",),
}


def _offerings():
    return [
        offering
        for path in sorted((ROOT / "offerings").glob("*/*/*.yaml"))
        for offering in load_offerings(path)
    ]


def test_slice1_offerings_have_every_guaranteed_facet_once() -> None:
    premier = {
        row["model_id"]
        for row in yaml.safe_load((ROOT / "premier/slice-1.yaml").read_text())["models"]
    }
    offerings = _offerings()
    assert offerings
    for offering in offerings:
        if offering.model not in premier:
            continue
        facets = [fact.facet for fact in offering.facts]
        assert GUARANTEED <= set(facets)
        days = {date.today()}
        days.update(
            bound
            for fact in offering.facts
            for bound in (fact.effective_from, fact.effective_until)
            if bound is not None
        )
        for day in days:
            active = [
                fact.facet for fact in offering.facts
                if (fact.effective_from is None or fact.effective_from <= day)
                and (fact.effective_until is None or day <= fact.effective_until)
            ]
            assert all(active.count(facet) == 1 for facet in GUARANTEED), (offering.id, day)


def test_governance_facts_only_use_the_serving_providers_own_documents() -> None:
    sources = load_sources(ROOT / "registry/sources.yaml")
    for offering in _offerings():
        assert offering.provider in GOVERNANCE_DOMAINS, (
            f"{offering.provider}: add the provider's own document domains to GOVERNANCE_DOMAINS"
        )
        suffixes = GOVERNANCE_DOMAINS[offering.provider]
        for fact in offering.facts:
            if not fact.facet.startswith(("offering.data.", "offering.attestation.")):
                continue
            for ref in fact.sources:
                host = urlparse(str(sources[ref.source_id].url)).hostname or ""
                assert any(host == suffix or host.endswith("." + suffix)
                           for suffix in suffixes)


def _write_governance_documents(root, provider, host):
    path = root / "offerings" / provider / "test" / "model.yaml"
    path.parent.mkdir(parents=True)
    oid = f"{provider}/test/model/global/standard"
    path.write_text(yaml.safe_dump([
        offering("test/model", provider, facts=[
            fact("offering", oid, "offering.data.trains_on_customer_data", False)
        ])
    ]))
    registry = root / "registry"
    registry.mkdir()
    (registry / "sources.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "sources": [{
            "id": "src-lab-docs", "url": f"https://{host}/privacy",
            "normaliser": "text-default",
            "cited_regions": [{"id": "r1", "locator": {"kind": "page"}}],
        }],
    }))


@pytest.mark.parametrize("host", ["kimi.ai", "platform.kimi.ai"])
def test_moonshot_governance_accepts_kimi_documents(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "moonshot", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    test_governance_facts_only_use_the_serving_providers_own_documents()


@pytest.mark.parametrize("host", [
    "not-kimi.ai", "platform.kimi.ai.example.test", "deepseek.com",
])
def test_moonshot_governance_rejects_other_domains(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "moonshot", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    with pytest.raises(AssertionError):
        test_governance_facts_only_use_the_serving_providers_own_documents()


@pytest.mark.parametrize("host", ["x.ai", "docs.x.ai", "spacexsi.com"])
def test_xai_governance_accepts_its_own_documents(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "xai", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    test_governance_facts_only_use_the_serving_providers_own_documents()


@pytest.mark.parametrize("host", ["notspacexsi.com", "spacexsi.com.example.test", "spacex.com"])
def test_xai_governance_rejects_other_domains(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "xai", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    with pytest.raises(AssertionError):
        test_governance_facts_only_use_the_serving_providers_own_documents()


@pytest.mark.parametrize("host", [
    "mistral.ai", "docs.mistral.ai", "legal.mistral.ai", "help.mistral.ai",
])
def test_mistral_governance_accepts_primary_documents(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "mistral", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    test_governance_facts_only_use_the_serving_providers_own_documents()


@pytest.mark.parametrize("host", [
    "not-mistral.ai", "docs.mistral.ai.example.test", "deepseek.com",
])
def test_mistral_governance_rejects_other_domains(tmp_path, monkeypatch, host):
    _write_governance_documents(tmp_path, "mistral", host)
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    with pytest.raises(AssertionError) as error:
        test_governance_facts_only_use_the_serving_providers_own_documents()
    assert "GOVERNANCE_DOMAINS" not in str(error.value)


def test_unknown_governance_provider_has_a_clear_failure(tmp_path, monkeypatch):
    _write_governance_documents(tmp_path, "sambanova", "example.test")
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    with pytest.raises(AssertionError, match="sambanova.*GOVERNANCE_DOMAINS"):
        test_governance_facts_only_use_the_serving_providers_own_documents()


def test_contract_only_zero_retention_is_not_filed_as_unconditional() -> None:
    contract_only_providers = {"anthropic", "openai"}
    for offering in _offerings():
        if offering.provider not in contract_only_providers:
            continue
        for zero_retention in offering.facts:
            if zero_retention.facet == "offering.data.zero_retention":
                assert (zero_retention.state, zero_retention.value) in {
                    ("requires_contract", None),
                    ("known", False),
                }, (offering.id, zero_retention.state, zero_retention.value)


def test_nonpremier_verified_price_draft_passes_offering_checks(tmp_path, monkeypatch):
    from decision.model import value_hash
    from decision.verify import VerificationLog
    from tests.test_offering_drafter import MODEL, catalogue, draft

    root = catalogue(tmp_path)
    packet = draft(root, tmp_path)
    packet.write(root)
    (root / "premier").mkdir()
    (root / "premier/slice-1.yaml").write_text("models: []\n")
    monkeypatch.setattr(f"{__name__}.ROOT", root)

    rows = _offerings()
    assert len(rows) == 1
    assert rows[0].model == MODEL
    receipts = VerificationLog(root / "verification").latest()
    for price in rows[0].facts:
        receipt = receipts[("fact", price.id)]
        assert receipt.outcome == "verified" and receipt.independent
        assert receipt.target.value_hash == value_hash(price.value)
    test_slice1_offerings_have_every_guaranteed_facet_once()
    test_governance_facts_only_use_the_serving_providers_own_documents()

    (root / "premier/slice-1.yaml").write_text(
        yaml.safe_dump({"models": [{"model_id": MODEL}]}))
    with pytest.raises(AssertionError):
        test_slice1_offerings_have_every_guaranteed_facet_once()


def test_nonpremier_price_only_offering_has_no_zero_retention_claim(tmp_path, monkeypatch):
    oid = "openai/test/model/global/standard"
    path = tmp_path / "offerings/openai/test/model.yaml"
    path.parent.mkdir(parents=True)
    row = offering("test/model", "openai", facts=[
        fact("offering", oid, "offering.price.input", 2),
    ])
    path.write_text(yaml.safe_dump([row]))
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)

    test_contract_only_zero_retention_is_not_filed_as_unconditional()

    row["facts"].append(fact("offering", oid, "offering.data.zero_retention", True))
    path.write_text(yaml.safe_dump([row]))
    with pytest.raises(AssertionError):
        test_contract_only_zero_retention_is_not_filed_as_unconditional()


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
@pytest.mark.parametrize(
    ("state", "value", "allowed"),
    [
        ("requires_contract", None, True),
        ("known", False, True),
        ("known", True, False),
        ("not_disclosed", None, False),
    ],
)
def test_contract_only_zero_retention_state_and_value_bounds(
    tmp_path, monkeypatch, provider, state, value, allowed,
) -> None:
    oid = f"{provider}/test/model/global/standard"
    path = tmp_path / "offerings" / provider / "test" / "model.yaml"
    path.parent.mkdir(parents=True)
    row = offering("test/model", provider, facts=[
        fact("offering", oid, "offering.data.zero_retention", value, state=state),
    ])
    path.write_text(yaml.safe_dump([row]))
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)

    if allowed:
        test_contract_only_zero_retention_is_not_filed_as_unconditional()
    else:
        with pytest.raises(AssertionError):
            test_contract_only_zero_retention_is_not_filed_as_unconditional()


def test_client_rendered_cloud_sources_are_registered_as_rendered() -> None:
    sources = load_sources(ROOT / "registry/sources.yaml")
    for source_id in ("aws-pricing", "azure-pricing"):
        assert sources[source_id].fetch == "rendered"
