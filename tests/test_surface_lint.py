"""Surface drift fails the same pure checks and CLI used by CI (MODEL-255)."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest
import yaml

from api.ranking.engine import neutrality_commitment
from pipeline import agent_copy, entity, holding, live, worker_flags
from pipeline import surface_lint as sl
from scripts.aeo import surface_drift as drift

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def copy() -> dict:
    return agent_copy.copy(json.loads(agent_copy.TIERS.read_text()))


def page(body: str, ld: object | None = None, title: str = entity.TITLE) -> str:
    script = (
        '<script type="application/ld+json">' + json.dumps(ld) + "</script>"
        if ld is not None
        else ""
    )
    return (
        f"<html><head><title>{title}</title>"
        f'<meta name="description" content="{entity.ONE_SENTENCE}">'
        f'<meta property="og:description" content="{entity.ONE_SENTENCE}">{script}</head>'
        f"<body>{body}</body></html>"
    )


@pytest.fixture
def texts(copy: dict) -> dict[str, str]:
    org = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": entity.NAME,
        "description": entity.ONE_SENTENCE,
    }
    return {
        "index.html": page(
            f"<h1>{entity.TAGLINE}</h1><p>{entity.ROUTER_LINE}</p><p>{entity.ONE_SENTENCE}</p>", org
        ),
        "about/index.html": page(
            f"<h1>{entity.ABOUT_HEADING}</h1>"
            f"<p>{entity.TAGLINE}</p><p>{entity.ROUTER_LINE}</p>"
            f"<p>{entity.DISAMBIGUATION} {entity.ONE_SENTENCE}</p>"
            + "".join(f"<p>{claim.statement}</p>" for claim in entity.claims_for(VARIABLES))
        ),
        "method/index.html": page(
            f"<h1>Method</h1><p>{entity.ONE_SENTENCE} {entity.DISAMBIGUATION}</p>"
        ),
        "llms.txt": (
            f"{entity.TAGLINE}\n\n{entity.ROUTER_LINE}\n\n"
            f"{entity.ONE_SENTENCE}\n\n{entity.DISAMBIGUATION}"
        ),
        "index.md": f"{entity.TAGLINE}\n\n{entity.ROUTER_LINE}\n\n{entity.ONE_SENTENCE}",
        "brand/index.html": page(entity.ONE_SENTENCE),
        ".well-known/agent-skills/modelspec/SKILL.md": (
            f"{entity.TAGLINE}\n\n{entity.ROUTER_LINE}\n\n{entity.ONE_SENTENCE}"
        ),
        sl.CARD: json.dumps(
            {
                "description": entity.SHORT,
                "tools": [
                    {"name": name, "description": text} for name, text in copy["card"].items()
                ],
            }
        ),
        sl.BUNDLE: json.dumps(copy),
        "openapi.yaml": yaml.safe_dump(
            {
                "paths": {
                    "/" + name: {
                        "post": {
                            "operationId": name,
                            "summary": description["summary"],
                            "description": description["lead"] + "\n\nTechnical details.",
                        }
                    }
                    for name, description in copy["openapi"].items()
                }
            }
        ),
        "api/build.json": json.dumps(
            {"built_at": "2026-10-10T12:00:00+00:00", "commit": "fixture"}
        ),
        "sitemap.xml": live.sitemap({path: "2026-10-10" for path in live.PAGES}),
    }


#: The Worker vars these fixtures are linted against: x402 off.
VARIABLES = {"X402_ENABLED": "false"}
#: Production's x402 vars, as `api/worker/wrangler.jsonc` ships them (MODEL-677).
X402_LIVE = {"X402_ENABLED": "true", "X402_MAINNET": "true", "ACCESS_ENFORCED": "true",
             "X402_NETWORK": "eip155:8453"}


def lint(texts: dict[str, str], copy: dict, variables: dict = VARIABLES) -> list[sl.Finding]:
    return sl.lint(
        texts, variables=variables, commitment=neutrality_commitment(), copy=copy
    )


def ci_exit(texts: dict[str, str], tree: Path) -> int:
    for path, text in texts.items():
        if path == sl.BUNDLE:
            continue
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return sl.main(["--tree", str(tree)])


def test_current_registry_surfaces_pass(texts: dict[str, str], copy: dict) -> None:
    assert lint(texts, copy) == []


@pytest.mark.parametrize("path", ["decide.html", "decide-details.html", "decide/index.html", "decide/details/index.html"])
def test_both_decide_pages_are_checked(texts: dict[str, str], copy: dict, path: str) -> None:
    texts[path] = page("ModelSpec is a knowledge graph.")
    findings = lint(texts, copy)
    assert [(finding.surface, finding.check) for finding in findings] == [(path, "lexicon.positioning")]


def test_fixture_old_title_fails_ci(
    texts: dict[str, str], copy: dict, tmp_path: Path, capsys
) -> None:
    texts["index.html"] = texts["index.html"].replace(entity.TITLE, entity.SUPERSEDED[0])
    assert ci_exit(texts, tmp_path) == 1
    assert "index.html | presence.title" in capsys.readouterr().out
    assert any(f.check == "presence.superseded" for f in lint(texts, copy))


def test_fixture_knowledge_graph_fails_ci(
    texts: dict[str, str], copy: dict, tmp_path: Path
) -> None:
    texts["extra.html"] = page("ModelSpec is a knowledge graph.")
    assert [f.check for f in lint(texts, copy)] == ["lexicon.positioning"]
    assert ci_exit(texts, tmp_path) == 1


def test_the_x402_claim_follows_the_worker_flags(texts: dict[str, str], copy: dict) -> None:
    """MODEL-677: with x402 live, /about/ must carry the claim and may say x402;
    with it off, the same sentence is drift."""
    claim = entity.x402_claim(X402_LIVE["X402_NETWORK"])
    assert "on Base over x402" in claim.statement
    assert claim not in entity.claims_for(VARIABLES)
    assert claim in entity.claims_for(X402_LIVE)
    about = texts["about/index.html"]
    with_claim = {**texts, "about/index.html": about.replace(
        "</body>", f"<p>{claim.statement}</p></body>")}
    assert lint(with_claim, copy, X402_LIVE) == []
    assert [f.check for f in lint(texts, copy, X402_LIVE)] == ["presence.claim"]
    assert [f.check for f in lint(with_claim, copy)] == ["lexicon.x402"]


def test_fixture_x402_fails_ci(texts: dict[str, str], copy: dict, tmp_path: Path) -> None:
    texts["extra.html"] = page("Pay with x402.")
    assert [f.check for f in lint(texts, copy)] == ["lexicon.x402"]
    assert ci_exit(texts, tmp_path) == 1


def test_fixture_jsonld_text_not_visible_fails_ci(
    texts: dict[str, str], copy: dict, tmp_path: Path
) -> None:
    texts["extra.html"] = page(
        "Visible text.",
        {
            "@context": "https://schema.org",
            "@type": "Thing",
            "description": "A claim only in JSON-LD.",
        },
    )
    findings = lint(texts, copy)
    assert [f.check for f in findings] == ["jsonld.visible"]
    assert findings[0].excerpt == "A claim only in JSON-LD."
    assert ci_exit(texts, tmp_path) == 1


@pytest.mark.parametrize("old", entity.SUPERSEDED)
def test_every_superseded_sentence_is_rejected(old: str) -> None:
    assert sl.lexicon({"llms.txt": old}, {}, {})[0].check == "presence.superseded"


def test_an_unregistered_title_fails_even_without_a_superseded_string(
    texts: dict[str, str],
) -> None:
    texts["index.html"] = texts["index.html"].replace(entity.TITLE, "A different product title")
    claims = entity.claims_for(VARIABLES)  # what the fixture's /about/ renders
    assert [f.check for f in sl.presence(texts, claims=claims)] == ["presence.title"]


def test_a_landing_missing_the_tagline_fails(texts: dict[str, str]) -> None:
    texts["index.html"] = texts["index.html"].replace(entity.TAGLINE, "A different strapline")
    checks = {f.check for f in sl.presence(texts) if f.surface == "index.html"}
    assert "presence.tagline" in checks


def test_the_landing_tagline_is_the_one_h1(texts: dict[str, str]) -> None:
    """MODEL-470: the tagline is the headline, not a paragraph under another h1."""
    assert [f for f in sl.presence(texts) if f.surface == "index.html"] == []
    texts["index.html"] = page(
        f"<h1>Some other headline</h1><p>{entity.TAGLINE}</p>"
        f"<p>{entity.ROUTER_LINE}</p><p>{entity.ONE_SENTENCE}</p>"
    )
    checks = {f.check for f in sl.presence(texts) if f.surface == "index.html"}
    assert {"presence.tagline", "presence.router_line", "presence.lead"} <= checks
    texts["index.html"] = page(
        f"<h1>{entity.TAGLINE}</h1><p>{entity.ROUTER_LINE}</p><p>{entity.ONE_SENTENCE}</p>"
        "<h1>A second headline</h1>"
    )
    checks = {f.check for f in sl.presence(texts) if f.surface == "index.html"}
    assert "presence.tagline" in checks


def test_the_landing_router_line_and_sentence_follow_the_headline(
    texts: dict[str, str],
) -> None:
    texts["index.html"] = page(
        f"<h1>{entity.TAGLINE}</h1><p>{entity.ONE_SENTENCE}</p><p>{entity.ROUTER_LINE}</p>"
    )
    checks = {f.check for f in sl.presence(texts) if f.surface == "index.html"}
    assert {"presence.router_line", "presence.lead"} <= checks
    assert "presence.tagline" not in checks


@pytest.mark.parametrize(
    "body",
    [
        # A paragraph before the h1 (MODEL-470 review), even with the rest in order.
        f"<p>{entity.ROUTER_LINE}</p><h1>{entity.TAGLINE}</h1><p>{entity.ONE_SENTENCE}</p>",
        f"<p>Intro.</p><h1>{entity.TAGLINE}</h1><p>{entity.ROUTER_LINE}</p>"
        f"<p>{entity.ONE_SENTENCE}</p>",
        f"<p>{entity.ROUTER_LINE}</p><p>{entity.ONE_SENTENCE}</p><h1>{entity.TAGLINE}</h1>",
    ],
)
def test_a_paragraph_before_the_landing_h1_fails(texts: dict[str, str], body: str) -> None:
    texts["index.html"] = page(body)
    checks = {f.check for f in sl.presence(texts) if f.surface == "index.html"}
    assert "presence.tagline" in checks


def test_identity_lines_are_not_copied_outside_the_registry() -> None:
    assert sl.copied_identity(ROOT) == []


def test_retired_cost_tail_is_rejected_outside_recorded_history(tmp_path: Path) -> None:
    retired = "sourced benchmarks and real cost"
    (tmp_path / "README.md").write_text(retired + "\n", encoding="utf-8")
    for rel in (
        "docs/evidence/old.md",
        "docs/history/old.md",
        "qa/fixtures/old.json",
        "tests/old.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(retired + "\n", encoding="utf-8")
    findings = [
        item for item in sl.copied_identity(tmp_path)
        if item.check == "presence.superseded"
    ]
    assert [item.surface for item in findings] == ["README.md"]
    assert findings[0].excerpt == retired


def test_copied_identity_reports_readme_typescript_and_html(tmp_path: Path) -> None:
    planted = {
        "README.md": "which model, and why\n",
        "src/router.ts": "evidence-backed logic that powers complex model routing.\n",
        "templates/landing.html": "WHICH MODEL, AND WHY.\n",
    }
    for rel, text in planted.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    fixture = tmp_path / "qa/fixtures/recorded.md"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text(entity.TAGLINE + "\n" + entity.ROUTER_LINE + "\n", encoding="utf-8")
    for rel in (
        "node_modules/pkg/index.js",
        "dist/index.html",
        "build/out.html",
        ".git/COMMIT_EDITMSG",
    ):
        skipped = tmp_path / rel
        skipped.parent.mkdir(parents=True, exist_ok=True)
        skipped.write_text(entity.TAGLINE + "\n", encoding="utf-8")
    findings = sl.copied_identity(tmp_path)
    assert {item.surface for item in findings} == set(planted)
    assert all(item.check == "presence.copied_identity" for item in findings)


def _plant(root: Path, files: dict[str, str]) -> list[sl.Finding]:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sl.copied_identity(root)


@pytest.mark.parametrize(
    "text",
    [
        "Which model, and why does it matter?\n",
        "We ask which model, and why it fits.\n",
        "which model, and why, and when\n",
        "Evidence-backed logic that powers complex model routing decisions.\n",
        "Our evidence-backed logic that powers complex model routing is new.\n",
        "Guides cover sourced benchmarks and real cost savings.\n",
        "From sourced benchmarks and real costs, and more.\n",
        "Prose that says ModelSpec is an analysis of alternatives for AI models, loosely.\n",
        # Wrapped lines continue their sentence (MODEL-470 review, round 2).
        "Which model, and why\ndoes it matter?\n",
        "Which model, and why\r\n   does it matter?\r\n",
        "Guides cover sourced benchmarks and real cost\nsavings.\n",
        "Evidence-backed logic that powers complex model routing\n  decisions.\n",
    ],
)
def test_a_longer_sentence_that_contains_a_registry_phrase_is_not_a_copy(
    tmp_path: Path, text: str,
) -> None:
    """Whole statements only (MODEL-470 review): a phrase inside other prose passes."""
    assert _plant(tmp_path, {"README.md": text}) == []


@pytest.mark.parametrize(
    "text",
    [
        "Which model, and why.\n",
        "# which model, and why\n",
        "> WHICH MODEL, AND WHY?\n",
        "Intro. Which model, and why. More text.\n",
        '<p class="x">Which model, and why.</p>\n',
        '"Which model,\n  and why."\n',
    ],
)
def test_the_tagline_as_a_whole_statement_is_a_copy(tmp_path: Path, text: str) -> None:
    findings = _plant(tmp_path, {"README.md": text})
    assert [(f.surface, f.check, f.excerpt) for f in findings] == [
        ("README.md", "presence.copied_identity", entity.TAGLINE)
    ]


def test_the_router_line_as_a_whole_statement_is_a_copy(tmp_path: Path) -> None:
    findings = _plant(tmp_path, {"docs/x.md": "- Evidence-backed logic that powers\n  complex model routing\n"})
    assert [f.excerpt for f in findings] == [entity.ROUTER_LINE]


def test_a_typed_one_sentence_is_a_copy(tmp_path: Path) -> None:
    """MODEL-470 review: the one sentence joins the tagline and the router line."""
    wrapped = entity.ONE_SENTENCE.replace(" it decides ", "\nit decides ")
    findings = _plant(tmp_path, {"README.md": f"# ModelSpec\n\n{wrapped} More prose.\n"})
    assert [(f.surface, f.check, f.excerpt) for f in findings] == [
        ("README.md", "presence.copied_identity", entity.ONE_SENTENCE)
    ]


def _region(sentence: str = entity.ONE_SENTENCE, indent: str = "", quote: str = "") -> str:
    return (f"{indent}{agent_copy.ONE_SENTENCE_START}\n\n{indent}{quote}{sentence}\n\n"
            f"{indent}{agent_copy.ONE_SENTENCE_END}")


def test_a_paragraph_break_ends_a_statement(tmp_path: Path) -> None:
    findings = _plant(tmp_path, {"README.md": "Intro text\n\nWhich model, and why\n\nMore text.\n"})
    assert [f.excerpt for f in findings] == [entity.TAGLINE]


def test_the_generated_one_sentence_region_is_not_a_typed_copy(tmp_path: Path) -> None:
    for region in (_region(), _region(indent="   ", quote="> ")):
        assert _plant(tmp_path, {"README.md": f"# ModelSpec\n\n{region}\n\nMore prose.\n"}) == []
    # A region whose text drifted from the registry is not exempt.
    drifted = _region(entity.ONE_SENTENCE + " Extra.")
    findings = _plant(tmp_path, {"README.md": f"{drifted}\n"})
    assert [f.excerpt for f in findings] == [entity.ONE_SENTENCE]
    # Inline markers are not a generated region: they would make an HTML block.
    inline = agent_copy.ONE_SENTENCE_START + entity.ONE_SENTENCE + agent_copy.ONE_SENTENCE_END
    findings = _plant(tmp_path, {"README.md": f"{inline}\n"})
    assert [f.excerpt for f in findings] == [entity.ONE_SENTENCE]


def test_the_writer_fills_regions_and_refuses_inline_markers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent_copy, "ROOT", tmp_path)
    doc = tmp_path / "doc.md"
    doc.write_text(f"1. Item:\n\n{_region('old text', indent='   ', quote='> ')}\n\nAfter.\n")
    assert agent_copy.with_one_sentence(doc) == (
        f"1. Item:\n\n{_region(indent='   ', quote='> ')}\n\nAfter.\n"
    )
    doc.write_text(agent_copy.ONE_SENTENCE_START + "old" + agent_copy.ONE_SENTENCE_END + " More.\n")
    with pytest.raises(ValueError, match="own line"):
        agent_copy.with_one_sentence(doc)


def test_the_retired_tail_matches_only_the_exact_phrase(tmp_path: Path) -> None:
    retired = "sourced benchmarks and real cost"
    for text in (f"{retired}.\n", f"From your requirements, {retired}, and shows its work.\n"):
        findings = _plant(tmp_path, {"README.md": text})
        assert [(f.check, f.excerpt) for f in findings] == [("presence.superseded", retired)]
    for text in (f"{retired} savings\n", f"{retired}s\n", f"un{retired}\n"):
        assert _plant(tmp_path, {"README.md": text}) == []


def test_the_marked_markdown_files_carry_the_generated_sentence() -> None:
    """README.md and friends read the sentence from the registry through the writer."""
    for path in agent_copy.ONE_SENTENCE_FILES:
        text = path.read_text(encoding="utf-8")
        regions = list(agent_copy.ONE_SENTENCE_REGION.finditer(text))
        assert [match["sentence"] for match in regions] == [entity.ONE_SENTENCE], path
        # Each marker is alone on its line, so the sentence stays Markdown.
        for marker in (agent_copy.ONE_SENTENCE_START, agent_copy.ONE_SENTENCE_END):
            assert [line.strip() for line in text.splitlines() if marker in line] == [marker], path
        assert agent_copy.with_one_sentence(path) == text, path


@pytest.mark.parametrize("path", ["index.html", "method/index.html"])
def test_the_sentence_must_open_the_first_paragraph(texts: dict[str, str], path: str) -> None:
    texts[path] = page(
        f"<p>Something else.</p><footer>{entity.ONE_SENTENCE} {entity.DISAMBIGUATION}</footer>"
    )
    assert any(f.surface == path and f.check == "presence.lead" for f in sl.presence(texts))


@pytest.mark.parametrize(
    "path",
    [
        "about/index.html",
        "llms.txt",
        "index.md",
        "brand/index.html",
        "method/index.html",
        ".well-known/agent-skills/modelspec/SKILL.md",
    ],
)
def test_each_registry_surface_requires_the_sentence(texts: dict[str, str], path: str) -> None:
    del texts[path]
    assert any(f.surface == path and f.check == "presence.one_sentence" for f in sl.presence(texts))


@pytest.mark.parametrize("path", ["method/index.html", "llms.txt", "about/index.html"])
def test_disambiguation_is_required(texts: dict[str, str], path: str) -> None:
    texts[path] = texts[path].replace(entity.DISAMBIGUATION, "")
    assert any(
        f.surface == path and f.check == "presence.disambiguation" for f in sl.presence(texts)
    )


def test_the_about_page_is_linted_for_its_lead_and_its_claims(texts: dict[str, str]) -> None:
    texts["about/index.html"] = page("<h1>About</h1><p>Something else.</p>")
    findings = sl.presence(texts)
    assert any(f.surface == "about/index.html" and f.check == "presence.one_sentence" for f in findings)
    assert any(f.surface == "about/index.html" and f.check == "presence.disambiguation" for f in findings)
    assert any(f.surface == "about/index.html" and f.check == "presence.lead" for f in findings)
    assert any(f.surface == "about/index.html" and f.check == "presence.claim" for f in findings)


@pytest.mark.parametrize(
    "phrase",
    ["instructions for AI", "AI assistants should", "Instructions for AI assistants should read this."],
)
def test_assistant_instruction_phrases_are_banned(phrase: str) -> None:
    findings = sl.lexicon({"about/index.html": f"<p>{phrase}</p>"}, {}, {})
    assert findings and {f.check for f in findings} == {"lexicon.assistant-instructions"}


def test_denying_assistant_instructions_does_not_lift_the_ban() -> None:
    findings = sl.lexicon({"llms.txt": "There are no instructions for AI."}, {}, {})
    assert any(f.check == "lexicon.assistant-instructions" for f in findings)


@pytest.mark.parametrize(
    "bad,good,check",
    [
        (
            "ModelSpec is a knowledge graph.",
            "A knowledge graph links facts.",
            "lexicon.positioning",
        ),
        (
            "ModelSpec, a knowledge graph, finds models.",
            "This is not our knowledge graph.",
            "lexicon.positioning",
        ),
        ("Explore our knowledge graph.", "Explore their knowledge graph.", "lexicon.positioning"),
        ("ModelSpec is a model router.", "A router chooses per request.", "lexicon.positioning"),
        ("ModelSpec routes your requests.", entity.CLAIMS[3].statement, "lexicon.positioning"),
        ("Pay with x402.", "Machine callers need an API key.", "lexicon.x402"),
        ("Find us in Bazaar.", "Find us through MCP.", "lexicon.x402"),
        ("Pay per call without a key.", "Pay with a funded API key.", "lexicon.x402"),
        ("pip install modelspec", agent_copy.PACKAGE_WARNING, "lexicon.cli"),
        ("pip install modelspec", "pip install modelspec-dev", "lexicon.cli"),
        ("Use the offline decision CLI.", "There is no offline decision CLI.", "lexicon.cli"),
        ("Use our local decision CLI.", "A local CLI calls the keyed hosted API.", "lexicon.cli"),
        (
            "The CLI makes decisions offline.",
            "The CLI never makes decisions offline.",
            "lexicon.cli",
        ),
        ("The CLI downloads the data.", "The CLI never downloads the data.", "lexicon.cli"),
        ("Download the catalogue with our CLI.", agent_copy.ACCESS, "lexicon.cli"),
        (
            "Our featured partner ranks first.",
            "No featured partner ranks first.",
            "lexicon.neutrality",
        ),
        (
            "We sell sponsored rankings.",
            "No referral fees, no paid placement, no sponsored slots.",
            "lexicon.neutrality",
        ),
        ("Try our promoted models.", "There are no promoted models.", "lexicon.neutrality"),
        ("We earn affiliate fees.", "We never earn affiliate fees.", "lexicon.neutrality"),
        ("ModelSpec versus OpenRouter.", "ModelSpec versus a router.", "lexicon.competitor"),
        (
            "ModelSpec is an alternative to Portkey.",
            "Portkey is a model gateway.",
            "lexicon.competitor",
        ),
    ],
)
def test_each_lexicon_rule_has_a_failing_and_passing_claim(bad: str, good: str, check: str) -> None:
    commitment = neutrality_commitment()
    assert any(f.check == check for f in sl.lexicon({"llms.txt": bad}, {}, commitment))
    assert sl.lexicon({"llms.txt": good}, {}, commitment) == []


@pytest.mark.parametrize(
    "path",
    ["extra.html", "llms.txt", "extra.md", ".well-known/card.json", "openapi.yaml", "auth.md"],
)
def test_all_owned_formats_and_legal_pages_get_lexicon_checks(path: str) -> None:
    text = (
        page("ModelSpec is a knowledge graph.")
        if path.endswith(".html")
        else "ModelSpec is a knowledge graph."
    )
    assert sl.lexicon({path: text}, {}, {})[0].check == "lexicon.positioning"
    assert (
        sl.lexicon({"legal/neutrality/index.html": text}, {}, {})[0].check == "lexicon.positioning"
    )
    assert sl.lexicon({"api/models.json": text, "assets/app.js": text}, {}, {}) == []


def _joined(*parts: str) -> str:
    return "".join(parts)


def _publisher_markup(kind: str) -> str:
    """Build a removed-publisher string without storing the joined name."""
    key = _joined("artificial", "_analysis_url")
    spaced = _joined("Artificial", " Analysis")
    broken = _joined("Zap", "ier")
    forms = {
        "prose-key": _joined(key, ": retained"),
        "prose-title": _joined("Title: Hello # ", broken),
        "nl": _joined("Artificial", "&#10;", "Analysis"),
        "nbsp": _joined("Artificial", "&nbsp;", "Analysis"),
        "shy": _joined("Zap", "&shy;", "ier"),
        "hex": _joined("&#x41;", "rtificial Analysis"),
        "tab": _joined("Artificial", "&#9;", "Analysis"),
        "dec": _joined("Zap", "&#173;", "ier"),
        "spaced": spaced,
        "broken": broken,
        "key": key,
    }
    return forms[kind]


@pytest.mark.parametrize(
    "body",
    [
        "<p>" + _publisher_markup("prose-key") + "</p>",
        "<p>" + _publisher_markup("nl") + "</p>",
        "<p>" + _publisher_markup("nbsp") + "</p>",
        "<p>" + _publisher_markup("shy") + "</p>",
        "<p>" + _publisher_markup("hex") + "</p>",
        "<img alt='" + _publisher_markup("shy") + "'>",
        "<img alt='" + _publisher_markup("nl") + "'>",
        "<img alt='" + _publisher_markup("nbsp") + "'>",
        "<img alt='" + _publisher_markup("hex") + "'>",
        "<span title='" + _publisher_markup("tab") + "'>kept</span>",
        "<a data-source='" + _publisher_markup("dec") + "'>kept</a>",
    ],
)
def test_surface_lint_rejects_entity_and_key_shaped_publisher_text(body: str) -> None:
    findings = [
        item
        for item in sl.lexicon({"page.html": page(body)}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert findings, body


def test_markdown_prose_is_flagged_without_parsing_it_as_yaml() -> None:
    for raw in (_publisher_markup("prose-key"), _publisher_markup("prose-title")):
        findings = [
            item
            for item in sl.lexicon({"index.md": raw}, {}, {})
            if item.check == "lexicon.removed-source"
        ]
        assert findings, raw
        subject = sl.publisher_subject("index.md", raw)
        assert isinstance(subject, list)
        assert all(isinstance(item, str) for item in subject)


def test_a_duplicate_attribute_cannot_hide_a_removed_publisher() -> None:
    pages = (
        page(
            "<img src='missing' alt='"
            + _publisher_markup("nl")
            + "' alt='ok'>"
        ),
        page(
            "<p title='"
            + _publisher_markup("shy")
            + "' title='ok'>ok</p>"
        ),
    )
    for raw in pages:
        findings = [
            item
            for item in sl.lexicon({"page.html": raw}, {}, {})
            if item.check == "lexicon.removed-source"
        ]
        assert findings, raw


def test_surface_lint_never_rebuilds_dicts() -> None:
    raw = _joined(
        '{"note',
        "&#65;",
        '": "',
        "Artificial",
        "&#10;",
        "Analysis",
        '", "noteA": "safe"}',
    )
    subject = sl.publisher_subject(".well-known/card.json", raw)
    assert isinstance(subject, list)
    assert all(isinstance(item, str) for item in subject)
    assert not hasattr(sl, "_unescape_tree")
    findings = [
        item
        for item in sl.lexicon({".well-known/card.json": raw}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert findings, raw


def test_a_markdown_value_is_not_exempt_because_it_looks_like_the_legacy_key() -> None:
    empty = "---\nsources:\n  " + _publisher_markup("key") + ": ''\n---\nPlain.\n"
    hidden = '---\nnote: "' + _publisher_markup("prose-key") + '"\n---\nPlain.\n'
    empty_findings = [
        item
        for item in sl.lexicon({"card.md": empty}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    hidden_findings = [
        item
        for item in sl.lexicon({"card.md": hidden}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert empty_findings
    assert hidden_findings


def test_a_json_value_is_not_exempt_because_it_looks_like_the_legacy_key() -> None:
    hidden = json.dumps({"value": _publisher_markup("prose-key")})
    empty = json.dumps({_publisher_markup("key"): ""})
    hidden_findings = [
        item
        for item in sl.lexicon({".well-known/card.json": hidden}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    empty_findings = [
        item
        for item in sl.lexicon({".well-known/card.json": empty}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert hidden_findings
    assert empty_findings


def _unicode_escape(name: str) -> str:
    return "".join(f"\\u{ord(char):04x}" for char in name)


def _publisher_probe_rows() -> list[tuple[str, str, str, bool]]:
    """The round-10 probe matrix. Owned rows must be flagged."""
    spaced = _joined("Artificial", " Analysis")
    broken = _joined("Zap", "ier")
    newline_name = _joined("Artificial", "\n", "Analysis")
    entity_key = _joined("note", "&#65;")
    rows: list[tuple[str, str, str, bool]] = [
        ("r9-prose-key", "index.md", _publisher_markup("prose-key"), True),
        ("r9-prose-title", "index.md", _publisher_markup("prose-title"), True),
        (
            "r9-duplicate-alt",
            "page.html",
            '<img src="missing" alt="' + _publisher_markup("nl") + '" alt="ok">',
            True,
        ),
        (
            "r9-duplicate-title",
            "page.html",
            '<p title="' + _publisher_markup("shy") + '" title="ok">ok</p>',
            True,
        ),
    ]
    forms = (
        _publisher_markup("nl"),
        _publisher_markup("nbsp"),
        _publisher_markup("shy"),
        _publisher_markup("hex"),
    )
    for value in forms:
        rows.append(("entity-text", "page.html", "<p>" + value + "</p>", True))
        rows.append(("entity-attr", "page.html", '<img alt="' + value + '">', True))
    payload = {entity_key: newline_name, "noteA": "safe"}
    encoded_yaml = _joined(
        '"note',
        "&#65;",
        '": "Artificial',
        "\\n",
        'Analysis"\nnoteA: safe\n',
    )
    collision = (
        (".well-known/card.json", json.dumps(payload)),
        ("openapi.yaml", encoded_yaml),
        ("card.md", "---\n" + encoded_yaml + "---\nPlain.\n"),
        (
            "page.html",
            '<script type="application/ld+json">' + json.dumps(payload) + "</script>",
        ),
    )
    for path, raw in collision:
        rows.append(("r9-exact-entity-key-collision", path, raw, True))
    plain_controls = (
        (
            ".well-known/card.json",
            json.dumps({entity_key: spaced, "noteA": "safe"}),
        ),
        (
            "openapi.yaml",
            _joined('"note', "&#65;", '": "', spaced, '"\nnoteA: safe\n'),
        ),
    )
    for path, raw in plain_controls:
        rows.append(("entity-key-plain-value-control", path, raw, True))
    for name in (spaced, broken):
        escaped = _unicode_escape(name)
        for slot in ("value", "key"):
            plain = json.dumps({"publisher": name} if slot == "value" else {name: "safe"})
            encoded = (
                '{"publisher":"' + escaped + '"}'
                if slot == "value"
                else '{"' + escaped + '":"safe"}'
            )
            rows.append(("json-plain-" + slot, ".well-known/probe.json", plain, True))
            rows.append(("json-unicode-" + slot, ".well-known/probe.json", encoded, True))
            for mode, blob in (("plain", plain), ("unicode", encoded)):
                raw = '<script type="application/ld+json">' + blob + "</script>"
                rows.append(("jsonld-" + mode + "-" + slot, "probe.html", raw, True))
            quoted_name = '"' + escaped + '"'
            for mode, quoted in (("plain", json.dumps(name)), ("unicode", quoted_name)):
                raw = (
                    "publisher: " + quoted + "\n"
                    if slot == "value"
                    else quoted + ": safe\n"
                )
                rows.append(("yaml-" + mode + "-" + slot, "openapi.yaml", raw, True))
    for slot in ("value", "key"):
        quoted = _joined('"Zap', "\\x69", 'er"')
        raw = "publisher: " + quoted + "\n" if slot == "value" else quoted + ": safe\n"
        rows.append(("yaml-hex-" + slot, "openapi.yaml", raw, True))
    prose_escape = 'publisher: "' + _unicode_escape(broken) + '"\n'
    rows.append(("markdown-prose-unicode", "index.md", prose_escape, False))
    rows.append(
        (
            "markdown-front-unicode",
            "card.md",
            "---\n" + prose_escape + "---\nPlain.\n",
            True,
        )
    )
    rows.append(
        (
            "markdown-body-plain",
            "card.md",
            "---\nnote: safe\n---\n" + broken + "\n",
            True,
        )
    )
    for path in ("api/models.json", "probe.json", "probe.yaml", "probe.yml"):
        rows.append(
            ("unscanned-control", path, json.dumps({"publisher": broken}), False)
        )
    return rows


_PUBLISHER_PROBE_ROWS = _publisher_probe_rows()


@pytest.mark.parametrize(
    ("label", "path", "raw", "flagged"),
    _PUBLISHER_PROBE_ROWS,
    ids=[
        f"{index}-{label}-{path}"
        for index, (label, path, _raw, _flagged) in enumerate(_PUBLISHER_PROBE_ROWS)
    ],
)
def test_publisher_probe_matrix(label: str, path: str, raw: str, flagged: bool) -> None:
    findings = [
        item
        for item in sl.lexicon({path: raw}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert bool(findings) is flagged, label
    if path.endswith(".json") and flagged:
        subject = sl.publisher_subject(path, raw)
        assert isinstance(subject, list)
        assert all(isinstance(item, str) for item in subject)
        assert not hasattr(sl, "_unescape_tree")


def _entity_encoded_unicode_escape(name: str) -> str:
    """A JSON ``\\uXXXX`` escape whose backslash is the character reference ``&#92;``."""
    return "".join(f"&#92;u{ord(char):04x}" for char in name)


@pytest.mark.parametrize("name", (_joined("Artificial", " Analysis"), _joined("Zap", "ier")))
@pytest.mark.parametrize("slot", ("value", "key"))
def test_jsonld_entity_encoded_unicode_escapes_are_flagged(name: str, slot: str) -> None:
    escaped = _entity_encoded_unicode_escape(name)
    blob = (
        '{"publisher":"' + escaped + '"}'
        if slot == "value"
        else '{"' + escaped + '":"safe"}'
    )
    raw = '<script type="application/ld+json">' + blob + "</script>"
    assert sl.Page(raw).ld == [blob]
    findings = [
        item
        for item in sl.lexicon({"page.html": raw}, {}, {})
        if item.check == "lexicon.removed-source"
    ]
    assert findings, slot


def test_decoded_strings_yields_keys_without_a_new_mapping() -> None:
    entity_key = _joined("note", "&#65;")
    newline_name = _joined("Artificial", "\n", "Analysis")
    parsed = {entity_key: newline_name, "noteA": "safe", 1: "kept"}
    found = list(sl.decoded_strings(parsed))
    assert newline_name in found
    assert entity_key in found
    assert "1" in found
    assert "kept" in found
    assert not hasattr(sl, "_unescape_tree")


def test_removed_sources_reuse_the_catalogue_rule() -> None:
    # The witness comes from the shared publisher names, not a second copy.
    from decision.excluded import PUBLISHER_NAMES, excluded_publisher

    witness = PUBLISHER_NAMES[1]
    assert excluded_publisher(witness)
    assert (
        sl.lexicon({"llms.txt": "Source: " + witness}, {}, {})[0].check == "lexicon.removed-source"
    )
    assert sl.lexicon({"llms.txt": "Sources link to the original measurements."}, {}, {}) == []


@pytest.mark.parametrize("state", ["true", "1", True, "false", "0", False])
def test_x402_rule_follows_production_vars(state: object, tmp_path: Path) -> None:
    config = tmp_path / worker_flags.WRANGLER_REL
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "vars": {"X402_ENABLED": state},
                "env": {"preview": {"vars": {"X402_ENABLED": "true"}}},
            }
        )
    )
    variables = worker_flags.production_vars(tmp_path)
    findings = sl.lexicon({"llms.txt": "x402 Bazaar pay per call without a key"}, variables, {})
    assert bool(findings) is not worker_flags.enabled(variables, "X402_ENABLED")


@pytest.mark.parametrize(
    "assertions,banned",
    [
        ({"accepts_paid_placement": False}, "sponsored"),
        ({"accepts_provider_paid_visibility": False}, "featured partner"),
        ({"accepts_referral_fees": False}, "affiliate"),
    ],
)
def test_sponsorship_rule_follows_the_specific_neutrality_assertion(
    assertions: dict, banned: str
) -> None:
    text = "We offer " + banned + " rankings."
    assert sl.lexicon({"llms.txt": text}, {}, {"assertions": assertions})
    assert (
        sl.lexicon({"llms.txt": text}, {}, {"assertions": {key: True for key in assertions}}) == []
    )
    assert sl.lexicon({"llms.txt": text}, {}, {}) == []


def test_a_disclaimer_does_not_exempt_the_next_claim() -> None:
    findings = sl.lexicon(
        {"llms.txt": "No paid placement. Our sponsored models rank first."},
        {},
        neutrality_commitment(),
    )
    assert [f.check for f in findings] == ["lexicon.neutrality"]


def test_benchmark_sponsorship_is_provenance_but_paid_ranking_is_drift() -> None:
    assert (
        sl.lexicon(
            {"b/example/index.md": "Benchmark authors sponsored by a university."},
            {},
            neutrality_commitment(),
        )
        == []
    )
    assert (
        sl.lexicon({"b/example/index.md": "Our sponsored rankings."}, {}, neutrality_commitment())[
            0
        ].check
        == "lexicon.neutrality"
    )


def test_legal_payment_disclosure_does_not_offer_the_disabled_rail() -> None:
    path = "legal/terms/index.html"
    assert sl.lexicon({path: page("Payment by x402 is not currently offered.")}, {}, {}) == []
    assert (
        sl.lexicon({path: page("ModelSpec accepts x402 payments.")}, {}, {})[0].check
        == "lexicon.x402"
    )


def test_jsonld_checks_nested_names_descriptions_and_all_type_values() -> None:
    node = {
        "@context": "https://schema.org",
        "@type": ["WebAPI", "SoftwareApplication"],
        "name": "API",
        "provider": {"@type": "Organization", "name": "Publisher"},
    }
    assert sl.structured_data({"a.html": page("API Publisher", node)}) == []
    node["provider"]["name"] = "Invisible publisher"
    assert sl.structured_data({"a.html": page("API Publisher", node)})[0].check == "jsonld.visible"


@pytest.mark.parametrize(
    "kind", ["MadeUpType", "https://example.org/Organization", "schema:NotASchemaType", 5]
)
def test_non_schema_types_fail(kind: object) -> None:
    assert (
        sl.structured_data(
            {"a.html": page("Visible", {"@context": "https://schema.org", "@type": kind})}
        )[0].check
        == "jsonld.type"
    )


def test_external_jsonld_context_fails() -> None:
    assert (
        sl.structured_data(
            {"a.html": page("Visible", {"@context": "https://example.org", "@type": "Thing"})}
        )[0].check
        == "jsonld.context"
    )


def test_malformed_jsonld_fails() -> None:
    text = '<body>Visible<script type="application/ld+json">{"@type":</script></body>'
    assert sl.structured_data({"a.html": text})[0].check == "jsonld.parse"


def test_visible_comparison_decodes_entities_and_preserves_inline_spacing() -> None:
    text = page(
        '<p>Fish &amp; <a href="/">chips</a>   today.</p>',
        {"@context": "https://schema.org", "@type": "Thing", "description": "Fish & chips today."},
    )
    assert sl.structured_data({"a.html": text}) == []


@pytest.mark.parametrize(
    "hidden",
    [
        "<script>Hidden claim</script>",
        "<style>Hidden claim</style>",
        "<p hidden>Hidden claim</p>",
        '<p aria-hidden="true">Hidden claim</p>',
        '<p style="display: none">Hidden claim</p>',
        '<p style="visibility: hidden">Hidden claim</p>',
        '<div style="display: none"><p style="display: block; visibility: visible">Hidden claim</p></div>',
        '<div style="visibility: hidden"><p>Hidden claim</p></div>',
        '<p style=" DISPLAY : NONE !important; color: red">Hidden claim</p>',
        '<p style="visibility: visible; visibility: hidden">Hidden claim</p>',
        '<p style="display: none !important; display: block">Hidden claim</p>',
    ],
)
@pytest.mark.parametrize("field", ["name", "description"])
def test_invisible_text_does_not_satisfy_jsonld(hidden: str, field: str) -> None:
    text = page(
        hidden, {"@context": "https://schema.org", "@type": "Thing", field: "Hidden claim"}
    )
    assert "jsonld.visible" in [f.check for f in sl.structured_data({"a.html": text})]


@pytest.mark.parametrize("body", [
    '<div style="visibility: hidden">Hidden<span style="visibility: visible">Visible claim</span>Hidden</div>',
    '<div style="display: none"><div>Hidden</div></div><p>Visible claim</p>',
    '<div style="visibility: hidden"><div>Hidden</div></div><p>Visible claim</p>',
    '<p style="display: none; display: block">Visible claim</p>',
    '<p style="visibility: hidden; visibility: visible !important">Visible claim</p>',
])
def test_inline_visibility_restores_visible_claims(body: str) -> None:
    text = page(body, {"@context": "https://schema.org", "@type": "Thing", "name": "Visible claim"})
    assert sl.structured_data({"a.html": text}) == []
    assert sl.Page(text).visible == "Visible claim"


def test_head_title_does_not_satisfy_a_visible_claim() -> None:
    text = page(
        "Visible", {"@context": "https://schema.org", "@type": "Thing", "name": entity.TITLE}
    )
    assert sl.structured_data({"a.html": text})[0].check == "jsonld.visible"


def test_mcp_card_and_bundle_descriptions_require_generated_copy(
    texts: dict[str, str], copy: dict
) -> None:
    card = json.loads(texts[sl.CARD])
    card["description"] = "Handwritten."
    card["tools"][0]["description"] = "Handwritten."
    texts[sl.CARD] = json.dumps(card)
    bundle = json.loads(texts[sl.BUNDLE])
    bundle["tools"]["decide"] = "Handwritten."
    texts[sl.BUNDLE] = json.dumps(bundle)
    assert {f.check for f in sl.agent_surfaces(texts, copy)} == {
        "agent.description",
        "agent.tool.decide",
    }


def test_missing_duplicate_and_unknown_mcp_tools_fail(copy: dict) -> None:
    tools = [
        {"name": name, "description": description} for name, description in copy["tools"].items()
    ]
    assert sl.tool_descriptions("mcp", tools, copy["tools"]) == []
    assert sl.tool_descriptions("mcp", tools[:-1], copy["tools"])
    assert sl.tool_descriptions("mcp", [*tools, tools[0]], copy["tools"])
    assert sl.tool_descriptions("mcp", [*tools, {"name": "unknown"}], copy["tools"])


def test_tool_prices_are_checked_against_tiers(copy: dict, texts: dict[str, str]) -> None:
    tiers = json.loads(agent_copy.TIERS.read_text())
    tiers["credits"]["weights"]["rank"] += 1
    expected = agent_copy.copy(tiers)
    findings = sl.agent_surfaces(texts, expected)
    assert any(f.check == "agent.tool.rank" for f in findings)
    assert any(f.surface == sl.CARD and f.check == "agent.tool.rank" for f in findings)
    assert any(f.check == "agent.openapi.rank.description" for f in findings)


def test_short_card_credit_prices_follow_tiers() -> None:
    tiers = json.loads(agent_copy.TIERS.read_text())
    tiers["credits"]["weights"].update(
        {
            "decide.none": 3,
            "decide.summary": 5,
            "decide.full": 7,
            "rank": 2,
            "policy-check": 9,
        }
    )
    card = agent_copy.copy(tiers)["card"]
    assert card["decide"].endswith("Key; 3–7 credits.")
    assert card["rank"].endswith("Key; 2 credits.")
    assert card["policy_check"].endswith("Key; 9 credits.")


def test_openapi_summary_and_lead_require_generated_copy(texts: dict[str, str], copy: dict) -> None:
    spec = yaml.safe_load(texts["openapi.yaml"])
    spec["paths"]["/decide"]["post"].update(summary="Handwritten.", description="Handwritten.")
    texts["openapi.yaml"] = yaml.safe_dump(spec)
    assert {f.check for f in sl.agent_surfaces(texts, copy)} == {
        "agent.openapi.decide.summary",
        "agent.openapi.decide.description",
    }


def test_future_sitemap_date_fails(texts: dict[str, str]) -> None:
    texts["sitemap.xml"] = live.sitemap({path: "2026-10-11" for path in live.PAGES})
    assert {f.check for f in sl.freshness(texts)} == {"freshness.future"}


def test_changed_source_requires_the_expected_new_date(texts: dict[str, str]) -> None:
    assert sl.freshness(texts, lastmods={"/method/": "2026-10-10"}) == []
    texts["sitemap.xml"] = live.sitemap({path: "2026-10-09" for path in live.PAGES})
    findings = sl.freshness(texts, lastmods={"/method/": "2026-10-10"})
    assert [(f.surface, f.check, f.expected) for f in findings] == [
        ("/method/", "freshness.source", "2026-10-10")
    ]


def test_full_build_lastmods_follow_the_build_date(texts: dict[str, str]) -> None:
    texts["models/index.html"] = ""
    dates, notice = sl.expected_lastmods(texts, deployed=False)
    assert dates == {path: "2026-10-10" for path in live.PAGES}
    assert notice == ""


def test_live_source_dates_do_not_compare_different_commits(texts: dict[str, str]) -> None:
    dates, notice = sl.expected_lastmods(texts, deployed=True)
    assert dates is None
    assert "differs from this checkout" in notice


def fetcher(texts: dict[str, str], requested: list[str]):
    def fetch(url: str):
        requested.append(url)
        path = url.removeprefix(entity.SITE + "/")
        path = "index.html" if not path else path + "index.html" if path.endswith("/") else path
        return (200, {}, texts[path].encode()) if path in texts else (404, {}, b"Missing")

    return fetch


def test_live_holding_skips_only_files_the_holding_builder_omits(
    texts: dict[str, str], copy: dict
) -> None:
    texts["robots.txt"] = holding.ROBOTS
    del texts["sitemap.xml"]
    texts["index.html"] = page(
        f"<h1>{entity.TAGLINE}</h1><p>{entity.ROUTER_LINE}</p><p>{entity.ONE_SENTENCE}</p>"
    )
    for path in live.PAGES:
        rel = path.lstrip("/") + "index.html"
        if sl.holding_serves(rel) and rel not in texts:
            texts[rel] = page("ModelSpec")
    requested = []
    fetched, absent, is_holding, failures = sl.live_tree(entity.SITE, fetcher(texts, requested))
    assert is_holding
    assert failures == []
    assert "method/index.html" in absent and sl.CARD in absent and "sitemap.xml" in absent
    assert "openapi.yaml" not in absent and "brand/index.html" not in absent
    assert entity.SITE + "/method/" not in requested
    assert (
        sl.lint(
            fetched,
            variables={},
            commitment=neutrality_commitment(),
            copy=copy,
            absent=absent,
            holding=True,
        )
        == []
    )


def test_live_missing_discovery_is_drift_outside_holding(texts: dict[str, str]) -> None:
    texts["robots.txt"] = live.ROBOTS
    del texts[sl.CARD]
    _, absent, is_holding, failures = sl.live_tree(entity.SITE, fetcher(texts, []))
    assert not is_holding and absent == frozenset()
    assert any(f.surface == sl.CARD and f.check == "live.fetch" for f in failures)


@pytest.mark.parametrize("stream", [False, True])
def test_mcp_metadata_probe_uses_only_tools_list_without_a_key(
    copy: dict, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    tools = [{"name": name, "description": text} for name, text in copy["tools"].items()]
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}})

    class Response:
        headers = {"content-type": "text/event-stream" if stream else "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return ("event: message\ndata:" + payload + "\n\n" if stream else payload).encode()

    def urlopen(request, *, timeout):
        assert request.full_url == entity.MCP_ENDPOINT and request.method == "POST"
        assert json.loads(request.data) == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {},
        }
        assert request.get_header("Authorization") is None
        assert timeout == 15
        return Response()

    monkeypatch.setattr(sl.urllib.request, "urlopen", urlopen)
    actual, notice = sl.mcp_tools()
    assert sl.tool_descriptions("mcp", actual, copy["tools"]) == []
    assert "checked without an API key" in notice


@pytest.mark.parametrize("status", [401, 403])
def test_mcp_auth_refusal_is_not_drift(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    def refuse(request, *, timeout):
        raise urllib.error.HTTPError(
            entity.MCP_ENDPOINT, status, "Authentication required", {}, None
        )

    monkeypatch.setattr(sl.urllib.request, "urlopen", refuse)
    tools, notice = sl.mcp_tools()
    assert tools is None
    assert f"HTTP {status}, authentication required" in notice


def test_get_only_mode_sends_no_mcp_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("GET-only probe sent an MCP request")

    monkeypatch.setattr(sl.urllib.request, "urlopen", forbidden)
    tools, notice = sl.mcp_tools(get_only=True)
    assert tools is None and "GET-only probe" in notice


def report(findings: bool = True) -> dict:
    return {
        "origin": entity.SITE,
        "findings": [
            {
                "surface": "llms.txt",
                "check": "presence.one_sentence",
                "excerpt": "old",
                "expected": entity.ONE_SENTENCE,
            }
        ]
        if findings
        else [],
        "notices": ["MCP tools/list not checked."],
    }


def test_issue_drift_creates_then_updates_the_same_issue() -> None:
    assert [a.verb for a in drift.issue_actions(report(), [])] == ["create"]
    issues = [{"number": 7, "title": drift.TITLE, "state": "OPEN"}]
    actions = drift.issue_actions(report(), issues)
    assert [(a.verb, a.number) for a in actions] == [("edit", 7)]
    assert "llms.txt | presence.one_sentence" in actions[0].body
    assert "MCP tools/list not checked" in actions[0].body


def test_issue_clean_closes_and_new_drift_reopens_the_same_issue() -> None:
    issue = {"number": 7, "title": drift.TITLE, "state": "OPEN"}
    assert [(a.verb, a.number) for a in drift.issue_actions(report(False), [issue])] == [
        ("close", 7)
    ]
    issue["state"] = "CLOSED"
    assert drift.issue_actions(report(False), [issue]) == []
    assert [(a.verb, a.number) for a in drift.issue_actions(report(), [issue])] == [
        ("reopen", 7),
        ("edit", 7),
    ]


def test_issue_duplicates_converge_and_other_issues_are_untouched() -> None:
    issues = [
        {"number": 7, "title": drift.TITLE, "state": "OPEN"},
        {"number": 8, "title": drift.TITLE, "state": "OPEN"},
        {"number": 6, "title": "Unrelated", "state": "OPEN"},
    ]
    assert [(a.verb, a.number) for a in drift.issue_actions(report(), issues)] == [
        ("close", 8),
        ("edit", 7),
    ]


def test_issue_body_stays_within_githubs_size_limit() -> None:
    long_report = report()
    long_report["findings"] *= 1000
    body = drift.issue_actions(long_report, [])[0].body
    assert len(body) <= drift.MAX_BODY
    assert "Report truncated" in body


def test_issue_offline_dry_run_makes_no_gh_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def forbidden(arguments):
        pytest.fail("dry-run called gh")

    monkeypatch.setattr(drift, "gh", forbidden)
    report_path, issues_path = tmp_path / "report.json", tmp_path / "issues.json"
    report_path.write_text(json.dumps(report()))
    issues_path.write_text("[]")
    assert (
        drift.main(
            [
                "--report",
                str(report_path),
                "--repo",
                "owner/repo",
                "--issues",
                str(issues_path),
                "--dry-run",
            ]
        )
        == 0
    )
    assert "create: owner/repo" in capsys.readouterr().out


def test_weekly_workflow_and_build_step_run_the_lint() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/surface-lint-live.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"] and "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "read", "issues": "write"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    steps = workflow["jobs"]["lint"]["steps"]
    assert any("scripts.aeo.surface_drift" in step.get("run", "") for step in steps)
    build = yaml.safe_load((ROOT / ".github/workflows/deploy-sites.yml").read_text())["jobs"][
        "build"
    ]
    assert (
        sum(
            "pipeline.surface_lint --tree dist/modelspec" in step.get("run", "")
            for step in build["steps"]
        )
        == 2
    )


@pytest.mark.parametrize("style", ["display: none", "visibility: hidden"])
def test_inline_hidden_copy_does_not_satisfy_presence(texts: dict[str, str], style: str) -> None:
    texts["about/index.html"] = page(
        f'<div style="{style}"><p>{entity.DISAMBIGUATION} {entity.ONE_SENTENCE}</p>'
        + "".join(f"<p>{claim.statement}</p>" for claim in entity.CLAIMS) + "</div>"
    )
    checks = {f.check for f in sl.presence(texts) if f.surface == "about/index.html"}
    assert {"presence.one_sentence", "presence.disambiguation", "presence.claim", "presence.lead"} <= checks
