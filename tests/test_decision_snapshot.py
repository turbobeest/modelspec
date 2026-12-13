"""The snapshot builder, its completeness gate and its loader (MODEL-138)."""

from __future__ import annotations

import base64
import dataclasses
import gc
import gzip
import json
import random
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from decision import snapshot as snap
from decision.excluded import REMOVED_HOSTS
from decision.model import value_hash
from decision.registry import Registry
from decision.registry import default as default_registry
from decision.snapshot import (
    UNKNOWN,
    Bitset3,
    CompletenessError,
    EvidenceValue,
    FactValue,
    SnapshotBuildError,
    SnapshotError,
    SnapshotIndex,
    SnapshotInputs,
    SnapshotIntegrityError,
    build_snapshot,
    load_snapshot,
)
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    evidence,
    fact,
    model,
    offering,
    registry_with_not_applicable,
    subscription,
    thirty_models,
    verification,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
AS_OF = date(2026, 9, 24)
KEY = b"test-key-not-a-secret"


pytestmark = pytest.mark.usefixtures("private_mode_register")


def ed25519_keys(key_id: str = "test-2026-09"):
    private = Ed25519PrivateKey.generate()
    private_raw = private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return (
        snap.Ed25519Signer(key_id, private_raw),
        {key_id: public_raw},
    )


# Completeness tests intentionally exercise a small slice of the real registry
# so each missing-value assertion stays focused.
_ALL_REGISTRY = default_registry()
_FACET_IDS = (
    "model.context_window",
    "model.weights_openness",
    "model.input_modalities",
    "licence.user_cap",
    "model.parameters_total",
    "estimate.capability",
    "offering.provider",
    "offering.region",
    "offering.tier",
    "offering.price.input",
    "offering.price.batch_input",
    "offering.speed.throughput",
    "evidence.benchmark",
)
COMPLETENESS_REGISTRY = Registry(
    units={},
    source_kinds={},
    facets={id_: _ALL_REGISTRY.facet(id_) for id_ in _FACET_IDS},
    providers={},
    harnesses={},
    domains={},
    named_lists={
        "benchmarks": lambda: frozenset(),
        "registry:domains": lambda: frozenset(),
        "registry:providers": lambda: frozenset(p.id for p in _ALL_REGISTRY.providers()),
        "iso_3166_1_alpha_2": None,
    },
)
REGISTRY = _ALL_REGISTRY


def inputs(**overrides) -> SnapshotInputs:
    base = dict(
        models=[model("lab/alpha"), model("lab/beta", context=32000),
                model("lab/old", lifecycle="retired")],
        offerings=[offering("lab/alpha"), offering("lab/beta", price=0.5, batch=0.25),
                   offering("lab/old")],
        subscriptions=[],
        evidence=[
            evidence("lab/alpha", "swe_bench_pro", 55.0),
            evidence("lab/alpha", "swe_bench_pro", 61.0, measured_by="provider_self_report",
                     effort="high", day="2026-09-10"),
            evidence("lab/alpha", "gpqa_diamond", 80.0),
            evidence("lab/beta", "swe_bench_pro", 40.0, day="2026-05-01"),
        ],
        sources=SOURCES,
        benchmark_domains={
            "swe_bench_pro": [("software_engineering", "direct")],
            "gpqa_diamond": [("engineering_stem", "direct"), ("reasoning", "proxy")],
        },
    )
    base.update(overrides)
    return SnapshotInputs(**base)


def build(tmp_path: Path, name="snap.json.gz", *, key=None, premier=None,
          guard=None, **overrides) -> Path:
    selected = COMPLETENESS_REGISTRY if premier is not None else REGISTRY
    built = build_snapshot(inputs(**overrides), registry=selected, premier=premier,
                           as_of=AS_OF, guard=guard)
    path = tmp_path / name
    built.write(path, key=key)
    return path


def load(path: Path, **kw):
    kw.setdefault("key", None)
    kw.setdefault("public_keys", {})
    return load_snapshot(path, **kw)


# ── determinism ────────────────────────────────────────────────────────────


def test_same_inputs_give_a_byte_identical_snapshot(tmp_path):
    a = build(tmp_path, "a.json.gz")
    b = build(tmp_path, "b.json.gz")
    assert a.read_bytes() == b.read_bytes()


def test_subscription_offerings_round_trip_without_becoming_candidates(tmp_path):
    path = build(tmp_path, subscriptions=[subscription()])
    index = load(path)

    assert index.subscription_offerings() == ({
        "id": "sambanova/subscription/pro",
        "provider": "sambanova",
        "plan": "pro",
        "name": "Pro",
        "facts": {
            "offering.subscription.billing_period": FactValue(
                "known", "monthly", ("src-pricing",)
            ),
            "offering.subscription.models_covered": FactValue(
                "known", ["lab/alpha"], ("src-pricing",)
            ),
            "offering.subscription.price": FactValue("known", 20, ("src-pricing",)),
            "offering.subscription.programmatic_or_agent_use": FactValue(
                "known", "Coding harness included", ("src-pricing",)
            ),
            "offering.subscription.usage_allowance": FactValue(
                "known", "5x standard usage per five-hour session", ("src-pricing",)
            ),
        },
    },)
    assert "sambanova/subscription/pro" not in index.candidates()


def test_subscription_data_does_not_change_an_existing_decision(tmp_path):
    from decision.contract import parse_spec
    from decision.engine import decide
    from decision.registry import facet

    plain = load(build(tmp_path, "plain.gz"))
    with_subscription = load(build(
        tmp_path, "subscription.gz", subscriptions=[subscription()]
    ))
    request = parse_spec({
        "spec_version": 1,
        "capabilities": {"software_engineering": "required"},
        "where": [],
        "optimize": {"max": "swe_bench_pro @independent"},
        "explain": "none",
    }, facets=facet)

    before = decide(request, plain, facets=facet)
    after = decide(request, with_subscription, facets=facet)

    assert [row.offering for row in after.results] == [row.offering for row in before.results]
    assert [row.model_dump(exclude={"decision"}) for row in after.results] == [
        row.model_dump(exclude={"decision"}) for row in before.results
    ]
    assert after.may_qualify == before.may_qualify
    assert after.eliminated == before.eliminated


def test_production_snapshot_admits_supported_subscription_facts(tmp_path, subscription_repository):
    from decision.model import verification_counts
    from decision.retention import cite_only_status
    from decision.sources import load_sources
    from tests.subscription_sources import admitted_subscription_facts, source_subscriptions

    source = source_subscriptions(subscription_repository, REGISTRY)
    expected = admitted_subscription_facts(
        subscription_repository, source, date(2026, 9, 28), registry=REGISTRY)
    collected = snap.collect_repo(subscription_repository)
    path = tmp_path / "production.json.gz"
    build_snapshot(collected, registry=REGISTRY, as_of=date(2026, 9, 28)).write(path)
    index = load(path)

    vendors = {vendor.id for vendor in REGISTRY.vendors()}  # MODEL-205 pins its own
    subscriptions = {row["id"]: row for row in index.subscription_offerings()
                     if row["provider"] not in vendors}
    assert set(subscriptions) == set(source)
    assert {sid: row["facts"] for sid, row in subscriptions.items()} == expected

    # Checks against the raw YAML and log, not the helper, so a fault shared by
    # the helper and the snapshot still fails. They are derived from the linked
    # data because curation legitimately changes plan values (MODEL-425).
    log = {}
    for line in (subscription_repository / "verification/log.jsonl").read_text().splitlines():
        if line.strip():
            record = json.loads(line)
            log.setdefault(record["target"]["id"], []).append(record)
    urls = {source_id: str(s.url) for source_id, s in
            load_sources(subscription_repository / "registry/sources.yaml").items()}
    shapes, routes = set(), set()
    for sid, row in source.items():
        raw = {fact["facet"]: fact for fact in row["facts"]}
        for facet, admitted in subscriptions[sid]["facts"].items():
            fact = raw[facet]
            assert fact["state"] != "unknown", (sid, facet)
            # Value, value type and sources reach the snapshot unchanged.
            assert admitted == FactValue(
                fact["state"], fact.get("value"),
                tuple(sorted({ref["source_id"] for ref in fact["sources"]}))), (sid, facet)
            assert type(admitted.value) is type(fact.get("value")), (sid, facet)
            # Granting: only registered cite-only URLs admit a fact without a
            # verified record; a card redirect or a malformed URL never does.
            if all(cite_only_status(urls[ref["source_id"]]) is True for ref in fact["sources"]):
                routes.add("cite-only")
            else:
                # Without a cite-only source, a fact enters only on an independent
                # verified record for its current value; a re-curated value waits.
                fid = f"{sid}#{facet}"
                assert any(
                    record["target"]["kind"] == "fact"
                    and record["target"]["id"] == fid
                    and record["target"].get("value_hash") == value_hash(fact.get("value"))
                    and record["outcome"] == "verified"
                    and verification_counts("verified", record["collector"]["model_family"],
                                            record["verifier"]["model_family"])
                    for record in (fact.get("verification"), *log.get(fid, ())) if record
                ), (sid, facet)
                routes.add("verified")
            if fact["state"] == "known":
                shapes.add((facet, type(fact["value"])))
    # Not vacuous: both admission routes and each value shape reach the snapshot.
    assert routes == {"verified", "cite-only"}
    assert {("offering.subscription.price", int), ("offering.subscription.price", float),
            ("offering.subscription.models_covered", list),
            ("offering.subscription.usage_allowance", str)} <= shapes
    known_facets = {
        facet_id
        for subscription in subscriptions.values()
        for facet_id, fact in subscription["facts"].items()
        if fact.state == "known"
    }
    assert known_facets == {
        facet_id for facts in expected.values() for facet_id, fact in facts.items()
        if fact.state == "known"
    }
    assert not set(subscriptions).intersection(index.candidates())


def test_input_order_does_not_change_the_snapshot(tmp_path):
    a = build(tmp_path, "a.json.gz")
    base = inputs()
    rng = random.Random(7)
    shuffled = {}
    for name in ("models", "offerings", "evidence"):
        rows = list(getattr(base, name))
        rng.shuffle(rows)
        shuffled[name] = rows
    b = build(tmp_path, "b.json.gz", **shuffled)
    assert a.read_bytes() == b.read_bytes()


def test_signed_snapshots_are_byte_identical_too(tmp_path):
    assert build(tmp_path, "a", key=KEY).read_bytes() == build(tmp_path, "b", key=KEY).read_bytes()


def test_ed25519_signature_is_alongside_hmac_and_names_its_key(tmp_path):
    signer, public_keys = ed25519_keys()
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    data = built.to_bytes(key=KEY, ed25519_signer=signer)
    envelope = json.loads(gzip.decompress(data))

    assert envelope["signature"]["alg"] == "hmac-sha256"
    assert envelope["signatures"] == [{
        "alg": "ed25519",
        "key_id": "test-2026-09",
        "value": envelope["signatures"][0]["value"],
    }]
    assert base64.b64decode(envelope["signatures"][0]["value"], validate=True)
    assert snap.load_snapshot_bytes(data, key=None, public_keys=public_keys).signature_verified


def test_ed25519_verification_accepts_any_pinned_rotation_key(tmp_path):
    old_signer, old_public = ed25519_keys("test-old")
    new_signer, new_public = ed25519_keys("test-new")
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    data = built.to_bytes(key=None, ed25519_signer=new_signer)

    loaded = snap.load_snapshot_bytes(
        data,
        key=None,
        public_keys=old_public | new_public,
    )

    assert loaded.signature_verified is True
    assert loaded.signature_key_id == "test-new"


def test_ed25519_refuses_a_rehashed_tampered_snapshot(tmp_path):
    signer, public_keys = ed25519_keys()
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    envelope = json.loads(gzip.decompress(
        built.to_bytes(key=None, ed25519_signer=signer)
    ))
    envelope["content"]["lineup"]["facets"]["model.context_window"]["value"][0] = 1
    digest = snap.content_hash(envelope["content"])
    envelope["content_hash"] = digest
    envelope["snapshot_id"] = snap.snapshot_id_for(digest)
    forged = gzip.compress(json.dumps(envelope).encode())

    with pytest.raises(SnapshotIntegrityError, match="Ed25519 signature"):
        snap.load_snapshot_bytes(forged, key=None, public_keys=public_keys)


def test_empty_public_key_set_reports_the_provisioning_state(tmp_path):
    index = snap.load_snapshot_bytes(
        build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF).to_bytes(key=KEY),
        key=None,
        public_keys={},
    )

    assert index.signature_verified is False
    assert index.signature_status == "unsigned (ed25519 key not yet provisioned)"


@pytest.mark.parametrize("key_format", ["pem", "raw-base64"])
def test_ci_ed25519_key_accepts_the_documented_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_format: str
) -> None:
    private = Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    key_set = tmp_path / "snapshot-keys.json"
    key_set.write_text(json.dumps({
        "format": "modelspec.snapshot-keys",
        "version": 1,
        "keys": [{
            "key_id": "test-ci",
            "alg": "ed25519",
            "public_key": base64.b64encode(public_raw).decode(),
        }],
    }))
    if key_format == "pem":
        secret = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
    else:
        secret = base64.b64encode(private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )).decode()
    monkeypatch.setattr(snap, "PUBLIC_KEY_SET_PATH", key_set)
    monkeypatch.setenv(snap.ED25519_KEY_ENV, secret)

    signer = snap.env_ed25519_signer()
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    data = built.to_bytes(key=None)
    loaded = snap.load_snapshot_bytes(data, key=None)

    assert signer is not None
    assert signer.key_id == "test-ci"
    assert loaded.signature_verified is True
    assert loaded.signature_key_id == "test-ci"


def test_empty_public_key_set_skips_env_ed25519_signing_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = Ed25519PrivateKey.generate()
    secret = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    key_set = tmp_path / "snapshot-keys.json"
    key_set.write_text(json.dumps({
        "format": "modelspec.snapshot-keys",
        "version": 1,
        "keys": [],
    }))
    monkeypatch.setattr(snap, "PUBLIC_KEY_SET_PATH", key_set)
    monkeypatch.setenv(snap.ED25519_KEY_ENV, secret)
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)

    with pytest.warns(RuntimeWarning, match="skipping Ed25519 signing"):
        data = built.to_bytes(key=KEY)

    envelope = json.loads(gzip.decompress(data))
    assert envelope["signature"]["alg"] == "hmac-sha256"
    assert envelope["signatures"] == []
    assert snap.load_snapshot_bytes(data, key=KEY).signature_verified is True


def test_unpinned_env_ed25519_key_fails_before_writing_a_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = Ed25519PrivateKey.generate()
    _, other_public = ed25519_keys("test-other")
    key_set = tmp_path / "snapshot-keys.json"
    key_set.write_text(json.dumps({
        "format": "modelspec.snapshot-keys",
        "version": 1,
        "keys": [{
            "key_id": key_id,
            "alg": "ed25519",
            "public_key": base64.b64encode(public).decode(),
        } for key_id, public in other_public.items()],
    }))
    secret = base64.b64encode(private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )).decode()
    monkeypatch.setattr(snap, "PUBLIC_KEY_SET_PATH", key_set)
    monkeypatch.setenv(snap.ED25519_KEY_ENV, secret)
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)

    with pytest.raises(SnapshotBuildError, match="not in snapshot-keys.json"):
        built.to_bytes(key=KEY)


def test_in_process_load_ignores_publisher_credentials_but_checks_the_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = Ed25519PrivateKey.generate()
    _, other_public = ed25519_keys("test-other")
    key_set = tmp_path / "snapshot-keys.json"
    key_set.write_text(json.dumps({
        "format": "modelspec.snapshot-keys",
        "version": 1,
        "keys": [{
            "key_id": key_id,
            "alg": "ed25519",
            "public_key": base64.b64encode(public).decode(),
        } for key_id, public in other_public.items()],
    }))
    secret = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    monkeypatch.setattr(snap, "PUBLIC_KEY_SET_PATH", key_set)
    monkeypatch.setenv(snap.ED25519_KEY_ENV, secret)
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)

    loaded = snap.load_built_snapshot(built, source="test build")

    assert loaded.snapshot_id == built.snapshot_id
    assert loaded.signature_verified is False
    tampered_content = json.loads(json.dumps(built.content))
    tampered_content["lineup"]["facets"]["model.context_window"]["value"][0] = 1
    tampered = snap.Snapshot(tampered_content, built.content_hash, built.snapshot_id)
    with pytest.raises(SnapshotIntegrityError, match="content hash mismatch"):
        snap.load_built_snapshot(tampered, source="tampered test build")


def test_snapshot_id_matches_the_contract_pattern(tmp_path):
    import re

    from decision.contract import SNAPSHOT_PATTERN

    index = load(build(tmp_path))
    assert re.match(SNAPSHOT_PATTERN, index.snapshot_id)
    assert index.content_hash.startswith("sha256:")
    assert index.snapshot_id == "snap_" + index.content_hash.removeprefix("sha256:")[:16]


# ── what never enters ──────────────────────────────────────────────────────


def test_unverified_and_failed_facts_never_enter(tmp_path):
    facts = [
        fact("model", "lab/alpha", "model.context_window", 128000, outcome=None),
        fact("model", "lab/alpha", "model.weights_openness", "closed_weights", outcome="mismatch"),
        fact("model", "lab/alpha", "model.input_modalities", ["text"], outcome="unreachable"),
    ]
    index = load(build(tmp_path, models=[model("lab/alpha", facts=facts)],
                       offerings=[], evidence=[]))
    for facet in ("model.context_window", "model.weights_openness", "model.input_modalities"):
        assert index.fact("lab/alpha", facet) == UNKNOWN
    assert index.excluded == {"quarantined": 3}


def test_the_verification_log_overrides_an_older_inline_verification(tmp_path):
    f = fact("model", "lab/alpha", "model.context_window", 128000, outcome=None)
    later = verification("fact", f["id"], "verified", day="2026-09-22")
    index = load(build(tmp_path, models=[model("lab/alpha", facts=[f])], offerings=[],
                       evidence=[], verifications=[later]))
    assert index.fact("lab/alpha", "model.context_window").value == 128000

    f2 = fact("model", "lab/alpha", "model.context_window", 128000)  # verified 09-20
    failed = verification("fact", f2["id"], "mismatch", day="2026-09-23")
    index = load(build(tmp_path, "b", models=[model("lab/alpha", facts=[f2])], offerings=[],
                       evidence=[], verifications=[failed]))
    assert index.fact("lab/alpha", "model.context_window") == UNKNOWN


def test_changed_value_is_quarantined_until_it_is_reverified(tmp_path):
    checked = fact("model", "lab/alpha", "model.context_window", 128000)
    checked["value"] = 64000
    index = load(build(
        tmp_path,
        models=[model("lab/alpha", facts=[checked])],
        offerings=[],
        evidence=[],
    ))
    assert index.fact("lab/alpha", "model.context_window") == UNKNOWN
    assert index.excluded == {"quarantined": 1}


@pytest.mark.parametrize(
    ("field", "mutated"),
    [
        ("interval", [51.0, 59.0]),
        ("n", 500),
        ("quality_flags", ["contamination_warning"]),
    ],
)
def test_changed_evidence_metadata_is_quarantined_until_reverified(
    tmp_path, field, mutated
):
    checked = evidence(
        "lab/alpha",
        "swe_bench_pro",
        55.0,
        interval=[52.0, 58.0],
        n=400,
        quality_flags=["deprecated"],
    )
    assert checked["verification"]["target"]["value_hash"] == value_hash({
        "score": 55.0,
        "interval": [52.0, 58.0],
        "n": 400,
        "quality_flags": ["deprecated"],
    })
    checked[field] = mutated

    index = load(build(tmp_path, evidence=[checked]))

    assert index.evidence("lab/alpha", "swe_bench_pro") == ()
    assert index.excluded == {"quarantined": 1}


def test_unverified_evidence_never_enters(tmp_path):
    rows = [evidence("lab/alpha", "swe_bench_pro", 55.0, outcome=None),
            evidence("lab/alpha", "swe_bench_pro", 56.0, outcome="mismatch")]
    index = load(build(tmp_path, evidence=rows))
    assert index.evidence("lab/alpha", "swe_bench_pro") == ()


def test_an_unresolved_source_keeps_a_fact_out(tmp_path):
    f = fact("model", "lab/alpha", "model.context_window", 128000, source="src-missing")
    index = load(build(tmp_path, models=[model("lab/alpha", facts=[f])], offerings=[], evidence=[]))
    assert index.fact("lab/alpha", "model.context_window") == UNKNOWN
    assert index.excluded == {"unresolved_source": 1}


def test_legacy_flat_scores_never_enter(tmp_path):
    """collect_repo reads cards; `benchmarks.scores` is never read (design §4.2)."""
    root = _mini_repo(tmp_path)
    collected = snap.collect_repo(root)
    assert [m["id"] for m in collected.models] == ["lab/alpha"]
    benchmarks = {e["benchmark_id"] for e in collected.evidence}
    assert benchmarks == {"swe_bench_pro"}  # the evidence row, not the scores block
    built = build_snapshot(collected, registry=REGISTRY, as_of=AS_OF)
    text = json.dumps(built.content)
    assert "legacy_only_bench" not in text


def _guard():
    return snap.excluded_sources()


def test_the_guard_matches_tests_test_removed_sources():
    from tests import test_removed_sources as removed

    guard = _guard()
    assert guard.hosts == tuple(removed.REMOVED_HOSTS)
    assert guard.text.pattern == removed.REMOVED_TEXT.pattern
    assert guard.text.flags == removed.REMOVED_TEXT.flags
    assert guard.ids.pattern == removed.REMOVED_ID.pattern


def test_excluded_sources_never_enter(tmp_path):
    host = _guard().hosts[0]
    bad_url = f"https://www.{host}/models"
    sources = {**SOURCES, "src-excluded": bad_url}
    facts = [fact("model", "lab/alpha", "model.context_window", 128000, source="src-excluded")]
    rows = [
        evidence("lab/alpha", "swe_bench_pro", 55.0, source="src-excluded"),
        evidence("lab/alpha", "gpqa_diamond", 80.0, source_url=bad_url),  # legacy URL field
        evidence("lab/alpha", "aa_something", 50.0),                      # an owned benchmark id
    ]
    built = build_snapshot(
        inputs(models=[model("lab/alpha", facts=facts)], offerings=[], evidence=rows,
               sources=sources),
        registry=REGISTRY, as_of=AS_OF, guard=_guard())
    path = tmp_path / "s"
    built.write(path)
    index = load(path)
    assert index.fact("lab/alpha", "model.context_window") == UNKNOWN
    assert index.evidence("lab/alpha", "swe_bench_pro") == ()
    assert index.evidence("lab/alpha", "gpqa_diamond") == ()
    assert index.excluded == {"excluded_source": 4}
    assert host not in gzip.decompress(path.read_bytes()).decode()


def test_the_output_scan_fails_a_build_that_names_an_excluded_source():
    host = _guard().hosts[0]
    facts = [fact("model", "lab/alpha", "model.weights_openness", f"see {host}")]
    with pytest.raises(SnapshotBuildError, match="excluded source"):
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[],
                              evidence=[]),
                       registry=REGISTRY, as_of=AS_OF, guard=_guard())


def test_retired_models_go_to_the_archive(tmp_path):
    path = build(tmp_path)
    index = load(path)
    assert "lab/old" not in index.candidates()
    assert "sambanova/lab/old/global/standard" not in index.candidates()
    with_archive = load(path, include_archive=True)
    assert "lab/old" in with_archive.candidates()
    assert with_archive.lifecycle("lab/old") == "retired"
    assert with_archive.lifecycle("sambanova/lab/old/global/standard") == "retired"
    assert with_archive.fact("lab/old", "model.context_window").value == 128000


def test_an_unregistered_facet_fails_loudly():
    facts = [fact("model", "lab/alpha", "model.colour", "blue")]
    with pytest.raises(SnapshotBuildError, match="model.colour"):
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[],
                              evidence=[]), registry=REGISTRY, as_of=AS_OF)


def test_a_card_cannot_author_not_applicable():
    facts = [fact("model", "lab/alpha", "model.context_window", None, state="not_applicable")]
    with pytest.raises(SnapshotBuildError, match="unknown state"):
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[],
                              evidence=[]), registry=REGISTRY, as_of=AS_OF)


def _refused_listing(row, at):
    """A held listing of ``row`` as filed, resting on the gate's refusal line for it: the listing
    and the raw refusal line (``SnapshotInputs.held``, ``cited_refusal_lines``)."""
    from datetime import UTC, datetime

    from decision.cited_change import fact_epoch
    from decision.held_list import line
    from decision.hold_evidence import refusal_line
    from decision.model import fact_verification_value

    subject, facet = row["subject"]["id"], row["facet"]
    when = datetime.fromisoformat(at).replace(tzinfo=UTC)
    bound = value_hash(fact_verification_value(row))
    refusal = json.dumps(refusal_line(subject=subject, facet=facet, value_hash=bound,
                                      reason="quarantined", epoch=fact_epoch(row),
                                      source_id="src-lab-docs", fetched=False, at=when),
                         sort_keys=True, ensure_ascii=False)
    return line(subject=subject, facet=facet, value_hash=bound, reason="refused",
                attempt_line=refusal, at=when), refusal


def test_a_held_at_cutoff_row_cannot_author_not_applicable():
    """A fact ruled after the build's cutoff, whose listing stands at it, is held without its
    sources being read (MODEL-610); its state is still checked."""
    row = fact("model", "lab/alpha", "model.context_window", None, state="not_applicable")
    row["derivation"] = {"owner_ruling": {"ruled_at": (AS_OF + timedelta(days=1)).isoformat()}}
    listing, refusal = _refused_listing(row, "2026-09-20T09:00:00")

    def built(held):
        return build_snapshot(inputs(models=[model("lab/alpha", facts=[row])], offerings=[],
                                     evidence=[], held=held, cited_refusal_lines=[refusal]),
                              registry=REGISTRY, as_of=AS_OF)

    with pytest.raises(SnapshotBuildError, match="unknown state"):
        built([listing])
    # Unlisted, the later ruling withholds the row before its state is read.
    assert built([]).content


def test_an_offering_of_an_unknown_model_fails_loudly():
    with pytest.raises(SnapshotBuildError, match="lab/ghost"):
        build_snapshot(inputs(offerings=[offering("lab/ghost")]), registry=REGISTRY, as_of=AS_OF)


@pytest.mark.parametrize(("part", "value"), [
    ("provider", "lab-api"),
    ("provider", "cursor"),  # a subscription-only vendor sells plans, not API offerings
    ("tier", "Tier0"),
])
def test_an_offering_identity_outside_the_registry_fails_loudly(part, value):
    row = {**offering("lab/alpha", facts=[]), part: value}
    with pytest.raises(SnapshotBuildError, match=f"offering.{part} '{value}' is not registered"):
        build_snapshot(inputs(offerings=[row]), registry=REGISTRY, as_of=AS_OF)


def test_an_offering_region_is_the_providers_own_name(tmp_path):
    row = {**offering("lab/alpha", facts=[]), "region": "singapore"}
    index = load(build(tmp_path, offerings=[row]))
    assert index.fact("sambanova/lab/alpha/singapore/standard", "offering.region") == FactValue(
        "known", "singapore", ())


def test_a_subscription_must_be_sold_by_a_registered_plan_owner(tmp_path):
    index = load(build(tmp_path, subscriptions=[subscription("cursor")]))
    assert [s["id"] for s in index.subscription_offerings()] == ["cursor/subscription/pro"]
    with pytest.raises(SnapshotBuildError, match="lab-api/subscription/pro.*lab-api"):
        build_snapshot(inputs(subscriptions=[subscription("lab-api")]),
                       registry=REGISTRY, as_of=AS_OF)


# ── the completeness gate ──────────────────────────────────────────────────


def test_the_gate_passes_a_complete_premier_set(tmp_path):
    offerings = [offering("lab/alpha", facts=[
        fact("offering", "sambanova/lab/alpha/global/standard", "offering.price.input", 3.0,
             source="src-pricing"),
        fact("offering", "sambanova/lab/alpha/global/standard", "offering.price.batch_input",
             "not_offered", source="src-pricing"),
    ])]
    build(tmp_path, premier=["lab/alpha"], offerings=offerings)


def test_the_gate_fails_on_one_missing_guaranteed_fact():
    facts = model("lab/alpha")["facts"]
    facts = [f for f in facts if f["facet"] != "model.context_window"]
    with pytest.raises(CompletenessError) as exc:
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[],
                              evidence=[]),
                       registry=COMPLETENESS_REGISTRY, premier=["lab/alpha"], as_of=AS_OF)
    assert [(g.subject, g.facet) for g in exc.value.gaps] == [("lab/alpha", "model.context_window")]
    message = str(exc.value)
    assert "lab/alpha" in message and "model.context_window" in message
    assert "no source" in message


def test_an_absent_copy_quarantines_unless_skipping_is_asked(tmp_path):
    """An empty cache records unreachable, and the newer row closes the gate.

    Asking ``StoredRegions`` to skip an absent copy leaves the older verified
    row in place, so the same build still admits the fact.
    """
    from datetime import UTC, datetime

    from decision import verify
    from decision.model import (
        CitedRegion, Source, SourceRef, TargetRef, Verification, VerificationActor,
    )
    from decision.sources import CopyStore

    today = date(2026, 9, 25)
    filed_at = datetime(2026, 9, 25, 12, tzinfo=UTC)
    source = Source(
        id="src-lab-docs",
        url="https://lab.example.com/docs/models",
        normaliser="html-default",
        cited_regions=[CitedRegion(id="r1", locator={"kind": "page", "value": ""})],
    )

    def run(root, *, skip_absent_copies: bool):
        claim = verify.Claim(
            target=TargetRef(kind="fact", id="lab/alpha#model.context_window"),
            subject="lab/alpha",
            names=("Alpha",),
            field="model.context_window",
            value=128000,
            unit="tokens",
            collector=VerificationActor(
                agent="collector-a", model_family="family-a", method="read"),
            sources=(SourceRef(
                source_id="src-lab-docs",
                snapshot_ref="sha256:" + "0" * 64,
                cited_regions=["r1"],
            ),),
        )
        log = verify.VerificationLog(root / "verification")
        log.append(Verification.model_validate(verification(
            "fact", "lab/alpha#model.context_window", "verified", "2026-09-20", value=128000,
        )))
        queue = verify.Queue(log.directory)
        queue.file(claim, at=filed_at)
        regions = verify.StoredRegions(
            CopyStore(root / "copies"), {source.id: source},
            skip_absent_copies=skip_absent_copies,
        )
        report = verify.run(
            queue, log, regions, verify.deterministic_extractors(), today=today, at=filed_at,
        )
        return log, report

    log, report = run(tmp_path / "closed", skip_absent_copies=False)
    assert [(row.target.id, row.outcome) for row in report.results] == [
        ("lab/alpha#model.context_window", "unreachable"),
    ]
    assert [row.outcome for row in log.records()] == ["verified", "unreachable"]
    with pytest.raises(CompletenessError) as exc:
        build_snapshot(
            inputs(
                models=[model("lab/alpha")],
                offerings=[],
                evidence=[],
                verifications=log.records(),
            ),
            registry=COMPLETENESS_REGISTRY,
            premier=["lab/alpha"],
            as_of=today,
        )
    assert [(gap.subject, gap.facet, gap.reason) for gap in exc.value.gaps] == [
        ("lab/alpha", "model.context_window", "quarantined (unreachable)"),
    ]

    log, report = run(tmp_path / "open", skip_absent_copies=True)
    assert [(row.target.id, row.outcome, row.verification) for row in report.results] == [
        ("lab/alpha#model.context_window", "skipped", None),
    ]
    assert report.results[0].reason == "no retained copy in this cache: src-lab-docs#r1"
    assert [row.outcome for row in log.records()] == ["verified"]
    built = build_snapshot(
        inputs(
            models=[model("lab/alpha")],
            offerings=[],
            evidence=[],
            verifications=log.records(),
        ),
        registry=COMPLETENESS_REGISTRY,
        premier=["lab/alpha"],
        as_of=today,
    )
    assert built.snapshot_id


def test_the_gate_names_the_source_of_an_unverified_fact():
    facts = model("lab/alpha")["facts"]
    facts[0] = fact("model", "lab/alpha", "model.context_window", 128000, outcome="mismatch")
    with pytest.raises(CompletenessError) as exc:
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[],
                              evidence=[]),
                       registry=COMPLETENESS_REGISTRY, premier=["lab/alpha"], as_of=AS_OF)
    (gap,) = exc.value.gaps
    assert gap.reason == "quarantined (mismatch)"
    assert gap.sources == (SOURCES["src-lab-docs"],)
    assert SOURCES["src-lab-docs"] in str(exc.value)


def test_the_gate_checks_guaranteed_offering_facets_and_ignores_best_effort():
    oid = "sambanova/lab/alpha/global/standard"
    no_price = offering("lab/alpha", facts=[])
    with pytest.raises(CompletenessError) as exc:
        build_snapshot(inputs(models=[model("lab/alpha")], offerings=[no_price], evidence=[]),
                       registry=COMPLETENESS_REGISTRY, premier=["lab/alpha"], as_of=AS_OF)
    assert [(g.subject, g.facet) for g in exc.value.gaps] == [
        (oid, "offering.price.batch_input"),
        (oid, "offering.price.input"),
    ]


def test_the_gate_skips_computed_facets():
    """`estimate.capability` is guaranteed but computed by MODEL-129 (slice 2)."""
    built = build_snapshot(
        inputs(offerings=[]),
        registry=COMPLETENESS_REGISTRY,
        premier=["lab/alpha"],
        as_of=AS_OF,
    )
    assert built.snapshot_id


def test_the_gate_accepts_verified_not_disclosed_states():
    facts = model("lab/alpha")["facts"]
    facts[0] = fact("model", "lab/alpha", "model.context_window", None, state="not_disclosed")
    build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[], evidence=[]),
                   registry=COMPLETENESS_REGISTRY, premier=["lab/alpha"], as_of=AS_OF)


def test_the_gate_rejects_an_unknown_state():
    facts = model("lab/alpha")["facts"]
    facts[0] = fact("model", "lab/alpha", "model.context_window", None, state="unknown",
                    source=None, outcome=None)
    with pytest.raises(CompletenessError, match="model.context_window"):
        build_snapshot(inputs(models=[model("lab/alpha", facts=facts)], offerings=[], evidence=[]),
                       registry=COMPLETENESS_REGISTRY, premier=["lab/alpha"], as_of=AS_OF)


def test_the_gate_fails_on_a_premier_model_missing_from_the_catalogue():
    with pytest.raises(CompletenessError, match="lab/ghost"):
        build_snapshot(inputs(), registry=COMPLETENESS_REGISTRY, premier=["lab/ghost"], as_of=AS_OF)


def test_retired_models_leave_the_premier_set():
    build_snapshot(inputs(models=[model("lab/alpha"), model("lab/old", lifecycle="retired",
                                                            facts=[])], offerings=[], evidence=[]),
                   registry=COMPLETENESS_REGISTRY, premier=["lab/alpha", "lab/old"], as_of=AS_OF)


def test_premier_file_formats(tmp_path):
    a = tmp_path / "a.yaml"
    a.write_text("- lab/b\n- lab/a\n")
    b = tmp_path / "b.yaml"
    b.write_text("schema_version: 1\nmodels:\n  - id: lab/a\n  - {model_id: lab/b, reason: top}\n")
    assert snap.load_premier(a) == ("lab/a", "lab/b")
    assert snap.load_premier(b) == ("lab/a", "lab/b")
    bad = tmp_path / "c.yaml"
    bad.write_text("models: []\n")
    with pytest.raises(SnapshotBuildError, match="no premier models"):
        snap.load_premier(bad)


# ── the loader ─────────────────────────────────────────────────────────────


def _rewrite(path: Path, mutate) -> None:
    envelope = json.loads(gzip.decompress(path.read_bytes()))
    mutate(envelope)
    path.write_bytes(gzip.compress(json.dumps(envelope).encode()))


def test_the_loader_rejects_tampered_content(tmp_path):
    path = build(tmp_path)

    def bump(env):
        env["content"]["lineup"]["facets"]["model.context_window"]["value"][0] = 10_000_000

    _rewrite(path, bump)
    with pytest.raises(SnapshotIntegrityError, match="content hash"):
        load(path)


def test_the_loader_rejects_a_recomputed_hash_without_the_key(tmp_path):
    path = build(tmp_path, key=KEY)

    def forge(env):
        env["content"]["lineup"]["facets"]["model.context_window"]["value"][0] = 10_000_000
        digest = snap.content_hash(env["content"])
        env["content_hash"] = digest
        env["snapshot_id"] = snap.snapshot_id_for(digest)

    _rewrite(path, forge)
    with pytest.raises(SnapshotIntegrityError, match="signature"):
        load(path, key=KEY)


def test_the_loader_verifies_a_signature(tmp_path):
    path = build(tmp_path, key=KEY)
    assert load(path, key=KEY).signature_verified is True
    with pytest.raises(SnapshotIntegrityError, match="signature"):
        load(path, key=b"another-key")
    assert load(path, key=None).signature_verified is False


@pytest.mark.parametrize("padding", [b"", b"\x00" * 16], ids=["adjacent", "zero-padded"])
def test_signed_snapshot_survives_concatenated_gzip_members(tmp_path, padding):
    path = build(tmp_path, key=KEY)
    original = load(path, key=KEY)
    raw = gzip.decompress(path.read_bytes())
    boundary = len(raw) // 2
    path.write_bytes(gzip.compress(raw[:boundary]) + padding
                     + gzip.compress(raw[boundary:]) + padding)

    loaded = load(path, key=KEY)
    assert loaded.signature_verified is True
    assert loaded.snapshot_id == original.snapshot_id
    assert loaded.content_hash == original.content_hash
    assert loaded.fact("lab/alpha", "model.context_window").value == 128000
    assert loaded.fact("lab/beta", "model.context_window").value == 32000


@pytest.mark.parametrize("damage", ["crc", "size", "truncated"])
def test_the_loader_rejects_a_damaged_gzip_footer(tmp_path, damage):
    path = build(tmp_path, key=KEY)
    data = bytearray(path.read_bytes())
    if damage == "truncated":
        del data[-1:]
    else:
        position = -8 if damage == "crc" else -4
        data[position] ^= 1
    path.write_bytes(data)

    with pytest.raises(SnapshotIntegrityError, match="not a gzipped JSON snapshot"):
        load(path, key=KEY)


def test_the_loader_rejects_an_unsigned_snapshot_when_a_key_is_set(tmp_path):
    with pytest.raises(SnapshotIntegrityError, match="unsigned"):
        load(build(tmp_path), key=KEY)


def test_the_key_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(snap.KEY_ENV, KEY.decode())
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    path = tmp_path / "s"
    built.write(path)  # key from the environment
    assert load_snapshot(path).signature_verified is True
    monkeypatch.delenv(snap.KEY_ENV)
    assert load_snapshot(path, public_keys={}).signature_verified is False


def test_the_loader_rejects_a_file_that_is_not_a_snapshot(tmp_path):
    path = tmp_path / "x"
    path.write_bytes(gzip.compress(b'{"format": "something-else"}'))
    with pytest.raises(SnapshotIntegrityError):
        load(path)
    path.write_bytes(b"not gzip")
    with pytest.raises(SnapshotIntegrityError):
        load(path)


# ── the SnapshotIndex protocol ─────────────────────────────────────────────


def test_the_index_satisfies_the_protocol(tmp_path):
    index = load(build(tmp_path))
    assert isinstance(index, SnapshotIndex)
    assert list(index.candidates()) == sorted(index.candidates())
    assert set(index.candidates()) == {
        "lab/alpha", "lab/beta",
        "sambanova/lab/alpha/global/standard", "sambanova/lab/beta/global/standard"}


def test_facts_carry_state_value_and_sources(tmp_path):
    index = load(build(tmp_path))
    assert index.fact("lab/alpha", "model.context_window") == FactValue(
        "known", 128000, ("src-lab-docs",))
    assert index.source_url("src-lab-docs") == SOURCES["src-lab-docs"]
    assert index.fact("lab/alpha", "model.parameters_total") == UNKNOWN
    with pytest.raises(KeyError, match="lab/nobody"):
        index.fact("lab/nobody", "model.context_window")


def test_offerings_inherit_their_models_facts(tmp_path):
    index = load(build(tmp_path))
    oid = "sambanova/lab/beta/global/standard"
    assert index.fact(oid, "model.context_window").value == 32000
    assert index.fact(oid, "offering.provider") == FactValue("known", "sambanova", ())
    assert index.fact(oid, "offering.price.input").value == 0.5
    assert index.fact("lab/beta", "offering.price.input") == UNKNOWN
    assert index.model_of(oid) == "lab/beta"
    assert index.kind(oid) == "offering"


def _ids(index, bits):
    return set(index.ids(bits))


def test_ids_where_is_three_valued(tmp_path):
    index = load(build(tmp_path))
    r = index.ids_where("offering.price.input", "<", 1)
    assert isinstance(r, Bitset3)
    assert _ids(index, r.passing) == {"sambanova/lab/beta/global/standard"}
    assert _ids(index, r.failing) == {"sambanova/lab/alpha/global/standard"}
    assert _ids(index, r.unknown) == {"lab/alpha", "lab/beta"}
    assert r.passing | r.failing | r.unknown == (1 << len(index.candidates())) - 1


def test_ids_where_on_numbers_windows_enums_and_sets(tmp_path):
    index = load(build(tmp_path))
    ge = index.ids_where("model.context_window", ">=", 100000)
    assert _ids(index, ge.passing) == {"lab/alpha", "sambanova/lab/alpha/global/standard"}
    window = index.ids_where("model.context_window", "between", (30000, 40000))
    assert _ids(index, window.passing) == {"lab/beta", "sambanova/lab/beta/global/standard"}
    eq = index.ids_where("model.weights_openness", "=", "open_weights")
    assert len(_ids(index, eq.passing)) == 4 and eq.failing == 0
    ne = index.ids_where("model.weights_openness", "in", ["closed_weights"])
    assert ne.passing == 0 and len(_ids(index, ne.failing)) == 4
    has_image = index.ids_where("model.input_modalities", "contains", "image")
    assert len(_ids(index, has_image.passing)) == 4
    known = index.ids_where("model.parameters_total", "known", None)
    assert known.passing == 0 and known.unknown == 0


def test_unbounded_and_not_offered_literals_compare_sensibly(tmp_path):
    index = load(build(tmp_path))
    cap = index.ids_where("licence.user_cap", ">=", 1_000_000)
    assert _ids(index, cap.passing) >= {"lab/alpha", "lab/beta"}
    batch = index.ids_where("offering.price.batch_input", "<", 1)
    assert _ids(index, batch.passing) == {"sambanova/lab/beta/global/standard"}
    assert _ids(index, batch.failing) == {"sambanova/lab/alpha/global/standard"}  # not offered


def test_not_disclosed_is_unknown_to_a_filter(tmp_path):
    facts = model("lab/alpha")["facts"]
    facts[0] = fact("model", "lab/alpha", "model.context_window", None, state="not_disclosed")
    index = load(build(tmp_path, models=[model("lab/alpha", facts=facts)], offerings=[],
                       evidence=[]))
    assert index.fact("lab/alpha", "model.context_window").state == "not_disclosed"
    r = index.ids_where("model.context_window", ">", 1)
    assert _ids(index, r.unknown) == {"lab/alpha"}


def test_evidence_with_qualifiers(tmp_path):
    index = load(build(tmp_path))
    rows = index.evidence("lab/alpha", "swe_bench_pro")
    assert [e.value for e in rows] == [55.0, 61.0]
    assert all(isinstance(e, EvidenceValue) and e.verified for e in rows)
    first = rows[0]
    assert (first.version, first.unit, first.measured_by, first.date, first.source_ids) == (
        "1.0", "percent", "independent_evaluator", date(2026, 8, 1), ("src-board",))
    assert [e.value for e in index.evidence("lab/alpha", "swe_bench_pro",
                                            measured_by={"independent_evaluator"})] == [55.0]
    assert [e.value for e in index.evidence("lab/alpha", "swe_bench_pro", effort="high")] == [61.0]
    assert [e.value for e in index.evidence("lab/alpha", "swe_bench_pro",
                                            after=date(2026, 9, 1))] == [61.0]
    assert index.evidence("lab/alpha", "swe_bench_pro", harness="claude-code@2.1") == ()
    assert index.evidence("lab/alpha", "nonexistent") == ()


def test_evidence_keeps_structured_uncertainty_and_quality_flags(tmp_path):
    row = evidence(
        "lab/alpha",
        "swe_bench_pro",
        55.0,
        interval=[51.2, 58.8],
        n=500,
        quality_flags=["contamination_warning"],
    )
    index = load(build(tmp_path, evidence=[row]))

    [stored] = index.evidence("lab/alpha", "swe_bench_pro")
    assert stored.interval == (51.2, 58.8)
    assert stored.n == 500
    assert stored.quality_flags == ("contamination_warning",)


def test_evidence_for_a_domain_carries_directness(tmp_path):
    index = load(build(tmp_path))
    reasoning = index.evidence_for_domain("lab/alpha", "reasoning")
    assert [(e.benchmark_id, e.directness) for e in reasoning] == [("gpqa_diamond", "proxy")]
    swe = index.evidence_for_domain("lab/alpha", "software_engineering")
    assert {e.directness for e in swe} == {"direct"} and len(swe) == 2
    assert index.evidence_for_domain("lab/beta", "reasoning") == ()


# ── scale ──────────────────────────────────────────────────────────────────


@pytest.mark.perf
def test_a_thirty_model_snapshot_is_small_and_loads_fast(tmp_path):
    built = build_snapshot(thirty_models(), registry=REGISTRY, as_of=AS_OF)
    path = tmp_path / "thirty.json.gz"
    built.write(path)
    assert path.stat().st_size < 3_000_000
    load(path)  # warm imports
    # Best of five with GC paused: one wall-clock sample on a shared CI runner
    # measured the runner (211 ms for a load that takes ~6 ms locally). The
    # 100 ms bound is MODEL-138's acceptance and stays.
    samples = []
    gc.disable()
    try:
        for _ in range(5):
            start = time.perf_counter()
            index = load(path)
            samples.append(time.perf_counter() - start)
    finally:
        gc.enable()
    elapsed = min(samples)
    assert len(index.candidates()) == 120
    assert elapsed < 0.1, f"loaded in {elapsed * 1000:.0f} ms (best of 5)"


# ── the CLI and the build step ─────────────────────────────────────────────


def _mini_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "models" / "lab").mkdir(parents=True)
    (root / "benchmarks").mkdir()
    card_facts = [
        {k: v for k, v in f.items() if k != "subject"} for f in model("lab/alpha")["facts"]]
    front = {
        "model_id": "lab/alpha",
        "status": "active",
        "facts": card_facts,
        "benchmarks": {
            "scores": {"legacy_only_bench": 99.0},
            "evidence": [{k: v for k, v in evidence("lab/alpha", "swe_bench_pro", 55.0).items()
                          if k != "subject"}],
        },
    }
    import yaml

    (root / "models" / "lab" / "alpha.md").write_text(
        "---\n" + yaml.safe_dump(front, sort_keys=True) + "---\n\nProse.\n")
    (root / "benchmarks" / "swe_bench_pro.md").write_text(
        "---\nid: swe_bench_pro\ndomains:\n  - {id: software_engineering, directness: direct}\n"
        "---\n\nProse.\n")
    (root / "registry").mkdir()
    (root / "registry" / "sources.yaml").write_text(yaml.safe_dump(
        {"schema_version": 1, "sources": [{"id": k, "url": v} for k, v in SOURCES.items()]}))
    offer_dir = root / "offerings" / "sambanova" / "lab"
    offer_dir.mkdir(parents=True)
    (offer_dir / "alpha.yaml").write_text(yaml.safe_dump([offering("lab/alpha")]))
    (root / "premier").mkdir()
    (root / "premier" / "slice-1.yaml").write_text("- lab/alpha\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_removed_sources.py").write_text(
        (REPO_ROOT / "tests" / "test_removed_sources.py").read_text())
    return root


def test_collect_repo_reads_cards_offerings_sources_and_domains(tmp_path):
    root = _mini_repo(tmp_path)
    collected = snap.collect_repo(root)
    assert collected.sources == SOURCES
    assert collected.benchmark_domains == {"swe_bench_pro": (("software_engineering", "direct"),)}
    assert [o["provider"] for o in collected.offerings] == ["sambanova"]
    index_path = tmp_path / "s"
    build_snapshot(
        collected,
        registry=COMPLETENESS_REGISTRY,
        premier=["lab/alpha"],
        as_of=AS_OF,
    ).write(index_path)
    index = load(index_path)
    assert index.fact("lab/alpha", "model.context_window").value == 128000
    assert [e.value for e in index.evidence("lab/alpha", "swe_bench_pro")] == [55.0]


@pytest.mark.parametrize(("provider", "primary_name"), [
    ("sambanova", "SambaNova Cloud"), ("typesafe", "TypeSafe AI"), ("zai", "Z.ai"),
])
def test_card_identifier_candidates_need_sourced_verification_before_admission(
    tmp_path, provider, primary_name,
):
    import yaml

    root = _mini_repo(tmp_path)
    path = root / "models" / "lab" / "alpha.md"
    front = yaml.safe_load(path.read_text().split("---")[1])
    front["availability"] = {
        "primary_provider": {"name": primary_name, "model_id_on_platform": "Alpha-20260901"},
        "aws_bedrock": {"available": True, "model_id": "us.lab.alpha-v2:0"},
        "openrouter": {"available": True, "model_id": "lab/alpha-router"},
    }
    path.write_text("---\n" + yaml.safe_dump(front) + "---\n")
    offering_path = root / "offerings" / provider / "lab" / "alpha.yaml"
    if provider != "sambanova":
        (root / "offerings" / "sambanova" / "lab" / "alpha.yaml").unlink()
        offering_path.parent.mkdir(parents=True)
        offering_path.write_text(yaml.safe_dump([offering("lab/alpha", provider)]))
    bedrock = root / "offerings" / "aws-bedrock" / "lab"
    bedrock.mkdir(parents=True)
    (bedrock / "alpha.yaml").write_text(yaml.safe_dump([offering("lab/alpha", "aws-bedrock")]))
    collected = snap.collect_repo(root)
    candidates = {row["provider"]: {f["facet"]: f for f in row["facts"]}
                  for row in collected.offerings}
    assert candidates[provider]["offering.api_model_id"]["value"] == "Alpha-20260901"
    assert candidates["aws-bedrock"]["offering.api_model_id"]["value"] == "us.lab.alpha-v2:0"
    assert candidates[provider]["offering.router_slug"]["value"] == "lab/alpha-router"
    candidate = candidates[provider]["offering.api_model_id"]
    assert candidate["sources"] == []
    assert candidate.get("verification") is None
    built = build_snapshot(collected, registry=REGISTRY, as_of=AS_OF)
    index = snap.load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
    oid = f"{provider}/lab/alpha/global/standard"
    assert index.fact(oid, "offering.api_model_id") == UNKNOWN
    assert index.fact(oid, "offering.router_slug") == UNKNOWN

    # A sourced offering fact takes precedence over the legacy card candidate.
    rows = yaml.safe_load(offering_path.read_text())
    rows[0]["facts"].append(fact("offering", oid, "offering.api_model_id", "Alpha-corrected"))
    offering_path.write_text(yaml.safe_dump(rows))
    collected = snap.collect_repo(root)
    built = build_snapshot(collected, registry=REGISTRY, as_of=AS_OF)
    index = snap.load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
    admitted = index.fact(oid, "offering.api_model_id")
    assert admitted.value == "Alpha-corrected"
    assert admitted.record_id == oid + "#offering.api_model_id"
    assert admitted.sources == ("src-lab-docs",)


@pytest.mark.parametrize("facet", ["offering.api_model_id", "offering.router_slug"])
@pytest.mark.parametrize("rejected", [
    "same_family", "stale_hash", "unsourced", "unresolved", "excluded",
])
def test_identifier_facts_use_existing_two_key_and_source_guards(tmp_path, facet, rejected):
    oid = "sambanova/lab/alpha/global/standard"
    record = fact("offering", oid, facet, "lab/exact-id:0")
    sources = dict(SOURCES)
    if rejected == "same_family":
        record["verification"]["verifier"]["model_family"] = "family-a"
    elif rejected == "stale_hash":
        record["verification"]["target"]["value_hash"] = value_hash("lab/old-id:0")
    elif rejected == "unsourced":
        record["sources"] = []
    elif rejected == "unresolved":
        sources.pop("src-lab-docs")
    else:
        sources["src-lab-docs"] = f"https://{REMOVED_HOSTS[0]}/models/example"
    index = load(build(tmp_path, models=[model("lab/alpha")],
                       offerings=[offering("lab/alpha", facts=[record])],
                       evidence=[], sources=sources, guard=_guard()))
    assert index.fact(oid, facet) == UNKNOWN


def test_repo_verification_log_quarantine_never_enters_the_snapshot(tmp_path):
    root = _mini_repo(tmp_path)
    log_dir = root / "verification"
    log_dir.mkdir()
    quarantined = verification(
        "fact",
        "lab/alpha#model.context_window",
        "mismatch",
        day="2026-09-24",
        value=128000,
    )
    (log_dir / "log.jsonl").write_text(json.dumps(quarantined) + "\n")

    collected = snap.collect_repo(root)
    assert collected.verifications == [quarantined]
    index_path = tmp_path / "quarantined.gz"
    build_snapshot(collected, registry=REGISTRY, as_of=AS_OF).write(index_path)
    index = load(index_path)
    assert index.fact("lab/alpha", "model.context_window") == UNKNOWN


def test_cli_snapshot_build(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from cli.modelspec import legacy as cli_mod

    root = _mini_repo(tmp_path)
    monkeypatch.setattr(snap, "default_registry", lambda: COMPLETENESS_REGISTRY)
    monkeypatch.delenv(snap.KEY_ENV, raising=False)
    out = tmp_path / "out.json.gz"
    runner = CliRunner()
    result = runner.invoke(cli_mod.app, ["snapshot", "build", "--root", str(root),
                                         "--out", str(out), "--as-of", "2026-09-24"])
    assert result.exit_code == 0, result.output
    assert "snap_" in result.output
    assert load(out).fact("lab/alpha", "model.context_window").value == 128000

    # The gate fails the command and names what is missing.
    (root / "premier" / "slice-1.yaml").write_text("- lab/alpha\n- lab/ghost\n")
    result = runner.invoke(cli_mod.app, ["snapshot", "build", "--root", str(root),
                                         "--out", str(out)])
    assert result.exit_code == 1
    assert "lab/ghost" in result.output


def test_the_site_build_step_is_off_by_default():
    from pipeline import build as site_build

    args = site_build.parse_args([])
    assert args.decision_snapshot is False


def test_optional_site_snapshot_skips_an_unsigned_build(tmp_path, monkeypatch, capsys):
    from pipeline import build as site_build

    monkeypatch.delenv(snap.KEY_ENV, raising=False)
    target = tmp_path / "api" / "decision" / "snapshot.json.gz"

    published = site_build.write_decision_snapshot_if_ready(
        tmp_path, target, premier=tmp_path / "premier.yaml", as_of=AS_OF
    )

    assert published is False
    assert not target.exists()
    assert capsys.readouterr().err.strip() == (
        "::warning::decision snapshot not published: "
        "MODELSPEC_SNAPSHOT_KEY is not configured"
    )


def test_optional_site_snapshot_reports_only_the_first_twenty_gaps(
    tmp_path, monkeypatch, capsys
):
    from pipeline import build as site_build

    root = _mini_repo(tmp_path)
    missing = [f"lab/ghost-{index:02d}" for index in range(21)]
    premier = root / "premier" / "slice-1.yaml"
    premier.write_text("".join(f"- {model_id}\n" for model_id in missing))
    monkeypatch.setattr(snap, "default_registry", lambda: COMPLETENESS_REGISTRY)
    monkeypatch.setenv(snap.KEY_ENV, KEY.decode())
    target = tmp_path / "site" / "api" / "decision" / "snapshot.json.gz"

    published = site_build.write_decision_snapshot_if_ready(
        root, target, premier=premier, as_of=AS_OF
    )

    warning = capsys.readouterr().err
    assert published is False
    assert not target.exists()
    assert "::warning::decision snapshot not published: completeness gate found 21 gaps" in warning
    for model_id in missing[:20]:
        assert model_id in warning
    assert missing[20] not in warning


def test_writer_stores_the_canonical_content_bytes(tmp_path):
    built = build_snapshot(inputs(), registry=REGISTRY, as_of=AS_OF)
    raw = gzip.decompress(built.to_bytes(key=KEY))
    assert raw.startswith(b'{"content":' + snap.canonical_json(built.content) + b',"content_hash":')


def test_retained_records_round_trip_all_provenance(tmp_path):
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["notes"] = 'Unicode café, braces },"content_hash": and \\"quotes'
    index = load(build(tmp_path, evidence=[row]))
    assert index.record(row["id"]) == row
    assert index.record(row["id"]) == row


@pytest.mark.parametrize("canonical", [False, True])
def test_source_tampering_is_rejected_before_access(tmp_path, canonical):
    path = build(tmp_path, key=KEY)
    env = json.loads(gzip.decompress(path.read_bytes()))
    env["content"]["sources"]["src-board"] += "/tampered"
    raw = snap.canonical_json(env) if canonical else json.dumps(env).encode()
    path.write_bytes(gzip.compress(raw))
    with pytest.raises(SnapshotIntegrityError, match="content hash"):
        load(path, key=KEY)


def test_compact_records_preserve_missing_null_and_nested_values(tmp_path):
    rows = [evidence("lab/alpha", "swe_bench_pro", 55.0),
            evidence("lab/alpha", "swe_bench_pro", 61.0)]
    rows[0]["extra"] = {"empty": {}, "null": None, "nested": {"value": [1, "é"]}}
    rows[1]["extra"] = None
    index = load(build(tmp_path, evidence=rows))
    for row in reversed(rows):
        assert index.record(row["id"]) == row


def test_legacy_retained_records_still_load(tmp_path):
    path = build(tmp_path)
    original = load(path)
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    env = json.loads(gzip.decompress(path.read_bytes()))
    table = env["content"].pop("record_table")
    env["content"]["records"] = {rid: original.record(rid) for rid in table["rows"]}
    env["content_hash"] = snap.content_hash(env["content"])
    env["snapshot_id"] = snap.snapshot_id_for(env["content_hash"])
    path.write_bytes(gzip.compress(json.dumps(env).encode()))
    assert load(path).record(row["id"]) == row


def test_pre_provenance_snapshot_plainly_requires_rebuilding_for_explanations(tmp_path):
    path = build(tmp_path)
    env = json.loads(gzip.decompress(path.read_bytes()))
    env["content"].pop("record_table")
    env["content"].pop("fact_records")
    env["content_hash"] = snap.content_hash(env["content"])
    env["snapshot_id"] = snap.snapshot_id_for(env["content_hash"])
    path.write_bytes(gzip.compress(json.dumps(env).encode()))

    index = load(path)
    assert "rebuild" in index.explanation_rebuild_required
    with pytest.raises(SnapshotError, match="rebuild it before explaining"):
        index.require_explanation_records()


def test_duplicate_content_cannot_bypass_integrity(tmp_path):
    path = build(tmp_path, key=KEY)
    raw = gzip.decompress(path.read_bytes())
    path.write_bytes(gzip.compress(raw[:-1] + b',"content":{}}'))
    with pytest.raises(SnapshotIntegrityError):
        load(path, key=KEY)


def test_compact_record_tampering_is_detected_without_reading_a_record(tmp_path):
    path = build(tmp_path, key=KEY)
    env = json.loads(gzip.decompress(path.read_bytes()))
    env["content"]["record_table"]["values"][0] = '"altered"'
    path.write_bytes(gzip.compress(snap.canonical_json(env)))
    with pytest.raises(SnapshotIntegrityError, match="content hash"):
        load(path, key=KEY)


@pytest.mark.parametrize("layout", ["pretty", "space_after_content", "leading_space"])
def test_signed_noncanonical_json_remains_loadable(tmp_path, layout):
    path = build(tmp_path, key=KEY)
    raw = gzip.decompress(path.read_bytes()).decode()
    if layout == "pretty":
        raw = json.dumps(json.loads(raw), indent=2)
    elif layout == "space_after_content":
        raw = raw.replace(',"content_hash":', ' , "content_hash":')
    else:
        raw = " " + raw
    path.write_bytes(gzip.compress(raw.encode()))
    assert load(path, key=KEY).signature_verified


@pytest.mark.parametrize('score,unit', [(101, 'percent'), (50, 'fraction'), (-1, 'percent')])
def test_verified_benchmark_with_invalid_board_scale_is_not_admitted(score, unit):
    row = evidence('lab/alpha', 'swe_bench_pro', score)
    row['unit'] = unit
    built = build_snapshot(inputs(evidence=[row], benchmark_metadata={
        'swe_bench_pro': {'unit': '%', 'min_score': 0, 'max_score': 100},
    }), registry=REGISTRY)
    assert built.content['lineup']['evidence'] == {}
    assert built.content['excluded']['invalid_benchmark_value'] == 1


def test_a_reading_derivation_never_enters_a_snapshot_or_its_record_table(tmp_path):
    row = evidence("lab/alpha", "swe_bench_pro", 55.0)
    row["derivation"] = {"cited_change": {"rule": "x", "readers": [{"reader_id": "SECRET-READER"}]}}
    path = build(tmp_path, evidence=[row])
    assert "SECRET-READER" not in gzip.decompress(path.read_bytes()).decode()
    assert "derivation" not in load(path).record(row["id"])


# ── not applicable, derived at build (MODEL-638) ───────────────────────────

NA_SENTENCE = "this kind of model returns vectors or scores, not generated text"
EMBED = "lab/embed"
EMBED_OFFERING = f"sambanova/{EMBED}/global/standard"
TOOLS = "feature.tool_calling"
NOT_APPLICABLE = FactValue("not_applicable")


@pytest.fixture(scope="module")
def na_registry(tmp_path_factory):
    """The shipped registry with one rule: tool calling does not apply to a vectoriser."""
    return registry_with_not_applicable(tmp_path_factory.mktemp("na"),
                                        {TOOLS: {"vectoriser": NA_SENTENCE}})


def _tools(state="not_disclosed", outcome="verified"):
    return fact("model", EMBED, TOOLS, True if state == "known" else None, state=state,
                outcome=outcome)


def _na_inputs(*rows, **card):
    return inputs(models=[model("lab/alpha", facts=[*model("lab/alpha")["facts"],
                                                   fact("model", "lab/alpha", TOOLS, True)]),
                          embedding_model(EMBED, *rows, **card)],
                  offerings=[offering("lab/alpha"), offering(EMBED)], evidence=[])


def _na_audit(registry, *rows, **card):
    return snap.audit_build(_na_inputs(*rows, **card), registry=registry,
                            premier=["lab/alpha", EMBED], as_of=AS_OF, guard=None)


def _index(built):
    return snap.load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})


def test_a_not_disclosed_row_on_a_rule_is_served_not_applicable_and_counted(na_registry, caplog):
    with caplog.at_level("INFO", logger="decision.snapshot"):
        audit = _na_audit(na_registry, _tools("not_disclosed"))
    served = _index(audit.snapshot).fact(EMBED, TOOLS)
    assert served == NOT_APPLICABLE
    assert served.value is None and served.sources == () and served.record_id is None
    assert audit.not_applicable_overrode == {TOOLS: 1}
    assert audit.class_signals_disagree == 0
    assert f"1 card rows replaced by not_applicable ({TOOLS} 1)" in caplog.text
    assert EMBED not in caplog.text
    # The counts never enter the hashed content.
    assert "not_applicable_overrode" not in snap.canonical_json(audit.snapshot.content).decode()


def test_a_rule_with_no_row_on_the_card_is_served_and_is_no_gap(na_registry):
    audit = _na_audit(na_registry)
    assert _index(audit.snapshot).fact(EMBED, TOOLS) == NOT_APPLICABLE
    assert audit.not_applicable_overrode == {}
    assert not [gap for gap in audit.gaps if gap.subject == EMBED and gap.facet == TOOLS]
    # The other model, which the rule does not name, keeps its own fact.
    assert _index(audit.snapshot).fact("lab/alpha", TOOLS).value is True


@pytest.mark.parametrize(("row", "reason"), [
    (_tools("known", outcome="mismatch"), "quarantined (mismatch)"),
    (_tools("unknown"), "unknown"),
])
def test_a_rejected_row_is_served_not_applicable_and_its_rejection_kept(na_registry, row, reason):
    audit = _na_audit(na_registry, row)
    assert _index(audit.snapshot).fact(EMBED, TOOLS) == NOT_APPLICABLE
    assert audit.rejected[(EMBED, TOOLS)] == reason
    assert audit.not_applicable_overrode == {TOOLS: 1}
    assert not [gap for gap in audit.gaps if gap.subject == EMBED and gap.facet == TOOLS]


def test_a_held_listed_row_on_a_pair_is_served_not_applicable_and_counted(na_registry):
    row = _tools("not_disclosed")
    listing, refusal = _refused_listing(row, "2026-09-20T09:00:00")
    listed = dataclasses.replace(_na_inputs(row), held=[listing], cited_refusal_lines=[refusal])
    audit = snap.audit_build(listed, registry=na_registry, premier=["lab/alpha", EMBED],
                             as_of=AS_OF, guard=None)
    assert _index(audit.snapshot).fact(EMBED, TOOLS) == NOT_APPLICABLE
    assert audit.rejected[(EMBED, TOOLS)] == snap.HELD_LISTED
    assert audit.not_applicable_overrode == {TOOLS: 1}


@pytest.mark.parametrize("class_state", ["known", None])
def test_a_replaced_row_leaves_no_measurement_for_its_fact(na_registry, class_state):
    row = _tools("not_disclosed")
    row["measurement"] = {
        "measured_by": "ModelSpec", "method": "m", "method_url": "https://lab.example.com/m",
        "workload": "w", "effort": "high", "reasoning_tokens": 0, "provenance": "live",
        "run_id": "r", "vantage": "v", "n": 1, "time_slots": 1, "days": 1, "failure_rate": 0,
        "median": 1.0, "iqr": [1.0, 1.0], "interval": [1.0, 1.0],
        "window": {"start": "2026-09-20T00:00:00+00:00", "end": "2026-09-21T00:00:00+00:00"}}
    audit = _na_audit(na_registry, row, class_state=class_state)
    column = audit.snapshot.content["lineup"]["facets"][TOOLS]
    measured = dict(zip(column["row"], column.get("measurement") or [None] * len(column["row"])))
    at = [c["id"] for c in audit.snapshot.content["lineup"]["candidates"]].index(EMBED)
    # Without a class the row is served as authored, measurement and all.
    assert (measured[at] is None) is (class_state == "known")


def test_a_verified_value_on_a_rule_fails_the_build(na_registry):
    with pytest.raises(SnapshotBuildError, match="holds a verified value"):
        build_snapshot(_na_inputs(_tools("known")), registry=na_registry, as_of=AS_OF)


@pytest.mark.parametrize("class_state", ["not_disclosed", None])
def test_a_class_fact_that_is_not_known_leaves_the_row_as_authored(na_registry, class_state):
    audit = _na_audit(na_registry, _tools("not_disclosed"), class_state=class_state)
    served = _index(audit.snapshot).fact(EMBED, TOOLS)
    assert served.state == "not_disclosed" and served.sources == ("src-lab-docs",)
    assert audit.not_applicable_overrode == {}
    assert audit.class_signals_disagree == 0


@pytest.mark.parametrize(("model_type", "disagree"), [("llm-chat", 1), (None, 0)])
def test_a_model_type_of_another_class_leaves_the_row_and_is_counted(
        na_registry, model_type, disagree, caplog):
    with caplog.at_level("INFO", logger="decision.snapshot"):
        audit = _na_audit(na_registry, _tools("not_disclosed"), model_type=model_type)
    assert ("1 models whose model.class fact and model_type name different classes"
            in caplog.text) == bool(disagree)
    assert _index(audit.snapshot).fact(EMBED, TOOLS).state == "not_disclosed"
    assert audit.not_applicable_overrode == {}
    assert audit.class_signals_disagree == disagree


def test_a_registry_that_names_no_pair_counts_and_logs_nothing(caplog, tmp_path):
    empty = registry_with_not_applicable(tmp_path, {})
    with caplog.at_level("INFO", logger="decision.snapshot"):
        audit = _na_audit(empty, _tools("not_disclosed"), model_type="llm-chat")
    assert audit.class_signals_disagree == 0
    assert audit.not_applicable_overrode == {}
    assert not [r for r in caplog.records if "model_type" in r.getMessage()
                or "not_applicable" in r.getMessage()]


def test_the_models_offering_answers_not_applicable(na_registry):
    index = _index(build_snapshot(_na_inputs(), registry=na_registry, as_of=AS_OF))
    assert index.fact(EMBED_OFFERING, TOOLS) == NOT_APPLICABLE
    assert index.fact("sambanova/lab/alpha/global/standard", TOOLS).value is True


@pytest.mark.parametrize(("op", "arg"), [
    ("=", True), ("==", True), ("!=", True), ("<", True), ("<=", True), (">", False),
    (">=", True), ("between", (False, True)), ("in", [True]), ("not_in", [True]),
    ("contains", True), ("contains_all", [True]), ("contains_any", [True]), ("known", None),
])
def test_ids_where_puts_a_not_applicable_row_in_its_own_set_for_every_operator(
        na_registry, op, arg):
    index = _index(build_snapshot(_na_inputs(_tools("not_disclosed")), registry=na_registry,
                                  as_of=AS_OF))
    ids = index.candidates()
    bits = index.ids_where(TOOLS, op, arg)

    def named(mask):
        return {cid for i, cid in enumerate(ids) if mask >> i & 1}

    assert named(bits.not_applicable) == {EMBED, EMBED_OFFERING}
    assert not named(bits.passing | bits.failing | bits.unknown) & {EMBED, EMBED_OFFERING}
    assert bits.passing | bits.failing | bits.unknown | bits.not_applicable == (1 << len(ids)) - 1


def test_a_not_applicable_row_is_its_own_set_on_a_residency_test(tmp_path):
    """The region membership path reads the stored state too. No rule names an offering
    fact today, so the row is written into the content by hand."""
    oid = "sambanova/lab/beta/global/standard"
    env = json.loads(gzip.decompress(build(tmp_path).read_bytes()))
    section = env["content"]["lineup"]
    row = [c["id"] for c in section["candidates"]].index(oid)
    col = section["facets"]["offering.region"]
    at = col["row"].index(row)
    col["state"][at], col["value"][at], col["sources"][at] = "not_applicable", None, []
    env["content"]["fact_records"][oid].pop("offering.region", None)
    env["content_hash"] = snap.content_hash(env["content"])
    env["snapshot_id"] = snap.snapshot_id_for(env["content_hash"])
    path = tmp_path / "edited.json.gz"
    path.write_bytes(gzip.compress(json.dumps(env).encode()))
    index = load(path)
    bit = 1 << index.candidates().index(oid)
    for op, arg in (("in", ["US"]), ("not_in", ["US"]), ("=", "global"), ("known", None)):
        bits = index.ids_where("offering.region", op, arg)
        assert bits.not_applicable == bit
        assert not (bits.passing | bits.failing | bits.unknown) & bit


def test_bitset3_keeps_its_four_sets_disjoint():
    assert Bitset3(1, 2, 4).not_applicable == 0
    assert Bitset3(1, 2, 4, 8).not_applicable == 8
    for clash in ((1, 0, 0, 1), (0, 1, 0, 1), (0, 0, 1, 1)):
        with pytest.raises(ValueError, match="disjoint"):
            Bitset3(*clash)


def test_a_snapshot_written_before_the_state_loads_and_answers_as_before():
    """A retained snapshot file main wrote before MODEL-638 (the blog fixture's)."""
    path = REPO_ROOT / "tests" / "fixtures" / "blog" / "snapshots" / "snap_29e3163e10b30cc6.json.gz"
    content = json.loads(gzip.decompress(path.read_bytes()))["content"]
    index = load(path)
    section = content["lineup"]
    ids = [c["id"] for c in section["candidates"]]
    answered = 0
    for facet_id, col in section["facets"].items():
        for r, state, value, sources in zip(col["row"], col["state"], col["value"],
                                            col["sources"]):
            assert index.fact(ids[r], facet_id) == FactValue(state, value, tuple(sources))
            answered += 1
        assert index.ids_where(facet_id, "known", None).not_applicable == 0
    assert answered > 0
    assert index.fact(ids[0], TOOLS) == UNKNOWN


def test_with_a_table_that_names_no_pair_nothing_is_derived_and_ids_hold(tmp_path):
    empty = registry_with_not_applicable(tmp_path, {})
    # Pinned before MODEL-638 taught the build the state.
    assert build_snapshot(inputs(), registry=empty, as_of=AS_OF).snapshot_id == (
        "snap_65bf2ff05b4278a6")
    typed = _na_inputs(_tools("not_disclosed"))
    untyped = snap.SnapshotInputs(**{
        **{f: getattr(typed, f) for f in typed.__dataclass_fields__},
        "models": [{k: v for k, v in m.items() if k != "model_type"} for m in typed.models],
    })
    built = build_snapshot(typed, registry=empty, as_of=AS_OF)
    assert built.snapshot_id == build_snapshot(untyped, registry=empty, as_of=AS_OF).snapshot_id
    assert _index(built).fact(EMBED, TOOLS).state == "not_disclosed"


def test_collect_repo_carries_the_cards_model_type(tmp_path):
    import yaml

    root = _mini_repo(tmp_path)
    path = root / "models" / "lab" / "alpha.md"
    front = yaml.safe_load(path.read_text().split("---")[1])
    front["model_type"] = "embedding-text"
    path.write_text("---\n" + yaml.safe_dump(front) + "---\n")
    assert [m.get("model_type") for m in snap.collect_repo(root).models] == ["embedding-text"]
