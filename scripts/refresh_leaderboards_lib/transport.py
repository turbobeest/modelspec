"""HTTP redirect/version exceptions, terms store, and projection reading builder."""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from decision.sources import CopyStore, fingerprint_bytes, require_source_url
from scripts import model_160_evidence as readers
from scripts.evidence_reread import load_terms as _load_register
from .models import BoardReading, _subject

class RedirectedRead(ValueError):
    """A board read ended on another address than the one it asked for (MODEL-493)."""

    def __init__(self, requested: str, final: str) -> None:
        super().__init__(f"redirected: declared {requested}, final {final}")
        self.requested = requested
        self.final = final


class BoardVersionMismatch(ValueError):
    """The board's own name is not the version the declaration expects (MODEL-493-F)."""

    def __init__(self, expected: str, found: str) -> None:
        super().__init__(f"board_version: expected {expected}, found {found}")
        self.expected = expected
        self.found = found


def _is_hf_cdn_host(final: str) -> bool:
    parts = urllib.parse.urlsplit(final)
    host = parts.hostname or ""
    return parts.scheme == "https" and (host == "hf.co" or host.endswith(".hf.co"))


_ARENA_PINNED = re.compile(
    r"^https://huggingface\.co/datasets/lmarena-ai/leaderboard-dataset/resolve/[0-9a-f]{40}/"
)


def accept_arena_cdn(requested: str, final: str) -> bool:
    """Declared exception 1. A commit-pinned Arena file on huggingface.co is
    served from a Hugging Face CDN host (``*.hf.co``, https only). That redirect
    resolves the file at the pinned commit; it does not change the board. An
    unpinned address names a moving branch, so it gets no exception."""
    return _ARENA_PINNED.match(requested) is not None and _is_hf_cdn_host(final)


#: Where the declared Scale SWE-bench Pro address ends (MODEL-493-B: the same
#: board, compared 2026-11-14).
SCALE_PRO_FINAL = "https://labs.scale.com/leaderboard/swe_bench_pro"


def accept_scale_pro_final(requested: str, final: str) -> bool:
    """Declared exception 2. Exactly one expected final address for one request."""
    return requested == readers.SCALE_URL and final == SCALE_PRO_FINAL


def _reason(exc: BaseException) -> str:
    """The failure text for a board read: a redirect is its own class."""
    if isinstance(exc, (RedirectedRead, BoardVersionMismatch)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def load_terms(root: Path) -> dict[str, str]:
    """The source-terms register: under ``$MODELSPEC_DATA_DIR`` first, else under ``root``.

    The private writer workflows keep the data checkout there; the register is private
    data, tracked in the data repository. ``{}`` when neither holds one.
    """
    data = os.environ.get("MODELSPEC_DATA_DIR", "").strip()
    for base in ([Path(data)] if data else []) + [root]:
        terms = _load_register(base)
        if terms:
            return terms
    return {}


class TermsStore(CopyStore):
    """A copy store that keeps nothing from a host the terms register holds back (S7).

    A page from a ``cite-only`` or ``forbids`` host is fingerprinted and dropped: ``put``
    returns the sha256 ref and writes no file, whatever the engine's public cite-only
    list says. Other hosts go to the store as before.
    """

    def __init__(self, root: Path | str | None, terms: Mapping[str, str]) -> None:
        super().__init__(root, terms=terms if terms else None)
        self.terms = dict(terms)

    def is_cite_only(self, url: str) -> bool:
        from scripts.evidence_reread import host_class

        return host_class(url, self.terms) in ("cite-only", "forbids")

    def put(self, body: bytes, *, source_url: str, retrieved_at: datetime | None = None,
            resolved_urls: Iterable[str] = (), **kwargs: Any) -> str:
        if self.is_cite_only(source_url):
            # The citation record and the hash, never the bytes: the same call
            # ``CopyStore.put`` makes for a cite-only origin.
            source_url = require_source_url(source_url)
            ref = fingerprint_bytes(body)
            self.record_citation(ref, source_url=source_url, retrieved_at=retrieved_at,
                                 resolved_urls=tuple(resolved_urls))
            return ref
        return super().put(body, source_url=source_url, retrieved_at=retrieved_at,
                           resolved_urls=resolved_urls, **kwargs)


def read_in_memory(url: str, terms: Mapping[str, str], *, request: Callable | None = None) -> bytes:
    """Read a cite-only board in memory: one request, redirects off, nothing written.

    A redirect is not followed and its target is never requested; the board waits for
    the next run. Nothing from the page is kept: the caller holds the bytes in memory
    and records only their sha256.
    """
    from scripts import evidence_reread

    if not terms:
        raise ValueError("the source-terms register is absent or empty; a cite-only read needs it")
    if evidence_reread.host_class(url, dict(terms)) == "unclassed":
        raise ValueError(f"cite-only read deferred: {evidence_reread.host_of(url) or '?'} "
                         "is not in the terms register")
    try:
        status, location, body = (request or evidence_reread.request_once)(url)
    except Exception as exc:  # a network failure is not evidence that the page is gone
        raise ValueError(f"cite-only read deferred ({type(exc).__name__})") from exc
    if 300 <= status < 400:
        raise ValueError(f"cite-only read deferred (redirect to {location or '?'}; not followed)")
    if status != 200:
        raise ValueError(f"cite-only read deferred (HTTP {status})")
    if len(body) > evidence_reread.MAX_BODY_BYTES:
        raise ValueError("cite-only read deferred (body over the size limit)")
    return body


def _held_back(url: str, terms: Mapping[str, str]) -> bool:
    """True for a host the terms register marks ``cite-only`` or ``forbids``."""
    from scripts.evidence_reread import host_class

    return host_class(url, dict(terms)) in ("cite-only", "forbids")


#: Boards whose projector puts the value key on every listed row and an explicit
#: None where the source lists the model with no measured value. Only these may
#: mark a row ``not_published_since``. MathArena's projector emits None for an
#: empty cell and for a cell the site estimated (``data-predicted``), so the
#: key means "listed without a measured value", not only "blank".
UNPUBLISHED_CELL_BOARDS = frozenset({
    "matharena", "matharena:brokenarxiv", "matharena:arxivmath",
})


def _reading_from_projection(
    *, key: str, source_id: str, benchmarks: Iterable[str], source_url: str,
    projected: bytes, observed_at: str, value_field: str, store: CopyStore,
    fraction: bool = False, card_urls: Iterable[str] = (),
    row_template: Mapping[str, str] | None = None,
    effort_basis: str | None = None,
    page_ref: str | None = None, cite_only: bool = False, raw_ref: str | None = None,
) -> BoardReading:
    payload = json.loads(projected)
    if not cite_only and getattr(store, "is_cite_only", lambda _url: False)(source_url):
        # The board's host is held back by the terms: cite it, keep no copy (S7). The
        # snapshot ref is the sha256 of the page bytes, as for a generic cite-only read.
        if raw_ref is None:
            raise ValueError(f"{key}: a held-back board needs the page's own hash")
        cite_only, page_ref = True, raw_ref
    declared = key in UNPUBLISHED_CELL_BOARDS
    # ``document`` drops a None, so a declared projector's empty cell arrives with
    # no value key. The board declares that a named row without one is listed with
    # no measured value, and the key is put back here, where the declaration is.
    rows = tuple(
        {**(
            {value_field: None} if declared and value_field not in row and _subject(row) else {}
        ), **row, "observed_at": observed_at}
        for row in payload["rows"]
    )
    return BoardReading(
        key, source_id, frozenset(benchmarks), source_url, observed_at, rows,
        value_field, fraction,
        page_ref if cite_only else store.put(projected, source_url=source_url),
        frozenset(card_urls), row_template, effort_basis, key in UNPUBLISHED_CELL_BOARDS,
        cite_only,
    )
