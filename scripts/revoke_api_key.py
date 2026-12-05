#!/usr/bin/env python3
"""Revoke a ModelSpec API key by its SHA-256 fingerprint.

The Worker's operator route marks the key revoked in the authoritative key
state (the ledger Durable Object) and then in the ACCESS KV cache. `--put`
needs the operator secret in OPERATOR_KEY_SECRET.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from api_key_operator import (  # noqa: E402
    DEFAULT_API_BASE,
    OPERATOR_SECRET_ENV,
    OperatorKeyError,
    key_state_url,
    operator_secret,
    post_key_state,
)

_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def revoke_payload(fingerprint: str) -> dict[str, str]:
    """The operator-route body for a revocation."""
    return {"action": "revoke", "fingerprint": fingerprint}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "fingerprint", help="full SHA-256 fingerprint printed when the key was issued"
    )
    parser.add_argument(
        "--api-base", default=DEFAULT_API_BASE, help="Worker origin that serves the operator route"
    )
    parser.add_argument(
        "--put",
        action="store_true",
        help=f"revoke through the Worker's operator route (needs {OPERATOR_SECRET_ENV})",
    )
    args = parser.parse_args(argv)

    if _FINGERPRINT.fullmatch(args.fingerprint) is None:
        print(
            "error: fingerprint must contain 64 lowercase hexadecimal characters",
            file=sys.stderr,
        )
        return 2
    try:
        url = key_state_url(args.api_base)
        secret = operator_secret() if args.put else None
    except OperatorKeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if secret is None:
        print(f"Operator route: POST {url}")
        print("Re-run this script with --put to revoke the key.")
        return 0

    try:
        post_key_state(revoke_payload(args.fingerprint), api_base=args.api_base, secret=secret)
    except OperatorKeyError as exc:
        print(f"error: the key was not fully revoked: {exc}", file=sys.stderr)
        print("Run the same command again; revocation is safe to repeat.", file=sys.stderr)
        return 1

    print(f"Revoked API key {args.fingerprint[:12]} in the ledger key state and ACCESS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
