"""Structured single-line JSON telemetry for the ModelSpec Cloudflare Worker.

Zero external dependencies (Python standard library only). Emits compact
single-line JSON records through the ``modelspec.worker`` logger (and stderr)
without ever logging raw API keys, bearer tokens, customer IDs, emails,
Stripe secrets, Turnstile/visit tokens, or private card contents.

Every public helper is fail-safe: a telemetry failure can never raise into or
break a Worker HTTP response.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

LOGGER_NAME = "modelspec.worker"
MAX_DETAIL_CHARS = 160
MAX_FIELD_CHARS = 128

_CF_RAY: contextvars.ContextVar[str | None] = contextvars.ContextVar("telemetry_cf_ray", default=None)
_ROUTE: contextvars.ContextVar[str | None] = contextvars.ContextVar("telemetry_route", default=None)
_METHOD: contextvars.ContextVar[str | None] = contextvars.ContextVar("telemetry_method", default=None)

_SAFE_CODE_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_SAFE_CF_RAY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_CONTROL_WS_RE = re.compile(r"[\r\n\t]+")

# Defense-in-depth scrubbers applied to every free-form detail string so that
# accidental upstream error messages cannot leak credentials, PII, or cards.
_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Authorization headers / bearer or basic tokens.
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}"),
    # Explicit key/token/secret/password/customer/card key-value pairs
    # (quoted or unquoted mapping keys, quoted or unquoted values).
    re.compile(
        r"(?i)(?:['\"])?\b(?:api[_-]?key|access[_-]?token|visit[_-]?token|token|"
        r"turnstile|secret|password|passwd|authorization|x-api-key|x-payment|"
        r"x-modelspec-visit-token|x-modelspec-turnstile|stripe-signature|"
        r"cookie|set-cookie|customer[_-]?id|client[_-]?secret|cvc|cvv|"
        r"card[_-]?number|number|pan|ssn)\b(?:['\"])?"
        r"\s*[:=]\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;}\"\']+)"
    ),
    # ModelSpec live/test keys and Stripe / billing / feedback identifiers.
    re.compile(r"\b(?:live|test)_[A-Za-z0-9_-]{4,}\b"),
    re.compile(
        r"\b(?:sk|rk|pk|whsec|cus|sub|cs|pi|ch|pm|in|seti|si|src|tok|fbr)_"
        r"(?:live_|test_)?[A-Za-z0-9_-]{4,}\b"
    ),
    # JSON Web Tokens (three base64url segments starting with eyJ).
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?\b"),
    # Email addresses.
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    # IPv4 addresses.
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    # Payment card-like digit sequences (13 to 19 digits, optionally spaced/hyphenated).
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
    # Long opaque hex tokens (32+ chars) that are not safe paths.
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
)


class _SafeStderrHandler(logging.StreamHandler):
    """Write formatted records to stderr without ever raising into Worker requests.

    Uses ``sys.__stderr__`` (falling back to ``sys.stderr``) so in-process CLI
    runners that swap ``sys.stderr`` do not mix Worker logs with CLI stderr,
    while Cloudflare Workers stderr and Python ``logging`` always receive logs.
    """

    def __init__(self) -> None:
        stream = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr
        super().__init__(stream)

    def flush(self) -> None:
        try:
            super().flush()
        except Exception:
            return None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.stream is None:
                return
            self.stream.write(self.format(record) + "\n")
            flush = getattr(self.stream, "flush", None)
            if callable(flush):
                flush()
        except Exception:
            return None


def _configure_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = True
    if not any(isinstance(h, _SafeStderrHandler) for h in logger.handlers):
        handler = _SafeStderrHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger


LOGGER = _configure_logger()


def _clean_single_line(value: Any, *, max_len: int) -> str | None:
    if value is None:
        return None
    try:
        text = str(value)
        text = _CONTROL_WS_RE.sub(" ", text).strip()
        if not text:
            return None
        for pattern in _REDACT_PATTERNS:
            text = pattern.sub("[REDACTED]", text)
        if len(text) > max_len:
            text = text[:max_len]
        return text
    except Exception:
        return None


def _clean_cf_ray(value: Any) -> str | None:
    if value is None:
        return None
    try:
        text = _CONTROL_WS_RE.sub(" ", str(value)).strip()
        if not text or not _SAFE_CF_RAY_RE.fullmatch(text):
            return None
        return text
    except Exception:
        return None


def _safe_exc_type(exc: Any) -> str | None:
    """Safely derive an exception class name without ever raising."""
    if exc is None:
        return None
    try:
        cls = type(exc)
        name = getattr(cls, "__name__", None)
        return sanitize_code(name) if isinstance(name, str) else None
    except Exception:
        return None


def sanitize_detail(value: Any, *, max_len: int = MAX_DETAIL_CHARS) -> str | None:
    """Return a single-line, secret-scrubbed, length-bounded detail string. Never raises."""
    try:
        return _clean_single_line(value, max_len=int(max_len))
    except Exception:
        return None


def sanitize_code(value: Any) -> str | None:
    """Return a safe short identifier code, or ``None`` if unsafe/empty. Never raises."""
    try:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        if not stripped or not _SAFE_CODE_RE.fullmatch(stripped):
            return None
        return stripped
    except Exception:
        return None


def cf_ray_from(request: Any) -> str | None:
    """Extract the Cloudflare ``CF-Ray`` header from a request, or ``None``. Never raises."""
    try:
        headers = getattr(request, "headers", None)
        if headers is None:
            return None
        raw = headers.get("cf-ray") or headers.get("CF-Ray")
        return _clean_cf_ray(raw)
    except Exception:
        return None


def monotonic_ms() -> float:
    """Return a monotonic clock reading in milliseconds."""
    try:
        return time.monotonic() * 1000.0
    except Exception:
        return 0.0


def elapsed_ms(started_ms: float) -> float:
    """Return elapsed milliseconds rounded to 2 decimal places."""
    try:
        delta = (time.monotonic() * 1000.0) - float(started_ms)
        return round(max(0.0, delta), 2)
    except Exception:
        return 0.0


def infer_auth_mode(request: Any, *, path: str = "", response_headers: dict[str, str] | None = None) -> str:
    """Classify the request's authentication mechanism without inspecting or logging secrets."""
    try:
        headers = getattr(request, "headers", None)
        if headers is None:
            return "anonymous"

        def _get(name: str) -> str:
            value = headers.get(name)
            return value.strip() if isinstance(value, str) else ""

        if path == "/v1/billing/stripe-webhook" or _get("stripe-signature") or _get("Stripe-Signature"):
            return "stripe_webhook"
        if path == "/internal/keys/state":
            return "operator"
        if path == "/v1/signals" and _get("x-modelspec-signature"):
            return "hmac_signature"

        auth = _get("authorization") or _get("Authorization")
        x_api_key = _get("x-api-key") or _get("X-API-Key")
        presented_key = ""
        if x_api_key:
            presented_key = x_api_key
        elif auth.lower().startswith("bearer "):
            presented_key = auth[7:].strip()

        if presented_key.startswith("test_"):
            return "sandbox"
        if path.startswith("/v1/signals/") and presented_key:
            return "signals_key"

        has_x402 = bool(
            _get("x-payment")
            or _get("X-Payment")
            or _get("payment-signature")
            or _get("PAYMENT-SIGNATURE")
            or (
                response_headers
                and any(
                    k.lower() in ("x-payment-response", "payment-response")
                    for k in response_headers
                )
            )
        )
        if has_x402:
            return "x402"
        if presented_key:
            return "api_key"
        if _get("x-modelspec-visit-token") or _get("X-ModelSpec-Visit-Token"):
            return "visit_token"
        if (
            _get("x-modelspec-turnstile")
            or _get("X-ModelSpec-Turnstile")
            or _get("x-modelspec-intent")
            or _get("X-ModelSpec-Intent")
        ):
            return "human_gate"
        return "anonymous"
    except Exception:
        return "anonymous"


def extract_error_code(status: int, body: Any) -> str | None:
    """Extract only a safe ``error.code`` identifier from an error JSON body. Never raises."""
    try:
        if not isinstance(status, int) or status < 400 or body is None:
            return None
        if isinstance(body, bytes):
            if len(body) > 65_536:
                return None
            raw = body.decode("utf-8", errors="ignore")
        elif isinstance(body, str):
            if len(body) > 65_536:
                return None
            raw = body
        else:
            return None
        if not raw or not raw.lstrip().startswith("{"):
            return None
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None
        err = parsed.get("error")
        if isinstance(err, dict):
            return sanitize_code(err.get("code"))
        if isinstance(err, str):
            return sanitize_code(err)
        return None
    except Exception:
        return None


@contextmanager
def request_context(*, cf_ray: str | None = None, route: str | None = None,
                    method: str | None = None) -> Iterator[None]:
    """Bind request correlation fields for downstream ``log_error`` calls.

    Context setup and teardown are fail-safe so telemetry never breaks a request.
    """
    t_ray = t_route = t_method = None
    try:
        t_ray = _CF_RAY.set(_clean_cf_ray(cf_ray))
        t_route = _ROUTE.set(_clean_single_line(route, max_len=MAX_FIELD_CHARS))
        t_method = _METHOD.set(_clean_single_line(method, max_len=16))
    except Exception:
        t_ray = t_route = t_method = None
    try:
        yield
    finally:
        try:
            if t_ray is not None:
                _CF_RAY.reset(t_ray)
            if t_route is not None:
                _ROUTE.reset(t_route)
            if t_method is not None:
                _METHOD.reset(t_method)
        except Exception:
            return None


def emit(
    *,
    event: str,
    level: str = "info",
    cf_ray: str | None = None,
    route: str | None = None,
    method: str | None = None,
    status: int | None = None,
    latency_ms: float | None = None,
    auth_mode: str | None = None,
    error_code: str | None = None,
    where: str | None = None,
    exc_type: str | None = None,
    detail: Any = None,
) -> str | None:
    """Emit one structured single-line JSON log record. Never raises."""
    try:
        record: dict[str, Any] = {
            "event": _clean_single_line(event, max_len=64) or "worker_event",
            "level": level if level in ("info", "warning", "error") else "info",
            "cf_ray": _clean_cf_ray(cf_ray) if cf_ray is not None else _CF_RAY.get(),
            "route": _clean_single_line(route, max_len=MAX_FIELD_CHARS) if route is not None else _ROUTE.get(),
            "method": _clean_single_line(method, max_len=16) if method is not None else _METHOD.get(),
            "status": int(status) if isinstance(status, int) and not isinstance(status, bool) else None,
            "latency_ms": round(float(latency_ms), 2) if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool) else None,
            "auth_mode": sanitize_code(auth_mode) if auth_mode is not None else None,
            "error_code": sanitize_code(error_code) if error_code is not None else None,
        }
        clean_where = _clean_single_line(where, max_len=96)
        if clean_where is not None:
            record["where"] = clean_where
        clean_exc_type = sanitize_code(exc_type)
        if clean_exc_type is not None:
            record["exc_type"] = clean_exc_type
        clean_detail = sanitize_detail(detail)
        if clean_detail is not None:
            record["detail"] = clean_detail

        line = json.dumps(record, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
        if record["level"] == "error":
            LOGGER.error("%s", line)
        elif record["level"] == "warning":
            LOGGER.warning("%s", line)
        else:
            LOGGER.info("%s", line)
        return line
    except Exception:
        return None


def log_request(
    *,
    cf_ray: str | None,
    route: str,
    method: str,
    status: int,
    latency_ms: float,
    auth_mode: str,
    error_code: str | None = None,
) -> str | None:
    """Emit a single-line structured JSON access/completion log for a Worker request. Never raises."""
    try:
        level = "error" if (isinstance(status, int) and status >= 500) else "info"
        return emit(
            event="request",
            level=level,
            cf_ray=cf_ray,
            route=route,
            method=method,
            status=status,
            latency_ms=latency_ms,
            auth_mode=auth_mode,
            error_code=error_code,
        )
    except Exception:
        return None


def log_error(
    *,
    event: str = "worker_error",
    where: str | None = None,
    exc: BaseException | None = None,
    error_code: str | None = None,
    detail: Any = None,
    cf_ray: str | None = None,
    route: str | None = None,
    method: str | None = None,
    status: int | None = None,
    auth_mode: str | None = None,
) -> str | None:
    """Emit a structured JSON error log without leaking sensitive values. Never raises."""
    try:
        return emit(
            event=event,
            level="error",
            cf_ray=cf_ray,
            route=route,
            method=method,
            status=status,
            auth_mode=auth_mode,
            error_code=error_code,
            where=where,
            exc_type=_safe_exc_type(exc),
            detail=detail,
        )
    except Exception:
        return None


def log_dead_letter(
    *,
    event: str = "dead_letter",
    where: str | None = None,
    exc: BaseException | None = None,
    error_code: str | None = None,
    detail: Any = None,
    cf_ray: str | None = None,
    route: str | None = None,
    method: str | None = None,
) -> str | None:
    """Emit a structured JSON dead-letter event for failed background/settlement work. Never raises."""
    try:
        return emit(
            event=event,
            level="error",
            cf_ray=cf_ray,
            route=route,
            method=method,
            error_code=error_code or "dead_letter",
            where=where,
            exc_type=_safe_exc_type(exc),
            detail=detail,
        )
    except Exception:
        return None
