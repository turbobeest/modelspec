"""Cite-only facts remain usable without becoming machine-verified."""

from datetime import UTC, date, datetime
from dataclasses import replace

import pytest
import yaml

from decision import verify
from decision.model import Source, SourceRef, TargetRef, VerificationActor
from decision.retention import cite_only_origin_restrictive, is_cite_only_restrictive
from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot
from decision.sources import CopyStore
from tests.snapshot_records import (
    SOURCES, evidence, fact, model, offering, source_ref, subscription, verification,
)
from tests.test_decision_snapshot import COMPLETENESS_REGISTRY

pytestmark = pytest.mark.usefixtures("copy_store_terms_register")

TODAY = date(2026, 10, 19)
FETCHED = datetime(2026, 10, 18, 16, tzinfo=UTC)
CITE_URL = "https://docs.x.ai/docs/models"


class CiteRegions:
    def source_url(self, source_id):
        return CITE_URL

    def text(self, *args):
        pytest.fail("cite-only source bytes must never be read")


def claim(field="model.context_window", value=128000):
    row = fact("model", "lab/alpha", field, value, outcome=None)
    return verify.Claim(
        target=TargetRef(kind="fact", id=row["id"]),
        subject="lab/alpha", names=("Alpha",), field=field, value=value,
        collector=VerificationActor(agent="collector", model_family="collector", method="read"),
        sources=(SourceRef.model_validate(row["sources"][0]),),
    )


def snapshot_input(*, outcome=None, url=CITE_URL, facets=None):
    rows = model("lab/alpha")["facts"] if facets is None else facets
    for row in rows:
        row["sources"][0]["retrieved_at"] = FETCHED.isoformat()
        if outcome is None:
            row.pop("verification", None)
        elif outcome != "verified":
            row["verification"]["outcome"] = outcome
            if outcome == "mismatch":
                row["verification"]["diff"] = "value differs"
    return SnapshotInputs(
        models=[model("lab/alpha", facts=rows)], sources={**SOURCES, "src-lab-docs": url},
    )


def loaded(inputs, *, premier=None, registry=None, source_cache=None):
    kwargs = {} if source_cache is None else {"source_cache": source_cache}
    return load_built_snapshot(build_snapshot(
        inputs, as_of=TODAY, premier=premier, registry=registry, **kwargs,
    ))


def test_cite_source_ref_preserves_fetch_timestamp_without_changing_old_refs():
    raw = fact("model", "lab/alpha", "model.context_window", 128000)["sources"][0]
    assert SourceRef.model_validate(raw).model_dump(mode="json") == raw
    cited = SourceRef.model_validate({**raw, "retrieved_at": FETCHED.isoformat()})
    assert cited.retrieved_at == FETCHED
    assert SourceRef.model_validate_json(cited.model_dump_json()) == cited


@pytest.mark.parametrize("field,value", [
    ("model.context_window", 128000),
    ("origin.lab_jurisdiction", ["US"]),
    ("offering.subscription.price", 20),
])
def test_cite_verifier_returns_cited_without_reading_or_verifying(field, value):
    result = verify.verify(claim(field, value), CiteRegions(), (), today=TODAY)
    assert result.outcome == "cited"
    assert result.verification is None
    assert "cite" in result.reason


def test_cite_run_checks_queue_without_verification_or_recrawl(tmp_path):
    queue, log = verify.Queue(tmp_path), verify.VerificationLog(tmp_path)
    queue.file(claim(), at=FETCHED)
    report = verify.run(queue, log, CiteRegions(), (), today=TODAY)
    assert report.counts["cited"] == 1
    assert report.counts["verified"] == 0
    assert not log.records()
    assert queue.pending() == ([], [])
    assert queue.recrawl_requests() == []


@pytest.mark.parametrize("outcome", [None, "verified"])
@pytest.mark.parametrize("url", [
    CITE_URL, "https://www.anthropic.com/models", "https://developers.openai.com/models",
    "https://help.openai.com/models", "https://chatgpt.com/models", "https://cursor.com/models",
    "https://platform.claude.com/models", "https://privacy.claude.com/models",
])
def test_cite_facts_satisfy_premier_completeness_without_verification(outcome, url):
    index = loaded(snapshot_input(outcome=outcome, url=url), premier=["lab/alpha"],
                   registry=COMPLETENESS_REGISTRY)
    row = index.fact("lab/alpha", "model.context_window")
    assert row.state == "known" and row.value == 128000
    record = index.record(row.record_id)
    assert record["verification"] is None
    assert record["citation"] == {
        "status": "cited", "sources": [{
            "source_id": "src-lab-docs", "url": url,
            "snapshot_ref": "sha256:" + "0" * 64,
            "retrieved_at": "2026-10-18T16:00:00+00:00",
        }],
    }
    assert row.record_id in index.cited_facts("lab/alpha")


@pytest.mark.parametrize("outcome", ["mismatch", "unreachable"])
def test_cite_policy_does_not_override_failed_verification(outcome):
    index = loaded(snapshot_input(outcome=outcome))
    assert index.fact("lab/alpha", "model.context_window").state == "unknown"


def test_cite_policy_does_not_admit_normal_host_unverified_facts():
    index = loaded(snapshot_input(url="https://example.org/models"))
    assert index.fact("lab/alpha", "model.context_window").state == "unknown"


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("facet", ["offering.api_model_id", "offering.router_slug"])
def test_cite_policy_does_not_promote_operational_identifiers(facet, mixed):
    oid = "sambanova/lab/alpha/global/standard"
    row = fact("offering", oid, facet, "lab-alpha", outcome=None)
    if mixed:
        row["sources"].append(source_ref("src-board"))
    inputs = snapshot_input()
    inputs = replace(inputs, offerings=[offering("lab/alpha", facts=[row])])
    index = loaded(inputs)
    assert index.fact(oid, facet).state == "unknown"
    assert rejected(inputs)[oid, facet] == "quarantined (cited identifier)"


def test_cite_snapshot_requires_valid_snapshot_hash():
    inputs = snapshot_input()
    inputs.models[0]["facts"][0]["sources"][0]["snapshot_ref"] = "not-a-hash"
    index = loaded(inputs)
    assert index.fact("lab/alpha", "model.context_window").state == "unknown"


def test_cite_admission_still_validates_facet_value():
    inputs = snapshot_input()
    inputs.models[0]["facts"][0]["value"] = "large"
    assert loaded(inputs).fact("lab/alpha", "model.context_window").state == "unknown"


def test_authored_citation_cannot_relabel_an_ordinary_verified_fact():
    inputs = snapshot_input(outcome="verified", url="https://example.org/models")
    inputs.models[0]["facts"][0]["citation"] = {"status": "cited", "sources": []}
    index = loaded(inputs)
    row = index.fact("lab/alpha", "model.context_window")
    assert "citation" not in index.record(row.record_id)


def test_cite_lookup_includes_model_inheritance_and_subscription_facts():
    inputs = snapshot_input()
    inputs = replace(inputs, offerings=[offering("lab/alpha")], subscriptions=[subscription()])
    inputs.sources["src-pricing"] = CITE_URL
    index = loaded(inputs)
    assert set(index.cited_facts("lab/alpha")) <= set(index.cited_facts(
        "sambanova/lab/alpha/global/standard"))
    assert index.cited_facts("sambanova/subscription/pro")


@pytest.mark.parametrize("url", [CITE_URL, "https://example.org/models"])
def test_cite_lookup_does_not_load_full_provenance(url, monkeypatch):
    index = loaded(snapshot_input(outcome="verified", url=url))

    def reject_provenance_load(_record_id):
        pytest.fail("citation warning lookup must not unpack full provenance")

    monkeypatch.setattr(index, "record", reject_provenance_load)
    assert bool(index.cited_facts("lab/alpha")) is (url == CITE_URL)


def test_cite_redirect_policy_survives_snapshot_build_without_local_copy_store(tmp_path):
    inputs = snapshot_input(url="https://example.org/redirect")
    for row in inputs.models[0]["facts"]:
        row["sources"][0]["resolved_urls"] = [CITE_URL]
    assert loaded(inputs).fact("lab/alpha", "model.context_window").state == "unknown"
    store = CopyStore(tmp_path / "copies")
    ref = inputs.models[0]["facts"][0]["sources"][0]["snapshot_ref"]
    store.record_citation(
        ref, source_url="https://example.org/redirect", retrieved_at=FETCHED,
        resolved_urls=[CITE_URL],
    )
    index = loaded(inputs, source_cache=store)
    record = index.record(index.fact("lab/alpha", "model.context_window").record_id)
    assert record["verification"] is None
    assert record["citation"]["status"] == "cited"
    assert CITE_URL in record["citation"]["sources"][0]["resolved_urls"]


def test_cite_redirect_evidence_cannot_enter_as_verified(tmp_path):
    store = CopyStore(tmp_path / "copies")
    ref = "sha256:" + "d" * 64
    store.record_citation(
        ref, source_url="https://board.example.org/results", retrieved_at=FETCHED,
        resolved_urls=[CITE_URL],
    )
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["snapshot_ref"] = ref
    row["sources"][0]["resolved_urls"] = [CITE_URL]
    index = loaded(replace(snapshot_input(), evidence=[row]), source_cache=store)
    rows = index.evidence("lab/alpha", "swe_bench_pro")
    assert len(rows) == 1
    assert rows[0].verified is False
    record = index.record(rows[0].record_id)
    assert record["verification"] is None
    assert record["citation"]["status"] == "cited"


def test_cite_copy_marker_blocks_verification_after_redirect(tmp_path):
    store = CopyStore(tmp_path / "copies")
    store.record_citation("sha256:" + "0" * 64, source_url=SOURCES["src-lab-docs"],
                          retrieved_at=FETCHED, resolved_urls=[CITE_URL])
    source = Source(id="src-lab-docs", url=SOURCES["src-lab-docs"], cited_regions=[
        {"id": "r1", "locator": {"kind": "page", "value": ""}},
    ])
    regions = verify.StoredRegions(store, {source.id: source})
    result = verify.verify(claim(), regions, (), today=TODAY)
    assert result.outcome == "cited"
    assert result.verification is None


def test_cite_latest_mismatch_in_log_still_quarantines():
    inputs = snapshot_input(outcome="verified")
    inputs = replace(inputs, verifications=[verification(
        "fact", "lab/alpha#model.context_window", "mismatch", day="2026-10-19",
    )])
    assert loaded(inputs).fact("lab/alpha", "model.context_window").state == "unknown"


@pytest.mark.parametrize("specialized", ["xai_matrix", "dated_price", "evidence"])
def test_cite_policy_precedes_specialized_verification(specialized):
    request = claim()
    if specialized == "xai_matrix":
        request = replace(request, subject="xai/subscription/supergrok-lite",
                          field="offering.subscription.models_covered")
    elif specialized == "dated_price":
        request = replace(request, conditions={"effective_from": "2026-10-01"})
    else:
        request = replace(request, value={"score": 55.0})
    assert verify.verify(request, CiteRegions(), (), today=TODAY).outcome == "cited"


def test_cite_stored_regions_refuses_historical_copy(tmp_path):
    store = CopyStore(tmp_path / "copies")
    ref = store.put(b"historical synthetic fixture", source_url="https://fixture.example/")
    source = Source(id="source", url=CITE_URL, cited_regions=[
        {"id": "page", "locator": {"kind": "page", "value": ""}},
    ])
    regions = verify.StoredRegions(store, {source.id: source}, cache_documents=True)
    assert regions.text(source.id, ref, "page") is None
    assert regions._documents == {}


ORDINARY = "https://example.org/models"
REDIRECT = "https://example.org/redirect"
PERPLEXITY = "https://www.perplexity.ai/pro"
CONTEXT = ("lab/alpha", "model.context_window")


def rejected(inputs, source_cache=None):
    """Why each fact stayed out: the reason the compiler recorded."""
    from decision.snapshot import _compile

    c = _compile(inputs, None, None, TODAY, False, source_cache)
    return {key: reason for key, (reason, _urls) in c.rejected.items()}


def fetcher_store(tmp_path, ref, *, source_url=REDIRECT, resolved_urls=(CITE_URL,)):
    store = CopyStore(tmp_path / "copies")
    store.record_citation(ref, source_url=source_url, retrieved_at=FETCHED,
                          resolved_urls=list(resolved_urls))
    return store


def card_redirect(inputs, ref=None):
    for row in inputs.models[0]["facts"]:
        row["sources"][0]["resolved_urls"] = [CITE_URL]
        if ref is not None:
            row["sources"][0]["snapshot_ref"] = ref
    return inputs


@pytest.mark.parametrize("url,cited", [
    ("javascript://x.ai/", False),
    ("javascript://x.ai/%0aalert(1)", False),
    ("ftp://x.ai/", False),
    ("//x.ai/pricing", False),
    ("https://X.AI./", True),
    ("https://x.ai/pricing", True),
    (PERPLEXITY, True),
])
def test_cite_only_requires_an_http_scheme(url, cited):
    assert is_cite_only_restrictive(url) is cited
    assert cite_only_origin_restrictive("https://example.org/start", [url]) is cited


@pytest.mark.parametrize("url", ["https://x.ai/pricing", PERPLEXITY])
def test_registered_cite_only_fact_is_still_cited(url):
    index = loaded(snapshot_input(url=url, outcome=None))
    row = index.fact(*CONTEXT)
    assert row.state == "known" and row.value == 128000
    record = index.record(row.record_id)
    assert record["verification"] is None
    assert record["citation"]["status"] == "cited"
    assert record["citation"]["sources"][0]["url"] == url


@pytest.mark.parametrize("with_store", [False, True])
@pytest.mark.parametrize("outcome", ["mismatch", "unreachable", None])
def test_forged_resolved_urls_stay_quarantined(tmp_path, outcome, with_store):
    """A card's own redirect never stands in for verification, store or no store."""
    inputs = card_redirect(snapshot_input(outcome=outcome, url=REDIRECT))
    store = CopyStore(tmp_path / "copies") if with_store else None
    assert loaded(inputs, source_cache=store).fact(*CONTEXT).state == "unknown"
    assert rejected(inputs, store)[CONTEXT] == f"quarantined ({outcome or 'unverified'})"


@pytest.mark.parametrize("with_store", [False, True])
def test_forged_resolved_urls_leave_a_verified_fact_verified_not_cited(tmp_path, with_store):
    inputs = card_redirect(snapshot_input(outcome="verified", url=REDIRECT))
    store = CopyStore(tmp_path / "copies") if with_store else None
    index = loaded(inputs, source_cache=store)
    record = index.record(index.fact(*CONTEXT).record_id)
    assert record["verification"]["outcome"] == "verified"
    assert "citation" not in record


@pytest.mark.parametrize("outcome", [None, "verified"])
def test_fetcher_recorded_redirect_is_still_cited(tmp_path, outcome):
    ref = "sha256:" + "a" * 64
    store = fetcher_store(tmp_path, ref)
    inputs = card_redirect(snapshot_input(url=REDIRECT, outcome=outcome), ref)
    for row in inputs.models[0]["facts"]:
        row["sources"][0]["resolved_urls"] = ["https://example.org/card-claim"]
    index = loaded(inputs, source_cache=store)
    row = index.fact(*CONTEXT)
    assert row.state == "known"
    record = index.record(row.record_id)
    assert record["verification"] is None
    assert record["citation"]["status"] == "cited"
    assert record["citation"]["sources"][0]["resolved_urls"] == [CITE_URL]


def test_fetcher_redirect_without_its_store_needs_verification(tmp_path):
    ref = "sha256:" + "a" * 64
    inputs = snapshot_input(url=REDIRECT, outcome=None)
    for row in inputs.models[0]["facts"]:
        row["sources"][0]["snapshot_ref"] = ref
    assert rejected(inputs)[CONTEXT] == "quarantined (unverified)"


def test_build_from_repo_opens_the_configured_fetcher_store(tmp_path, monkeypatch):
    from decision import snapshot

    seen = []
    monkeypatch.setattr(snapshot, "collect_repo", lambda root, **_: SnapshotInputs())
    monkeypatch.setattr(snapshot, "excluded_sources", lambda: None)
    monkeypatch.setattr(snapshot, "build_snapshot",
                        lambda inputs, **kwargs: seen.append(kwargs["source_cache"]))
    monkeypatch.delenv("MODELSPEC_SOURCE_CACHE", raising=False)
    snapshot.build_from_repo(tmp_path, premier=None, as_of=TODAY, registry=object())
    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", str(tmp_path / "copies"))
    snapshot.build_from_repo(tmp_path, premier=None, as_of=TODAY, registry=object())
    assert seen[0] is None
    assert isinstance(seen[1], CopyStore) and seen[1].root == tmp_path / "copies"


@pytest.mark.parametrize("damage", ["unparseable", "other_hash", "other_source", "bad_redirects"])
@pytest.mark.parametrize("registered", [REDIRECT, CITE_URL])
def test_unreadable_fetcher_record_fails_closed(tmp_path, damage, registered):
    """A store error never reads as "no redirect": the fact stays out even when verified."""
    ref = "sha256:" + "e" * 64
    store = fetcher_store(tmp_path, ref, source_url=registered)
    path = store.path(ref).with_suffix(".citation.json")
    import json

    record = json.loads(path.read_text())
    if damage == "unparseable":
        path.write_text("{not json")
    elif damage == "other_hash":
        path.write_text(json.dumps({**record, "snapshot_ref": "sha256:" + "f" * 64}))
    elif damage == "other_source":
        # Every record of the hash, the per-URL ones included, names another source.
        for target in (path, *path.parent.glob("*.citation.*.json")):
            target.write_text(json.dumps({**record, "url": "https://elsewhere.example/"}))
    else:
        path.write_text(json.dumps({**record, "resolved_urls": "https://x.ai/"}))
    inputs = card_redirect(snapshot_input(url=registered, outcome="verified"), ref)
    for row in inputs.models[0]["facts"]:
        row["sources"][0].pop("resolved_urls")
    assert loaded(inputs, source_cache=store).fact(*CONTEXT).state == "unknown"
    assert rejected(inputs, store)[CONTEXT] == "invalid_citation"


def _mixed(second, *, outcome):
    record = fact("model", "lab/alpha", "model.context_window", 128000,
                  source="src-cite", outcome=outcome)
    record["sources"] = [source_ref("src-cite"), second]
    for ref in record["sources"]:
        ref["retrieved_at"] = FETCHED.isoformat()
    return SnapshotInputs(
        models=[model("lab/alpha", facts=[record])],
        sources={"src-cite": CITE_URL, "src-ordinary": ORDINARY, "src-redirect": REDIRECT,
                 **SOURCES},
    )


@pytest.mark.parametrize("with_store", [False, True])
@pytest.mark.parametrize("outcome", [None, "verified"])
@pytest.mark.parametrize("second", ["ordinary", "card_redirect"])
def test_mixed_citation_fact_is_cited_with_every_ref(tmp_path, outcome, second, with_store):
    ref = {**source_ref("src-ordinary"), "snapshot_ref": "sha256:" + "1" * 64}
    if second == "card_redirect":
        ref["resolved_urls"] = [CITE_URL]
    inputs = _mixed(ref, outcome=outcome)
    store = CopyStore(tmp_path / "copies") if with_store else None
    index = loaded(inputs, source_cache=store)
    value = index.fact(*CONTEXT)
    assert value.state == "known" and value.value == 128000
    record = index.record(value.record_id)
    assert record["verification"] is None
    assert record["sources"] == inputs.models[0]["facts"][0]["sources"]
    assert record["citation"] == {
        "status": "cited", "sources": [
            {"source_id": "src-cite", "url": CITE_URL,
             "snapshot_ref": "sha256:" + "0" * 64,
             "retrieved_at": FETCHED.isoformat()},
            {"source_id": "src-ordinary", "url": ORDINARY,
             "snapshot_ref": "sha256:" + "1" * 64,
             "retrieved_at": FETCHED.isoformat(),
             **({"resolved_urls": [CITE_URL]} if second == "card_redirect" else {})},
        ],
    }
    assert value.record_id in index.cited_facts("lab/alpha")


@pytest.mark.parametrize("outcome", ["mismatch", "unreachable"])
def test_mixed_citation_does_not_override_failed_verification(outcome):
    inputs = _mixed(source_ref("src-ordinary"), outcome=outcome)
    assert loaded(inputs).fact(*CONTEXT).state == "unknown"
    assert rejected(inputs)[CONTEXT] == f"quarantined ({outcome})"


@pytest.mark.parametrize("damage", [{"snapshot_ref": "invalid"}, {"resolved_urls": None}])
def test_mixed_citation_with_malformed_retained_ref_is_excluded(damage):
    inputs = _mixed({**source_ref("src-ordinary"), **damage}, outcome="verified")
    assert loaded(inputs).fact(*CONTEXT).state == "unknown"
    assert rejected(inputs)[CONTEXT] == "invalid_citation"


def test_two_cited_refs_one_through_a_fetcher_redirect_are_cited(tmp_path):
    ref = {**source_ref("src-redirect"), "snapshot_ref": "sha256:" + "2" * 64}
    store = fetcher_store(tmp_path, ref["snapshot_ref"])
    inputs = _mixed(ref, outcome=None)
    assert loaded(inputs).fact(*CONTEXT).record_id in loaded(inputs).cited_facts("lab/alpha")
    index = loaded(inputs, source_cache=store)
    record = index.record(index.fact(*CONTEXT).record_id)
    assert [item["source_id"] for item in record["citation"]["sources"]] == [
        "src-cite", "src-redirect"]


@pytest.mark.parametrize("with_store", [False, True])
def test_card_redirect_keeps_evidence_out(tmp_path, with_store):
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["resolved_urls"] = [CITE_URL]
    store = CopyStore(tmp_path / "copies") if with_store else None
    index = loaded(replace(snapshot_input(url=ORDINARY), evidence=[row]), source_cache=store)
    assert index.evidence("lab/alpha", "swe_bench_pro") == ()


def test_fetcher_recorded_redirect_admits_cited_evidence(tmp_path):
    ref = "sha256:" + "b" * 64
    store = fetcher_store(tmp_path, ref, source_url=SOURCES["src-board"])
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["snapshot_ref"] = ref
    inputs = replace(snapshot_input(url=ORDINARY), evidence=[row])
    assert loaded(inputs).evidence("lab/alpha", "swe_bench_pro")
    index = loaded(inputs, source_cache=store)
    rows = index.evidence("lab/alpha", "swe_bench_pro")
    assert len(rows) == 1
    assert rows[0].verified is False
    assert index.record(rows[0].record_id)["citation"]["status"] == "cited"


def test_unreadable_fetcher_record_keeps_evidence_out(tmp_path):
    ref = "sha256:" + "b" * 64
    store = fetcher_store(tmp_path, ref, source_url=SOURCES["src-board"])
    store.path(ref).with_suffix(".citation.json").write_text("{not json")
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["snapshot_ref"] = ref
    inputs = replace(snapshot_input(url=ORDINARY), evidence=[row])
    assert loaded(inputs, source_cache=store).evidence("lab/alpha", "swe_bench_pro") == ()


@pytest.mark.parametrize("with_store", [False, True])
def test_subscription_helper_matches_snapshot_cite_only_admission(tmp_path, with_store):
    from tests.subscription_sources import admitted_subscription_facts

    root = tmp_path / "repo"
    (root / "registry").mkdir(parents=True)
    (root / "verification").mkdir()
    (root / "verification" / "log.jsonl").write_text("")
    urls = {"src-cite": CITE_URL, "src-ordinary": ORDINARY, "src-redirect": REDIRECT,
            "src-broken": "https://example.org/broken"}
    (root / "registry" / "sources.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "sources": [{"id": sid, "url": url} for sid, url in urls.items()],
    }))
    store = None
    redirect_ref, broken_ref = "sha256:" + "c" * 64, "sha256:" + "9" * 64
    if with_store:
        store = fetcher_store(tmp_path, redirect_ref, resolved_urls=[PERPLEXITY])
        store.record_citation(broken_ref, source_url=urls["src-broken"], retrieved_at=FETCHED,
                              resolved_urls=[CITE_URL])
        store.path(broken_ref).with_suffix(".citation.json").write_text("{not json")
    cite = source_ref("src-cite")
    ordinary = source_ref("src-ordinary")
    forged = {**source_ref("src-ordinary"), "resolved_urls": [CITE_URL]}
    redirect = {**source_ref("src-redirect"), "snapshot_ref": redirect_ref}
    broken = {**source_ref("src-broken"), "snapshot_ref": broken_ref}

    def row(plan, facet, value, sources, outcome="verified"):
        record = fact("offering", f"sambanova/subscription/{plan}", facet, value,
                      source=sources[0]["source_id"], outcome=outcome)
        record["sources"] = sources
        return record

    plans = {
        "pro": [
            row("pro", "offering.subscription.price", 20, [cite], outcome=None),
            row("pro", "offering.subscription.billing_period", "monthly", [forged],
                outcome="mismatch"),
            row("pro", "offering.subscription.models_covered", ["lab/alpha"],
                [cite, ordinary], outcome=None),
            row("pro", "offering.subscription.usage_allowance", "5x", [forged]),
        ],
        "max": [
            row("max", "offering.subscription.price", 20, [cite, ordinary]),
            row("max", "offering.subscription.billing_period", "monthly", [redirect],
                outcome=None),
            row("max", "offering.subscription.models_covered", ["lab/alpha"], [forged],
                outcome="unreachable"),
            row("max", "offering.subscription.usage_allowance", "5x", [broken]),
        ],
    }
    subscriptions = {f"sambanova/subscription/{plan}": subscription(plan=plan, facts=facts)
                     for plan, facts in plans.items()}
    index = loaded(SnapshotInputs(subscriptions=list(subscriptions.values()), sources=urls),
                   source_cache=store)
    admitted = {item["id"]: item["facts"] for item in index.subscription_offerings()}
    expected = admitted_subscription_facts(root, subscriptions, TODAY, store=store)
    assert admitted == expected
    pro, max_ = expected["sambanova/subscription/pro"], expected["sambanova/subscription/max"]
    assert set(pro) == {"offering.subscription.price", "offering.subscription.usage_allowance",
                        "offering.subscription.models_covered"}
    assert set(max_) == {"offering.subscription.price"} | (
        {"offering.subscription.billing_period"} if with_store
        else {"offering.subscription.usage_allowance"})


# REV-857 review probes (MODEL-420 round 3): each failed open before this fix.


def _write_marker(store, ref, body):
    path = store.path(ref).with_suffix(".citation.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body if isinstance(body, str) else __import__("json").dumps(body))
    return path


def _subscription_repo(root, urls):
    (root / "registry").mkdir(parents=True)
    (root / "verification").mkdir()
    (root / "verification/log.jsonl").write_text("")
    (root / "registry/sources.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "sources": [{"id": key, "url": val} for key, val in urls.items()],
    }))
    return root


def _subscription_admits(tmp_path, row, urls, store=None):
    """(snapshot admits the price, helper admits the price) for one subscription fact."""
    from tests.subscription_sources import admitted_subscription_facts

    sid, facet = "sambanova/subscription/pro", "offering.subscription.price"
    sub = subscription(facts=[row])
    index = loaded(SnapshotInputs(subscriptions=[sub], sources=urls), source_cache=store)
    helper = admitted_subscription_facts(_subscription_repo(tmp_path / "repo", urls),
                                         {sid: sub}, TODAY, store=store)
    served = {entry["id"]: entry["facts"] for entry in index.subscription_offerings()}
    return facet in served[sid], facet in helper[sid]


@pytest.mark.parametrize("damage", ["directory", "dangling_symlink", "top_level_list",
                                    "top_level_null", "top_level_string"])
def test_unreadable_marker_must_exclude_fact_and_evidence(tmp_path, damage):
    inputs = snapshot_input(url=SOURCES["src-lab-docs"], outcome="verified")
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["snapshot_ref"] = "sha256:" + "b" * 64
    inputs = replace(inputs, evidence=[row])
    store = CopyStore(tmp_path / "cache")
    for ref in [inputs.models[0]["facts"][0]["sources"][0]["snapshot_ref"],
                row["sources"][0]["snapshot_ref"]]:
        path = store.path(ref).with_suffix(".citation.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        if damage == "directory":
            path.mkdir()
        elif damage == "dangling_symlink":
            path.symlink_to(tmp_path / "missing")
        else:
            path.write_text({"top_level_list": "[]", "top_level_null": "null",
                             "top_level_string": '"x"'}[damage])
    index = loaded(inputs, source_cache=store)
    observed = (index.fact(*CONTEXT).state,
                len(index.evidence("lab/alpha", "swe_bench_pro")),
                rejected(inputs, store).get(CONTEXT))
    assert observed == ("unknown", 0, "invalid_citation")
    assert store.has(inputs.models[0]["facts"][0]["sources"][0]["snapshot_ref"]) is False


@pytest.mark.parametrize("redirects", [None, {}, False, "", {"https://x.ai/": "bad"},
                                       ["http://["], ["javascript:alert(1)"], [7]])
def test_malformed_store_redirects_must_fail_closed_and_match_helper(tmp_path, redirects):
    row = fact("offering", "sambanova/subscription/pro", "offering.subscription.price", 20,
               source="src-cite", outcome=None)
    store = CopyStore(tmp_path / "cache")
    _write_marker(store, row["sources"][0]["snapshot_ref"], {
        "snapshot_ref": row["sources"][0]["snapshot_ref"], "url": CITE_URL,
        "resolved_urls": redirects,
    })
    assert _subscription_admits(tmp_path, row, {"src-cite": CITE_URL}, store) == (False, False)


def test_well_formed_store_record_keeps_a_registered_cite_only_fact(tmp_path):
    row = fact("offering", "sambanova/subscription/pro", "offering.subscription.price", 20,
               source="src-cite", outcome=None)
    store = CopyStore(tmp_path / "cache")
    store.record_citation(row["sources"][0]["snapshot_ref"], source_url=CITE_URL,
                          retrieved_at=FETCHED)
    assert _subscription_admits(tmp_path, row, {"src-cite": CITE_URL}, store) == (True, True)


@pytest.mark.parametrize("url", [
    "https://evil.example\\@x.ai/", "https://x.ai:bad/", "https://x.ai:99999/",
    "https://x.ai@evil.example/", "https://user:pw@x.ai/",
])
def test_non_cite_or_invalid_store_url_cannot_admit_unverified_fact(tmp_path, url):
    inputs = snapshot_input(url=ORDINARY)
    ref = inputs.models[0]["facts"][0]["sources"][0]["snapshot_ref"]
    store = CopyStore(tmp_path / "cache")
    _write_marker(store, ref, {"snapshot_ref": ref, "url": ORDINARY, "resolved_urls": [url],
                               "retrieved_at": FETCHED.isoformat()})
    assert loaded(inputs, source_cache=store).fact(*CONTEXT).state == "unknown"


@pytest.mark.parametrize("url,host", [
    ("https://evil.example\\@x.ai/", "evil.example"),
    ("https://X.AI./", "x.ai"),
    ("https://x.ai。/", "x.ai"),
    ("https://ｘ.ai/", "x.ai"),
    ("javascript://x.ai/", None),
])
def test_one_canonical_host_matches_http_url(url, host):
    from pydantic import HttpUrl

    from decision.retention import canonical_host

    assert canonical_host(url) == host
    if host is not None:
        assert HttpUrl(url).host.rstrip(".") == host


@pytest.mark.parametrize("url", ["https://x.ai:bad/", "https://x.ai:99999/",
                                 "https://x.ai@evil.example/", "http://["])
def test_invalid_http_urls_are_refused_not_guessed(url):
    from decision.retention import canonical_host, cite_only_status

    with pytest.raises(ValueError):
        canonical_host(url)
    assert cite_only_status(url) is None
    assert is_cite_only_restrictive(url) is True  # restrictive for retention, never a grant


def test_card_parse_error_matches_subscription_helper(tmp_path):
    row = fact("offering", "sambanova/subscription/pro", "offering.subscription.price", 20,
               source="src-pricing")
    row["sources"][0]["resolved_urls"] = ["http://["]
    assert _subscription_admits(tmp_path, row, {"src-pricing": SOURCES["src-pricing"]}) == (
        False, False)


@pytest.mark.parametrize("value", [None, {}, False, "", ["javascript:alert(1)"], [7]])
def test_malformed_card_redirects_fail_closed_with_parity(tmp_path, value):
    row = fact("offering", "sambanova/subscription/pro", "offering.subscription.price", 20,
               source="src-pricing")
    row["sources"][0]["resolved_urls"] = value
    assert _subscription_admits(tmp_path, row, {"src-pricing": SOURCES["src-pricing"]}) == (
        False, False)


@pytest.mark.parametrize("url", [
    "javascript://x.ai/%0aalert(1)", "JaVaScRiPt://x.ai/%0aalert(1)",
    "data:text/html,<script>alert(1)</script>", " javascript:alert(1)",
    "\tjavascript:alert(1)", "%6aavascript:alert(1)", "//evil.example/",
])
def test_score_source_renderer_refuses_unsafe_links(tmp_path, monkeypatch, url):
    from pipeline.load import Catalogue, Model, load_models
    from pipeline.render import model_page
    from tests.test_cite_only_exports import BUILD, card_tree

    front, path = card_tree(tmp_path, "https://example.org/models")
    front["benchmarks"]["benchmark_source"] = url
    path.write_text("---\n" + yaml.safe_dump(front) + "---\nSynthetic fixture.\n")
    model = load_models(tmp_path)[0]
    monkeypatch.setattr(Model, "scores_citation",
                        property(lambda self: {"status": "cited", "url": url}))
    page = model_page(model, BUILD, {}, Catalogue(BUILD.as_of))
    notice = page.split("Cited, not machine-verified", 1)[1].split("</div>", 1)[0]
    assert "<a" not in notice
    assert "score source" in notice


@pytest.mark.parametrize("dot", ["。", "．", "｡"])
def test_unicode_terminal_dot_cannot_reopen_evidence(dot):
    from pydantic import HttpUrl

    url = "https://x.ai" + dot + "/"
    assert str(HttpUrl(url)) == "https://x.ai./"
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["sources"][0]["resolved_urls"] = [url]
    inputs = replace(snapshot_input(url=SOURCES["src-lab-docs"]), evidence=[row])
    assert loaded(inputs).evidence("lab/alpha", "swe_bench_pro") == ()
