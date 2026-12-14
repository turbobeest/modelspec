"""Credits balance route, x402 charge wrapper, and catalog read metering.

Split out of `entry.py` (MODEL-75, MODEL-93, MODEL-371).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import access
import access_config
import access_keys
import access_limits
import credits
import rank_service as service
import telemetry
import x402


def catalog_rate_limited(entry_mod, begun, policy, outcome, cors):
    """The read meter's 429, in the same shape as a tier rate limit."""
    now = datetime.now(UTC)
    day_bucket, day_reset = access_limits.day_window(now)
    minute_bucket, minute_reset = access_limits.minute_window(now)
    day = access_limits.WindowState(
        scope=access_limits.DAY, bucket=day_bucket, limit=begun.daily_cap,
        used=begun.read_count, resets_at=day_reset,
        window="1 day, fixed, resetting at 00:00:00 UTC",
        window_seconds=access_limits.DAY_SECONDS,
    )
    minute = access_limits.WindowState(
        scope=access_limits.MINUTE, bucket=minute_bucket, limit=begun.burst_limit,
        used=begun.read_burst, resets_at=minute_reset,
        window="1 minute, fixed, resetting on the UTC minute",
        window_seconds=access_limits.MINUTE_SECONDS,
    )
    refused = day if begun.reason == "daily" else minute
    meter = access_limits.MeterOutcome(False, (day, minute), refused)
    record = access_keys.KeyRecord(
        key_id=getattr(outcome, "key_id", None) or "",
        tier=getattr(outcome, "tier", None) or "",
        owner="", created_at="")
    status, body = access.rate_limited_body(meter, record, policy, now, {})
    return entry_mod._json_response(status, body, {**cors, **access._rate_limit_headers(meter, now)})


async def meter_catalog_read(worker, entry_mod, api_key, outcome, cors):
    """Admit and charge a successful keyed vocabulary read from ledger funding.

    Visit tokens never reach here. HEAD is the same read as GET and has no
    body. A credit-exempt tier draws nothing. Unfunded free keys have
    already used the tier's limits at admission. Funded keys use the ledger
    regardless of stored tier; exhausted reads retain the free fallback.
    A refused or invalid read is not charged: the caller validates the
    query before this runs.
    """
    tier_name = getattr(outcome, "tier", None)
    if not tier_name:
        return None
    try:
        policy = access_config.load_policy(worker.env)
        tier = policy.tier(tier_name)
    except access_config.PolicyError:
        return None
    reads = policy.credits.reads
    if reads is None or tier.unlimited or entry_mod._exempt(tier):
        return None
    if outcome.meter is not None and outcome.meter.windows:
        return None
    holder = x402.holder_from_key(api_key)
    if not holder:
        return None
    ledger = credits.ledger_from_env(worker.env)
    try:
        bal = await ledger.balance(holder)
        cap, spec = access_config.overage_for(
            policy, bal.plan, bal.stripe_customer_id)
        taken = await ledger.take_read(
            holder, reads.reads_per_credit, reads.daily_cap, reads.burst_limit,
            overage_cap=cap)
    except credits.StoreNotConfigured:
        return entry_mod._json_response(503, {"error": {
            "code": "credits_store_not_configured",
            "message": "the credit ledger is not bound",
        }}, cors)
    if not taken.ok:
        if taken.reason == "exhausted":
            return await worker._serve_catalog_as_free(outcome, cors, policy)
        return entry_mod._catalog_rate_limited(taken, policy, outcome, cors)
    try:
        kept = await ledger.keep_read(holder, int(taken.token))
    except Exception:
        try:
            await ledger.release_read(holder, int(taken.token))
        except Exception as inner_exc:
            telemetry.log_dead_letter(
                event="catalog_read_release_failed",
                where="entry._meter_catalog_read.release_read",
                exc=inner_exc,
                error_code="catalog_read_release_failed",
                detail="could not release catalog read",
            )
        raise
    if not kept:
        # A previous UTC day's undo ticket is dropped without a refund, so
        # the overage is already settled and still has to be reported.
        if taken.overage:
            try:
                await ledger.note_unreported(holder, int(taken.overage), "read")
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="catalog_overage_record_failed",
                    where="entry._meter_catalog_read.note_unreported",
                    exc=exc,
                    error_code="overage_record_failed",
                    detail="could not record settled catalog overage",
                )
        return None
    if taken.overage:
        event_id = ""
        try:
            event_id = await ledger.meter_identifier(
                holder, "read", int(taken.token))
        except Exception as exc:
            telemetry.log_dead_letter(
                event="catalog_overage_name_failed",
                where="entry._meter_catalog_read.meter_identifier",
                exc=exc,
                error_code="overage_name_failed",
                detail="could not name catalog overage",
            )
        if event_id:
            await entry_mod._post_overage(
                worker.env, spec, bal.stripe_customer_id, taken.overage,
                event_id, holder=holder)
        else:
            try:
                await ledger.note_unreported(
                    holder, int(taken.overage), "read",
                    bal.stripe_customer_id,
                    getattr(spec, "meter_event", "") or "")
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="catalog_overage_record_failed",
                    where="entry._meter_catalog_read.note_unreported_fallback",
                    exc=exc,
                    error_code="overage_record_failed",
                    detail="could not record settled catalog overage",
                )
    return None


async def serve_catalog_as_free(worker, entry_mod, outcome, cors, policy):
    """Nothing left to bill. Serve the catalog under the free tier's limits."""
    try:
        free = policy.tier("free")
    except access_config.PolicyError:
        return None
    now = datetime.now(UTC)
    meter = await access_limits.consume(
        entry_mod._access_store(worker.env), getattr(outcome, "key_id", None) or "", free, now,
        limiter=entry_mod._rate_limiter(worker.env))
    if meter.allowed:
        return None
    record = access_keys.KeyRecord(
        key_id=getattr(outcome, "key_id", None) or "",
        tier=getattr(outcome, "tier", None) or "",
        owner="", created_at="")
    status, body = access.rate_limited_body(meter, record, policy, now, {})
    return entry_mod._json_response(
        status, body, {**cors, **access._rate_limit_headers(meter, now)})


def credit_params(worker, path: str, payload=None) -> tuple[int, int, str]:
    try:
        policy = access_config.load_policy(worker.env)
        clean_path = path.rstrip("/")
        if clean_path.endswith("policy-check"):
            resource = "policy-check"
        elif clean_path.endswith("decide"):
            explain = (
                payload.get("explain", "summary")
                if isinstance(payload, dict) else "summary"
            )
            resource = f"decide.{explain}"
        elif clean_path.endswith(("compare", "compare-models", "hardware-fit")):
            resource = "decide.full"
        else:
            resource = "rank"
        return (policy.credits.weight(resource), policy.credits.pack_expiry_days,
                policy.url("get_a_key") or "https://modelspec.dev/pricing")
    except access_config.PolicyError:
        return 1, 365, "https://modelspec.dev/pricing"


def limits_for(worker, entry_mod, api_key):
    """Funded keys drop the daily window; unfunded billed keys use free limits."""

    async def _resolve_limits(record, tier):
        if tier.unlimited or entry_mod._exempt(tier):
            return tier
        holder = x402.holder_from_key(api_key)
        if not holder:
            return tier
        try:
            bal = await credits.ledger_from_env(worker.env).balance(holder)
        except credits.StoreNotConfigured:
            return tier
        try:
            policy = access_config.load_policy(worker.env)
        except access_config.PolicyError:
            return tier
        cap, _spec = access_config.overage_for(
            policy, bal.plan, bal.stripe_customer_id)
        if bal.available > 0 or cap > bal.overage_used:
            return replace(tier, daily_limit=None,
                           burst_limit=policy.credits.burst_limit)
        try:
            return policy.tier("free")
        except access_config.PolicyError:
            return tier

    return _resolve_limits


def x402_wrap(worker, entry_mod, produce, request, path, api_key, envelope, payload, trace, *,
              keyed: bool, produce_unfunded=None):
    """MODEL-75/93 hook. `keyed` uses the presented API key as the credit holder."""
    units, expiry_days, buy = worker._credit_params(path, payload)

    async def wrapped(*args, **kwargs):
        if keyed and entry_mod._exempt(args[1]):
            trace.note("exempt")
            return await produce(*args, **kwargs)
        cfg = x402.load_config(worker.env)
        holder = x402.holder_from_key(api_key) if keyed else None
        ledger = credits.ledger_from_env(worker.env)
        cap = 0
        spec = None
        customer = ""
        if holder:
            try:
                policy = access_config.load_policy(worker.env)
                bal = await ledger.balance(holder)
            except access_config.PolicyError:
                policy = None
                bal = None
            if policy is not None and bal is not None:
                cap, spec = access_config.overage_for(
                    policy, bal.plan, bal.stripe_customer_id)
                customer = bal.stripe_customer_id

        async def on_overage(spent: int, identifier: str) -> None:
            await entry_mod._post_overage(
                worker.env, spec, customer, spent, identifier,
                holder=holder or "")

        unfunded = None
        if produce_unfunded is not None:
            unfunded = lambda: produce_unfunded(*args, **kwargs)
        return await x402.charge(
            config=cfg,
            ledger=ledger,
            facilitator=x402.facilitator_from_env(worker.env, cfg),
            get_header=lambda name: request.headers.get(name),
            holder=holder,
            resource_url=x402.resource_url(str(request.url), path, envelope.get(
                "export_origin") or "https://api.modelspec.dev"),
            envelope=envelope,
            produce=lambda: produce(*args, **kwargs),
            produce_unfunded=unfunded,
            units=units,
            pack_expiry_days=expiry_days,
            buy_url=buy,
            trace=trace,
            overage_cap=cap,
            on_overage=on_overage,
            env=worker.env,
            alert_ctx=getattr(worker, "ctx", None),
        )

    return wrapped


async def handle_credits(worker, entry_mod, request, service_commit: str, origin: str):
    """`GET /v1/credits` — the holder's prepaid balance."""
    envelope = service._envelope({}, service_commit, origin)
    envelope["endpoint"] = "credits"
    del envelope["deprecation"]  # rank's notice, not the balance's
    api_key = access_keys.extract(lambda name: request.headers.get(name))
    if api_key is None:
        return entry_mod._json_response(*x402._error(
            envelope, 401, x402.MISSING_HOLDER,
            "A credit balance requires an active live API key."))
    try:
        policy = access_config.load_policy(worker.env)
        if (access_keys.is_sandbox(api_key, policy)
                or not api_key.startswith(policy.live_prefix)):
            return entry_mod._json_response(*x402._error(
                envelope, 401, x402.MISSING_HOLDER,
                "A credit balance requires an active live API key."))
        record = await access_keys.resolve(
            entry_mod._access_store(worker.env), api_key,
            authority=entry_mod._key_authority(worker.env))
    except Exception as exc:
        telemetry.log_error(
            event="credits_auth_failed",
            where="entry._credits.resolve",
            exc=exc,
            error_code=x402.CREDITS_STORE_NOT_CONFIGURED,
        )
        return entry_mod._json_response(*x402._error(
            envelope, 503, x402.CREDITS_STORE_NOT_CONFIGURED,
            "The credit account could not be authenticated."))
    if record is None or not record.active:
        return entry_mod._json_response(*x402._error(
            envelope, 401 if record is None else 403, x402.MISSING_HOLDER,
            "A credit balance requires an active live API key."))
    status, body = await x402.balance_query(
        config=x402.load_config(worker.env),
        ledger=credits.ledger_from_env(worker.env),
        api_key=api_key,
        envelope=envelope,
    )
    return entry_mod._json_response(status, body)
