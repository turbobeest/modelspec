"""Shared operator commands for API-key records.

Issuing and revoking a key goes through the Worker's operator route
(`POST /internal/keys/state`, MODEL-627), which writes the authoritative key
state in the ledger Durable Object first and the ACCESS KV cache second. The
route needs the operator secret, read here from the environment variable named
by `OPERATOR_SECRET_ENV` (load it from 1Password at the point of use). The
secret is never printed.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_ROOT = REPO_ROOT / "api" / "worker"
WORKER_SRC = WORKER_ROOT / "src"
DEFAULT_WRANGLER_CONFIG = WORKER_ROOT / "wrangler.jsonc"
ACCESS_BINDING = "ACCESS"
DEFAULT_API_BASE = "https://api.modelspec.dev"
#: Same name as the Worker secret the route checks.
OPERATOR_SECRET_ENV = "OPERATOR_KEY_SECRET"
KEY_STATE_PATH = "/internal/keys/state"
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ERROR_CODE = re.compile(r"[a-z_]{1,64}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the bearer secret elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class OperatorKeyError(ValueError):
    """The operator command cannot safely construct the requested operation."""


def _without_json_comments(text: str) -> str:
    """Remove JSONC line comments without changing strings that contain `//`."""
    output: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            newline = text.find("\n", index + 2)
            if newline == -1:
                break
            output.append("\n")
            index = newline + 1
            continue
        output.append(char)
        index += 1
    return "".join(output)


def access_binding(config: Path = DEFAULT_WRANGLER_CONFIG) -> str:
    """Return the Worker's API-key KV binding from its Wrangler config."""
    try:
        decoded: Any = json.loads(_without_json_comments(config.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise OperatorKeyError(f"cannot read Wrangler config {config}: {exc}") from None
    namespaces = decoded.get("kv_namespaces") if isinstance(decoded, dict) else None
    if not isinstance(namespaces, list):
        raise OperatorKeyError(f"Wrangler config {config} has no kv_namespaces list")
    bindings = [
        row.get("binding")
        for row in namespaces
        if isinstance(row, dict) and row.get("binding") == ACCESS_BINDING and row.get("id")
    ]
    if bindings != [ACCESS_BINDING]:
        raise OperatorKeyError(
            f"Wrangler config {config} must contain one {ACCESS_BINDING} KV binding with an id"
        )
    return ACCESS_BINDING


def wrangler_target(config: Path = DEFAULT_WRANGLER_CONFIG) -> list[str]:
    """Arguments that target the deployed API-key namespace."""
    return ["--binding", access_binding(config), "--remote", "--config", str(config)]


def operator_secret(environ: Mapping[str, str] | None = None) -> str:
    """The operator secret from the environment. Never printed."""
    value = (os.environ if environ is None else environ).get(OPERATOR_SECRET_ENV, "").strip()
    if not value:
        raise OperatorKeyError(
            f"{OPERATOR_SECRET_ENV} is not set; load it from 1Password for this command"
        )
    return value


def key_state_url(api_base: str) -> str:
    """The operator route on `api_base`. HTTPS only, except on this machine."""
    parsed = urlparse(api_base)
    local = parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS
    if not parsed.hostname or (parsed.scheme != "https" and not local):
        raise OperatorKeyError(f"--api-base must be an https:// origin, not {api_base!r}")
    return api_base.rstrip("/") + KEY_STATE_PATH


def post_key_state(
    payload: dict[str, Any],
    *,
    api_base: str,
    secret: str,
    opener: Callable[..., Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """POST one issue or revoke to the operator route; the decoded answer.

    Any answer but 200 raises `OperatorKeyError` naming the status and the
    route's error code. The secret is sent only in the Authorization header,
    and a redirect is refused rather than followed.
    """
    request = urllib.request.Request(
        key_state_url(api_base),
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "authorization": f"Bearer {secret}",
            "content-type": "application/json",
            "user-agent": "modelspec-operator-scripts",
        },
    )
    send = opener or urllib.request.build_opener(_NoRedirect).open
    try:
        with send(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        text = exc.read().decode("utf-8", "replace") if exc.fp is not None else ""
    except (OSError, ValueError) as exc:
        reason = str(exc).replace(secret, "[redacted]") if secret else str(exc)
        raise OperatorKeyError(f"the key-state route could not be reached: {reason}") from None
    try:
        body = json.loads(text) if text else {}
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if status != 200:
        # Only the status and a well-formed error code are shown: the answer's
        # free text is never printed, so nothing it echoes reaches a log.
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = error.get("code")
        shown = code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else "unknown"
        raise OperatorKeyError(f"key-state route answered {status} {shown}")
    # A 200 counts only when it confirms this action on this key.
    action = payload.get("action")
    confirmed = {"issue": "issued", "revoke": "revoked"}.get(str(action))
    fingerprint = str(payload.get("fingerprint") or "")
    if (
        confirmed is None
        or body.get(confirmed) is not True
        or body.get("key_id") != fingerprint[:12]
        or len(fingerprint) != 64
        or ("cache_written" in body and not isinstance(body["cache_written"], bool))
    ):
        raise OperatorKeyError(
            f"key-state route answered 200 without confirming the {action or 'request'}"
        )
    return body
