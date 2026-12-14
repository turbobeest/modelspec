"""Verification dispatch helpers, source-kind admission, and binding pages."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from pydantic import ValidationError

from decision.fact_state import is_state
from decision.model import (
    DETERMINISTIC,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
    unordered_facet,
    verification_value_hash,
)
from decision.perplexity_faq import PerplexityFaqExtractor
from decision.registry import default as default_registry
from .catalogue import _hf_readme_url
from .comparison import Diff, _colliding_compound_identities, _diffs, _reading_subject_matches
from .extractors.hf_architecture import HFConfigExtractor
from .extractors.hf_readme import HFParametersExtractor
from .extractors.hf_repo import HF_STRUCTURED_READERS
from .extractors.jurisdiction import XaiMatrixExtractor, jurisdiction_codes
from .extractors.licence_canonical import CanonicalLicenceExtractor
from .extractors.licence_terms import LicenceExtractor, LicenceTermsExtractor
from .extractors.model_card_params import ModelCardParamsExtractor
from .extractors.structured import (
    DenseActiveEqualsTotalExtractor,
    MistralOutputModalitiesExtractor,
)
from .extractors.subscription import SubscriptionPageExtractor
from .identity import _published_subject
from .models import (
    Claim,
    Extractor,
    ExtractorError,
    Outcome,
    VERIFY_AGENT,
    claim_verification_value,
    dated_price_claim,
    numbers_agree,
    parse_quantity,
)
from .regions import Regions

# --- verification --------------------------------------------------------------------------------

#: The verifier recorded for an unreachable outcome: no extractor ran, a lookup did.
REGION_LOOKUP = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                                  method="region-lookup@1")


@dataclass(frozen=True)
class Result:
    target: TargetRef
    outcome: Outcome
    verification: Verification | None = None
    diffs: tuple[Diff, ...] = ()
    #: Why a claim was skipped, or which region was unreachable.
    reason: str | None = None


def _no_copy_reason(regions: Regions, source_id: str, copy_ref: str, region_id: str) -> str | None:
    """The skip reason when an opted-in cache holds no copy of this region.

    A regions object that cannot say so (a test double with only ``text``)
    keeps the unreachable outcome.
    """
    classify = getattr(regions, "miss_reason", None)
    if not callable(classify) or classify(source_id, copy_ref, region_id) != "no_copy":
        return None
    return f"no retained copy in this cache: {source_id}#{region_id}"


def _verification(claim: Claim, actor: VerificationActor, outcome: str, today: date,
                  diffs: Sequence[Diff] = ()) -> Verification:
    """Raises ``ValidationError`` when ``actor`` is not independent of the collector."""
    return Verification(
        target=VerificationTarget(
            kind=claim.target.kind,
            id=claim.target.id,
            value_hash=verification_value_hash(
                claim_verification_value(claim),
                unordered=claim.target.kind == "fact"
                and unordered_facet(_facet_or_none(claim.field)),
            ),
        ),
        collector=claim.collector,
        verifier=actor,
        method=actor.method,
        outcome=outcome,
        date=today,
        diff=json.dumps([d.to_dict() for d in diffs], ensure_ascii=False) if diffs else None,
    )


def _independent(claim: Claim, actor: VerificationActor, today: date) -> bool:
    """A second key: another agent or family (parse rule), and another family unless
    deterministic (``Verification.independent``)."""
    try:
        return _verification(claim, actor, "verified", today).independent
    except ValidationError:
        return False


def _number_agrees(expected: int | float, found: object, unit: str | None = None) -> bool:
    quantity = parse_quantity(str(found), unit)
    return quantity is not None and numbers_agree(expected, unit, quantity)


#: How an evidence claim's skip says that the stored copy was read and no row was its own.
#: Each reason starts with one of these; the refresh files them under one skip class.
UNOWNED_REASONS = (
    "no reader accepts the stored copy",
    "no independent reader for the stored copy",
    "no row matched this model's names",
    "the reader found no rows in the stored copy",
)


def _verify_evidence_reading(
    claim: Claim,
    regions: Regions,
    extractors: Sequence[Extractor],
    *,
    today: date,
) -> Result:
    """Verify a score and its decision-affecting metadata across cited regions."""
    expected = claim.value
    assert isinstance(expected, dict)
    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
    benchmark_names = (claim.field, claim.label or "")
    confirmed: set[str] = set()
    found_flags: set[str] = set()
    actor: VerificationActor | None = None
    reachable = False
    reasons: list[str] = []
    no_copy: list[str] = []
    #: Why a region read but unowned says nothing else: used only when no other reason is.
    silent: list[str] = []
    diffs: list[Diff] = []

    for source in claim.sources:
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
            accepting = [item for item in ordered if item.accepts(text)]
            readers_here = [item for item in accepting if _independent(claim, item.actor, today)]
            if not accepting:
                silent.append(f"no reader accepts the stored copy: {where}")
            elif not readers_here:
                silent.append(f"no independent reader for the stored copy: {where}")
            for extractor in readers_here:
                try:
                    readings = extractor.extract(claim, text)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if _colliding_compound_identities(readings, claim.names):
                    actor = actor or extractor.actor
                    diffs.append(Diff("model", claim.names[0], None))
                    continue
                matched_here = False
                for reading in readings:
                    if not isinstance(reading.value, dict) or not reading.subject:
                        continue
                    own = _reading_subject_matches(reading.subject, claim.names)
                    benchmark = _published_subject(reading.subject, benchmark_names) is not None
                    if not own and not benchmark:
                        continue
                    matched_here = True
                    actor = actor or extractor.actor
                    found = reading.value
                    if own and "score" in found:
                        scalar_claim = replace(claim, value=expected["score"])
                        scalar_reading = replace(reading, value=found["score"])
                        score_diffs = _diffs(scalar_claim, scalar_reading)
                        if score_diffs:
                            diffs.extend(score_diffs)
                        else:
                            confirmed.add("score")
                    if own and expected.get("interval") is not None and "interval" in found:
                        wanted = expected["interval"]
                        actual = found["interval"]
                        if (
                            isinstance(wanted, list)
                            and isinstance(actual, list)
                            and len(wanted) == len(actual) == 2
                            and all(
                                _number_agrees(want, got, claim.unit)
                                for want, got in zip(wanted, actual, strict=True)
                            )
                        ):
                            confirmed.add("interval")
                        else:
                            diffs.append(Diff("interval", wanted, actual))
                    if own and expected.get("n") is not None and "n" in found:
                        if _number_agrees(expected["n"], found["n"]):
                            confirmed.add("n")
                        else:
                            diffs.append(Diff("n", expected["n"], found["n"]))
                    found_flags.update(str(flag) for flag in found.get("quality_flags", []))
                if not matched_here:
                    silent.append(
                        f"no row matched this model's names ({len(readings)} rows read): "
                        f"{where}" if readings else
                        f"the reader found no rows in the stored copy: {where}")

    expected_flags = set(expected.get("quality_flags") or [])
    if found_flags == expected_flags:
        confirmed.add("quality_flags")
    elif found_flags or expected_flags:
        diffs.append(Diff("quality_flags", sorted(expected_flags), sorted(found_flags)))
    required = {"score", "quality_flags"}
    required.update(key for key in ("interval", "n") if expected.get(key) is not None)
    if required <= confirmed and actor is not None:
        return Result(claim.target, "verified", _verification(claim, actor, "verified", today))
    for key in sorted(required - confirmed):
        if not any(diff.field == key for diff in diffs):
            diffs.append(Diff(key, expected.get(key), None))
    if actor is not None:
        return Result(
            claim.target,
            "mismatch",
            _verification(claim, actor, "mismatch", today, diffs),
            tuple(diffs),
        )
    if not reachable and no_copy and not reasons:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    if not reachable:
        return Result(
            claim.target,
            "unreachable",
            _verification(claim, REGION_LOOKUP, "unreachable", today),
            reason="; ".join(reasons),
        )
    return Result(claim.target, "skipped",
                  reason="; ".join([*reasons, *no_copy]) or "; ".join(silent))


def _verify_jurisdiction_set(claim: Claim, regions: Regions, extractors: Sequence[Extractor], *,
                            today: date) -> Result:
    """A lab-jurisdiction set is the union of its cited regions, not any one of them.

    Every cited region has to be reachable and contribute a non-empty set of
    codes. ``lab-jurisdiction@1`` reads the region when it returns a reading.
    An earlier extractor that accepts the page for another facet and returns
    nothing does not decide the claim. Each region's codes are a subset of the
    claim. The union equals the claim. One region that states only part of the
    set does not verify it, and a region that adds a code the claim does not
    name is a mismatch.
    """
    claimed = {str(code).strip().upper() for code in claim.value}
    union: set[str] = set()
    actor: VerificationActor | None = None
    reasons: list[str] = []
    diffs: list[Diff] = []
    unreachable = False
    no_copy: list[str] = []
    ordered = sorted(extractors, key=lambda e: e.actor.model_family != DETERMINISTIC)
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
                    unreachable = True
                    reasons.append(f"unreachable:{where}")
                continue
            accepting = _readers_for(ordered, claim, text, kind)
            independent = [item for item in accepting if _independent(claim, item.actor, today)]
            prefer = [item for item in independent if item.actor.method == "lab-jurisdiction@1"]
            readers = prefer + [item for item in independent if item not in prefer]
            extractor = None
            for item in readers:
                try:
                    got = item.extract(claim, text)
                except ExtractorError as exc:
                    reasons.append(f"extractor_error:{where}: {exc}")
                    continue
                if got:
                    extractor = item
                    break
            if extractor is None:
                reasons.append("no_independent_extractor" if accepting else f"no_extractor:{where}")
                diffs.append(Diff("value", sorted(claimed), None))
                continue
            actor = extractor.actor
            codes = jurisdiction_codes(text)
            if not codes:
                reasons.append(f"no_codes:{where}")
                diffs.append(Diff("value", sorted(claimed), None))
                continue
            if not codes <= claimed:
                diffs.append(Diff("value", sorted(claimed), ", ".join(sorted(codes))))
                continue
            union |= set(codes)
    if unreachable:
        if not _independent(claim, REGION_LOOKUP, today):
            return Result(claim.target, "skipped", reason="no_independent_extractor")
        return Result(claim.target, "unreachable",
                      _verification(claim, REGION_LOOKUP, "unreachable", today),
                      reason="; ".join(reasons))
    if no_copy:
        return Result(claim.target, "skipped", reason="; ".join(no_copy))
    if union == claimed and not diffs and actor is not None:
        return Result(claim.target, "verified",
                      _verification(claim, actor, "verified", today))
    if actor is not None or diffs:
        if union != claimed and not any(d.field == "value" and d.found is not None for d in diffs):
            diffs.append(Diff("value", sorted(claimed), ", ".join(sorted(union)) or None))
        who = actor or REGION_LOOKUP
        return Result(claim.target, "mismatch",
                      _verification(claim, who, "mismatch", today, diffs), tuple(diffs))
    return Result(claim.target, "skipped", reason="; ".join(reasons))


def _source_kind(regions: Regions, source_id: str) -> tuple[bool, str | None]:
    """``(tracked, kind)``. Untracked regions predate source kinds."""
    method = getattr(regions, "source_kind", None)
    if not callable(method):
        return False, None
    return True, method(source_id)


def _publisher(regions: Regions, source_id: str) -> str | None:
    """The source's recorded ``publisher``; ``None`` when unknown or untracked."""
    method = getattr(regions, "source_publisher", None)
    return method(source_id) if callable(method) else None


def _provider_of_lab(provider_id: str, lab: str) -> bool:
    try:
        return default_registry().provider(provider_id).lab == lab
    except KeyError:
        return False


def _provider_has_no_trust_centre(provider_id: str) -> bool:
    try:
        return default_registry().provider(provider_id).trust_centre == "none"
    except KeyError:
        return False


def _kind_admitted(claim: Claim, facet, kind: str | None, publisher: str | None) -> bool:
    """Whether a source of ``kind`` and ``publisher`` may back ``claim`` (MODEL-530).

    Every place that checks a source kind against a facet calls this. A kind the facet
    admits passes. Otherwise a lab's own page passes either way: (a) a facet that admits
    ``lab_documentation`` takes a ``provider_documentation`` source whose publisher is
    the model's lab; (b) a facet that admits ``provider_documentation`` takes a
    ``lab_documentation`` source whose publisher is the offering's provider, when that
    provider is the own API of the same lab. A reseller, an unknown publisher, or an
    unknown kind never passes by this route.

    One more route: an ``offering.attestation.*`` fact that is ``not_disclosed`` passes on a
    ``provider_terms`` source whose publisher is the offering's provider, when the
    registry records that provider with ``trust_centre: none``. A value claim never does.
    """
    permitted = facet.permitted_source_kinds
    if kind in permitted:
        return True
    if kind is None or not publisher:
        return False
    parts = claim.subject.split("/")
    if (kind == "provider_terms" and claim.value is None and is_state(claim.state, "not_disclosed")
            and claim.field.startswith("offering.attestation.")
            and getattr(facet, "subject", None) == "offering" and len(parts) >= 4):
        # An attestation absence may rest on the provider's own terms only when that
        # provider has no trust or compliance page at all (registry `trust_centre: none`).
        return publisher == parts[0] and _provider_has_no_trust_centre(parts[0])
    if getattr(facet, "subject", None) == "offering" and len(parts) >= 4:
        provider, lab = parts[0], parts[1]
    elif getattr(facet, "subject", None) == "model" and len(parts) == 2:
        provider, lab = None, parts[0]
    else:
        return False
    if kind == "provider_documentation" and "lab_documentation" in permitted:
        return publisher == lab
    if kind == "lab_documentation" and "provider_documentation" in permitted:
        return provider is not None and publisher == provider \
            and _provider_of_lab(provider, lab)
    return False


def _facet_or_none(field: str):
    try:
        return default_registry().facet(field)
    except KeyError:
        return None


def _binding_page(claim: Claim, regions: Regions, kind: str | None,
                  source_id: str) -> bool:
    """A licence region whose kind the facet does not permit, beside a permitted one.

    The region can name the licence. It is not a reading, and it gives no
    outcome. A ``source_kind`` mismatch is only for a claim that cites no
    permitted kind at all.
    """
    if claim.value is not None or not claim.field.startswith("licence."):
        return False
    facet = _facet_or_none(claim.field)
    if facet is None:
        return False
    if _kind_admitted(claim, facet, kind, _publisher(regions, source_id)):
        return False
    for source in claim.sources:
        if not source.cited_regions:
            continue
        _, cited = _source_kind(regions, source.source_id)
        if _kind_admitted(claim, facet, cited, _publisher(regions, source.source_id)):
            return True
    return False


def _absence_block(claim: Claim, regions: Regions, source_id: str) -> list[Diff] | None:
    """Mismatch when an absence is cited to a source kind the facet does not permit.

    A source whose kind is unknown still supports a non-licence absence, so
    registries written before ``kind`` keep verifying. A ``licence.*`` absence
    needs an explicit permitted kind: a README that never states the term is
    not evidence that the licence is silent.
    """
    if claim.value is not None:
        return None
    facet = _facet_or_none(claim.field)
    if facet is None:
        return None
    permitted = list(facet.permitted_source_kinds)
    tracked, kind = _source_kind(regions, source_id)
    if _kind_admitted(claim, facet, kind, _publisher(regions, source_id)):
        return None
    if not claim.field.startswith("licence.") and (not tracked or kind is None):
        return None
    return [Diff("source_kind", permitted, kind if kind is not None else "unknown")]


def _readers_for(extractors: Sequence[Extractor], claim: Claim, text: str,
                 kind: str | None, *, source_url: str | None = None) -> list[Extractor]:
    """Who may read this region.

    A ``licence.*`` claim is read only from a source kind in that facet's
    ``permitted_source_kinds``. ``CanonicalLicenceExtractor`` takes a
    ``licence_text`` region whose text is the canonical MIT licence or the
    Apache License 2.0 terms, and the licence reader is not asked about that
    text. ``LicenceTermsExtractor`` reads registered operative sentences before
    ``LicenceExtractor`` on other permitted regions. Any other
    cited region is a binding page. It is not a reading, for a known value or
    an absence. Deterministic extractors still read a ``licence_text`` source
    for every other claim, including ``model.weights_openness`` and ``origin.*``.
    """
    if dated_price_claim(claim):
        return []  # Dated claims use StoredRegions.dated_prices exclusively.
    if claim.field.startswith("licence."):
        facet = _facet_or_none(claim.field)
        if facet is None or not _kind_admitted(claim, facet, kind, None):
            return []
        if kind == "licence_text":
            canonical = [
                extractor for extractor in extractors
                if isinstance(extractor, CanonicalLicenceExtractor) and extractor.accepts(text)
            ]
            if canonical:
                return canonical
        return [extractor for extractor in extractors if isinstance(extractor, LicenceExtractor)
                or isinstance(extractor, LicenceTermsExtractor)
                and len(extractor.values(claim.field, text, licence_url=source_url)) == 1]
    faq = [
        extractor for extractor in extractors
        if isinstance(extractor, PerplexityFaqExtractor) and extractor.bound_to(claim, source_url)
    ]
    if faq:
        return faq
    specialized = [extractor for extractor in extractors if (
        isinstance(extractor, MistralOutputModalitiesExtractor)
        and extractor.bound_to(claim, kind, source_url)
    ) and extractor.accepts(text)]
    if specialized:
        return specialized
    # The Hugging Face structured readers (MODEL-558) read only the URL they are bound to. A
    # config or API JSON is theirs alone; a README is read by them beside the other readers.
    structured = [extractor for extractor in extractors
                  if isinstance(extractor, HF_STRUCTURED_READERS)
                  and extractor.bound_to(claim, source_url) and extractor.accepts(text)]
    if structured and not _hf_readme_url(source_url):
        return structured
    chosen = list(structured)
    for extractor in extractors:
        if isinstance(extractor, (
            LicenceExtractor, CanonicalLicenceExtractor, LicenceTermsExtractor, HFConfigExtractor,
            HFParametersExtractor, ModelCardParamsExtractor, DenseActiveEqualsTotalExtractor,
            MistralOutputModalitiesExtractor, PerplexityFaqExtractor, XaiMatrixExtractor,
            *HF_STRUCTURED_READERS,
        )):
            continue
        accepts = extractor.accepts
        if isinstance(extractor, SubscriptionPageExtractor) \
                and claim.field != "offering.subscription.availability":
            accepts = extractor._accepts_layout
        if accepts(text):
            chosen.append(extractor)
    return chosen


def _binding_pages(claim: Claim, regions: Regions, source_id: str,
                   region_id: str) -> tuple[list[str], list[str | None]]:
    """Text and source URL of the claim's other cited regions."""
    pages: list[str] = []
    urls: list[str | None] = []
    url_of = getattr(regions, "source_url", None)
    for source in claim.sources:
        for cited in source.cited_regions:
            if source.source_id == source_id and cited == region_id:
                continue
            text = regions.text(source.source_id, source.snapshot_ref, cited)
            if text:
                pages.append(text)
                urls.append(url_of(source.source_id) if callable(url_of) else None)
    return pages, urls
