"""Render the export into static pages for modelspec.dev.

Design rules this module enforces, rather than leaves to the author:

* A benchmark's models-covered table is generated from the cards. It is never
  authored on the page.
* Nothing is presented as current unless the eligibility report says so. Pages
  outside the active set state their standing and why, in the spec's own terms.
* Every score shows its date and its attribution. A number without a date is
  worse than no number, because it invites a comparison that is not supported.
"""

from __future__ import annotations

from pipeline.public_data import enabled as private_serving

import html
import math
import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from decision.staleness import is_stale, label as stale_label
from decision.credit import credit_html, is_epoch_url, credit_text, EPOCH_CREDIT
from pipeline import landing_chrome
from pipeline.export import Build, build_day, models_reporting
from pipeline.load import Benchmark, Catalogue, Model
from schema.applicability import FIELD_RULES
from schema.card import applicability_block
from schema.suppliers import supplier_for
#: The evidence-basis vocabulary lives in the ranking engine. A page that spelled
#: its own labels out would drift from the CLI on the first edit.
from pipeline.ranking import _basis

#: Archivo and JetBrains Mono are served from this repo, not from a CDN.
#: MODEL-19 asks flatly for no runtime third-party dependency. A font that
#: fails to load degrades to a fallback face, so this is about the constraint,
#: not about breakage.
FONTS = ('<link rel="preload" href="/fonts/archivo-latin.woff2" as="font" type="font/woff2" crossorigin>'
         '<link rel="preload" href="/fonts/jetbrains-mono-latin.woff2" as="font" type="font/woff2" crossorigin>')

#: One file per subset covers every requested weight: both families are variable
#: fonts as served by Google Fonts.
FONT_FACES = """
@font-face{font-family:"Archivo";font-style:normal;font-weight:100 900;font-display:swap;
src:url(/fonts/archivo-latin.woff2) format("woff2");
unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,
U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"Archivo";font-style:normal;font-weight:100 900;font-display:swap;
src:url(/fonts/archivo-latin-ext.woff2) format("woff2");
unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329,
U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
@font-face{font-family:"JetBrains Mono";font-style:normal;font-weight:400 700;font-display:swap;
src:url(/fonts/jetbrains-mono-latin.woff2) format("woff2");
unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,
U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"JetBrains Mono";font-style:normal;font-weight:400 700;font-display:swap;
src:url(/fonts/jetbrains-mono-latin-ext.woff2) format("woff2");
unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329,
U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
"""

CSS = FONT_FACES + landing_chrome.LOCKUP_CSS + """
:root{--ground:#07080a;--surface:#0d1014;--raise:#13171d;--line:#1a1f26;--rule:#13171d;
--ink:#e6eaf0;--body:#c3cad4;--mute:#9aa4b2;--dim:#767f8d;
--good:#4ade80;--warn:#f5b342;--bad:#f87171;--off:#767f8d;--alias:#a78bfa;
--accent:#f5b342;--gutter:46px;
--seg-bench:#63c9d9;--seg-cap:#78b5a2;--seg-type:#f5b342;--seg-ctx:#8fa4d4;--seg-cost:#9aa5b6;
--sans:"Archivo",ui-sans-serif,system-ui,"Helvetica Neue",Arial,sans-serif;
--mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
*{box-sizing:border-box}
html{color-scheme:dark}
body{margin:0;background:var(--ground);color:var(--ink);
font-family:var(--mono);
font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none;border-bottom:1px solid var(--line)}
a:hover{border-bottom-color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.wrap{max-width:1220px;margin:0 auto;padding:0 24px}
nav{display:flex;align-items:center;justify-content:space-between;padding:16px 0;
border-bottom:1px solid var(--line);margin-bottom:26px;flex-wrap:wrap;gap:12px}
nav .lockup{font-family:var(--sans);color:var(--ink);border-bottom:0}
nav .links{display:flex;gap:20px;font-size:12px;letter-spacing:.06em;flex-wrap:wrap}
nav .links a{color:var(--dim);border-bottom:0;text-transform:uppercase}
nav .links a:hover{color:var(--accent)}
.sans,.card,.prose{font-family:var(--sans)}
h1{font-family:var(--sans);font-weight:700;
font-size:46px;line-height:1.05;letter-spacing:-.035em;margin:0 0 12px;overflow-wrap:break-word}
:where(.page) h2{font-family:var(--sans);font-weight:500;
font-size:13px;text-transform:uppercase;letter-spacing:.12em;color:var(--mute);
border-bottom:1px solid var(--line);padding-bottom:8px;margin:38px 0 14px;
position:relative;counter-increment:sec}
:where(.page) h2::before{content:counter(sec,decimal-leading-zero);position:absolute;
left:calc(-1 * var(--gutter));top:2px;width:var(--gutter);
font-family:var(--mono);font-size:10px;letter-spacing:.14em;
color:var(--dim);text-transform:uppercase}
h3{font-family:var(--sans);font-weight:700;
font-size:16px;letter-spacing:-.01em;margin:22px 0 6px}
p{font-family:var(--sans);font-size:16px;
line-height:1.65;color:var(--body);max-width:68ch;text-wrap:pretty;margin:0 0 12px;
overflow-wrap:break-word}
li{font-family:var(--sans);font-size:16px;
line-height:1.65;color:var(--body);overflow-wrap:break-word}
.page{counter-reset:sec;padding-left:var(--gutter)}
.lab{font-family:var(--mono);font-size:10px;letter-spacing:.14em;
color:var(--dim);text-transform:uppercase}
.lede{color:var(--body);font-size:16px}
.meta{color:var(--dim);font-size:12px;font-family:var(--mono);
max-width:none}
code,.mono{font-family:var(--mono);font-size:13px}
pre{margin:0 0 14px;padding:12px 14px;background:var(--surface);border:1px solid var(--line);
line-height:1.6;overflow-x:auto;-webkit-overflow-scrolling:touch}
table{width:100%;border-collapse:collapse;margin:8px 0 18px;font-size:13px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--rule);vertical-align:top;
overflow-wrap:break-word}
th{font-family:var(--mono);font-weight:400;font-size:10px;
letter-spacing:.14em;color:var(--dim);text-transform:uppercase;border-bottom:1px solid var(--line)}
td.num{text-align:right;font-family:var(--mono)}
td.grouphead{background:var(--surface);border-bottom:1px solid var(--line)}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.pill{display:inline-block;font-family:var(--mono);font-size:10px;
letter-spacing:.1em;text-transform:uppercase;padding:3px 9px;border:1px solid var(--line);
color:var(--mute);margin-right:6px}
.pill::before{margin-right:6px}
.pill.active{color:var(--good);border:1px solid var(--good);background:#102a1c}
.pill.active::before{content:"✓"}
.pill.unverified{color:var(--warn);border:1px solid var(--warn);background:none}
.pill.unverified::before{content:"!"}
.pill.alias{color:var(--alias);border:1px dashed var(--alias);background:none}
.pill.alias::before{content:"→"}
.pill.unassessed{color:var(--off);border:1px dotted var(--off);background:none}
.pill.unassessed::before{content:"?"}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}
.card{background:var(--surface);border:1px solid var(--line);padding:13px 15px}
.card a{border-bottom:0;font-weight:700;font-size:16px;color:var(--ink)}
.card a:hover{color:var(--accent)}
.card .sub{color:var(--dim);font-size:12px;margin-top:3px;
font-family:var(--mono)}
ul.cols{columns:3;column-gap:26px;padding-left:18px}
ul.cols li{font-size:14px}
footer{margin:56px 0 34px;padding-top:18px;border-top:1px solid var(--line)}
footer p{font-family:var(--mono);font-size:12px;color:var(--dim);
max-width:none;margin:0 0 6px}
.notice{border-left:3px solid var(--warn);padding:11px 15px;background:var(--surface);
margin:14px 0;font-size:15px;color:var(--body);max-width:68ch;
font-family:var(--sans)}
.notice.ok{border-left-color:var(--good)}
.notice.derived{border-left-color:var(--warn)}
.notice.derived::before{content:"Derived";font-family:var(--mono);
font-size:10px;letter-spacing:.14em;color:var(--warn);text-transform:uppercase;margin-right:12px}
.stats{display:grid;border-top:1px solid var(--line);border-bottom:1px solid var(--line);
margin:22px 0 30px}
.stats .cell{padding:16px 18px;min-width:0}
.stats .cell+.cell{border-left:1px solid var(--line)}
.stats .lab{display:block;margin-bottom:7px}
.stats .val{font-family:var(--sans);
font-size:20px;font-weight:700;letter-spacing:-.03em;overflow-wrap:break-word}
.stats .val.long{font-size:16px;font-weight:500}
.basis-verified{color:var(--good)}
.basis-unverified-legacy{color:var(--warn)}
.basis-mixed,.basis-partial-verified{color:var(--accent)}
.basis-none{color:var(--mute)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 4px}
.chain{display:flex;align-items:stretch;border:1px solid var(--line);background:var(--surface);
padding:18px 0;margin:0 0 24px}
.chain-col{flex:1 1 0;min-width:0;padding:0 18px;display:flex;flex-direction:column;gap:8px}
.chain-col+.chain-col{border-left:1px solid var(--line)}
.chain-col.self{justify-content:center}
.chain-card{border:1px solid var(--line);padding:10px 13px;font-size:15px;
font-family:var(--sans)}
.chain-card.self{border-color:var(--accent)}
.chain-card a{border-bottom:0;color:var(--ink);
font-family:var(--sans);font-size:15px}
.chain-card a:hover{color:var(--accent)}
.chain-card .lab{display:block;margin-top:4px;color:var(--accent)}
.chain-card.self .lab{color:var(--dim)}
.chain-name{font-family:var(--sans);font-size:15px;font-weight:700}
.bar{display:flex;align-items:center;gap:10px}
.bar .track{flex:0 0 150px;width:150px;height:8px;background:var(--raise)}
.bar .fill{display:block;height:8px;background:var(--accent)}
.bar .val{flex:0 0 auto;min-width:52px;text-align:right;
font-family:var(--mono)}
.bar.flex .track{flex:1 1 auto;width:auto}
.hw{display:flex;flex-direction:column}
.hw>.scroll{order:-1}
.showall{margin-top:12px}
.showall summary{display:inline-block;cursor:pointer;list-style:none;
font-family:var(--mono);font-size:11px;letter-spacing:.1em;
text-transform:uppercase;color:var(--accent);border:1px solid var(--line);padding:7px 14px}
.showall summary::-webkit-details-marker{display:none}
.showall summary:hover{border-color:var(--accent)}
.showall .when-open{display:none}
.showall[open] .when-open{display:inline}
.showall[open] .when-closed{display:none}
.showall+.scroll tr.more{display:none}
.showall[open]+.scroll tr.more{display:table-row}
.gaps{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
.gap{font-family:var(--mono);font-size:10px;letter-spacing:.14em;
text-transform:uppercase;border:1px dashed var(--line);color:var(--mute);padding:4px 11px}
.gap.na{border-style:solid;text-decoration:line-through}
.complete{display:flex;align-items:center;gap:14px;margin:0 0 14px;max-width:68ch}
.complete .track{flex:1 1 auto;height:6px;background:var(--raise)}
.complete .fill{display:block;height:6px;background:var(--accent)}
.stats.facts{grid-template-columns:repeat(auto-fill,minmax(200px,1fr));border-bottom:0;overflow:hidden}
.stats.facts .cell{border-bottom:1px solid var(--line);border-left:1px solid var(--line);margin-left:-1px}
.notes{border-top:1px solid var(--line);margin:0 0 18px}
.note{border-bottom:1px solid var(--line)}
.note summary{display:flex;gap:12px;align-items:baseline;padding:11px 0;cursor:pointer;list-style:none}
.note summary::-webkit-details-marker{display:none}
.note summary::before{content:"+";width:1ch;font-family:var(--mono);color:var(--accent)}
.note[open] summary::before{content:"−"}
.note summary .lab{color:var(--mute)}
.note summary:hover .lab{color:var(--accent)}
.note p{padding-left:calc(1ch + 12px);margin:0 0 14px}
.btn{display:inline-flex;align-items:center;gap:8px;padding:11px 18px;border:1px solid var(--line);
font-family:var(--mono);font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--ink)}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--ground);font-weight:700}
.btn.primary:hover{color:var(--ground);filter:brightness(1.1)}
.btns{display:flex;gap:10px;flex-wrap:wrap}
.evidence-chart{margin:16px 0 8px;border:1px solid var(--line);background:var(--surface);
padding:10px}
.evidence-chart svg,.benchmark-strip svg{display:block;width:100%;height:auto;overflow:visible}
.chart-axis{stroke:var(--dim);stroke-width:1}.chart-grid{stroke:var(--line);stroke-width:1}
.chart-label{fill:var(--mute);font-family:var(--mono);font-size:11px}
.chart-point,.strip-point{stroke:var(--ground);stroke-width:1.5}
.point-trigger:focus-visible .chart-point,.point-trigger:focus-visible .strip-point,
.point-pair:hover .chart-point,.point-pair:hover .strip-point{stroke:var(--ink);stroke-width:3}
.point-detail{display:none;pointer-events:none}
.point-pair:hover>.point-detail,.point-pair:focus-within>.point-detail,
.point-trigger:focus-visible~.point-detail,
.point-detail:target,.point-detail:hover{display:block;pointer-events:auto}
.point-detail rect{fill:var(--surface);stroke:var(--accent);stroke-width:1.5}
.point-detail text{fill:var(--ink);font-family:var(--mono);font-size:10px}
.point-detail .point-source-label{fill:var(--accent);text-decoration:underline}
.chart-credit{font-family:var(--mono);font-size:11px;color:var(--dim);max-width:none;
margin:7px 2px 0}
.chart-credit a{margin-right:8px}
.strip-groups{display:grid;gap:20px}.strip-group h3{margin:0 0 8px;color:var(--mute)}
.benchmark-strip{border-top:1px solid var(--line);padding:10px 0 4px}
.benchmark-strip h4{font-family:var(--sans);font-size:14px;margin:0 0 5px}
.benchmark-strip h4 a{color:var(--ink);border-bottom:0}
.benchmark-strip h4 a:hover{color:var(--accent)}
.benchmark-strip-chart{position:relative;aspect-ratio:760/43}
.benchmark-strip-asset,.benchmark-strip-focus{position:absolute;inset:0;display:block;width:100%;
height:100%;border:0}
.benchmark-strip-focus{pointer-events:none}
.strip-point.focus{stroke:var(--ink);stroke-width:3}
@media(max-width:800px){
.page{padding-left:0}
:where(.page) h2::before{position:static;display:block;width:auto;margin-bottom:6px}
h1{font-size:30px}
ul.cols{columns:1}
.grid{grid-template-columns:1fr}
.stats{grid-template-columns:1fr!important}
.stats .cell+.cell{border-left:0;border-top:1px solid var(--line)}
.stats.facts .cell+.cell{border-top:0}
.chain{flex-direction:column;gap:16px}
.chain-col+.chain-col{border-left:0;border-top:1px solid var(--line);padding-top:16px}
.bar .track{flex:0 0 90px;width:90px}
}
"""


def format_weight_size(gb: Any) -> str:
    """Render a stored weight size in GB for a model page. Display only.

    Values of 1 GB and above print to exactly two decimals ("3.62 GB"), the
    page format before MODEL-47. Values below 1 GB print in MB to three
    significant figures ("616 MB", "1.23 MB"), so a sub-10M-parameter model
    never reads as "0.0 GB" and a non-zero size never reads as "0 MB".
    """
    if gb is None:
        return ""
    try:
        value = float(gb)
    except (TypeError, ValueError):
        return f"{gb} GB"
    if abs(value) >= 1:
        return f"{value:.2f} GB"
    mb = value * 1000.0
    if mb == 0:
        return "0 MB"
    mb = float(f"{mb:.3g}")  # round first so 9.996 prints "10.0", not "10.00"
    decimals = max(0, 2 - math.floor(math.log10(abs(mb))))
    return f"{mb:.{decimals}f} MB"


def format_score(value: Any, unit: Any) -> str:
    """Render a score with its unit readably.

    The evidence records store units as words ("percent"), which must not be
    concatenated straight onto the number.
    """
    if value is None:
        return "\u2014"
    unit = (str(unit or "")).strip()
    if unit == "percent":
        return f"{value}%"
    return f"{value} {unit}".strip()


CHART_MIN_POINTS = 20
SOURCE_KINDS = ("benchmark_author", "independent_evaluator", "provider_self_report")
SERIES_COLOURS = ("#63c9d9", "#f5b342", "#a78bfa", "#4ade80", "#f87171",
                  "#8fa4d4", "#78b5a2", "#f59e0b", "#e879f9", "#94a3b8")


def _release_day(value: Any) -> date | None:
    """Parse the precision model cards disclose without inventing finer precision."""
    text = str(value or "").strip()
    try:
        if re.fullmatch(r"\d{4}", text):
            return date(int(text), 1, 1)
        if re.fullmatch(r"\d{4}-\d{2}", text):
            year, month = (int(part) for part in text.split("-"))
            return date(year, month, 1)
        return date.fromisoformat(text)
    except ValueError:
        return None


def _series_key(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("benchmark_version") or "version not stated"),
            str(row.get("configuration") or "configuration not stated"))


def _source_url(row: dict[str, Any]) -> str:
    url = str(row.get("source") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError(
            f"chart evidence for {row.get('model_id')!r} has no valid source_url"
        )
    return url


def _sourced_evidence(row: dict[str, Any]) -> bool:
    return row.get("attribution") == "verified" or (
        (row.get("citation") or {}).get("status") == "cited"
        and row.get("source_kind") in SOURCE_KINDS
    )


def _marker(kind: str, x: float, y: float, colour: str, css_class: str) -> str:
    attrs = f'class="{css_class} source-{esc(kind.replace("_", "-"))}" fill="{colour}"'
    if kind == "benchmark_author":
        return f'<circle {attrs} cx="{x:.1f}" cy="{y:.1f}" r="5"/>'
    if kind == "provider_self_report":
        return (f'<path {attrs} d="M{x:.1f},{y - 6:.1f} L{x + 6:.1f},{y:.1f} '
                f'L{x:.1f},{y + 6:.1f} L{x - 6:.1f},{y:.1f} Z"/>')
    return f'<rect {attrs} x="{x - 5:.1f}" y="{y - 5:.1f}" width="10" height="10"/>'


def _point_markup(row: dict[str, Any], marker: str, point_id: str, *,
                  panel_x: float, panel_y: float, panel_width: float,
                  panel_height: float) -> str:
    """A persistent no-JavaScript disclosure with a direct source link."""
    source = _source_url(row)
    name = row.get("display_name") or row.get("model_id")
    score = format_score(row.get("score"), row.get("unit"))
    evidence_date = row.get("as_of") or "unknown"
    date_type = row.get("date_type") or "date type not stated"
    configuration = row.get("configuration") or "not stated"
    version = row.get("benchmark_version") or "not stated"
    source_kind = str(row.get("source_kind") or "not stated").replace("_", " ")
    source_label = f"Source kind: {source_kind}"
    if row.get("citation"):
        source_label += " | Cited, not machine-verified"
    if is_epoch_url(source):
        source_label += f" | {EPOCH_CREDIT.rstrip('.')}"
    line_one = f"{name}: {score} | Evidence date: {evidence_date} ({date_type})"
    line_two = f"Configuration: {configuration} | Benchmark version: {version}"
    source_y = panel_y + panel_height - 7
    return (
        f'<g class="point-pair">'
        f'<a class="point-trigger" href="#{esc(point_id)}" '
        f'aria-describedby="{esc(point_id)}" '
        f'aria-label="Show evidence details for {esc(name)}">{marker}</a>'
        f'<g id="{esc(point_id)}" class="point-detail" role="tooltip">'
        f'<rect x="{panel_x:.1f}" y="{panel_y:.1f}" width="{panel_width:.1f}" '
        f'height="{panel_height:.1f}" rx="3"/>'
        f'<text x="{panel_x + 8:.1f}" y="{panel_y + 13:.1f}">{esc(line_one)}</text>'
        f'<text x="{panel_x + 8:.1f}" y="{panel_y + 27:.1f}">{esc(line_two)}</text>'
        f'<text x="{panel_x + 8:.1f}" y="{source_y:.1f}">{esc(source_label)}</text>'
        f'<a href="{esc(source)}" rel="nofollow noopener" aria-label="Open evidence source">'
        f'<text class="point-source-label" x="{panel_x + panel_width - 83:.1f}" '
        f'y="{source_y:.1f}">Open source</text></a>'
        f'</g></g>'
    )


def _credit_line(rows: list[dict[str, Any]]) -> str:
    sources: list[str] = []
    for row in rows:
        source = _source_url(row)
        if source not in sources:
            sources.append(source)
    links = "".join(
        f'<a href="{esc(source)}" rel="nofollow noopener">source {i}</a>'
        for i, source in enumerate(sources, 1)
    )
    credit = f' <span>{credit_html()}</span>' if any(is_epoch_url(u) for u in sources) else ""
    return f'<p class="chart-credit">Sources drawn: {links}{credit}</p>'


def benchmark_chart(bench: Benchmark, covered: list[dict[str, Any]]) -> str:
    """A build-time SVG of sourced evidence against model release date."""
    points: list[tuple[dict[str, Any], date]] = []
    undated = 0
    for row in covered:
        if not _sourced_evidence(row):
            continue
        released = _release_day(row.get("release_date"))
        if released is None or not isinstance(row.get("score"), (int, float)):
            undated += 1
            continue
        _source_url(row)
        points.append((row, released))
    if len(points) < CHART_MIN_POINTS:
        return ""

    width, height = 900, 360
    left, right, top, bottom = 70, 24, 24, 82
    plot_w, plot_h = width - left - right, height - top - bottom
    days = [released.toordinal() for _, released in points]
    scores = [float(row["score"]) for row, _ in points]
    day_min, day_max = min(days), max(days)
    score_min, score_max = min(scores), max(scores)
    if day_min == day_max:
        day_min -= 1
        day_max += 1
    if score_min == score_max:
        score_min -= 1.0
        score_max += 1.0
    score_pad = (score_max - score_min) * .06
    score_min -= score_pad
    score_max += score_pad

    def x(day: int) -> float:
        return left + (day - day_min) / (day_max - day_min) * plot_w

    def y(score: float) -> float:
        return top + (score_max - score) / (score_max - score_min) * plot_h

    grid: list[str] = []
    for i in range(5):
        value = score_min + (score_max - score_min) * i / 4
        yy = y(value)
        grid.append(
            f'<line class="chart-grid" x1="{left}" y1="{yy:.1f}" '
            f'x2="{width-right}" y2="{yy:.1f}"/>'
        )
        grid.append(
            f'<text class="chart-label" x="{left-9}" y="{yy+4:.1f}" '
            f'text-anchor="end">{value:.1f}</text>'
        )
    for ordinal, anchor in ((day_min, "start"), (day_max, "end")):
        xx = x(ordinal)
        grid.append(
            f'<text class="chart-label" x="{xx:.1f}" y="{height-bottom+22}" '
            f'text-anchor="{anchor}">{date.fromordinal(ordinal).isoformat()}</text>'
        )

    grouped: dict[tuple[str, str], list[tuple[dict[str, Any], date]]] = defaultdict(list)
    for row, released in points:
        grouped[_series_key(row)].append((row, released))
    marks: list[str] = []
    point_number = 0
    for index, key in enumerate(sorted(grouped)):
        colour = SERIES_COLOURS[index % len(SERIES_COLOURS)]
        series_marks = []
        for row, released in grouped[key]:
            point_number += 1
            kind = str(row.get("source_kind") or "")
            marker = _marker(kind, x(released.toordinal()), y(float(row["score"])), colour,
                             "chart-point")
            series_marks.append(_point_markup(
                row, marker, f"p{point_number}",
                panel_x=left + 4, panel_y=top + 4, panel_width=650, panel_height=52,
            ))
        marks.append("<g>" + "".join(series_marks) + "</g>")

    kinds = "● benchmark author · ■ independent evaluator · ◆ provider self report"
    svg = (f'<div class="evidence-chart" id="evidence-chart"><svg viewBox="0 0 {width} {height}" '
           f'role="img" aria-labelledby="chart-title-{esc(bench.benchmark_id)}">'
           f'<title id="chart-title-{esc(bench.benchmark_id)}">'
           f'{esc(bench.name)} evidence by model release date</title>'
           + "".join(grid)
           + f'<line class="chart-axis" x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}"/>'
           + f'<line class="chart-axis" x1="{left}" y1="{height-bottom}" '
           f'x2="{width-right}" y2="{height-bottom}"/>'
           + f'<text class="chart-label" x="16" y="{top + plot_h / 2:.1f}" '
           f'transform="rotate(-90 16 {top + plot_h / 2:.1f})" '
           f'text-anchor="middle">Score</text>'
           + f'<text class="chart-label" x="{left + plot_w / 2:.1f}" '
           f'y="{height-bottom+40}" text-anchor="middle">Model release date</text>'
           + "".join(marks)
           + f'<text class="chart-label" x="{left}" y="{height-24}">'
           f'{len(grouped)} version/configuration series; each tooltip names its series.</text>'
           + f'<text class="chart-label" x="{left}" y="{height-8}">Markers: {esc(kinds)}</text>'
           + "</svg>" + _credit_line([row for row, _ in points]) + "</div>")
    omitted = (f" {undated} sourced row{'s were' if undated != 1 else ' was'} not placed because "
               f"the model release date is unknown." if undated else "")
    return _section(
        "Evidence over time",
        svg,
        "Each point is sourced evidence. Position on the x axis is the model release date, "
        f"not the evidence date.{omitted}",
    )


def _benchmark_group(bench: Benchmark) -> str:
    """Derive subset headings from page metadata instead of a benchmark list."""
    if str(bench.front.get("page_kind") or "") != "subset" or ":" not in bench.name:
        return ""
    parent = bench.name.split(":", 1)[0].strip()
    summary = str(bench.front.get("summary") or "").lower()
    subcategory = str(bench.front.get("subcategory") or "").lower()
    if "language" in summary or "multilingual code" in subcategory:
        suffix = "languages"
    elif "subject" in f"{summary} {subcategory}":
        suffix = "subjects"
    else:
        suffix = "subsets"
    return f"{parent} {suffix}"


def _compact_marker_path(kind: str, x: float, y: float) -> str:
    """One path segment for a comparison point in a compact model strip."""
    if kind == "benchmark_author":
        return f"M{x - 4:.1f},{y:.1f}a4,4 0 1,0 8,0a4,4 0 1,0 -8,0"
    if kind == "provider_self_report":
        return f"M{x:.1f},{y - 5:.1f}l5,5l-5,5l-5,-5z"
    return f"M{x - 4:.1f},{y - 4:.1f}h8v8h-8z"


def _strip_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sourced = [row for row in rows if _sourced_evidence(row)
               and isinstance(row.get("score"), (int, float))]
    for row in sourced:
        _source_url(row)
    return sourced


def _strip_range(sourced: list[dict[str, Any]]) -> tuple[float, float]:
    scores = [float(row["score"]) for row in sourced]
    lo, hi = min(scores), max(scores)
    if lo == hi:
        return lo - 1.0, hi + 1.0
    return lo, hi


def benchmark_strip_asset(rows: list[dict[str, Any]]) -> str:
    """Shared comparison geometry and evidence disclosures for model pages."""
    sourced = _strip_rows(rows)
    if not sourced:
        return ""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in sourced:
        grouped[_series_key(row)].append(row)
    lo, hi = _strip_range(sourced)
    width = 760
    left, right = 12, 12

    def x(score: float) -> float:
        return left + (score - lo) / (hi - lo) * (width - left - right)

    geometry: list[str] = []
    interactions: list[str] = []
    point_number = 0
    for index, key in enumerate(sorted(grouped)):
        colour = SERIES_COLOURS[index % len(SERIES_COLOURS)]
        paths: dict[str, list[str]] = defaultdict(list)
        for row in grouped[key]:
            kind = str(row.get("source_kind") or "")
            xx = x(float(row["score"]))
            paths[kind].append(_compact_marker_path(kind, xx, 17))
            point_number += 1
            hit_target = (
                f'<circle class="strip-hit-target" cx="{xx:.1f}" cy="17" r="7"/>'
            )
            interactions.append(_point_markup(
                row, hit_target, f"p{point_number}",
                panel_x=0, panel_y=0, panel_width=width, panel_height=43,
            ))
        version, configuration = key
        marks = "".join(
            f'<path class="source-{esc(kind.replace("_", "-"))}" fill="{colour}" '
            f'stroke="#07080a" stroke-width="1" d="{"".join(parts)}"/>'
            for kind, parts in sorted(paths.items())
        )
        geometry.append(
            f'<g aria-label="Benchmark version: {esc(version)}; '
            f'configuration: {esc(configuration)}">{marks}</g>'
        )
    asset_css = (
        ".chart-grid{stroke:#2a3038;stroke-width:1}"
        ".chart-label{fill:#929aa6;font:11px ui-monospace,SFMono-Regular,monospace}"
        ".strip-hit-target{fill:transparent;stroke:transparent;cursor:pointer}"
        ".point-trigger:focus-visible .strip-hit-target,.point-pair:hover .strip-hit-target{"
        "fill:#f5f7fa;fill-opacity:.22;stroke:#f5f7fa;stroke-width:2}"
        ".point-detail{display:none;pointer-events:none}"
        ".point-pair:hover>.point-detail,.point-pair:focus-within>.point-detail,"
        ".point-trigger:focus-visible~.point-detail,.point-detail:target,.point-detail:hover{"
        "display:block;pointer-events:auto}"
        ".point-detail rect{fill:#14181f;stroke:#63c9d9;stroke-width:1.5}"
        ".point-detail text{fill:#eef2f7;font:10px ui-monospace,SFMono-Regular,monospace}"
        ".point-detail .point-source-label{fill:#63c9d9;text-decoration:underline}"
    )
    credit = (f"<desc>{esc(credit_text())}</desc>"
              if any(is_epoch_url(row.get("source")) for row in sourced) else "")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 43">'
        f'{credit}<style>{asset_css}</style>'
        f'<line class="chart-grid" x1="{left}" y1="17" x2="{width-right}" y2="17"/>'
        f'<text class="chart-label" x="{left}" y="39">{lo:g}</text>'
        f'<text class="chart-label" x="{width-right}" y="39" text-anchor="end">{hi:g}</text>'
        f'<g id="points">{"".join(geometry)}</g>'
        f'<g id="point-interactions">{"".join(interactions)}</g></svg>'
    )


def _strip_svg(rows: list[dict[str, Any]], model_id: str, benchmark_id: str) -> str:
    sourced = _strip_rows(rows)
    if not sourced:
        return ""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in sourced:
        grouped[_series_key(row)].append(row)
    lo, hi = _strip_range(sourced)
    width = 760
    left, right, height = 12, 12, 43

    def x(score: float) -> float:
        return left + (score - lo) / (hi - lo) * (width - left - right)

    focus_marks: list[str] = []
    for index, key in enumerate(sorted(grouped)):
        colour = SERIES_COLOURS[index % len(SERIES_COLOURS)]
        for row in grouped[key]:
            if row.get("model_id") != model_id:
                continue
            kind = str(row.get("source_kind") or "")
            xx = x(float(row["score"]))
            focus_marks.append(_marker(kind, xx, 17, colour, "strip-point focus"))
    asset = f"/assets/benchmark-strips/{esc(benchmark_id)}.svg"
    return (
        '<div class="benchmark-strip-chart">'
        f'<object class="benchmark-strip-asset" data="{asset}" type="image/svg+xml" '
        f'aria-label="Sourced evidence distribution for {esc(benchmark_id)}">'
        f'<a href="/b/{esc(benchmark_id)}/">Open benchmark evidence chart</a>'
        '</object>'
        f'<svg class="benchmark-strip-focus" viewBox="0 0 {width} {height}" '
        f'aria-hidden="true">{"".join(focus_marks)}</svg></div>'
    )


def model_benchmark_strips(model: Model, benchmarks: dict[str, Benchmark],
                           coverage: dict[str, list[dict[str, Any]]]) -> str:
    """Compact evidence distributions for every benchmark this model reports."""
    ids = {str(row.get("benchmark_id")) for row in model.evidence}
    entries: list[tuple[str, Benchmark, list[dict[str, Any]], str]] = []
    for benchmark_id in sorted(ids):
        bench = benchmarks.get(benchmark_id)
        rows = coverage.get(benchmark_id, [])
        if bench is None or not any(_sourced_evidence(row) for row in rows):
            continue
        entries.append((_benchmark_group(bench), bench, rows,
                        _strip_svg(rows, model.model_id, benchmark_id)))
    entries = [entry for entry in entries if entry[3]]
    if not entries:
        return ""

    groups: dict[str, list[tuple[Benchmark, list[dict[str, Any]], str]]] = defaultdict(list)
    for group, bench, rows, strip in entries:
        groups[group].append((bench, rows, strip))

    def sourced_model_count(rows: list[dict[str, Any]]) -> int:
        return len({row["model_id"] for row in rows
                    if _sourced_evidence(row)})

    ordered_groups = sorted(
        groups.items(),
        key=lambda item: max(sourced_model_count(rows) for _, rows, _ in item[1]),
        reverse=True,
    )
    blocks: list[str] = []
    for group, items in ordered_groups:
        items.sort(key=lambda item: (-sourced_model_count(item[1]), item[0].name.lower()))
        level = "h4" if group else "h3"
        strips = "".join(
            '<article class="benchmark-strip">'
            f'<{level}><a href="/b/{esc(bench.benchmark_id)}/">{esc(bench.name)}</a> '
            f'<span class="meta">{sourced_model_count(rows)} reporting models</span>'
            f'</{level}>{strip}</article>'
            for bench, rows, strip in items
        )
        heading = f'<h3>{esc(group)}</h3>' if group else ""
        blocks.append(f'<div class="strip-group">{heading}{strips}</div>')
    shown = epoch_credit_notice(urls=(row.get("source") for _, _, rows, _ in entries
                                      for row in rows if _sourced_evidence(row)))
    return _section(
        "Benchmark standing",
        f'<div class="strip-groups">{"".join(blocks)}</div>{shown}',
        "Every point is sourced evidence. This model is outlined. Select any point for its "
        "evidence date, type, configuration, and source.",
    )


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def epoch_credit_notice(*, urls: Iterable[Any]) -> str:
    """Epoch AI's CC BY 4.0 credit, once, where any of these source URLs is Epoch's (MODEL-508)."""
    if not any(is_epoch_url(url) for url in urls):
        return ""
    return f'<div class="notice ok credit">{credit_html()}</div>'


#: Where a static page (a landing, the wizard) takes the site's nav. The build
#: fills it from `site_nav`, so no page can carry a nav list of its own.
NAV_PLACEHOLDER = "<!-- site-nav -->"


def site_nav(nav_links: Iterable[tuple[str, str]]) -> str:
    links = "".join(f'<a href="{esc("/openapi.yaml" if private_serving() and h == "/api/index.json" else h)}">{esc(t)}</a>' for t, h in nav_links)
    return f'<nav>{landing_chrome.lockup()}<div class="links">{links}</div></nav>'


def shell(*, title: str, description: str, canonical: str | None, body: str, build: Build,
          site: str, nav_links: Iterable[tuple[str, str]], robots: str = "index, follow") -> str:
    canonical_link = (
        f'<link rel="canonical" href="{esc(canonical)}">\n' if canonical else ""
    )
    og_url = (
        f'<meta property="og:url" content="{esc(canonical)}">\n' if canonical else ""
    )
    # The legal pages (MODEL-70) live on modelspec.dev and cover both sites.
    legal = "" if site == "ModelSpec" else "https://modelspec.dev"
    links = landing_chrome.legal_footer_links(base=legal, neutrality_label="Neutrality")
    legal_footer = " &middot; ".join(links[:2])
    if len(links) > 2:
        legal_footer += " &middot;\n" + " &middot; ".join(links[2:])
    return f"""<!doctype html>
<html lang="en" data-site="{esc(site.lower())}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
{canonical_link}<meta name="robots" content="{esc(robots)}">
<meta name="theme-color" content="#07080a">
<meta property="og:type" content="website">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
{og_url}<meta name="generator" content="modelspec-pipeline {esc(build.commit[:12])}">
{FONTS}
<style>{CSS}</style></head>
<body><div class="wrap">
{site_nav(nav_links)}
<main class="page">
{body}
</main>
<footer>
<p>Built {esc(build.built_at)} from commit <span class="mono">{esc(build.commit[:12])}</span>.
Eligibility as of {esc(build.as_of.isoformat())}.</p>
<p><a href="https://github.com/turbobeest/modelspec">Source and data on GitHub</a> &middot;
Data <span class="mono">CC BY-SA</span>, code <span class="mono">MIT</span>.</p>
<p>{legal_footer}</p>
</footer></div></body></html>
"""


#: `.title()` turns aws_bedrock into "Aws Bedrock" and gpt4all into "Gpt4All".
#: Acronyms and brand casing have to be spelled out; anything absent falls back
#: to title case, which is right for the plain ones.
PROPER_NAMES = {
    "aws_bedrock": "AWS Bedrock", "azure_ai_foundry": "Azure AI Foundry",
    "google_vertex_ai": "Google Vertex AI", "nvidia_nim": "NVIDIA NIM",
    "ibm_watsonx": "IBM watsonx", "gpt4all": "GPT4All", "lm_studio": "LM Studio",
    "openrouter": "OpenRouter", "together_ai": "Together AI",
    "fireworks_ai": "Fireworks AI", "deepinfra": "DeepInfra",
    "huggingface": "Hugging Face", "sambanova": "SambaNova",
    "github_copilot": "GitHub Copilot", "chatgpt": "ChatGPT",
    "claude_ai": "Claude.ai", "grok_xai": "Grok (xAI)", "gemini_app": "Gemini",
    "deepseek": "DeepSeek", "ai21_labs": "AI21 Labs", "jan_ai": "Jan",
    "mlx_community": "MLX Community", "open_webui": "Open WebUI",
    "modelscope": "ModelScope", "kaggle_models": "Kaggle Models",
    "mistral_plateforme": "Mistral La Plateforme", "zhipu_glm": "Zhipu GLM",
    "qwen_alibaba": "Qwen (Alibaba)", "baidu_ernie": "Baidu ERNIE",
    "bytedance_doubao": "ByteDance Doubao", "tencent_hunyuan": "Tencent Hunyuan",
    "moonshot_kimi": "Moonshot Kimi", "zero_one_ai": "01.AI",
    "tii_falcon": "TII Falcon", "upstage_solar": "Upstage Solar",
    "samsung_gauss": "Samsung Gauss", "copilot_microsoft": "Microsoft Copilot",
    "meta_ai": "Meta AI", "snowflake_cortex": "Snowflake Cortex",
    "stability_ai": "Stability AI", "poe": "Poe", "raycast": "Raycast",
}


def proper_name(node_id: str, fallback: str = "") -> str:
    if node_id in PROPER_NAMES:
        return PROPER_NAMES[node_id]
    return fallback or node_id.replace("_", " ").title()


def human_count(value: Any) -> str:
    """8000000000 is unreadable; 8B is the number a person means."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return esc(value)
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if n >= limit:
            trimmed = f"{n / limit:.1f}".rstrip("0").rstrip(".")
            return f"{trimmed}{suffix}"
    return f"{n:,.0f}"


MS_NAV = [("Decide", "/decide/"), ("How we decide", "/method/"), ("Models", "/models/"), ("Providers", "/providers/"), ("Pricing", "/pricing/"), ("Benchmarks", "/benchmarks/"), ("API", "/api/index.json")]
#: For pages the live site publishes (the legal pages). MS_NAV also names the v1
#: catalogue pages, which neither site mode publishes (MODEL-214).
LIVE_NAV = [("Decide", "/decide/"), ("How we decide", "/method/"), ("Pricing", "/pricing/"), ("API", "/api/index.json")]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ── modelspec.dev ────────────────────────────────────────────────────────────

def _section(title: str, body: str, lede: str = "") -> str:
    """Render a section, or nothing at all.

    A section with no rows is omitted rather than rendered as an empty shell.
    Null in this schema means "not yet researched", and an empty table asserts
    the opposite — that we looked and there was nothing.
    """
    if not body:
        return ""
    return f"<h2>{esc(title)}</h2>" + (f'<p class="lede">{lede}</p>' if lede else "") + body


def _table(headers: list[str], rows: list[str]) -> str:
    if not rows:
        return ""
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    return ('<div class="scroll"><table><thead><tr>' + head +
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def looks_like_hf_repo(model_id: str) -> bool:
    """A Hub repo id is `org/name`. Card ids look the same, so this is not identity."""
    if model_id.count("/") != 1 or "://" in model_id or model_id.startswith("/"):
        return False
    org, name = model_id.split("/")
    return bool(org) and bool(name)


def model_anchor(model_id: str, name: str, pages: Collection[str] | None = None) -> str:
    """Link to a card page the build produces, never to a 404.

    Lineage fields store Hugging Face repo ids. Those are not card ids.
    `/m/{hf-id}/` is a page this pipeline does not emit.
    """
    label = esc(name)
    if pages is None or model_id in pages:
        return f'<a href="/m/{esc(model_id)}/">{label}</a>'
    if looks_like_hf_repo(model_id):
        return (
            f'<a href="https://huggingface.co/{esc(model_id)}" '
            f'rel="nofollow noopener">{label}</a>'
        )
    return label


def lineage_section(relations: Any, pages: Collection[str] | None = None,
                    display_name: str = "") -> str:
    """This model between what it came from and what came from it.

    The relation word is written lowercase and uppercased by `.lab`, so the
    markup keeps the word the graph actually stored.
    """
    if not (relations.ancestors or relations.descendants):
        return ""

    def card(entry: dict[str, Any], suffix: str) -> str:
        relation = str(entry.get("relation") or "").strip()
        label = (f'<span class="lab">{esc(relation)}{suffix}</span>' if relation else "")
        return ('<div class="chain-card">'
                + model_anchor(str(entry["id"]), str(entry["name"]), pages)
                + label + "</div>")

    columns = []
    if relations.ancestors:
        columns.append('<div class="chain-col"><span class="lab">Descended from</span>'
                       + "".join(card(e, " of") for e in relations.ancestors) + "</div>")
    columns.append(
        '<div class="chain-col self"><div class="chain-card self">'
        + (f'<span class="chain-name">{esc(display_name)}</span>' if display_name else "")
        + '<span class="lab">This model</span></div></div>')
    if relations.descendants:
        columns.append('<div class="chain-col"><span class="lab">Is the base of</span>'
                       + "".join(card(e, "") for e in relations.descendants) + "</div>")

    return _section("Lineage", '<div class="chain">' + "".join(columns) + "</div>")


def platforms_section(relations: Any) -> str:
    """Only render columns that carry data on at least one row.

    An always-empty column is the table equivalent of an empty section: it
    asserts we looked and found nothing, when in fact nobody has researched it.
    """
    entries = relations.platforms
    if not entries:
        return ""
    any_ids = any(e.get("model_id_on_platform") for e in entries)
    any_flags = any(e.get("fine_tuning") or e.get("gated") for e in entries)

    rows = []
    for entry in entries:
        cells = [f'<td>{esc(proper_name(str(entry["id"]), ""))}</td>']
        if any_ids:
            cells.append(f'<td class="mono">{esc(entry.get("model_id_on_platform") or "")}</td>')
        if any_flags:
            flags = []
            if entry.get("fine_tuning"):
                flags.append("fine-tuning")
            if entry.get("gated"):
                flags.append("gated")
            cells.append("<td>" + " ".join(
                '<span class="pill">' + esc(f) + "</span>" for f in flags) + "</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")

    headers = ["Platform"]
    if any_ids:
        headers.append("Id on that platform")
    if any_flags:
        headers.append("")
    return _section("Where it runs", _table(headers, rows),
                    "Taken from the card's availability section.")


def _decode_cell(value: Any) -> str:
    """'n/a' for a non-token model (or missing data), never blank or 0."""
    if value is None:
        return "n/a"
    return f"~{esc(value)}"


#: Biggest iron first. A class this pipeline has not seen sorts after all of
#: these rather than silently taking a position among them.
DEVICE_CLASS_ORDER = ("datacentre", "workstation", "consumer", "edge", "integrated")

#: Enough rows to see the shape of the curve. The rest are one click away.
HARDWARE_ROWS_SHOWN = 8


def _uniform(rows: list[dict[str, Any]], key: str) -> tuple[bool, Any]:
    """Whether every row carries the same value for `key`, and what that value is."""
    values = [r.get(key) for r in rows]
    first = values[0] if values else None
    return all(v == first for v in values), first


def _decode_bar(value: Any, peak: float) -> str:
    """The decode rate as a bar against the fastest device on this page."""
    width = 0.0
    if value is not None and peak > 0:
        width = max(0.0, min(100.0, float(value) / peak * 100.0))
    return ('<div class="bar"><span class="track">'
            f'<span class="fill" style="width:{width:.1f}%"></span></span>'
            f'<span class="val">{_decode_cell(value)}</span></div>')


def _hardware_groups(entries: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Rows by device class, or one unnamed group when any row cannot be placed.

    A partial grouping would have to invent a class for the rows it could not
    place, so one row without a class drops the whole table back to flat.
    """
    classes = [(e.get("device") or {}).get("device_class") for e in entries]
    if not all(classes):
        return [("", entries)]
    buckets: dict[str, list[dict[str, Any]]] = {}
    for entry, device_class in zip(entries, classes):
        buckets.setdefault(device_class, []).append(entry)
    rank = {name: i for i, name in enumerate(DEVICE_CLASS_ORDER)}
    return [(name, buckets[name])
            for name in sorted(buckets, key=lambda c: (rank.get(c, len(rank)), c))]


def hardware_section(relations: Any) -> str:
    entries = list(relations.hardware)
    if not entries:
        return ""

    # A value identical on every row is a fact about the model, not about the
    # devices, so it belongs in the sentence rather than repeated down a column.
    same_quant, quant = _uniform(entries, "quantization")
    same_weights, weights = _uniform(entries, "weights_gb")
    same_fastest_quant, fastest_quant = _uniform(entries, "fastest_quantization")

    hoisted = []
    if same_quant and quant is not None:
        hoisted.append(f'Every device here runs it at <span class="mono">{esc(quant)}</span>.')
    if same_weights and weights is not None:
        hoisted.append('The weights are <span class="mono">'
                       f'{esc(format_weight_size(weights))}</span> on all of them.')
    if same_fastest_quant and fastest_quant is not None:
        hoisted.append('The fastest quantisation that fits is <span class="mono">'
                       f'{esc(fastest_quant)}</span> everywhere.')
    lede = ("Ordered by predicted speed. Bandwidth sets decode rate; memory decides whether "
            "it runs at all." + ("" if not hoisted else " " + " ".join(hoisted)))

    headers = ["Device", "Memory", "Bandwidth"]
    if not same_quant:
        headers.append("Best quality")
    if not same_weights:
        headers.append("Weights")
    headers += ["tok/s", "Fastest"]
    if not same_fastest_quant:
        headers.append("Fastest at")

    peak = max((float(e["predicted_decode_tps"]) for e in entries
                if e.get("predicted_decode_tps") is not None), default=0.0)

    rows: list[str] = []
    shown = 0
    for name, group in _hardware_groups(entries):
        if name:
            more = ' class="more"' if shown >= HARDWARE_ROWS_SHOWN else ""
            plural = "s" if len(group) != 1 else ""
            rows.append(f'<tr{more}><td class="grouphead" colspan="{len(headers)}">'
                        f'<span class="lab">{esc(name)} &middot; {len(group)} '
                        f'device{plural}</span></td></tr>')
        for entry in group:
            device = entry.get("device") or {}
            cells = [f'<td>{esc(entry["name"])}</td>',
                     f'<td class="num">{esc(entry.get("device_memory_gb"))} GB</td>',
                     f'<td class="num">{esc(device.get("memory_bandwidth_gb_s"))} GB/s</td>']
            if not same_quant:
                cells.append(f'<td class="mono">{esc(entry.get("quantization") or "")}</td>')
            if not same_weights:
                cells.append('<td class="num">'
                             f'{esc(format_weight_size(entry.get("weights_gb")))}</td>')
            cells.append(f'<td>{_decode_bar(entry.get("predicted_decode_tps"), peak)}</td>')
            cells.append('<td class="num">'
                         f'{_decode_cell(entry.get("fastest_predicted_decode_tps"))}</td>')
            if not same_fastest_quant:
                cells.append('<td class="mono">'
                             f'{esc(entry.get("fastest_quantization") or "")}</td>')
            more = ' class="more"' if shown >= HARDWARE_ROWS_SHOWN else ""
            rows.append(f"<tr{more}>" + "".join(cells) + "</tr>")
            shown += 1

    control = ""
    if shown > HARDWARE_ROWS_SHOWN:
        control = ('<details class="showall"><summary>'
                   f'<span class="when-closed">Show all {shown} devices</span>'
                   '<span class="when-open">Show fewer</span></summary></details>')

    moe = any(e.get("moe_prediction_is_conservative") for e in relations.hardware)
    caveat = (" This is a mixture-of-experts model and no card carries active-parameter "
              "counts, so these predictions use total parameters and understate the real "
              "speed." if moe else "")
    note = ('<div class="notice derived">Every figure here is <strong>computed</strong>, not measured. '
            'Fit is weights at each quantisation against device memory, with a 25% allowance '
            'for the KV cache, activations and the OS. Decode rate is the memory-bandwidth '
            'roofline at 70% efficiency. Nobody has run this model on these devices.'
            + esc(caveat) + '</div>')
    # `.showall + .scroll` can only reach rows that follow the control, so the
    # control is emitted first and flex `order` puts it back under the table.
    return _section("What it fits on",
                    note + f'<div class="hw">{control}{_table(headers, rows)}</div>', lede)


def capability_chips(relations: Any) -> str:
    """The capability pills alone, for the page header."""
    return " ".join(
        f'<span class="pill">{esc(str(e["name"]))}'
        + (f' &middot; {esc(e["tier"])}' if e.get("tier") else "") + "</span>"
        for e in relations.capabilities)


def competitors_section(relations: Any, pages: Collection[str] | None = None) -> str:
    entries = relations.competitors[:12]
    if not entries:
        return ""

    def positive(entry: dict[str, Any]) -> float:
        try:
            return max(0.0, float(entry.get("overlap_score") or 0))
        except (TypeError, ValueError):
            return 0.0

    # A zero usually means neither card records capabilities, not that they share
    # none. An empty bar would state the second; drawing nothing states neither.
    cards = []
    for entry in entries:
        score = positive(entry)
        bar = ('<div class="bar flex"><span class="track"><span class="fill" '
               f'style="width:{min(100.0, score * 100.0):.1f}%"></span></span>'
               f'<span class="val">{esc(entry.get("overlap_score"))}</span></div>') if score else ""
        cards.append('<div class="card">'
                     + model_anchor(str(entry["id"]), str(entry["name"]), pages) + bar + "</div>")
    scored = any(positive(e) for e in entries)
    note = ('<div class="notice derived">Derived, not authored. Two models compete if they share a '
            'type, sit within 3x on parameters, and report at least one benchmark in common'
            + ('; the score is the overlap of their capability sets' if scored else '')
            + '. The shared-benchmark test rests on card scores that carry one date per card '
            'and no per-score source.</div>')
    return _section("What competes with it",
                    note + f'<div class="grid">{"".join(cards)}</div>')


def _stale_note(rec: dict[str, Any], today: date | None) -> str:
    """The stale label beside a verified record's date; cited rows are not verified."""
    if today is None or not rec.get("verified_at") or not is_stale(rec["verified_at"], None, today):
        return ""
    return f' <span class="pill unverified">{esc(stale_label(rec["verified_at"]))}</span>'


def evidence_section(model: Model, today: date | None = None) -> str:
    """Per-score evidence: the reviewed kind, with a source and a date each."""
    block = model.front.get("benchmarks") or {}
    records = block.get("evidence") if isinstance(block, dict) else None
    if not records:
        return ""
    cited = model.cited_evidence
    rows = []
    for rec in records:
        kind = str(rec.get("source_kind") or "")
        score = esc(format_score(rec.get("score"), rec.get("unit")))
        # The key means the source lists the model without a measured value: an
        # empty cell, or a value the site estimated. The score above stays the
        # last measured one.
        if rec.get("not_published_since") not in (None, ""):
            last_seen = rec.get("observed_at") or rec.get("evidence_date")
            score += f" no longer published by the source; last seen {esc(last_seen)}"
        rows.append(
            f'<tr><td>{esc(rec.get("benchmark_id"))}</td>'
            f'<td>{esc(rec.get("model_id_as_evaluated"))}</td>'
            f'<td class="num">{score}</td>'
            f'<td>{esc(rec.get("evidence_date"))} '
            f'<span class="pill">{esc(rec.get("date_type"))}</span>{_stale_note(rec, today)}</td>'
            f'<td><span class="pill">{esc(kind.replace("_", " "))}</span>'
            + (' <span class="pill">Cited, not machine-verified</span>' if rec in cited else '')
            + '</td>'
            f'<td><a href="{esc(rec.get("source_url"))}" rel="nofollow noopener">source</a></td></tr>')
    note = ('<div class="notice">Rows labelled cited retain their source reference without a page copy. '
            'They are not machine-verified.</div>') if cited else ('<div class="notice ok">Each row was checked against its source by a reviewer, '
            'and carries the model identifier as actually evaluated — which is not always the '
            'same as this card\'s.</div>')
    note += epoch_credit_notice(urls=(rec.get("source_url") for rec in records))
    return _section("Benchmark evidence" if cited else "Verified benchmark evidence",
                    note + _table(["Benchmark", "Evaluated as", "Score", "Evidence date",
                                   "Source kind", ""], rows))


def cited_facts_section(model: Model) -> str:
    if not model.cited_facts:
        return ""
    rows = []
    for fact in model.cited_facts:
        for source in fact["citation"]["sources"]:
            rows.append(
                f'<tr><td>{esc(fact["facet"])}</td><td>{esc(fact.get("value"))}</td>'
                f'<td>{_safe_link(source["url"], "source")}</td>'
                f'<td>{esc(source.get("retrieved_at") or "Fetch date not recorded")}</td>'
                f'<td class="mono">{esc(source["snapshot_ref"])}</td></tr>')
    return _section("Cited, not machine-verified", '<p>These facts retain a source URL and '
                    'content hash. No page copy is retained for machine verification.</p>'
                    + _table(["Fact", "Value", "Source", "Fetched", "Content hash"], rows))


GUIDE_SECTIONS = (
    ("prompt_shape", "Prompt shape"),
    ("system_message", "System message"),
    ("reasoning_and_tools", "Reasoning and tools"),
    ("formatting", "Formatting"),
    ("failure_modes", "Failure modes"),
    ("retry_advice", "Retry advice"),
)


def authoring_guide_section(front: dict[str, Any]) -> str:
    """The card's dated, sourced authoring guide, or nothing when it has none.

    Styling reuses existing classes so unguided pages stay byte-identical:
    ``current`` wears the ``active`` pill, ``stale`` the ``unverified`` pill
    plus a ``notice``.
    """
    guide = front.get("authoring_guide")
    if not isinstance(guide, dict):
        return ""
    applies = guide.get("applies_to") if isinstance(guide.get("applies_to"), dict) else {}
    status = str(guide.get("status") or "")
    stale = status == "stale"
    pill = "unverified" if stale else "active"
    header = (f'<p><span class="pill {pill}">{esc(status or "unknown")}</span> '
              f'reviewed {esc(guide.get("as_of"))} &middot; applies to '
              f'<span class="mono">{esc(applies.get("version"))}</span></p>')
    if stale:
        header += ('<div class="notice">This guide was written for an earlier version '
                   'and needs re-review.</div>')
    sections = guide.get("sections") if isinstance(guide.get("sections"), dict) else {}
    parts = []
    for key, label in GUIDE_SECTIONS:
        claims = sections.get(key) or []
        items = []
        for claim in claims:
            if not isinstance(claim, dict):
                continue
            sources = [
                f'{_safe_link(s.get("url"), s.get("title"))} '
                f'<small>{esc(s.get("accessed"))} &middot; {esc(s.get("kind"))}</small>'
                for s in (claim.get("sources") or []) if isinstance(s, dict)]
            items.append(f'<li>{esc(claim.get("text"))}'
                         + (f'<br><small>Sources:</small> {"; ".join(sources)}' if sources else "")
                         + "</li>")
        if items:
            parts.append(f"<h3>{esc(label)}</h3><ul>{''.join(items)}</ul>")
    return _section("Authoring guide", header + "".join(parts),
                    "How to prompt this model, per its provider's guidance. Every claim is sourced and dated.")


def _dig(front: Any, *keys: str) -> Any:
    """Nested lookup that survives a missing or non-dict intermediate."""
    node = front
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


#: Per-token prices only. The per-million and per-hour fields answer a different
#: question and their presence would not mean this model's tokens are priced.
COST_PER_TOKEN_FIELDS = ("input", "output", "reasoning", "cache_read", "cache_write",
                         "batch_input", "batch_output")


def _has_token_price(front: Any) -> bool:
    cost = _dig(front, "cost")
    return isinstance(cost, dict) and any(
        cost.get(field) is not None for field in COST_PER_TOKEN_FIELDS)


#: Every fact this page knows how to show, and how to tell whether the card has
#: it. A registry rather than a run of conditionals, because the footer's whole
#: claim is that the list is complete and the same one every page is measured
#: against. `open_weights` is false-is-present: a card that says "closed" has
#: been researched.
PageFact = Callable[[dict[str, Any], Any, Any], bool]

PAGE_FACTS: tuple[tuple[str, PageFact], ...] = (
    ("Parameters", lambda f, r, m: _dig(f, "architecture", "total_parameters") is not None),
    ("Release date", lambda f, r, m: bool(f.get("release_date"))),
    ("Last updated", lambda f, r, m: bool(f.get("last_updated"))),
    ("Family", lambda f, r, m: bool(f.get("family"))),
    ("Status", lambda f, r, m: bool(f.get("status"))),
    ("Open weights", lambda f, r, m: _dig(f, "licensing", "open_weights") is not None),
    ("Licence", lambda f, r, m: bool(_dig(f, "licensing", "license_type"))),
    ("Context window", lambda f, r, m: _dig(f, "modalities", "text", "context_window") is not None),
    ("Pricing", lambda f, r, m: _has_token_price(f)),
    ("Training cutoff", lambda f, r, m: bool(_dig(f, "lineage", "training_data_cutoff"))),
    ("Lineage", lambda f, r, m: r is not None and bool(r.ancestors or r.descendants)),
    ("Capabilities", lambda f, r, m: r is not None and bool(r.capabilities)),
    ("Platform availability", lambda f, r, m: r is not None and bool(r.platforms)),
    ("Hardware fit", lambda f, r, m: r is not None and bool(r.hardware)),
    ("Benchmark scores", lambda f, r, m: bool(m)),
)


#: The schema path behind a page fact, where one exists. A fact whose path a
#: card's *class* cannot answer is not a gap on that page (MODEL-97): a
#: time-series forecaster has no text context window to research, and listing
#: one under "Not yet researched" invites work that can never be done.
PAGE_FACT_PATHS: dict[str, str] = {
    "Context window": "modalities.text.context_window",
    # The chips come from the `capabilities` block, which `__applicable_model_types__`
    # already gates to the generative classes. Without this line the first
    # `decision-model` page asked for coding, reasoning and agent tiers that its
    # class cannot have, and counted their absence against it (MODEL-101).
    "Capabilities": "capabilities",
}


def _class_inapplicable(front: dict[str, Any]) -> frozenset[str]:
    """Dotted paths this card's class cannot answer. Derived, never authored.

    A path the card actually answers is dropped: the card outranks the table,
    so a page never tells a reader that a figure printed above it does not
    apply (`schema.card.applicability_block`).
    """
    if not isinstance(front, dict):
        return frozenset()
    return frozenset(applicability_block(
        front.get("model_type"), front.get("model_subtypes") or (),
        card=front)["not_applicable"])


def _is_inapplicable(path: str, paths: frozenset[str]) -> bool:
    """True when the path, or a subtree containing it, is inapplicable."""
    return any(path == p or path.startswith(f"{p}.") for p in paths)


def not_applicable_section(front: dict[str, Any]) -> str:
    """Name what this class of model cannot be asked, so a null is not a gap.

    Derived from `model_type` alone (`schema/applicability.py`), so it cannot
    contradict the card. Only fields a reader might otherwise mistake for
    missing research are listed; whole sections that never render are left to
    the JSON, where a machine reads them.
    """
    paths = _class_inapplicable(front)
    if not paths:
        return ""
    labels = [rule.label for rule in FIELD_RULES if rule.path in paths]
    labels += [label for label, path in PAGE_FACT_PATHS.items()
               if _is_inapplicable(path, paths)]
    if not labels:
        return ""
    chips = "".join(f'<span class="gap na">{esc(label)}</span>'
                    for label in sorted(set(labels)))
    return _section(
        "Not applicable to this class", f'<div class="gaps">{chips}</div>',
        f'This card\'s class is {esc(str(front.get("model_type")))}. These questions have no '
        "answer for that class of model, so they are blank here and are not counted as gaps. That is "
        "a different claim from “not yet researched” below, and the published JSON "
        "keeps the two apart.")


#: What an empty score table means, said once rather than left to inference.
#: Every card with no scores ranks the same way — `_benchmark_evidence()` needs
#: `coverage >= floor` and at least `MIN_BENCHMARK_COUNT` scores, and an empty
#: set clears neither — so the page can state the outcome rather than leave a
#: reader guessing whether the model failed or was never measured (MODEL-101).
NO_SCORES = (
    '<p class="lede">This card reports no benchmark scores yet, so the ranker returns it '
    '<strong>unranked</strong>, with the reason '
    '<span class="mono">insufficient_benchmark_evidence</span> and a null score. That is the '
    'correct answer and not a fault on the page: unranked means there is no evidence to rank '
    'on, which is a different claim from ranking last.</p>'
)


def supplier_disclosure(front: dict[str, Any]) -> str:
    """Say, on the page, that we buy from the organisation the page documents.

    Derived from the card's `provider` against `schema/suppliers.py`, never
    authored per card, so a second TypeSafe card cannot ship without it and the
    wording cannot drift between two cards about the same relationship.

    It sits above the figures rather than below them, because a reader deciding
    whether to trust the figures needs it before reading them (MODEL-101).
    """
    supplier = supplier_for((front or {}).get("provider"))
    if supplier is None:
        return ""
    return (f'<div class="notice"><strong>Disclosure.</strong> {esc(supplier.relationship)} '
            f"{esc(supplier.rule)} Buying from a vendor earns it nothing in a ranking: see the "
            f'<a href="/legal/neutrality/">neutrality commitment</a>.</div>')


def unresearched_section(front: dict[str, Any], relations: Any, scores: Any) -> str:
    """Name the gaps once, with the page's own denominator.

    `ModelCard.card_completeness` is not used here. Measured across all 1,339
    cards it spans 10.0%-21.3%, so it separates nothing, and it costs 20s per
    build. What a reader wants is which of the things this page could show are
    missing.

    A fact this card's class cannot answer is neither absent nor present: it
    leaves the numerator *and* the denominator (MODEL-97), so the bar measures
    research that is actually owed.
    """
    data = front if isinstance(front, dict) else {}
    inapplicable = _class_inapplicable(data)
    facts = [(label, present) for label, present in PAGE_FACTS
             if not _is_inapplicable(PAGE_FACT_PATHS.get(label, label), inapplicable)]
    absent = [label for label, present in facts if not present(data, relations, scores)]
    if not absent:
        return ""
    have, total = len(facts) - len(absent), len(facts)
    bar = (f'<div class="complete"><span class="lab">{have} of the {total} facts this page '
           'can show</span><span class="track"><span class="fill" '
           f'style="width:{have / total * 100:.1f}%"></span></span></div>')
    chips = "".join(f'<span class="gap">{esc(label)}</span>' for label in absent)
    return _section(
        "Not yet researched", bar + f'<div class="gaps">{chips}</div>',
        "A section with nothing to say does not render at all, so this is the one place the "
        "page names its gaps. Remember that null in this schema means nobody has looked, not "
        "that the model lacks the property.")


#: Past this many characters a value reads as a phrase rather than a figure, and
#: the display size that flatters "34.4B" breaks "partial-verified" across lines.
STAT_LONG_VALUE = 10


def _card_evidence_basis(model: Model) -> str | None:
    """Provenance of this card's own scores, in the ranking engine's vocabulary.

    A card with no scores has nothing to characterise, and "none" would read as
    a verdict on the model rather than on an empty input set.
    """
    contributing = len(model.scores)
    if not contributing:
        return None
    records = _dig(model.front, "benchmarks", "evidence")
    verified_ids = {str(r.get("benchmark_id")) for r in records
                    if isinstance(r, dict) and r not in model.cited_evidence} if isinstance(records, list) else set()
    verified = sum(1 for key in model.scores if str(key) in verified_ids)
    return _basis(contributing, verified, verified / contributing)


def stat_strip(model: Model) -> str:
    """The card's headline figures, only the ones it actually carries.

    The column count follows the cells that survive, so a thin card gets a
    short strip rather than a row of blanks asserting we looked.
    """
    front = model.front
    parameters = _dig(front, "architecture", "total_parameters")
    open_weights = _dig(front, "licensing", "open_weights")
    basis = _card_evidence_basis(model)
    cells = [
        ("Parameters", human_count(parameters) if parameters else None, ""),
        ("Type", front.get("model_type"), ""),
        ("Released", front.get("release_date"), ""),
        ("Open weights", None if open_weights is None else ("yes" if open_weights else "no"), ""),
        ("Evidence basis", basis, f" basis-{esc(basis)}" if basis else ""),
    ]
    rendered = [(label, str(value), extra) for label, value, extra in cells
                if value not in (None, "", [])]
    if not rendered:
        return ""
    body = "".join(_stat_cell(label, value, extra) for label, value, extra in rendered)
    return (f'<div class="stats" style="grid-template-columns:repeat({len(rendered)},'
            f'minmax(0,1fr))">{body}</div>')


def _stat_cell(label: str, value: str, extra: str = "") -> str:
    return (f'<div class="cell"><span class="lab">{esc(label)}</span>'
            f'<div class="val{" long" if len(value) > STAT_LONG_VALUE else ""}{extra}">'
            f"{esc(value)}</div></div>")


def editorial_nuance_section(front: dict[str, Any]) -> str:
    """Human-authored editorial context, rendered separately from machine-verified facts."""
    nuance = front.get("editorial_nuance")
    if not isinstance(nuance, dict):
        return ""
    parts: list[str] = []
    summary = str(nuance.get("summary") or "").strip()
    if summary:
        parts.append(f"<p>{esc(summary)}</p>")
    for key, label in (("strengths", "Strengths"), ("caveats", "Caveats"), ("notes", "Notes")):
        raw_items = nuance.get(key)
        if isinstance(raw_items, list):
            items = [f"<li>{esc(str(item).strip())}</li>"
                     for item in raw_items if str(item or "").strip()]
            if items:
                parts.append(f"<h3>{esc(label)}</h3><ul>{''.join(items)}</ul>")
    overrides = nuance.get("overrides")
    if isinstance(overrides, dict):
        rows = [
            f"<li><strong>{esc(str(k).strip())}:</strong> {esc(str(v).strip())}</li>"
            for k, v in overrides.items()
            if str(k or "").strip() and str(v or "").strip()
        ]
        if rows:
            parts.append(f"<h3>Context notes</h3><ul>{''.join(rows)}</ul>")
    if not parts:
        return ""
    meta_bits: list[str] = []
    author = str(nuance.get("author") or "").strip()
    updated = str(nuance.get("updated_at") or "").strip()
    if author:
        meta_bits.append(f"Editorial note by {esc(author)}")
    if updated:
        meta_bits.append(f"updated {esc(updated)}")
    if meta_bits:
        parts.append(f'<p class="meta">{" &middot; ".join(meta_bits)}</p>')
    return _section(
        "Editorial notes",
        "".join(parts),
        "Human-authored qualitative context. Separate from machine-verified facts and ranking inputs.",
    )


def _model_body_href(url: str) -> str | None:
    """Allow only absolute http(s) links inside model card Markdown bodies."""
    u = url.strip()
    if u.lower().startswith(("http://", "https://")):
        return u
    return None


def model_body_section(model: Model) -> str:
    """Render non-empty Markdown body prose for a model card, fully HTML-escaped."""
    raw = (model.body or "").strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    # Drop a redundant top-level `# <display_name>` heading since the page already has `<h1>`.
    first = _HEADING.match(lines[0].strip()) if lines else None
    if (first and len(first.group(1)) == 1 and first.group(2)
            and _norm_heading(first.group(2)) == _norm_heading(model.display_name)):
        lines = lines[1:]
    cleaned = "\n".join(lines).strip()
    if not cleaned:
        return ""
    rendered = render_markdown_body(cleaned, link_resolver=_model_body_href, min_heading=3)
    if not rendered:
        return ""
    return _section("Notes", f'<div class="prose">{rendered}</div>')


def model_page(model: Model, build: Build, benchmarks: dict[str, Benchmark],
               catalogue: Catalogue, relations: Any = None,
               pages: Collection[str] | None = None,
               evidence_coverage: dict[str, list[dict[str, Any]]] | None = None) -> str:
    front = model.front
    scores = model.scores
    as_of = model.scores_as_of
    rows = []
    for key, value in sorted(scores.items(), key=lambda kv: kv[0]):
        bench = benchmarks.get(key)
        name = esc(bench.name) if bench else esc(key)
        link = f'<a href="/b/{esc(key)}/">{name}</a>' if bench else name
        disposition = catalogue.for_benchmark(key).status
        rows.append(
            f'<tr><td>{link}</td><td><span class="pill {esc(disposition)}">{esc(disposition)}</span></td>'
            f'<td class="num">{esc(value)}</td></tr>'
        )

    stale = ('<div class="notice">These scores carry one collection date for the whole card '
             f'({esc(as_of)}) and a source list rather than a source per score, so they cannot be '
             'attributed individually. They are shown as reported and are not verified evidence. '
             'Benchmark pages carry the reviewed, dated evidence where it exists.</div>') if scores else ""
    if model.scores_citation:
        stale = ('<div class="notice">Cited, not machine-verified: the shared '
                 f'{_score_source_link(model.scores_citation["url"])} '
                 'is retained as a citation without a page copy.</div>') + stale

    rel = relations
    chips = ""
    sections = ""
    if rel is not None:
        pills = capability_chips(rel)
        chips = f'<div class="chips">{pills}</div>' if pills else ""
        sections = (lineage_section(rel, pages, model.display_name)
                    + hardware_section(rel) + platforms_section(rel)
                    + competitors_section(rel, pages))
    strips = model_benchmark_strips(model, benchmarks, evidence_coverage or {})

    body = f"""
<h1>{esc(model.display_name)}</h1>
<p class="meta">{esc(model.provider_display)} &middot; <span class="mono">{esc(model.model_id)}</span></p>{supplier_disclosure(front)}
{chips}
{stat_strip(model)}{cited_facts_section(model)}
{sections}{editorial_nuance_section(front)}{model_body_section(model)}{authoring_guide_section(front)}{strips}
{evidence_section(model, build_day(build))}
<h2>Reported benchmark scores</h2>
{stale if scores else NO_SCORES}
<div class="scroll"><table>
<thead><tr><th>Benchmark</th><th>Catalogue standing</th><th>Score</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
{not_applicable_section(front)}
{unresearched_section(front, rel, scores)}
<h2>Data</h2>
<p>{'' if private_serving() else f'<a href="/api/models/{esc(model.model_id)}.json">This card as JSON</a>'} &middot;
<a href="https://github.com/turbobeest/modelspec/blob/main/{esc(model.path.relative_to(model.path.parents[2]))}">Edit on GitHub</a></p>
"""
    page = shell(
        title=f"{model.display_name} — ModelSpec",
        description=f"{model.display_name} by {model.provider_display}: benchmark scores, lineage, platforms and hardware fit, with the date on every number.",
        canonical=f"https://modelspec.dev/m/{model.model_id}/",
        body=body, build=build, site="ModelSpec", nav_links=MS_NAV,
    )
    if strips:
        # Ungrouped titles are h3 and would otherwise take the generic h3
        # measure and the strip-group colour. The old h4 rule already sets
        # size and margin; these declarations keep the rest of that measure.
        page = page.replace(
            ".benchmark-strip h4{font-family:var(--sans);font-size:14px;margin:0 0 5px}",
            ".benchmark-strip :is(h3,h4){font-family:var(--sans);font-size:14px;"
            "font-weight:700;letter-spacing:normal;color:inherit;margin:0 0 5px}",
            1,
        )
        page = page.replace(".benchmark-strip h4", ".benchmark-strip :is(h3,h4)")
    return page


def catalogue_freshness(models: list[Model], build: Build | None = None) -> dict[str, Any]:
    """How current the catalogue itself is.

    Individual scores disclose their age. The catalogue as a whole did not, and
    a visitor had no way to tell whether the data stopped months ago. A
    complete-looking catalogue that is behind is more misleading than a small
    current one, because its completeness is what makes it look trustworthy.

    Eligibility `as_of` and the build commit are the dates the build actually
    knows. Newest release is a secondary signal that the corpus has a hole.
    """
    dates = sorted(
        str(m.front.get("release_date"))
        for m in models
        if m.front.get("release_date")
    )
    info: dict[str, Any] = {
        "newest_release": dates[-1] if dates else None,
        "models": len(models),
    }
    if build is not None:
        info["eligibility_as_of"] = build.as_of.isoformat()
        info["commit"] = build.commit
        info["built_at"] = build.built_at
    return info


def freshness_notice(models: list[Model], build: Build | None = None) -> str:
    """Disclose how current the catalogue is, and the hole when there is one.

    Without a build, a current corpus is silent — nothing to warn about. With
    a build, eligibility date and commit are always shown, because a reader
    otherwise cannot tell whether the data is from this week or last spring.
    """
    info = catalogue_freshness(models, build)
    parts: list[str] = []
    if build is not None:
        parts.append(
            '<p class="meta">Catalogue eligibility as of '
            f'<strong>{esc(info["eligibility_as_of"])}</strong>'
            f' · built from <span class="mono">{esc(build.commit[:12])}</span>. '
            'Frozen public data image; Worker catalogue counts may differ.</p>'
        )
    newest = info.get("newest_release")
    if newest:
        try:
            newest_d = date.fromisoformat(str(newest))
        except ValueError:
            newest_d = None
        if newest_d is not None:
            if build is not None:
                today = build_day(build)
            else:
                today = datetime.now(timezone.utc).date()
            days = (today - newest_d).days
            if days >= 45:
                parts.append(
                    '<div class="notice">The newest model in this catalogue was released on '
                    f'<strong>{esc(newest)}</strong>, about {days // 30} months ago. '
                    'Anything released since is missing, so a "best model" answer here excludes it. '
                    'This is a known gap, not a claim that nothing newer exists.</div>'
                )
    return "".join(parts)


def models_index(models: list[Model], build: Build) -> str:
    by_provider: dict[str, list[Model]] = {}
    for model in models:
        by_provider.setdefault(model.provider_display, []).append(model)
    blocks = []
    for provider in sorted(by_provider, key=str.lower):
        items = "".join(
            f'<li><a href="/m/{esc(m.model_id)}/">{esc(m.display_name)}</a></li>'
            for m in sorted(by_provider[provider], key=lambda m: m.display_name.lower())
        )
        blocks.append(
            f'<h2 class="provider-heading">{esc(provider)}</h2><ul class="cols">{items}</ul>'
        )
    body = (f'<h1>Every model</h1><p class="lede">{len(models)} cards across '
            f'{len(by_provider)} providers.</p>' + freshness_notice(models, build)
            + "".join(blocks))
    page = shell(title="Every model — ModelSpec",
                 description=f"All {len(models)} model cards in ModelSpec, by provider.",
                 canonical="https://modelspec.dev/models/", body=body, build=build,
                 site="ModelSpec", nav_links=MS_NAV)
    # The shared h3 measure, kept off the shared sheet so other pages stay put.
    # :where(.page) h2 is only an element of specificity, so this class wins.
    rule = (
        ".page h2.provider-heading{font-family:var(--sans);font-weight:700;"
        "font-size:16px;letter-spacing:-.01em;text-transform:none;color:inherit;"
        "border-bottom:0;padding-bottom:0;margin:22px 0 6px;position:static;"
        "counter-increment:none}"
        ".page h2.provider-heading::before{content:none}"
    )
    return page.replace("</style>", rule + "</style>", 1)


def providers_index(models: list[Model], build: Build) -> str:
    counts: dict[str, tuple[str, int]] = {}
    for model in models:
        name, count = counts.get(model.provider, (model.provider_display, 0))
        counts[model.provider] = (name, count + 1)
    cards = "".join(
        f'<div class="card"><a href="/p/{esc(slug)}/">{esc(name)}</a>'
        f'<div class="sub">{count} model{"s" if count != 1 else ""}</div></div>'
        for slug, (name, count) in sorted(counts.items(), key=lambda kv: kv[1][0].lower())
    )
    body = (f'<h1>Providers</h1><p class="lede">{len(counts)} organisations publishing '
            f'{len(models)} models.</p>' + freshness_notice(models, build)
            + f'<div class="grid">{cards}</div>')
    return shell(title="Providers — ModelSpec", description=f"{len(counts)} model providers in ModelSpec.",
                 canonical="https://modelspec.dev/providers/", body=body, build=build,
                 site="ModelSpec", nav_links=MS_NAV)


def provider_page(slug: str, models: list[Model], build: Build) -> str:
    display = models[0].provider_display
    rows = "".join(
        f'<tr><td><a href="/m/{esc(m.model_id)}/">{esc(m.display_name)}</a></td>'
        f'<td>{esc(m.front.get("model_type") or "")}</td>'
        f'<td>{esc(m.front.get("release_date") or "")}</td>'
        f'<td class="num">{len(m.scores)}</td></tr>'
        for m in sorted(models, key=lambda m: m.display_name.lower())
    )
    body = (f'<h1>{esc(display)}</h1><p class="lede">{len(models)} models.</p>'
            '<div class="scroll"><table><thead><tr><th>Model</th><th>Type</th><th>Released</th>'
            f'<th>Scores</th></tr></thead><tbody>{rows}</tbody></table></div>')
    return shell(title=f"{display} models — ModelSpec",
                 description=f"Every {display} model in ModelSpec, with release dates and benchmark coverage.",
                 canonical=f"https://modelspec.dev/p/{slug}/", body=body, build=build,
                 site="ModelSpec", nav_links=MS_NAV)


# ── benchmark pages ──────────────────────────────────────────────────────────

DISPOSITION_BLURB = {
    "active": "This benchmark is in the default catalogue: its identity, protocol, current model "
              "coverage and dated results were verified by a reviewer who opened the sources.",
    "unverified": "This page is not in the default catalogue. Evidence required by the catalogue "
                  "contract is missing or was not approved by a reviewer. That is a statement about "
                  "the evidence we hold, not a claim that the benchmark is stale or illegitimate.",
    "historical": "This benchmark is established, but its qualifying comparison evidence has expired "
                  "or it is too saturated to separate current models. Its history is preserved here.",
    "alias": "This is an alternate identifier for another benchmark, not a separate benchmark.",
    "unassessed": "This page is a discovery lead. Nobody has yet assessed it against the catalogue "
                  "contract, so it carries no disposition. Absence of evidence here is not evidence "
                  "of staleness.",
}


def _score_source_link(url: Any) -> str:
    """The cited score source, linked only when it is a well-formed URL (MODEL-420)."""
    from decision.retention import cite_only_status

    return esc("score source") if cite_only_status(url) is None else _safe_link(url, "score source")


def _safe_link(url: Any, label: Any) -> str:
    """Link http(s) URLs and same-site paths. Anything else is plain text."""
    u = str(url or "").strip()
    text = str(label or "").strip() or u
    if u.startswith("/") and not u.startswith("//"):
        return f'<a href="{esc(u)}">{esc(text)}</a>'
    if u.lower().startswith(("http://", "https://")):
        return f'<a href="{esc(u)}" rel="nofollow noopener">{esc(text)}</a>'
    return esc(text)


GITHUB_BLOB = "https://github.com/turbobeest/modelspec/blob/main/"
_SIBLING_PAGE = re.compile(r"^([a-z0-9][a-z0-9_]{1,80})\.md$")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE = re.compile(r"`([^`]+)`|\[([^\]]+)\]\(([^)\s]*)\)")
_STRONG = re.compile(r"\*\*(\S(?:.*?\S)?)\*\*")
_EM = re.compile(r"(?<![\w*])\*(\S(?:.*?\S)?)\*(?![\w*])|(?<![\w])_(\S(?:.*?\S)?)_(?![\w])")
_HEADING = re.compile(r"^(#{1,6})(?:\s+(.*?)\s*#*)?\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")


def _body_href(url: str) -> str | None:
    """Resolve a body link to an absolute http(s) URL, or None to render plain text.

    Absolute http(s) passes through. A sibling benchmark page (`mmlu.md`) links to
    `/b/<id>/` on this site. Any other repo-relative path resolves against
    benchmarks/ to the file on GitHub, the same base as "Edit on GitHub". Other
    schemes, protocol-relative URLs, bare fragments and paths escaping the repo
    do not link.
    """
    u = url.strip()
    if u.lower().startswith(("http://", "https://")):
        return u
    if not u or u.startswith(("#", "/", "\\")) or _SCHEME.match(u):
        return None
    path, _, frag = u.partition("#")
    sibling = _SIBLING_PAGE.match(path)
    if sibling:
        return f"/b/{sibling.group(1)}/"
    resolved = posixpath.normpath(posixpath.join("benchmarks", path))
    if not path or resolved.startswith("..") or "\\" in resolved:
        return None
    return GITHUB_BLOB + resolved + (f"#{frag}" if frag else "")


_MARKDOWN_DESTINATION = re.compile(
    r"\\.|(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)|\[(?P<label>[^\]\n]+)\]\((?P<href>[^)\s]*)\)",
    re.S,
)


def normalize_benchmark_markdown_links(text: str) -> str:
    """Apply the HTML body's destination policy, preserving Markdown and code spans."""
    def replace(match: re.Match[str]) -> str:
        if match.group("href") is None:
            return match.group()
        href = _body_href(match.group("href"))
        label = match.group("label")
        return f"[{label}]({href})" if href else label

    return _MARKDOWN_DESTINATION.sub(replace, text)


def _emphasis(escaped: str) -> str:
    escaped = _STRONG.sub(r"<strong>\1</strong>", escaped)
    return _EM.sub(lambda m: f"<em>{m.group(1) or m.group(2)}</em>", escaped)


def _inline(text: str, *, link_resolver: Callable[[str], str | None] = _body_href) -> str:
    """Escape one run of Markdown text, allowing only code spans, links and emphasis."""
    out: list[str] = []
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(_emphasis(esc(text[pos:m.start()])))
        if m.group(1) is not None:
            out.append(f"<code>{esc(m.group(1))}</code>")
        else:
            href = link_resolver(m.group(3))
            out.append(_safe_link(href, m.group(2)) if href else esc(m.group(2)))
        pos = m.end()
    out.append(_emphasis(esc(text[pos:])))
    return "".join(out)


def _norm_heading(text: str) -> str:
    """Case-insensitive, whitespace-collapsed, trailing punctuation stripped."""
    return re.sub(r"\s+", " ", text).strip().rstrip(".:;,!?").strip().lower()


def _body_headings(text: str) -> set[str]:
    """Normalised headings in a body, ignoring lines inside fenced code."""
    out: set[str] = set()
    fenced = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        m = None if fenced else _HEADING.match(stripped)
        if m and m.group(2):
            out.add(_norm_heading(m.group(2)))
    return out


def render_markdown_body(text: str, *,
                         link_resolver: Callable[[str], str | None] = _body_href,
                         min_heading: int = 2) -> str:
    """A minimal, escape-everything Markdown renderer for card and benchmark bodies.

    Supports headings, paragraphs, bullet and numbered lists, fenced code, inline
    code, emphasis and links. Authored HTML is always escaped, never passed through.
    Page headings start at ``min_heading`` (default h2, since page title is h1).
    """
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []
    kind = ""
    lines = (text or "").splitlines()

    def flush() -> None:
        nonlocal kind
        if para:
            blocks.append(f"<p>{_inline(' '.join(para), link_resolver=link_resolver)}</p>")
            para.clear()
        if items:
            tag = "ol" if kind == "ol" else "ul"
            blocks.append(
                f"<{tag}>"
                + "".join(f"<li>{_inline(i, link_resolver=link_resolver)}</li>" for i in items)
                + f"</{tag}>"
            )
            items.clear()
        kind = ""

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            code: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append(f"<pre><code>{esc(chr(10).join(code))}</code></pre>")
            i += 1
            continue
        heading = _HEADING.match(stripped)
        bullet = _BULLET.match(line)
        numbered = None if bullet else _NUMBERED.match(line)
        if not stripped:
            flush()
        elif heading:
            flush()
            if heading.group(2):
                level = min_heading if len(heading.group(1)) <= 2 else min(6, min_heading + 1)
                blocks.append(
                    f"<h{level}>{_inline(heading.group(2), link_resolver=link_resolver)}</h{level}>"
                )
        elif bullet or numbered:
            want = "ul" if bullet else "ol"
            if para or (items and kind != want):
                flush()
            kind = want
            items.append((bullet or numbered).group(1))
        elif items and line[:1] in (" ", "\t"):
            items[-1] += " " + stripped
        else:
            if items:
                flush()
            para.append(stripped)
        i += 1
    flush()
    return "".join(blocks)


def benchmark_links_section(front: dict[str, Any]) -> str:
    """Leaderboard, paper, repo and dated sources for a benchmark page.

    Empty or unset fields render nothing, and so does a section with no rows.
    """
    links: list[str] = []
    lb = str(front.get("leaderboard_url") or "").strip()
    if lb:
        links.append(f"<li>Leaderboard: {_safe_link(lb, lb)}</li>")
    paper = front.get("paper")
    if isinstance(paper, dict):
        title = str(paper.get("title") or "").strip()
        url = str(paper.get("url") or "").strip()
        arxiv = str(paper.get("arxiv") or "").strip()
        if not url and arxiv:
            url = f"https://arxiv.org/abs/{arxiv}"
        if title or url:
            extra = f" (arXiv {esc(arxiv)})" if arxiv else ""
            links.append(f"<li>Paper: {_safe_link(url, title or url)}{extra}</li>")
    repo = str(front.get("repo_url") or "").strip()
    if repo:
        links.append(f"<li>Repository: {_safe_link(repo, repo)}</li>")
    out = _section("Links", f"<ul>{''.join(links)}</ul>" if links else "")

    items: list[str] = []
    sources = front.get("sources")
    for src in sources if isinstance(sources, list) else []:
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        title = str(src.get("title") or "").strip()
        if not (url or title):
            continue
        accessed = str(src.get("accessed") or "").strip()
        date_note = f' <span class="meta">read {esc(accessed)}</span>' if accessed else ""
        items.append(f"<li>{_safe_link(url, title or url)}{date_note}</li>")
    return out + _section("Sources", f"<ul>{''.join(items)}</ul>" if items else "",
                          lede="Where each fact on this page came from, and when it was read.")


#: Past this many characters a benchmark fact is a paragraph. In a stat cell it
#: would push the prose that explains the benchmark below the fold, so it goes
#: behind its own disclosure instead.
FACT_SHORT_MAX = 64


def benchmark_facts(front: dict[str, Any]) -> list[tuple[str, str]]:
    """The page's front-matter facts, labelled, with blanks dropped."""
    facts = [("Category", front.get("category")), ("Subcategory", front.get("subcategory")),
             ("Page status", front.get("status"))]
    metric = front.get("metric")
    if isinstance(metric, dict):
        facts += [("Metric", metric.get("name")), ("Direction", metric.get("direction")),
                  ("Unit", metric.get("unit")), ("Baseline note", metric.get("baseline_note"))]
    dataset = front.get("dataset")
    if isinstance(dataset, dict):
        facts += [("Dataset size", dataset.get("size")), ("Dataset size note", dataset.get("size_note")),
                  ("Dataset licence", dataset.get("license"))]
    for key, label in (("saturation", "Saturation note"), ("contamination", "Contamination note")):
        block = front.get(key)
        if isinstance(block, dict):
            facts.append((label, block.get("note")))
    publisher = front.get("publisher")
    if isinstance(publisher, dict):
        facts.append(("Publisher", publisher.get("org")))
    return [(label, str(value).strip()) for label, value in facts
            if value is not None and str(value).strip() not in ("", "[]")]


def fact_strip(facts: list[tuple[str, str]]) -> str:
    cells = "".join(_stat_cell(label, value) for label, value in facts
                    if len(value) <= FACT_SHORT_MAX)
    return f'<div class="stats facts">{cells}</div>' if cells else ""


def fact_notes(facts: list[tuple[str, str]]) -> str:
    notes = "".join(
        f'<details class="note"><summary><span class="lab">{esc(label)}</span></summary>'
        f"<p>{esc(value)}</p></details>"
        for label, value in facts if len(value) > FACT_SHORT_MAX)
    return _section("Notes", f'<div class="notes">{notes}</div>' if notes else "")


def _covered_row(c: dict[str, Any]) -> str:
    """One coverage row. A flat card score is dated by its card, not by a run."""
    evaluated_as = c.get("model_id_as_evaluated")
    model = (f'<a href="https://modelspec.dev/m/{esc(c["model_id"])}/">{esc(c["display_name"])}</a>'
             + (f'<div class="meta">evaluated as {esc(evaluated_as)}</div>'
                if evaluated_as and evaluated_as != c["display_name"] else ""))
    when = esc(c.get("as_of") or "undated")
    if c.get("as_of"):
        when += f' <span class="pill">{esc(c.get("date_type") or "card")}</span>'
    basis = str(c["attribution"])
    label = "Cited, not machine-verified" if c.get("citation") else basis
    attribution = f'<span class="pill basis-{esc(basis)}">{esc(label)}</span>'
    if c.get("source_kind"):
        attribution += f' <span class="pill">{esc(str(c["source_kind"]).replace("_", " "))}</span>'
    if basis == "verified" and c.get("source"):
        attribution += f' {_safe_link(c["source"], "source")}'
    if c.get("citation"):
        if c["citation"].get("url"):
            attribution += f' {_safe_link(c["citation"]["url"], "source")}'
    return (f'<tr><td>{model}</td><td>{esc(c["provider_display"])}</td>'
            f'<td class="num">{esc(format_score(c["score"], c.get("unit")))}</td>'
            f'<td>{when}</td><td>{attribution}</td></tr>')


SCORING_TEXT = {
    "exact": "Exact match: each answer is compared with an answer key.",
    "programmatic": "Scored automatically by code: tests, checkers or metrics.",
    "llm_judge": "Graded by a language-model judge.",
    "human_judge": "Graded by people.",
    "mixed": "Mixed: automatic checks together with judges.",
}
JUDGE_BLIND_TEXT = {
    "blind": "The judges are blind: they do not know which model they are grading.",
    "not_blind": "The judges are not blind: they know which model they are grading.",
    "not_stated": "The source does not say whether the judges know which model they are grading.",
}


def scoring_section(front: dict[str, Any]) -> str:
    """How the benchmark is scored and, for judged scoring, whether judges are blind (MODEL-536).

    HTML only: the page JSON export still drops these keys (`INTERNAL_PAGE_KEYS`), so no
    published contract carries them.
    """
    text = SCORING_TEXT.get(str(front.get("scoring") or ""))
    if not text:
        return ""
    lines = [esc(text)]
    blind = JUDGE_BLIND_TEXT.get(str(front.get("judge_blind") or ""))
    if blind:
        lines.append(esc(blind))
    source = str(front.get("scoring_source") or "")
    if source.startswith(("http://", "https://")):
        lines.append(f'<a href="{esc(source)}" rel="nofollow noopener">Source</a>')
    elif front.get("scoring_derivation") == "page_methodology":
        lines.append("Taken from this page's description of how it is scored.")
    return "<h2>Who grades it</h2><p>" + " ".join(lines) + "</p>"


def benchmark_page(bench: Benchmark, build: Build, catalogue: Catalogue,
                   covered: list[dict[str, Any]]) -> str:
    disposition = catalogue.for_benchmark(bench.benchmark_id)
    status = disposition.status
    blurb = DISPOSITION_BLURB.get(status, DISPOSITION_BLURB["unassessed"])
    notice_class = "notice ok" if status == "active" else "notice"
    reasons = ""
    if disposition.reasons:
        items = "".join(f"<li>{esc(r)}</li>" for r in disposition.reasons)
        reasons = f"<p style='margin-top:8px'>Recorded reasons:</p><ul>{items}</ul>"

    alias_note = ""
    if status == "alias" and disposition.canonical_id != bench.benchmark_id:
        alias_note = (f'<p>Canonical page: <a href="/b/{esc(disposition.canonical_id)}/">'
                      f'{esc(disposition.canonical_id)}</a></p>')

    verified = ""
    result_groups = (
        ("Verified results", "Each row was checked against its source by a reviewer.",
         disposition.verified_results),
        ("Cited results", "Cited, not machine-verified: these rows retain a source reference without a page copy.",
         disposition.cited_results),
    )
    for title, note, results in result_groups:
        if not results:
            continue
        rows = "".join(
            f'<tr><td>{esc(r.get("model_id"))}</td>'
            f'<td class="num">{esc(format_score(r.get("score"), r.get("unit")))}</td>'
            f'<td>{esc(r.get("evidence_date"))} '
            f'<span class="pill">{esc(r.get("date_type"))}</span>'
            f'{_stale_note(r, build_day(build)) if title == "Verified results" else ""}</td>'
            f'<td>{esc(r.get("source_kind"))}</td>'
            f'<td><a href="{esc(r.get("source_url"))}" rel="nofollow noopener">source</a></td></tr>'
            for r in results
        )
        verified += (f'<h2>{title}</h2><p class="lede">{note}</p>'
                     + epoch_credit_notice(urls=(r.get("source_url") for r in results))
                     + '<div class="scroll"><table><thead><tr><th>Model</th>'
                     '<th>Score</th><th>Evidence date</th><th>Source kind</th><th>Link</th></tr>'
                     f'</thead><tbody>{rows}</tbody></table></div>')

    covered_block = '<p class="lede">No model card in ModelSpec reports this benchmark yet.</p>'
    if covered:
        rows = "".join(_covered_row(c) for c in covered[:200])
        more = (f'<p class="meta">Showing the top 200 of {len(covered)}.</p>'
                if len(covered) > 200 else "")
        attributions = {c["attribution"] for c in covered}
        notices = ""
        if "verified" in attributions:
            notices += ('<div class="notice ok">Rows marked verified come from a card\'s '
                        'evidence records. A reviewer checked each against its source, and each '
                        'carries its own date and source kind.</div>')
        if any(c["attribution"] == "unverified-legacy" and not c.get("citation") for c in covered):
            notices += ('<div class="notice">Rows marked unverified-legacy come from a card\'s '
                        'flat score list, which carries one collection date per card and no '
                        'per-score source. They are shown as reported, not as verified '
                        'evidence.</div>')
        if any(c.get("citation") for c in covered):
            notices += ('<div class="notice">Cited, not machine-verified: these rows retain '
                        'a source reference without a page copy.</div>')
        notices += epoch_credit_notice(urls=(c.get("source") for c in covered))
        covered_block = (
            notices
            + '<div class="scroll"><table><thead><tr><th>Model</th><th>Provider</th><th>Score</th>'
            f'<th>Date</th><th>Attribution</th></tr></thead><tbody>{rows}</tbody></table></div>'
            f'{more}')

    front = bench.front
    facts = benchmark_facts(front)

    measures = str(front.get("measures") or "").strip()
    task = str(front.get("task_format") or "").strip()
    aliases = (f'<p class="meta">Also known as: {esc(", ".join(bench.aliases))}</p>'
               if bench.aliases else "")

    prose = render_markdown_body(bench.body)
    body_headings = _body_headings(bench.body) if prose else set()
    if _norm_heading("What it measures") in body_headings:
        measures = ""
    if _norm_heading("Task format") in body_headings:
        task = ""

    body = f"""
<h1>{esc(bench.name)}</h1>
<p class="lede">{esc(bench.summary)}</p>
{aliases}
<p><span class="pill {esc(status)}">{esc(status)}</span></p>
<div class="{notice_class}">{esc(blurb)}{reasons}{alias_note}</div>
{fact_strip(facts)}
{benchmark_chart(bench, covered)}
{f'<h2>What it measures</h2><p>{esc(measures)}</p>' if measures else ''}
{f'<h2>Task format</h2><p>{esc(task)}</p>' if task else ''}
{f'<div class="prose">{prose}</div>' if prose else ''}
{fact_notes(facts)}
{scoring_section(front)}
{verified}
{benchmark_links_section(front)}
<h2>Models reporting this benchmark</h2>
{covered_block}
<h2>Data</h2>
<p>{'' if private_serving() else f'<a href="/api/benchmarks/{esc(bench.benchmark_id)}.json">This page as JSON</a>'} &middot;
<a href="https://github.com/turbobeest/modelspec/blob/main/benchmarks/{esc(bench.path.name)}">Edit on GitHub</a></p>
"""
    return shell(
        title=f"{bench.name} — ModelSpec",
        description=(bench.summary[:180] or f"{bench.name}: what it measures, who publishes it, and which models report it."),
        canonical=f"https://modelspec.dev/b/{bench.benchmark_id}/",
        body=body, build=build, site="ModelSpec", nav_links=MS_NAV,
        robots="index, follow" if status in {"active", "unverified", "historical"} else "index, follow",
    )


def catalogue_headline(stats: dict[str, int]) -> str:
    """Page count and scored-key count, kept apart. Both come from the build."""
    return (
        '<p class="today">Today the graph holds '
        f'<b>{stats["pages"]:,}</b> benchmark pages and '
        f'<b>{stats["scored_benchmarks"]:,}</b> benchmarks with reported scores, across '
        f'<b>{stats["scored_models"]:,}</b> scored models, '
        f'<b>{stats["scores"]:,}</b> scores in all, each carrying the date it was taken.</p>'
    )


def catalogue_page(benchmarks: list[Benchmark], catalogue: Catalogue, build: Build,
                   coverage: dict[str, list[dict[str, Any]]], stats: dict[str, int]) -> str:
    groups: dict[str, list[Benchmark]] = {}
    for bench in benchmarks:
        groups.setdefault(catalogue.for_benchmark(bench.benchmark_id).status, []).append(bench)

    def table(items: list[Benchmark]) -> str:
        rows = "".join(
            f'<tr><td><a href="/b/{esc(b.benchmark_id)}/">{esc(b.name)}</a></td>'
            f'<td class="mono">{esc(b.benchmark_id)}</td>'
            f'<td>{esc(b.category)}</td>'
            f'<td class="num">{models_reporting(coverage.get(b.benchmark_id, []))}</td></tr>'
            for b in sorted(items, key=lambda b: b.name.lower())
        )
        return ('<div class="scroll"><table><thead><tr><th>Benchmark</th><th>ID</th>'
                '<th>Category</th>'
                f'<th>Models reporting</th></tr></thead><tbody>{rows}</tbody></table></div>')

    active = groups.get("active", [])
    sections = [
        f'<h2>Active catalogue <span class="pill active">{len(active)}</span></h2>',
        '<p class="lede">Verified against the catalogue contract as of '
        f'{esc(catalogue.as_of.isoformat())}. These are the only benchmarks presented as current.</p>',
        table(active) if active else '<p class="lede">The active set is empty for this build date.</p>',
    ]
    for status, heading, blurb in [
        ("historical", "Historical", "Established benchmarks whose qualifying evidence has expired, or which are too saturated to separate current models."),
        ("unverified", "Unverified", "Assessed, but missing evidence the contract requires, or not yet approved by a reviewer. Not a claim of staleness."),
        ("alias", "Aliases", "Alternate identifiers that resolve to a canonical benchmark."),
        ("unassessed", "Unassessed discovery leads", "Pages nobody has yet assessed against the contract. Reported separately from evaluated dispositions, as the spec requires."),
    ]:
        items = groups.get(status, [])
        if not items:
            continue
        sections += [f'<h2>{heading} <span class="pill {status}">{len(items)}</span></h2>',
                     f'<p class="lede">{blurb}</p>', table(items)]

    body = (f'<h1>The benchmark catalogue</h1>{catalogue_headline(stats)}'
            f'<p class="lede">{len(benchmarks)} pages. '
            f'{len(active)} hold active eligibility as of {esc(catalogue.as_of.isoformat())}.</p>'
            + "".join(sections))
    return shell(title="Benchmark catalogue — ModelSpec",
                 description=f"{len(benchmarks)} AI benchmark pages, partitioned by whether their evidence supports presenting them as current.",
                 canonical="https://modelspec.dev/benchmarks/", body=body, build=build,
                 site="ModelSpec", nav_links=MS_NAV)


# ── shared furniture ─────────────────────────────────────────────────────────

def sitemap(base: str, paths: Iterable[str], today: date, *,
            lastmods: dict[str, str] | None = None) -> str:
    """Pretty-print so a large catalogue cannot become one 100k+ line.

    Search Console read the 100,405-byte one-line benchgraph sitemap and
    refused the 143,458-byte one-line modelspec sitemap as "could not be
    read". Both were well-formed. A single line over 128 KiB is the
    difference that matches; one URL per line stays far under that.
    """
    lastmod = today.isoformat()
    lastmods = lastmods or {}
    entries = "\n".join(
        f"<url><loc>{esc(base + p)}</loc><lastmod>{esc(lastmods.get(p, lastmod))}</lastmod></url>"
        for p in paths
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>\n"
    )


def not_found(site: str, build: Build, nav: list[tuple[str, str]], home: str) -> str:
    """Cloudflare Pages serves this file for any missing path.

    It carries no canonical URL and is noindex: a homepage canonical on
    404.html tells crawlers every dead path duplicates the front page.
    """
    body = ('<h1>Not found</h1><p class="lede">There is no page at this address.</p>'
            f'<p><a href="{esc(home)}">Back to {esc(site)}</a></p>')
    return shell(title=f"Not found — {site}", description="No page at this address.",
                 canonical=None, body=body, build=build, site=site, nav_links=nav,
                 robots="noindex")
