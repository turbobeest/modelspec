"""Build the data-driven ModelSpec landing page (MODEL-186)."""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl

from decision import lifecycle_notices
from decision.bands import BAND_PROBABILITY
from decision.computed import COST_PER_TASK, with_computed
from decision.contract import DEFAULT_TASK_TOKENS, parse_spec
from decision.engine import decide
from decision.registry import default
from decision.snapshot import build_from_repo, load_built_snapshot
from decision.templates import load_catalogue
from pipeline import agent_copy, brand, coverage, entity, landing_chrome, social_cards
from pipeline.load import load_models

SOFTWARE_ENGINEERING = "software_engineering"
MONTHLY_TASKS = 10_000
#: The hero headline is the tagline (MODEL-470, Jamie 2026-11-25). The router
#: line and the one sentence follow it, in the order pipeline/surface_lint.py
#: requires.
HEADLINE = entity.TAGLINE
TITLE = entity.TITLE
DESCRIPTION = f"{entity.ONE_SENTENCE} Nobody pays to rank higher."
GH = "https://github.com/turbobeest/modelspec/blob/main/"
#: Each element of an analysis of alternatives, what ModelSpec does for it,
#: and where to check it. Every row is a live capability; the proof is the
#: method page, the contract or the published terms.
ANALYSIS = (
    ("Requirements", "Must conditions are hard gates. A model that fails one is "
     "excluded, and stays on the board as excluded.", "/method/#must-prefer"),
    ("Weighted criteria", "Prefer weights order the models that passed. They never "
     "remove one.", "/method/#must-prefer"),
    ("Alternatives screened, with reasons", "Every candidate is ranked, excluded with "
     "the reason, or listed as may qualify with the fact that's missing.",
     "/method/#unknown"),
    ("Measures of effectiveness", "Ability per domain, estimated from every admitted "
     "benchmark, with who measured each result.", "/method/#estimate"),
    ("Uncertainty", "A range on every estimate, and bands that say when the evidence "
     "can't separate the top models.", "/method/#ties"),
    ("Sensitivity", "Tipping points, near misses, and which condition to relax when "
     "nothing qualifies.", GH + "docs/decision-contract.md#the-decision"),
    ("Cost", "Cost per task at your token counts, plan break-even, and what you "
     "already pay for.", GH + "docs/decision-contract.md#access-and-plans-model-200"),
    ("Audit trail", "A signed snapshot, a spec hash and a decision ID. The same "
     "spec and contract reproduce an answer while that snapshot is available. "
     "The hosted API serves only its current snapshot; an older pin is refused. "
     "Retry with latest for a new answer and keep the "
     "original decision for your records.", "/method/#reproducible"),
    ("Independence", "No referral fees, no paid placement. The commitment is "
     "published, and checkable as data.", "/legal/neutrality/"),
)
ASSET_DIR = "landing-assets"
DATA_ID = "landing-data"
DECIDE_PATH = "/decide/details/"
#: The landing's tie is /decide's answer to this question: coding alone, over
#: every priced text generator.
TIE_SPEC = {
    "spec_version": 1,
    "where": ["model.class = text-generator", f"{COST_PER_TASK} >= 0"],
    "optimize": {"max": SOFTWARE_ENGINEERING},
    "explain": "none",
    "limit": 1,
}
DECIDE_QUERY_KEYS = ("demo", "estate", "layout", "simulate", "theme")
DECIDE_HASH_KEYS = ("s",)


def has_decide_state(search: str, hash_value: str) -> bool:
    """Whether a former-root URL carries state read by the decide app."""
    query = {key for key, _ in parse_qsl(search.removeprefix("?"), keep_blank_values=True)}
    fragment = {key for key, _ in parse_qsl(hash_value.removeprefix("#"), keep_blank_values=True)}
    return bool(query.intersection(DECIDE_QUERY_KEYS) or fragment.intersection(DECIDE_HASH_KEYS))


@dataclass(frozen=True)
class PlotModel:
    id: str
    name: str
    cost: float
    estimate: float
    low: float
    high: float
    #: In the leader's band: /decide's ``bands.best`` for coding alone.
    tied: bool
    #: Not enough evidence yet: /decide's ``bands.thin``.
    thin: bool = False


@dataclass(frozen=True)
class TemplateRoute:
    id: str
    name: str
    model: str
    cost: float


@dataclass(frozen=True)
class PlotAxes:
    cost_min: float
    cost_max: float
    cost_ticks: tuple[float, ...]
    capability_min: float
    capability_max: float
    capability_ticks: tuple[float, ...]


@dataclass(frozen=True)
class LandingData:
    as_of: str
    benchmark_count: int
    task_input_tokens: int
    task_output_tokens: int
    monthly_tasks: int
    models: tuple[PlotModel, ...]
    leader_id: str
    cheapest_id: str
    ratio: float
    leader_monthly: float
    cheapest_monthly: float
    monthly_gap: float
    routes: tuple[TemplateRoute, ...]
    template_count: int
    axes: PlotAxes
    coverage: dict[str, Any]
    #: /decide's ``bands.band_probability``: the P(score >= the leader's) that
    #: puts a model in the leader's band.
    band_probability: float = BAND_PROBABILITY
    #: The cheapest tied model's ``p_beats_leader``; None when it is the leader.
    cheapest_p: float | None = None
    #: The build's ``built_at`` instant: provenance only, never a data date (MODEL-615).
    built_at: str | None = None

    @property
    def leader(self) -> PlotModel:
        return next(model for model in self.models if model.id == self.leader_id)

    @property
    def cheapest(self) -> PlotModel:
        return next(model for model in self.models if model.id == self.cheapest_id)

    @property
    def tie(self) -> tuple[PlotModel, ...]:
        return tuple(model for model in self.models if model.tied)


def _offering_id(result: Any) -> str | None:
    offering = result.offering
    if not offering.provider:
        return None
    return f"{offering.provider}/{offering.model}/{offering.region}/{offering.tier}"


def _from_dict(raw: dict[str, Any]) -> LandingData:
    return LandingData(
        **{key: value for key, value in raw.items() if key not in {"models", "routes", "axes"}},
        models=tuple(PlotModel(**row) for row in raw["models"]),
        routes=tuple(TemplateRoute(**row) for row in raw["routes"]),
        axes=PlotAxes(**(raw["axes"] | {
            "cost_ticks": tuple(raw["axes"]["cost_ticks"]),
            "capability_ticks": tuple(raw["axes"]["capability_ticks"]),
        })),
    )


def _nice_values(low: float, high: float) -> tuple[float, ...]:
    """Return 1-2-5 ticks inside a positive range."""
    values: list[float] = []
    for exponent in range(math.floor(math.log10(low)) - 1,
                          math.ceil(math.log10(high)) + 2):
        magnitude = 10 ** exponent
        values.extend(factor * magnitude for factor in (1, 2, 5))
    return tuple(value for value in values if low <= value <= high)


def _linear_ticks(low: float, high: float, target: int = 5) -> tuple[float, ...]:
    span = high - low
    rough_step = span / target
    magnitude = 10 ** math.floor(math.log10(rough_step))
    step = next(factor * magnitude for factor in (1, 2, 5, 10)
                if factor * magnitude >= rough_step)
    first = math.ceil(low / step) * step
    count = math.floor((high - first) / step) + 1
    return tuple(round(first + index * step, 12) for index in range(count))


def _plot_axes(models: list[PlotModel]) -> PlotAxes:
    costs = [model.cost for model in models]
    log_low, log_high = math.log(min(costs)), math.log(max(costs))
    log_span = log_high - log_low
    log_padding = log_span * 0.08 if log_span else math.log(1.5)
    cost_min = math.exp(log_low - log_padding)
    cost_max = math.exp(log_high + log_padding)

    capability_low = min(model.low for model in models)
    capability_high = max(model.high for model in models)
    capability_span = capability_high - capability_low
    capability_padding = capability_span * 0.08 if capability_span else 0.5
    capability_min = capability_low - capability_padding
    capability_max = capability_high + capability_padding
    return PlotAxes(
        cost_min=cost_min,
        cost_max=cost_max,
        cost_ticks=_nice_values(cost_min, cost_max),
        capability_min=capability_min,
        capability_max=capability_max,
        capability_ticks=_linear_ticks(capability_min, capability_max),
    )


def _input_digest(root: Path, as_of: date) -> str:
    digest = hashlib.sha256(as_of.isoformat().encode())
    for name in ("models", "offerings", "benchmarks", "verification", "registry", "decision"):
        base = (root / name).resolve()
        for path in sorted(item for item in base.rglob("*") if item.is_file()):
            digest.update(name.encode())
            digest.update(path.relative_to(base).as_posix().encode())
            digest.update(path.read_bytes())
    digest.update(Path(__file__).read_bytes())
    for path in ("pipeline/coverage.py", "pipeline/class_export.py", "api/classes.py",
                 "premier/slice-1.yaml"):
        digest.update((root / path).read_bytes())
    return digest.hexdigest()


@lru_cache(maxsize=4)
def _build_data(root_value: str, as_of: date, today: date, _digest: str) -> LandingData:
    root = Path(root_value)
    # A provider's later shutdown or reroute is public; the frozen image cannot
    # show it, so the build day's lifecycle notices drop those offerings (MODEL-629).
    snapshot = build_from_repo(root, premier=None, as_of=as_of, gate=False,
                               prepare=lifecycle_notices.public_filter(root, today))
    # This snapshot never leaves the build process. Check its content hash, but
    # do not sign it or require a publisher signature meant for public clients.
    loaded = load_built_snapshot(snapshot, source="landing-page build")
    cards = {model.model_id: model for model in load_models(root)}

    registry = default()
    # The same bands /decide answers with (MODEL-206), over the priced text
    # generators with a coding estimate: a model without a price or an
    # estimate may qualify, and is not plotted.
    coding = decide(parse_spec(TIE_SPEC, facets=registry.facet), loaded, facets=registry.facet)
    if coding.bands is None or coding.bands.leader is None:
        raise ValueError("the landing page has no priced text model with enough coding evidence")
    bands = coding.bands
    best = {entry.model for entry in bands.best}
    thin = {entry.model for entry in bands.thin}
    rows = [
        PlotModel(
            id=entry.model,
            name=cards[entry.model].display_name,
            cost=entry.cost_per_task,
            estimate=entry.estimates[0].value,
            low=entry.estimates[0].interval[0],
            high=entry.estimates[0].interval[1],
            tied=entry.model in best,
            thin=entry.model in thin,
        )
        for entry in (*bands.best, *bands.rest, *bands.thin)
    ]
    leader = next(model for model in rows if model.id == bands.leader)
    tie = [model for model in rows if model.tied]
    cheapest = min(tie, key=lambda model: (model.cost, -model.estimate, model.id))

    catalogue = load_catalogue(registry=registry)
    # One route per category (MODEL-204), its Balanced tier when that answers.
    tier_order = ["balanced", *(tier["id"] for tier in catalogue["tiers"] if tier["id"] != "balanced")]
    routes: list[TemplateRoute] = []
    template_count = 0
    for category in catalogue["categories"]:
        members = sorted(
            (row for row in catalogue["templates"] if row["category"] == category["id"]),
            key=lambda row: tier_order.index(row["tier"]),
        )
        for template in members:
            spec = parse_spec(template["spec"] | {"explain": "none", "limit": 1},
                              facets=registry.facet)
            answer = decide(spec, loaded, facets=registry.facet)
            if answer.results:
                break
        else:
            continue
        template_count += 1
        result = answer.results[0]
        candidate = _offering_id(result)
        task_view = with_computed(loaded, spec.task_tokens or DEFAULT_TASK_TOKENS)
        computed = task_view.computed(candidate, COST_PER_TASK) if candidate else None
        if computed is None:
            continue
        routes.append(TemplateRoute(
            id=template["id"],
            name=template["name"],
            model=cards[result.offering.model].display_name,
            cost=computed.value,
        ))

    cheapest_p = next(entry.p_beats_leader for entry in bands.best if entry.model == cheapest.id)
    leader_monthly = leader.cost * MONTHLY_TASKS
    cheapest_monthly = cheapest.cost * MONTHLY_TASKS
    return LandingData(
        as_of=as_of.isoformat(),
        benchmark_count=len({
            str(item.get("benchmark"))
            for item in loaded.capability_items.values()
            if any(domain == SOFTWARE_ENGINEERING for domain, _ in item.get("domains", ()))
        }),
        task_input_tokens=DEFAULT_TASK_TOKENS.input,
        task_output_tokens=DEFAULT_TASK_TOKENS.output,
        monthly_tasks=MONTHLY_TASKS,
        models=tuple(sorted(rows, key=lambda model: model.id)),
        leader_id=leader.id,
        cheapest_id=cheapest.id,
        ratio=round(leader.cost / cheapest.cost, 1),
        leader_monthly=leader_monthly,
        cheapest_monthly=cheapest_monthly,
        monthly_gap=leader_monthly - cheapest_monthly,
        routes=tuple(routes),
        template_count=template_count,
        axes=_plot_axes(rows),
        band_probability=bands.band_probability,
        cheapest_p=cheapest_p,
        coverage=coverage.from_repo(root, as_of),
    )


def build_data(root_value: str, as_of: date, withdrawn_on: date | None = None) -> LandingData:
    """Compute landing facts once per repository input set, across build workers.

    ``withdrawn_on`` is the site's build day, for provider lifecycle notices (MODEL-629); without one,
    today's UTC date.
    """
    root = Path(root_value).resolve()
    today = withdrawn_on or lifecycle_notices.today()
    digest = hashlib.sha256(f"{_input_digest(root, as_of)}:{today.isoformat()}".encode()).hexdigest()
    cache = Path(tempfile.gettempdir()) / f"modelspec-landing-{digest}.json"
    lock = cache.with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if cache.is_file():
            return _from_dict(json.loads(cache.read_text(encoding="utf-8")))
        data = _build_data(str(root), as_of, today, digest)
        temporary = cache.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(asdict(data), ensure_ascii=False), encoding="utf-8")
        temporary.replace(cache)
        return data
    finally:
        os.close(descriptor)


def _money(value: float, decimals: int = 0) -> str:
    return f"${value:,.{decimals}f}"


def _compact_count(value: int) -> str:
    if value >= 1_000 and value % 1_000 == 0:
        return f"{value // 1_000}K"
    return f"{value:,}"


def render(data: LandingData, *, variant: Literal["live", "holding"]) -> str:
    """Render one page. Only the board state and indexing metadata vary."""
    leader, cheapest = data.leader, data.cheapest
    tied_others = len(data.tie) - 1
    board = (f'<a class="button primary" href="{DECIDE_PATH}">Open the board</a>' if variant == "live"
             else '<span class="board-status">Board opening soon</span>')
    board_compact = (f'<a class="button primary" href="{DECIDE_PATH}">Open the board</a>'
                     if variant == "live" else '<span class="board-status">Board opening soon</span>')
    # The hero leads with the agent path (the paid machine tier); the free
    # board is the secondary action. The nav keeps its own board button.
    board_alt = (f'<a class="button board-alt" href="{DECIDE_PATH}">Open the board</a>'
                 if variant == "live" else '<span class="board-status">Board opening soon</span>')
    board_alt_compact = (f'<a class="button board-alt" href="{DECIDE_PATH}">Board</a>'
                         if variant == "live" else '<span class="board-status">Board opening soon</span>')
    install = agent_copy.install_html()
    guide_href = "/agents.md"
    canonical = '<link rel="canonical" href="https://modelspec.dev/">\n'
    robots = ''
    forward = ""
    if variant == "live":
        query_keys = json.dumps(DECIDE_QUERY_KEYS, separators=(",", ":"))
        hash_keys = json.dumps(DECIDE_HASH_KEYS, separators=(",", ":"))
        forward = (
            "<script>(()=>{const u=new URL(location.href),"
            f"q={query_keys},h={hash_keys};"
            "if(q.some(k=>u.searchParams.has(k))||h.some(k=>"
            "new URLSearchParams(u.hash.slice(1)).has(k)))"
            f"location.replace('{DECIDE_PATH}'+u.search+u.hash)"
            "})()</script>\n"
        )
    routes = "".join(
        '<div class="route"><span class="ticket">T-{0:04d}</span><span class="template">{1}</span>'
        '<span>{2}</span><span class="route-cost">{3}</span></div>'.format(
            4812 + index, html.escape(route.id), html.escape(route.model),
            _money(route.cost, 3))
        for index, route in enumerate(data.routes)
    )
    options = "".join(
        f'<option value="{html.escape(model.id)}">{html.escape(model.name)}</option>'
        for model in sorted(data.models, key=lambda model: model.name)
    )
    payload = json.dumps(asdict(data), separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")
    date_label = date.fromisoformat(data.as_of).strftime("%-d %B %Y")
    built_label = f" · site built {html.escape(data.built_at[:10])}" if data.built_at else ""
    task_label = (f"{_compact_count(data.task_input_tokens)} in / "
                  f"{_compact_count(data.task_output_tokens)} out")
    trust_source = (
        '<h3>Every number is one click from its source.</h3><p>Which benchmark, which date, '
        "who ran it. Independent results sit beside the lab's own claims, and each is labelled.</p>"
        if variant == "live" else
        '<h3>Every number has a source.</h3><p>Which benchmark, which date, who ran it. '
        'When the board opens, each one is a click away.</p>'
    )
    if cheapest.id == leader.id:
        receipt_why = (f"On coding alone, {html.escape(leader.name)} has the top estimate, and "
                       "it is also the cheapest of the models the evidence can't separate from it.")
    elif data.cheapest_p is None:
        receipt_why = (f"On coding alone, the evidence can't say {html.escape(leader.name)} is "
                       f"better than {html.escape(cheapest.name)}.")
    else:
        receipt_why = (f"On coding alone, the evidence gives {html.escape(cheapest.name)} a "
                       f"{data.cheapest_p:.0%} chance of scoring at least as well as "
                       f"{html.escape(leader.name)}. At {data.band_probability:.0%} or more, the evidence "
                       "can't separate two models, so the board lists both as best for coding.")
    analysis = "".join(
        f'<li><b>{html.escape(element)}</b><span>{html.escape(what)}</span>'
        f'<a href="{html.escape(proof)}">Check it</a></li>'
        for element, what, proof in ANALYSIS
    )
    lead = entity.linked(entity.ONE_SENTENCE, {
        "your requirements": "/method/#must-prefer",
        "sourced benchmarks": "/method/#estimate",
        "real costs": f"{GH}docs/decision-contract.md#cost-per-task",
        "shows its work": "/method/",
    })
    headline = html.escape(HEADLINE, quote=False)
    router_line = html.escape(entity.ROUTER_LINE, quote=False)
    coverage_copy = html.escape(coverage.summary(data.coverage))
    providers_copy = html.escape(coverage.provider_summary(data.coverage))
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">{forward}<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{TITLE}</title>
<meta name="description" content="{DESCRIPTION}">
{robots}{canonical}{brand.head_links()}{social_cards.social_meta_for_page("/", data, description=DESCRIPTION)}<link rel="stylesheet" href="/{ASSET_DIR}/landing.css">{landing_chrome.lockup_style()}</head>
<body><div class="axis" aria-hidden="true"></div>
<header>{landing_chrome.lockup(href=None)}<nav><a href="#receipt">What it costs you</a><a href="#routers">Routers</a><a href="#teams">For teams</a><a href="#agents">For agents</a><a href="/pricing/">Pricing</a><a href="#pick-a-model">Test your pick</a>{board}</nav></header>
<main><section class="hero"><div class="hero-copy"><h1>{headline}</h1>
<p class="subline">{router_line}</p>
<p class="close">{lead} When one model wins, it says so. When the evidence can't separate them, it <a href="/method/#ties">says that too</a>, and returns the tie. <a href="/legal/neutrality/">Nobody pays to rank higher.</a></p>
<div class="actions"><a class="button cta-agents" href="#agents">Give it to your agents</a>{board_alt}</div></div>
<figure class="plot"><div class="chips" aria-hidden="true"><span data-stage="1">The top estimate</span><span data-stage="2">Can't be told apart from it</span><span data-stage="3">The cheapest of those</span></div>
<svg id="plot" viewBox="0 0 680 560" role="img" aria-label="{html.escape(cheapest.name)} is in the tie at {_money(cheapest.cost, 3)} a task: {data.ratio:.1f}× less."></svg>
<figcaption id="plot-caption"></figcaption></figure></section>
<section class="receipt" id="receipt"><div><h2><span class="desktop-only">Same job. </span>Tied on the evidence. {_money(data.monthly_gap)} a month apart.</h2>
<p>{receipt_why} At {data.monthly_tasks:,} tasks a month, {html.escape(leader.name)} costs {_money(data.leader_monthly)}. {html.escape(cheapest.name)} costs {_money(data.cheapest_monthly)}.</p>
<p class="note">Published prices, data as of {date_label}. Your token counts change the numbers, and the board does the arithmetic in the open.</p></div>
<div class="paper"><b>One month of coding tasks</b><span>{data.monthly_tasks:,} tasks · {task_label}</span><hr>
<div><span>{html.escape(leader.name)}</span><span>{_money(data.leader_monthly, 2)}</span></div><small>{_money(leader.cost, 3)} × {data.monthly_tasks:,}</small>
<div><span>{html.escape(cheapest.name)}</span><span>{_money(data.cheapest_monthly, 2)}</span></div><small>{_money(cheapest.cost, 3)} × {data.monthly_tasks:,}</small><hr>
<div><b>Difference</b><b>{_money(data.monthly_gap, 2)}</b></div><div class="green"><span>Evidence separates them?</span><span>No</span></div></div></section>
<section class="routers" id="routers"><div class="routers-head"><p class="kicker">How ModelSpec compares to a router</p><h2>Different job, different layer. Use both.</h2><p>A router answers one question per request. ModelSpec answers the question before it: which models are worth routing to at all, and why.</p></div>
<table><thead><tr><th scope="col"><span class="visually-hidden">Compared on</span></th><th scope="col">A router</th><th scope="col">ModelSpec</th></tr></thead><tbody>
<tr><th scope="row">The question</th><td>Which model for this request?</td><td>Which models belong on the list, and why?</td></tr>
<tr><th scope="row">When it runs</th><td>On each request, as it happens.</td><td>When you choose or review a model, or once per task for an agent.</td></tr>
<tr><th scope="row">Where it sits</th><td>In your request path.</td><td>Outside it. <a href="/method/#dont">Your tokens go to the provider directly, and no prompts are kept.</a></td></tr>
<tr><th scope="row">What you get back</th><td>A call routed to one model.</td><td>A decision: the models that qualify, the ones screened out and why, how sure the evidence is, and <a href="{GH}docs/decision-contract.md#the-decision">what would change the answer</a>.</td></tr>
</tbody></table>
<p class="routers-close">Decide what's worth routing to. Then let your router choose among those, request by request.</p></section>
<section class="teams" id="teams"><div><p class="kicker">For teams and buyers</p><h2>An analysis of alternatives, for every model choice.</h2><p>When someone asks why you're on that model, the answer is a record, not a hunch: requirements, criteria, the alternatives and why each fell away, the evidence, its uncertainty and the cost. Each part links to how it works.</p></div>
<ol class="analysis">{analysis}</ol></section>
<section class="coverage" id="coverage"><h2>What the board covers.</h2><p>{coverage_copy}</p><details><summary>Classes and offerings</summary>{coverage.table(data.coverage)}<p>{providers_copy}</p></details><p><a href="/api/coverage.json">Generated coverage, keyless</a>. Catalogue presence does not establish decision coverage.</p></section>
<section class="agents" id="agents"><div><h2>The right model for every role in your agent stack.</h2>
<p>One call per role picks the model that fits it, explains why, and gives <a href="/method/#reproducible">the same answer every time for the same facts</a>.</p>
<div class="install-row">{install}<a href="{guide_href}">Read the agent guide</a></div><p class="note">Machine access requires an API key.</p></div>
<div class="terminal"><div class="terminal-title">orchestrator — routing today's tickets</div><div class="routes">{routes}<div class="route-total"><span>same answer for the same spec and snapshot, every time</span><span>{len(data.routes)} of {data.template_count} templates · the others' top result has no published price</span></div></div></div></section>
<section class="challenge" id="pick-a-model"><h2>Think you know the best coding model?</h2><form id="pick-form"><label for="model-pick"><span class="desktop-only">Put your pick on the board. See exactly where it lands, and why.</span><span class="mobile-only">Put your pick on the board and see where it lands.</span></label><div><select id="model-pick">{options}</select><button type="submit">Check my pick</button></div><output id="pick-result" aria-live="polite">Choose a model to compare with the top estimate.</output></form></section>
<section class="trust"><div>{trust_source}<a href="/method/">How we decide</a></div><div><h3>Unknown means unknown.</h3><p>A model with no published answer to your question stays on the board as "may qualify". It never becomes a zero, and it never quietly disappears.</p><a href="/method/#unknown">How unknowns work</a></div><div><h3>Nobody pays to rank higher.</h3><p>No referral fees, no paid placement, no sponsored slots. It's a published commitment you can check.</p><a href="/legal/neutrality/">Read the commitment</a></div></section></main>
<footer><span>© Sparks &amp; Sawdust LLC</span><a href="/method/">How we decide</a><a href="/pricing/">Pricing</a>{"".join(landing_chrome.legal_footer_links())}<a href="/brand/">Brand</a><span class="snapshot">Data as of {data.coverage['as_of']} · {data.coverage['board']['models']} decidable models · coding plot: {len(data.models)} models, {data.benchmark_count} benchmarks{built_label}</span></footer>
<div class="sticky"><a class="button cta-agents" href="#agents">Agents</a>{board_alt_compact}</div>
<script id="{DATA_ID}" type="application/json">{payload}</script><script src="/{ASSET_DIR}/landing.js" defer></script></body></html>\n'''


def extract_data(page: str) -> LandingData:
    start = page.index(f'<script id="{DATA_ID}" type="application/json">')
    start = page.index(">", start) + 1
    end = page.index("</script>", start)
    raw = json.loads(page[start:end])
    return _from_dict(raw)


def write(tree: Path, data: LandingData, *, variant: Literal["live", "holding"]) -> None:
    target = tree
    target.mkdir(parents=True, exist_ok=True)
    (target / "index.html").write_text(
        render(data, variant=variant), encoding="utf-8")
    assets = tree / ASSET_DIR
    assets.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parent / "landing_assets"
    for name in ("landing.css", "landing.js"):
        (assets / name).write_bytes((source / name).read_bytes())
