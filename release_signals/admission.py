"""Shared admission source-policy, candidate-reading, and fact-drafting helpers (MODEL-684)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml

from decision.excluded import excluded_sources
from decision.model import Fact, Source, SourceRef, TargetRef, VerificationActor
from decision.normalise import NORMALISERS
from decision.registry import default as default_registry
from decision.retention import (
    canonical_host, cite_only_hosts, cite_only_origin_restrictive, cite_only_origin_status,
)
from decision.snapshot import Gap, audit_build, collect_repo, narrow
from decision.sources import CopyStore, Fetcher, load_sources
from decision.units import UNITS, unit_id
from decision.verify import (
    Claim,
    ExtractorError,
    Queue,
    StoredRegions,
    VerificationLog,
    deterministic_extractors,
    normalise_name,
    parse_quantity,
    split_model_cell,
    verify,
)
from decision.repo_load import split_front_matter

LABELS = {
    "model.class": "model class",
    "model.input_modalities": "input modalities",
    "model.output_modalities": "output modalities",
    "model.context_window": "context window",
    "model.max_output_tokens": "max output tokens",
    "model.weights_openness": "weights openness",
    "licence.commercial_use": "commercial use",
    "licence.user_cap": "monthly active user cap",
    "licence.output_training": "output training",
    "licence.fine_tuning": "licence fine tuning",
    "origin.lab_jurisdiction": "lab jurisdiction",
    "origin.base_lineage": "base lineage",
    "origin.weights_hosting": "weights hosting",
    "model.release_date": "model release date",
    "model.lifecycle": "lifecycle",
    "feature.tool_calling": "function calling",
    "feature.structured_output": "structured outputs",
    "feature.effort_controls": "reasoning effort",
    "feature.batch": "batch",
    "feature.streaming": "streaming",
}

COLLECTOR = VerificationActor(
    agent="modelspec-admission-drafter", model_family="deterministic",
    method="admission-candidates@1",
)
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]*/[a-z0-9][a-z0-9.-]*\Z")
# Ownership is code-reviewed. A URL on a card is not proof of first-party status.
LAB_HOSTS = {
    "anthropic": ("anthropic.com", "claude.com"),
    "openai": ("openai.com",),
    "google": ("ai.google.dev", "deepmind.google", "cloud.google.com"),
    "mistral": ("mistral.ai",),
    "xai": ("x.ai",),
    "perplexity": ("perplexity.ai",),
    "deepseek": ("deepseek.com",),
    "meta": ("ai.meta.com", "ai.developer.meta.com"),
}
PRICE_URLS = {
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing",
    "openai": "https://developers.openai.com/api/docs/pricing",
    "google": "https://ai.google.dev/gemini-api/docs/pricing",
    "mistral": "https://mistral.ai/pricing",
    "xai": "https://docs.x.ai/docs/models",
}
API_PROVIDERS = {"google": "google-gemini-api", "meta": "meta-model-api"}
IDENTITY_FACETS = {"offering.provider", "offering.region", "offering.tier"}
OFFERING_LABELS = {
    "offering.price.input": "input", "offering.price.output": "output",
    "offering.price.cached_input": "cached input",
    "offering.price.batch_input": "batch input",
    "offering.price.batch_output": "batch output",
    "offering.data.retention": "data retention",
    "offering.data.trains_on_customer_data": "data trains on customer data",
    "offering.data.zero_retention": "zero data retention",
    "offering.attestation.soc2": "attestation soc2",
    "offering.attestation.baa": "attestation baa",
}


def offering_identity(offering):
    return "/".join(str(offering[k]) for k in ("provider", "model", "region", "tier"))


def load_source_terms(root: Path) -> dict:
    try:
        terms = json.loads((root / "registry/source-terms.json").read_text())
    except (OSError, ValueError):
        return {}
    return terms if isinstance(terms, dict) else {}


def source_block(url: str, lab: str, terms: dict) -> str | None:
    # One canonical host (MODEL-420): a URL the repository's parser rejects, or
    # one with userinfo or an invalid port, is blocked, never guessed.
    try:
        parsed = urlsplit(url)
        host = canonical_host(url)
        port = parsed.port
    except ValueError:
        return "source requires a well-formed HTTPS URL"
    if (host is None or parsed.scheme != "https" or parsed.username or parsed.password
            or port not in (None, 443)):
        return "source requires an HTTPS URL without credentials or a custom port"
    if excluded_sources().url(url):
        return "excluded source"
    if not any(host == h or host.endswith("." + h) for h in LAB_HOSTS.get(lab, ())):
        return f"blocked host {host}: first-party ownership is not registered for {lab}"
    if host not in cite_only_hosts() and terms.get(host) not in ("permits", "restricts"):
        return "source-terms hold (MODEL-409)"
    return None


def source_fetch_block(url: str, lab: str, terms: dict) -> str | None:
    if reason := source_block(url, lab, terms):
        return reason
    if terms.get(canonical_host(url)) not in ("permits", "restricts"):
        return "source-terms hold (MODEL-409)"
    return None


class SourceBlockedError(ValueError):
    """Stop an HTTP redirect before the target receives a request."""


class AdmissionFetcher(Fetcher):
    def __init__(self, client, *, lab: str, terms: dict, **kwargs):
        super().__init__(client, **kwargs)

        def check_request(request):
            if reason := source_fetch_block(str(request.url), lab, terms):
                raise SourceBlockedError(reason)

        client.event_hooks["request"].append(check_request)


def source_candidates(card: dict, registered: dict) -> list[Source]:
    mid = card["model_id"]
    lab, slug = mid.split("/")
    urls = {}
    for key, value in (card.get("sources") or {}).items():
        if key.endswith("_url") and value:
            urls[str(value)] = "lab_documentation"
    primary = (card.get("availability") or {}).get("primary_provider") or {}
    if primary.get("platform_url"):
        urls[primary["platform_url"]] = "lab_documentation"
    for key in ("license_url", "tos_url"):
        if value := (card.get("licensing") or {}).get(key):
            urls[value] = "licence_text" if key == "license_url" else "provider_terms"
    version = str(card.get("version") or slug)
    if re.fullmatch(r"[a-zA-Z0-9.-]+", version):
        if lab == "openai":
            urls[f"https://developers.openai.com/api/docs/models/{version}"] = "lab_documentation"
        elif lab == "anthropic":
            urls[f"https://platform.claude.com/docs/en/models/"
                 f"{version.removeprefix('claude-')}/overview"] = "lab_documentation"
    if lab in PRICE_URLS:
        urls[PRICE_URLS[lab]] = "provider_documentation"
    refs = {r["source_id"] for f in card.get("facts") or [] for r in f.get("sources", [])}
    selected = {s.id: s for s in registered.values() if s.id in refs}
    for url, kind in sorted(urls.items()):
        # Historical entries may describe a text projection, not today's raw HTML.
        sid = "admission-" + hashlib.sha256(url.encode()).hexdigest()[:20]
        normaliser = next((s.normaliser for s in registered.values()
                           if str(s.url) == url
                           and NORMALISERS[s.normaliser].content == "html"), "html-default")
        selected[sid] = Source(
            id=sid, url=url, kind=kind, normaliser=normaliser,
            cited_regions=[{"id": "page", "locator": {"kind": "page"}}],
        )
    return list(selected.values())


def candidate_value(reading, facet):
    raw = reading.value
    if raw is None:
        return None
    kind = facet.value_type.kind
    if kind == "number":
        if facet.value_type.unbounded and raw == "unbounded":
            return raw
        if facet.value_type.not_offered and normalise_name(str(raw)) in {
            "not offered", "n a", "na", "not available", "not supported",
        }:
            return "not_offered"
        quantity = parse_quantity(str(raw), reading.unit or facet.unit)
        if quantity is None:
            return None
        source_unit = unit_id(quantity.unit or facet.unit)
        target_unit = unit_id(facet.unit)
        number = quantity.number
        if source_unit != target_unit:
            if source_unit not in UNITS or target_unit not in UNITS:
                return None
            source_dimension, source_scale = UNITS[source_unit]
            target_dimension, target_scale = UNITS[target_unit]
            if source_dimension != target_dimension:
                return None
            number *= source_scale / target_scale
        return int(number) if float(number).is_integer() else number
    if kind == "boolean":
        text = str(raw).strip().lower()
        if text in {"yes", "true", "supported", "available"}:
            return True
        if text in {"no", "false", "not supported", "unavailable"}:
            return False
        return None
    if kind == "set":
        return [s.strip() for s in re.split(r",|;|\band\b", str(raw)) if s.strip()]
    return str(raw).strip()


def read_facts(subject, names, facets, references, regions, today, registry):
    """Propose typed reader values, then run the existing verifier on each one."""
    found = {}
    issues = []
    own_names = {normalise_name(n) for n in names}
    extractors = deterministic_extractors()
    for facet in facets:
        candidates = {}
        for ref in references:
            source = regions.sources[ref.source_id]
            if source.kind not in facet.permitted_source_kinds:
                continue
            for region_id in ref.cited_regions:
                if regions.cite_only(ref.source_id, ref.snapshot_ref):
                    continue
                text = regions.text(ref.source_id, ref.snapshot_ref, region_id)
                if text is None:
                    continue
                narrow_ref = ref.model_copy(update={"cited_regions": [region_id]})
                probe = Claim(
                    target=TargetRef(kind="fact", id=f"{subject}#{facet.id}"),
                    subject=subject, names=names, field=facet.id,
                    label=LABELS.get(facet.id, OFFERING_LABELS.get(facet.id)),
                    value=None, unit=facet.unit,
                    collector=COLLECTOR, sources=(narrow_ref,),
                )
                for extractor in extractors:
                    if not extractor.accepts(text):
                        continue
                    try:
                        readings = extractor.extract(probe, text)
                    except ExtractorError:
                        continue
                    for reading in readings:
                        if (not reading.subject
                                or split_model_cell(reading.subject)[0] not in own_names):
                            continue
                        value = candidate_value(reading, facet)
                        if value is None:
                            continue
                        try:
                            fact = Fact.model_validate({
                                "id": probe.target.id,
                                "subject": {"kind": facet.subject, "id": subject},
                                "facet": facet.id, "state": "known", "value": value,
                                "sources": [narrow_ref.model_dump(mode="json")],
                            }, context={"registry": registry})
                        except ValueError:
                            continue
                        claim = replace(probe, value=value)
                        result = verify(claim, regions, extractors, today=today)
                        if result.outcome == "verified":
                            candidates.setdefault(
                                json.dumps(value, sort_keys=True), (fact, claim, result))
        if len(candidates) == 1:
            found[facet.id] = next(iter(candidates.values()))
        elif len(candidates) > 1:
            issues.append(Gap(subject, subject, facet.id, "conflicting verified source readings"))
    return found, issues

