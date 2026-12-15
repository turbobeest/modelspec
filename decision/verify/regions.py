"""Region lookup protocol and retained-copy region storage."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from decision.model import SourceRef
from decision.normalise import (
    Document,
    Locator,
    NORMALISERS,
    RuleSet,
    UnsupportedContentError,
    normalise_document,
    select_region,
)
from decision.retention import cite_only_status, record_origin_status
from decision.sources import CopyStore, Source
from .models import Claim, Reading

# --- regions -------------------------------------------------------------------------------------


class Regions(Protocol):
    def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
        """The cited region's text in that retained copy, or ``None`` when unreachable."""


class StoredRegions:
    """Regions read from retained copies in a ``CopyStore``.

    The copy is normalised with its source's rules but with volatile text (dates,
    times) kept: a date the verifier must compare is not boilerplate here.
    """

    def __init__(self, store: CopyStore, sources: Mapping[str, Source], *,
                 cache_documents: bool = False,
                 skip_absent_copies: bool = False,
                 data_root: Path | None = None) -> None:
        self.store = store
        self.sources = sources
        self.skip_absent_copies = skip_absent_copies
        #: The data repository a derived fact's inputs are read from (MODEL-577).
        self.data_root = data_root
        self._pdf_copies: dict[str, bool] = {}
        self._documents: dict[tuple[str, RuleSet], Document] | None = \
            {} if cache_documents else None

    def text(self, source_id: str, copy_ref: str, region_id: str) -> str | None:
        if self.cite_only(source_id, copy_ref):
            return None
        source = self.sources.get(source_id)
        region = next((r for r in source.cited_regions if r.id == region_id), None) \
            if source else None
        if source is None or region is None or not self.store.has(copy_ref):
            return None
        if NORMALISERS[source.normaliser].content == "pdf":
            from decision.pdf_templates import retention_approved

            if not retention_approved(str(source.url), copy_ref):
                return None
        rules = replace(NORMALISERS[source.normaliser], strip_volatile=False)
        try:
            key = (copy_ref, rules)
            doc = self._documents.get(key) if self._documents is not None else None
            if doc is None:
                doc = normalise_document(self.store.get(copy_ref), rules)
                if self._documents is not None:
                    self._documents[key] = doc
            kind = "heading" if region.locator.kind == "heading_anchor" else region.locator.kind
            return select_region(doc, Locator(kind, region.locator.value))
        except (UnsupportedContentError, ValueError):
            return None

    def miss_reason(self, source_id: str, copy_ref: str, region_id: str) -> str:
        """Why ``text`` is ``None``: ``no_copy`` or ``unreachable``.

        ``no_copy`` is returned only when this store was asked to skip a copy
        the cache does not hold. A corrupt copy, an unreadable citation, and
        an unregistered source or region stay ``unreachable``.
        """
        if not self.skip_absent_copies:
            return "unreachable"
        try:
            citation = self.store.citation(copy_ref)
        except ValueError:
            return "unreachable"
        if citation is not None:
            return "unreachable"
        source = self.sources.get(source_id)
        region = next((item for item in source.cited_regions if item.id == region_id), None) \
            if source else None
        if source is None or region is None or self.store.has(copy_ref):
            return "unreachable"
        try:
            slot = self.store.path(copy_ref)
        except ValueError:
            return "unreachable"
        # Bytes at the path that do not hash to the ref were retained and
        # cannot be read. An absent path was never stored.
        if os.path.lexists(slot):
            return "unreachable"
        return "no_copy"

    def is_pdf(self, source_id: str, copy_ref: str) -> bool:
        source = self.sources.get(source_id)
        if source is not None and NORMALISERS[source.normaliser].content == "pdf":
            return True
        if copy_ref not in self._pdf_copies:
            self._pdf_copies[copy_ref] = (
                self.store.has(copy_ref) and self.store.get(copy_ref).lstrip().startswith(b"%PDF")
            )
        return self._pdf_copies[copy_ref]

    def cite_only_status(self, source_id: str, copy_ref: str) -> bool | None:
        """Whether the source or its copy is cite-only; None when either is unreadable."""
        source = self.sources.get(source_id)
        status = False if source is None else cite_only_status(source.url)
        try:
            record = self.store.citation(copy_ref)
        except ValueError:
            return None
        # Every stored origin is validated before the record's presence can
        # grant the "cited" skip.
        if record is not None and record_origin_status(record) is None:
            return None
        return None if status is None else status or record is not None

    def cite_only(self, source_id: str, copy_ref: str) -> bool:
        """Restrictive: withhold the copy when it is cite-only or unreadable."""
        return self.cite_only_status(source_id, copy_ref) is not False

    def source_kind(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else source.kind

    def source_publisher(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else source.publisher

    def dated_prices(self, claim: Claim, source: SourceRef, region_id: str) -> list[Reading]:
        from decision.dated_prices import read_dated_prices

        text = self.text(source.source_id, source.snapshot_ref, region_id)
        registered = self.sources.get(source.source_id)
        if text is None or registered is None:
            return []
        region = next(r for r in registered.cited_regions if r.id == region_id)
        kind = "heading" if region.locator.kind == "heading_anchor" else region.locator.kind
        locator = Locator(kind, region.locator.value)
        rules = replace(NORMALISERS[registered.normaliser], strip_volatile=False)
        try:
            body = self.store.get(source.snapshot_ref)
            doc = normalise_document(body, rules)
        except (UnsupportedContentError, ValueError):
            return []
        return [Reading(row.subject, row.value, claim.unit, row.conditions) for row in
                read_dated_prices(doc, locator, names=claim.names, subject=claim.subject,
                                  facet=claim.field, url=str(registered.url), body=body)]

    def source_url(self, source_id: str) -> str | None:
        source = self.sources.get(source_id)
        return None if source is None else str(source.url)

    def page_html(self, source_id: str, copy_ref: str) -> str | None:
        """Raw retained HTML for sources whose retention policy permits it."""
        if self.cite_only(source_id, copy_ref):
            return None
        if source_id not in self.sources or not self.store.has(copy_ref):
            return None
        try:
            body = self.store.get(copy_ref)
        except (OSError, ValueError):
            return None
        if body.startswith(b"\xef\xbb\xbf"):
            body = body[3:]
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def is_whole_document(self, source_id: str, region_id: str, normaliser: str) -> bool:
        source = self.sources.get(source_id)
        return source is not None and source.normaliser == normaliser and any(
            region.id == region_id and region.locator.kind == "page" and region.locator.value == ""
            for region in source.cited_regions
        )
