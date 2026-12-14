"""MODEL-701: ModelCard facts round-trip, boilerplate pruning, editorial nuance,
and safe Markdown body / nuance rendering on model pages.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline.export import Build  # noqa: E402
from pipeline.load import Catalogue, Model  # noqa: E402
from pipeline.render import model_page  # noqa: E402
from schema.availability import Availability, PlatformEntry, PolicySource, PrimaryProvider  # noqa: E402
from schema.card import (  # noqa: E402
    Architecture,
    Benchmarks,
    Cost,
    Deployment,
    Downselect,
    EditorialNuance,
    FactEntry,
    HardwareProfile,
    Identity,
    Licensing,
    Modalities,
    ModelCard,
    PrivacyPosture,
    RiskGovernance,
    TextDetail,
)
from schema.enums import DisclosureState, ModelType, UsePermission  # noqa: E402

BUILD = Build(commit="abc123456789", built_at="2026-09-15T00:00:00Z", as_of=date(2026, 9, 15))


# ── Explicit `facts:` round-trip & falsy-value preservation ──────────────────


def test_facts_round_trip_losslessly_including_false_zero_null_and_extra_keys():
    card = ModelCard(
        identity=Identity(
            model_id="acme/fact-check-1",
            display_name="Fact Check 1",
            provider="acme",
            model_type=ModelType.LLM_REASONING,
        ),
        facts=[
            FactEntry(
                facet="model.supports_audio",
                value=False,
                state="known",
                sources=[{"source_id": "s1", "snapshot_ref": "sha256:aaa", "cited_regions": ["spec"]}],
            ),
            FactEntry(
                facet="model.free_tier_rpm",
                value=0,
                state="known",
                sources=[{"source_id": "s2", "snapshot_ref": "sha256:bbb", "cited_regions": ["pricing"]}],
            ),
            FactEntry(
                facet="model.input_price_per_m",
                value=0.0,
                state="known",
                sources=[{"source_id": "s2", "snapshot_ref": "sha256:bbb", "cited_regions": ["pricing"]}],
            ),
            FactEntry(
                facet="model.training_cutoff",
                value=None,
                state="unknown",
                checked_sources=["s1"],
            ),
            FactEntry(
                facet="model.input_modalities",
                value=[],
                state="known",
                id="fact-empty-list",
                subject="acme/fact-check-1",
                derivation="manual",
                sources=[],
            ),
        ],
        prose_body="# Fact Check 1\n\nVerified facts test body.",
    )

    serialized = card.to_markdown()
    front = yaml.safe_load(serialized.split("---", 2)[1])
    assert "facts" in front
    by_facet = {f["facet"]: f for f in front["facts"]}

    # Explicit False, 0, 0.0, None, and [] MUST survive verbatim.
    assert by_facet["model.supports_audio"]["value"] is False
    assert by_facet["model.free_tier_rpm"]["value"] == 0
    assert type(by_facet["model.free_tier_rpm"]["value"]) is int
    assert by_facet["model.input_price_per_m"]["value"] == 0.0
    assert "value" in by_facet["model.training_cutoff"]
    assert by_facet["model.training_cutoff"]["value"] is None
    assert by_facet["model.training_cutoff"]["checked_sources"] == ["s1"]
    assert by_facet["model.input_modalities"]["value"] == []
    assert by_facet["model.input_modalities"]["derivation"] == "manual"

    reloaded = ModelCard.from_markdown(serialized)
    assert reloaded == card
    assert len(reloaded.facts) == 5
    assert reloaded.facts[0].value is False
    assert reloaded.facts[1].value == 0 and type(reloaded.facts[1].value) is int
    assert reloaded.facts[2].value == 0.0
    assert reloaded.facts[3].value is None
    assert reloaded.facts[4].value == []
    assert reloaded.body == card.prose_body


def test_boilerplate_pruning_never_drops_explicit_false_zero_or_published_empty_list():
    card = ModelCard(
        identity=Identity(
            model_id="acme/falsy-fields",
            display_name="Falsy Fields",
            provider="acme",
            model_type=ModelType.LLM_CHAT,
        ),
        architecture=Architecture(flash_attention=False, tie_word_embeddings=False, num_layers=0),
        cost=Cost(input=0.0, output=0.0),
        modalities=Modalities(
            text=TextDetail(streaming=False, json_mode=False, fill_in_middle=False, context_window=0),
        ),
        availability=Availability(
            primary_provider=PrimaryProvider(
                name="Acme",
                data_residency=[],
                data_residency_disclosure=DisclosureState.PUBLISHED,
                data_residency_source=PolicySource(
                    kind="terms_of_service",
                    url="https://acme.example/tos",
                    read_on="2026-09-01",
                ),
            ),
            aws_bedrock=PlatformEntry(
                available=True,
                model_id="acme.falsy-v1",
                url="https://aws.amazon.com/bedrock/",
            ),
        ),
        deployment=Deployment(
            hardware_profiles={
                "nvidia_5090_32gb": HardwareProfile(fits=False, vram_usage_gb=0.0),
                "dgx_spark_128gb": HardwareProfile(),
                "macbook_m4_pro_64gb": HardwareProfile(),
                "macbook_air_m4_24gb": HardwareProfile(),
            }
        ),
        risk_governance=RiskGovernance(
            privacy=PrivacyPosture(gdpr_compliant=False, hipaa_eligible=False),
        ),
    )

    pruned_yaml = card.to_yaml()
    full_yaml = card.to_yaml(include_defaults=True)

    # Dramatic shrinkage: untouched platforms & null boilerplate omitted.
    assert len(pruned_yaml) < len(full_yaml) * 0.45
    assert "azure_ai_foundry" not in pruned_yaml
    assert "available: false" not in pruned_yaml

    # Reload is 100% lossless, preserving every False, 0, 0.0, [], and platform URL.
    reloaded = ModelCard.from_markdown(pruned_yaml)
    assert reloaded == card
    assert reloaded.architecture.flash_attention is False
    assert reloaded.architecture.num_layers == 0
    assert reloaded.cost.input == 0.0 and reloaded.cost.output == 0.0
    assert reloaded.modalities.text.streaming is False
    assert reloaded.modalities.text.context_window == 0
    assert reloaded.availability.primary_provider.data_residency == []
    assert reloaded.availability.aws_bedrock.available is True
    assert reloaded.availability.aws_bedrock.url == "https://aws.amazon.com/bedrock/"
    assert reloaded.deployment.hardware_profiles["nvidia_5090_32gb"].fits is False
    assert reloaded.risk_governance.privacy.gdpr_compliant is False


# ── Real frozen cards in-memory round-trip (NEVER modifying disk) ────────────


@pytest.mark.parametrize(
    "card_rel",
    [
        "models/anthropic/claude-fable-5-1.md",
        "models/anthropic/claude-opus-5.md",
        "models/deepseek/deepseek-v3-1.md",
        "models/bytedance/seed1-5-embedding.md",
    ],
)
def test_real_frozen_cards_round_trip_losslessly_and_shrink_in_memory(card_rel):
    path = REPO_ROOT / card_rel
    raw = path.read_text(encoding="utf-8")
    card = ModelCard.from_markdown(raw)

    assert len(card.facts) > 0, f"{card_rel} should retain its facts"
    pruned = card.to_markdown()
    expanded = card.to_markdown(include_defaults=True)

    # Pruning removes >10 KB of default boilerplate (including default platform stubs) without dropping facts.
    assert len(expanded) - len(pruned) > 10_000
    assert not any(line.strip() == "available: false" for line in pruned.splitlines())

    reloaded = ModelCard.from_markdown(pruned)
    assert reloaded == card
    assert len(reloaded.facts) == len(card.facts)
    assert [f.to_yaml_dict() for f in reloaded.facts] == [f.to_yaml_dict() for f in card.facts]
    assert reloaded.prose_body == card.prose_body


def test_pruning_preserves_explicitly_authored_default_fields_while_dropping_unauthored_stubs():
    # 1. Python-constructed card with explicitly authored default-valued fields.
    card = ModelCard(
        identity=Identity(
            model_id="acme/explicit-defaults",
            display_name="Explicit Defaults",
            provider="acme",
            model_type=ModelType.LLM_CHAT,
        ),
        licensing=Licensing(open_weights=False),
        downselect=Downselect(compliance_tags=[]),
    )
    pruned_yaml = card.to_yaml()
    front = yaml.safe_load(pruned_yaml.split("---", 2)[1])

    # Explicitly authored `licensing.open_weights: false` & `downselect.compliance_tags: []` survive!
    assert front["licensing"] == {"open_weights": False}
    assert front["downselect"] == {"compliance_tags": []}
    # Unauthored default sections and platform stubs are still pruned.
    assert "availability" not in front
    assert "deployment" not in front
    assert "not_for_all_audiences" not in front["licensing"]
    assert ModelCard.from_markdown(pruned_yaml) == card

    # 2. Sparse YAML-parsed card with explicitly authored `licensing.open_weights: false`.
    sparse_md = (
        "---\n"
        "model_id: acme/sparse-closed\n"
        "display_name: Sparse Closed\n"
        "provider: acme\n"
        "licensing:\n"
        "  open_weights: false\n"
        "---\n\n"
        "Closed weights model.\n"
    )
    parsed = ModelCard.from_markdown(sparse_md)
    re_emitted = parsed.to_yaml()
    re_front = yaml.safe_load(re_emitted.split("---", 2)[1])
    assert re_front["licensing"] == {"open_weights": False}
    assert "availability" not in re_front
    assert ModelCard.from_markdown(re_emitted) == parsed

    # 3. Card where `licensing` was NOT authored omits `licensing` completely.
    bare = ModelCard(
        identity=Identity(
            model_id="acme/bare-card",
            display_name="Bare Card",
            provider="acme",
        ),
    )
    bare_front = yaml.safe_load(bare.to_yaml().split("---", 2)[1])
    assert "licensing" not in bare_front
    assert "downselect" not in bare_front


# ── Editorial nuance separation & safe model_page() rendering ────────────────


def test_editorial_nuance_round_trips_and_never_moves_coverage_or_facts():
    base = ModelCard(
        identity=Identity(
            model_id="acme/nuanced-1",
            display_name="Nuanced 1",
            provider="acme",
            model_type=ModelType.LLM_CHAT,
        ),
        facts=[FactEntry(facet="model.context_window", value=128000, state="known", sources=[])],
        benchmarks=Benchmarks(scores={"mmlu": 85.0}),
    )
    base_coverage = base.applicable_field_coverage

    with_nuance = base.model_copy(
        update={
            "editorial_nuance": EditorialNuance(
                summary="Strong long-context synthesis; watch verbosity on short prompts.",
                strengths=["Follows multi-part schemas reliably"],
                caveats=["Tends to over-explain unless capped"],
                notes=["Tested on internal coding tasks"],
                overrides={"context_window": "Effective recall degrades past 96k in practice"},
                author="editorial-team",
                updated_at="2026-09-15",
            )
        }
    )

    # Editorial nuance never affects applicable_field_coverage or verified facts.
    assert with_nuance.applicable_field_coverage == base_coverage
    assert with_nuance.facts == base.facts
    assert with_nuance.benchmarks == base.benchmarks

    reloaded = ModelCard.from_markdown(with_nuance.to_markdown())
    assert reloaded == with_nuance
    assert reloaded.editorial_nuance is not None
    assert reloaded.editorial_nuance.summary == with_nuance.editorial_nuance.summary
    assert reloaded.facts[0].value == 128000


def test_model_page_renders_body_and_editorial_nuance_safely_against_xss():
    front = {
        "display_name": "Safe Model",
        "provider": "acme",
        "model_type": "llm-chat",
        "status": "active",
        "editorial_nuance": {
            "summary": "Great at code <script>alert('summary')</script>.",
            "strengths": ["Fast <img src=x onerror=alert(1)>"],
            "caveats": ["Strict JSON needs explicit instruction"],
            "overrides": {"pricing": "<b>Batch discount</b> applies off-peak"},
            "author": "reviewer<1>",
            "updated_at": "2026-09-15",
        },
    }
    body = (
        "# Safe Model\n\n"
        "A concise overview with **bold** and `inline_code` and "
        "[docs](https://acme.example/docs) and [bad](javascript:alert(1)).\n\n"
        "## Key Features\n\n"
        "- Handles <script>alert('body')</script> safely\n"
        "- Ignores [data](data:text/html,<script>x</script>) links\n"
    )
    model = Model("acme/safe-model", Path("/r/models/acme/safe-model.md"), front, body)
    html = model_page(model, BUILD, {}, Catalogue(as_of=date(2026, 9, 15)))

    # Editorial nuance rendered cleanly & clearly separated.
    assert "<h2>Editorial notes</h2>" in html
    assert "Separate from machine-verified facts and ranking inputs." in html
    assert "&lt;script&gt;alert(&#x27;summary&#x27;)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;b&gt;Batch discount&lt;/b&gt;" in html

    # Model body rendered cleanly without repeating the top-level <h1> title.
    assert "<h2>Notes</h2>" in html
    assert html.count("<h1>") == 1
    assert "<h3>Key Features</h3>" in html
    assert "<strong>bold</strong>" in html
    assert "<code>inline_code</code>" in html
    assert '<a href="https://acme.example/docs" rel="nofollow noopener">docs</a>' in html

    # Zero raw HTML or unsafe URI schemes!
    assert "<script>" not in html
    assert "<img src=x" not in html
    assert 'href="javascript:' not in html
    assert 'href="data:' not in html


def test_model_page_omits_notes_and_editorial_sections_when_empty():
    front = {
        "display_name": "Bare Model",
        "provider": "acme",
        "model_type": "llm-chat",
        "status": "active",
    }
    model = Model("acme/bare-model", Path("/r/models/acme/bare-model.md"), front, "   \n\n")
    html = model_page(model, BUILD, {}, Catalogue(as_of=date(2026, 9, 15)))

    assert "<h2>Notes</h2>" not in html
    assert "<h2>Editorial notes</h2>" not in html
    assert 'class="prose"' not in html
