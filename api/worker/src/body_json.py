"""Read and parse a request body, with every failure a value the caller answers.

Routes read a request body through `read_text`, which gives `None` when the
runtime cannot read it, so each route answers with its documented error
instead of raising. Routes parse a JSON body through `loads`, so callers need
only the one `except ValueError` they already have to answer with their
documented 400.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: Deepest array or object nesting a request body may use. No request this
#: service accepts comes near it.
MAX_DEPTH = 64

_SPECIAL = re.compile(r'[\[\]{}"\\]')


def _too_deep(text: str, limit: int) -> bool:
    """One linear pass over the structural characters, outside strings."""
    if text.count("[") + text.count("{") <= limit:
        return False
    depth = 0
    in_string = False
    skip = -1
    for match in _SPECIAL.finditer(text):
        at = match.start()
        if at == skip:
            continue
        char = match.group()
        if in_string:
            if char == "\\":
                skip = at + 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                return True
        elif char in "]}":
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


async def read_text(request: Any) -> str | None:
    """The request body as text, or `None` when the runtime cannot read it."""
    try:
        return await request.text()
    except Exception:
        return None
