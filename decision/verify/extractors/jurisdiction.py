"""Lab jurisdiction, xAI matrix extractors, and deterministic registry."""

from __future__ import annotations

import re
from collections.abc import Sequence

from decision.model import DETERMINISTIC, VerificationActor
from decision.perplexity_faq import PerplexityFaqExtractor
from decision.xai_matrix import (
    TemplateDriftError,
    XAI_MATRIX_TEMPLATES,
    XaiMatrixTemplate,
    document_sha256,
    read_matrix,
)
from .hf_architecture import HFConfigExtractor
from .hf_readme import HFParametersExtractor, HFReadmeSpecExtractor
from .hf_repo import HFConfigContextExtractor, HFRepoMetadataExtractor
from .key_value import GovernanceProseExtractor, KeyValueExtractor
from .licence_binding import _catalogue_ids
from .licence_canonical import CanonicalLicenceExtractor
from .licence_terms import LicenceTermsExtractor
from .model_card_params import ModelCardParamsExtractor
from .model_page import ModelPageExtractor
from .offering_price import OfferingPriceExtractor
from .structured import (
    DenseActiveEqualsTotalExtractor,
    MistralOutputModalitiesExtractor,
    StructuredDataExtractor,
)
from .subscription import SubscriptionPageExtractor
from .tables import TableExtractor, TransposedTableExtractor
from ..models import Claim, Extractor, Reading, VERIFY_AGENT

# USPS abbreviations as the SEC writes stateOfIncorporation for a US state.
# Kentucky is "KY" here. That is not the Cayman Islands (country KY).
_USPS_STATE = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
})
_SEC_STATE = re.compile(r'"stateOfIncorporation"\s*:\s*"([A-Z]{2})"')
_SEC_DESC = re.compile(r'"stateOfIncorporationDescription"\s*:\s*"([^"]+)"')
_JURISDICTION_CUE = re.compile(
    r"incorporat|organi[sz]ed under|laws of the state of|"
    r"jurisdiction of incorporation|company limited by shares|\bamtsgericht\b",
    re.IGNORECASE,
)
_US_STATE_NAME = (
    r"delaware|california|nevada|washington|new york|texas|massachusetts|florida|"
    r"illinois|colorado|virginia|maryland|georgia|pennsylvania|new jersey|ohio|"
    r"north carolina|arizona|oregon|utah|michigan|minnesota|wisconsin|connecticut|"
    r"district of columbia"
)
_FORMED = r"(?:incorporated|registered|formed|organi[sz]ed)"
# A country counts only from a phrase that states incorporation, not a headquarters
# or a governing-law mention. "laws of the state of Delaware" alone is governing law.
# The same words followed by Law, Act, or Code name a statute.
# Order does not matter; the reading is sorted.
_INCORPORATION_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(
        r"(?i)\b(?:" + _US_STATE_NAME + r") (?:public benefit corporation|"
        r"(?:(?:non-?profit|not-for-profit|nonstock) )?corporation|"
        r"limited liability company|llc|company)\b(?! (?:law|act|code)\b)"
    ), "US"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of)(?: the)?(?: state of)? (?:" + _US_STATE_NAME + r")\b"), "US"),
    (re.compile(r"(?i)\b(?:" + _FORMED + r" )(?:in|under the laws of) the cayman islands\b"), "KY"),
    (re.compile(r"(?i)\bcayman islands (?:exempted )?company\b"), "KY"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the )?(?:people's republic of china|prc)\b"), "CN"),
    (re.compile(r"(?i)\bincorporated in (?:mainland )?china\b"), "CN"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) hong kong\b"), "HK"),
    (re.compile(r"(?i)\b(?:incorporated|registered) in england and wales\b"), "GB"),
    (re.compile(r"(?i)\borgani[sz]ed under the laws of england and wales\b"), "GB"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the )?united kingdom\b"), "GB"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the federal republic of )?germany\b"), "DE"),
    (re.compile(r"(?i)\bgesellschaft mit beschr[aä]nkter haftung\b"), "DE"),
    (re.compile(r"(?i)\bamtsgericht\b(?:\s+\S+){0,6}\s+hrb\b"), "DE"),
    # Formation next to France or Paris, a French legal form the same sentence
    # says was incorporated or registered, or the Paris RCS entry. "French" as
    # a language and "governed by French law" are not incorporation.
    (re.compile(
        r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the french republic|france)\b"
    ), "FR"),
    (re.compile(r"(?i)\b" + _FORMED + r" in paris\b"), "FR"),
    (re.compile(
        r"(?i)\ba french (?:"
        r"limited joint-stock corporation|société par actions simplifiée|société anonyme|"
        r"company|corporation|sas|sa)\b(?! (?:law|act|code)\b)"
        r"[^.]*\b(?:incorporated|registered)\b"
    ), "FR"),
    (re.compile(r"(?i)\bsociété par actions simplifiée\b"), "FR"),
    (re.compile(r"(?i)\br\.?c\.?s\.?\s+paris\b"), "FR"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the republic of )?singapore\b"), "SG"),
    # An Exhibit 21 row is a whole legal suffix, a pipe, then the state, and the
    # state ends the cell. "Zinc" is not "Inc". A pipe before a state name in
    # any other table is not incorporation.
    (re.compile(
        r"(?i)\b(?:llc|l\.l\.c\.|inc\.?|corp\.?|corporation|ltd\.?|limited|l\.p\.)\s*\|\s*(?:"
        + _US_STATE_NAME + r")\s*(?:\||$)"
    ), "US"),
    (re.compile(r"(?i)\b" + _FORMED + r" in japan\b"), "JP"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the republic of korea|south korea)\b"), "KR"),
    (re.compile(r"(?i)\b" + _FORMED + r" in ireland\b"), "IE"),
    (re.compile(r"(?i)\b" + _FORMED + r" in the republic of ireland\b"), "IE"),
    (re.compile(r"(?i)\(cayman(?: islands)?\)"), "KY"),
    (re.compile(r"(?i)\b" + _FORMED + r" in (?:the )?netherlands\b"), "NL"),
    (re.compile(r"(?i)\b" + _FORMED + r" (?:in|under the laws of) (?:the )?british virgin islands\b"), "VG"),
    (re.compile(r"(?i)\b" + _FORMED + r" in bermuda\b"), "BM"),
    (re.compile(r"(?i)\bincorporated in (?:the )?cayman islands\b"), "KY"),
)
# SEC submissions name the country in stateOfIncorporationDescription. A US
# filer repeats the postal code there ("DE"). A foreign filer names the country
# ("Cayman Islands"). Map only that field, not a prose mention of the same words.
_SEC_DESC_COUNTRY = {
    "cayman islands": "KY",
    "hong kong": "HK",
    "china": "CN",
    "people's republic of china": "CN",
    "singapore": "SG",
    "ireland": "IE",
    "united kingdom": "GB",
    "netherlands": "NL",
    "bermuda": "BM",
    "british virgin islands": "VG",
    "japan": "JP",
    "korea": "KR",
    "republic of korea": "KR",
    "germany": "DE",
    "taiwan": "TW",
    "israel": "IL",
    "canada": "CA",
    "australia": "AU",
    "france": "FR",
    "switzerland": "CH",
    "luxembourg": "LU",
    "united states": "US",
}
# A cited region whose whole text is the incorporation jurisdiction, as on an
# SEC cover element. A longer page that merely mentions the name does not match.
_BARE_JURISDICTION = {
    "cayman islands": "KY",
    "hong kong": "HK",
    "delaware": "US",
    "singapore": "SG",
    "ireland": "IE",
    "bermuda": "BM",
    "british virgin islands": "VG",
    "people's republic of china": "CN",
    "china": "CN",
    "japan": "JP",
    "netherlands": "NL",
    "germany": "DE",
    "united kingdom": "GB",
    "england and wales": "GB",
    "united states": "US",
    # "Georgia" alone is the country as often as the US state. A state name
    # still counts when the phrase says "Georgia corporation".
    **{name: "US" for name in _US_STATE_NAME.split("|") if name != "georgia"},
}


def jurisdiction_codes(text: str) -> frozenset[str]:
    """ISO codes a legal page or registry filing states as incorporation."""
    found: set[str] = set()
    for match in _SEC_STATE.finditer(text):
        if match.group(1) in _USPS_STATE:
            found.add("US")
    for match in _SEC_DESC.finditer(text):
        label = match.group(1).strip()
        if label in _USPS_STATE:
            found.add("US")
            continue
        code = _SEC_DESC_COUNTRY.get(label.casefold())
        if code:
            found.add(code)
    for pattern, code in _INCORPORATION_PHRASES:
        if pattern.search(text):
            found.add(code)
    bare = re.sub(r"\s+", " ", text).strip().casefold()
    code = _BARE_JURISDICTION.get(bare)
    if code:
        found.add(code)
    return frozenset(found)


class LabJurisdictionExtractor:
    """Read country of incorporation with fixed phrases (``lab-jurisdiction@1``).

    The reading's subject is the claim's published name, so a lab page verifies
    a lab fact without the model's name appearing on it. No reading means the
    page did not state incorporation. That does not confirm a null.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="lab-jurisdiction@1")

    def accepts(self, text: str) -> bool:
        if jurisdiction_codes(text):
            return True
        return _JURISDICTION_CUE.search(text) is not None

    def extract(self, claim: Claim, text: str) -> list[Reading]:
        if claim.field != "origin.lab_jurisdiction":
            return []
        codes = jurisdiction_codes(text)
        if not codes:
            return []
        return [Reading(claim.names[0], ", ".join(sorted(codes)))]


class XaiMatrixExtractor:
    """Read only source-bound reviewed xAI matrices through exclusive dispatch."""

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="xai-exact-template@1")

    def __init__(self, *, templates: Sequence[XaiMatrixTemplate] = XAI_MATRIX_TEMPLATES):
        self.templates = tuple(templates)

    def accepts(self, text: str) -> bool:
        return False  # A generic text-only call lacks the required source binding.

    def extract(self, claim: Claim, text: str, *, source_url: str | None = None,
                region_id: str | None = None, copy_ref: str | None = None) -> list[Reading]:
        digest = document_sha256(text)
        matches = [template for template in self.templates
                   if template.source_url == source_url and template.region_id == region_id
                   and copy_ref == "sha256:" + template.copy_sha256
                   and template.document_sha256 == digest
                   and any(column.subject == claim.subject for column in template.columns)]
        if len(matches) != 1:
            raise TemplateDriftError("no unique approved document for this offering")
        subject, value = read_matrix(matches[0], text, subject=claim.subject, facet=claim.field,
                                     catalogue_ids=_catalogue_ids())
        return [Reading(subject, value)]


def deterministic_extractors() -> list[Extractor]:
    return [XaiMatrixExtractor(), HFConfigExtractor(), HFConfigContextExtractor(),
            HFRepoMetadataExtractor(), HFReadmeSpecExtractor(), ModelCardParamsExtractor(),
            DenseActiveEqualsTotalExtractor(),
            HFParametersExtractor(), CanonicalLicenceExtractor(), LicenceTermsExtractor(),
            StructuredDataExtractor(),
            OfferingPriceExtractor(),
            SubscriptionPageExtractor(), PerplexityFaqExtractor(),
            TableExtractor(), TransposedTableExtractor(),
            GovernanceProseExtractor(), KeyValueExtractor(), ModelPageExtractor(),
            MistralOutputModalitiesExtractor(),
            LabJurisdictionExtractor()]
