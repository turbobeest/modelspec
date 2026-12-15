#!/usr/bin/env python3
"""Issue a live ModelSpec API key through the Worker's operator route.

The route writes the authoritative key state (the ledger Durable Object) and
the ACCESS KV cache. `--put` needs the operator secret in OPERATOR_KEY_SECRET.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from api_key_operator import (  # noqa: E402
    DEFAULT_API_BASE,
    OPERATOR_SECRET_ENV,
    WORKER_SRC,
    OperatorKeyError,
    key_state_url,
    operator_secret,
    post_key_state,
)

if str(WORKER_SRC) not in sys.path:
    sys.path.insert(0, str(WORKER_SRC))

import access_config  # noqa: E402
import access_keys  # noqa: E402


@dataclass(frozen=True)
class IssuedKey:
    """The one-time secret and the non-secret record derived from it."""

    secret: str
    fingerprint: str
    name: str
    value: str
    created_at: str


def build_key(
    *,
    owner: str,
    label: str = "",
    tier: str = "free",
    secret: str | None = None,
    now: datetime | None = None,
) -> IssuedKey:
    """Build the same secret and record that `access_keys.issue` stores."""
    policy = access_config.load_policy()
    policy.tier(tier)
    key = secret or access_keys.mint(policy)
    created_at = (now or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    record = access_keys.KeyRecord(
        key_id=access_keys.key_id(key),
        tier=tier,
        owner=owner,
        created_at=created_at,
        active=True,
        label=label,
    )
    return IssuedKey(
        secret=key,
        fingerprint=access_keys.fingerprint(key),
        name=access_keys.storage_name(key),
        value=json.dumps(record.to_json()),
        created_at=created_at,
    )


def issue_payload(issued: IssuedKey) -> dict[str, object]:
    """The operator-route body: the fingerprint and the non-secret record."""
    return {
        "action": "issue",
        "fingerprint": issued.fingerprint,
        "record": json.loads(issued.value),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True, help="operator label for the key owner")
    parser.add_argument("--label", default="", help="optional purpose shown in the key record")
    parser.add_argument("--tier", default="free", help="tier from api/worker/tiers.json")
    parser.add_argument(
        "--api-base", default=DEFAULT_API_BASE, help="Worker origin that serves the operator route"
    )
    parser.add_argument(
        "--put",
        action="store_true",
        help=f"store the key through the Worker's operator route (needs {OPERATOR_SECRET_ENV})",
    )
    args = parser.parse_args(argv)

    try:
        url = key_state_url(args.api_base)
        # Read the secret before a key is shown, so a key is never printed
        # for a write that cannot happen.
        secret = operator_secret() if args.put else None
        issued = build_key(owner=args.owner, label=args.label, tier=args.tier)
    except (access_config.PolicyError, OperatorKeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"API key: {issued.secret}")
    print("Store it in 1Password now. This key will not be shown again.")
    print(f"Fingerprint: {issued.fingerprint}")
    print(f"Key record: {issued.value}")
    print(f"Operator route: POST {url}")

    if secret is None:
        print("Not stored. Re-run with --put to store a new key.")
        return 0
    try:
        answer = post_key_state(issue_payload(issued), api_base=args.api_base, secret=secret)
    except OperatorKeyError as exc:
        print(f"error: the key may not be stored: {exc}", file=sys.stderr)
        print(
            "If the request may have reached the Worker, revoke this fingerprint with "
            "scripts/revoke_api_key.py before issuing another key.",
            file=sys.stderr,
        )
        return 1
    if answer.get("cache_written") is False:
        print(f"Stored API key {issued.fingerprint[:12]} in the ledger key state; "
              "the ACCESS cache was not written. The Worker serves the key from the ledger.")
    else:
        print(f"Stored API key {issued.fingerprint[:12]} in the ledger key state and ACCESS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
