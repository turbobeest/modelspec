"""The terms, the neutrality commitment and the privacy statement (MODEL-70).

Three things are worth a test here, and they are not the prose.

1. **The commitment is fetchable as data, without a key.** It rides in
   `ranking_policy()`, so it reaches `/api/rank/profiles.json` — a static file
   on Cloudflare Pages with no auth in front of it — and the `policy` block of
   every rank response. An agent that cannot verify a claim has to trust it, and
   a neutrality claim that has to be trusted is worth what any such claim is
   worth.
2. **The prose and the JSON cannot drift.** The honest-broker rule has to appear
   verbatim in the published terms, and the pledge verbatim in the published
   commitment. One string, asserted in both places, so editing the constant
   without editing the document (or the reverse) fails here rather than on a
   customer's reading of a term we no longer keep.
3. **Nothing claims a capability that is not shipped, and what is shipped is
   described as it is.** The documents were adopted as v1.0 on 2026-09-19. The
   billing terms are checked against `api/worker/tiers.json`, the privacy
   statement against what the Worker binds and writes, and outcome logging by
   the service and x402 must stay described as not live until they are.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from api.ranking.engine import (
    HONEST_BROKER_RULE,
    LEGAL_BASE_URL,
    MIN_BENCHMARK_COUNT,
    MIN_BENCHMARK_COVERAGE,
    NEUTRALITY_PLEDGE,
    VENDOR_PURCHASE_RULE,
    neutrality_commitment,
    ranking_policy,
)
from pipeline import legal

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = legal.source_dir(REPO_ROOT)


def _text(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


TERMS = _text("terms-of-service.md")
NEUTRALITY = _text("neutrality.md")
PRIVACY = _text("privacy.md")


def flat(text: str) -> str:
    """Collapse the source wrapping, so a reflowed paragraph is not a failure."""
    return " ".join(text.split())


FLAT_TERMS = flat(TERMS)
FLAT_NEUTRALITY = flat(NEUTRALITY)
FLAT_PRIVACY = flat(PRIVACY)


# ── the machine-readable half ────────────────────────────────────────────────

def test_the_commitment_rides_with_the_floors() -> None:
    """Same object as the numbers it constrains, or a caller has to fetch twice."""
    policy = ranking_policy()
    assert policy["min_benchmark_coverage"] == MIN_BENCHMARK_COVERAGE
    assert policy["min_benchmark_count"] == MIN_BENCHMARK_COUNT
    neutrality = policy["neutrality"]
    assert neutrality["rule"] == HONEST_BROKER_RULE
    assert neutrality["pledge"] == NEUTRALITY_PLEDGE
    assert neutrality["operator"] == "Sparks & Sawdust LLC"
    assert neutrality["permanent"] is True


@pytest.mark.parametrize("assertion", [
    "accepts_referral_fees",
    "accepts_paid_placement",
    "accepts_provider_paid_visibility",
    "proxies_inference_tokens",
    "stores_customer_prompts",
    "conceals_purchases_from_catalogued_vendors",
    "lets_supplier_models_write_supplier_cards",
])
def test_every_neutrality_assertion_is_false(assertion: str) -> None:
    """Each is a thing the service does not do. A true value is a different product."""
    assert neutrality_commitment()["assertions"][assertion] is False


def test_neutrality_covers_the_stages_where_a_lean_would_hide() -> None:
    """Refusing payment is the easy half; a tie-break nobody audits is the other."""
    stages = set(neutrality_commitment()["source_neutral_at"])
    assert {"ranking", "tie_breaks", "hosting_suggestions", "route_advice"} <= stages


def test_buying_from_a_catalogued_vendor_is_published_as_data() -> None:
    """Neutrality 1.1. The pledge covers money coming in; this covers money going
    out, to a vendor the catalogue also documents."""
    commitment = neutrality_commitment()
    assert commitment["vendor_purchases"] == VENDOR_PURCHASE_RULE
    assert ranking_policy()["neutrality"]["vendor_purchases"] == VENDOR_PURCHASE_RULE


def test_the_vendor_purchase_assertions_are_held_by_code() -> None:
    """Each published `false` is a mechanism, not a promise.

    `conceals_purchases_from_catalogued_vendors`: every vendor in
    `schema/suppliers.py` gets a disclosure on its card page, derived from the
    same table. `lets_supplier_models_write_supplier_cards`: the guard in
    `scripts/attribution.py` protects exactly that table and refuses any listing
    that puts a supplier in play. `tests/test_attribution.py` tests the refusals
    end to end; this ties them to the published assertions.
    """
    from types import SimpleNamespace

    from pipeline.render import supplier_disclosure
    from schema.suppliers import SUPPLIERS
    from scripts import attribution

    assert SUPPLIERS, "the table is empty, so the assertions would hold vacuously"
    assert attribution.SUPPLIER_SLUGS == frozenset(SUPPLIERS)
    for slug in SUPPLIERS:
        disclosure = supplier_disclosure({"provider": slug})
        assert "Disclosure." in disclosure, slug
        assert 'href="/legal/neutrality/"' in disclosure, slug
        listing = SimpleNamespace(candidates=[slug], vendor=None)
        assert attribution.supplier_conflict(listing) == slug
        on_page = SimpleNamespace(candidates=[], vendor=slug)
        assert attribution.supplier_conflict(on_page) == slug
    assert supplier_disclosure({"provider": "not-a-supplier"}) == ""
    assert callable(attribution.apply_policy)


def test_the_commitment_survives_json_serialisation() -> None:
    """It is published as JSON, so it has to be JSON — no sets, no tuples, no dates."""
    round_tripped = json.loads(json.dumps(neutrality_commitment(), sort_keys=True))
    assert round_tripped == json.loads(json.dumps(neutrality_commitment(), sort_keys=True))
    assert round_tripped["rule"] == HONEST_BROKER_RULE


def test_a_caller_cannot_mutate_the_published_commitment() -> None:
    """`ranking_policy()` is embedded in many reports; a shared dict would leak edits."""
    first = ranking_policy()
    first["neutrality"]["assertions"]["accepts_paid_placement"] = True
    assert ranking_policy()["neutrality"]["assertions"]["accepts_paid_placement"] is False


def test_the_exported_profiles_carry_the_commitment(tmp_path: Path) -> None:
    """`/api/rank/profiles.json` is the keyless copy. This is the acceptance criterion."""
    from pipeline.ranking import write_export
    from schema.graph import derive_graph

    write_export(tmp_path, [], derive_graph([], {}), {"commit": "test"})
    published = json.loads((tmp_path / "profiles.json").read_text(encoding="utf-8"))
    neutrality = published["ranking_policy"]["neutrality"]
    assert neutrality["rule"] == HONEST_BROKER_RULE
    assert neutrality["pledge"] == NEUTRALITY_PLEDGE
    # Next to the floors, in the same object, so one fetch answers both.
    assert published["ranking_policy"]["min_benchmark_coverage"] == MIN_BENCHMARK_COVERAGE


def test_the_rank_endpoint_publishes_the_commitment_too() -> None:
    """An agent should read the commitment out of the answer it acted on."""
    import sys
    sys.path.insert(0, str(REPO_ROOT / "api" / "worker" / "src"))
    try:
        import rank_service as service
    finally:
        sys.path.pop(0)
    assert service.ranking_policy()["neutrality"]["rule"] == HONEST_BROKER_RULE


# ── prose that has to match the data ─────────────────────────────────────────

def test_the_honest_broker_rule_appears_verbatim_in_the_terms() -> None:
    """The ticket's own acceptance criterion, and the reason the ticket exists."""
    assert flat(HONEST_BROKER_RULE) in FLAT_TERMS


def test_the_rule_and_the_pledge_appear_verbatim_in_the_commitment() -> None:
    assert flat(HONEST_BROKER_RULE) in FLAT_NEUTRALITY
    assert flat(NEUTRALITY_PLEDGE) in FLAT_NEUTRALITY


def test_the_vendor_purchase_rule_appears_verbatim_in_the_commitment() -> None:
    """Neutrality 1.1: the sentence in the JSON is the sentence in the document,
    and the document names the files that hold it."""
    assert flat(VENDOR_PURCHASE_RULE) in FLAT_NEUTRALITY
    for path in ("schema/suppliers.py", "scripts/attribution.py", "pipeline/render.py"):
        assert f"`{path}`" in NEUTRALITY, path
        assert (REPO_ROOT / path).is_file(), path
    for symbol in ("supplier_conflict", "apply_policy"):
        assert f"`{symbol}`" in NEUTRALITY, symbol
    for assertion in neutrality_commitment()["assertions"]:
        assert f'"{assertion}": false' in NEUTRALITY, assertion
    assert "1.1, 2026-09-23" in FLAT_NEUTRALITY


def test_the_pledge_appears_verbatim_in_the_terms() -> None:
    assert flat(NEUTRALITY_PLEDGE) in FLAT_TERMS


def test_permanently_is_not_quietly_dropped() -> None:
    """A commitment that lasts until the offer is good enough is a price."""
    assert "permanently" in NEUTRALITY_PLEDGE
    assert neutrality_commitment()["permanent"] is True


def test_the_published_urls_agree_with_where_the_pages_are_written() -> None:
    """A terms_url in the JSON that 404s is worse than no terms_url."""
    commitment = neutrality_commitment()
    by_slug = {d.slug: d for d in legal.DOCS}
    for slug, key in (("terms", "terms_url"), ("neutrality", "neutrality_url"),
                      ("privacy", "privacy_url")):
        assert commitment[key] == by_slug[slug].absolute_url("https://modelspec.dev")
    assert LEGAL_BASE_URL.endswith("/" + legal.LEGAL_ROOT)


# ── billing terms the ticket names explicitly ────────────────────────────────

def test_the_terms_say_only_successful_results_are_charged() -> None:
    assert "Only a successful result is charged" in FLAT_TERMS


def test_the_terms_price_a_rate_limit_refusal_at_nothing() -> None:
    assert "Being told to slow down costs nothing" in FLAT_TERMS


@pytest.mark.parametrize("status", ["400", "404", "422", "429", "5xx"])
def test_the_terms_name_each_uncharged_outcome(status: str) -> None:
    """Every refusal the endpoint can actually return is accounted for."""
    assert status in FLAT_TERMS


def test_the_terms_state_a_refund_position() -> None:
    assert "**6.6 Refunds.**" in FLAT_TERMS
    assert "refunded in full" in FLAT_TERMS


def test_the_operator_is_named() -> None:
    assert "Sparks & Sawdust LLC" in FLAT_TERMS
    assert "Sparks & Sawdust LLC" in FLAT_NEUTRALITY


# ── nothing claims what is not shipped ───────────────────────────────────────

def _billing_prices() -> list[dict]:
    tiers = json.loads((REPO_ROOT / "api" / "worker" / "tiers.json").read_text(encoding="utf-8"))
    return list(tiers["billing"]["prices"].values())


def test_the_terms_state_the_plans_and_packs_that_are_configured() -> None:
    """§6 names each plan and pack. Changing a price in tiers.json without
    changing the terms fails here, because the terms are what a buyer agreed to."""
    for price in _billing_prices():
        credits = f"{price['credits']:,}"
        usd = f"${price['usd']}"
        assert credits in FLAT_TERMS, (price["name"], credits)
        assert usd in FLAT_TERMS, (price["name"], usd)
        if price["kind"] == "plan":
            assert price["name"] in FLAT_TERMS
    tiers = json.loads((REPO_ROOT / "api" / "worker" / "tiers.json").read_text(encoding="utf-8"))
    assert tiers["credits"]["pack_expiry_days"] == 365
    assert "Pack credits expire 365 days after purchase" in FLAT_TERMS
    assert "do not roll over" in FLAT_TERMS
    assert "end of your current paid billing period" in FLAT_TERMS
    assert "monthly allowance goes to zero" in FLAT_TERMS


def test_the_terms_name_the_seller_processor_and_statement_descriptor() -> None:
    assert "The seller is **Sparks & Sawdust LLC**" in FLAT_TERMS
    assert "processed by Stripe" in FLAT_TERMS
    # Stripe refuses an ampersand in a statement descriptor (Jamie, 2026-09-30).
    assert "SPARKS AND SAWDUST LLC" in FLAT_TERMS
    assert "SPARKS & SAWDUST" not in FLAT_TERMS
    assert "https://modelspec.dev/pricing" in FLAT_TERMS


def test_the_terms_neither_deny_nor_promise_that_purchase_is_open() -> None:
    """`BILLING_ENABLED` decides whether Checkout is open, and it can flip without
    a terms change. The terms point at /pricing for availability instead."""
    for stale in ("no metered tier, no billing and no payment rail", "no charge exists",
                  "No price is in force", "None of this is in operation"):
        assert stale not in FLAT_TERMS, stale
    assert "Current plans, prices and availability are published at" in FLAT_TERMS


def test_the_x402_legal_revision_is_effective_on_the_flip_date() -> None:
    from pipeline.worker_flags import production_vars

    variables = production_vars(REPO_ROOT)
    assert variables["X402_ENABLED"] == "true"
    assert variables["X402_MAINNET"] == "true"
    assert IN_FORCE["terms"] in FLAT_TERMS
    assert IN_FORCE["privacy"] in FLAT_PRIVACY
    assert "Version 1.7 (2026-10-13)" in FLAT_TERMS
    assert "1.14, 2026-10-13" in FLAT_PRIVACY


@pytest.mark.parametrize("approved", [
    pytest.param(
        "Credits can also be bought by x402: a payment in USDC on the Base network, "
        "made by your software in reply to an HTTP 402 response (§6). We will not bill "
        "you under terms you did not see first.", id="T1"),
    pytest.param(
        "- **Paid access**, metered in credits and bought through Stripe or by x402 "
        "(§6). A key with credits remaining receives the paid answer, which includes "
        "our commercial-use and data-residency determinations on policy-check. A key "
        "with none left receives an HTTP 402 response that offers the credit packs "
        "for payment by x402. That response is not charged (§6.3).", id="T2"),
    pytest.param(
        "**Paying by x402.** You may instead buy a pack with USDC on the Base network "
        "under the x402 protocol. Your software signs a transfer authorization for one of "
        "the offered amounts, and we pass it to Coinbase's x402 facilitator to verify and "
        "settle. The pack's credits are added to the key that made the request only "
        "after the transfer has settled on-chain. The receiving address and the amounts "
        "are stated in the 402 response. A payment to any other address, or of any other "
        "amount, is refused and never settled. An on-chain transfer cannot be reversed "
        "by us or by you. By sending an x402 payment you accept these terms.", id="T3"),
    pytest.param(
        "There are two ways to buy them. Packs can be paid for by card through Stripe or "
        "by x402, at the same dollar price, with one USDC counted as one US dollar:", id="T4"),
    pytest.param(
        "Credits bought by x402 are refunded in USDC on Base to the originating paying "
        "wallet address only, less nothing. We do not send x402 refunds to alternate "
        "wallet addresses.", id="T5"),
    pytest.param(
        "**6.8 Taxes.** Prices are in US dollars. For pack purchases through x402, the "
        "published pack price includes any applicable tax. The price shown before you "
        "pay is the total amount you pay, including any applicable tax. For purchases "
        "through Stripe, any tax charged is shown at Checkout before you pay. You are "
        "responsible for taxes on your own side of the transaction.", id="T6"),
    pytest.param(
        "Version 1.7 (2026-10-13) adds payment by x402 in USDC on Base (§2, §6). No "
        "other term changed.", id="T7"),
])
def test_x402_terms_use_the_exact_approved_text(approved: str) -> None:
    assert approved in FLAT_TERMS


@pytest.mark.parametrize("approved", [
    pytest.param(
        "`X402_PAY_TO`, the address that receives x402 payments, is "
        "`0x69429dbEEEE7218084AB5B896788f5fCE452419C` on the Base network. It is held in a Coinbase "
        "account for Sparks & Sawdust LLC. No private key for it is in this repository.",
        id="P1"),
    pytest.param(
        "or by an x402 payment in USDC on Base, made with an API key (`X402_ENABLED` is on).",
        id="P2"),
    pytest.param(
        "When your software pays by x402 (`api/worker/src/x402.py`), it sends us a signed "
        "authorization for a USDC transfer on the Base network. It holds your wallet's "
        "public address, our receiving address, the amount, a validity window, a nonce "
        "and the signature. We do not store it. We pass it to Coinbase's x402 "
        "facilitator (`api.cdp.coinbase.com`), which verifies and settles it, and which "
        "handles it under Coinbase's own terms and privacy policy. The facilitator "
        "returns a transaction hash and the paying address. We return both to you in the "
        "`PAYMENT-RESPONSE` header and keep only what *The credit ledger* describes: the "
        "payment id, the transaction hash, the key's hash and the credits bought. We do "
        "not keep the paying address.", id="P3-payload"),
    pytest.param(
        "A settled transfer is recorded on the Base blockchain, which anyone can read "
        "and which no one can erase. Your wallet's public address, our receiving "
        "address, the amount and the time are public there, and anyone holding the "
        "transaction hash can find them. Choose the wallet you pay from with that in mind.",
        id="P3-public-transfer"),
    pytest.param(
        "Keys are enforced (`ACCESS_ENFORCED`), so a request without a key is refused "
        "with 401 before any payment is offered. Nothing is paid or recorded without a "
        "key. A separate staging copy of the API, on a `workers.dev` address that the "
        "site never calls, runs x402 on a test network for testing.", id="P3-enforcement"),
    pytest.param(
        "- **1.14, 2026-10-13.** x402 payments are live (MODEL-333). The x402 bullet "
        "moves from *Not yet live* to *What x402 payments involve*. That section "
        "discloses what the signed payment carries, that Coinbase's facilitator "
        "verifies and settles it, what we keep and do not keep, that a settlement is "
        "public on Base, and the receiving address. Keys stay enforced, so neither "
        "keyless change the earlier text predicted occurs.", id="P4"),
])
def test_x402_privacy_uses_the_exact_approved_text(approved: str) -> None:
    assert approved in FLAT_PRIVACY


def test_x402_privacy_moves_the_payment_disclosure_out_of_not_yet_live() -> None:
    before, after = PRIVACY.split("## Not yet live", 1)
    assert "## What x402 payments involve" in before
    assert "- **x402 payments.**" not in after
    assert "Coinbase Business account" not in FLAT_PRIVACY


def test_the_privacy_statement_does_not_describe_outcome_logging_as_built() -> None:
    """The service records no outcomes. Describing it as built would be the exact
    failure to avoid; MODEL-211's log is the CLI's, local and opt-in."""
    section = PRIVACY.split("## Not yet live", 1)
    assert len(section) == 2, "the privacy statement must keep a 'Not yet live' section"
    before, after = flat(section[0]), flat(section[1])
    assert "Outcome logging" not in before
    assert "Outcome logging by the service" in after
    assert "Not built" in after
    assert "The CLI keeps no log of outcomes" in after


def test_the_privacy_statement_describes_the_keyed_cli_as_distributed() -> None:
    """MODEL-307: privacy 1.10 describes the keyed CLI as shipped. The distributed
    package must carry no outcome log, which the statement says it does not have."""
    import tomllib

    before = flat(PRIVACY.split("## Not yet live", 1)[0])
    for claim in ("never uses, sends or logs your provider API keys", "connects only to `api.modelspec.dev`",
                  "it sends no telemetry", "`modelspec auth set`", "on macOS and Linux only your user can read it",
                  "on Windows it has your profile folder's permissions", "copies unchanged and never sends anywhere",
                  "`modelspec setup mcp --write`", "saves a backup of that file",
                  "the current CLI has none"):
        assert claim in before, claim
    assert "`modelspec outcome enable`" not in before
    build = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    shipped = build["tool"]["hatch"]["build"]["targets"]["wheel"]["only-include"]
    assert not [path for path in shipped if "outcome" in path or "offline" in path or "snapshot" in path]


def test_the_outcome_modules_open_no_connection() -> None:
    """"It never leaves your machine" holds only while the outcome code imports
    nothing that can reach a network. Upload is a separate, unbuilt path."""
    import ast

    network = {"socket", "ssl", "http", "urllib", "urllib3", "httpx", "requests",
               "aiohttp", "ftplib", "smtplib"}
    for name in ("outcome.py", "outcome_cmd.py"):
        tree = ast.parse((REPO_ROOT / "ops_cli" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots = {node.module.split(".")[0]}
            else:
                continue
            assert not roots & network, (
                f"ops_cli/{name} imports {sorted(roots & network)}; the privacy "
                "statement says the outcome log never leaves your machine")


def test_the_privacy_statement_names_every_browser_storage_key() -> None:
    """No cookie is set, but the decide page writes `localStorage` (MODEL-237).
    Every key a shipped page writes must be named, so a new one fails here."""
    import re

    keys = set()
    for folder in ("web", "pipeline", "site"):
        for src in (REPO_ROOT / folder).rglob("*"):
            if (src.suffix not in {".ts", ".tsx", ".html", ".js", ".mjs", ".py"}
                    or not src.is_file()
                    or {"node_modules", "__tests__", "vendor", "dist"} & set(src.parts)
                    or ".test." in src.name):
                continue
            text = src.read_text(encoding="utf-8", errors="ignore")
            for other in ("sessionStorage", "indexedDB", "document.cookie"):
                assert other not in text, (
                    f"{src.relative_to(REPO_ROOT)} uses {other}; the privacy statement "
                    "says no cookie is set and names only localStorage")
            if "localStorage.setItem" in text:
                keys |= set(re.findall(r"""["'`](modelspec-[a-z0-9-]+)["'`]""", text))
    assert {"modelspec-theme", "modelspec-estate-v1", "modelspec-alerts"} <= keys
    for key in sorted(keys):
        assert f"`{key}`" in PRIVACY, (
            f"a page writes {key!r} to localStorage and the privacy statement does not name it")
    assert "No cookies are set" in FLAT_PRIVACY


def _meter_hashes_ip_without_a_key(source: str) -> bool:
    """True when the visitor meter reads the address and no HMAC keys it."""
    return "CF-Connecting-IP" in source and "hmac" not in source.lower()


def _x402_is_on_in_production() -> bool:
    from pipeline.worker_flags import parse_jsonc

    config = parse_jsonc((REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8"))
    flag = str(config["vars"].get("X402_ENABLED", "false")).strip().lower()
    return flag not in {"", "0", "false", "no", "off"}


def test_x402_stays_off_while_keyless_visitors_are_metered_by_a_bare_ip_hash() -> None:
    """MODEL-237/241. With x402 on, keyless browser meters are named from the
    visitor id. A bare hash of the IP is reversed by enumeration, so the id must
    be keyed (`visitor.py`) and `_site_free_visitor` must go through it."""
    worker = REPO_ROOT / "api" / "worker" / "src"
    visitor_source = (worker / "visitor.py").read_text(encoding="utf-8")
    entry_source = (worker / "entry.py").read_text(encoding="utf-8")
    import ast

    tree = ast.parse(entry_source)
    meter = ast.unparse(next(n for n in ast.walk(tree)
                             if isinstance(n, ast.FunctionDef) and n.name == "_site_free_visitor"))
    assert "hashlib" not in meter and "visitor.visitor_id_for" in meter
    assert not _meter_hashes_ip_without_a_key(visitor_source)
    if _meter_hashes_ip_without_a_key(visitor_source):
        assert not _x402_is_on_in_production()


def test_the_guard_still_fails_for_a_meter_with_no_key() -> None:
    bare = 'def f(r):\n    return sha256(r.headers.get("CF-Connecting-IP"))'
    assert _meter_hashes_ip_without_a_key(bare)
    keyed = 'def f(r):\n    return hmac.new(k, r.headers.get("CF-Connecting-IP"))'
    assert not _meter_hashes_ip_without_a_key(keyed)


def test_the_visitor_key_is_documented_as_a_secret_not_a_var() -> None:
    text = (REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8")
    assert "wrangler secret put VISITOR_HMAC_KEY" in text
    assert "VISITOR_HMAC_KEY\":" not in text


def _wrangler_config() -> str:
    """`wrangler.jsonc` with its comment lines removed: what Wrangler would bind.

    A binding staged as a `//` comment is configuration waiting for a namespace,
    not a store, and the statement describes the two differently.
    """
    text = (REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8")
    return "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("//"))


def _kv_bindings(config: str) -> set[str]:
    import re
    block = re.search(r'"kv_namespaces"\s*:\s*\[(.*?)\]', config, flags=re.S)
    return set(re.findall(r'"binding"\s*:\s*"([A-Z_]+)"', block.group(1))) if block else set()


def _r2_bindings(config: str) -> set[str]:
    from pipeline.worker_flags import parse_jsonc

    parsed = parse_jsonc(config)
    buckets = list(parsed.get("r2_buckets", []))
    for env in parsed.get("env", {}).values():
        buckets.extend(env.get("r2_buckets", []))
    return {str(entry.get("binding", "")) for entry in buckets}


def test_the_privacy_statement_says_keys_are_wired_and_not_enforced() -> None:
    """MODEL-69 is wired with enforcement off. `entry.py` and `wrangler.jsonc` are
    the evidence, so check them rather than the prose alone."""
    entry = (REPO_ROOT / "api" / "worker" / "src" / "entry.py").read_text(encoding="utf-8")
    assert "access.gate(" in entry, "the access gate is no longer wired; the statement says it is"
    assert "not wired into the deployed" not in FLAT_PRIVACY
    from pipeline import worker_flags
    enforced = worker_flags.enabled(worker_flags.production_vars(REPO_ROOT), "ACCESS_ENFORCED")
    claims_off = "enforcement off" in FLAT_PRIVACY and "no key is required" in FLAT_PRIVACY
    assert enforced != claims_off, (
        "wrangler.jsonc and the privacy statement disagree about whether a key is "
        "required; whichever changed, the other has to change with it")


def test_the_privacy_statement_matches_what_the_worker_binds() -> None:
    """The statement promises nothing of a request's content is written. Keep that true.

    The Worker may bind three KV namespaces, Durable Objects, one read-only R2
    bucket (`CATALOGUE`), and no other store:

    * DETERMINATIONS — our own research, read-only from the Worker, disclosed;
    * CATALOGUE (MODEL-680) — our own versioned catalogue exports, read-only
      from the Worker, disclosed;
    * ACCESS (MODEL-69, MODEL-73) — key records, per-key counters, Stripe event
      ids, subscription rows, session pointers and keyrefs, only alongside the
      statement's section saying exactly what it holds, and described as not
      yet active for as long as the binding is staged as a comment;
    * SIGNALS (MODEL-681) — isolated release-signal queue (`release-signals/v1/*`),
      only alongside the statement's section saying exactly what it holds;
    * CREDITS (MODEL-75) — a Durable Object ledger of prepaid x402 balances and
      payment claims, only alongside the statement's section saying exactly
      what it holds.

    Any other store, any write outside the access and credits modules, or an
    access module writing anything taken from a request's body, makes the
    statement false.
    """
    worker = REPO_ROOT / "api" / "worker"
    raw = (worker / "wrangler.jsonc").read_text(encoding="utf-8")
    config = _wrangler_config()
    for binding in ("d1_databases", "queues",
                    "hyperdrive", "analytics_engine_datasets"):
        assert binding not in config, (
            f"the Worker now binds {binding}; the privacy statement says nothing "
            "from a request is written anywhere, and that has stopped being true"
        )
    r2_bound = _r2_bindings(config)
    assert r2_bound <= {"CATALOGUE"}, (
        f"an R2 bucket other than CATALOGUE is bound ({sorted(r2_bound)}); "
        "the privacy statement discloses only the read-only CATALOGUE bucket"
    )
    if "CATALOGUE" in r2_bound:
        assert "`CATALOGUE`" in FLAT_PRIVACY, (
            "the Worker binds R2 CATALOGUE and the privacy statement does not disclose it"
        )
        catalogue_section = FLAT_PRIVACY.split("`CATALOGUE`", 1)[1].split("No D1 database", 1)[0]
        assert "only ever reads" in catalogue_section, (
            "the privacy statement does not say the Worker only ever reads CATALOGUE"
        )
        assert "no code path" in catalogue_section, (
            "the privacy statement does not say no code path writes to CATALOGUE"
        )
        assert "No D1 database, queue or analytics dataset is bound." in FLAT_PRIVACY
        for src in sorted((worker / "src").glob("*.py")):
            body = src.read_text(encoding="utf-8")
            assert not re.search(r"\bCATALOGUE\.(?:put|delete)\s*\(", body), (
                f"{src.name} writes to R2 CATALOGUE; the privacy statement says it is read-only"
            )
    if "durable_objects" in config:
        assert "CreditsObject" in config and '"name": "CREDITS"' in config, (
            "a Durable Object other than CREDITS/CreditsObject is bound; "
            "the privacy statement describes that ledger and nothing else")
        for claim in ("`CREDITS`", "CreditsObject", "SHA-256 hash of",
                      "two integers", "payment claim", "transaction hash",
                      "no request body", "no IP address"):
            assert claim in FLAT_PRIVACY, (
                f"the CREDITS Durable Object is bound and the privacy statement "
                f"does not say {claim!r}")
        assert "X402_ENABLED" in FLAT_PRIVACY
    else:
        assert "CreditsObject" not in FLAT_PRIVACY or "not bound" in FLAT_PRIVACY
    bound = _kv_bindings(config)
    assert bound <= {"DETERMINATIONS", "ACCESS", "SIGNALS"}, (
        f"a KV namespace other than DETERMINATIONS, ACCESS and SIGNALS is bound ({sorted(bound)}); "
        "the privacy statement describes exactly those stores and says what is in each"
    )
    if "DETERMINATIONS" in bound:
        assert "DETERMINATIONS" in FLAT_PRIVACY, (
            "the Worker binds a store the privacy statement does not disclose")
        assert "only ever reads from it" in FLAT_PRIVACY
    if "SIGNALS" in bound:
        assert "`SIGNALS`" in FLAT_PRIVACY, (
            "the Worker binds SIGNALS and the privacy statement does not disclose it")

    # ACCESS, staged or bound, must be disclosed with what it holds.
    access_staged = '"binding": "ACCESS"' in raw
    if access_staged or "ACCESS" in bound:
        for claim in ("`ACCESS`", "SHA-256 hash of the key", "never under the key",
                      "the key value itself is never stored",
                      "Two counters per key", "no request body", "no IP address",
                      "Stripe event id", "subscription record",
                      "Checkout session pointer", "keyref", "Card data never"):
            assert claim in FLAT_PRIVACY, (
                f"the ACCESS store is configured and the privacy statement does not "
                f"say {claim!r}")
    if "ACCESS" in bound:
        assert "configured, not yet active" not in FLAT_PRIVACY, (
            "ACCESS is bound now; the statement still calls the key store not yet active")
    elif access_staged:
        assert "configured, not yet active" in FLAT_PRIVACY and "commented out" in FLAT_PRIVACY

    # Only the access modules and disclosed release-signal service write KV.
    # billing*.py decides; access_billing.py stores.
    # credits*.py mutate the Durable Object via SQL, not Workers KV.
    # feedback_service.py (MODEL-221) writes only its own FEEDBACK namespace,
    # and may exist undisclosed only while that store can never be reached:
    # see test_feedback_storage_is_unreachable_until_the_statement_covers_it.
    for src in sorted((worker / "src").glob("*.py")):
        body = src.read_text(encoding="utf-8")
        if (src.name.startswith("access") or src.name.startswith("credits")
                or src.name in ("signals_service.py", "feedback_service.py")):
            continue
        assert ".put(" not in body and ".delete(" not in body, (
            f"{src.name} writes to KV; the privacy statement says the Worker "
            "only ever reads from DETERMINATIONS")
    _assert_access_writes_only_records_and_counters(worker / "src")
    for claim in ("release signal", "model name", "provider name", "first-seen X URL",
                  "confidence", "signal id", "1, 7 and 30 days", "SIGNALS_ENABLED"):
        assert claim in FLAT_PRIVACY, (
            f"the signal service writes SIGNALS/ACCESS and the privacy statement does not say {claim!r}")


def test_feedback_storage_is_unreachable_until_the_statement_covers_it() -> None:
    """MODEL-221. The feedback endpoint ships with storage off.

    While the privacy statement says nothing of feedback, the Worker must not be
    able to keep any: `FEEDBACK_ENABLED` is off in production and staging and no
    `FEEDBACK` namespace is bound. Turning either on without adopting the
    wording in `docs/design/feedback-privacy.md` fails here. Once the statement
    discloses the store, it must name what a record holds.
    """
    import ast
    import sys

    from pipeline.worker_flags import parse_jsonc

    worker = REPO_ROOT / "api" / "worker"
    config = parse_jsonc((worker / "wrangler.jsonc").read_text(encoding="utf-8"))
    flags = [config["vars"].get("FEEDBACK_ENABLED", "false")] + [
        env.get("vars", {}).get("FEEDBACK_ENABLED", "false")
        for env in config.get("env", {}).values()]
    on = any(str(flag).strip().lower() not in {"", "0", "false", "no", "off"}
             for flag in flags)
    bound = "FEEDBACK" in _kv_bindings(_wrangler_config()) or any(
        kv.get("binding") == "FEEDBACK"
        for env in config.get("env", {}).values() for kv in env.get("kv_namespaces", []))
    disclosed = "`FEEDBACK`" in FLAT_PRIVACY
    if on or bound:
        assert disclosed, (
            "feedback storage is switched on or bound, and the privacy statement does not "
            "disclose the FEEDBACK store; adopt the wording in "
            "docs/design/feedback-privacy.md first")
        section = PRIVACY.split("### The feedback store", 1)[-1].split("\n#", 1)[0]
        assert "not yet live" not in flat(section), (
            "feedback storage is on and the statement still says it is not yet live")
    # A deploy-time `--var FEEDBACK_ENABLED:true` would dodge the check above.
    for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert "FEEDBACK_ENABLED" not in workflow.read_text(encoding="utf-8"), workflow.name
    if disclosed:
        sys.path.insert(0, str(worker / "src"))
        try:
            import feedback_service
        finally:
            sys.path.remove(str(worker / "src"))
        for name in feedback_service.STORED_FIELDS:
            assert f"`{name}`" in FLAT_PRIVACY, (
                f"a feedback record holds {name!r} and the privacy statement does not say so")

    # Whatever the switch, the service writes only a record, under a name built
    # from the receipt's hash, and two counters.
    tree = ast.parse((worker / "src" / "feedback_service.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "put"):
            target = node.args[0]
            name = (target.func.id if isinstance(target, ast.Call)
                    and isinstance(target.func, ast.Name) else
                    target.id if isinstance(target, ast.Name) else None)
            assert name in {"_record_name", "address_name", "global_name"}, ast.unparse(node)


def _assert_access_writes_only_records_and_counters(src: Path) -> None:
    """Every KV write in the access modules names a key record or a counter.

    Read from the syntax tree: each `.put(` call's first argument must be
    `storage_name(...)` (a key record, named by the key's hash) or a counter
    name built by `counter_name(...)`, and its value a record's JSON or a count.
    A write of anything else — a body, a header, a prompt — fails here.
    """
    import ast

    allowed_names = {
        "storage_name", "storage_name_from_fingerprint",
        "day_name", "minute_name", "name",
        "event_name", "session_name", "subscription_name", "keyref_name",
    }
    for module in sorted(src.glob("access*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "put" and node.args):
                continue
            target = node.args[0]
            label = (target.func.id if isinstance(target, ast.Call)
                     and isinstance(target.func, ast.Name) else getattr(target, "id", None))
            assert label in allowed_names, (
                f"{module.name}:{node.lineno} writes to KV under {ast.unparse(target)}; "
                "the privacy statement says the access store holds named record "
                "kinds only")
            if len(node.args) > 1:
                value = ast.unparse(node.args[1])
                assert ("to_json()" in value or "_used + 1" in value
                        or value == "value"), (
                    f"{module.name}:{node.lineno} writes {value} to KV; only a key "
                    "record's JSON or a count may be written")
    # And the gate is handed no part of the body: the key comes off the headers,
    # and the body reaches only the handlers that answer, never the store.
    entry = ast.parse((src / "entry.py").read_text(encoding="utf-8"))
    gate = next(node for node in ast.walk(entry) if isinstance(node, ast.Call)
                and ast.unparse(node.func) == "access.gate")
    for keyword in gate.keywords:
        names = {n.id for n in ast.walk(keyword.value) if isinstance(n, ast.Name)}
        assert not names & {"payload", "raw"}, (
            f"access.gate({keyword.arg}=...) is handed the request body")
    assert "access_keys.extract" in ast.unparse(
        next(k.value for k in gate.keywords if k.arg == "api_key"))


def test_no_access_module_writes_a_plaintext_key() -> None:
    """The key is stored only as its SHA-256 hash. A `secret` field on a record
    would be the key sitting in ACCESS until someone claims it."""
    import ast

    forbidden = {"secret", "plaintext", "api_key", "key_value"}
    src = REPO_ROOT / "api" / "worker" / "src"
    for module in sorted(src.glob("access*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                name = None
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    name = stmt.target.id
                elif (isinstance(stmt, ast.Assign) and stmt.targets
                      and isinstance(stmt.targets[0], ast.Name)):
                    name = stmt.targets[0].id
                assert name not in forbidden, (
                    f"{module.name}::{node.name} field {name!r} would store a key "
                    "value; the privacy statement says the key is stored only as "
                    "its SHA-256 hash")


def test_the_privacy_statement_discloses_cloudflare_observability() -> None:
    """It is on. A statement that says 'we log nothing' would be false by omission."""
    config = (REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8")
    assert '"observability": { "enabled": true }' in config
    assert "Workers observability is enabled" in FLAT_PRIVACY


#: Third-party script hosts a page may load, each disclosed in the privacy
#: statement. Cloudflare injects Web Analytics at the edge (MODEL-236), so it is
#: not in the source tree; it is listed so that the live smoke check or a later
#: move into the source cannot add it silently. Adding a host here is a change to
#: the privacy statement.
DISCLOSED_THIRD_PARTY_SCRIPTS = {"static.cloudflareinsights.com": "### Cloudflare Web Analytics"}
_OWN_HOSTS = {"modelspec.dev", "www.modelspec.dev", "api.modelspec.dev"}
_LOADING_RELS = {"stylesheet", "preload", "modulepreload", "preconnect", "prefetch",
                 "dns-prefetch", "icon", "manifest"}


def _third_party_hosts(text: str) -> set[str]:
    """Hosts other than ours that markup or code loads a script, style or font from."""
    import re

    found = set(re.findall(
        r"""<script\b[^>]*?\bsrc\s*=\s*["']?(?:https?:)?//([^/"'\s>]+)""", text, re.I))
    found |= set(re.findall(r"""\b(?:fetch|import)\s*\(\s*["'`]https?://([^/"'`\s]+)""", text))
    for tag in re.findall(r"<link\b[^>]*>", text, re.I):
        rel = re.search(r"""\brel\s*=\s*["']?([^"'>]+)""", tag, re.I)
        href = re.search(r"""\bhref\s*=\s*["']?(?:https?:)?//([^/"'\s>]+)""", tag, re.I)
        if rel and href and _LOADING_RELS & set(rel.group(1).lower().split()):
            found.add(href.group(1))
    return {host.lower() for host in found} - _OWN_HOSTS


def test_the_host_detector_allows_the_beacon_and_nothing_else() -> None:
    """The guard below is only as good as this detector, so prove it on the tag
    Cloudflare injects (as captured from modelspec.dev on 2026-09-29) and on the
    loads it has to refuse."""
    beacon = ('<script defer src="https://static.cloudflareinsights.com/beacon.min.js/v31" '
              'data-cf-beacon=\'{"token":"t","spa":2}\' crossorigin="anonymous"></script>')
    assert _third_party_hosts(beacon) == {"static.cloudflareinsights.com"}
    assert set(_third_party_hosts(beacon)) <= set(DISCLOSED_THIRD_PARTY_SCRIPTS)
    for load, host in (
            ('<script src="https://cdn.jsdelivr.net/npm/x.js"></script>', "cdn.jsdelivr.net"),
            ('<script async src=//www.googletagmanager.com/gtag/js></script>',
             "www.googletagmanager.com"),
            ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2">',
             "fonts.googleapis.com"),
            ('fetch("https://plausible.io/api/event", {})', "plausible.io")):
        assert _third_party_hosts(load) == {host}, load
        assert host not in DISCLOSED_THIRD_PARTY_SCRIPTS
    ours = ('<script src="/assets/decide.js"></script><link rel="canonical" '
            'href="https://modelspec.dev/decide/"><a href="https://github.com/x">x</a>'
            'fetch("https://api.modelspec.dev/v1/decide")')
    assert _third_party_hosts(ours) == set()


def test_pages_load_no_third_party_script_but_the_disclosed_beacon(tmp_path: Path) -> None:
    """MODEL-236 / MODEL-237. The statement says the pages' one third-party request
    is Cloudflare's analytics script. Any other third-party script, stylesheet or
    font in a page's source, or in a rendered legal page, fails here."""
    hits: dict[str, set[str]] = {}
    for folder in ("site", "web", "pipeline"):
        for src in (REPO_ROOT / folder).rglob("*"):
            if (src.suffix not in {".html", ".js", ".mjs", ".ts", ".tsx", ".py", ".css"}
                    or not src.is_file()
                    or {"node_modules", "__tests__", "vendor", "dist"} & set(src.parts)
                    or ".test." in src.name):
                continue
            hosts = _third_party_hosts(src.read_text(encoding="utf-8", errors="ignore"))
            if hosts - set(DISCLOSED_THIRD_PARTY_SCRIPTS):
                hits[str(src.relative_to(REPO_ROOT))] = hosts
    legal.write(tmp_path, REPO_ROOT, _build())
    for page in (tmp_path / legal.LEGAL_ROOT).rglob("*.html"):
        hosts = _third_party_hosts(page.read_text(encoding="utf-8"))
        if hosts - set(DISCLOSED_THIRD_PARTY_SCRIPTS):
            hits[str(page.relative_to(tmp_path))] = hosts
    assert hits == {}, (
        f"pages load third-party scripts the privacy statement does not disclose: {hits}")

    for host, section in DISCLOSED_THIRD_PARTY_SCRIPTS.items():
        assert section in PRIVACY, (host, section)
        assert f"`{host}`" in FLAT_PRIVACY, host
    assert "pages load nothing else from a third party" in FLAT_PRIVACY


def test_the_analytics_disclosure_states_its_purpose_and_its_limits() -> None:
    """Jamie's intent (MODEL-236): say why the beacon runs, in the short version
    and in its own section, and say that it does not identify anyone."""
    purpose = ("We want to know where our visitors come from and how they use the site, "
               "so we can make a better product. That is why we run Cloudflare Web Analytics.")
    short = flat(PRIVACY.split("## The short version", 1)[1].split("\n## ", 1)[0])
    section = flat(PRIVACY.split("### Cloudflare Web Analytics", 1)[1].split("\n## ", 1)[0])
    for text in (short, section):
        assert purpose in text
        assert "It does not tell us who you are" in text
    for claim in ("sets no cookie", "never shows us an IP address", "as our processor",
                  "https://www.cloudflare.com/web-analytics/"):
        assert claim in section, claim


def test_no_page_loads_a_font_from_a_cdn() -> None:
    """No page on either site loads a font from a CDN any more (MODEL-92, with
    explorer.html switched in MODEL-24's PR #115), so the statement must not
    disclose a Google Fonts request that no longer happens. tests/test_no_font_cdn.py
    proves the premise against the source tree and a built site."""
    from pipeline import render as r
    assert "fonts.googleapis.com" not in r.FONTS
    assert "fonts.googleapis.com" not in FLAT_PRIVACY
    assert "Google Fonts" not in FLAT_PRIVACY


def test_the_privacy_statement_claims_no_prompt_field_and_the_api_has_none() -> None:
    """'Profiles, not prompts' is architecture only while the surface has no prompt."""
    source = (REPO_ROOT / "api" / "worker" / "src" / "rank_service.py").read_text(encoding="utf-8")
    for field in ('"prompt"', "'prompt'", '"messages"', '"input_text"'):
        assert field not in source, (
            f"{field} appeared in the rank request surface; §10.2 says a request carries "
            "a profile, not a prompt, and the privacy statement says so to customers"
        )
    assert "There is no field" in FLAT_PRIVACY


def test_the_decide_contract_refuses_its_free_text_task() -> None:
    """The statement says `task`, the contract's one free-text field, is refused,
    and that fields a spec does not define are refused rather than ignored."""
    from decision import contract

    base = {"spec_version": 1, "optimize": {"max": "swe_bench_pro"}}
    assert contract.parse_spec(dict(base), facets=None).spec_version == 1
    for extra in ({"task": "summarise my contract"}, {"prompt": "hello"}):
        with pytest.raises(contract.SpecError):
            contract.parse_spec({**base, **extra}, facets=None)
    assert "`task`, is refused" in FLAT_PRIVACY


#: The version in force for each document. A change to what the service records
#: is a change to the privacy statement, and a commitment added to the neutrality
#: commitment is a change to that; each gets a new version and date rather than
#: a silent edit of the adopted one.
IN_FORCE = {
    "terms": "Version `1.8`, effective 2026-12-16.",
    "dmca": "Version `1.0`, effective 2026-10-09.",
    "neutrality": "Version `1.3`, effective 2026-09-30.",
    "privacy": "Version `1.15`, effective 2026-12-16.",
    "tester-terms": "Version `1.1`, effective 2026-12-16.",
}


def test_every_document_is_adopted_and_versioned() -> None:
    """Adopted by Sparks & Sawdust LLC on 2026-09-19 (v1.0). The version and
    date in force are at the top of each document, and no draft banner survives."""
    assert legal.DRAFT is False
    for name, text in (("terms", TERMS), ("neutrality", NEUTRALITY), ("privacy", PRIVACY),
                       ("tester-terms", _text("friends-tester-terms.md"))):
        head = flat(text[:400])
        assert IN_FORCE[name] in head, name
        assert "Adopted by Sparks & Sawdust LLC" in head, name
        assert "DRAFT" not in text, name
        assert "Not adopted" not in text, name


def test_every_document_names_a_contact_and_no_placeholder_remains() -> None:
    for name, text in (("terms", FLAT_TERMS), ("privacy", FLAT_PRIVACY)):
        assert "sales@modelspec.dev" in text, name
        assert "to be filled in" not in text, name
    # The counsel list moved to the README; the terms say plainly what they omit.
    assert "needs a lawyer before adoption" not in FLAT_TERMS
    assert "does not address" in FLAT_TERMS
    readme = flat((DOCS / "README.md").read_text(encoding="utf-8"))
    for item in ("governing law, jurisdiction and venue", "limitation of liability",
                 "indemnity", "class-action waiver", "cooling-off",
                 "sales tax and VAT", "controller/processor", "change of control"):
        assert item in readme, item
    assert "without the counsel review" in readme


# ── publication ──────────────────────────────────────────────────────────────

def _build():
    from pipeline.export import Build
    from datetime import date
    return Build(commit="0" * 40, built_at="2026-09-17T00:00:00Z", as_of=date(2026, 9, 17))


def test_every_document_renders_to_its_stable_url(tmp_path: Path) -> None:
    result = legal.write(tmp_path, REPO_ROOT, _build())
    assert result["documents"] == len(legal.DOCS)
    for doc in legal.DOCS:
        page = tmp_path / legal.LEGAL_ROOT / doc.slug / "index.html"
        assert page.is_file(), doc.url_path
        html = page.read_text(encoding="utf-8")
        assert f'<link rel="canonical" href="https://modelspec.dev{doc.url_path}">' in html


def test_the_rendered_terms_carry_the_rule_verbatim(tmp_path: Path) -> None:
    """Verbatim in the *published* page, which is what the criterion asks for."""
    legal.write(tmp_path, REPO_ROOT, _build())
    html = (tmp_path / "legal/terms/index.html").read_text(encoding="utf-8")
    # The renderer escapes and re-wraps, so compare on collapsed text with the
    # emphasis markup removed rather than on the raw bytes.
    flattened = flat(html.replace("<strong>", "").replace("</strong>", ""))
    assert flat(HONEST_BROKER_RULE) in flattened


def test_an_adopted_document_is_indexed_and_in_the_sitemap(tmp_path: Path) -> None:
    """In force: indexable, advertised in sitemap.xml, no draft banner."""
    result = legal.write(tmp_path, REPO_ROOT, _build())
    assert result["draft"] is False
    assert result["sitemap_paths"] == [d.url_path for d in legal.DOCS]
    for doc in legal.DOCS:
        html = (tmp_path / legal.LEGAL_ROOT / doc.slug / "index.html").read_text(encoding="utf-8")
        assert '<meta name="robots" content="index, follow">' in html, doc.slug
        assert "has not been adopted" not in html, doc.slug


def test_the_draft_switch_still_hides_a_draft(tmp_path: Path, monkeypatch) -> None:
    """The mechanism stays correct for a future revision published as a draft."""
    monkeypatch.setattr(legal, "DRAFT", True)
    result = legal.write(tmp_path, REPO_ROOT, _build())
    assert result["sitemap_paths"] == []
    html = (tmp_path / "legal/terms/index.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex, nofollow">' in html
    assert "has not been adopted" in html


@pytest.mark.parametrize("hidden_slug", [None, "privacy"])
def test_the_landing_page_and_every_generated_page_link_all_three(monkeypatch, hidden_slug) -> None:
    """Public legal documents stay linked; invite-only terms stay out of the chrome."""
    from dataclasses import replace

    from pipeline import render as r

    from datetime import date
    from pipeline import landing as landing_page, landing_chrome

    assert {doc.slug: doc.in_footer for doc in legal.DOCS} == {
        "terms": True, "privacy": True, "neutrality": True, "dmca": True,
        "tester-terms": False,
    }
    if hidden_slug:
        monkeypatch.setattr(legal, "DOCS", tuple(
            replace(doc, in_footer=False) if doc.slug == hidden_slug else doc
            for doc in legal.DOCS
        ))

    model = landing_page.PlotModel("model", "Model", .1, 1, 0, 2, True)
    data = landing_page.LandingData(
        "2026-09-27", 1, 40_000, 4_000, 10_000, (model,), "model", "model", 1,
        1000, 1000, 0, (), 0,
        landing_page._plot_axes([model]),
        coverage=landing_page.coverage.from_repo(REPO_ROOT, date.today()),
    )
    landing = landing_page.render(data, variant="live")
    shell = r.shell(title="t", description="d", canonical=None, body="", build=_build(),
                    site="ModelSpec", nav_links=r.MS_NAV)
    api_docs = (REPO_ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    for page in (landing, shell, landing_chrome.footer()):
        footer = re.search(r"<footer\b[^>]*>(.*?)</footer>", page, re.S)
        assert footer is not None
        for doc in legal.DOCS:
            assert (f'href="{doc.url_path}"' in footer.group(1)) == doc.in_footer, doc.slug
        for nav in re.findall(r"<nav\b[^>]*>(.*?)</nav>", page, re.S):
            assert 'href="/legal/tester-terms/"' not in nav
    for doc in legal.DOCS:
        if doc.in_footer and doc.slug != "dmca":  # API reference links the public terms
            assert f"](https://modelspec.dev{doc.url_path})" in api_docs, doc.slug


def test_a_missing_source_document_fails_the_build(tmp_path: Path) -> None:
    """A legal page that silently stops being published is the worst failure mode."""
    empty = tmp_path / "root"
    (empty / "docs" / "legal").mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        legal.write(tmp_path / "out", empty, _build())


def test_the_title_is_not_rendered_twice(tmp_path: Path) -> None:
    title, body = legal.split_title("# Terms of service\n\nSome text.\n")
    assert title == "Terms of service"
    assert "# Terms of service" not in body


def test_each_page_reaches_the_other_two(tmp_path: Path) -> None:
    legal.write(tmp_path, REPO_ROOT, _build())
    for doc in legal.DOCS:
        html = (tmp_path / legal.LEGAL_ROOT / doc.slug / "index.html").read_text(encoding="utf-8")
        for other in legal.DOCS:
            if other.slug != doc.slug:
                assert f'href="{other.url_path}"' in html


def test_the_privacy_statement_describes_what_refunds_record() -> None:
    """MODEL-106 records, per Stripe pack, the PaymentIntent id and what refunds
    and chargebacks did to its credits. The statement must say so, and must say
    that no card detail is held."""
    assert "PaymentIntent id" in FLAT_PRIVACY
    assert "chargeback" in FLAT_PRIVACY
    assert "no card detail" in FLAT_PRIVACY
    assert "1.1, 2026-09-23" in FLAT_PRIVACY


def test_the_access_model_wording_is_in_the_terms_neutrality_and_licence() -> None:
    """MODEL-249: people free, machines paid and hosted, a delayed public image.
    MODEL-307 (terms 1.3): the CLI is a keyed client of the service; still no download."""
    assert "delayed image" in FLAT_TERMS
    assert "no data download and no command-line client" not in FLAT_TERMS
    assert "We offer no data download." in FLAT_TERMS
    assert "it gets answers only from the API, with a key, and stores none of them" in FLAT_TERMS
    assert "Machine access is a paid product" in FLAT_TERMS
    assert "No account, no key, no charge" not in FLAT_TERMS
    flat_neutrality = flat(NEUTRALITY)
    assert "the sites and the CLI read" not in flat_neutrality
    assert "about nine months" in flat_neutrality
    licence = flat((REPO_ROOT / "LICENSING.md").read_text(encoding="utf-8"))
    assert "so the CLI can be embedded anywhere" not in licence
    assert "delayed public image" in licence


def test_the_privacy_statement_describes_the_keyed_visitor_id_and_the_gate_flag() -> None:
    """The production gate flag and its current privacy disclosure must agree."""
    import re

    from pipeline.worker_flags import OFF_VALUES, production_vars

    assert "HMAC-SHA256(VISITOR_HMAC_KEY, IP | UTC day)" in FLAT_PRIVACY
    body = FLAT_PRIVACY.split("## Changes")[0]  # the Changes list keeps 1.3 as history
    assert "unsalted hash of an IP address" not in body
    assert "is replaced before x402" not in body
    assert "Cloudflare Turnstile" in FLAT_PRIVACY
    current = PRIVACY.split("## Changes", 1)[0]
    live, not_live = current.split("## Not yet live", 1)
    on = str(production_vars(REPO_ROOT).get("HUMAN_GATE_ENABLED", "false")).strip().lower() not in OFF_VALUES
    if on:
        assert "### The human gate on the decide page" in live, (
            "the production human gate is on but its disclosure is not live")
        assert "The human gate on the decide page" not in not_live
        assert "not yet enabled" not in flat(current), (
            "the production human gate is on but the statement still says it is off")
    else:
        gate = current.split("The human gate on the decide page", 1)[1]
        gate = re.split(r"\n(?:#{2,3} |\- \*\*)", gate, maxsplit=1)[0]
        assert "not yet enabled" in flat(gate), (
            "the production human gate is off but the statement does not say so")
    # Deploy-time vars must not bypass the production configuration check.
    for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert not re.search(r"--var(?:=|\s+)HUMAN_GATE_ENABLED\b",
                             workflow.read_text(encoding="utf-8")), workflow.name
    assert "`HUMAN_GATE_ENABLED`" in FLAT_PRIVACY
    assert "omit the optional `remoteip` parameter" in FLAT_PRIVACY


def test_visit_gate_requires_adopted_v19_privacy_before_enabling() -> None:
    """MODEL-292 ships off until Jamie adopts the visit credential disclosure."""
    from pipeline.worker_flags import OFF_VALUES, production_vars

    config = production_vars(REPO_ROOT)
    for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert not re.search(r"--var(?:=|\s+)VISIT_GATE_ENABLED\b", workflow.read_text(encoding="utf-8")), workflow.name
    if str(config.get("VISIT_GATE_ENABLED", "false")).strip().lower() in OFF_VALUES:
        return
    version = re.search(r"Version `(\d+)\.(\d+)`", PRIVACY)
    assert version and tuple(map(int, version.groups())) >= (1, 9), "Visit gate requires adopted privacy v1.9"
    live, not_live = PRIVACY.split("## Changes", 1)[0].split("## Not yet live", 1)
    assert "### The visit gate on the decide page" in live, "Visit gate is on but disclosure is not live"
    assert "The visit gate on the decide page" not in not_live
    for wording in ("`VISIT_GATE_ENABLED`", "HMAC-SHA256", "`VISIT_TOKEN_HMAC_KEY`", "daily visitor id",
                    "origin", "issued-at", "expiry", "30-minute sliding window", "memory", "no cookie",
                    f"{config['VISIT_DECIDE_DAY_LIMIT']} questions per UTC day",
                    f"{config['VISIT_DECIDE_BURST_LIMIT']} in a rolling minute",
                    f"{config['VISIT_VOCABULARY_DAY_LIMIT']} vocabulary lookups per UTC day",
                    f"{config['VISIT_VOCABULARY_BURST_LIMIT']} in a rolling minute"):
        assert wording in flat(live), wording


def test_the_privacy_statement_discloses_the_human_gate_question_storage() -> None:
    """MODEL-270: question fingerprints and vocabulary share daily retention."""
    # The disclosure is a section while the gate is on and a "Not yet live" item while it is off.
    rest = PRIVACY.split("The human gate on the decide page", 1)[1]
    gate = flat(re.split(r"\n## |\n- \*\*", rest, maxsplit=1)[0])
    for claim in (
        "random 128-bit intent id per action", "`x-modelspec-intent`",
        "do not link them across days", "first-request time, request count",
        "SHA-256 digests", "fixed fields, individual conditions, objective, capabilities and estate",
        "flags", "first accepted plot and estate variants", "not encryption",
        "No raw spec, caller-supplied fingerprint, token or raw IP is stored",
        "vocabulary meter's day, count and recent request times",
        "60 a day and 10 in a rolling minute", "eight requests including the first",
        "60 seconds of admission", "does not delete the action's stored record",
        "following UTC midnight", "delayed or retried alarm", "up to 30 days",
    ):
        assert claim in gate, claim
    assert "holds no value derived from the spec" not in gate
    assert "1.6, 2026-10-02" in FLAT_PRIVACY


def test_disclosed_gate_records_persist_until_the_daily_alarm(monkeypatch) -> None:
    """Inspect actual SQLite state, including after the continuation window closes."""
    import asyncio
    from types import SimpleNamespace

    from tests.test_human_gate import Storage, human_gate_do

    now = [10000]
    monkeypatch.setattr(human_gate_do.time, "time", lambda: now[0])
    storage = Storage()
    obj = human_gate_do.HumanGateObject(SimpleNamespace(storage=storage), None)
    intent = "A" * 22
    spec = json.dumps({"spec_version": 1, "optimize": {"max": "swe_bench_pro"}})
    assert asyncio.run(obj.take(intent, spec))["reason"] == ""
    assert asyncio.run(obj.take_vocabulary())["reason"] == ""
    now[0] += 60
    assert asyncio.run(obj.continue_intent(intent, spec))["reason"] == "intent"
    rows = {row["k"]: json.loads(row["v"]) for row in
            storage.sql.exec("SELECT k, v FROM human_state").toArray()}
    assert set(rows) == {"state", "vocabulary"}
    assert rows["vocabulary"] == {"day": 0, "count": 1, "events": [10000]}
    state = rows["state"]
    assert set(state) == {"day", "count", "events", "intents"}
    assert (state["day"], state["count"], state["events"]) == (0, 1, [10000])
    action = state["intents"][intent]
    assert set(action) == {"first", "requests", "question", "events"}
    assert (action["first"], action["requests"], action["events"]) == (10000, 1, [10000])
    question = action["question"]
    assert set(question) == {"fixed", "where", "optimize", "capabilities", "estate",
                             "no_estate", "estate_allowed", "plot"}
    assert question["where"] == []
    assert (question["no_estate"], question["estate_allowed"], question["plot"]) == (True, False, False)
    for name in ("fixed", "optimize", "capabilities", "estate"):
        assert len(question[name]) == 64
        assert set(question[name]) <= set("0123456789abcdef")
    assert "swe_bench_pro" not in json.dumps(rows)
    assert storage.alarm_at == 86400000
    asyncio.run(obj.alarm())
    assert storage.sql.exec("SELECT name FROM sqlite_master WHERE name = 'human_state'").toArray() == []


# ── copyright and DMCA (MODEL-362) ───────────────────────────────────────────

DMCA = _text("dmca.md")
FLAT_DMCA = flat(DMCA)

#: The agent fields exactly as registered with the U.S. Copyright Office under
#: DMCA-1082492 (read from dmca.copyright.gov, 2026-10-09). Changing any of them
#: here without the directory entry changing too makes the page wrong.
REGISTERED_AGENT_FIELDS = (
    "- Legal name: Sparks & Sawdust LLC",
    "- Alternate names listed on designation DMCA-1082492: ModelSpec, modelspec.dev",
    "- Physical street address: 700 Narragansett Park Dr, Ste 100, Pawtucket, RI 02861, USA",
    "- Agent: Copyright Agent",
    "- Mailing address: 700 Narragansett Park Dr, Ste 100, Pawtucket, RI 02861, USA",
    "- Telephone: +1 (401) 903-0183",
    "- Email: hello@sparksandsawdust.com",
)


def test_the_dmca_page_carries_the_registered_agent_fields_verbatim() -> None:
    assert "DMCA-1082492" in DMCA
    for line in REGISTERED_AGENT_FIELDS:
        assert line in DMCA, line


def test_the_dmca_page_publishes_no_other_phone_number() -> None:
    phones = set(re.findall(r"\+1 \(\d{3}\) \d{3}-\d{4}|\(\d{3}\) \d{3}-\d{4}|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b", DMCA))
    assert phones == {"+1 (401) 903-0183"}


def test_the_dmca_page_has_the_notice_counter_notice_and_repeat_infringer_sections() -> None:
    assert "17 U.S.C. § 512(c)(3)(A)" in DMCA
    assert "17 U.S.C. § 512(g)(3)" in DMCA
    assert "## Repeat infringers" in DMCA
    notice = DMCA.split("## How to send a notice", 1)[1].split("## How to send a counter-notice", 1)[0]
    counter = DMCA.split("## How to send a counter-notice", 1)[1].split("## Repeat infringers", 1)[0]
    assert len(re.findall(r"^\d\. ", notice, re.M)) == 6
    assert len(re.findall(r"^\d\. ", counter, re.M)) == 4
    assert "under penalty of perjury" in flat(notice)
    assert "consent to the jurisdiction" in flat(counter)


def test_the_dmca_page_keeps_the_ampersand_in_the_legal_name() -> None:
    assert "Sparks & Sawdust LLC" in DMCA
    assert "Sparks and Sawdust" not in DMCA


def test_the_terms_point_at_the_dmca_page() -> None:
    assert "https://modelspec.dev/legal/dmca/" in TERMS


def test_the_dmca_page_renders_with_its_agent_fields(tmp_path: Path) -> None:
    legal.write(tmp_path, REPO_ROOT, _build())
    html = (tmp_path / "legal/dmca/index.html").read_text(encoding="utf-8")
    assert '<link rel="canonical" href="https://modelspec.dev/legal/dmca/">' in html
    for needle in ("Copyright Agent", "700 Narragansett Park Dr, Ste 100, Pawtucket, RI 02861",
                   "+1 (401) 903-0183", "hello@sparksandsawdust.com"):
        assert needle in html, needle
    assert "Sparks &amp; Sawdust LLC" in html


APPROVED_TESTER_TERMS = """
**1. Access and assent.** Sparks & Sawdust LLC grants you free access to the ModelSpec API and MCP server through an issued Friends & Family API key. By accepting, claiming or using that key, you agree to these tester terms and the ModelSpec Terms of Service. Your access does not expire, subject to §3.

**2. Feedback.** In exchange, you agree to tell us whenever you notice something wrong, or something performing below what you expect. While feedback storage on `/v1/feedback` is switched off, send feedback by email to **sales@modelspec.dev**.

**3. Revocation.** Sparks & Sawdust LLC may revoke your access at any time, for any reason.

**4. Use of material.** Access is granted on the condition that you do not copy, redistribute, resell or otherwise profit from re-using fresh live service outputs or non-public pre-release materials you obtain through this access. Nothing in this section restricts your rights under the MIT (`LICENSE`) or CC BY-SA 4.0 (`LICENSE-DATA`) licences for the public repository's code and delayed data image.

Version 1.1 (2026-12-16) names Sparks & Sawdust LLC as grantor, records assent upon accepting, claiming or using an issued key, routes feedback to `sales@modelspec.dev` while `/v1/feedback` storage is off, and scopes §4 to fresh live outputs and non-public pre-release materials so it does not conflict with the public repository licences. Version 1.0 (2026-10-15) was the adoption.
"""


def test_the_tester_terms_use_only_the_exact_approved_text() -> None:
    text = _text("friends-tester-terms.md")
    header = (
        "# Friends & Family Tester Terms\n\n"
        "Version `1.1`, effective 2026-12-16. Adopted by Sparks & Sawdust LLC. MODEL-282 / MODEL-694.\n\n"
    )
    assert flat(text) == flat(header + APPROVED_TESTER_TERMS)


def test_the_tester_terms_render_at_their_published_url(tmp_path: Path) -> None:
    from html import unescape

    from pipeline import live

    result = legal.write(tmp_path, REPO_ROOT, _build())
    page = tmp_path / "legal/tester-terms/index.html"
    assert page.is_file(), "/legal/tester-terms/ must be published"
    html = page.read_text(encoding="utf-8")
    assert '<link rel="canonical" href="https://modelspec.dev/legal/tester-terms/">' in html
    assert '<meta name="robots" content="index, follow">' in html
    assert html.count("<h1>Friends &amp; Family Tester Terms</h1>") == 1
    inline_stripped = re.sub(r"</?(?:strong|code|em|a\b[^>]*)>", "", html)
    rendered_text = flat(unescape(re.sub(r"<[^>]+>", " ", inline_stripped)))
    assert flat(APPROVED_TESTER_TERMS.replace("**", "").replace("`", "")) in rendered_text
    assert "/legal/tester-terms/" in result["sitemap_paths"]
    assert "https://modelspec.dev/legal/tester-terms/" in live.sitemap()
    assert live.PAGE_SOURCES["/legal/tester-terms/"] == ("docs/legal/friends-tester-terms.md",)


# ── MODEL-694 / MODEL-710 drift guards (A19, A20) ───────────────────────────

def _assert_payer_storage_coupling(enforced: bool, privacy_body: str) -> None:
    """A19: keyless x402 payments credit `payer:<wallet>`. If ACCESS_ENFORCED
    is turned off, the privacy statement must disclose `payer:` storage and
    must not claim we never keep the paying address."""
    flattened = flat(privacy_body)
    if not enforced:
        assert "payer:" in flattened, (
            "ACCESS_ENFORCED is off while x402.py stores keyless payers under "
            "`payer:<wallet>`, and privacy.md does not disclose payer:<wallet> storage"
        )
        assert "We do not keep the paying address" not in flattened, (
            "ACCESS_ENFORCED is off while privacy.md still claims "
            "'We do not keep the paying address'"
        )
    else:
        assert "Keys are enforced (`ACCESS_ENFORCED`)" in flattened
        assert "Nothing is paid or recorded without a key." in flattened


def test_x402_keyless_payer_storage_is_coupled_to_access_enforced() -> None:
    """A19: couple ACCESS_ENFORCED to the dormant `payer:` path in x402.py."""
    from pipeline import worker_flags

    x402_source = (REPO_ROOT / "api" / "worker" / "src" / "x402.py").read_text(encoding="utf-8")
    assert '"payer:"' in x402_source, "x402.py keyless payer path changed; review A19 guard"
    enforced = worker_flags.enabled(worker_flags.production_vars(REPO_ROOT), "ACCESS_ENFORCED")
    body = PRIVACY.split("## Changes", 1)[0]
    _assert_payer_storage_coupling(enforced, body)
    # Prove the guard catches a future flip to ACCESS_ENFORCED="false" without updating privacy.md.
    undisclosed_body = "Keys are enforced (`ACCESS_ENFORCED`). We do not keep the paying address."
    with pytest.raises(AssertionError):
        _assert_payer_storage_coupling(False, undisclosed_body)


def test_privacy_discloses_every_log_request_field() -> None:
    """A20 (A2): every field emitted by telemetry.log_request() is named in privacy.md."""
    import json
    import sys

    worker_src = str(REPO_ROOT / "api" / "worker" / "src")
    added = worker_src not in sys.path
    if added:
        sys.path.insert(0, worker_src)
    try:
        import telemetry  # type: ignore[import-not-found]

        line = telemetry.log_request(
            cf_ray="abc123-BOS",
            route="/v1/decide",
            method="POST",
            status=200,
            latency_ms=12.5,
            auth_mode="key",
            error_code="rate_limited",
        )
    finally:
        if added and worker_src in sys.path:
            sys.path.remove(worker_src)

    assert line is not None
    payload = json.loads(line)
    fields = sorted(k for k in payload if k not in {"event", "level"})
    assert fields == sorted(["cf_ray", "route", "method", "status", "latency_ms", "auth_mode", "error_code"])
    body = PRIVACY.split("## Changes", 1)[0]
    assert "writes no log line" not in flat(body)
    for field in fields:
        assert f"`{field}`" in body, (
            f"telemetry.log_request() emits {field!r} and privacy.md does not disclose it"
        )


def test_privacy_discloses_pushover_when_sale_alerts_use_it() -> None:
    """A20 (A9): sale_alerts.py Pushover endpoint stays disclosed in privacy.md."""
    from pipeline import worker_flags

    sale_alerts_src = (REPO_ROOT / "api" / "worker" / "src" / "sale_alerts.py").read_text(encoding="utf-8")
    assert "api.pushover.net" in sale_alerts_src, (
        "sale_alerts.py notification host changed; update Pushover disclosure and A20 guard"
    )
    alerts_on = worker_flags.enabled(worker_flags.production_vars(REPO_ROOT), "SALE_ALERTS_ENABLED")
    body = PRIVACY.split("## Changes", 1)[0]
    if alerts_on:
        assert "Pushover" in body
        assert "api.pushover.net" in body
        assert "`SALE_ALERTS_ENABLED`" in body


def test_cancel_mailto_matches_between_pricing_and_billing_page() -> None:
    """Pricing #cancel button and subscription claim page share the exact same mailto link."""
    import sys
    from pipeline import pricing

    worker_src = str(REPO_ROOT / "api" / "worker" / "src")
    added = worker_src not in sys.path
    if added:
        sys.path.insert(0, worker_src)
    try:
        import billing_page  # type: ignore[import-not-found]
    finally:
        if added and worker_src in sys.path:
            sys.path.remove(worker_src)

    assert pricing.CANCEL_MAILTO == billing_page.CANCEL_MAILTO


def test_privacy_signals_status_matches_wrangler() -> None:
    """A20 (A9): SIGNALS_ENABLED live status in wrangler.jsonc matches privacy.md."""
    from pipeline import worker_flags

    signals_on = worker_flags.enabled(worker_flags.production_vars(REPO_ROOT), "SIGNALS_ENABLED")
    body = PRIVACY.split("## Changes", 1)[0]
    section = flat(body.split("### The release-signal queue", 1)[1].split("\n### ", 1)[0])
    if signals_on:
        assert "ships off" not in section
        assert "When Jamie enables it" not in section
        assert '`SIGNALS_ENABLED` is on ("true")' in section or '`SIGNALS_ENABLED` is on (`"true"`)' in section
    else:
        assert "ships off" in section or "is off" in section


def test_privacy_accounts_for_every_durable_object_binding() -> None:
    """A20: every Durable Object binding in wrangler.jsonc is disclosed in privacy.md."""
    from pipeline.worker_flags import parse_jsonc

    parsed = parse_jsonc((REPO_ROOT / "api" / "worker" / "wrangler.jsonc").read_text(encoding="utf-8"))
    bindings = list(parsed.get("durable_objects", {}).get("bindings", []))
    for env in parsed.get("env", {}).values():
        bindings.extend(env.get("durable_objects", {}).get("bindings", []))
    names = {str(entry.get("name", "")) for entry in bindings}
    assert names == {"CREDITS", "HUMAN_GATE"}, f"unexpected Durable Object bindings: {sorted(names)}"
    body = PRIVACY.split("## Changes", 1)[0]
    for name in sorted(names):
        assert f"`{name}`" in body, (
            f"wrangler.jsonc binds Durable Object {name!r} and privacy.md does not disclose it"
        )


def test_terms_v18_covers_all_endpoints_refunds_licensing_and_venue() -> None:
    """Verify key MODEL-694 v1.8 additions in Terms of Service."""
    for needle in (
        "/v1/decide", "/v1/compare", "/v1/compare-models", "/v1/hardware-fit",
        "/v1/vocabulary", "/v1/models/{model_id}", "/v1/feedback", "/v1/auth-check",
        "https://modelspec.dev/pricing#cancel",
        "cancel_at_period_end",
        "For purchases made on or after 2026-12-16",
        "originating paying wallet address only",
        "Prospectively for output served on or after 2026-12-16",
        "State of Rhode Island",
        "Providence County, Rhode Island",
        "United States District Court for the District of Rhode Island",
        "CISG",
        "30 days",
        "small-claims court",
        "MODEL-711",
    ):
        assert needle in FLAT_TERMS, needle
    assert "to another address you prove you control" not in FLAT_TERMS


# ── MODEL-695: savings receipts & attestation legal guard (§7.9) ─────────────


def _assert_savings_receipt_legal_coupling(enabled: bool, terms_body: str, privacy_body: str) -> None:
    """MODEL-695 §7.9: SAVINGS_RECEIPT_ENABLED cannot flip on before docs/legal/ covers it."""
    if not enabled:
        return
    flat_terms = flat(terms_body)
    flat_privacy = flat(privacy_body)
    assert "savings receipt" in flat_terms.lower() or "savings_receipt" in flat_terms, (
        "SAVINGS_RECEIPT_ENABLED is on, but docs/legal/terms-of-service.md has no "
        "list-price savings receipt disclaimer; Jamie must approve legal text first (MODEL-695 §7.9)"
    )
    assert "list price" in flat_terms.lower() or "published list" in flat_terms.lower(), (
        "SAVINGS_RECEIPT_ENABLED is on, but docs/legal/terms-of-service.md does not state "
        "that savings receipts compare dated published list prices (MODEL-695 §7.9)"
    )
    assert "savings_receipt" in flat_privacy or "savings receipt" in flat_privacy.lower(), (
        "SAVINGS_RECEIPT_ENABLED is on, but docs/legal/privacy.md does not disclose "
        "that caller volume profiles are never stored (MODEL-695 §7.9)"
    )


def test_savings_receipt_stays_off_until_legal_docs_cover_it() -> None:
    """MODEL-695 §7.8 / §7.9: SAVINGS_RECEIPT_ENABLED ships default-off and cannot
    be switched on in wrangler.jsonc or CI workflows without updating docs/legal/."""
    from pipeline.worker_flags import OFF_VALUES, parse_jsonc

    worker = REPO_ROOT / "api" / "worker"
    wrangler_text = (worker / "wrangler.jsonc").read_text(encoding="utf-8")
    config = parse_jsonc(wrangler_text)
    prod_vars = config.get("vars") or {}
    env_blocks = config.get("env") or {}
    prod_flag = str(prod_vars.get("SAVINGS_RECEIPT_ENABLED", "false")).strip().lower()
    staging_flag = str(
        (env_blocks.get("staging") or {}).get("vars", {}).get("SAVINGS_RECEIPT_ENABLED", "false")
    ).strip().lower()
    prod_on = prod_flag not in OFF_VALUES
    staging_on = staging_flag not in OFF_VALUES
    _assert_savings_receipt_legal_coupling(prod_on or staging_on, TERMS, PRIVACY)
    # Self-test with synthetic empty legal docs (stable even after future docs/legal/ updates).
    with pytest.raises(AssertionError):
        _assert_savings_receipt_legal_coupling(True, "", "")
    with pytest.raises(AssertionError):
        _assert_savings_receipt_legal_coupling(True, "savings receipt only", "")
    # A deploy-time `--var SAVINGS_RECEIPT_ENABLED` or `--var MODELSPEC_ATTESTATION_ED25519_KEY`
    # must not bypass wrangler.jsonc or expose the signing key in workflow files.
    for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        wf_text = workflow.read_text(encoding="utf-8")
        assert "SAVINGS_RECEIPT_ENABLED" not in wf_text, workflow.name
        assert "MODELSPEC_ATTESTATION_ED25519_KEY" not in wf_text, workflow.name
    # The Ed25519 attestation signing key is a Wrangler secret, never in any parsed vars block.
    assert "wrangler secret put MODELSPEC_ATTESTATION_ED25519_KEY" in wrangler_text
    assert "MODELSPEC_ATTESTATION_ED25519_KEY" not in prod_vars
    for env_name, env_cfg in env_blocks.items():
        assert "MODELSPEC_ATTESTATION_ED25519_KEY" not in (env_cfg.get("vars") or {}), env_name


# ── MODEL-695 Part B: REV-9 outcome upload privacy guard ─────────────────────

def _d1_bindings(config: dict) -> set[str]:
    entries = list(config.get("d1_databases", []))
    for env in config.get("env", {}).values():
        entries.extend(env.get("d1_databases", []))
    return {str(entry.get("binding", "")) for entry in entries}


def _has_scheduled_maintenance_handler(entry_source: str) -> bool:
    """True when entry.py defines a `scheduled` handler that calls `run_nightly_maintenance`."""
    import ast

    tree = ast.parse(entry_source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "scheduled":
            for call in ast.walk(node):
                if isinstance(call, ast.Call):
                    target = (
                        call.func.id if isinstance(call.func, ast.Name)
                        else call.func.attr if isinstance(call.func, ast.Attribute)
                        else None
                    )
                    if target == "run_nightly_maintenance":
                        return True
    return False


def _assert_outcome_upload_privacy_coupling(
    enabled: bool,
    bound: bool,
    privacy_doc: str,
    stored_fields: tuple[str, ...],
    *,
    wrangler_config: dict | None = None,
    entry_source: str | None = None,
) -> None:
    """MODEL-695 (REV-9): fail if OUTCOME_UPLOAD_ENABLED is turned on or D1 OUTCOMES
    is bound without updating docs/legal/privacy.md AND wiring the nightly 180-day
    Cron Trigger prune handler."""
    body = privacy_doc.split("## Changes", 1)[0]
    live, not_live = body.split("## Not yet live", 1)
    flat_live = flat(live)
    flat_not_live = flat(not_live)
    if enabled or bound:
        assert "`OUTCOMES`" in flat_live, (
            "outcome upload storage is switched on or D1 OUTCOMES is bound, and "
            "docs/legal/privacy.md does not disclose the live `OUTCOMES` store; "
            "Jamie must adopt the updated privacy statement first (docs/design/outcome-upload.md)"
        )
        assert "No D1 database" not in flat_live, (
            "D1 OUTCOMES is enabled or bound while docs/legal/privacy.md still claims "
            "'No D1 database'"
        )
        assert "`OUTCOME_UPLOAD_ENABLED` is not built" not in flat(body), (
            "outcome upload is enabled or bound while privacy.md still says "
            "'`OUTCOME_UPLOAD_ENABLED` is not built'"
        )
        assert "OUTCOME_UPLOAD_ENABLED is not built" not in flat(body), (
            "outcome upload is enabled or bound while privacy.md still says "
            "'OUTCOME_UPLOAD_ENABLED is not built'"
        )
        assert "Outcome logging by the service" not in flat_not_live, (
            "outcome upload is enabled or bound while privacy.md still lists "
            "'Outcome logging by the service' under Not yet live"
        )
        for field_name in stored_fields:
            assert f"`{field_name}`" in flat_live, (
                f"an uploaded outcome row holds {field_name!r} and docs/legal/privacy.md "
                "does not disclose it"
            )
        crons = (wrangler_config or {}).get("triggers", {}).get("crons", [])
        assert isinstance(crons, list) and any(str(c).strip() for c in crons), (
            "outcome upload is enabled or D1 OUTCOMES is bound without a `triggers.crons` "
            "schedule in api/worker/wrangler.jsonc to run the nightly 180-day retention prune"
        )
        assert entry_source is not None and _has_scheduled_maintenance_handler(entry_source), (
            "outcome upload is enabled or D1 OUTCOMES is bound without a `scheduled()` "
            "handler in api/worker/src/entry.py calling `run_nightly_maintenance`"
        )
    else:
        assert "Outcome logging by the service" in flat_not_live
        assert "No D1 database, queue or analytics dataset is bound." in flat_live


def test_outcome_upload_storage_is_unreachable_until_the_statement_covers_it() -> None:
    """MODEL-695 (REV-9): OUTCOME_UPLOAD_ENABLED ships off and OUTCOMES D1 stays
    unbound until Jamie signs off on the rewritten privacy statement and the
    nightly 180-day deletion cron is wired."""
    import sys

    from pipeline.worker_flags import OFF_VALUES, parse_jsonc

    worker = REPO_ROOT / "api" / "worker"
    config = parse_jsonc((worker / "wrangler.jsonc").read_text(encoding="utf-8"))
    entry_source = (worker / "src" / "entry.py").read_text(encoding="utf-8")
    flags = [config["vars"].get("OUTCOME_UPLOAD_ENABLED", "false")] + [
        env.get("vars", {}).get("OUTCOME_UPLOAD_ENABLED", "false")
        for env in config.get("env", {}).values()
    ]
    on = any(str(flag).strip().lower() not in OFF_VALUES for flag in flags)
    bound = "OUTCOMES" in _d1_bindings(config)

    # A deploy-time `--var OUTCOME_UPLOAD_ENABLED:true` must not bypass this check.
    for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert "OUTCOME_UPLOAD_ENABLED" not in workflow.read_text(encoding="utf-8"), workflow.name

    worker_src = str(worker / "src")
    added = worker_src not in sys.path
    if added:
        sys.path.insert(0, worker_src)
    try:
        import outcome_service  # type: ignore[import-not-found]
    finally:
        if added and worker_src in sys.path:
            sys.path.remove(worker_src)

    # Approved owner decisions (MODEL-695): no spec_hash, peppered decision_id,
    # 180-day retention, >= 20 records and >= 5 distinct batches.
    assert "spec_hash" not in outcome_service.UPLOAD_FIELDS
    assert "spec_hash" not in outcome_service.STORED_FIELDS
    assert "decision_id" not in outcome_service.STORED_FIELDS
    assert "decision_id_hash" in outcome_service.STORED_FIELDS
    assert outcome_service.RETENTION_DAYS == 180
    assert outcome_service.MIN_AGGREGATE_RECORDS == 20
    assert outcome_service.MIN_AGGREGATE_BATCHES == 5

    _assert_outcome_upload_privacy_coupling(
        on,
        bound,
        PRIVACY,
        outcome_service.STORED_FIELDS,
        wrangler_config=config,
        entry_source=entry_source,
    )

    # Self-tests using synthetic privacy bodies so a future legitimate privacy.md
    # update never breaks these guard proofs.
    synthetic_undisclosed = (
        "No D1 database, queue or analytics dataset is bound.\n"
        "## Not yet live\n"
        "- **Outcome logging by the service.** Not built. "
        "`OUTCOME_UPLOAD_ENABLED` is not built.\n"
        "## Changes\n"
    )
    fields_prose = " ".join(f"`{name}`" for name in outcome_service.STORED_FIELDS)
    synthetic_live_privacy = (
        f"### The outcome store\nD1 `OUTCOMES` stores {fields_prose}.\n"
        "## Not yet live\n"
        "Nothing else.\n"
        "## Changes\n"
    )
    synthetic_stale_not_built = (
        f"### The outcome store\nD1 `OUTCOMES` stores {fields_prose}. "
        "`OUTCOME_UPLOAD_ENABLED` is not built.\n"
        "## Not yet live\n"
        "Nothing else.\n"
        "## Changes\n"
    )
    wired_wrangler = {"triggers": {"crons": ["0 3 * * *"]}}
    wired_entry = (
        "class Default:\n"
        "    async def scheduled(self, controller, env, ctx):\n"
        "        await outcome_service.run_nightly_maintenance(db)\n"
    )
    unwired_entry = "class Default:\n    async def fetch(self, request):\n        pass\n"

    # Fails if enabled or bound with undisclosed privacy text.
    with pytest.raises(AssertionError):
        _assert_outcome_upload_privacy_coupling(
            True, False, synthetic_undisclosed, outcome_service.STORED_FIELDS,
            wrangler_config=wired_wrangler, entry_source=wired_entry,
        )
    with pytest.raises(AssertionError):
        _assert_outcome_upload_privacy_coupling(
            False, True, synthetic_undisclosed, outcome_service.STORED_FIELDS,
            wrangler_config=wired_wrangler, entry_source=wired_entry,
        )
    # Fails if stale backticked "`OUTCOME_UPLOAD_ENABLED` is not built" remains.
    with pytest.raises(AssertionError):
        _assert_outcome_upload_privacy_coupling(
            True, True, synthetic_stale_not_built, outcome_service.STORED_FIELDS,
            wrangler_config=wired_wrangler, entry_source=wired_entry,
        )
    # Fails if enabled/bound without triggers.crons in wrangler.jsonc.
    with pytest.raises(AssertionError):
        _assert_outcome_upload_privacy_coupling(
            True, True, synthetic_live_privacy, outcome_service.STORED_FIELDS,
            wrangler_config={}, entry_source=wired_entry,
        )
    # Fails if enabled/bound without scheduled() calling run_nightly_maintenance in entry.py.
    with pytest.raises(AssertionError):
        _assert_outcome_upload_privacy_coupling(
            True, True, synthetic_live_privacy, outcome_service.STORED_FIELDS,
            wrangler_config=wired_wrangler, entry_source=unwired_entry,
        )
    # Passes only when privacy disclosure, triggers.crons, and scheduled() are all wired.
    _assert_outcome_upload_privacy_coupling(
        True, True, synthetic_live_privacy, outcome_service.STORED_FIELDS,
        wrangler_config=wired_wrangler, entry_source=wired_entry,
    )
