"""MODEL-94: agent-readiness of the built sites."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from decision.snapshot import load_public_keys  # noqa: E402
from pipeline import agent_ready as ar  # noqa: E402
from pipeline import brand, entity  # noqa: E402
from pipeline import build as builder  # noqa: E402
from pipeline.export import Build  # noqa: E402
from pipeline.load import Benchmark, Model  # noqa: E402
from tests.build_day import pinned_build_day  # noqa: E402

BUILD = Build(commit="abc123def456", built_at="2026-09-18T00:00:00Z", as_of=date(2026, 9, 18))
CANONICAL = re.compile(r"""rel=["']canonical["']""", re.I)
REMOTE_RESOURCE = re.compile(
    r"""<(?:script|img|iframe)\b[^>]*\b(?:src)=["'](https?://[^"']+)["']"""
    r"""|<link\b[^>]*\bhref=["'](https?://[^"']+)["']""",
    re.I,
)
THIRD_PARTY_OK = (
    "https://modelspec.dev/",
)


def _model(model_id: str, **front: object) -> Model:
    provider = model_id.split("/", 1)[0]
    data = {"display_name": model_id, "provider": provider, **front}
    return Model(model_id=model_id, path=ROOT / "models" / f"{model_id}.md",
                 front=data, body="")


def _bench(benchmark_id: str, **front: object) -> Benchmark:
    data = {"name": benchmark_id, **front}
    return Benchmark(benchmark_id=benchmark_id,
                     path=ROOT / "benchmarks" / f"{benchmark_id}.md",
                     front=data, body="")


def _tiny_png(width: int = 1, height: int = 1) -> bytes:
    import zlib
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + b"\xff\x00\x00" * width
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


# ── unit ─────────────────────────────────────────────────────────────────────

def test_robots_txt_has_content_signals_and_keeps_allow_and_sitemap() -> None:
    text = ar.robots_txt("https://modelspec.dev")
    assert "https://contentsignals.org/" in text
    assert "Content-Signal: search=yes, ai-input=yes, ai-train=yes" in text
    assert "Allow: /" in text
    assert "Sitemap: https://modelspec.dev/sitemap.xml" in text
    assert "User-agent: *" in text


def test_png_to_ico_wraps_pngs_without_resampling() -> None:
    small, large = _tiny_png(16, 16), _tiny_png(256, 256)
    ico = brand.png_to_ico(small, large)
    assert ico[:4] == b"\x00\x00\x01\x00"
    assert small in ico and large in ico
    assert struct.unpack_from("<H", ico, 4)[0] == 2
    assert ico[6:8] == b"\x10\x10" and ico[22:24] == b"\x00\x00"


def test_wants_markdown_ignores_star_and_html() -> None:
    assert ar.wants_markdown("text/markdown")
    assert ar.wants_markdown("text/markdown, text/html")
    assert ar.wants_markdown("text/markdown; q=0.9")
    assert not ar.wants_markdown("text/html")
    assert not ar.wants_markdown("*/*")
    assert not ar.wants_markdown("text/markdown; q=0")
    assert not ar.wants_markdown(None)


def test_markdown_asset_path_maps_pages_and_skips_api() -> None:
    assert ar.markdown_asset_path("/") == "/index.md"
    assert ar.markdown_asset_path("/m/openai/gpt-4o/") == "/m/openai/gpt-4o/index.md"
    assert ar.markdown_asset_path("/m/openai/gpt-4o") == "/m/openai/gpt-4o/index.md"
    assert ar.markdown_asset_path("/already.md") == "/already.md"
    assert ar.markdown_asset_path("/api/index.json") is None
    assert ar.markdown_asset_path("/fonts/archivo-latin.woff2") is None
    assert ar.markdown_asset_path("/.well-known/mcp.json") is None
    assert ar.markdown_asset_path("/../etc/passwd") is None


def test_model_markdown_keeps_nulls_and_provenance() -> None:
    model = _model(
        "openai/empty",
        display_name="Empty",
        model_type=None,
        licensing={"license_type": None, "commercial_use": "unspecified",
                   "open_weights": False},
        modalities={"text": {"context_window": None}},
        cost={"input": None, "output": None},
    )
    text = ar.model_markdown(model)
    assert "context: null" in text
    assert "pricing: null" in text
    assert "licence: null" in text
    assert "commercial_use: unspecified" in text
    assert "open_weights: false" in text
    assert "github.com/turbobeest/modelspec/blob/main/" in text
    assert "Null means not researched" in text


def test_model_jsonld_has_no_invented_rating() -> None:
    model = _model("acme/one", display_name="One", model_type="llm")
    data = ar.model_jsonld(model)
    assert data["@type"] == "SoftwareApplication"
    assert "aggregateRating" not in data
    assert "review" not in data
    dumped = json.dumps(data)
    assert "ratingValue" not in dumped


def test_api_catalog_lists_rank_policy_feedback_and_mcp() -> None:
    catalog = ar.api_catalog()
    anchors = {row["anchor"] for row in catalog["linkset"]}
    assert anchors == {ar.RANK_API, ar.POLICY_API, ar.FEEDBACK_API, ar.MCP_ENDPOINT}
    feedback = next(row for row in catalog["linkset"] if row["anchor"] == ar.FEEDBACK_API)
    assert feedback["describedby"][0]["href"] == ar.FEEDBACK_SCHEMA
    for row in catalog["linkset"]:
        assert row["service-desc"][0]["href"] == ar.OPENAPI_URL
        assert row["service-doc"][0]["href"].startswith("https://github.com/turbobeest/modelspec")


def test_mcp_card_leads_with_decide_and_marks_rank_legacy_v1() -> None:
    card = ar.mcp_card()
    assert card["$schema"] == ar.MCP_SCHEMA
    assert re.fullmatch(ar.MCP_NAME_PATTERN, card["name"])
    assert len(card["description"]) <= ar.MCP_DESCRIPTION_MAX
    assert card["description"] == entity.SHORT  # MODEL-252: from the registry
    assert card["remotes"][0]["url"] == ar.MCP_ENDPOINT
    assert card["remotes"][0]["type"] == "streamable-http"
    assert [t["name"] for t in card["tools"]] == list(ar.MCP_TOOLS)
    assert card["tools"][0]["name"] == "decide"
    rank = next(tool for tool in card["tools"] if tool["name"] == "rank")
    assert "legacy v1" in rank["description"]


def test_skills_index_digest_matches_skill_bytes() -> None:
    text = ar.skill_markdown()
    raw = text.encode("utf-8")
    index = ar.skills_index(raw, "/.well-known/agent-skills/modelspec/SKILL.md",
                            ar.skill_description())
    assert index["$schema"] == ar.SKILLS_SCHEMA
    assert index["skills"][0]["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert "name: modelspec" in text
    assert "evidence_basis" in text
    assert "Null" in text
    assert ar.MCP_ENDPOINT in text
    assert text.index("**decide**") < text.index("**rank (legacy v1)**")


def test_agent_landing_leads_with_decisions_and_marks_v1_rank_legacy() -> None:
    text = ar.modelspec_landing_markdown(
        [_model("acme/one", display_name="One", model_type="llm")],
        [],
        Build(
            commit="abcdef1234567890",
            built_at="2026-09-28T00:00:00+00:00",
            as_of=date(2026, 9, 28),
        ),
    )

    assert "POST https://api.modelspec.dev/v1/decide" in text
    assert "modelspec snapshot fetch" not in text


def test_auth_md_billing_copy_follows_the_flag() -> None:
    """Whether billing is live is `BILLING_ENABLED`'s to say, not the terms'.
    The adopted terms (MODEL-70) do not decide it; this copy follows the flag."""
    text = ar.auth_markdown(ROOT)
    if ar._flag_off(ar.wrangler_vars(ROOT).get("BILLING_ENABLED")):
        assert "Billing is not live" in text
    else:
        assert "Billing is enabled" in text
        assert "Billing is not live" not in text
        assert "Stripe hosts Checkout" in text
        assert "claim your API key at the Checkout success link" in text
        assert "503 billing_not_enabled" not in text
    assert "test_" in text
    assert "Hosted API data tools need an API key" in text
    assert ar.RANK_API.split("/v1")[0] in text or "api.modelspec.dev" in text
    assert text.index("`POST /v1/decide`") < text.index("`POST /v1/rank`")
    assert "`POST /v1/rank` (legacy v1)" in text


@pytest.mark.parametrize("billing_live", [False, True])
def test_auth_copy_uses_production_flags_instead_of_staging(tmp_path: Path, billing_live: bool) -> None:
    config = tmp_path / "api/worker/wrangler.jsonc"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({
        "vars": {"BILLING_ENABLED": str(billing_live).lower(),
                 "ACCESS_ENFORCED": "true", "VISIT_GATE_ENABLED": "true", "X402_ENABLED": "false"},
        "env": {"staging": {"vars": {
            "BILLING_ENABLED": str(not billing_live).lower(),
            "ACCESS_ENFORCED": "false", "X402_ENABLED": "true",
        }}},
    }))
    text = ar.auth_markdown(tmp_path)
    assert ("Billing is enabled" in text) is billing_live
    assert ("503 billing_not_enabled" in text) is not billing_live
    assert "Hosted API data tools need an API key" in text
    assert "No key is required for the hosted API" not in text
    assert "Turnstile-verified visit token" in text
    assert "x402" not in text.lower()




def test_middleware_and_worker_share_the_accept_rule() -> None:
    functions = ROOT / "site" / "functions"
    mid = (functions / "_middleware.js").read_text(encoding="utf-8")
    worker = (functions / "_worker.js").read_text(encoding="utf-8")
    for src in (mid, worker):
        assert "text/markdown" in src
        assert "index.md" in src
        assert "ASSETS.fetch" in src
        assert "env.ASSETS" in src


# ── built trees ──────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    with pinned_build_day():  # lifecycle notices drop offerings by date (MODEL-634)
        assert builder.main(["--out", str(out), "--root", str(ROOT)]) == 0
    return out


def test_built_robots_on_modelspec(dist: Path) -> None:
    text = (dist / "modelspec" / "robots.txt").read_text(encoding="utf-8")
    assert "Content-Signal: search=yes, ai-input=yes, ai-train=yes" in text
    assert "Allow: /" in text
    assert "Sitemap: https://modelspec.dev/sitemap.xml" in text
    assert "contentsignals.org" in text
    assert not (dist / "benchgraph" / "robots.txt").exists()


def test_built_tree_passes_surface_lint(dist: Path) -> None:
    from pipeline import surface_lint

    assert surface_lint.main(["--tree", str(dist / "modelspec")]) == 0


def test_built_favicon_ico(dist: Path) -> None:
    ico = (dist / "modelspec" / "favicon.ico").read_bytes()
    assert ico[:6] == b"\x00\x00\x01\x00\x03\x00"
    for size in (16, 32, 48):
        assert (ROOT / "brand" / "2a" / "png" / f"modelspec-mark-{size}.png").read_bytes() in ico
    assert not (dist / "benchgraph" / "favicon.ico").exists()


def test_built_markdown_twins_and_alternate_links(dist: Path) -> None:
    ms = dist / "modelspec"
    assert (ms / "index.md").is_file()
    assert 'rel="alternate" type="text/markdown" href="/index.md"' in (ms / "index.html").read_text(encoding="utf-8")
    assert not (dist / "benchgraph" / "index.md").exists()

    models = sorted((ms / "m").glob("*/*/index.html"))[:8]
    assert models
    for html_path in models:
        md_path = html_path.with_name("index.md")
        assert md_path.is_file(), html_path
        html = html_path.read_text(encoding="utf-8")
        rel = "/" + html_path.parent.relative_to(ms).as_posix() + "/index.md"
        assert f'rel="alternate" type="text/markdown" href="{rel}"' in html
        assert "Null means not researched" in md_path.read_text(encoding="utf-8")

    providers = sorted((ms / "p").glob("*/index.html"))[:5]
    assert providers
    for html_path in providers:
        assert html_path.with_name("index.md").is_file()

    benches = sorted((ms / "b").glob("*/index.html"))[:8]
    assert benches
    for html_path in benches:
        md_path = html_path.with_name("index.md")
        assert md_path.is_file()
        html = html_path.read_text(encoding="utf-8")
        rel = "/" + html_path.parent.relative_to(ms).as_posix() + "/index.md"
        assert f'rel="alternate" type="text/markdown" href="{rel}"' in html
        assert f"https://modelspec.dev/b/{html_path.parent.name}/" in md_path.read_text(encoding="utf-8")


def test_built_api_catalog_rfc9727(dist: Path) -> None:
    path = dist / "modelspec" / ".well-known" / "api-catalog"
    assert path.is_file()
    catalog = json.loads(path.read_text(encoding="utf-8"))
    anchors = {row["anchor"] for row in catalog["linkset"]}
    assert ar.RANK_API in anchors
    assert ar.POLICY_API in anchors
    assert ar.MCP_ENDPOINT in anchors
    headers = (dist / "modelspec" / "_headers").read_text(encoding="utf-8")
    assert "application/linkset+json" in headers
    assert ar.RFC_9727_PROFILE in headers
    assert 'rel="api-catalog"' in headers
    assert (dist / "benchgraph" / ".well-known" / "api-catalog").exists() is False


def test_built_site_publishes_the_cli_pinned_snapshot_key_set(dist: Path) -> None:
    published = dist / "modelspec" / ".well-known" / "modelspec-snapshot-keys.json"

    assert published.read_bytes() == (ROOT / "decision" / "snapshot_keys.json").read_bytes()
    key_set = json.loads(published.read_text(encoding="utf-8"))
    assert key_set["format"] == "modelspec.snapshot-keys"
    assert key_set["version"] == 1
    assert isinstance(key_set["keys"], list)
    assert list(load_public_keys(published)) == [row["key_id"] for row in key_set["keys"]]
    assert not (dist / "benchgraph" / ".well-known" / published.name).exists()


def test_built_link_headers(dist: Path) -> None:
    ms = (dist / "modelspec" / "_headers").read_text(encoding="utf-8")
    assert 'rel="describedby"' in ms and "</llms.txt>" in ms
    assert 'rel="sitemap"' in ms and "</sitemap.xml>" in ms
    assert 'rel="service-desc"' in ms and "</openapi.yaml>" in ms
    assert "Referrer-Policy: strict-origin-when-cross-origin" in ms
    assert "Permissions-Policy:" in ms
    assert not (dist / "benchgraph" / "_headers").exists()


def test_built_auth_mcp_and_skills_are_modelspec_only(dist: Path) -> None:
    ms = dist / "modelspec"
    bg = dist / "benchgraph"
    auth = (ms / "auth.md").read_text(encoding="utf-8")
    assert ar.wrangler_vars(ROOT)["BILLING_ENABLED"] == "true"
    assert ar.wrangler_vars(ROOT)["ACCESS_ENFORCED"] == "true"
    assert "Billing is enabled" in auth
    assert "Billing is not live" not in auth
    assert "https://modelspec.dev/pricing/" in auth
    assert "Stripe hosts Checkout" in auth
    assert "claim your API key at the Checkout success link" in auth
    assert "503 billing_not_enabled" not in auth
    assert "## Billing and payments" in auth
    assert "Hosted API data tools need an API key" in auth
    assert "Turnstile-verified visit token" in auth
    assert "No key is required for the hosted API" not in auth
    assert "test_" in auth
    card = json.loads((ms / ".well-known" / "mcp.json").read_text(encoding="utf-8"))
    assert card["remotes"][0]["url"] == ar.MCP_ENDPOINT
    assert {t["name"] for t in card["tools"]} == set(ar.MCP_TOOLS)
    assert len(card["description"]) <= ar.MCP_DESCRIPTION_MAX
    assert re.fullmatch(ar.MCP_NAME_PATTERN, card["name"])
    index = json.loads((ms / ".well-known" / "agent-skills" / "index.json").read_text(encoding="utf-8"))
    skill = (ms / ".well-known" / "agent-skills" / "modelspec" / "SKILL.md").read_bytes()
    assert index["skills"][0]["digest"] == "sha256:" + hashlib.sha256(skill).hexdigest()
    assert (bg / "auth.md").exists() is False
    assert (bg / ".well-known" / "mcp.json").exists() is False
    assert (bg / ".well-known" / "agent-skills").exists() is False


def test_built_jsonld_dataset_and_per_page(dist: Path) -> None:
    model_html = next((dist / "modelspec" / "m").glob("*/*/index.html")).read_text(encoding="utf-8")
    assert '"@type": "SoftwareApplication"' in model_html
    assert "aggregateRating" not in model_html
    bench_html = next((dist / "modelspec" / "b").glob("*/index.html")).read_text(encoding="utf-8")
    assert '"@type": "Dataset"' in bench_html
    assert "https://modelspec.dev/b/" in bench_html
    assert "https://benchgraph.dev" not in bench_html


def test_the_built_tree_has_no_catalogue_digest(dist: Path) -> None:
    """MODEL-251: a frozen catalogue dump is not something engines should quote."""
    assert not (dist / "modelspec" / "llms-full.txt").exists()
    assert "llms-full.txt" not in (dist / "modelspec" / "llms.txt").read_text(encoding="utf-8")


def test_built_openapi_and_functions_uploaded_alongside(dist: Path) -> None:
    assert (dist / "modelspec" / "openapi.yaml").is_file()
    spec = (dist / "modelspec" / "openapi.yaml").read_text(encoding="utf-8")
    assert "\nopenapi:" in spec or spec.startswith("openapi:")
    assert (dist / "modelspec" / "functions" / "_middleware.js").is_file()
    assert (dist / "modelspec" / "_worker.js").is_file()
    worker = (dist / "modelspec" / "_worker.js").read_text(encoding="utf-8")
    assert "text/markdown" in worker
    routes = json.loads((dist / "modelspec" / "_routes.json").read_text(encoding="utf-8"))
    assert routes["version"] == 1
    assert "/api/*" in routes["exclude"]
    assert not (dist / "benchgraph" / "functions").exists()
    assert not (dist / "benchgraph" / "_worker.js").exists()


def test_built_file_count_under_pages_limit(dist: Path) -> None:
    count = sum(1 for path in (dist / "modelspec").rglob("*") if path.is_file())
    assert count < ar.PAGES_FILE_LIMIT, f"modelspec has {count} files"
    redirect_files = [path for path in (dist / "benchgraph").rglob("*") if path.is_file()]
    assert len(redirect_files) == 1
    assert redirect_files[0].name == "_redirects"


def test_built_404_still_has_no_canonical(dist: Path) -> None:
    html = (dist / "modelspec" / "404.html").read_text(encoding="utf-8")
    assert CANONICAL.search(html) is None
    assert "noindex" in html
    assert not (dist / "benchgraph" / "404.html").exists()


def test_built_pages_make_no_new_third_party_requests(dist: Path) -> None:
    hits: list[str] = []
    for html_path in dist.rglob("*.html"):
        text = html_path.read_text(encoding="utf-8", errors="replace")
        for match in REMOTE_RESOURCE.finditer(text):
            url = match.group(1) or match.group(2)
            if url.startswith(THIRD_PARTY_OK):
                continue
            if "schema.org" in url:
                continue
            hits.append(f"{html_path.relative_to(dist)}: {url}")
    assert hits == []



def test_auth_md_opens_with_the_auth_md_heading(tmp_path):
    """Agent Readiness looks for an `Auth.md` heading; without it the check
    reports the file as present but malformed."""
    from pathlib import Path

    from pipeline.agent_ready import auth_markdown
    root = Path(__file__).resolve().parents[1]
    assert auth_markdown(root).splitlines()[0] == "# Auth.md"


@pytest.mark.parametrize("document", ["auth", "llms", "skill"])
def test_published_auth_copy_requires_keys_for_machine_data(document: str) -> None:
    text = {
        "auth": ar.auth_markdown(ROOT),
        "llms": ar.modelspec_landing_markdown([], [], BUILD),
        "skill": ar.skill_markdown(),
    }[document]
    assert ("MCP data tools rank, policy_check, decide, compare_models, hardware_fit, vocab, model_info and "
            "list_use_cases require `Authorization: Bearer <key>`.") in text
    assert "Feedback stays keyless; it carries no model data." in text
    assert "Hosted API data tools need an API key" in text
    assert "free tier" not in text
    assert "Keyless API calls are still answered" not in text
    assert "with a paid API key" not in text
    assert "Requires a paid API key" not in text
    if document == "auth":
        data_tools = text.split("### Hosted API data tools (key required)")[1].split("### MCP")[0]
        assert "MCP" not in data_tools
        assert "has 9 tools" in text


def test_documented_mcp_tools_match_registered_tools() -> None:
    source = (ROOT / "mcp/src/server.ts").read_text()
    registered = re.findall(r'server\.registerTool\(\s*"([^"]+)"', source)
    assert set(ar.MCP_TOOLS) == set(registered)
    assert len(ar.MCP_TOOLS) == len(registered) == 9


@pytest.mark.parametrize('source,expected', [
    ('See [BEIR](beir.md).', 'See [BEIR](/b/beir/).'),
    ('[Spec](../docs/agentic-latency-benchmark.md)', '[Spec](https://github.com/turbobeest/modelspec/blob/main/docs/agentic-latency-benchmark.md)'),
    ('[Source](https://example.org/path?q=1&b=2)', '[Source](https://example.org/path?q=1&b=2)'),
    ('[Bad](javascript:bad)', 'Bad'),
    ('[Bad](data:text/plain,bad)', 'Bad'),
    ('[Bad](//example.org/path)', 'Bad'),
    ('[Bad](../../outside.md)', 'Bad'),
    ('`[BEIR](beir.md)`', '`[BEIR](beir.md)`'),
    ('`literal `` [BEIR](beir.md)`', '`literal `` [BEIR](beir.md)`'),
    ('``a `[BEIR](beir.md)` example``', '``a `[BEIR](beir.md)` example``'),
    (r'\[BEIR](beir.md)', r'\[BEIR](beir.md)'),
    ('**See** [BEIR](beir.md) or `[example](beir.md)`.', '**See** [BEIR](/b/beir/) or `[example](beir.md)`.'),
])
def test_benchmark_markdown_fact_destinations(source, expected):
    from pipeline.load import Catalogue
    bench = _bench('demo', contamination={'note': source})
    text = ar.benchmark_markdown(bench, Catalogue(as_of=date(2026, 9, 23)))
    assert f'- Contamination note: {expected}\n' in text


def test_built_benchmark_markdown_destinations_resolve(dist: Path) -> None:
    from urllib.parse import urljoin, urlsplit
    tree = dist / 'modelspec'
    pages = list((tree / 'b').glob('*/index.md'))
    assert pages
    missing = []
    for page in pages:
        origin = 'https://modelspec.dev/' + page.relative_to(tree).as_posix()
        for href in re.findall(r'(?<!!)\[[^\]]+\]\(([^)\s]+)\)', page.read_text()):
            target = urlsplit(urljoin(origin, href))
            if target.netloc == 'modelspec.dev':
                local = tree / target.path.lstrip('/')
                if not (local.is_file() or (local / 'index.html').is_file()):
                    missing.append((page.relative_to(tree).as_posix(), href))
    assert missing == []


def test_built_product_pages_have_complete_social_metadata(dist: Path) -> None:
    from pipeline.surface_lint import Page
    from urllib.parse import urlsplit
    tree = dist / "modelspec"
    paths = [tree / "index.html"]
    for family in ("about", "brand", "feedback", "method", "orchestrators", "pricing",
                   "decide/templates", "compare", "use-cases", "guides"):
        paths.extend((tree / family).rglob("*.html"))
    # MODEL-658: 3 fewer comparison pages after the normalisation-range change (131 to 128).
    assert len(paths) >= 128
    for path in paths:
        text = path.read_text()
        page = Page(text)
        for key in ("title", "type", "url", "image", "description"):
            assert page.meta.get("og:" + key), (path, key)
            assert text.count(f'property="og:{key}"') == 1, (path, key)
        canonical = re.search(r'<link rel="canonical" href="([^"]+)"', text)
        assert canonical, path
        assert page.meta["og:url"] == canonical[1], path
        assert page.meta["og:description"] == page.meta["description"], path
        assert page.meta["og:title"] in page.title, path
        if path.relative_to(tree).parts[0] in {"compare", "use-cases", "guides"}:
            assert (tree / urlsplit(page.meta["og:image"]).path.lstrip("/")).is_file(), path
    assert builder.missing_social_images(tree) == []
    assert builder.unresolved_social_images(tree) == set(builder.optional_social_image_baseline())


def test_built_model_heading_levels_are_sequential(dist: Path) -> None:
    tree = dist / "modelspec"
    pages = [tree / "models/index.html", *(tree / "m").rglob("index.html")]
    assert len(pages) > 504
    jumps = {}
    for page in pages:
        levels = [int(value) for value in re.findall(r"<h([1-6])\b", page.read_text())]
        skipped = [(a, b) for a, b in zip(levels, levels[1:]) if b > a + 1]
        if skipped:
            jumps[page.relative_to(tree).as_posix()] = skipped
    assert jumps == {}
