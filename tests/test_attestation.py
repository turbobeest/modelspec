"""REV-8 Decision Attestation Envelope & Offline Verifier tests (MODEL-695, Part A).

Covers:
- Pure-Python RFC 8032 Ed25519 interoperability with `cryptography` (both directions,
  RFC 8032 test vectors, malleable S >= L rejection)
- Exact domain separation (`b"modelspec.decision-attestation@1\\x00"`) and
  `decision_digest` exclusion boundary (top-level `attestation` & `savings_receipt`)
- Worker `attestation_signer.sign_envelope` (injected async WebCrypto mock, CPython
  fallback, and hard sandbox/unsigned snapshot refusal)
- Full offline verification via both `decision.attestation.verify_attestation` and
  `modelspec verify` CLI (zero network, zero API key, tamper rejection for all 4 checks)
- `modelspec decide --savings-*` / `--savings-file` / `--attest-out` CLI flags
- Public key registry hygiene (`decision/attestation_keys.json` == `cli/modelspec/attestation_keys.json`).
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from typer.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(WORKER_SRC) not in sys.path:
    sys.path.insert(0, str(WORKER_SRC))

from cli.modelspec import cli as modelspec_cli  # noqa: E402
from cli.modelspec import verify as cli_verify  # noqa: E402
from decision.attestation import (  # noqa: E402
    ATTESTATION_DOMAIN,
    ATTESTATION_DOMAIN_PREFIX,
    ATTESTATION_KEYS_PATH,
    AttestationError,
    build_attestation_payload,
    decision_digest,
    ed25519_pkcs8,
    ed25519_public_key_from_seed,
    ed25519_sign,
    ed25519_verify,
    sign_attestation_payload,
    signing_message,
    verify_attestation,
)
from decision.contract import Spec  # noqa: E402
from decision.engine import decide as engine_decide  # noqa: E402
from decision.savings_receipt import compute_savings_receipt  # noqa: E402
from tests.test_savings_receipts import (  # noqa: E402
    TEST_PUB_B64,
    TEST_PUB_BYTES,
    TEST_SEED,
    TEST_SEED_B64,
    _base_spec_payload,
    _build_receipt_snapshot,
    _receipt_request,
)


def _load_attestation_signer():
    spec = importlib.util.spec_from_file_location(
        "modelspec_attestation_signer_test", WORKER_SRC / "attestation_signer.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_map(report: Any) -> dict[str, bool]:
    if isinstance(report, dict):
        return {c["name"]: bool(c["passed"]) for c in report["checks"]}
    return {c.name: c.passed for c in report.checks}


def _make_signed_response(
    *,
    decision_day: date = date(2026, 10, 15),
    issued_at: str = "2026-10-15T12:00:00Z",
    key_id: str = "att-test-1",
    signed_snapshot: bool = True,
) -> tuple[dict[str, Any], Any]:
    snap, _ = _build_receipt_snapshot(signed=signed_snapshot)
    decision = engine_decide(Spec.model_validate(_base_spec_payload()), snap)
    base_body = decision.model_dump(mode="json", exclude_none=True)
    receipt = compute_savings_receipt(
        decision, snap, _receipt_request(), decision_date=decision_day
    )
    unsigned = build_attestation_payload(
        decision,
        base_body,
        snap,
        savings_receipt=receipt,
        issued_at=datetime.fromisoformat(issued_at.replace("Z", "+00:00")),
        service_commit="deadbeef",
    )
    if signed_snapshot:
        envelope = sign_attestation_payload(unsigned, seed=TEST_SEED, key_id=key_id)
    else:
        envelope = unsigned
    full_response = {
        **base_body,
        "attestation": envelope,
        "savings_receipt": copy.deepcopy(receipt),
    }
    return full_response, snap


# ── Pure-Python RFC 8032 Ed25519 crypto & interoperability ──────────────────


def test_rfc8032_vector_1_and_cryptography_interoperability() -> None:
    seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    )
    expected_pub = bytes.fromhex(
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    )
    expected_sig = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    pub = ed25519_public_key_from_seed(seed)
    assert pub == expected_pub
    sig = ed25519_sign(seed, b"")
    assert sig == expected_sig
    assert ed25519_verify(pub, b"", sig) is True
    assert cli_verify.ed25519_verify(pub, b"", sig) is True

    # Interop with `cryptography` in both directions
    priv = Ed25519PrivateKey.from_private_bytes(TEST_SEED)
    assert priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) == TEST_PUB_BYTES
    assert ed25519_pkcs8(TEST_SEED) == priv.private_bytes(
        Encoding.DER, PrivateFormat.PKCS8, NoEncryption()
    )
    msg = ATTESTATION_DOMAIN_PREFIX + b'{"test":1}'
    crypto_sig = priv.sign(msg)
    pure_sig = ed25519_sign(TEST_SEED, msg)
    assert crypto_sig == pure_sig
    priv.public_key().verify(pure_sig, msg)
    assert ed25519_verify(TEST_PUB_BYTES, msg, crypto_sig) is True
    assert cli_verify.ed25519_verify(TEST_PUB_BYTES, msg, crypto_sig) is True

    # Reject mutated message and malleable S >= L
    assert ed25519_verify(pub, b"x", sig) is False
    l_order = (1 << 252) + 27742317777372353535851937790883648493
    r_part = sig[:32]
    s_int = int.from_bytes(sig[32:], "little")
    malleable_sig = r_part + (s_int + l_order).to_bytes(32, "little")
    assert ed25519_verify(pub, b"", malleable_sig) is False
    assert cli_verify.ed25519_verify(pub, b"", malleable_sig) is False

    # Reject small-order Ed25519 public keys (identity, order-2, order-4) even with forged R=O, S=0
    identity_pt = b"\x01" + b"\x00" * 31
    order2_pt = ((1 << 255) - 20).to_bytes(32, "little")
    all_zero_pt = b"\x00" * 32
    forged_sig = identity_pt + b"\x00" * 32
    for bad_pub in (identity_pt, order2_pt, all_zero_pt):
        assert ed25519_verify(bad_pub, b"anything", forged_sig) is False
        assert cli_verify.ed25519_verify(bad_pub, b"anything", forged_sig) is False


def test_domain_separation_and_decision_digest_exclusion() -> None:
    response, _ = _make_signed_response()
    base = {k: v for k, v in response.items() if k not in ("attestation", "savings_receipt")}
    assert decision_digest(response) == decision_digest(base)
    assert response["attestation"]["signature"]["domain"] == ATTESTATION_DOMAIN
    assert response["attestation"]["decision_digest"] == decision_digest(base)

    msg = signing_message(response["attestation"])
    assert msg.startswith(ATTESTATION_DOMAIN_PREFIX)
    assert b'"signature"' not in msg


# ── Worker signer & hard sandbox/unsigned guard ─────────────────────────────


def test_worker_attestation_signer_webcrypto_hook_and_sandbox_guard() -> None:
    signer_mod = _load_attestation_signer()
    response, _ = _make_signed_response()
    unsigned = {k: v for k, v in response["attestation"].items() if k != "signature"}
    env = SimpleNamespace(
        MODELSPEC_ATTESTATION_ED25519_KEY=TEST_SEED_B64,
        MODELSPEC_ATTESTATION_KEY_ID="worker-key-1",
    )

    called: list[tuple[bytes, bytes]] = []

    async def fake_webcrypto(pkcs8: bytes, msg: bytes) -> bytes:
        called.append((pkcs8, msg))
        return Ed25519PrivateKey.from_private_bytes(TEST_SEED).sign(msg)

    signed = asyncio.run(signer_mod.sign_envelope(unsigned, env, sign=fake_webcrypto))
    assert len(called) == 1
    assert called[0][0] == ed25519_pkcs8(TEST_SEED)
    assert signed["signature"]["key_id"] == "worker-key-1"
    res = verify_attestation(
        signed, decision=response, public_keys={"worker-key-1": TEST_PUB_BYTES}
    )
    assert res.ok, res.errors

    # CPython fallback produces identical valid signature
    signed_fallback = asyncio.run(signer_mod.sign_envelope(unsigned, env))
    assert signed_fallback["signature"] == signed["signature"]

    # Hard sandbox / unsigned snapshot guard (§7.8): NEVER signs when snapshot_signature_verified is False
    sandbox_unsigned = {**unsigned, "snapshot_signature_verified": False}
    out_sandbox = asyncio.run(signer_mod.sign_envelope(sandbox_unsigned, env, sign=fake_webcrypto))
    assert "signature" not in out_sandbox
    assert len(called) == 1

    # Fail-closed live signing guard (§7.1(a)): missing key, malformed key, or WebCrypto error raises AttestationError
    with pytest.raises(AttestationError):
        asyncio.run(signer_mod.sign_envelope(unsigned, SimpleNamespace()))
    with pytest.raises(AttestationError):
        asyncio.run(
            signer_mod.sign_envelope(
                unsigned, SimpleNamespace(MODELSPEC_ATTESTATION_ED25519_KEY="bad-key!!!")
            )
        )

    async def failing_webcrypto(_pkcs8: bytes, _msg: bytes) -> bytes:
        raise RuntimeError("SubtleCrypto failure")

    with pytest.raises(AttestationError):
        asyncio.run(signer_mod.sign_envelope(unsigned, env, sign=failing_webcrypto))

    # Per-isolate key cache avoids recomputing Ed25519 public key on repeat calls
    m1 = signer_mod._cached_key_material(TEST_SEED_B64)
    m2 = signer_mod._cached_key_material(TEST_SEED_B64)
    assert m1 is m2

    # routes_post.reseal_post_outcome fails closed with HTTP 503 attestation_unavailable and logs via telemetry
    import access
    import decide_service
    import routes_post

    outcome = access.Outcome(
        status=200,
        body={**response, "credits": {"exhausted": True}},
    )
    orig_reseal = routes_post.attestation_signer.reseal_if_mutated

    async def _boom(_body, _env, **_kwargs):
        raise AttestationError("simulated reseal failure")

    routes_post.attestation_signer.reseal_if_mutated = _boom
    try:
        failed = asyncio.run(
            routes_post.reseal_post_outcome(outcome, SimpleNamespace(), decide_service)
        )
    finally:
        routes_post.attestation_signer.reseal_if_mutated = orig_reseal
    assert failed.status == 503
    assert failed.body["error"]["code"] == "attestation_unavailable"

    with pytest.raises(AttestationError):
        sign_attestation_payload(sandbox_unsigned, seed=TEST_SEED, key_id="worker-key-1")


# ── Offline verification & tamper rejection (all 4 checks) ──────────────────


def test_offline_verify_passes_and_rejects_every_tamper_class() -> None:
    response, snap = _make_signed_response(key_id="att-test-1")
    keys = {"att-test-1": TEST_PUB_BYTES}

    # Happy path — both decision.attestation and standalone cli.modelspec.verify
    r_engine = verify_attestation(response, public_keys=keys, snapshot=snap)
    assert r_engine.ok, r_engine.errors
    assert all(_check_map(r_engine).values())

    r_cli = cli_verify.verify_document(response, public_keys=keys)
    assert r_cli["ok"] is True, r_cli["errors"]
    assert all(_check_map(r_cli).values())

    # Tamper 1: mutated decision field -> decision_binding fails
    mut_dec = copy.deepcopy(response)
    mut_dec["decision_id"] = "dec_tampered"
    r_t1 = verify_attestation(mut_dec, public_keys=keys)
    assert not r_t1.ok and _check_map(r_t1)["decision_binding"] is False
    assert cli_verify.verify_document(mut_dec, public_keys=keys)["ok"] is False

    # Tamper 2: mutated embedded savings_receipt cost -> signature AND receipt_math fail
    mut_cost = copy.deepcopy(response)
    mut_cost["attestation"]["savings_receipt"]["savings_usd"] = "999999.000000"
    r_mut_cost = verify_attestation(mut_cost, public_keys=keys)
    assert not r_mut_cost.ok
    assert _check_map(r_mut_cost)["signature"] is False
    assert _check_map(r_mut_cost)["receipt_math"] is False
    assert cli_verify.verify_document(mut_cost, public_keys=keys)["ok"] is False

    # Tamper 2b: re-signed with wrong math -> signature passes, receipt_math still fails!
    bad_math_env = copy.deepcopy(response["attestation"])
    bad_math_env["savings_receipt"]["savings_usd"] = "999.000000"
    bad_math_env = sign_attestation_payload(bad_math_env, seed=TEST_SEED, key_id="att-test-1")
    r_bad_math = verify_attestation(bad_math_env, decision=response, public_keys=keys)
    assert not r_bad_math.ok
    assert _check_map(r_bad_math)["signature"] is True
    assert _check_map(r_bad_math)["receipt_math"] is False
    r_cli_bad_math = cli_verify.verify_document(bad_math_env, decision=response, public_keys=keys)
    assert r_cli_bad_math["ok"] is False
    assert _check_map(r_cli_bad_math)["receipt_math"] is False

    # Tamper 3: mutated top-level savings_receipt mirror vs attestation.savings_receipt
    mut_mirror = copy.deepcopy(response)
    mut_mirror["savings_receipt"]["savings_usd"] = "1.000000"
    r_mirror = verify_attestation(mut_mirror, public_keys=keys)
    assert not r_mirror.ok
    assert _check_map(r_mirror)["decision_binding"] is False
    assert cli_verify.verify_document(mut_mirror, public_keys=keys)["ok"] is False

    # Tamper 4: wrong public key / unknown key_id
    other_pub = ed25519_public_key_from_seed(bytes(range(33, 65)))
    assert not verify_attestation(response, public_keys={"att-test-1": other_pub}).ok
    assert not verify_attestation(response, public_keys={}).ok

    # Tamper 5: unsigned sandbox attestation is rejected by offline verifier
    sandbox_resp, _ = _make_signed_response(signed_snapshot=False)
    assert "signature" not in sandbox_resp["attestation"]
    r_sandbox = verify_attestation(sandbox_resp, public_keys=keys)
    assert not r_sandbox.ok
    assert _check_map(r_sandbox)["signature"] is False

    # Tamper 6: stale verified_at (> 45d) inside a re-signed receipt is rejected
    stale_env = copy.deepcopy(response["attestation"])
    stale_env["savings_receipt"]["rates"]["recommended"][0]["verified_at"] = "2026-08-01"
    stale_env["savings_receipt"]["price_as_of"] = "2026-08-01"
    stale_env = sign_attestation_payload(stale_env, seed=TEST_SEED, key_id="att-test-1")
    r_stale = verify_attestation(stale_env, public_keys=keys)
    assert not r_stale.ok
    assert _check_map(r_stale)["provenance_freshness"] is False

    # Tamper 7: future verified_at (negative age) inside a re-signed receipt is rejected
    future_env = copy.deepcopy(response["attestation"])
    future_env["savings_receipt"]["rates"]["recommended"][0]["verified_at"] = "2026-10-20"
    future_env = sign_attestation_payload(future_env, seed=TEST_SEED, key_id="att-test-1")
    r_future = verify_attestation(future_env, public_keys=keys)
    assert not r_future.ok
    assert _check_map(r_future)["provenance_freshness"] is False
    r_cli_future = cli_verify.verify_document(future_env, public_keys=keys)
    assert r_cli_future["ok"] is False
    assert _check_map(r_cli_future)["provenance_freshness"] is False


# ── CLI `modelspec verify` & `modelspec decide --savings-*` ─────────────────


def test_cli_modelspec_verify_offline_zero_key_and_json_output(tmp_path: Path) -> None:
    response, _ = _make_signed_response(key_id="att-cli-1")
    bundle_path = tmp_path / "decision-bundle.json"
    bundle_path.write_text(json.dumps(response), encoding="utf-8")

    att_path = tmp_path / "attestation.json"
    att_path.write_text(json.dumps(response["attestation"]), encoding="utf-8")

    keys_path = tmp_path / "keys.json"
    keys_path.write_text(
        json.dumps(
            {
                "format": "modelspec.attestation-keys",
                "version": 1,
                "keys": [
                    {"key_id": "att-cli-1", "alg": "ed25519", "public_key": TEST_PUB_B64}
                ],
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    clean_env = {"MODELSPEC_API_KEY": ""}

    # 1. Combined response file with --public-key -> reports key_source="supplied"
    r1 = runner.invoke(
        modelspec_cli.app,
        ["verify", str(bundle_path), "--public-key", f"att-cli-1={TEST_PUB_B64}", "--json"],
        env=clean_env,
    )
    assert r1.exit_code == 0, r1.output
    data1 = json.loads(r1.stdout)
    assert data1["ok"] is True
    assert data1["key_source"] == "supplied"
    assert _check_map(data1) == {
        "signature": True,
        "decision_binding": True,
        "receipt_math": True,
        "provenance_freshness": True,
    }

    # 2. Separate attestation + --decision + --keys-file (human text output names supplied key source)
    r2 = runner.invoke(
        modelspec_cli.app,
        ["verify", str(att_path), "--decision", str(bundle_path), "--keys-file", str(keys_path)],
        env=clean_env,
    )
    assert r2.exit_code == 0, r2.output
    assert "VERIFIED" in r2.output
    assert "Key source: supplied" in r2.output

    # 2b. --public-key AND --keys-file both refuse to override an already-pinned key_id
    other_pub_b64 = cli_verify.base64.b64encode(
        ed25519_public_key_from_seed(bytes(range(33, 65)))
    ).decode("ascii")
    override_keys_path = tmp_path / "override-keys.json"
    override_keys_path.write_text(
        json.dumps(
            {
                "format": "modelspec.attestation-keys",
                "version": 1,
                "keys": [
                    {"key_id": "att-cli-1", "alg": "ed25519", "public_key": other_pub_b64}
                ],
            }
        ),
        encoding="utf-8",
    )
    orig_loader = modelspec_cli.verify_mod.load_pinned_keys

    def _pinned_with_att(path=None):
        if path is None:
            return {"att-cli-1": TEST_PUB_BYTES}
        return orig_loader(path)

    modelspec_cli.verify_mod.load_pinned_keys = _pinned_with_att
    try:
        r_override = runner.invoke(
            modelspec_cli.app,
            ["verify", str(bundle_path), "--public-key", f"att-cli-1={other_pub_b64}", "--json"],
            env=clean_env,
        )
        assert r_override.exit_code != 0
        assert "pinned_key_override_refused" in r_override.output

        r_keys_override = runner.invoke(
            modelspec_cli.app,
            ["verify", str(bundle_path), "--keys-file", str(override_keys_path), "--json"],
            env=clean_env,
        )
        assert r_keys_override.exit_code != 0
        assert "pinned_key_override_refused" in r_keys_override.output

        r_pinned = runner.invoke(
            modelspec_cli.app,
            ["verify", str(bundle_path), "--json"],
            env=clean_env,
        )
        assert r_pinned.exit_code == 0, r_pinned.output
        assert json.loads(r_pinned.stdout)["key_source"] == "pinned"
    finally:
        modelspec_cli.verify_mod.load_pinned_keys = orig_loader

    # 3. Tampered file exits non-zero
    tampered = copy.deepcopy(response)
    tampered["savings_receipt"]["savings_usd"] = "0.000000"
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    r3 = runner.invoke(
        modelspec_cli.app,
        ["verify", str(tampered_path), "--keys-file", str(keys_path), "--json"],
        env=clean_env,
    )
    assert r3.exit_code == 1
    assert json.loads(r3.stdout)["ok"] is False


def test_cli_decide_savings_flags_payload_and_attest_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    response, _ = _make_signed_response(key_id="att-cli-2")
    captured: list[dict[str, Any]] = []

    class _FakeResponse:
        status = 200
        headers: dict[str, str] = {}

        def json(self) -> dict[str, Any]:
            return response

    class _FakeClient:
        guide_changed = False

        def __init__(self, key: str):
            self.key = key

        def request(self, method: str, path: str, body: dict[str, Any] | None = None):
            captured.append({"method": method, "path": path, "body": body})
            return _FakeResponse()

    monkeypatch.setattr(modelspec_cli.auth, "require_key", lambda: "live_test_key")
    monkeypatch.setattr(modelspec_cli, "Client", _FakeClient)

    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(_base_spec_payload()), encoding="utf-8")
    attest_out = tmp_path / "out.attestation.json"

    runner = CliRunner()
    res = runner.invoke(
        modelspec_cli.app,
        [
            "decide",
            "--spec",
            str(spec_path),
            "--savings-baseline",
            "prov-b/lab/base/global/standard",
            "--savings-input-tokens",
            "100000000",
            "--savings-output-tokens",
            "20000000",
            "--savings-period",
            "monthly",
            "--attest-out",
            str(attest_out),
        ],
    )
    assert res.exit_code == 0, res.output
    assert len(captured) == 1
    sr = captured[0]["body"]["savings_receipt"]
    assert sr == {
        "baseline_offering_id": "prov-b/lab/base/global/standard",
        "volume": {
            "input_tokens": 100_000_000,
            "output_tokens": 20_000_000,
            "cached_input_tokens": 0,
            "period": "monthly",
        },
        "batch": False,
    }
    assert attest_out.exists()
    assert json.loads(attest_out.read_text(encoding="utf-8")) == response["attestation"]
    assert "$520.00" in res.output

    # Mutual exclusion: --savings-file + --savings-baseline exits non-zero
    sr_file = tmp_path / "sr.json"
    sr_file.write_text(json.dumps(sr), encoding="utf-8")
    bad = runner.invoke(
        modelspec_cli.app,
        [
            "decide",
            "--spec",
            str(spec_path),
            "--savings-file",
            str(sr_file),
            "--savings-baseline",
            "prov-b/lab/base/global/standard",
        ],
    )
    assert bad.exit_code != 0


def test_public_key_registries_match_and_contain_no_private_keys() -> None:
    dec_keys = json.loads(ATTESTATION_KEYS_PATH.read_text(encoding="utf-8"))
    cli_keys_path = REPO_ROOT / "cli" / "modelspec" / "attestation_keys.json"
    cli_keys = json.loads(cli_keys_path.read_text(encoding="utf-8"))
    assert dec_keys == cli_keys
    assert dec_keys["format"] == "modelspec.attestation-keys"
    assert dec_keys["version"] == 1
    assert isinstance(dec_keys["keys"], list)
    for entry in dec_keys["keys"]:
        assert "private_key" not in entry and "seed" not in entry


def test_attestation_ranking_floors_match_engine_without_import_cycle() -> None:
    """Keep decision/attestation.py free of api imports while pinning parity with engine floors."""
    from api.ranking.engine import MIN_BENCHMARK_COUNT, MIN_BENCHMARK_COVERAGE
    from decision import attestation as att

    assert att._MIN_BENCHMARK_COUNT == MIN_BENCHMARK_COUNT
    assert att._MIN_BENCHMARK_COVERAGE == MIN_BENCHMARK_COVERAGE
