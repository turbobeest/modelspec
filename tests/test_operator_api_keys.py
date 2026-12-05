"""Operator-issued API keys use the Worker's storage contract (MODEL-166).

Since MODEL-627 the scripts write through the Worker's operator route, which
writes the authoritative key state and the KV cache. `post_key_state` is
stubbed here; `tests/test_operator_key_state.py` runs the route itself.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
for path in (str(REPO_ROOT), str(WORKER_SRC)):
    if path not in sys.path:
        sys.path.insert(0, path)

import access_config  # noqa: E402
import access_keys  # noqa: E402
from access_kv import MemoryKV  # noqa: E402

from scripts import api_key_operator, issue_api_key, revoke_api_key  # noqa: E402

OPERATOR_SECRET = "operator-fixture-not-a-real-secret"


def test_an_operator_key_round_trips_through_the_worker_lookup() -> None:
    issued = issue_api_key.build_key(
        owner="x402-smoke", label="Base Sepolia smoke test", tier="free"
    )
    kv = MemoryKV()
    asyncio.run(kv.put(issued.name, issued.value))

    record = asyncio.run(access_keys.lookup(kv, issued.secret))

    assert issued.secret.startswith("live_")
    assert len(issued.secret.removeprefix("live_")) == 32
    assert issued.name == access_keys.storage_name(issued.secret)
    assert record is not None
    assert record.to_json() == {
        "key_id": access_keys.fingerprint(issued.secret)[:12],
        "tier": "free",
        "owner": "x402-smoke",
        "created_at": issued.created_at,
        "active": True,
        "label": "Base Sepolia smoke test",
    }


def _stub_post(monkeypatch: pytest.MonkeyPatch, module: object, answer: object = None):
    calls: list[dict[str, object]] = []

    def post(payload, *, api_base, secret, **kwargs):
        calls.append({"payload": payload, "api_base": api_base, "secret": secret})
        if isinstance(answer, Exception):
            raise answer
        return answer or {}

    monkeypatch.setattr(module, "post_key_state", post)
    return calls


def test_issue_prints_the_secret_once_and_nowhere_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "live_OPERATOR_TEST_SECRET"
    monkeypatch.setattr(access_keys, "mint", lambda policy: secret)
    monkeypatch.delenv(api_key_operator.OPERATOR_SECRET_ENV, raising=False)
    calls = _stub_post(monkeypatch, issue_api_key)

    result = issue_api_key.main(["--owner", "x402-smoke"])

    output = capsys.readouterr()
    assert result == 0
    assert output.err == ""
    assert output.out.count(secret) == 1
    assert f"API key: {secret}" in output.out
    assert "Store it in 1Password now." in output.out
    assert "POST https://api.modelspec.dev/internal/keys/state" in output.out
    assert "Not stored." in output.out
    assert calls == []


def test_issue_put_sends_the_record_without_the_secret(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "live_OPERATOR_PUT_TEST_SECRET"
    monkeypatch.setattr(access_keys, "mint", lambda policy: secret)
    monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, OPERATOR_SECRET)
    calls = _stub_post(monkeypatch, issue_api_key, {"issued": True})

    result = issue_api_key.main(["--owner", "x402-smoke", "--label", "smoke", "--put"])

    output = capsys.readouterr()
    assert result == 0
    assert len(calls) == 1
    payload = calls[0]["payload"]
    assert payload["action"] == "issue"
    assert payload["fingerprint"] == access_keys.fingerprint(secret)
    assert payload["record"]["key_id"] == access_keys.key_id(secret)
    assert payload["record"]["active"] is True
    assert payload["record"]["owner"] == "x402-smoke"
    assert calls[0]["secret"] == OPERATOR_SECRET
    assert calls[0]["api_base"] == "https://api.modelspec.dev"
    assert secret not in json.dumps(payload)
    assert output.out.count(secret) == 1
    assert OPERATOR_SECRET not in output.out + output.err
    assert "ledger key state and ACCESS" in output.out


def test_issue_put_without_the_operator_secret_prints_no_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(api_key_operator.OPERATOR_SECRET_ENV, raising=False)
    calls = _stub_post(monkeypatch, issue_api_key)

    result = issue_api_key.main(["--owner", "x402-smoke", "--put"])

    output = capsys.readouterr()
    assert result == 2
    assert "OPERATOR_KEY_SECRET is not set" in output.err
    assert "live_" not in output.out
    assert calls == []


def test_issue_put_reports_a_refused_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, OPERATOR_SECRET)
    _stub_post(monkeypatch, issue_api_key,
               issue_api_key.OperatorKeyError("key-state route answered 401 unauthorised"))

    result = issue_api_key.main(["--owner", "x402-smoke", "--put"])

    output = capsys.readouterr()
    assert result == 1
    assert "the key may not be stored" in output.err
    assert OPERATOR_SECRET not in output.out + output.err


@pytest.mark.parametrize("base", ["http://api.modelspec.dev", "ftp://x", "not a url"])
def test_scripts_refuse_a_cleartext_api_base(
    base: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, OPERATOR_SECRET)
    calls = _stub_post(monkeypatch, issue_api_key)

    result = issue_api_key.main(["--owner", "x402-smoke", "--api-base", base, "--put"])

    output = capsys.readouterr()
    assert result == 2
    assert "https://" in output.err
    assert "live_" not in output.out
    assert calls == []


def test_issue_refuses_a_tier_that_the_worker_does_not_know(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = issue_api_key.main(["--owner", "x402-smoke", "--tier", "unknown"])

    output = capsys.readouterr()
    assert result == 2
    assert "no tier named 'unknown'" in output.err
    assert "live_" not in output.out


def test_revoke_put_sends_only_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fingerprint = access_keys.fingerprint("live_OPERATOR_REVOKE_TEST_SECRET")
    monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, OPERATOR_SECRET)
    calls = _stub_post(monkeypatch, revoke_api_key, {"revoked": True})

    result = revoke_api_key.main([fingerprint, "--put"])

    output = capsys.readouterr()
    assert result == 0
    assert output.err == ""
    assert [call["payload"] for call in calls] == [
        {"action": "revoke", "fingerprint": fingerprint}]
    assert OPERATOR_SECRET not in output.out


def test_revoke_without_put_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_post(monkeypatch, revoke_api_key)

    result = revoke_api_key.main(["a" * 64])

    assert result == 0
    assert "--put" in capsys.readouterr().out
    assert calls == []


def test_revoke_put_without_the_operator_secret_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, "  ")
    calls = _stub_post(monkeypatch, revoke_api_key)

    result = revoke_api_key.main(["a" * 64, "--put"])

    assert result == 2
    assert "OPERATOR_KEY_SECRET is not set" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("fingerprint", ["short", "g" * 64, "A" * 64])
def test_revoke_refuses_anything_but_a_sha256_fingerprint(
    fingerprint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    result = revoke_api_key.main([fingerprint])

    output = capsys.readouterr()
    assert result == 2
    assert "64 lowercase hexadecimal characters" in output.err


class _Answer(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_post_key_state_sends_the_secret_only_as_a_bearer_header() -> None:
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return _Answer(b'{"revoked": true, "key_id": "aaaaaaaaaaaa"}')

    body = api_key_operator.post_key_state(
        {"action": "revoke", "fingerprint": "a" * 64},
        api_base="https://api.modelspec.test/", secret=OPERATOR_SECRET, opener=opener)

    assert body == {"revoked": True, "key_id": "aaaaaaaaaaaa"}
    request = seen[0]
    assert request.full_url == "https://api.modelspec.test/internal/keys/state"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == f"Bearer {OPERATOR_SECRET}"
    assert OPERATOR_SECRET not in request.data.decode()


def test_post_key_state_names_the_refusal_without_the_secret() -> None:
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 409, "Conflict", {},
            io.BytesIO(b'{"error": {"code": "key_exists", "message": "exists"}}'))

    with pytest.raises(api_key_operator.OperatorKeyError) as caught:
        api_key_operator.post_key_state(
            {"action": "issue"}, api_base="https://api.modelspec.test",
            secret=OPERATOR_SECRET, opener=opener)

    assert "409 key_exists" in str(caught.value)
    assert OPERATOR_SECRET not in str(caught.value)


def test_scripts_target_the_operator_route_and_keep_the_access_binding() -> None:
    assert api_key_operator.access_binding() == "ACCESS"
    assert api_key_operator.OPERATOR_SECRET_ENV == "OPERATOR_KEY_SECRET"
    assert api_key_operator.key_state_url("http://127.0.0.1:8787") == (
        "http://127.0.0.1:8787/internal/keys/state")
    assert access_config.load_policy().live_prefix == "live_"
