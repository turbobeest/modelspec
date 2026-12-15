"""Holding mode: the product pages dark, the data still up (Jamie, 2026-09-24).

    python -m pipeline.holding build --src dist --out dist-holding
    python -m pipeline.holding mode        # prints `live` or `holding`

`pipeline.build` always builds the real site. This module derives the modelspec
holding tree from it, and copies `dist/benchgraph` unchanged.
`.github/workflows/deploy-sites.yml` decides which tree goes to production:

* `SITE_MODE` holding (unset, empty, or anything but the exact string `live`):
  the real modelspec site goes to the Pages preview branch `internal`, for
  testing, and the modelspec holding tree goes to `main`, which serves
  modelspec.dev. benchgraph.dev gets the same `_redirects` file either way.
* `SITE_MODE=live`: the real modelspec site goes to production as well.
  benchgraph.dev still gets that same `_redirects` file.

A missing variable therefore fails closed: no merge can bring the old site back
by accident.

What the modelspec holding tree is, and why:

* **Copied, not rebuilt.** `/api/**`, `/legal/**` and `openapi.yaml` are copied
  byte for byte from the real build, so what DPF, the rank Worker and the MCP
  server read is exactly what the
  real site would publish. The legal pages stay reachable because Stripe's
  account review and past purchasers rely on them.
* **An allowlist.** Nothing else of the real build is kept but the landing
  assets, the fonts the legal pages load, the icon set (`pipeline.brand`),
  and the press and brand kit at /brand/ (`pipeline.brand_page`).
  A page added to the real site later is dark in holding mode unless this
  module names it.
* **A 404, not a redirect.** Every other path (model and benchmark pages, the
  wizard, the explorer, /pricing, llms.txt, the Markdown twins, .well-known)
  is absent, and Pages answers a missing path with `404.html`, which is the
  holding page. A `_redirects` splat on this host would also catch `/api/*`,
  because Pages applies redirects before it looks for a file.
* **No Pages Function.** No `_worker.js`, `functions/` or `_routes.json`, so no
  code runs in front of the files and nothing negotiates Markdown.
* **One indexable path.** `X-Robots-Tag: noindex` applies by default. The more
  specific `/` and `/index.html` rules detach it from the canonical landing
  page. The dark 404 keeps its robots meta tag. No response advertises llms.txt
  or a sitemap. robots.txt allows everything and names no sitemap.

benchgraph.dev (MODEL-126) is not a holding tree. `pipeline.build` publishes
one `_redirects` file there, and this module copies those bytes into
`dist-holding/benchgraph`. A holding page on that host would publish no
`/api/`, so `benchgraph.dev/api/*` would stop answering. The redirect sends
pages to modelspec.dev's holding 404, and `/api/*` to the `/api/**` this
module copies onto modelspec.dev.
"""

from __future__ import annotations

import argparse
import html
import os
import shutil
import sys
from pathlib import Path

from pipeline import (brand, brand_page, landing, landing_chrome, public_data, security_headers,
                      social_cards)

MODE_ENV = "SITE_MODE"
LIVE = "live"
HOLDING = "holding"

SITES = {"modelspec": "ModelSpec"}

#: What is copied from the real build, byte for byte. Directories whole.
#: modelspec only. benchgraph.dev is one redirect file, copied unchanged.
#: `feedback-assets` because the legal pages, copied byte for byte, carry the
#: Feedback control (MODEL-221); the /feedback/ page itself stays dark.
#: `brand` is the press and brand kit (MODEL-299): logo files and words about
#: the company, no product data, so it stays up while the product is dark.
KEEP_DIRS = {"modelspec": ("api", "legal", "fonts", landing.ASSET_DIR, "feedback-assets",
                           brand_page.PAGE_DIR)}
KEEP_FILES = ("openapi.yaml", *brand.FILES, social_cards.LANDING_IMAGE)
#: What this module writes itself.
WRITTEN = ("index.html", "404.html", "_headers", "robots.txt")

LINE = "{site} is in preparation. Check back soon."
OPERATOR = "Sparks & Sawdust LLC"
#: modelspec.dev only: benchgraph.dev has no legal pages of its own.
LEGAL_LINKS = (("Terms", "/legal/terms/"), ("Privacy", "/legal/privacy/"),
               ("Copyright", "/legal/dmca/"))

HEADERS = (
    "/*\n"
    "  X-Robots-Tag: noindex\n"
    "  X-Content-Type-Options: nosniff\n"
    "  Strict-Transport-Security: max-age=63072000; includeSubDomains; preload\n"
    "/\n"
    "  ! X-Robots-Tag\n"
    "/index.html\n"
    "  ! X-Robots-Tag\n"
    "/openapi.yaml\n"
    "  Content-Type: application/yaml\n"
    "/favicon.ico\n"
    "  Content-Type: image/x-icon\n"
)

ROBOTS = "User-agent: *\nAllow: /\n"

# Dark whatever the visitor's colour scheme, like every ModelSpec page (MODEL-213).
_STYLE = (
    ":root{color-scheme:dark;--bg:#0b1426;--fg:#eef2f7;--mute:#c7d1e0}\n"
    "body{margin:0;min-height:100vh;display:grid;grid-template-rows:auto 1fr;background:var(--bg);"
    "color:var(--fg);font:16px/1.5 system-ui,-apple-system,sans-serif}\n"
    "header{padding:16px 24px}"
    "main{max-width:32rem;justify-self:center;align-self:center;text-align:center;padding:0 16px 72px}"
    "h1{font-size:1.75rem;margin:0 0 .5rem}"
    "p{margin:.25rem 0;color:var(--mute)}a{color:inherit}.l{margin-top:2rem;font-size:.85rem}\n"
    + landing_chrome.LOCKUP_CSS
)


def resolve_mode(raw: str | None) -> str:
    """`live` only for the exact string `live`. Anything else is holding."""
    return LIVE if raw == LIVE else HOLDING


def dark_page(site: str) -> str:
    """The noindex 404 page: the name, one line, and the operator. No numbers."""
    line = LINE.format(site=site)
    footer = ""
    if site == SITES["modelspec"]:
        footer = '<p class="l">' + " · ".join(
            f'<a href="{href}">{label}</a>' for label, href in LEGAL_LINKS) + "</p>"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f'<meta name="robots" content="noindex"><title>{site}</title>\n'
        + brand.head_links() + brand.social_meta(site, description=line) +
        f"<style>{_STYLE}</style></head>\n"
        f"<body><header>{landing_chrome.lockup()}</header><main><h1>{site}</h1><p>{line}</p>{footer}"
        f'<p class="l">© {html.escape(OPERATOR)}</p></main></body></html>\n'
    )


def require_benchgraph_redirect(real: Path) -> None:
    """Fail unless `real` is the one `_redirects` file with the two rules.

    benchgraph.dev has no pages and no `/api/` of its own. Anything else in
    this directory means the build and the redirect contract have drifted.
    """
    if not real.is_dir():
        raise FileNotFoundError(f"{real} is missing; run pipeline.build first")
    entries = sorted(path.relative_to(real).as_posix() for path in real.rglob("*"))
    redirect = real / "_redirects"
    if entries != ["_redirects"] or not redirect.is_file():
        raise ValueError(f"{real} must be exactly _redirects, found {entries}")
    from pipeline.build import BENCHGRAPH_REDIRECTS
    text = redirect.read_text(encoding="utf-8")
    if text != BENCHGRAPH_REDIRECTS:
        raise ValueError(f"{redirect} is not the two benchgraph redirect rules")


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


def build(src: Path, out: Path) -> dict[str, list[str]]:
    """Write the modelspec holding tree under `out`, and copy the benchgraph redirect."""
    require_benchgraph_redirect(src / "benchgraph")
    if out.exists():
        shutil.rmtree(out)
    kept: dict[str, list[str]] = {}
    for name, site in SITES.items():
        real, tree = src / name, out / name
        if not (real / "index.html").is_file():
            raise FileNotFoundError(f"{real} is not a built site; run pipeline.build first")
        tree.mkdir(parents=True)
        kept[name] = []
        for rel in KEEP_DIRS[name]:
            if not (real / rel).is_dir():
                raise FileNotFoundError(f"{real / rel} is missing; it must stay published")
            shutil.copytree(real / rel, tree / rel)
            _make_writable(tree / rel)
            kept[name].append(rel + "/")
        for rel in KEEP_FILES:
            if (real / rel).is_file():
                shutil.copy2(real / rel, tree / rel)
                _make_writable(tree / rel)
                kept[name].append(rel)
        live_landing = real / "index.html"
        if not live_landing.is_file():
            raise FileNotFoundError(f"{live_landing} is missing; it must stay published")
        data = landing.extract_data(live_landing.read_text(encoding="utf-8"))
        landing.write(tree, data, variant="holding")
        (tree / "404.html").write_text(dark_page(site), encoding="utf-8")
        headers = HEADERS
        if public_data.enabled():
            headers = public_data.cache_headers(headers)
            (tree / "_redirects").write_text(public_data.REDIRECTS, encoding="utf-8")
        (tree / "_headers").write_text(security_headers.add_to(headers, tree), encoding="utf-8")
        (tree / "robots.txt").write_text(ROBOTS, encoding="utf-8")
    shutil.copytree(src / "benchgraph", out / "benchgraph")
    _make_writable(out / "benchgraph")
    return kept


def violations(tree: Path, name: str) -> list[str]:
    """What a holding tree must not contain. Empty means it is dark."""
    bad: list[str] = []
    brand_files = brand_page.published()
    for path in sorted(tree.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(tree).as_posix()
        top = rel.split("/", 1)[0]
        if "/" in rel:
            if top not in KEEP_DIRS[name]:
                bad.append(f"{rel}: outside the kept directories")
            elif (top == "api" and path.suffix != ".json"
                  and rel != "api/decision/snapshot.json.gz"
                  and not public_data.is_retained_snapshot(rel.removeprefix("api/"))):
                bad.append(f"{rel}: /api/ holds JSON only")
            elif top == "legal" and path.name != "index.html":
                bad.append(f"{rel}: /legal/ holds its pages only")
            elif top == "fonts" and path.suffix not in {".woff2", ".txt"}:
                bad.append(f"{rel}: /fonts/ holds faces and their licences only")
            elif top == brand_page.PAGE_DIR and rel not in brand_files:
                bad.append(f"{rel}: /brand/ holds its page, stylesheet, kit and zip only")
        elif (rel not in KEEP_FILES and rel not in WRITTEN
              and not (public_data.enabled() and rel == "_redirects")):
            bad.append(f"{rel}: not a holding file")
    index = (tree / "index.html").read_text(encoding="utf-8") if (tree / "index.html").is_file() else ""
    if ('<link rel="canonical" href="https://modelspec.dev/">' not in index
            or 'content="noindex"' in index):
        bad.append("index.html: missing, non-canonical, or noindex")
    not_found = (tree / "404.html").read_text(encoding="utf-8") if (tree / "404.html").is_file() else ""
    if 'content="noindex"' not in not_found:
        bad.append("404.html: missing, or not noindex")
    headers = (tree / "_headers").read_text(encoding="utf-8") if (tree / "_headers").is_file() else ""
    if ("X-Robots-Tag: noindex" not in headers or "Link:" in headers
            or "/\n  ! X-Robots-Tag" not in headers
            or "/index.html\n  ! X-Robots-Tag" not in headers):
        bad.append("_headers: must noindex everything except the landing root")
    if "Sitemap" in ((tree / "robots.txt").read_text(encoding="utf-8")
                     if (tree / "robots.txt").is_file() else "Sitemap"):
        bad.append("robots.txt: missing, or names a sitemap")
    return bad


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("build", help="derive the holding trees from a real build")
    make.add_argument("--src", default="dist", help="the real build (default: dist)")
    make.add_argument("--out", default="dist-holding", help="output (default: dist-holding)")
    sub.add_parser("mode", help=f"print the site mode that ${MODE_ENV} resolves to")
    args = parser.parse_args(argv)

    if args.command == "mode":
        print(resolve_mode(os.environ.get(MODE_ENV)))
        return 0
    src, out = Path(args.src).resolve(), Path(args.out).resolve()
    kept = build(src, out)
    for name in SITES:
        bad = violations(out / name, name)
        if bad:
            print(f"error: the {name} holding tree is not dark:", file=sys.stderr)
            for line in bad[:20]:
                print(f"  {line}", file=sys.stderr)
            return 2
    for name, items in kept.items():
        print(f"{name}: kept {', '.join(items)}; wrote {', '.join(WRITTEN)}")
    print("benchgraph: copied _redirects")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
