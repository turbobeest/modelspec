"""Core verification engine and specialised claim verifiers."""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import field, replace
from datetime import date

import yaml
from pydantic import ValidationError

from decision.derived_recompute import (
    RECOMPUTE,
    RecomputeRefusedError,
    is_derived_facet,
    recompute,
)
from decision.model import DETERMINISTIC, VerificationActor
from decision.perplexity_faq import PerplexityFaqExtractor
from decision.registry import default as default_registry
from decision.retention import cite_only_origin_status
from decision.xai_matrix import TemplateDriftError
from schema.enums import ArchitectureType
from .catalogue import (
    _hf_architecture_repo,
    _hf_bound_subject,
    _hf_json,
    _registered_readme_claim,
)
from .comparison import Diff, _diffs, _reading_subject_matches, compare
from .dispatch import (
    REGION_LOOKUP,
    Result,
    _absence_block,
    _binding_page,
    _binding_pages,
    _independent,
    _kind_admitted,
    _no_copy_reason,
    _publisher,
    _readers_for,
    _source_kind,
    _verification,
    _verify_evidence_reading,
    _verify_jurisdiction_set,
)
from .extractors.hf_architecture import (
    ARCHITECTURE_FACTS,
    HFConfigExtractor,
    _hf_config,
    hf_config_architecture,
)
from .extractors.hf_readme import HFParametersExtractor, _hf_parameters
from .extractors.hf_repo import HFConfigContextExtractor, HF_STRUCTURED_READERS
from .extractors.jurisdiction import XaiMatrixExtractor
from .extractors.key_value import KeyValueExtractor
from .extractors.licence_canonical import CanonicalLicenceExtractor
from .extractors.licence_terms import LicenceExtractor, LicenceTermsExtractor
from .extractors.llm import LLMExtractor
from .extractors.metric_price import MetricPriceTable
from .extractors.model_card_params import ModelCardParamsExtractor, active_parameter_wording
from .extractors.model_page import ModelPageExtractor
from .extractors.structured import DenseActiveEqualsTotalExtractor
from .models import Claim, Extractor, ExtractorError, VERIFY_AGENT, dated_price_claim
from .regions import Regions, StoredRegions

def _verify_architecture_fact(
    claim: Claim, regions: Regions, extractors: Sequence[Extractor], today: date
) -> Result:
    """Hardware readings use only scoped HF copies and deterministic readers.

    Config facets and totals have no absence rule. Active-parameter absence
    needs a cited non-dense config, census and README without active/effective
    wording, and no dense equality reading. Failed fetches are listed
    in checked_sources by the collector, never cited as readings.
    """
    readers = [
        e
        for e in extractors
        if isinstance(
            e,
            (
                HFConfigExtractor,
                HFParametersExtractor,
                ModelCardParamsExtractor,
                DenseActiveEqualsTotalExtractor,
            ),
        )
        and claim.field in e.fields
        and _independent(claim, e.actor, today)
    ]
    if not readers:
        return Result(claim.target, "skipped", reason="no_independent_extractor")
    url_of = getattr(regions, "source_url", None)
    pages = []
    facet = default_registry().facet(claim.field)
    permitted = set(facet.permitted_source_kinds)
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        if kind is not None and not _kind_admitted(
                claim, facet, kind, _publisher(regions, source.source_id)):
            diffs = [Diff("source_kind", sorted(permitted), kind)]
            return Result(
                claim.target,
                "mismatch",
                _verification(claim, REGION_LOOKUP, "mismatch", today, diffs),
                tuple(diffs),
            )
        url = url_of(source.source_id) if callable(url_of) else None
        for region in source.cited_regions:
            text = regions.text(source.source_id, source.snapshot_ref, region)
            if text is None:
                absent = _no_copy_reason(regions, source.source_id, source.snapshot_ref, region)
                if absent:
                    return Result(claim.target, "skipped", reason=absent)
                return Result(
                    claim.target,
                    "unreachable",
                    _verification(claim, REGION_LOOKUP, "unreachable", today),
                )
            if _hf_bound_subject(claim, text, url) is None:
                return Result(claim.target, "skipped", reason="unbound_hf_copy")
            pages.append((text, url))
    retained_config = any(
        url.endswith("/config.json") and _hf_config(text) is not None for text, url in pages
    )
    retained_readme = any(
        url.endswith("/README.md") and _hf_json(text) is None for text, url in pages
    )
    if claim.value is None and claim.field in HFConfigExtractor.fields and not retained_config:
        return Result(claim.target, "skipped", reason="retained_config_required")
    mismatch = None
    confirmed = None
    own_values = set()
    for text, url in pages:
        for reader in readers:
            if not reader.accepts(text):
                continue
            readings = reader.extract(claim, text, page_url=url, bindings=pages)
            if not readings:
                continue
            own_values.update(reading.value for reading in readings)
            diffs = compare(
                claim,
                [
                    replace(reading, value=str(reading.value))
                    if type(reading.value) in (int, float)
                    else reading
                    for reading in readings
                ],
            )
            if not diffs:
                confirmed = confirmed or reader.actor
                continue
            mismatch = mismatch or (reader.actor, diffs)
    if mismatch:
        actor, diffs = mismatch
        return Result(
            claim.target,
            "mismatch",
            _verification(claim, actor, "mismatch", today, diffs),
            tuple(diffs),
        )
    if len(own_values) > 1:
        return Result(claim.target, "skipped", reason="ambiguous_hf_reading")
    if confirmed is not None:
        return Result(claim.target, "verified", _verification(claim, confirmed, "verified", today))
    if claim.value is None and claim.field == "model.parameters_active":
        if not retained_readme:
            return Result(claim.target, "skipped", reason="retained_readme_required")
        if any(active_parameter_wording(text) for text, url in pages if url.endswith("/README.md")):
            return Result(claim.target, "skipped", reason="active_wording_unparsed")
        if not any(
            "/api/models/" in url and _hf_parameters(text) is not None
            for text, url in pages
        ):
            return Result(claim.target, "skipped", reason="retained_census_required")
        if not retained_config:
            return Result(claim.target, "skipped", reason="retained_config_required")
        if not any(
            url.endswith("/config.json")
            and (config := _hf_config(text)) is not None
            and hf_config_architecture(config) in {
                ArchitectureType.MOE.value,
                ArchitectureType.HYBRID_SSM_TRANSFORMER.value,
                ArchitectureType.SSM.value,
            }
            for text, url in pages
        ):
            return Result(claim.target, "skipped", reason="non_dense_config_required")
        actor = VerificationActor(
            agent=VERIFY_AGENT, model_family=DETERMINISTIC, method="hf-architecture-absence@1"
        )
        return Result(claim.target, "verified", _verification(claim, actor, "verified", today))
    return Result(claim.target, "skipped", reason="no_hf_reading")


def _verify_dated_price(claim: Claim, regions: Regions, *, today: date) -> Result:
    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="dated-offering-price-table@1")
    if not claim.field.startswith("offering.price.") or not _independent(claim, actor, today):
        return Result(claim.target, "skipped", reason="no_independent_dated_price_reader")
    reader = getattr(regions, "dated_prices", None)
    reachable = False
    unreadable = False
    no_copy: list[str] = []
    diffs = []
    for source in claim.sources:
        for region_id in source.cited_regions:
            if regions.text(source.source_id, source.snapshot_ref, region_id) is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    unreadable = True
                continue
            reachable = True
            readings = reader(claim, source, region_id) if callable(reader) else []
            matching = [r for r in readings if all(
                r.conditions.get(key) == claim.conditions.get(key)
                for key in ("effective_from", "effective_until"))]
            if len(matching) == 1:
                differences = compare(claim, matching)
                if not differences:
                    return Result(claim.target, "verified",
                                  _verification(claim, actor, "verified", today))
                diffs.extend(differences)
            else:
                diffs.append(Diff("dated_price_row", dict(claim.conditions),
                                  [dict(row.conditions) for row in readings]))
    if not reachable and (unreadable or not no_copy):
        return Result(claim.target, "unreachable",
                      _verification(claim, actor, "unreachable", today),
                      reason="cited dated price region is unreachable")
    if not reachable:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    return Result(claim.target, "mismatch",
                  _verification(claim, actor, "mismatch", today, diffs), tuple(diffs))


def _xai_matrix_claim(subject: str, field: str) -> bool:
    prefix = "offering.subscription."
    return (
        subject in {f"xai/subscription/{plan}" for plan in (
            "free", "plus", "premium", "super", "ultra", "teams", "enterprise",
        )}
        and field in {prefix + suffix for suffix in (
            "price", "billing_period", "models_covered", "programmatic_or_agent_use",
            "usage_allowance", "coverage_quote",
        )}
    ) or (
        subject in {"xai/subscription/supergrok-lite", "xai/subscription/supergrok-heavy"}
        and field in {prefix + suffix for suffix in (
            "models_covered", "programmatic_or_agent_use", "usage_allowance", "coverage_quote",
        )}
    ) or (subject == "xai/subscription/business" and field in {
        prefix + "models_covered", prefix + "coverage_quote",
    })


def _verify_xai_matrix(claim: Claim, regions: Regions, extractors: Sequence[Extractor],
                       today: date) -> Result:
    actor = XaiMatrixExtractor.actor
    if not _independent(claim, actor, today):
        return Result(claim.target, "skipped", reason="no_independent_extractor")

    def drift(detail: str) -> Result:
        reason = str(TemplateDriftError(detail))
        diffs = (Diff("template", "reviewed xAI matrix", reason),)
        return Result(claim.target, "mismatch",
                      _verification(claim, actor, "mismatch", today, diffs), diffs, reason)

    if claim.target.kind != "fact" or claim.target.id != f"{claim.subject}#{claim.field}" \
            or not _xai_matrix_claim(claim.subject, claim.field):
        return drift("canonical fact and offering differ")
    readers = [reader for reader in extractors if isinstance(reader, XaiMatrixExtractor)]
    if len(readers) != 1:
        return drift("exact reader is unavailable or ambiguous")
    source_url = "https://x.ai/grok/business" if claim.subject == "xai/subscription/business" \
        else "https://x.ai/pricing"
    url_of = getattr(regions, "source_url", None)
    whole_document = getattr(regions, "is_whole_document", None)
    readings = []
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        if not callable(url_of) or url_of(source.source_id) != source_url \
                or kind != "provider_documentation" or source.cited_regions != ["page"] \
                or not callable(whole_document) \
                or not whole_document(source.source_id, "page", "text-default"):
            return drift("source URL, kind or whole-page citation differs")
        text = regions.text(source.source_id, source.snapshot_ref, "page")
        if text is None:
            absent = _no_copy_reason(regions, source.source_id, source.snapshot_ref, "page")
            if absent:
                return Result(claim.target, "skipped", reason=absent)
            return Result(claim.target, "unreachable",
                          _verification(claim, actor, "unreachable", today),
                          reason=f"unreachable:{source.source_id}#page")
        try:
            readings.extend(readers[0].extract(
                claim, text, source_url=source_url, region_id="page", copy_ref=source.snapshot_ref,
            ))
        except TemplateDriftError as exc:
            reason = str(exc)
            diffs = (Diff("template", "reviewed xAI matrix", reason),)
            return Result(claim.target, "mismatch",
                          _verification(claim, actor, "mismatch", today, diffs), diffs, reason)
    # This reader binds the canonical offering ID directly, without alias matching.
    if not readings or any(reading.subject != claim.subject for reading in readings):
        return drift("reading does not bind the canonical offering")
    diffs = tuple(diff for reading in readings for diff in _diffs(claim, reading))
    outcome = "mismatch" if diffs else "verified"
    return Result(claim.target, outcome, _verification(claim, actor, outcome, today, diffs), diffs)


def _verify_derived(claim: Claim, regions: Regions, today: date) -> Result:
    """Recompute a derived hardware-fit fact from in-repo data (MODEL-577).

    No page is read and no reader runs. Anything ``derived_recompute.recompute``
    refuses is skipped, never verified: a recompute is not a page reading.
    """
    if claim.target.kind != "fact" or claim.target.id != f"{claim.subject}#{claim.field}":
        return Result(claim.target, "skipped", reason="derived recompute refused: the target "
                      "is not this subject's fact for this facet")
    kind_of = getattr(regions, "source_kind", None)
    try:
        expected = recompute(
            getattr(regions, "data_root", None),
            subject=claim.subject,
            facet=claim.field,
            sources=[(source.source_id, source.snapshot_ref) for source in claim.sources],
            source_kind=kind_of if callable(kind_of) else (lambda _source_id: None),
        )
    except RecomputeRefusedError as exc:
        return Result(claim.target, "skipped", reason=f"derived recompute refused: {exc}")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, OverflowError,
            yaml.YAMLError):
        # Malformed in-repo data is skipped, never verified, and never stops the run.
        return Result(claim.target, "skipped",
                      reason="derived recompute refused: malformed in-repo input")
    value = claim.value
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        diffs: tuple[Diff, ...] = (Diff("value", value, list(expected)),)
    elif tuple(sorted(value)) != expected or len(set(value)) != len(value):
        diffs = (Diff("value", sorted(value), list(expected)),)
    else:
        diffs = ()
    outcome = "mismatch" if diffs else "verified"
    try:
        verification = _verification(claim, RECOMPUTE, outcome, today, diffs)
    except ValidationError:
        return Result(claim.target, "skipped", reason="derived recompute is not independent")
    return Result(claim.target, outcome, verification, diffs)


def verify(claim: Claim, regions: Regions, extractors: Sequence[Extractor], *,
           today: date) -> Result:
    """Re-read ``claim`` from each cited region of its sources and compare.

    Deterministic extractors are tried before the rest, whatever the order given;
    the first that accepts a region and is independent of the collector reads it.
    A ``licence.*`` claim is read from a source kind in that facet's
    ``permitted_source_kinds``. ``CanonicalLicenceExtractor`` reads a
    ``licence_text`` region when the text is the canonical MIT licence or the
    Apache License 2.0 terms, and ``LicenceExtractor`` is not asked about that
    text. ``LicenceTermsExtractor`` reads registered operative sentences before
    ``LicenceExtractor`` on the other permitted regions. Other cited
    regions are binding pages. A binding page gives
    no outcome while the claim also cites a permitted kind. It is a
    ``source_kind`` mismatch only when the claim cites no permitted kind.
    Verified if any reading confirms the value; otherwise the first mismatch
    from a reading bound to this subject. Empty readings abstain. Unbound
    readings also abstain, except licence readers report a failed document
    binding as a model mismatch.
    A claim whose permitted regions all have no extractor, or all raised
    ``ExtractorError``, is skipped.
    ``origin.lab_jurisdiction`` is the exception: the cited regions are unioned,
    and every one of them has to contribute.
    A stricter reader's refusal is not overridden by a looser one. For an
    ``offering.price.*`` claim, a ``Metric | Price`` table that ``MetricPriceTable``
    owns is read by ``ModelPageExtractor`` alone: every other reader, an LLM reader
    included, reads the region without that table (``MetricPriceTable.outside``).
    When the strict reader finds the table ambiguous or another model's, the
    table verifies nothing, and prices stated elsewhere in the region stay
    readable (MODEL-426).
    """
    url_of = getattr(regions, "source_url", None)
    copy_status = getattr(regions, "cite_only_status", None)
    protected_copy = getattr(regions, "cite_only", None)
    # Granting: "cited" skips verification, so a malformed URL or an unreadable
    # citation record refuses instead (MODEL-420). No bytes are read either way.
    statuses = []
    for source in claim.sources:
        statuses.append(cite_only_origin_status(
            url_of(source.source_id) if callable(url_of) else "", source.resolved_urls))
        if callable(copy_status):
            statuses.append(copy_status(source.source_id, source.snapshot_ref))
        elif callable(protected_copy):
            statuses.append(bool(protected_copy(source.source_id, source.snapshot_ref)))
    if None in statuses:
        return Result(claim.target, "skipped",
                      reason="malformed source URL or citation record; not verified")
    if any(statuses):
        return Result(claim.target, "cited", reason="cite-only retention policy; not machine-verified")
    if is_derived_facet(claim.field):
        return _verify_derived(claim, regions, today)
    if isinstance(regions, StoredRegions) and any(
        regions.is_pdf(source.source_id, source.snapshot_ref) for source in claim.sources
    ):
        from decision.pdf_templates import verify_pdf

        result = verify_pdf(claim, regions, today=today)
        non_pdf = tuple(source for source in claim.sources if not regions.is_pdf(
            source.source_id, source.snapshot_ref,
        ))
        # Jurisdiction is a union across all citations; dropping one loses members.
        if result.outcome != "verified" and non_pdf and claim.field != "origin.lab_jurisdiction":
            other = verify(replace(claim, sources=non_pdf), regions, extractors, today=today)
            if other.outcome == "verified" or result.outcome == "skipped":
                return other
        return result
    if _xai_matrix_claim(claim.subject, claim.field) or _xai_matrix_claim(
        claim.target.id.rsplit("#", 1)[0], claim.target.id.rsplit("#", 1)[-1]
    ):
        return _verify_xai_matrix(claim, regions, extractors, today)
    if dated_price_claim(claim):
        return _verify_dated_price(claim, regions, today=today)
    if isinstance(claim.value, dict) and "score" in claim.value:
        return _verify_evidence_reading(claim, regions, extractors, today=today)
    if claim.field == "origin.lab_jurisdiction" and isinstance(claim.value, list):
        return _verify_jurisdiction_set(claim, regions, extractors, today=today)
    if claim.field in ARCHITECTURE_FACTS and callable(url_of) and any(
        _hf_architecture_repo(url_of(source.source_id)) is not None for source in claim.sources
    ):
        return _verify_architecture_fact(claim, regions, extractors, today)

    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
    reachable = False
    mismatch: tuple[VerificationActor, list[Diff]] | None = None
    reasons: list[str] = []
    no_copy: list[str] = []
    for source in claim.sources:
        _, kind = _source_kind(regions, source.source_id)
        for region_id in source.cited_regions:
            where = f"{source.source_id}#{region_id}"
            text = regions.text(source.source_id, source.snapshot_ref, region_id)
            if text is None:
                absent = _no_copy_reason(
                    regions, source.source_id, source.snapshot_ref, region_id)
                if absent:
                    no_copy.append(absent)
                else:
                    reasons.append(f"unreachable:{where}")
                continue
            reachable = True
            source_url = url_of(source.source_id) if callable(url_of) else None
            read_claim = _registered_readme_claim(claim, source_url)
            accepting = _readers_for(ordered, read_claim, text, kind, source_url=source_url)
            independent = [e for e in accepting if _independent(claim, e.actor, today)]
            if not independent:
                if _binding_page(claim, regions, kind, source.source_id):
                    continue
                if claim.value is None and claim.field.startswith("licence."):
                    blocked = _absence_block(claim, regions, source.source_id)
                    if blocked:
                        found = blocked[0].found
                        reasons.append(
                            f"absence_source_kind:{where}: {found} is not a permitted source kind"
                        )
                        mismatch = mismatch or (REGION_LOOKUP, blocked)
                        continue
                reasons.append("no_independent_extractor" if accepting else f"no_extractor:{where}")
                continue
            # Only the strict reader reads the Metric | Price tables it owns (MODEL-426).
            loose = MetricPriceTable.outside(text) \
                if claim.field.startswith("offering.price.") else text
            for extractor in independent:
                read = text if isinstance(extractor, ModelPageExtractor) else loose
                licence_reader = isinstance(extractor, (
                    LicenceExtractor, CanonicalLicenceExtractor, LicenceTermsExtractor,
                ))
                try:
                    if licence_reader:
                        pages, page_urls = _binding_pages(
                            claim, regions, source.source_id, region_id,
                        )
                        readings = extractor.extract(
                            read_claim,
                            text,
                            cache_key=(source.snapshot_ref, region_id, claim.field),
                            bindings=pages,
                            binding_urls=page_urls,
                            licence_url=source_url,
                        )
                    elif isinstance(extractor, LLMExtractor):
                        readings = extractor.extract(
                            read_claim,
                            read,
                            cache_key=(source.snapshot_ref, region_id, claim.field,
                                       *read_claim.names),
                        )
                    elif isinstance(extractor, PerplexityFaqExtractor):
                        reader = getattr(regions, "page_html", None)
                        html = (reader(source.source_id, source.snapshot_ref)
                                if callable(reader) else None)
                        if not html:
                            raise ExtractorError("template drifted")
                        readings = extractor.extract(read_claim, html)
                    elif isinstance(extractor, HFConfigContextExtractor):
                        pages, page_urls = _binding_pages(
                            claim, regions, source.source_id, region_id,
                        )
                        readings = extractor.extract(read_claim, read, page_url=source_url,
                                                     bindings=list(zip(pages, page_urls)))
                    elif isinstance(extractor, (KeyValueExtractor, ModelPageExtractor,
                                                *HF_STRUCTURED_READERS)):
                        readings = extractor.extract(read_claim, read, page_url=source_url)
                    else:
                        readings = extractor.extract(read_claim, read)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if not readings or (not licence_reader and not any(
                        reading.subject and _reading_subject_matches(
                            reading.subject, read_claim.names, field=claim.field)
                        for reading in readings)):
                    reasons.append(f"no_reading:{where}: {extractor.actor.method}")
                    continue
                diffs = compare(read_claim, readings)
                if not diffs:
                    blocked = _absence_block(claim, regions, source.source_id)
                    if blocked:
                        found = blocked[0].found
                        reasons.append(
                            f"absence_source_kind:{where}: {found} is not a permitted source kind"
                        )
                        mismatch = mismatch or (extractor.actor, blocked)
                        continue
                    return Result(claim.target, "verified",
                                  _verification(claim, extractor.actor, "verified", today))
                mismatch = mismatch or (extractor.actor, diffs)

    if mismatch is not None:
        actor, diffs = mismatch
        return Result(claim.target, "mismatch",
                      _verification(claim, actor, "mismatch", today, diffs), tuple(diffs))
    if not reachable and no_copy and not reasons:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    reason = "; ".join([*reasons, *no_copy])
    if not reachable:
        if not _independent(claim, REGION_LOOKUP, today):
            return Result(claim.target, "skipped", reason="no_independent_extractor")
        return Result(claim.target, "unreachable",
                      _verification(claim, REGION_LOOKUP, "unreachable", today),
                      reason="; ".join(reasons))
    return Result(claim.target, "skipped", reason=reason)
