"""Two-key verification and quarantine (MODEL-140; design §5, "Two keys").

The agent that collects a value never verifies it. A verifier re-reads the
value from the cited region of the retained source copy, with its own
extractor, and compares:

- the **model identity** in the region is the subject, not a sibling variant
  ("GPT-6 Sol" is not "GPT-6 Astra"; "Nimbus 3 (max effort)" is Nimbus 3 at
  max effort, never at default);
- the **value** agrees after unit normalisation, within ``TOLERANCE_RULE``;
- the **unit** is the one the collector filed;
- the **conditions** (effort, harness, date) are the ones the source states.

Extractors are pluggable. The deterministic ones (``TableExtractor``,
``KeyValueExtractor``, ``CanonicalLicenceExtractor``) always run before any
other; ``LLMExtractor`` reads
prose through an injected completion function, so nothing here calls a model
or the network on its own: ``claude_extractor`` (Claude Sonnet, via the Claude
CLI) and ``mistral_extractor`` (Mistral Large, via ollama) are the two wired
readers. ``LicenceExtractor`` reads a ``licence.*`` claim through that same
completion function, and only from a source kind the facet permits.
``CanonicalLicenceExtractor`` reads a canonical MIT or Apache-2.0
``licence_text`` first, and the licence reader is not asked about a text it
accepts. ``LicenceTermsExtractor`` reads registered operative-sentence hashes
before the completion reader. It does not infer silence from prose. Other
cited regions are binding pages, not readings. Deterministic extractors
still read a ``licence_text`` source for every other claim. An absence
verifies only from a source kind the facet permits; a ``licence.*`` absence
needs that kind explicitly. A region of another kind is a ``source_kind``
mismatch only when the claim cites no permitted kind. When every permitted
region has no extractor, or every one raises ``ExtractorError``, the claim
is skipped. Each extractor's actor (agent, model family,
method) is the verifier the log records. Two keys means another model family
(MODEL-159): a reader from the collector's family is never asked, and a
same-family ``verified`` already in the log does not count
(``Verification.counts``).

Outcomes are ``verified``, ``mismatch`` (with a structured diff), ``cited``
(source policy forbids retained bytes; no Verification is logged) and
``unreachable`` (the copy, source or region is missing). A claim no
independent extractor could read is ``skipped``: nothing is logged and it
stays queued. ``StoredRegions`` can be asked to treat a copy that this cache
does not hold as that same ``skipped``, with reason
``no retained copy in this cache: <source>#<region>``. The default does not:
an absent copy stays ``unreachable`` and is logged. Anything whose latest
logged outcome is not ``verified``, and anything never verified, is
**quarantined**.

Files, under ``verification/`` at the repository root:

- ``log.jsonl``: the verification log, append-only, one
  ``decision.model.Verification`` per line. The latest counting outcome per
  target and checked value wins: latest ``date``, and on a tie the later line
  (the rule ``decision.snapshot`` applies when it reads
  ``verification/log.jsonl``).
- ``queue/events.jsonl``: append-only work queue. A collector files a claim
  (``collected``), change detection re-queues one (``changed``), a run records
  what it checked (``checked``). Mismatched and unreachable targets stay listed
  by ``Queue.recrawl_requests`` until a collector files them again.

Both logs rotate by month (MODEL-599, ``decision.log_segments``): the files above are frozen
as segment 0, appends go to ``log-YYYY-MM.jsonl`` and ``queue/events-YYYY-MM.jsonl`` by the UTC
month of the write, and readers see the legacy file, then the segments in name order, as one log.

Refs from ``decision.sources`` (``Citation.ref``, ``RecheckReport.requeue``)
are ``"fact:<id>"`` or ``"evidence:<id>"``.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import re
import subprocess
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urljoin, urlsplit

import yaml
from pydantic import JsonValue, ValidationError

from decision.cited_change import (  # noqa: F401  (the cite-only value-change gate, MODEL-531)
    CitedChange, cited_change, reread, reread_required,
)
from decision.derived_recompute import (
    RECOMPUTE,
    RecomputeRefusedError,
    is_derived_facet,
    recompute,
)
from decision.fact_state import is_state
from decision.licence_rules import (
    LICENCE_CONDITION_RULE,
    LICENCE_READING_RULES,
    licence_reading_rule,
)
from decision.model import (
    DETERMINISTIC,
    SourceRef,
    TargetRef,
    Verification,
    VerificationActor,
    VerificationTarget,
    evidence_verification_value,
    fact_verification_value,
    unordered_facet,
    verification_value_hash,
)
from decision.normalise import (
    NORMALISERS,
    Document,
    Locator,
    RuleSet,
    UnsupportedContentError,
    normalise_document,
    select_region,
)
from decision.perplexity_faq import PerplexityFaqExtractor
from decision.registry import UNREGISTERED
from decision.registry import default as default_registry
from decision.retention import cite_only_origin_status, cite_only_status, record_origin_status
from decision.sources import CopyStore, RecheckReport, Source, load_sources
from decision.units import _MAGNITUDE, UNITS, unit_id
from decision.xai_matrix import (
    XAI_MATRIX_TEMPLATES,
    TemplateDriftError,
    XaiMatrixTemplate,
    document_sha256,
    read_matrix,
)
from schema import private_errors
from schema.enums import ArchitectureType

from . import _facade
from . import identity
from . import models
from . import regions
from . import catalogue
from . import comparison
from .extractors import metric_price as _ext_metric_price
from .extractors import tables as _ext_tables
from .extractors import price_tables as _ext_price_tables
from .extractors import offering_price as _ext_offering_price
from .extractors import key_value as _ext_key_value
from .extractors import subscription_cards as _ext_subscription_cards
from .extractors import subscription_layouts as _ext_subscription_layouts
from .extractors import subscription as _ext_subscription
from .extractors import model_page as _ext_model_page
from .extractors import hf_architecture as _ext_hf_architecture
from .extractors import hf_readme as _ext_hf_readme
from .extractors import hf_repo as _ext_hf_repo
from .extractors import model_card_params as _ext_model_card_params
from .extractors import structured as _ext_structured
from .extractors import llm as _ext_llm
from .extractors import licence_canonical_texts as _ext_licence_canonical_texts
from .extractors import licence_binding as _ext_licence_binding
from .extractors import licence_terms as _ext_licence_terms
from .extractors import licence_canonical as _ext_licence_canonical
from .extractors import llm_providers as _ext_llm_providers
from .extractors import jurisdiction as _ext_jurisdiction
from . import dispatch
from . import engine
from . import log

_SUBMODULES = (
    identity,
    models,
    regions,
    catalogue,
    comparison,
    _ext_metric_price,
    _ext_tables,
    _ext_price_tables,
    _ext_offering_price,
    _ext_key_value,
    _ext_subscription_cards,
    _ext_subscription_layouts,
    _ext_subscription,
    _ext_model_page,
    _ext_hf_architecture,
    _ext_hf_readme,
    _ext_hf_repo,
    _ext_model_card_params,
    _ext_structured,
    _ext_llm,
    _ext_licence_canonical_texts,
    _ext_licence_binding,
    _ext_licence_terms,
    _ext_licence_canonical,
    _ext_llm_providers,
    _ext_jurisdiction,
    dispatch,
    engine,
    log,
)

__all__ = [
    "Claim", "CanonicalLicenceExtractor", "ClaudeCLICompletion", "CONDITION_KEYS", "Diff",
    "Extractor", "ExtractorError",
    "GovernanceProseExtractor", "KeyValueExtractor", "LLMCache", "LLMCallBudgetExceededError",
    "LabJurisdictionExtractor", "LicenceTermsExtractor",
    "LLMExtractor", "MISTRAL_MODEL", "ModelPageExtractor", "OLLAMA_URL", "OfferingPriceExtractor",
    "APPROVED_OLLAMA_READERS", "OLLAMA_JSON_MODE", "OllamaChatCompletion", "ollama_reader", "Quantity", "Queue", "Reading",
    "Regions", "Result", "RETIRE_REASONS", "data_row_targets",
    "RunReport", "StoredRegions", "StructuredDataExtractor", "SubscriptionPageExtractor",
    "TableExtractor", "TOLERANCE_RULE",
    "UNITS", "VerificationLog", "compare",
    "claude_extractor", "deterministic_extractors", "is_quarantined", "load_sources",
    "mistral_extractor",
    "numbers_agree",
    "parse_quantity", "quarantined_values", "run", "split_model_cell", "target_ref", "unit_id",
    "verify",
]

_facade.install_facade(__name__, _SUBMODULES)
