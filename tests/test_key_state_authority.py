"""Authoritative key state (MODEL-619).

The ledger Durable Object holds each key's record; KV is a cache of it. A key
revoked in the ledger is refused even where the cache still holds it as active,
and a key the cache has not seen yet is served from the ledger. When the ledger
cannot be read, a presented live key is refused, never served.

"Another location" is a second `MemoryKV` holding an older copy of the cache.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"
for path in (str(REPO_ROOT), str(WORKER_SRC)):
    if path not in sys.path:
        sys.path.insert(0, path)

import access  # noqa: E402
import access_config  # noqa: E402
import access_keys as keys  # noqa: E402
import billing  # noqa: E402
import billing_stripe  # noqa: E402
import credits  # noqa: E402
import credits_do  # noqa: E402
from access_kv import MemoryKV  # noqa: E402

T0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
WEBHOOK_SECRET = "whsec_test_fixture_not_a_real_secret"
COMMIT = "testsha"
PRICE = "price_1UHRwmBPydVRHUBjqhKcx8xV"
SESSION = "cs_test_keystate_session"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def policy() -> access_config.AccessPolicy:
    return access_config.load_policy()


async def _live(record: Any) -> tuple[int, dict[str, Any]]:
    return 200, {"tier_served": record.tier, "result": [{"ok": True}]}


def _sandbox() -> tuple[int, dict[str, Any]]:
    raise AssertionError("sandbox reached")


def serve(key: str, kv: Any, policy: access_config.AccessPolicy, *,
          authority: Any = None, now: datetime = T0) -> access.Outcome:
    return run(access.serve(api_key=key, kv=kv, policy=policy, live=_live,
                            sandbox=_sandbox, now=now, envelope={},
                            authority=authority))


def gate(key: str, kv: Any, policy: access_config.AccessPolicy, *,
         authority: Any = None) -> access.Outcome:
    async def anonymous():
        raise AssertionError("a presented key was served as anonymous")

    async def live(record, tier):
        return await _live(record)

    return run(access.gate(api_key=key, enforced=True, kv=kv,
                           load_policy=lambda: policy, anonymous=anonymous,
                           live=live, sandbox=_sandbox, envelope={}, now=T0,
                           authority=authority))


def _claimed_key(kv: MemoryKV, policy: access_config.AccessPolicy) -> str:
    """A real anonymous Checkout, then claim: the path a paying customer takes."""
    obj = {"id": SESSION, "object": "checkout.session", "mode": "subscription",
           "payment_status": "paid", "customer": "cus_keystate",
           "subscription": "sub_keystate", "metadata": {"modelspec_price_id": PRICE}}
    body = json.dumps({"id": "evt_keystate", "object": "event",
                       "type": "checkout.session.completed", "data": {"object": obj}},
                      separators=(",", ":"))
    header = billing_stripe.sign_header(body, WEBHOOK_SECRET, int(T0.timestamp()))
    hook = run(billing.webhook(payload=body, signature=header, secret=WEBHOOK_SECRET,
                               kv=kv, policy=policy, now=T0, service_commit=COMMIT))
    assert hook.status == 200
    claimed = run(billing.claim(session_id=SESSION, kv=kv, policy=policy, now=T0,
                                service_commit=COMMIT))
    assert claimed.status == 200, claimed.body
    return claimed.body["key"]


def _copy(kv: MemoryKV) -> MemoryKV:
    return MemoryKV(dict(kv.data))


class _Down:
    """The ledger object unreachable: every read fails."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc or TimeoutError("ledger object did not answer")

    async def key_state(self, fingerprint: str):
        raise self.exc

    async def save_key_state(self, fingerprint: str, record: dict[str, Any]) -> None:
        raise self.exc


# ── claim: a fresh key works at once ─────────────────────────────────────────

def test_a_claimed_key_works_at_once_where_the_cache_has_not_seen_it(policy):
    home = MemoryKV()
    elsewhere = _copy(home)  # this location's cache predates the claim
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    assert keys.storage_name(key) not in elsewhere.data

    without = serve(key, elsewhere, policy)
    assert without.status == 401  # what the cache alone would say

    served = serve(key, elsewhere, policy, authority=ledger)
    assert served.status == 200, served.body
    assert served.tier == "paid"


def test_claim_writes_the_ledger_before_the_cache(policy):
    order: list[str] = []

    class Recording(credits.MemoryLedger):
        async def save_key_state(self, fingerprint, record):
            order.append("ledger")
            await super().save_key_state(fingerprint, record)

    class RecordingKV(MemoryKV):
        async def put(self, name, value, **kwargs):
            if name.startswith("key:"):
                order.append("cache")
            await super().put(name, value, **kwargs)

    kv = RecordingKV()
    kv.billing_ledger = Recording()
    key = _claimed_key(kv, policy)
    assert order[:2] == ["ledger", "cache"]
    row = run(kv.billing_ledger.key_state(keys.fingerprint(key)))
    assert row["active"] is True
    assert key not in json.dumps(row)
    assert set(row) == set(keys.AUTHORITATIVE_FIELDS)  # no owner, no label


# ── revocation: refused at once everywhere ───────────────────────────────────

def test_a_rotated_away_key_is_refused_where_the_cache_still_holds_it(policy):
    home = MemoryKV()
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    elsewhere = _copy(home)  # holds the old key as active
    rotated = run(billing.rotate(api_key=key, kv=home, policy=policy, now=T0,
                                 service_commit=COMMIT))
    assert rotated.status == 200
    new_key = rotated.body["key"]

    assert serve(key, elsewhere, policy).status == 200  # the gap, cache only
    refused = serve(key, elsewhere, policy, authority=ledger)
    assert refused.status == 403
    assert refused.body["error"]["code"] == "key_revoked"
    assert gate(key, elsewhere, policy, authority=ledger).status == 403

    fresh = serve(new_key, elsewhere, policy, authority=ledger)
    assert fresh.status == 200


def test_revoke_with_an_authority_refuses_everywhere(policy):
    home = MemoryKV()
    ledger = credits.MemoryLedger()
    key, _ = run(keys.issue(home, tier="free", owner="t", now=T0, policy=policy,
                            authority=ledger))
    elsewhere = _copy(home)
    assert run(keys.revoke(home, key, authority=ledger))
    assert serve(key, elsewhere, policy, authority=ledger).status == 403


def test_a_revoked_cache_record_stays_revoked_whatever_the_ledger_says(policy):
    """Operator revocation writes KV only. It is never undone by the ledger row."""
    kv = MemoryKV()
    ledger = credits.MemoryLedger()
    key, _ = run(keys.issue(kv, tier="free", owner="t", now=T0, policy=policy,
                            authority=ledger))
    assert run(keys.revoke(kv, key))  # cache only
    assert serve(key, kv, policy, authority=ledger).status == 403


def test_a_stale_cache_cannot_rotate_a_revoked_key(policy):
    home = MemoryKV()
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    stale = _copy(home)
    stale.billing_ledger = ledger
    first = run(billing.rotate(api_key=key, kv=home, policy=policy, now=T0,
                               service_commit=COMMIT))
    assert first.status == 200
    again = run(billing.rotate(api_key=key, kv=stale, policy=policy,
                               now=T0 + timedelta(seconds=1), service_commit=COMMIT))
    assert again.status == 403
    assert again.body["error"]["code"] == "key_revoked"


# ── keys from before this change, unknown keys ───────────────────────────────

def test_a_key_with_no_ledger_row_is_decided_by_the_cache(policy):
    kv = MemoryKV()
    ledger = credits.MemoryLedger()
    key, _ = run(keys.issue(kv, tier="free", owner="t", now=T0, policy=policy))
    assert serve(key, kv, policy, authority=ledger).status == 200
    unknown = serve(policy.live_prefix + "x" * 32, kv, policy, authority=ledger)
    assert unknown.status == 401


# ── the ledger object down or slow ───────────────────────────────────────────

@pytest.mark.parametrize("state", ["active", "revoked", "unknown"])
def test_ledger_down_refuses_every_presented_live_key(policy, state):
    kv = MemoryKV()
    key = policy.live_prefix + "y" * 32
    if state != "unknown":
        run(keys.issue(kv, tier="free", owner="t", now=T0, policy=policy, secret=key))
    if state == "revoked":
        run(keys.revoke(kv, key))
    outcome = gate(key, kv, policy, authority=_Down())
    assert outcome.status == 503
    assert outcome.body["error"]["code"] == "access_store_not_configured"
    assert outcome.meter is None


def test_ledger_down_leaves_the_sandbox_alone(policy):
    called = []

    def sandbox():
        called.append(True)
        return 200, {"result": []}

    async def anonymous():
        raise AssertionError("anonymous")

    async def live(record, tier):
        raise AssertionError("live")

    outcome = run(access.gate(api_key=policy.sandbox_prefix + "abc", enforced=True,
                              kv=MemoryKV(), load_policy=lambda: policy,
                              anonymous=anonymous, live=live, sandbox=sandbox,
                              authority=_Down()))
    assert outcome.status == 200 and called


def test_ledger_down_refuses_rotation_and_checkout_binding(policy):
    kv = MemoryKV()
    key, _ = run(keys.issue(kv, tier="free", owner="t", now=T0, policy=policy))
    rotated = run(billing.rotate(api_key=key, kv=kv, policy=policy, now=T0,
                                 service_commit=COMMIT, ledger=_Down()))
    assert rotated.status == 503
    _, refused = run(billing._bound_checkout_fingerprint(
        key, kv=kv, policy=policy, service_commit=COMMIT, endpoint="billing.checkout",
        authority=_Down()))
    assert refused is not None and refused.status == 503


def test_no_ledger_bound_means_the_cache_is_the_only_state():
    assert billing.key_authority(None) is None
    assert billing.key_authority(credits.UnboundLedger()) is None
    ledger = credits.MemoryLedger()
    assert billing.key_authority(ledger) is ledger


# ── the Durable Object: rows beside the ledger, not inside it ────────────────

class _Sql:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    def exec(self, query: str, *args: Any):
        if query.startswith("CREATE"):
            return []
        if query.startswith("SELECT"):
            value = self.rows.get(args[0])
            return [] if value is None else [{"v": value}]
        if query.startswith("INSERT"):
            self.rows[args[0]] = args[1]
            return []
        raise AssertionError(query)


class _Ctx:
    def __init__(self) -> None:
        self.storage = type("S", (), {})()
        self.storage.sql = _Sql()


class _Namespace:
    def __init__(self, obj: Any) -> None:
        self.obj = obj

    def idFromName(self, name: str) -> str:  # noqa: N802 - the Workers API name
        return name

    def get(self, _id: str) -> Any:
        return self.obj


def test_the_durable_object_keeps_key_rows_outside_the_ledger_blob(policy):
    obj = credits_do.CreditsObject(_Ctx(), env=None)
    ledger = credits.DurableLedger(_Namespace(obj))
    fp = "a" * 64
    assert run(ledger.key_state(fp)) is None
    record = keys.KeyRecord(key_id=fp[:12], tier="free", owner="t", created_at="x")
    run(ledger.save_key_state(fp, record.to_json()))
    assert run(ledger.key_state(fp))["active"] is True
    run(ledger.credit("key:" + fp, "pay_1", 5, "tx_1"))
    rows = obj.ctx.storage.sql.rows
    assert set(rows) == {"state", "keystate:" + fp}
    assert "keystate" not in rows["state"]
    # A ledger saved before this change loads unchanged.
    assert credits.LedgerState.from_json(json.loads(rows["state"])).accounts


def test_a_key_row_needs_a_full_fingerprint():
    with pytest.raises(ValueError):
        run(credits.MemoryLedger().key_state("key:abc"))


# ── claim retry: the replaced key is refused everywhere, the new one works ───

def test_a_claim_retry_replacement_reaches_every_location(policy):
    kv, ledger = MemoryKV(), credits.MemoryLedger()
    obj = {"id": SESSION, "object": "checkout.session", "mode": "subscription",
           "payment_status": "paid", "customer": "cus_keystate",
           "subscription": "sub_keystate", "metadata": {"modelspec_price_id": PRICE}}
    body = json.dumps({"id": "evt_retry", "object": "event",
                       "type": "checkout.session.completed", "data": {"object": obj}},
                      separators=(",", ":"))
    header = billing_stripe.sign_header(body, WEBHOOK_SECRET, int(T0.timestamp()))
    assert run(billing.webhook(payload=body, signature=header, secret=WEBHOOK_SECRET,
                               kv=kv, policy=policy, now=T0, service_commit=COMMIT,
                               ledger=ledger)).status == 200
    first = run(billing.claim(session_id=SESSION, kv=kv, policy=policy, now=T0,
                              service_commit=COMMIT, ledger=ledger))
    assert first.status == 200
    elsewhere = _copy(kv)  # holds the first key as active
    retry = run(billing.claim(session_id=SESSION, kv=kv, policy=policy,
                              now=T0 + timedelta(seconds=1), service_commit=COMMIT,
                              ledger=ledger))
    assert retry.status == 200
    earlier, latest = first.body["key"], retry.body["key"]
    assert serve(earlier, elsewhere, policy, authority=ledger).status == 403
    assert serve(latest, elsewhere, policy, authority=ledger).status == 200
    # Every revoked key record has its revocation in the ledger too.
    for name, text in kv.data.items():
        if name.startswith("key:") and not json.loads(text)["active"]:
            assert run(ledger.key_state(name.removeprefix("key:")))["active"] is False


# ── a rotation that stops after the move ─────────────────────────────────────

def test_a_rotation_stopped_after_the_move_is_already_revoked_and_resumes(policy):
    """The retry resumes from the `transferred` stage and finishes the cache."""
    class FailsOnce(MemoryKV):
        fail = True

        async def put(self, name, value, **kwargs):
            if self.fail and name.startswith("key:") and not json.loads(value)["active"]:
                self.fail = False
                raise OSError("fixture KV write unavailable")
            await super().put(name, value, **kwargs)

    home = FailsOnce()
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    elsewhere = _copy(home)
    with pytest.raises(OSError):
        run(billing.rotate(api_key=key, kv=home, policy=policy, now=T0,
                           service_commit=COMMIT))
    # It stopped after the ledger move (which persists the `transferred`
    # stage) and after the next ledger call revoked the old key; only the
    # cache write failed. The old key is already refused everywhere.
    assert serve(key, elsewhere, policy, authority=ledger).status == 403
    assert serve(key, home, policy, authority=ledger).status == 403
    resumed = run(billing.rotate(api_key=key, kv=home, policy=policy,
                                 now=T0 + timedelta(seconds=1), service_commit=COMMIT))
    assert resumed.status == 200, resumed.body
    assert serve(resumed.body["key"], elsewhere, policy, authority=ledger).status == 200
    assert json.loads(home.data[keys.storage_name(key)])["active"] is False


def test_a_tombstone_without_a_record_still_refuses(policy):
    kv, ledger = MemoryKV(), credits.MemoryLedger()
    key = policy.live_prefix + "z" * 32
    run(ledger.retire_key_state(keys.fingerprint(key), "test"))
    assert serve(key, kv, policy, authority=ledger).status == 403


def test_a_legacy_prepared_claim_revokes_its_old_key_everywhere(policy):
    """A claim prepared without a nonce: the old key is revoked even where the
    claiming location's cache has no record of it."""
    kv, ledger = MemoryKV(), credits.MemoryLedger()
    obj = {"id": SESSION, "object": "checkout.session", "mode": "subscription",
           "payment_status": "paid", "customer": "cus_keystate",
           "subscription": "sub_keystate", "metadata": {"modelspec_price_id": PRICE}}
    body = json.dumps({"id": "evt_legacy", "object": "event",
                       "type": "checkout.session.completed", "data": {"object": obj}},
                      separators=(",", ":"))
    header = billing_stripe.sign_header(body, WEBHOOK_SECRET, int(T0.timestamp()))
    assert run(billing.webhook(payload=body, signature=header, secret=WEBHOOK_SECRET,
                               kv=kv, policy=policy, now=T0, service_commit=COMMIT,
                               ledger=ledger)).status == 200
    old, _ = run(keys.issue(kv, tier="paid", owner="t", now=T0, policy=policy))
    stale = _copy(kv)
    del kv.data[keys.storage_name(old)]
    fp = keys.fingerprint(old)
    run(ledger.save_claim("claim:sub_keystate",
                          {"holder": "key:" + fp, "units": 100, "invoice_id": "in_x",
                           "stage": "prepared"}, kind="monthly", units=100, tx=SESSION))
    claim = run(billing.claim(session_id=SESSION, kv=kv, policy=policy, now=T0,
                              service_commit=COMMIT, ledger=ledger))
    assert claim.status == 200
    assert serve(old, stale, policy, authority=ledger).status == 403


# ── tier changes never revive a revoked key ──────────────────────────────────

def test_set_tier_with_a_stale_active_read_keeps_a_revoked_key_revoked(policy):
    home = MemoryKV()
    ledger = credits.MemoryLedger()
    key, _ = run(keys.issue(home, tier="paid", owner="t", now=T0, policy=policy,
                            authority=ledger))
    stale = _copy(home)  # still reads the key as active
    assert run(keys.revoke(home, key, authority=ledger))
    fp = keys.fingerprint(key)
    moved = run(keys.set_tier(stale, fp, "free", policy=policy, authority=ledger))
    assert moved is not None and moved.active is False
    assert json.loads(stale.data[keys.storage_name(key)])["active"] is False
    assert run(ledger.key_state(fp))["active"] is False
    assert serve(key, stale, policy, authority=ledger).status == 403
    assert serve(key, home, policy, authority=ledger).status == 403


def test_set_tier_writes_the_tier_to_the_authoritative_row(policy):
    home = MemoryKV()
    ledger = credits.MemoryLedger()
    key, _ = run(keys.issue(home, tier="paid", owner="t", now=T0, policy=policy,
                            authority=ledger))
    stale = _copy(home)  # still holds the old tier
    run(keys.set_tier(home, keys.fingerprint(key), "free", policy=policy,
                      authority=ledger))
    assert run(ledger.key_state(keys.fingerprint(key)))["tier"] == "free"
    served = serve(key, stale, policy, authority=ledger)
    assert served.status == 200 and served.tier == "free"
    # The cache keeps its owner; a location that has not seen the key yet
    # gets a row update only, never a cache record without one.
    assert json.loads(home.data[keys.storage_name(key)])["owner"] == "t"
    elsewhere = MemoryKV()
    run(keys.set_tier(elsewhere, keys.fingerprint(key), "paid", policy=policy,
                      authority=ledger))
    assert keys.storage_name(key) not in elsewhere.data


def test_a_rotation_between_the_tier_read_and_write_leaves_the_key_revoked(policy):
    """The webhook's cache read sees the key active; a rotation revokes it
    before the tier is written. Both stores must stay revoked."""
    home = MemoryKV()
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    fp = keys.fingerprint(key)

    class RotatesOnRead(MemoryKV):
        rotated = None

        async def get(self, name):
            value = await super().get(name)
            if name == keys.storage_name(key) and self.rotated is None:
                self.rotated = await billing.rotate(
                    api_key=key, kv=home, policy=policy, now=T0,
                    service_commit=COMMIT)
            return value

    webhook_view = RotatesOnRead(dict(home.data))
    moved = run(keys.set_tier(webhook_view, fp, "free", policy=policy,
                              authority=ledger))
    assert webhook_view.rotated is not None and webhook_view.rotated.status == 200
    assert moved is not None and moved.active is False
    assert run(ledger.key_state(fp))["active"] is False
    assert json.loads(webhook_view.data[keys.storage_name(key)])["active"] is False
    assert json.loads(home.data[keys.storage_name(key)])["active"] is False
    assert serve(key, webhook_view, policy, authority=ledger).status == 403
    assert serve(key, home, policy, authority=ledger).status == 403


def test_the_tier_step_never_creates_or_revives_a_row():
    ledger = credits.MemoryLedger()
    fp = "b" * 64
    assert run(ledger.set_key_tier(fp, "free")) is None
    assert run(ledger.key_state(fp)) is None
    run(ledger.retire_key_state(fp, "test"))
    row = run(ledger.set_key_tier(fp, "paid"))
    assert row["active"] is False and row["tier"] == "paid"
    obj = credits_do.CreditsObject(_Ctx(), env=None)
    durable = credits.DurableLedger(_Namespace(obj))
    assert run(durable.set_key_tier(fp, "free")) is None
    run(durable.retire_key_state(fp, "test"))
    assert run(durable.set_key_tier(fp, "free"))["active"] is False


def test_a_tier_write_queued_behind_a_rotation_does_not_revive_the_key(policy):
    """The tier step arrives at the ledger object after a rotation that it was
    queued behind (the object runs one at a time). The key stays revoked."""
    home = MemoryKV()
    key = _claimed_key(home, policy)
    ledger = home.billing_ledger
    fp = keys.fingerprint(key)
    webhook_view = _copy(home)  # read before the rotation: active
    assert json.loads(webhook_view.data[keys.storage_name(key)])["active"] is True

    class QueuedBehindRotation:
        def __getattr__(self, name):
            return getattr(ledger, name)

        async def set_key_tier(self, fingerprint, tier):
            rotated = await billing.rotate(api_key=key, kv=home, policy=policy,
                                           now=T0, service_commit=COMMIT)
            assert rotated.status == 200
            return await ledger.set_key_tier(fingerprint, tier)

    moved = run(keys.set_tier(webhook_view, fp, "free", policy=policy,
                              authority=QueuedBehindRotation()))
    assert moved is not None and moved.active is False
    assert run(ledger.key_state(fp))["active"] is False
    assert json.loads(webhook_view.data[keys.storage_name(key)])["active"] is False
    assert serve(key, webhook_view, policy, authority=ledger).status == 403
