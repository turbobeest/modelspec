"""The live modelspec.dev tree: the decide composition production serves.

    python -m pipeline.live build --src dist-v1 --web web/dist --out dist

`pipeline.build` writes the full v1 tree, which `pipeline.holding` derives the
holding tree from. This module derives the live tree from the same build plus
the decide app (`web/dist`). `.github/workflows/deploy-sites.yml` deploys it to
the Pages preview branch `internal` always, and to production when
`SITE_MODE=live`.

**An allowlist.** A page the v1 build still generates (model, provider and
benchmark pages, the wizard) is absent here unless this module
names it, so it cannot reappear merely by being generated.

**Discovery is checked, not trusted.** This allowlist used to be `cp` lines in
the workflow. They left out llms.txt, llms-full.txt, index.md and auth.md, so
from the 2026-09-25 flip modelspec.dev answered 404 for all four while
llms.txt, the landing page's `rel="alternate"` link, the MCP card and the
agent skill all pointed at them (MODEL-214). `dead_links` now fails the build
when any file an agent is told to read, or any published page, names a
modelspec.dev path this tree does not publish, and `smoke` fetches each discovery file from the deployed
origin after every deploy.

    python -m pipeline.live smoke --origin https://modelspec.dev
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import os
import subprocess
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

from pipeline import (agent_ready, brand, entity, landing, landing_chrome, public_data, security_headers,
                      social_cards, structured_data, transport_retry)

BASE = "https://modelspec.dev"

#: Copied whole from the v1 build.
KEEP_DIRS = (
    "api", "legal", ".well-known", "about", "method", "orchestrators", landing.ASSET_DIR, "pricing",
    "pricing-assets", "fonts",
    # MODEL-221: the feedback page, and the control every page loads.
    "feedback", "feedback-assets",
    # MODEL-299: the press and brand kit.
    "brand", "use-cases", "compare", "guides",
)
#: Copied from the v1 build. The discovery files are what MODEL-214 restored.
KEEP_FILES = (
    "index.html", "openapi.yaml",
    "llms.txt", "index.md", "auth.md", "agents.md",
    *brand.FILES,
)
#: The public pages, in sitemap order.
PAGES = (
    "/", "/about/", "/method/", "/orchestrators/", "/decide/", "/decide/details/",
    "/m/", "/pricing/", "/feedback/", "/brand/",
    "/legal/terms/", "/legal/privacy/", "/legal/neutrality/", "/legal/dmca/",
    "/legal/tester-terms/",
)
#: Files an agent is pointed at. Every modelspec.dev link in them must resolve.
DISCOVERY = (
    "llms.txt", "index.md", "auth.md", "agents.md", "robots.txt", "sitemap.xml",
    ".well-known/api-catalog", ".well-known/mcp.json",
    ".well-known/agent-skills/index.json", ".well-known/agent-skills/modelspec/SKILL.md",
)

#: The v1 site's URLs. Each answered 404 with the decide app for a body until
#: these rules (MODEL-238). Never a rule on /api/*.
LEGACY = (
    "/downselect", "/models", "/providers", "/benchmarks",
    "/p/*", "/b/*",
)
#: Retired by MODEL-251: the 3D graph explorer and the catalogue digest.
#: Old links land on the home page and on llms.txt instead of a 404.
RETIRED = (
    "/graph  /  301\n",
    "/graph/  /  301\n",
    "/graph/*  /  301\n",
    "/llms-full.txt  /llms.txt  301\n",
)
#: Paths a clean agent guessed for the agent guide, each a 404 until MODEL-316.
GUIDE_ALIASES = ("/agents", "/docs", "/agent-guide")
REDIRECTS = "/d/*  /d/index.html  200\n/landing/  /  301\n" + "".join(
    f"{rule}{suffix}  /decide/  301\n"
    for rule in LEGACY
    for suffix in (("",) if rule.endswith("*") else ("", "/"))
) + "".join(RETIRED) + "".join(
    f"{alias}{suffix}  /agents.md  301\n" for alias in GUIDE_ALIASES for suffix in ("", "/")
)
#: The one robots.txt (MODEL-253): agent_ready's, with the Content-Signal line.
#: Until then this module wrote a plain copy last, and production served it.
ROBOTS = agent_ready.robots_txt(BASE)
REPO_ROOT = Path(__file__).resolve().parents[1]
#: What each public page is made from, for its sitemap <lastmod>: the date of the
#: last commit that touched any of these, not the build time. A build that
#: changes nothing must not make every page look fresh.
PAGE_SOURCES = {
    "/": ("pipeline/landing.py", "pipeline/landing_chrome.py", "pipeline/entity.py", "models"),
    "/about/": ("pipeline/about.py", "pipeline/entity.py", "api/worker/tiers.json"),
    "/method/": ("pipeline/method.py", "pipeline/entity.py"),
    "/orchestrators/": ("pipeline/orchestrators.py", "pipeline/landing_assets/orchestrators.css",
                        "registry/templates.yaml"),
    "/decide/": ("web/decide.html", "web/src/decide", "pipeline/live.py"),
    "/decide/details/": ("web/decide-details.html", "web/src/decide", "pipeline/live.py"),
    "/m/": ("web/dossier.html", "web/src/dossier", "pipeline/dossier.py", "pipeline/live.py"),
    "/pricing/": ("pipeline/pricing.py", "api/worker/tiers.json"),
    "/feedback/": ("pipeline/feedback_page.py",),
    "/brand/": ("pipeline/brand_page.py", "pipeline/brand.py", "pipeline/brand_assets", "brand"),
    "/legal/terms/": ("docs/legal/terms-of-service.md",),
    "/legal/privacy/": ("docs/legal/privacy.md",),
    "/legal/neutrality/": ("docs/legal/neutrality.md",),
    "/legal/dmca/": ("docs/legal/dmca.md",),
    "/legal/tester-terms/": ("docs/legal/friends-tester-terms.md",),
}
#: A page an answer engine can quote has a heading and real text without
#: running any JavaScript (MODEL-253).
MIN_WORDS = 80
#: Appended to the v1 build's `_headers` (site/holding/_headers), which carries
#: the discovery `Link` header and the content types of llms.txt, the Markdown
#: twins, the api-catalog and openapi.yaml.
HEADERS = (
    "/api/*\n"
    "  Access-Control-Allow-Origin: *\n"
    "/assets/*\n"
    "  Cache-Control: public, max-age=31536000, immutable\n"
    "/d/*\n"
    "  Cache-Control: no-store\n"
    "  ! Referrer-Policy\n"
    "  Referrer-Policy: no-referrer\n"
)

_LINK = re.compile(re.escape(BASE) + r"(/[^\s\"'<>)`\]]*)?")
#: A link on a published page, root-relative or absolute on BASE. `//host` is
#: not one. Prose that merely names a URL is not a link.
_HREF = re.compile(r'(?:href|src|content)="(?:' + re.escape(BASE) + r')?(/(?!/)[^"]*)"')
#: Written only by a build on main: the social cards need Chromium
#: (MODELSPEC_RENDER_SOCIAL_CARDS) and the decision snapshot needs the signing
#: keys. A pull request's tree lacks them. The workflow checks the cards exist
#: before it deploys, and the post-deploy smoke reads the snapshot.
MAIN_ONLY = (*(f"/{name}" for name in social_cards.all_card_filenames()), "/api/decision/")
BLOG_CARD = re.compile(r"/blog/[a-z0-9-]+/r[1-9][0-9]*/og-card\.png")


def lastmod(path: str, root: Path = REPO_ROOT, today: date | None = None) -> str:
    """The last commit date of the page's sources; the build date if git can't say."""
    sources = [s for s in PAGE_SOURCES[path] if (root / s).exists()]
    out = subprocess.run(["git", "log", "-1", "--format=%cs", "--", *sources], cwd=root,
                         capture_output=True, text=True, check=False)
    stamp = out.stdout.strip()
    return stamp if out.returncode == 0 and stamp else (today or date.today()).isoformat()


def blog_pages(tree: Path) -> tuple[str, ...]:
    """The static blog pages present in a built publication tree."""
    return tuple("/" + page.parent.relative_to(tree).as_posix() + "/"
                 for page in sorted((tree / "blog").rglob("index.html")))


def example_pages(tree: Path) -> tuple[str, ...]:
    """Worked examples and guides, including pages omitted from the sitemap."""
    return tuple("/" + page.parent.relative_to(tree).as_posix() + "/"
                 for directory in ("use-cases", "compare", "guides")
                 for page in sorted((tree / directory).rglob("index.html")))


def blog_sitemap_dates(tree: Path) -> dict[str, str]:
    """Keep the blog's source publication dates in the reduced sitemap."""
    pages = set(blog_pages(tree))
    if not pages:
        return {}
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    dates = {}
    for row in ET.parse(tree / "sitemap.xml").findall("s:url", namespace):
        url = row.findtext("s:loc", "", namespace)
        path = url.removeprefix(BASE)
        if url.startswith(BASE + "/blog/") and path in pages:
            dates[path] = row.findtext("s:lastmod", date.today().isoformat(), namespace)
    if pages != dates.keys():
        raise ValueError("every built blog page must have a source sitemap entry")
    return dates


def sitemap(dates: dict[str, str] | None = None, *,
            blog_dates: dict[str, str] | None = None,
            use_case_dates: dict[str, str] | None = None,
            comparison_dates: dict[str, str] | None = None,
            guide_dates: dict[str, str] | None = None) -> str:
    dates = dates if dates is not None else {path: lastmod(path) for path in PAGES}
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{BASE}{path}</loc><lastmod>{dates[path]}</lastmod></url>\n"
                  for path in PAGES)
        + "".join(f"  <url><loc>{BASE}{html.escape(path)}</loc>"
                  f"<lastmod>{html.escape(stamp)}</lastmod></url>\n"
                  for path, stamp in {**(blog_dates or {}), **(use_case_dates or {}),
                                      **(comparison_dates or {}), **(guide_dates or {})}.items())
        + "</urlset>\n"
    )


def dossier_capsule() -> str:
    """The Model Dossiers page's description before JavaScript loads."""
    e = lambda text: html.escape(text, quote=False)  # noqa: E731
    return (
        '<main class="capsule"><h1>ModelSpec Model Dossiers</h1>'
        f'<p>{e(entity.ONE_SENTENCE)}</p>'
        "<p>Each public dossier surfaces model specifications, multi-provider pricing "
        "and data-residency facts, adaptive benchmark plots re-plotted across listed "
        "models with available intervals and source links, and editorial nuance kept "
        "visually distinct from verified facts. When benchmark evidence cannot separate "
        "two models within their intervals, ModelSpec states the tie honestly rather "
        "than ranking on noise or defaulting to the lowest price.</p>"
        '<p>Dossiers and adaptive plots are live and open for humans to inspect and export. '
        'For workload-matched Analysis of Alternatives and programmatic API or MCP access, '
        'use <a href="/decide/">the decision board</a> or read '
        '<a href="/method/">the ModelSpec method</a> and '
        '<a href="/pricing/">API plans</a>.</p></main>'
    )


def decide_capsule() -> str:
    """The first-visit page's description before JavaScript loads."""
    e = lambda text: html.escape(text, quote=False)  # noqa: E731
    return (
        '<main class="capsule"><h1>Which AI model fits your job?</h1>'
        '<p>Pick a job. See your options and what each task costs.</p>'
        f'<p>{e(entity.ONE_SENTENCE)}</p>'
        "<p>Example: Everyday help. Pick a job if this isn't yours. Choose Everyday help, "
        "Coding, Writing, Long documents, High volume or Self-hosting, then choose whether to "
        "spend less, balance cost and quality, or make quality count most. Spend less still "
        "weighs quality. It is not the lowest price. Optional hard limits keep only confirmed "
        "matches. When the evidence cannot separate models, they are listed alphabetically, "
        "not ranked.</p>"
        '<p>ModelSpec is neutral: no referral fees, no paid placement. '
        '<a href="/decide/details/">See the full evidence</a> to inspect requirements, '
        'providers, task costs and dated sources. Prices are list API prices for the stated '
        'task size, not a chat subscription.</p>'
        '<p>The page needs JavaScript. Human lookup is free and rate-limited by the same '
        'human checks as the detailed board. An agent can ask this same question with an API '
        'key. See <a href="/pricing/">pricing</a>, <a href="/agents.md">agent docs</a> '
        'and <a href="/method/">how ModelSpec decides</a>.</p></main>'
    )


def details_capsule() -> str:
    """What /decide/details/ says before its JavaScript runs (MODEL-253).

    The board is a JavaScript app behind a human gate, so a crawler used to get
    an empty `<div id="root">`. This is the page's own description, in the
    page, for readers and retrievers alike; the app replaces it when it
    mounts. It holds no model data: answers stay on the board and the API.
    """
    e = lambda text: html.escape(text, quote=False)  # noqa: E731
    return (
        '<main class="capsule"><h1>Which AI model fits your job?</h1>'
        f"<p>{e(entity.ONE_SENTENCE)}</p>"
        "<p>The decision board puts every requirement in front of you. Mark each one "
        "<b>Must</b> (a hard gate: a model that fails it is excluded, with the reason), "
        "<b>Prefer</b> (a weight that orders the models that pass) or "
        "<b>Doesn't matter</b>. The board then shows which models qualify, which were "
        "screened out and why, what each costs per task, and how sure the evidence is. "
        "When the evidence can't separate two models, it says so instead of inventing a "
        "winner.</p>"
        "<p>The board is free for people and rate-limited by a human check; it runs in "
        "your browser and needs JavaScript. Agents and software use the hosted API "
        "(<code>POST https://api.modelspec.dev/v1/decide</code>) or the MCP server with "
        'an API key: see <a href="/pricing/">pricing</a> and <a href="/auth.md">API access</a>.</p>'
        f"<p>{e(entity.DISAMBIGUATION)} "
        '<a href="/method/">How ModelSpec decides</a>.</p></main>'
    )


_TAGS = re.compile(r"<[^>]+>")
_INVISIBLE = re.compile(r"<(script|style|noscript|svg|template)\b.*?</\1>", re.S | re.I)


def visible_words(page: str) -> int:
    """Words a reader sees in the page body with JavaScript off."""
    body = re.split(r"<body\b[^>]*>", page, maxsplit=1)[-1]
    return len(html.unescape(_TAGS.sub(" ", _INVISIBLE.sub(" ", body))).split())


def thin_pages(tree: Path) -> list[str]:
    """Each sitemap page that answers a crawler with no heading or too few words."""
    failed = []
    guide_paths = tuple(path for path in example_pages(tree) if path.startswith("/guides/"))
    for path in (*PAGES, *guide_paths):
        page = (tree / path.lstrip("/") / "index.html").read_text(encoding="utf-8")
        words = visible_words(page)
        if not re.search(r"<h1[\s>]", page):
            failed.append(f"{path}: no <h1> without JavaScript")
        if words < MIN_WORDS:
            failed.append(f"{path}: {words} words without JavaScript; need {MIN_WORDS}")
    return failed


def not_found() -> str:
    """The 404 page: noindex, no canonical, and the three ways back in."""
    from pipeline import holding
    links = "".join(f'<a href="{href}">{label}</a>' for href, label in
                    (("/", "Home"), ("/decide/", "Decide"), ("/method/", "Method")))
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        '<meta name="robots" content="noindex"><title>Page not found · ModelSpec</title>\n'
        + brand.head_links() +
        f"<style>{holding._STYLE}nav a{{margin:0 .75rem}}</style></head>\n"
        f"<body><header>{landing_chrome.lockup()}</header><main><h1>Page not found</h1>"
        f"<p>Nothing is published at this address.</p><nav>{links}</nav></main></body></html>\n"
    )


def blog_enabled() -> bool:
    """The `BLOG_ENABLED` repository variable, exactly "true" (MODEL-223).

    It is the publication switch for /blog/: unset, the live tree has no blog
    and /blog/ is the 404 page.
    """
    return os.environ.get("BLOG_ENABLED") == "true"


def _make_writable(root: Path) -> None:
    if root.is_dir():
        for current, _, files in os.walk(root):
            cur = Path(current)
            cur.chmod(cur.stat().st_mode | 0o200)
            for name in files:
                path = cur / name
                path.chmod(path.stat().st_mode | 0o200)
    elif root.is_file():
        root.chmod(root.stat().st_mode | 0o200)


def build(src: Path, web: Path, out: Path) -> None:
    """Write the live modelspec and benchgraph trees under `out`."""
    real = src / "modelspec"
    if out.exists():
        shutil.rmtree(out)
    tree = out / "modelspec"
    tree.mkdir(parents=True)
    for rel in KEEP_DIRS:
        shutil.copytree(real / rel, tree / rel)
        _make_writable(tree / rel)
    for rel in KEEP_FILES:
        shutil.copy2(real / rel, tree / rel)
        _make_writable(tree / rel)
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    source_urls = ET.parse(real / "sitemap.xml").findall("s:url", namespace)
    use_case_dates = {
        row.findtext("s:loc", "", namespace).removeprefix(BASE):
        row.findtext("s:lastmod", "", namespace)
        for row in source_urls
        if row.findtext("s:loc", "", namespace).startswith(BASE + "/use-cases/")
    }
    comparison_dates = {
        row.findtext("s:loc", "", namespace).removeprefix(BASE):
        row.findtext("s:lastmod", "", namespace)
        for row in source_urls
        if row.findtext("s:loc", "", namespace).startswith(BASE + "/compare/")
    }
    guide_dates = {
        row.findtext("s:loc", "", namespace).removeprefix(BASE):
        row.findtext("s:lastmod", "", namespace)
        for row in source_urls
        if row.findtext("s:loc", "", namespace).startswith(BASE + "/guides/")
    }
    blog_dates = {}
    if blog_enabled():
        # MODEL-677: with the switch on, /blog/ is published or the build
        # fails. It used to be skipped in silence, and production answered 404.
        if not (real / "blog/index.html").is_file():
            raise ValueError("BLOG_ENABLED is true, but the v1 build wrote no blog/index.html "
                             "to publish at /blog/")
        blog_dates = blog_sitemap_dates(real)
        shutil.copytree(real / "blog", tree / "blog")
        _make_writable(tree / "blog")
    # Rendered in CI only (MODELSPEC_RENDER_SOCIAL_CARDS); the workflow checks
    # every one is present before it deploys.
    for rel in social_cards.all_card_filenames():
        if (real / rel).is_file():
            shutil.copy2(real / rel, tree / rel)
            _make_writable(tree / rel)
    for entry, route, capsule in (
        ("decide.html", "decide", decide_capsule()),
        ("decide-details.html", "decide/details", details_capsule()),
        ("dossier.html", "m", dossier_capsule()),
    ):
        page = (web / entry).read_text(encoding="utf-8")
        if page.count('<div id="root"></div>') != 1:
            raise ValueError(f"web/dist/{entry} must hold exactly one empty <div id=\"root\">")
        destination = tree / route / "index.html"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            page.replace('<div id="root"></div>', f'<div id="root">{capsule}</div>'), encoding="utf-8")
    templates = real / "decide" / "templates"
    if templates.is_dir():
        shutil.copytree(templates, tree / "decide" / "templates")
        _make_writable(tree / "decide" / "templates")
    (tree / "d").mkdir()
    shutil.copy2(web / "decision.html", tree / "d" / "index.html")
    dossier_data = real / "m" / "dossier-data.json"
    if dossier_data.is_file():
        (tree / "m").mkdir(exist_ok=True)
        shutil.copy2(dossier_data, tree / "m" / "dossier-data.json")
        _make_writable(tree / "m" / "dossier-data.json")
    (tree / "404.html").write_text(not_found(), encoding="utf-8")
    shutil.copytree(web / "assets", tree / "assets",
                    ignore=shutil.ignore_patterns("main-*"))
    redirects = (public_data.REDIRECTS if public_data.enabled() else "") + REDIRECTS
    (tree / "_redirects").write_text(redirects, encoding="utf-8")
    if public_data.enabled():
        # MODEL-677: withdrawn data routes answer 410 Gone, not a 200 tombstone.
        public_data.write_gone(tree)
    (tree / "robots.txt").write_text(ROBOTS, encoding="utf-8")
    (tree / "sitemap.xml").write_text(
        sitemap(blog_dates=blog_dates, use_case_dates=use_case_dates,
                comparison_dates=comparison_dates, guide_dates=guide_dates), encoding="utf-8")
    if blog_dates:
        for page in tree.rglob("*.html"):
            if page.relative_to(tree).parts[0] == "legal":
                continue
            text = page.read_text(encoding="utf-8")

            def add_blog(match: re.Match[str]) -> str:
                nav = match.group(0)
                if 'href="/blog/"' in nav:
                    return nav
                link = '<a href="/blog/">Blog</a>'
                if '<div class="links">' in nav:
                    return nav.replace("</div>", link + "</div>", 1)
                return nav.replace("</nav>", link + "</nav>", 1)

            page.write_text(re.sub(r"<nav\b[^>]*>.*?</nav>", add_blog, text,
                                   count=1, flags=re.S), encoding="utf-8")
    from pipeline import blog_indexnow
    blog_indexnow.write_key(tree)
    structured_data.inject(tree)
    _write_per_model_dossier_shells(tree)
    headers = (real / "_headers").read_text(encoding="utf-8")
    headers = headers.rstrip("\n") + "\n" + HEADERS
    if public_data.enabled():
        headers = public_data.cache_headers(headers)
    (tree / "_headers").write_text(
        security_headers.add_to(headers, tree), encoding="utf-8")
    (out / "benchgraph").mkdir()
    shutil.copy2(src / "benchgraph" / "_redirects", out / "benchgraph" / "_redirects")
    _make_writable(out / "benchgraph" / "_redirects")


_SAFE_MODEL_ID = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _write_per_model_dossier_shells(tree: Path) -> int:
    """Emit static ``/m/<provider>/<slug>/index.html`` shells for Cloudflare Pages.

    Cloudflare Pages ignores ``200`` SPA rewrites in ``_redirects`` when a root
    ``404.html`` exists, so each listed model in ``m/dossier-data.json`` gets its
    own static shell carrying per-model ``<title>`` and ``<link rel="canonical">``.
    Unknown ``/m/<bogus>/`` paths then return a genuine HTTP 404.
    """
    data_path = tree / "m" / "dossier-data.json"
    shell_path = tree / "m" / "index.html"
    if not data_path.is_file() or not shell_path.is_file():
        return 0
    shell_html = shell_path.read_text(encoding="utf-8")
    payload = json.loads(data_path.read_text(encoding="utf-8"))
    written = 0
    for rec in payload.get("models", ()):
        mid = str(rec.get("id") or "")
        if not _SAFE_MODEL_ID.match(mid) or ".." in mid.split("/"):
            continue
        name = html.escape(str(rec.get("name") or mid), quote=False)
        page = shell_html.replace(
            "<title>Model Dossiers · ModelSpec</title>",
            f"<title>{name} Dossier · ModelSpec</title>",
            1,
        ).replace(
            '<link rel="canonical" href="https://modelspec.dev/m/" />',
            f'<link rel="canonical" href="https://modelspec.dev/m/{mid}/" />',
            1,
        )
        dest = tree / "m" / mid / "index.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(page, encoding="utf-8")
        written += 1
    return written


def resolves(tree: Path, path: str) -> bool:
    """Whether Pages serves `path` from `tree` as a file rather than the 404."""
    path = path.split("#", 1)[0].split("?", 1)[0] or "/"
    target = tree / path.lstrip("/")
    if path.endswith("/"):
        return (target / "index.html").is_file()
    return target.is_file() or (target / "index.html").is_file()


def dead_links(tree: Path) -> list[str]:
    """Each `file: path` where a discovery file or a published page names a
    modelspec.dev path `tree` lacks."""
    dead: list[str] = []
    for rel in DISCOVERY:
        doc = tree / rel
        if not doc.is_file():
            dead.append(f"{rel}: missing")
            continue
        text = doc.read_text(encoding="utf-8")
        paths = {m.group(1) or "/" for m in _LINK.finditer(text)}
        dead.extend(f"{rel}: {path}" for path in sorted(paths)
                    if "<" not in path and not resolves(tree, path.rstrip(".,;:")))
    headers = tree / "_headers"
    for path in re.findall(r"<(/[^>]*)>", headers.read_text(encoding="utf-8")
                           if headers.is_file() else ""):
        if not resolves(tree, path):
            dead.append(f"_headers: {path}")
    for page in (*PAGES, *blog_pages(tree), *example_pages(tree)):
        rel = page.lstrip("/") + "index.html"
        if not (tree / rel).is_file():
            dead.append(f"{rel}: missing")
            continue
        html = (tree / rel).read_text(encoding="utf-8")
        paths = {m.group(1) for m in _HREF.finditer(html)}
        dead.extend(f"{rel}: {path}" for path in sorted(paths)
                    if not resolves(tree, path)
                    and not (path.startswith(MAIN_ONLY)
                             and not path.startswith("/api/decision/snapshots/"))
                    and not BLOG_CARD.fullmatch(path))
    return dead


#: What the deployed origin must answer beyond 200. The api-catalog type and
#: the Link header were both lost once by a `_headers` that replaced the build's.
EXPECTED_TYPES = {"/.well-known/api-catalog": "application/linkset+json"}
EXPECTED_LINKS = ('rel="describedby"', 'rel="api-catalog"', 'rel="sitemap"')
#: Written only on main (MAIN_ONLY), so the build cannot check it; production can.
DEPLOYED_ONLY = ("/api/decision/vocabulary.json",)
CLIENT_AGENTS = (
    "Python-urllib/3.12", "python-requests/2.32.3", "node",
    "node-fetch/1.0 (+https://github.com/bitinn/node-fetch)",
    "Go-http-client/1.1", "Go-http-client/2.0",
)
SITE_CLIENT_PATHS = ("/agents.md", "/llms.txt", "/openapi.yaml", "/api/build.json")


def smoke(origin: str, fetch=None) -> list[str]:
    """Each way the deployed `origin` fails to serve discovery as built."""
    def get(url: str) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(url, headers={"User-Agent": "modelspec-smoke"})
        try:
            # MODEL-597: retried only when no HTTP response arrived.
            with transport_retry.open_with_retry(
                    lambda: urllib.request.urlopen(request, timeout=30),
                    urllib.parse.urlsplit(url).path or "/") as response:
                return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
        except urllib.error.HTTPError as error:
            return error.code, {}, b""
        except (OSError, http.client.HTTPException):
            # Reported as status 0, never as exception text in a public log.
            return 0, {}, b""

    fetch = fetch or get
    failed: list[str] = []
    deployed = () if os.environ.get("DATA_SPLIT_ENABLED") == "true" else DEPLOYED_ONLY
    # MODEL-677: a published blog is checked like any page.
    blog = ("/blog/",) if blog_enabled() else ()
    # A guide alias passes only by following its 301 to the guide.
    for path in (*(f"/{rel}" for rel in DISCOVERY), "/openapi.yaml", *PAGES, *deployed,
                 *blog, *GUIDE_ALIASES):
        status, headers, body = fetch(origin.rstrip("/") + path)
        if status != 200 or not body:
            failed.append(f"{path}: {status}")
            continue
        expected = EXPECTED_TYPES.get(path)
        if expected and not headers.get("content-type", "").startswith(expected):
            failed.append(f"{path}: Content-Type {headers.get('content-type')!r}, not {expected}")
        if path == "/":
            link = headers.get("link", "")
            failed.extend(f"/: Link header lacks {rel}" for rel in EXPECTED_LINKS if rel not in link)
    return failed


def crawler_probe(origin: str, fetch=None) -> list[str]:
    """Each (crawler, path) the deployed `origin` refuses (MODEL-253).

    A WAF rule that blocks "AI bots" as one group removes the search and fetch
    crawlers along with training ones, and answer engines then stop citing the
    site. This asks for every sitemap page and robots.txt as each named crawler.
    """
    def get(url: str, agent: str) -> int:
        request = urllib.request.Request(url, headers={"User-Agent": f"Mozilla/5.0 (compatible; {agent}; +https://modelspec.dev)"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code
        except (urllib.error.URLError, TimeoutError):
            return 0

    fetch = fetch or get
    agents = [agent for _, group in agent_ready.CRAWLERS for agent in group]
    return [f"{agent} {path}: {status}"
            for agent in agents for path in ("/robots.txt", *PAGES)
            if (status := fetch(origin.rstrip("/") + path, agent)) != 200]


def client_probe(api_origin: str, fetch=None, site_origin: str | None = None) -> list[str]:
    """Each HTTP client response that differs from curl (MODEL-317, MODEL-323)."""
    def send(method: str, url: str, agent: str, body: bytes | None) -> tuple[int, str]:
        headers = {"User-Agent": agent}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            return error.code, error.headers.get("Content-Type", "")
        except (urllib.error.URLError, TimeoutError):
            return 0, ""

    fetch = fetch or send
    failed: list[str] = []

    def probe(origin: str, method: str, path: str, body: bytes | None = None, *, site: bool = False) -> None:
        url = origin.rstrip("/") + path
        baseline_status, baseline_type = fetch(method, url, "curl/8.7.1", body)
        baseline_type = baseline_type.split(";", 1)[0].strip().lower()
        if site and baseline_status != 200:
            failed.append(f"curl/8.7.1 {method} {path}: {baseline_status} {baseline_type or '(no Content-Type)'}, "
                          "not a 200 response from the site")
        elif not site and (baseline_status == 0 or baseline_type != "application/json"):
            failed.append(f"curl/8.7.1 {method} {path}: {baseline_status} {baseline_type or '(no Content-Type)'}, "
                          "not a JSON answer from the Worker")
        for agent in CLIENT_AGENTS:
            status, content_type = fetch(method, url, agent, body)
            content_type = content_type.split(";", 1)[0].strip().lower()
            if (status, content_type) != (baseline_status, baseline_type):
                failed.append(f"{agent} {method} {path}: {status} {content_type}, "
                              f"curl got {baseline_status} {baseline_type}")

    probe(api_origin, "GET", "/v1/health")
    probe(api_origin, "POST", "/v1/decide", b"{}")
    if site_origin is not None:
        for path in SITE_CLIENT_PATHS:
            probe(site_origin, "GET", path, site=True)
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("build", help="derive the live trees from a real build")
    make.add_argument("--src", default="dist-v1", help="the real build (default: dist-v1)")
    make.add_argument("--web", default="web/dist", help="the decide app build (default: web/dist)")
    make.add_argument("--out", default="dist", help="output (default: dist)")
    check = sub.add_parser("smoke", help="fetch every discovery file from a deployed origin")
    check.add_argument("--origin", required=True, help="for example https://modelspec.dev")
    probe = sub.add_parser("crawler-probe", help="fetch every page as each named AI crawler")
    probe.add_argument("--origin", required=True, help="for example https://modelspec.dev")
    clients = sub.add_parser("client-probe", help="compare common HTTP clients with curl on the API and optional site")
    clients.add_argument("--origin", required=True, help="for example https://api.modelspec.dev")
    clients.add_argument("--site", help="also probe the site's agent files, for example https://modelspec.dev")
    args = parser.parse_args(argv)

    if args.command == "client-probe":
        failed = client_probe(args.origin, site_origin=args.site)
        origins = f"{args.origin} and {args.site}" if args.site else args.origin
        for line in failed:
            print(f"::error::{origins}: {line}", file=sys.stderr)
        if not failed:
            checks = "health, decide and the site agent files" if args.site else "health and decide"
            print(f"{origins}: every common HTTP client matches curl on {checks}")
        return 1 if failed else 0

    if args.command == "crawler-probe":
        refused = crawler_probe(args.origin)
        for line in refused:
            print(f"::error::{args.origin}: {line}", file=sys.stderr)
        if not refused:
            print(f"{args.origin}: every named crawler gets 200 on robots.txt and every sitemap page")
        return 1 if refused else 0

    if args.command == "smoke":
        failed = smoke(args.origin)
        for line in failed:
            print(f"::error::{args.origin}{line}", file=sys.stderr)
        if not failed:
            print(f"{args.origin}: every discovery file and page answers as built")
        return 1 if failed else 0

    out = Path(args.out).resolve()
    build(Path(args.src).resolve(), Path(args.web).resolve(), out)
    dead = dead_links(out / "modelspec")
    if dead:
        print(f"error: {len(dead)} discovery links do not resolve in the live tree:",
              file=sys.stderr)
        for line in dead[:20]:
            print(f"  {line}", file=sys.stderr)
        return 2
    thin = thin_pages(out / "modelspec")
    if thin:
        print("error: pages an answer engine can't read without JavaScript:", file=sys.stderr)
        for line in thin:
            print(f"  {line}", file=sys.stderr)
        return 3
    count = sum(1 for p in (out / "modelspec").rglob("*") if p.is_file())
    print(f"modelspec: {count} files; discovery links resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
