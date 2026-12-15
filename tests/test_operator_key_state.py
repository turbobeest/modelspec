"""MODEL-627: operator scripts write the authoritative key state.

The route `POST /internal/keys/state` writes the ledger key state first and the
ACCESS KV cache second. It is a plain 404 while the operator secret is unset,
refuses any other bearer token, and writes nothing without a ledger. The
scripts are run end to end against the Worker through a stub opener.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

WORKER_SRC = Path(__file__).resolve().parents[1] / "api" / "worker" / "src"
sys.path.insert(0, str(WORKER_SRC))

import access_config  # noqa: E402
import access_keys  # noqa: E402
import credits  # noqa: E402
from access_kv import CloudflareKV  # noqa: E402

from scripts import api_key_operator, issue_api_key, revoke_api_key  # noqa: E402
from tests.test_access_wiring import TIERS, WorkersKV, _env  # noqa: E402
from tests.test_access_wiring import entry as entry  # noqa: E402

OPERATOR_SECRET = "operator-fixture-not-a-real-secret"
PATH = "/internal/keys/state"
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


class RawRequest:
    def __init__(self, path: str, text: str, *, method: str = "POST",
                 headers: dict[str, str] | None = None) -> None:
        self.url = f"https://api.modelspec.test{path}"
        self.method = method
        self._text = text
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.headers = SimpleNamespace(get=lambda name: self._headers.get(name.lower()))

    async def text(self):
        return self._text


def _record(secret: str, *, tier: str = "free", active: bool = True) -> dict:
    return access_keys.KeyRecord(
        key_id=access_keys.key_id(secret), tier=tier, owner="ops-fixture",
        created_at="2026-12-05T12:00:00Z", active=active, label="fixture",
    ).to_json()


@pytest.fixture
def worker(entry):
    def build(*, secret: str | None = OPERATOR_SECRET, ledger: bool = True):
        binding = WorkersKV()
        env = _env(enforced="true", access=binding)
        if secret is not None:
            env.OPERATOR_KEY_SECRET = secret
        store = credits.MemoryLedger()
        if ledger:
            env.CREDITS = store
        app = entry.Default()
        app.env = env

        def call(body=None, *, token=OPERATOR_SECRET, method="POST", text=None, path=PATH):
            headers = {"authorization": f"Bearer {token}"} if token is not None else {}
            raw = text if text is not None else json.dumps(body or {})
            response = asyncio.run(app.fetch(RawRequest(path, raw, method=method,
                                                        headers=headers)))
            return response

        return SimpleNamespace(call=call, binding=binding, kv=CloudflareKV(binding),
                               ledger=store, env=env, app=app)

    return build


def _issue_body(secret: str, **record) -> dict:
    return {"action": "issue", "fingerprint": access_keys.fingerprint(secret),
            "record": {**_record(secret), **record}}


@pytest.mark.parametrize("secret", [None, "", "   "])
def test_route_is_a_plain_404_while_the_operator_secret_is_unset(worker, secret):
    w = worker(secret=secret)
    unknown = w.call(path="/internal/nothing-here")
    response = w.call(_issue_body("live_UNSET_SECRET_FIXTURE"))

    assert response.status == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body.keys() == unknown.json().keys()
    assert w.ledger.key_states == {}
    assert w.binding.values == {}


@pytest.mark.parametrize("token", [None, "wrong", OPERATOR_SECRET + "x", ""])
def test_route_refuses_any_other_bearer_token(worker, token):
    w = worker()
    response = w.call(_issue_body("live_BAD_TOKEN_FIXTURE"), token=token)

    assert response.status == 401
    assert response.json()["error"]["code"] == "unauthorised"
    assert OPERATOR_SECRET not in response.body
    assert w.ledger.key_states == {}
    assert w.binding.values == {}


def test_route_refuses_a_non_bearer_scheme(worker):
    w = worker()
    app_response = asyncio.run(w.app.fetch(RawRequest(
        PATH, json.dumps(_issue_body("live_SCHEME_FIXTURE")),
        headers={"authorization": f"Basic {OPERATOR_SECRET}"})))
    assert app_response.status == 401


def test_route_without_a_ledger_writes_nothing(worker):
    w = worker(ledger=False)
    response = w.call(_issue_body("live_NO_LEDGER_FIXTURE"))

    assert response.status == 503
    assert response.json()["error"]["code"] == "key_state_unavailable"
    assert w.binding.values == {}


def test_issue_writes_the_ledger_row_and_the_cache(worker):
    w = worker()
    secret = "live_ISSUE_ROUTE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)

    response = w.call(_issue_body(secret))

    assert response.status == 200
    assert response.json()["issued"] is True
    assert w.ledger.key_states[fingerprint] == {
        "key_id": access_keys.key_id(secret), "tier": "free",
        "created_at": "2026-12-05T12:00:00Z", "active": True}
    cached = asyncio.run(access_keys.lookup(w.kv, secret))
    assert cached is not None and cached.active and cached.owner == "ops-fixture"
    resolved = asyncio.run(access_keys.resolve(w.kv, secret, authority=w.ledger))
    assert resolved is not None and resolved.active


def test_issue_never_rewrites_a_revoked_key(worker):
    w = worker()
    secret = "live_REVIVE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200
    assert w.call({"action": "revoke", "fingerprint": fingerprint}).status == 200

    again = w.call(_issue_body(secret))

    assert again.status == 409
    assert again.json()["error"]["code"] == "key_exists"
    assert w.ledger.key_states[fingerprint]["active"] is False
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is False


def test_issue_refuses_a_key_only_the_ledger_holds(worker):
    w = worker()
    secret = "live_LEDGER_ONLY_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    asyncio.run(w.ledger.retire_key_state(fingerprint, "rotation"))

    response = w.call(_issue_body(secret))

    assert response.status == 409
    assert w.ledger.key_states[fingerprint]["active"] is False
    assert w.binding.values == {}


@pytest.mark.parametrize("change, reason", [
    ({"active": False}, "must be active"),
    ({"active": "yes"}, "must be active"),
    ({"tier": "no-such-tier"}, "tier"),
    ({"key_id": "000000000000"}, "key_id"),
])
def test_issue_refuses_a_bad_record(worker, change, reason):
    w = worker()
    response = w.call(_issue_body("live_BAD_RECORD_FIXTURE", **change))

    assert response.status == 400
    assert reason in response.json()["error"]["message"]
    assert w.ledger.key_states == {}


@pytest.mark.parametrize("body, text", [
    (None, "{"),
    (None, "[]"),
    ({"action": "issue", "fingerprint": "A" * 64}, None),
    ({"action": "delete", "fingerprint": "a" * 64}, None),
])
def test_route_refuses_a_malformed_body(worker, body, text):
    w = worker()
    response = w.call(body, text=text)
    assert response.status == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_route_refuses_an_oversized_body(worker):
    w = worker()
    response = w.call(text=json.dumps({"pad": "x" * 5000}))
    assert response.status == 413


def test_route_refuses_another_verb_only_after_the_secret(worker):
    w = worker()
    assert w.call(method="GET", token="wrong").status == 401
    assert w.call(method="GET").status == 405


def test_revoke_marks_both_stores_revoked(worker):
    w = worker()
    secret = "live_REVOKE_ROUTE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200

    response = w.call({"action": "revoke", "fingerprint": fingerprint})
    repeat = w.call({"action": "revoke", "fingerprint": fingerprint})

    assert response.status == 200 and repeat.status == 200
    row = w.ledger.key_states[fingerprint]
    assert row["active"] is False and row["retired_by"] == "operator"
    assert row["tier"] == "free"
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is False


def test_revoke_of_a_key_from_before_the_ledger_writes_a_tombstone(worker):
    w = worker()
    secret = "live_PRE_LEDGER_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    policy = access_config.policy_from_mapping(json.loads(TIERS))
    asyncio.run(access_keys.issue(w.kv, tier="free", owner="old", now=NOW,
                                  policy=policy, secret=secret))
    assert fingerprint not in w.ledger.key_states

    response = w.call({"action": "revoke", "fingerprint": fingerprint})

    assert response.status == 200
    assert w.ledger.key_states[fingerprint]["active"] is False
    resolved = asyncio.run(access_keys.resolve(w.kv, secret, authority=w.ledger))
    assert resolved is not None and resolved.active is False


def test_revoke_finishes_a_cache_left_active(worker):
    w = worker()
    secret = "live_CACHE_BEHIND_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200
    asyncio.run(w.ledger.retire_key_state(fingerprint, "operator"))

    assert w.call({"action": "revoke", "fingerprint": fingerprint}).status == 200
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is False


def test_revoke_of_an_unknown_key_is_404(worker):
    w = worker()
    response = w.call({"action": "revoke", "fingerprint": "b" * 64})
    assert response.status == 404
    assert response.json()["error"]["code"] == "key_not_found"
    assert w.ledger.key_states == {}


def test_revoke_wins_over_a_later_tier_change(worker):
    w = worker()
    secret = "live_TIER_AFTER_REVOKE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200
    assert w.call({"action": "revoke", "fingerprint": fingerprint}).status == 200
    policy = access_config.policy_from_mapping(json.loads(TIERS))

    asyncio.run(access_keys.set_tier(w.kv, fingerprint, "free", policy=policy,
                                     authority=w.ledger))

    resolved = asyncio.run(access_keys.resolve(w.kv, secret, authority=w.ledger))
    assert resolved is not None and resolved.active is False


class _Answer(io.BytesIO):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(body.encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _opener_for(w):
    """Send each urllib request to the Worker in this process."""
    def opener(request, timeout):
        headers = {k.lower(): v for k, v in request.header_items()}
        path = request.full_url.removeprefix("https://api.modelspec.dev")
        response = asyncio.run(w.app.fetch(RawRequest(
            path, request.data.decode(), method=request.get_method(), headers=headers)))
        if response.status != 200:
            raise urllib.error.HTTPError(request.full_url, response.status, "refused",
                                         {}, io.BytesIO(response.body.encode()))
        return _Answer(response.status, response.body)
    return opener


@pytest.fixture
def through_worker(worker, monkeypatch):
    def build(**kwargs):
        w = worker(**kwargs)
        monkeypatch.setenv(api_key_operator.OPERATOR_SECRET_ENV, OPERATOR_SECRET)
        def build_opener(*handlers):
            # The scripts must refuse redirects, which would carry the secret.
            assert [h.__name__ for h in handlers] == ["_NoRedirect"]
            return SimpleNamespace(open=_opener_for(w))

        monkeypatch.setattr(api_key_operator.urllib.request, "build_opener", build_opener)
        return w
    return build


def test_scripts_issue_and_revoke_through_the_worker(through_worker, monkeypatch, capsys):
    w = through_worker()
    secret = "live_SCRIPT_END_TO_END_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    monkeypatch.setattr(access_keys, "mint", lambda policy: secret)

    assert issue_api_key.main(["--owner", "ops-fixture", "--put"]) == 0
    assert w.ledger.key_states[fingerprint]["active"] is True
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is True

    assert revoke_api_key.main([fingerprint, "--put"]) == 0
    assert w.ledger.key_states[fingerprint]["active"] is False
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is False

    output = capsys.readouterr()
    assert output.out.count(secret) == 1
    assert OPERATOR_SECRET not in output.out + output.err


def test_scripts_fail_when_the_worker_has_no_operator_secret(
        through_worker, monkeypatch, capsys):
    w = through_worker(secret=None)
    monkeypatch.setattr(access_keys, "mint", lambda policy: "live_NO_WORKER_SECRET_FIXTURE")

    assert issue_api_key.main(["--owner", "ops-fixture", "--put"]) == 1
    assert revoke_api_key.main(["c" * 64, "--put"]) == 1
    output = capsys.readouterr()
    assert "404 not_found" in output.err
    assert w.ledger.key_states == {}
    assert w.binding.values == {}


def test_the_durable_object_creates_a_key_row_only_once():
    from credits_do import CreditsObject

    class Sql:
        def __init__(self):
            self.rows = {}

        def exec(self, query, *args):
            if query.startswith("SELECT"):
                value = self.rows.get(args[0])
                return iter([{"v": value}] if value is not None else [])
            if query.startswith("INSERT"):
                self.rows[args[0]] = args[1]
            return iter([])

    obj = CreditsObject.__new__(CreditsObject)
    obj.ctx = SimpleNamespace(storage=SimpleNamespace(sql=Sql()))
    fingerprint = "d" * 64

    first = asyncio.run(obj.create_key_state(fingerprint, json.dumps({"active": True})))
    asyncio.run(obj.retire_key_state(fingerprint, "operator"))
    second = asyncio.run(obj.create_key_state(fingerprint, json.dumps({"active": True})))

    assert first is True and second is False
    assert asyncio.run(obj.key_state(fingerprint))["active"] is False


class _BrokenKV:
    """A cache that reads `value` (or fails) and refuses every write."""

    def __init__(self, inner, *, read_fails=False, value=None):
        self.inner, self.read_fails, self.value = inner, read_fails, value

    async def get(self, name):
        if self.read_fails:
            raise RuntimeError("kv down")
        return self.value if self.value is not None else await self.inner.get(name)

    async def put(self, name, value, **kwargs):
        raise RuntimeError("kv down")


def _handle(w, body, kv):
    import access_operator

    class Body:
        async def text(self):
            return json.dumps(body)

    return asyncio.run(access_operator.handle(
        method="POST", authorization=f"Bearer {OPERATOR_SECRET}", request=Body(),
        secret=OPERATOR_SECRET, kv=kv, authority=w.ledger,
        load_policy=lambda: access_config.policy_from_mapping(json.loads(TIERS))))


@pytest.mark.parametrize("value, read_fails", [(None, True), ("{not json", False)])
def test_revoke_writes_the_ledger_when_the_cache_cannot_be_read(worker, value, read_fails):
    w = worker()
    secret = "live_KV_DOWN_REVOKE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200

    outcome = _handle(w, {"action": "revoke", "fingerprint": fingerprint},
                      _BrokenKV(w.kv, read_fails=read_fails, value=value))

    assert outcome.status == 200
    assert w.ledger.key_states[fingerprint]["active"] is False


def test_revoke_reports_a_cache_left_behind_and_a_retry_finishes_it(worker):
    w = worker()
    secret = "live_KV_WRITE_FAILS_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)
    assert w.call(_issue_body(secret)).status == 200

    outcome = _handle(w, {"action": "revoke", "fingerprint": fingerprint}, _BrokenKV(w.kv))

    assert outcome.status == 503
    assert outcome.body["error"]["code"] == "cache_not_written"
    assert w.ledger.key_states[fingerprint]["active"] is False
    assert w.call({"action": "revoke", "fingerprint": fingerprint}).status == 200
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is False


def test_issue_with_the_cache_down_is_stored_in_the_ledger_and_served(worker):
    w = worker()
    secret = "live_KV_DOWN_ISSUE_FIXTURE"
    fingerprint = access_keys.fingerprint(secret)

    outcome = _handle(w, _issue_body(secret), _BrokenKV(w.kv))

    assert outcome.status == 200
    assert outcome.body["cache_written"] is False
    assert w.ledger.key_states[fingerprint]["active"] is True
    resolved = asyncio.run(access_keys.resolve(w.kv, secret, authority=w.ledger))
    assert resolved is not None and resolved.active

    again = w.call(_issue_body(secret))
    assert again.status == 200 and again.json()["cache_written"] is True
    assert asyncio.run(access_keys.lookup(w.kv, secret)).active is True
    assert w.call(_issue_body(secret)).status == 200
    assert w.call(_issue_body(secret, label="other")).status == 409


def test_post_key_state_never_prints_the_answers_free_text():
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 400, "Bad", {}, io.BytesIO(json.dumps({"error": {
                "code": f"echo {OPERATOR_SECRET}", "message": OPERATOR_SECRET}}).encode()))

    with pytest.raises(api_key_operator.OperatorKeyError) as caught:
        api_key_operator.post_key_state(
            {"action": "revoke"}, api_base="https://api.modelspec.test",
            secret=OPERATOR_SECRET, opener=opener)

    assert str(caught.value) == "key-state route answered 400 unknown"


def test_post_key_state_refuses_to_follow_a_redirect():
    handler = api_key_operator._NoRedirect()
    request = urllib.request.Request("https://api.modelspec.test/internal/keys/state",
                                     headers={"authorization": "Bearer x"})
    assert handler.redirect_request(request, None, 302, "Found", {},
                                    "https://elsewhere.test/") is None


@pytest.mark.parametrize("answer", [b"", b"not json", b"{}",
                                    b'{"revoked": false, "key_id": "aaaaaaaaaaaa"}',
                                    b'{"revoked": true, "key_id": "bbbbbbbbbbbb"}',
                                    b'{"issued": true, "key_id": "aaaaaaaaaaaa"}'])
def test_post_key_state_needs_a_200_that_confirms_the_action(answer):
    class Ok(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with pytest.raises(api_key_operator.OperatorKeyError):
        api_key_operator.post_key_state(
            {"action": "revoke", "fingerprint": "a" * 64},
            api_base="https://api.modelspec.test", secret=OPERATOR_SECRET,
            opener=lambda request, timeout: Ok(answer))


@pytest.mark.parametrize("value, read_fails, status", [
    ("{not json", False, 409), (None, True, 503)])
def test_issue_never_overwrites_a_cache_it_cannot_read(worker, value, read_fails, status):
    w = worker()
    secret = "live_ISSUE_BAD_CACHE_FIXTURE"

    outcome = _handle(w, _issue_body(secret),
                      _BrokenKV(w.kv, read_fails=read_fails, value=value))

    assert outcome.status == status
    assert w.ledger.key_states == {}


def test_the_operator_route_is_an_access_module():
    """test_legal exempts only access* modules from the no-KV-write rule and
    checks every write there names a key record. The route writes ACCESS."""
    import access_operator

    assert Path(access_operator.__file__).name.startswith("access")
