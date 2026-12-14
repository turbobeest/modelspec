"""Billing route handlers, Stripe HTTP adapter, and Scale overage reporting.

Split out of `entry.py` (MODEL-73, MODEL-105, MODEL-372).
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlparse

import access_config
import access_keys
import billing
import billing_page
import billing_stripe
import body_json
import credits
import rank_service as service
import telemetry


def billing_unconfigured(service_commit: str):
    """The tier table is missing, so Checkout/webhook cannot map a price."""
    outcome = billing._refusal(
        billing.BILLING_NOT_CONFIGURED,
        "the access/billing layer is not configured on this deployment",
        service_commit=service_commit, endpoint="billing")
    return outcome.status, outcome.body


def billing_unreadable(entry_mod, service_commit: str, endpoint: str):
    """A billing body the runtime could not read: the documented 400, never a raise."""
    outcome = billing._refusal(
        billing.INVALID_REQUEST, "the body could not be read",
        service_commit=service_commit, endpoint=endpoint)
    return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)


async def stripe_http(entry_mod, url: str, *, method: str, headers: dict, body: str,
                      timeout_ms: int | None = None):
    """Workers HTTP adapter, injected into billing and Turnstile tests."""
    native = {"method": method, "headers": headers}
    if method not in {"GET", "HEAD"}:
        native["body"] = body
    try:  # pragma: no cover - isolate only
        from js import Object  # type: ignore[import-not-found]
        from pyodide.ffi import to_js  # type: ignore[import-not-found]
        if timeout_ms is not None:
            from js import AbortSignal
            native["signal"] = AbortSignal.timeout(timeout_ms)
        options = to_js(native, dict_converter=Object.fromEntries)
    except ImportError:
        options = native
        if timeout_ms is not None:
            options["timeout_ms"] = timeout_ms
    return await entry_mod.fetch(url, options)


async def post_overage(entry_mod, env, spec, customer_id: str, units: int, identifier: str, *,
                       holder: str = "") -> None:
    """Report settled Scale overage. Never raises: the answer is already owed.

    Sends at most 3 stored events, then the open backlog, then this
    event. Each post waits at most 5 seconds and sends `timestamp` so Stripe
    bills the period the usage happened. The backlog identifier comes from the
    ledger. When that identifier is missing, this event is parked and nothing
    is sent under a made-up id. An event without an identifier is never sent;
    parking it adds its units to `overage_unreported`. The first of those sends that is not
    accepted stops the report: the rest are skipped, and this event is parked
    with `note_uncertain` under the identifier it already has. A retry that
    gets a definite non-duplicate 4xx is removed and its units go to
    `overage_unreconciled`. Entries older than 20 hours are moved there
    before any retry. A definite HTTP 4xx on this event's own send still adds
    its units to `overage_unreported`. Zero units drains stored commits only.
    """
    if spec is None or not spec.active or not customer_id:
        return
    secret = str(getattr(env, "STRIPE_SECRET_KEY", "") or "")
    if not secret:
        return
    ledger = credits.ledger_from_env(env)
    occurred = int(entry_mod.time.time())

    async def send(value: int, event_id: str, timestamp: int) -> None:
        await billing_stripe.create_meter_event(
            secret=secret, event_name=spec.meter_event, customer_id=customer_id,
            value=value, identifier=event_id, timestamp=timestamp, http=entry_mod._stripe_http,
            timeout_ms=5_000)

    named = bool(str(identifier or "").strip())

    async def park() -> None:
        """Keep this event for a later report. An unnamed one was never sent,
        so it joins the unreported total, which the next backlog names."""
        if units < 1:
            return
        try:
            if named:
                await ledger.note_uncertain(holder, units, identifier, occurred)
            else:
                await ledger.note_unreported(
                    holder, units, "unreported", customer_id, spec.meter_event)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_unreported_write_failed",
                where="entry._post_overage.park",
                exc=exc,
                error_code="overage_record_failed",
                detail="could not record unreported overage",
            )

    if holder:
        pending: list[tuple[str, int, int, bool]] = []
        try:
            pending = await ledger.open_meter_events(holder, occurred)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_uncertain_read_failed",
                where="entry._post_overage.open_meter_events",
                exc=exc,
                error_code="overage_read_failed",
                detail="could not read uncertain overage",
            )
        limit = credits.UNCERTAIN_RETRIES_PER_REQUEST
        for event_id, value, created_at, first_attempt in pending[:limit]:
            try:
                await send(value, event_id, int(created_at))
            except Exception as exc:
                if billing_stripe.meter_event_was_rejected(exc):
                    try:
                        if first_attempt:
                            await ledger.note_unreported(
                                holder, value, event_id, customer_id, spec.meter_event)
                        else:
                            await ledger.unreconcile_uncertain(holder, event_id)
                    except Exception as inner_exc:
                        telemetry.log_dead_letter(
                            event="overage_unreconcile_failed",
                            where="entry._post_overage.unreconcile",
                            exc=inner_exc,
                            error_code="overage_unreconcile_failed",
                            detail="could not unreconcile overage",
                        )
                else:
                    telemetry.log_dead_letter(
                        event="overage_retry_failed",
                        where="entry._post_overage.retry",
                        exc=exc,
                        error_code="overage_retry_failed",
                        detail="scale overage retry failed",
                    )
                await park()
                return
            try:
                await ledger.ack_uncertain(holder, event_id)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_ack_failed",
                    where="entry._post_overage.ack_uncertain",
                    exc=exc,
                    error_code="overage_ack_failed",
                    detail="could not clear uncertain overage",
                )

        outstanding = 0
        seq = 0
        backlog_id = ""
        try:
            outstanding, seq, backlog_id = await ledger.open_backlog(holder)
        except Exception as exc:
            telemetry.log_dead_letter(
                event="overage_backlog_read_failed",
                where="entry._post_overage.open_backlog",
                exc=exc,
                error_code="overage_read_failed",
                detail="could not read unreported overage",
            )
        if outstanding > 0:
            if not str(backlog_id or "").strip():
                telemetry.log_dead_letter(
                    event="overage_backlog_missing_id",
                    where="entry._post_overage.backlog",
                    error_code="overage_backlog_missing_id",
                    detail="scale overage backlog has no identifier",
                )
                await park()
                return
            try:
                await send(outstanding, backlog_id, occurred)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_backlog_send_failed",
                    where="entry._post_overage.send_backlog",
                    exc=exc,
                    error_code="overage_backlog_failed",
                    detail="scale overage backlog failed",
                )
                await park()
                return
            try:
                await ledger.ack_backlog(holder, outstanding, seq, backlog_id)
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="overage_backlog_ack_failed",
                    where="entry._post_overage.ack_backlog",
                    exc=exc,
                    error_code="overage_ack_failed",
                    detail="could not clear unreported overage",
                )

    if units < 1:
        return
    if not named:
        await park()
        return
    try:
        await send(units, identifier, occurred)
    except Exception as exc:
        telemetry.log_dead_letter(
            event="overage_meter_send_failed",
            where="entry._post_overage.send",
            exc=exc,
            error_code="overage_meter_failed",
            detail="scale overage meter event failed",
        )
        try:
            if billing_stripe.meter_event_was_rejected(exc):
                await ledger.note_unreported(
                    holder, units, identifier, customer_id, spec.meter_event)
            else:
                await ledger.note_uncertain(holder, units, identifier, occurred)
        except Exception as inner_exc:
            telemetry.log_dead_letter(
                event="overage_unreported_write_failed",
                where="entry._post_overage.fallback_record",
                exc=inner_exc,
                error_code="overage_record_failed",
                detail="could not record unreported overage",
            )


async def handle_billing(worker, entry_mod, request, path: str, method: str, service_commit: str):
    """MODEL-73: Checkout, webhook, claim, rotate. Routing only.

    `BILLING_ENABLED` gates Checkout alone (no new purchase can start).
    The webhook, claim and rotate serve purchases already paid for, so
    they answer with the flag off too (2026-09-24, holding mode).
    """
    if path not in ("/v1/billing/stripe-webhook", "/v1/billing/checkout",
                    "/v1/billing/claim", "/v1/billing/rotate"):
        return entry_mod._json_response(service.HTTP_NOT_FOUND, {
            "schema_version": service.SCHEMA_VERSION,
            "service_commit": service_commit,
            "error": {"code": "not_found", "message": f"no endpoint at {path}",
                      "accepted": entry_mod._accepted_endpoints(worker.env)},
            "result": [],
        })

    flag = billing.enabled(getattr(worker.env, entry_mod.BILLING_ENABLED_VAR, None))
    kv = entry_mod._access_store(worker.env)
    origin = (f"{urlparse(str(request.url)).scheme}://"
              f"{urlparse(str(request.url)).netloc}")
    now = datetime.now(UTC)
    header = request.headers.get
    try:
        policy = access_config.load_policy(worker.env)
    except access_config.PolicyError:
        policy = None

    if path == "/v1/billing/stripe-webhook":
        if method == "OPTIONS":
            return entry_mod._options_response(request, worker.env, "POST, OPTIONS")
        if method != "POST":
            return worker._method_not_allowed(service_commit, path, "POST", method)
        if policy is None:
            return entry_mod._json_response(*entry_mod._billing_unconfigured(service_commit))
        # The signature is checked on exactly this text, unaltered.
        raw = await body_json.read_text(request)
        if raw is None:
            return entry_mod._billing_unreadable(service_commit, "billing.stripe-webhook")
        outcome = await billing.webhook(
            payload=raw,
            signature=header("stripe-signature") or header("Stripe-Signature"),
            secret=str(getattr(worker.env, entry_mod.STRIPE_WEBHOOK_SECRET_VAR, "") or "") or None,
            kv=kv, policy=policy, now=now,
            service_commit=service_commit,
            stripe_secret=str(getattr(worker.env, entry_mod.STRIPE_SECRET_KEY_VAR, "") or "") or None,
            http=entry_mod._stripe_http,
            ledger=credits.ledger_from_env(worker.env),
            env=worker.env,
            alert_ctx=getattr(worker, "ctx", None))
        return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)

    if path == "/v1/billing/claim":
        if method == "OPTIONS":
            return entry_mod._options_response(request, worker.env, "GET, POST, OPTIONS")
        if method not in ("GET", "POST"):
            return worker._method_not_allowed(service_commit, path, "GET or POST", method)
        if policy is None:
            return entry_mod._json_response(*entry_mod._billing_unconfigured(service_commit))
        raw = await body_json.read_text(request) if method == "POST" else ""
        if raw is None:
            return entry_mod._billing_unreadable(service_commit, "billing.claim")
        payload = None
        if raw.strip():
            try:
                payload = body_json.loads(raw)
            except ValueError as exc:
                bad = billing._refusal(
                    billing.INVALID_REQUEST, f"the body is not valid JSON: {exc}",
                    service_commit=service_commit, endpoint="billing.claim")
                return entry_mod._json_response(bad.status, bad.body, bad.headers)
        session_id = billing.session_id_from_request(
            query=billing.query_string(str(request.url)), payload=payload)
        outcome = await billing.claim(
            session_id=session_id, kv=kv, policy=policy, now=now,
            service_commit=service_commit,
            ledger=credits.ledger_from_env(worker.env))
        if billing_page.prefers_html(header("accept")):
            # MODEL-105: Stripe's success redirect lands a person here.
            return entry_mod._html_response(
                outcome.status, billing_page.claim_page(outcome.status, outcome.body),
                service_commit, outcome.headers)
        return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)

    if path == "/v1/billing/rotate":
        if method == "OPTIONS":
            return entry_mod._options_response(request, worker.env, "POST, OPTIONS")
        if method != "POST":
            return worker._method_not_allowed(service_commit, path, "POST", method)
        if policy is None:
            return entry_mod._json_response(*entry_mod._billing_unconfigured(service_commit))
        outcome = await billing.rotate(
            api_key=access_keys.extract(lambda name: header(name)),
            kv=kv, policy=policy, now=now,
            service_commit=service_commit,
            ledger=credits.ledger_from_env(worker.env),
            idempotency_key=header("Idempotency-Key") or header("idempotency-key"))
        return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)

    if method == "OPTIONS":
        return entry_mod._options_response(request, worker.env, "POST, OPTIONS")
    if method != "POST":
        return worker._method_not_allowed(service_commit, path, "POST", method)
    if policy is None:
        return entry_mod._json_response(*entry_mod._billing_unconfigured(service_commit))
    raw = await body_json.read_text(request)
    if raw is None:
        return entry_mod._billing_unreadable(service_commit, "billing.checkout")
    stripe_secret = str(getattr(worker.env, entry_mod.STRIPE_SECRET_KEY_VAR, "") or "") or None
    if billing.is_form_post(header("content-type"), raw):
        # MODEL-105: the /pricing buy button. 303 to Stripe; anonymous.
        outcome = await billing.checkout_form(
            raw=raw, flag=flag, secret=stripe_secret, origin=origin, kv=kv,
            policy=policy, service_commit=service_commit, http=entry_mod._stripe_http)
        return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)
    payload = None
    if raw.strip():
        try:
            payload = body_json.loads(raw)
        except ValueError as exc:
            bad = billing._refusal(
                billing.INVALID_REQUEST, f"the body is not valid JSON: {exc}",
                service_commit=service_commit, endpoint="billing.checkout")
            return entry_mod._json_response(bad.status, bad.body, bad.headers)
    outcome = await billing.checkout(
        payload=payload, flag=flag,
        secret=str(getattr(worker.env, entry_mod.STRIPE_SECRET_KEY_VAR, "") or "") or None,
        origin=origin, kv=kv, policy=policy, service_commit=service_commit,
        http=entry_mod._stripe_http,
        api_key=access_keys.extract(lambda name: header(name)),
        authority=entry_mod._key_authority(worker.env))
    return entry_mod._json_response(outcome.status, outcome.body, outcome.headers)
