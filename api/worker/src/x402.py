"""x402 prepaid credits and per-call 402 (MODEL-75).

An unfunded request to a paid resource is HTTP 402 with x402 v2 payment
requirements (header + JSON). A PAYMENT-SIGNATURE is verified and settled
with Coinbase's CDP facilitator **before** `produce` runs. Successful
settlement credits the holder's ledger exactly once; a successful result
then draws down one unit. A 4xx, 5xx, empty or no-match result releases
the reservation.

Flag: `X402_ENABLED`, default off, independent of Stripe. Mainnet
(`X402_MAINNET`) is a second flag, also off. See `docs/x402.md`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import body_json
import credits
import sale_alerts
import telemetry
from cdp_auth import auth_from_env
from x402_facilitator import (
    DEFAULT_ORIGIN,
    CdpFacilitator,
    Facilitator,
    FacilitatorError,
    StubFacilitator,
    worker_post,
)

HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_MISCONFIGURED = 500
HTTP_STORE_UNAVAILABLE = 503

PAYMENT_REQUIRED = "payment_required"
PAYMENT_FAILED = "payment_failed"
INVALID_PAYMENT = "invalid_payment"
X402_NOT_CONFIGURED = "x402_not_configured"
CREDITS_STORE_NOT_CONFIGURED = "credits_store_not_configured"
MISSING_HOLDER = "missing_holder"

PAYMENT_SIGNATURE = "PAYMENT-SIGNATURE"
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_RESPONSE = "PAYMENT-RESPONSE"
X_PAYMENT = "X-PAYMENT"

#: x402 v2 HTTP transport (coinbase/x402 specs/transports-v2/http.md, read 2026-09-18).
X402_VERSION = 2
SCHEME = "exact"

#: CAIP-2, CDP facilitator table (docs.cdp.coinbase.com/x402/seller/facilitator, 2026-09-18).
NETWORK_BASE_SEPOLIA = "eip155:84532"
NETWORK_BASE = "eip155:8453"
#: Circle native USDC, https://developers.circle.com/stablecoins/usdc-contract-addresses (2026-09-18).
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
#: Native USDC name() and version() read on-chain 2026-10-13 on each network.
USDC_EXTRA_BY_NETWORK = {
    NETWORK_BASE: {"name": "USD Coin", "version": "2"},
    NETWORK_BASE_SEPOLIA: {"name": "USDC", "version": "2"},
}

#: Fallback atomic USDC per credit when no pack table is loaded. A loaded
#: policy replaces it with the smallest current pack's rate.
DEFAULT_PRICE_ATOMIC = 4000
MAX_TIMEOUT_SECONDS = 60
PRICE_COMPATIBILITY_NOTE = (
    "Live price: keyed requests show the smallest offered pack; "
    "keyless requests show this call's weighted price."
)

_SWITCH_OFF = frozenset({"", "0", "false", "no", "off"})
_ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")


def flag(raw: Any) -> bool:
    """On unless the value is a documented off spelling. Same rule as ACCESS_ENFORCED."""
    if raw is None or raw is False:
        return False
    if raw is True:
        return True
    return str(raw).strip().lower() not in _SWITCH_OFF


def _attr(env: Any, name: str, default: str = "") -> str:
    return str(getattr(env, name, default) or default).strip()


@dataclass(frozen=True)
class PackOffer:
    name: str
    credits: int
    usd: int

    @property
    def atomic(self) -> int:
        return self.usd * (10 ** USDC_DECIMALS)


@dataclass(frozen=True)
class Config:
    enabled: bool
    mainnet: bool
    network: str
    asset: str
    pay_to: str
    price_atomic: int
    facilitator_url: str
    resource_origin: str
    packs: tuple[PackOffer, ...] = ()
    terms_url: str = ""

    @property
    def configured(self) -> bool:
        return (bool(self.pay_to) and _ADDR.match(self.pay_to) is not None
                and int(self.pay_to, 16) != 0 and self.price_atomic > 0)

    @property
    def asset_name(self) -> str:
        return USDC_EXTRA_BY_NETWORK.get(
            self.network, USDC_EXTRA_BY_NETWORK[NETWORK_BASE_SEPOLIA])["name"]


def packs_from_policy(policy: Any) -> tuple[PackOffer, ...]:
    """The card pack table, projected for x402 without copying its values."""
    rows = (
        PackOffer(row.name, row.credits, row.usd)
        for row in policy.billing.prices.values()
        if row.kind == "pack" and not row.legacy
    )
    return tuple(sorted(rows, key=lambda row: (row.usd, row.credits, row.name)))


def load_config(env: Any) -> Config:
    terms_url = ""
    try:
        import access_config
        policy = access_config.load_policy(env)
        packs = packs_from_policy(policy)
        terms_url = policy.billing.terms_url
    except (ImportError, access_config.PolicyError):
        packs = ()
    price = -1
    if packs:
        smallest = packs[0]
        price = smallest.atomic // smallest.credits
    mainnet = flag(getattr(env, "X402_MAINNET", None))
    default_network = NETWORK_BASE if mainnet else NETWORK_BASE_SEPOLIA
    default_asset = USDC_BASE if mainnet else USDC_BASE_SEPOLIA
    return Config(
        enabled=flag(getattr(env, "X402_ENABLED", None)),
        mainnet=mainnet,
        network=_attr(env, "X402_NETWORK", default_network) or default_network,
        asset=_norm_addr(_attr(env, "X402_ASSET", default_asset) or default_asset),
        pay_to=_norm_addr(_attr(env, "X402_PAY_TO", "")),
        price_atomic=price,
        facilitator_url=_attr(env, "X402_FACILITATOR_URL", DEFAULT_ORIGIN) or DEFAULT_ORIGIN,
        resource_origin=_attr(env, "EXPORT_ORIGIN", "https://api.modelspec.dev")
        or "https://api.modelspec.dev",
        packs=packs,
        terms_url=terms_url,
    )


def _norm_addr(value: str) -> str:
    value = (value or "").strip()
    if _ADDR.match(value):
        return "0x" + value[2:].lower()
    return value


def holder_from_key(api_key: str | None) -> str | None:
    """Credits are keyed to the SHA-256 of an API key, never the key."""
    if not api_key or not str(api_key).strip():
        return None
    digest = hashlib.sha256(str(api_key).strip().encode("utf-8")).hexdigest()
    return "key:" + digest


def payment_id(payload: dict[str, Any]) -> str:
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    auth = inner.get("authorization") if isinstance(inner.get("authorization"), dict) else {}
    nonce = str(auth.get("nonce") or "")
    signature = str(inner.get("signature") or "")
    return hashlib.sha256(f"{nonce}|{signature}".encode("utf-8")).hexdigest()


def _b64(obj: dict[str, Any]) -> str:
    raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _maybe_b64_json(value: str) -> dict[str, Any]:
    text = value.strip()
    if not text:
        raise ValueError("empty payment header")
    if text[0] != "{":
        try:
            text = base64.b64decode(text, validate=False).decode("utf-8")
        except Exception as exc:
            raise ValueError("payment header is not JSON or base64 JSON") from exc
    data = body_json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("payment payload is not an object")
    return data


def parse_payment(get_header: Callable[[str], Any]) -> dict[str, Any] | None:
    """PAYMENT-SIGNATURE (x402 v2), or X-PAYMENT (v1 alias). None if absent."""
    raw = None
    for name in (PAYMENT_SIGNATURE, "payment-signature", X_PAYMENT, "x-payment"):
        value = get_header(name)
        if value:
            raw = str(value)
            break
    if not raw:
        return None
    return _maybe_b64_json(raw)


def _inner_payload(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("payload")
    return inner if isinstance(inner, dict) else {}


def _authorization(payload: dict[str, Any]) -> dict[str, Any]:
    auth = _inner_payload(payload).get("authorization")
    return auth if isinstance(auth, dict) else {}


def requirements_for(config: Config, resource_url: str, description: str, *,
                     amount_atomic: int | None = None,
                     credits_bought: int | None = None) -> dict[str, Any]:
    amount = config.price_atomic if amount_atomic is None else int(amount_atomic)
    return {
        "scheme": SCHEME,
        "network": config.network,
        "amount": str(amount),
        "asset": config.asset,
        "payTo": config.pay_to,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": {
            **USDC_EXTRA_BY_NETWORK.get(
                config.network, USDC_EXTRA_BY_NETWORK[NETWORK_BASE_SEPOLIA]),
            **({"credits": credits_bought} if credits_bought is not None else {}),
        },
        # v1 clients still look for these:
        "maxAmountRequired": str(amount),
        "resource": resource_url,
        "description": description,
        "mimeType": "application/json",
    }


def payment_required_object(config: Config, resource_url: str, *,
                            message: str = "PAYMENT-SIGNATURE header is required",
                            description: str = "ModelSpec paid result",
                            offer_packs: bool = False,
                            units: int = 1) -> dict[str, Any]:
    """x402 v2 PaymentRequired, for the PAYMENT-REQUIRED header."""
    return {
        "x402Version": X402_VERSION,
        "error": message,
        "resource": {
            "url": resource_url,
            "description": description,
            "mimeType": "application/json",
        },
        "accepts": [
            requirements_for(
                config, resource_url, pack.name,
                amount_atomic=pack.atomic, credits_bought=pack.credits)
            for pack in config.packs
        ] if offer_packs and config.packs else [requirements_for(
            config, resource_url, description,
            amount_atomic=config.price_atomic * max(1, int(units)),
            credits_bought=max(1, int(units)),
        )],
    }


def payment_required_body(config: Config, envelope: dict[str, Any], resource_url: str, *,
                          message: str = "this resource requires payment",
                          code: str = PAYMENT_REQUIRED,
                          offer_packs: bool = False,
                          units: int = 1) -> dict[str, Any]:
    terms_url = config.terms_url or "https://modelspec.dev/legal/terms/"
    required = payment_required_object(
        config, resource_url, message=message, offer_packs=offer_packs, units=units)
    accepts = required["accepts"]
    quoted_credits = max(1, int(units))
    amount = config.price_atomic * quoted_credits
    if offer_packs and config.packs:
        amount = config.packs[0].atomic
        quoted_credits = config.packs[0].credits
    packs = [{
        "name": pack.name,
        "credits": pack.credits,
        "price": {
            "amount": str(pack.atomic), "atomic": pack.atomic, "usd": pack.usd,
            "asset": config.asset, "network": config.network, "currency": "USDC",
        },
        "payTo": config.pay_to,
    } for pack in config.packs]
    return {
        **envelope,
        "error": {
            "code": code,
            "message": message,
            "x402Version": X402_VERSION,
            "price": {
                "amount": str(amount),
                "atomic": amount,
                "usd": amount / (10 ** USDC_DECIMALS),
                "asset": config.asset,
                "network": config.network,
                "currency": "USDC",
                "credits": quoted_credits,
                "placeholder": False,
                "placeholder_note": PRICE_COMPATIBILITY_NOTE,
            },
            **({"packs": packs} if offer_packs and packs else {}),
            "payTo": config.pay_to,
            "resource": resource_url,
            "accepts": accepts,
            "how_to_pay": (
                "Retry with a PAYMENT-SIGNATURE header as in x402 v2 "
                "(https://www.x402.org / specs/transports-v2/http.md). "
                f"Pay one accepted amount in atomic USDC ({config.network}) to "
                f"{config.pay_to}."
                + f" Paying accepts the terms at {terms_url}."
            ),
            "terms_url": terms_url,
        },
        "result": [],
        "x402Version": X402_VERSION,
        "accepts": accepts,
        "resource": required["resource"],
    }


def http_headers(status: int, body: dict[str, Any], *,
                 settlement: dict[str, Any] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if status == HTTP_PAYMENT_REQUIRED:
        resource = body.get("resource") if isinstance(body.get("resource"), dict) else {}
        accepts = body.get("accepts") if isinstance(body.get("accepts"), list) else []
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        message = str(error.get("message") or "PAYMENT-SIGNATURE header is required")
        headers[PAYMENT_REQUIRED_HEADER] = _b64({
            "x402Version": X402_VERSION,
            "error": message,
            "resource": resource or {"url": "", "description": "", "mimeType": "application/json"},
            "accepts": accepts,
        })
    if settlement:
        headers[PAYMENT_RESPONSE] = _b64(settlement)
    return headers


def _error(envelope: dict[str, Any], status: int, code: str, message: str,
           detail: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    return status, {**envelope, "error": {"code": code, "message": message, **(detail or {})},
                    "result": []}


def is_billable_success(status: int, body: dict[str, Any]) -> bool:
    """Credits move only for an HTTP 200 with a non-empty billable answer."""
    if status != HTTP_OK:
        return False
    if body.get("error"):
        return False
    if body.get("endpoint") == "hardware-fit":
        return body.get("status") in {"measured", "estimated", "undetermined"}
    names = ("models",) if body.get("endpoint") == "compare-models" else ("result", "results")
    for name in names:
        result = body.get(name)
        if isinstance(result, list):
            return len(result) > 0
    return False


def _units_bought(payload: dict[str, Any], price: int) -> int:
    auth = _authorization(payload)
    try:
        value = int(str(auth.get("value") or "0"))
    except ValueError:
        value = 0
    if price < 1:
        return 0
    return value // price


def _check_payload(payload: dict[str, Any], config: Config) -> str | None:
    """Return a refusal message, or None if the payload is acceptable to settle."""
    if config.mainnet is False and config.network == NETWORK_BASE:
        return "mainnet is disabled (X402_MAINNET is off)"
    if config.mainnet and config.network != NETWORK_BASE:
        return "X402_MAINNET is on but X402_NETWORK is not Base mainnet (eip155:8453)"
    auth = _authorization(payload)
    if not auth:
        return "payment payload has no authorization"
    to = _norm_addr(str(auth.get("to") or ""))
    if to != config.pay_to:
        return "authorization.to is not this service's payTo"
    inner = _inner_payload(payload)
    if not inner.get("signature"):
        return "payment payload has no signature"
    if not auth.get("nonce"):
        return "payment payload has no nonce"
    accepted = payload.get("accepted") if isinstance(payload.get("accepted"), dict) else {}
    network = str(accepted.get("network") or payload.get("network") or "")
    if network and network != config.network:
        return f"payment network {network} is not {config.network}"
    asset = _norm_addr(str(accepted.get("asset") or payload.get("asset") or config.asset))
    if asset and asset != config.asset:
        return "payment asset is not the configured USDC"
    try:
        value = int(str(auth.get("value") or "0"))
    except ValueError:
        return "authorization.value is not an integer"
    if value < config.price_atomic:
        return "authorization.value is below the price of one result"
    return None


@dataclass
class ChargeTrace:
    """Recorded so a test that reverses verify/settle/produce fails."""

    events: list[str] = field(default_factory=list)
    settlement: dict[str, Any] | None = None

    def note(self, event: str) -> None:
        self.events.append(event)


def pack_expires_at(now: datetime, pack_expiry_days: int) -> str:
    clock = now if now.tzinfo else now.replace(tzinfo=UTC)
    expiry = clock.astimezone(UTC) + timedelta(days=int(pack_expiry_days))
    return expiry.isoformat(timespec="seconds").replace("+00:00", "Z")


def attach_exhausted(body: dict[str, Any], *, available: int, needed: int,
                     buy: str) -> dict[str, Any]:
    """Free-tier answer when a key cannot cover this call. Not an error."""
    out = dict(body)
    out["credits"] = {
        "exhausted": True,
        "available": available,
        "needed": needed,
        "unit": "credit",
        "message": (
            f"credits are exhausted ({available} available, {needed} needed "
            f"for this call). Buy a plan or pack at {buy}."
        ),
        "buy": buy,
    }
    return out


async def charge(
    *,
    config: Config,
    ledger: credits.Ledger,
    facilitator: Facilitator,
    get_header: Callable[[str], Any],
    holder: str | None,
    resource_url: str,
    envelope: dict[str, Any],
    produce: Callable[[], Awaitable[tuple[int, dict[str, Any]]]],
    trace: ChargeTrace | None = None,
    produce_unfunded: Callable[[], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
    units: int = 1,
    pack_expiry_days: int = 365,
    buy_url: str = "https://modelspec.dev/pricing",
    now: datetime | None = None,
    overage_cap: int = 0,
    on_overage: Callable[[int, str], Awaitable[None]] | None = None,
    env: Any = None,
    alert_ctx: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Verify and settle, then produce. Returns (status, body). Headers via http_headers.

    While x402 is disabled, a keyed request that cannot reserve `units`
    credits can use `produce_unfunded`. While x402 is enabled, every unfunded
    keyed request receives the pack offer needed to buy credits.
    """
    log = trace or ChargeTrace()
    weight = max(1, int(units))
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    clock = moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    async def _after_commit() -> None:
        if on_overage is not None:
            # The debit already saved its meter record. A prepaid request
            # also drains records left by earlier lost RPC replies.
            await on_overage(0, "")

    async def _unfunded(available: int) -> tuple[int, dict[str, Any]]:
        if holder and on_overage is not None:
            await on_overage(0, "")
        if not config.enabled and produce_unfunded is not None and holder:
            log.note("unfunded_free")
            status, body = await produce_unfunded()
            return status, attach_exhausted(
                body, available=available, needed=weight, buy=buy_url)
        log.note("unfunded")
        return HTTP_PAYMENT_REQUIRED, payment_required_body(
            config, envelope, resource_url,
            message="no prepaid credit remains; PAYMENT-SIGNATURE is required",
            offer_packs=bool(holder), units=weight)

    if not config.enabled:
        log.note("disabled")
        if not holder:
            return await produce()
        try:
            reserved = await ledger.reserve(
                holder, weight, now=clock, overage_cap=overage_cap)
        except credits.StoreNotConfigured:
            if produce_unfunded is not None:
                return await produce_unfunded()
            return await produce()
        if not reserved.ok:
            if produce_unfunded is not None:
                return await _unfunded(reserved.available)
            if on_overage is not None:
                await on_overage(0, "")
            return await produce()
        return await _produce_reserved(
            ledger, holder, reserved.reservation_id, produce, log, _after_commit)

    if not config.configured:
        log.note("misconfigured")
        return _error(envelope, HTTP_MISCONFIGURED, X402_NOT_CONFIGURED,
                      "x402 is enabled but payTo/price/network are not configured")

    try:
        payload = parse_payment(get_header)
    except (ValueError, json.JSONDecodeError) as exc:
        log.note("invalid_payment")
        return _error(envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT, str(exc))

    oneshot = False
    if payload is not None:
        status, body, oneshot = await _settle_and_credit(
            config, ledger, facilitator, payload, holder, resource_url, envelope, log,
            pack_expiry_days=pack_expiry_days, now=moment, units=weight,
            env=env, alert_ctx=alert_ctx)
        if status is not None:
            return status, body

    reservation_id: int | None = None
    reserved_holder: str | None = None
    try:
        if holder:
            try:
                reserved = await ledger.reserve(
                    holder, weight, now=clock, overage_cap=overage_cap)
            except credits.StoreNotConfigured:
                return _error(envelope, HTTP_STORE_UNAVAILABLE, CREDITS_STORE_NOT_CONFIGURED,
                              "x402 is enabled and the CREDITS Durable Object is not bound")
            if not reserved.ok:
                return await _unfunded(reserved.available)
            reservation_id = reserved.reservation_id
            reserved_holder = holder
            log.note("reserved")
        elif oneshot:
            log.note("oneshot")
        else:
            log.note("unfunded")
            return HTTP_PAYMENT_REQUIRED, payment_required_body(
                config, envelope, resource_url, offer_packs=False, units=weight)

        log.note("produce")
        status, body = await produce()
        if reservation_id is not None and reserved_holder is not None:
            # _finish_reserved owns the reservation from here, failures included.
            token, reservation_id = reservation_id, None
            return await _finish_reserved(
                ledger, reserved_holder, token, status, body, log, _after_commit)
        return status, body
    finally:
        if reservation_id is not None and reserved_holder is not None:
            try:
                await ledger.release(reserved_holder, reservation_id)
                log.note("release")
            except credits.StoreNotConfigured:
                pass


async def _produce_reserved(
    ledger: credits.Ledger,
    holder: str,
    reservation_id: int | None,
    produce: Callable[[], Awaitable[tuple[int, dict[str, Any]]]],
    log: ChargeTrace,
    after_commit: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, dict[str, Any]]:
    log.note("reserved")
    try:
        log.note("produce")
        status, body = await produce()
        if reservation_id is not None:
            token, reservation_id = reservation_id, None
            return await _finish_reserved(
                ledger, holder, token, status, body, log, after_commit)
        return status, body
    finally:
        if reservation_id is not None:
            try:
                await ledger.release(holder, reservation_id)
                log.note("release")
            except credits.StoreNotConfigured:
                pass


# MODEL-617: how many times a Worker asks the ledger about a commit whose
# reply was lost, before it stops asking.
COMMIT_CONFIRM_ATTEMPTS = 3


async def _confirm_commit(ledger: credits.Ledger, holder: str,
                          reservation_id: int) -> bool | None:
    """Settle a commit whose reply was lost. Every call here is idempotent.

    True: the debit is saved. False: nothing was drawn for this reservation.
    None: the ledger could not be asked.
    """
    for _ in range(COMMIT_CONFIRM_ATTEMPTS):
        try:
            state = await ledger.settlement(holder, reservation_id)
        except Exception as exc:
            telemetry.log_error(
                event="x402_settlement_confirm_failed",
                where="x402._confirm_commit.settlement",
                exc=exc,
                error_code="x402_settlement_confirm_failed",
            )
            continue
        if state == "committed":
            return True
        if state == "open":
            # The commit has not arrived. Commit again, then ask again: a
            # late first commit can win the race and make this one find
            # nothing, and the next pass then reads `committed`.
            try:
                if await ledger.commit(holder, reservation_id):
                    return True
            except Exception as exc:
                telemetry.log_error(
                    event="x402_settlement_retry_commit_failed",
                    where="x402._confirm_commit.retry_commit",
                    exc=exc,
                    error_code="x402_settlement_retry_commit_failed",
                )
            continue
        return False
    return None


async def _finish_reserved(
    ledger: credits.Ledger,
    holder: str,
    reservation_id: int,
    status: int,
    body: dict[str, Any],
    log: ChargeTrace,
    after_commit: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Draw the reservation for a delivered answer, or give it back.

    ToS 6.3: nothing is charged for a response the client never gets. Once
    a commit has been sent, this returns the answer, whatever its reply; it
    raises only when the ledger answers that the reservation is not there,
    so no debit stands (MODEL-617).
    """
    settled = False
    try:
        if not is_billable_success(status, body):
            await ledger.release(holder, reservation_id)
            settled = True
            log.note("release")
            return status, body
        try:
            committed: bool | None = bool(await ledger.commit(holder, reservation_id))
        except credits.StoreNotConfigured:
            raise
        except Exception as exc:
            log.note("commit_reply_lost")
            telemetry.log_error(
                event="x402_commit_reply_lost",
                where="x402._finish_reserved.commit",
                exc=exc,
                error_code="commit_reply_lost",
            )
            committed = await _confirm_commit(ledger, holder, reservation_id)
            if committed is not True:
                # Not confirmed: the ledger could not be asked, or it holds no
                # record (none, or one already pruned). Deliver the answer
                # anyway, so any debit is for a delivered result. The release
                # below gives back a reservation that was never drawn; after a
                # commit it finds nothing and changes nothing.
                outcome_tag = "commit_unconfirmed" if committed is None else "commit_not_drawn"
                log.note(outcome_tag)
                telemetry.log_dead_letter(
                    event=f"x402_{outcome_tag}",
                    where="x402._finish_reserved.confirm",
                    error_code=outcome_tag,
                )
                return status, body
        if not committed:
            raise RuntimeError("credit reservation could not be committed")
        settled = True
        log.note("commit")
        if after_commit is not None:
            try:
                await after_commit()
            except Exception as exc:
                # Usage reporting never takes back a paid answer: the debit
                # saved its meter record, and a later request reports it.
                telemetry.log_dead_letter(
                    event="x402_usage_report_failed",
                    where="x402._finish_reserved.after_commit",
                    exc=exc,
                    error_code="usage_report_failed",
                    detail="usage report after commit failed",
                )
        return status, body
    finally:
        if not settled:
            try:
                await ledger.release(holder, reservation_id)
                log.note("release")
            except Exception as exc:
                telemetry.log_dead_letter(
                    event="x402_reservation_release_failed",
                    where="x402._finish_reserved.release",
                    exc=exc,
                    error_code="reservation_release_failed",
                )


async def _settle_and_credit(
    config: Config,
    ledger: credits.Ledger,
    facilitator: Facilitator,
    payload: dict[str, Any],
    holder: str | None,
    resource_url: str,
    envelope: dict[str, Any],
    log: ChargeTrace,
    pack_expiry_days: int = 365,
    now: datetime | None = None,
    units: int = 1,
    env: Any = None,
    alert_ctx: Any = None,
) -> tuple[int | None, dict[str, Any], bool]:
    """Verify, settle, credit. Returns (status, body, oneshot). status set means stop."""
    problem = _check_payload(payload, config)
    if problem:
        log.note("front_run_rejected" if "payTo" in problem else "invalid_payment")
        return HTTP_BAD_REQUEST, _error(envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT, problem)[1], False

    pid = payment_id(payload)
    if pid == hashlib.sha256(b"|").hexdigest():
        return HTTP_BAD_REQUEST, _error(
            envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT,
            "payment payload has no nonce and signature")[1], False

    paid_atomic = int(str(_authorization(payload).get("value") or "0"))
    pack = next((row for row in config.packs if row.atomic == paid_atomic), None)
    bought_units = pack.credits if holder and pack is not None else _units_bought(
        payload, config.price_atomic)
    expected_oneshot = config.price_atomic * max(1, int(units))
    if holder and config.packs and pack is None:
        return HTTP_BAD_REQUEST, _error(
            envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT,
            "a keyed x402 payment must match one offered pack price")[1], False
    if holder is None and config.packs and paid_atomic != expected_oneshot:
        return HTTP_BAD_REQUEST, _error(
            envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT,
            "a keyless x402 payment must match this call's price")[1], False
    if bought_units < 1:
        return HTTP_BAD_REQUEST, _error(
            envelope, HTTP_BAD_REQUEST, INVALID_PAYMENT,
            "payment does not cover one result")[1], False

    try:
        if await ledger.seen(pid):
            log.note("replay")
            if holder is None:
                return HTTP_PAYMENT_REQUIRED, payment_required_body(
                    config, envelope, resource_url,
                    message="that payment has already been settled",
                    offer_packs=False, units=units), False
            return None, {}, False
    except credits.StoreNotConfigured:
        pass

    requirements = requirements_for(
        config, resource_url, pack.name if pack else "ModelSpec paid result",
        amount_atomic=paid_atomic, credits_bought=bought_units)

    log.note("verify")
    try:
        verified = await facilitator.verify(payload, requirements)
    except FacilitatorError as exc:
        return HTTP_MISCONFIGURED, _error(
            envelope, HTTP_MISCONFIGURED, X402_NOT_CONFIGURED, str(exc))[1], False
    if not verified.is_valid:
        log.note("verify_failed")
        return HTTP_PAYMENT_REQUIRED, payment_required_body(
            config, envelope, resource_url,
            message=f"payment verification failed: {verified.invalid_reason or 'invalid'}",
            code=PAYMENT_FAILED, offer_packs=bool(holder), units=units), False

    log.note("settle")
    try:
        settled = await facilitator.settle(payload, requirements)
    except FacilitatorError as exc:
        return HTTP_MISCONFIGURED, _error(
            envelope, HTTP_MISCONFIGURED, X402_NOT_CONFIGURED, str(exc))[1], False
    if not settled.success:
        log.note("settle_failed")
        return HTTP_PAYMENT_REQUIRED, payment_required_body(
            config, envelope, resource_url,
            message=f"payment settlement failed: {settled.error_reason or 'failed'}",
            code=PAYMENT_FAILED, offer_packs=bool(holder), units=units), False

    log.settlement = {
        "success": True,
        "transaction": settled.transaction,
        "network": settled.network or config.network,
        "payer": settled.payer or str(_authorization(payload).get("from") or ""),
    }

    credit_holder = holder or (
        "payer:" + _norm_addr(str(_authorization(payload).get("from") or "unknown")))
    expires_at = pack_expires_at(now or datetime.now(UTC), pack_expiry_days)
    try:
        if holder is None:
            # Credit and spend a one-shot payment in one ledger operation.
            result = await ledger.spend_paid(
                credit_holder, pid, bought_units, settled.transaction,
                expires_at=expires_at)
        else:
            result = await ledger.credit(
                credit_holder, pid, bought_units, settled.transaction,
                expires_at=expires_at, source="x402")
    except credits.StoreNotConfigured:
        # After settlement: the payer has paid, so a one-shot is still served.
        if holder is None:
            log.note("oneshot_unbound")
            return None, {}, True
        return HTTP_STORE_UNAVAILABLE, _error(
            envelope, HTTP_STORE_UNAVAILABLE, CREDITS_STORE_NOT_CONFIGURED,
            "settlement succeeded and the credit store is not bound")[1], False

    if not result.credited and result.reason == "conflict":
        log.note("replay")
        return HTTP_PAYMENT_REQUIRED, payment_required_body(
            config, envelope, resource_url,
            message="that payment has already been settled",
            offer_packs=bool(holder), units=units), False

    if result.credited:
        if pack is not None:
            product, amount = pack.name, pack.usd
        else:
            product = "paid result"
            amount = Decimal(paid_atomic) / (Decimal(10) ** USDC_DECIMALS)
        sale_alerts.notify_sale(
            env, alert_ctx, channel="x402", product=product,
            amount_usd=amount, ref=str(settled.transaction or ""))

    if holder is None:
        log.note("oneshot")
        return None, {}, True

    log.note("credit" if result.credited else "replay")
    return None, {}, False


def balance_body(envelope: dict[str, Any], balance: credits.Balance, *,
                 enabled: bool) -> dict[str, Any]:
    return {
        **envelope,
        "endpoint": "credits",
        "x402_enabled": enabled,
        "holder": balance.holder,
        "available": balance.available,
        "reserved": balance.reserved,
        "total": balance.total,
        "unit": "credit",
        "monthly": balance.monthly,
        "packs": balance.packs,
        "grants": [g.to_json() for g in balance.grants],
        "result": [],
    }


async def balance_query(*, config: Config, ledger: credits.Ledger,
                        api_key: str | None,
                        envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    holder = holder_from_key(api_key)
    if holder is None:
        return _error(envelope, HTTP_UNAUTHORIZED, MISSING_HOLDER,
                      "GET /v1/credits takes the API key whose balance you are asking for, "
                      "as Authorization: Bearer <key> or X-API-Key: <key>")
    try:
        bal = await ledger.balance(holder)
    except credits.StoreNotConfigured:
        if not config.enabled:
            return HTTP_OK, balance_body(envelope, credits.Balance(holder, 0, 0),
                                         enabled=False)
        return _error(envelope, HTTP_STORE_UNAVAILABLE, CREDITS_STORE_NOT_CONFIGURED,
                      "the CREDITS Durable Object is not bound")
    return HTTP_OK, balance_body(envelope, bal, enabled=config.enabled)


def resource_url(request_url: str, path: str, origin: str) -> str:
    parsed = urlparse(str(request_url))
    host = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else origin.rstrip("/")
    return host + path


def facilitator_from_env(env: Any, config: Config) -> Facilitator:
    injected = getattr(env, "X402_FACILITATOR", None)
    if injected is not None:
        return injected
    if not config.enabled:
        return StubFacilitator()

    sign = getattr(env, "CDP_SIGN", None)
    return CdpFacilitator(
        config.facilitator_url,
        post=worker_post,
        auth=auth_from_env(
            env,
            mainnet=config.mainnet,
            sign=sign if callable(sign) else None,
        ),
    )
