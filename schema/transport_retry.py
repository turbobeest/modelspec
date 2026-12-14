"""Bounded retry for deploy smokes and probes, for transport errors only (MODEL-597)."""
from __future__ import annotations

import http.client
import ssl
import time
import urllib.error
from typing import Callable, TypeVar

T = TypeVar("T")

TRIES = 3
BACKOFF = (3.0, 6.0)
BUDGET = 150.0
RUN_RETRIES = 3
_run = {"retries": 0}


def _chain(error: BaseException):
    """The error and every error it wraps (URLError.reason, cause, context)."""
    seen: set[int] = set()
    stack = [error]
    while stack:
        current = stack.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        stack += [current.__cause__, current.__context__,
                  getattr(current, "reason", None)]


def response_arrived(error: BaseException) -> bool:
    """True when the traceback shows a status line was read, or a redirect followed."""
    for link in _chain(error):
        if isinstance(link, (urllib.error.HTTPError, http.client.HTTPException)) and not (
                isinstance(link, http.client.RemoteDisconnected)):
            return True
        tb = link.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            module = frame.f_globals.get("__name__")
            name = frame.f_code.co_name
            if module == "http.client" and name == "begin" and "status" in frame.f_locals:
                return True
            if module == "urllib.request" and (name.startswith("http_error_")
                                               or name == "redirect_request"):
                return True
            tb = tb.tb_next
    return False


def is_transport_error(error: BaseException) -> bool:
    """True when the request ended without any HTTP response."""
    if response_arrived(error):
        return False
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError,
                              ssl.SSLError, http.client.RemoteDisconnected))


def open_with_retry(open_request: Callable[[], T], label: str, *,
                    tries: int = TRIES, backoff: tuple[float, ...] = BACKOFF,
                    budget: float = BUDGET,
                    sleep: Callable[[float], None] | None = None,
                    clock: Callable[[], float] | None = None,
                    log: Callable[[str], None] = print) -> T:
    """Call `open_request` until it returns, retrying transport errors only."""
    clock = clock or time.monotonic
    started = clock()
    attempt = 1
    while True:
        try:
            return open_request()
        except Exception as error:
            transport = is_transport_error(error)
            delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0.0
            if (not transport or attempt >= tries or clock() - started + delay > budget
                    or _run["retries"] >= RUN_RETRIES):
                if transport and attempt > 1:
                    log(f"transport retry: {label} still failing after {attempt} tries "
                        f"(category={type(error).__name__})")
                raise
            log(f"::warning::transport retry {attempt}/{tries - 1}: {label} got no HTTP "
                f"response (category={type(error).__name__}); trying again in {delay:g}s")
            _run["retries"] += 1
            (sleep or time.sleep)(delay)
            attempt += 1
            if clock() - started > budget:
                raise
