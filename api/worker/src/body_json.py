"""Parse a request body as JSON, with every malformed body a `ValueError`.

Every route that reads a JSON request body goes through `loads`, so callers
need only the one `except ValueError` they already have to answer with their
documented 400.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: Deepest array or object nesting a request body may use. No request this
#: service accepts comes near it.
MAX_DEPTH = 64

_TOKENS = re.compile(r'"(?:[^"\\]|\\.)*"|[\[\]{}]')


def _too_deep(text: str, limit: int) -> bool:
    depth = 0
    for match in _TOKENS.finditer(text):
        token = match.group()
        if token in "[{":
            depth += 1
            if depth > limit:
                return True
        elif token in "]}":
            depth -= 1
    return False


def loads(text: str) -> Any:
    """`json.loads`, raising only `ValueError` for a body it cannot accept."""
    if _too_deep(text, MAX_DEPTH):
        raise ValueError(f"nesting deeper than {MAX_DEPTH} levels")
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError(f"nesting deeper than {MAX_DEPTH} levels") from None
