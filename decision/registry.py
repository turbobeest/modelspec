"""Load and validate the registries in `registry/*.yaml` (MODEL-133).

Facets, units, source kinds, providers, harnesses and domains are open sets
(design §3.4, ADR 0002). This module holds no list of any of them: it reads the
YAML, checks every entry, and answers typed lookups. Adding a facet, provider,
harness or domain is a registry entry, never an edit here.

Two rules the engine depends on:

* **Unknown IDs fail loudly.** Every accessor raises `UnknownIdError` naming
  the kind, the ID and the nearest registered IDs. Nothing is silently ignored
  (design §6.1).
* **An unknown harness is `unregistered`.** `Registry.resolve_harness` maps any
  string to a registered `name@major.minor` or to the literal `unregistered`,
  never to free text (design §4.1).
"""

from __future__ import annotations

import datetime as _calendar
import difflib
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import date
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Literal, Mapping

import yaml

from schema import private_errors

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_DIR = REPO_ROOT / "registry"

#: What a harness that is not registered is reported as.
UNREGISTERED = "unregistered"

Subject = Literal["model", "offering", "evidence"]
Tier = Literal["guaranteed", "best_effort"]
Risk = Literal["capability", "governance"]
UnknownPolicy = Literal["may_qualify", "not_satisfied"]
RefinementKind = Literal["language", "task", "mode", "material"]

SUBJECTS = ("model", "offering", "evidence")
TIERS = ("guaranteed", "best_effort")
RISKS = ("capability", "governance")
KINDS = ("number", "enum", "boolean", "date", "set", "range", "string")
#: Which way is better for a number facet (MODEL-297).
BETTER = ("higher", "lower", "neither")
PROVIDER_KINDS = ("lab_api", "cloud", "inference", "aggregator")
SHOWN_BY = ("address", "incorporation", "governing_law")
BASES = ("service_terms", "website_terms")
REFINEMENT_KINDS = ("language", "task", "mode", "material")
#: The surfaces a subscription plan can be used through (MODEL-200), besides
#: ``coding_tool:<harness>`` for each harness in harnesses.yaml and
#: ``coding_tool:*`` when the page's coding-tool list is open-ended (MODEL-210).
PLAN_SURFACES = ("chat_app", "desktop_app", "mobile_app", "api")
CODING_TOOL = "coding_tool:"
#: Works in coding tools; the provider's list is open-ended, not a harness id.
CODING_TOOL_OPEN = "coding_tool:*"

#: Each registry document has its own compatibility gate. Facets moved to v2
#: when MODEL-173 added ``string`` to the closed ``value_type.kind`` range, and
#: to v3 when MODEL-416 made every set facet declare ``value_type.unordered``,
#: and to v4 when MODEL-638 added the optional ``not_applicable_to``, and to v5 when MODEL-646
#: added a facet's optional ``proof`` and the top-level ``conventions`` and ``relations``; the
#: other registry document contracts remain at v1.
REGISTRY_SCHEMA_VERSIONS = {
    "facets": 5,
    "providers": 1,
    "harnesses": 1,
    "domains": 1,
    "refinements": 1,
    "families": 1,
}

#: The rules a facet's ``proof`` block may name, each with the value kind it reads (MODEL-646).
PROOF_TYPE_RULES = {"tokens@1": "number", "yes_no@1": "boolean", "date@1": "date", "set@1": "set"}
#: The rules a registered convention may carry.
PROOF_CONVENTION_RULES = ("decimal_abbreviation@1", "no_needs_denial@1",
                          "thinking_switch@1", "lab_release_date@1")
#: Who may rule a convention: the value of ``decision.owner_ruling.OWNERS``, held here because
#: the Worker vendors this module without that one (a test keeps the two equal).
CONVENTION_OWNERS = frozenset({"jamie"})
#: The operators a relation between two facts may use.
RELATION_OPS = ("<=",)
#: The proof keys each rule adds to ``opens``, ``rule``, ``conventions`` and ``labels``.
_PROOF_RULE_KEYS = {
    "tokens@1": frozenset({"minimum", "maximum"}),
    "date@1": frozenset({"not_before"}),
    "set@1": frozenset({"io", "values", "kind_labels"}),
}

#: A facet definition shorter than this is a label, not a definition.
MIN_DEFINITION_WORDS = 12

FACET_ID = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
SNAKE_ID = re.compile(r"^[a-z][a-z0-9_]*$")
KEBAB_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
FAMILY_ID = re.compile(r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9.-]*$")
COUNTRY = re.compile(r"^[A-Z]{2}$")
HARNESS_REF = re.compile(r"^([a-z0-9][a-z0-9-]*)@(\d+)\.(\d+)(?:[.+-][0-9A-Za-z.+-]*)?$")


class RegistryError(ValueError):
    """A registry file is missing, malformed, or has an invalid entry."""


class UnknownIdError(RegistryError, KeyError):
    """A lookup named an ID no registry holds."""

    def __init__(self, kind: str, id_: str, known: Iterable[str]):
        self.kind, self.id = kind, id_
        close = difflib.get_close_matches(id_, list(known), n=3, cutoff=0.6)
        hint = f"; did you mean {', '.join(repr(c) for c in close)}?" if close else ""
        super().__init__(f"unknown {kind} {id_!r}: not in registry/{_FILE_FOR.get(kind, kind)}{hint}")

    def __str__(self) -> str:  # KeyError would repr() the message
        return str(self.args[0])


_FILE_FOR = {
    "facet": "facets.yaml", "unit": "facets.yaml", "source_kind": "facets.yaml",
    "provider": "providers.yaml", "vendor": "providers.yaml", "plan owner": "providers.yaml",
    "harness": "harnesses.yaml", "domain": "domains.yaml",
    "refinement": "refinements.yaml", "family": "families.yaml",
}


# ── entries ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Unit:
    id: str
    definition: str


@dataclass(frozen=True)
class SourceKind:
    id: str
    definition: str


@dataclass(frozen=True)
class ValueType:
    kind: str
    values: tuple[str, ...] | None = None
    values_from: str | None = None
    #: A known value may be the literal `unbounded` (no limit).
    unbounded: bool = False
    #: A known value may be the literal `not_offered`.
    not_offered: bool = False
    #: A set whose member order means nothing: its verifications bind the
    #: sorted members (MODEL-416). Every set facet declares it.
    unordered: bool = False


@dataclass(frozen=True)
class Parameter:
    """A facet that is a family: one value per member of a named list."""
    name: str
    values_from: str


@dataclass(frozen=True)
class Convention:
    """A ruled sentence that a proof block may name, as the owner worded it (MODEL-646)."""
    id: str
    sentence: str
    rule: str
    ruled_by: str
    ruled_on: date
    ref: str


@dataclass(frozen=True)
class Relation:
    """Two token facts of one model that must stand in ``op`` to each other."""
    left: str
    op: str
    right: str


@dataclass(frozen=True)
class ProofSpec:
    """How a cited reader proves a facet's value (MODEL-646). Read through
    ``Registry.proof_open``: a block whose ``opens`` is above the definition version is pending."""
    #: The definition version whose epoch turns the block on.
    opens: int
    #: A key of ``PROOF_TYPE_RULES``.
    rule: str
    conventions: tuple[str, ...]
    #: The words a page uses for the fact.
    labels: tuple[str, ...]
    #: Set facts: each allowed value with the words that name it, in registry order.
    values: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: Set facts: the words that say input or output.
    io: tuple[str, ...] = ()
    #: Set facts: model-type phrases that alone tell nothing.
    kind_labels: tuple[str, ...] = ()
    #: Token facts: the bounds of a sane value.
    minimum: int | None = None
    maximum: int | None = None
    #: Date facts: the earliest sane day.
    not_before: date | None = None


@dataclass(frozen=True)
class Facet:
    id: str
    subject: Subject
    value_type: ValueType
    definition: str
    tier: Tier
    risk: Risk
    permitted_source_kinds: tuple[str, ...]
    unit: str | None = None
    parameter: Parameter | None = None
    required_qualifiers: tuple[str, ...] = ()
    computed_by: str | None = None
    #: False when the snapshot records the fact but the decision contract does
    #: not yet admit it in conditions or objectives.
    addressable: bool = True
    #: True for a field that names what the subject is (an offering's provider, model id, slug,
    #: region or tier). A change to one is the owner's (S15, MODEL-573).
    identity: bool = False
    #: A short name for people, such as "Input price". Optional.
    label: str | None = None
    #: Plain labels for enum or set values, as ``(value, label)`` pairs, so a
    #: page never shows a token such as ``permitted_with_conditions``.
    value_labels: tuple[tuple[str, str], ...] = ()
    #: Values accepted by an enum preference. ``None`` means the set is open.
    preference_values: tuple[str, ...] | None = None
    #: Which way is better for a number facet: ``higher``, ``lower``, or
    #: ``neither`` when the facet has no inherent direction. ``None`` for every
    #: other kind. Prefer minimises a ``lower`` facet (MODEL-297).
    better: str | None = None
    #: The version of ``definition``, 1 unless the registry says otherwise. A reworded definition
    #: is a new version (MODEL-491): the rule-15 reader prompt is built from the current text, and
    #: each logged attempt keeps the hash of the prompt it was read under, so an attempt made
    #: under an earlier version stays evidence for its own epoch.
    definition_version: int = 1
    #: The definition versions that opened the facet's rule-15 first epoch, each with the UTC day
    #: it came into force, oldest first (MODEL-491, E6). Empty (the default): every version shares
    #: ``initial``. From the day ``(v, since)`` is in force, a record still in its first epoch is
    #: read in ``def<v>`` (``cited_reader.epoch_root``); anything made before is judged by the
    #: version in force when it was made. It comes from this registry only, never a data line.
    epoch_versions: tuple[tuple[int, date], ...] = ()
    #: Model classes for which this fact cannot exist, each with the rule's sentence (MODEL-638).
    #: Empty (the default): the fact can exist for every class. Read it through
    #: ``Registry.not_applicable_facts``. Not hashed: a mapping proxy is not hashable.
    not_applicable_to: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}), hash=False)
    #: How a cited reader proves the value (MODEL-646); ``None`` when the facet has no proof
    #: block. Whether it is in force is ``Registry.proof_open``.
    proof: ProofSpec | None = field(default=None, hash=False)

    @property
    def epoch_version(self) -> int:
        """The latest definition version that opened the first epoch (1 when none did)."""
        return self.epoch_versions[-1][0] if self.epoch_versions else 1

    def value_label(self, value: str) -> str | None:
        return dict(self.value_labels).get(value)

    @property
    def unknown_policy(self) -> UnknownPolicy:
        """Capability unknowns may qualify; governance unknowns are not satisfied."""
        return "may_qualify" if self.risk == "capability" else "not_satisfied"


@dataclass(frozen=True)
class Sourced:
    """A value read from a URL on a date, or unknown (`value is None`)."""
    value: str | None = None
    source: str | None = None
    read: str | None = None
    note: str = ""

    @property
    def known(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class Jurisdiction(Sourced):
    entity: str = ""
    shown_by: str = ""
    basis: str = ""


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    url: str
    kind: str
    jurisdiction: Jurisdiction
    attestations: Mapping[str, Sourced]
    v1_availability_field: str | None = None
    #: The lab this provider is the own API of (MODEL-530). Absent means none stated.
    lab: str | None = None
    #: ``none`` when the provider has no trust or compliance page at all. It needs
    #: ``trust_centre_checked`` (an ISO date) and ``trust_centre_searched`` (the URLs tried).
    trust_centre: str | None = None
    trust_centre_checked: str | None = None
    trust_centre_searched: tuple[str, ...] = ()


@dataclass(frozen=True)
class Vendor:
    """A subscription-only vendor (MODEL-205): it sells plans and nothing else."""
    id: str
    name: str
    url: str
    note: str = ""


@dataclass(frozen=True)
class HarnessVersion:
    id: str
    source: str | None
    read: str
    note: str = ""


@dataclass(frozen=True)
class Harness:
    id: str
    name: str
    url: str | None
    version_records: tuple[HarnessVersion, ...]
    url_note: str = ""

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(v.id for v in self.version_records)


@dataclass(frozen=True)
class Family:
    """A model family a plan page may name, and the model-ID prefix it resolves by."""
    id: str
    name: str
    prefix: str

    def resolves(self, model_id: str) -> bool:
        return model_id.startswith(self.prefix)


@dataclass(frozen=True)
class Domain:
    id: str
    name: str
    definition: str
    proxy_only: bool = False
    #: The benchmark a task in this domain ranks on by default, when it has
    #: verified evidence (Jamie's product call). Otherwise the direct benchmark
    #: with the most verified lineup models. The page lets the user switch.
    default_benchmark: str | None = None


@dataclass(frozen=True)
class Refinement:
    id: str
    parent_domain: str
    kind: RefinementKind
    name: str
    definition: str
    eligible_classes: tuple[str, ...]

    @property
    def weight_key(self) -> str:
        return f"{self.parent_domain}/{self.id}"


# ── the registry ───────────────────────────────────────────────────────────


class Registry:
    """Typed, validated lookups over every registry file."""

    def __init__(self, *, units, source_kinds, facets, providers, harnesses, domains,
                 named_lists: Mapping[str, Callable[[], frozenset[str]] | None],
                 refinements=None, families=None, vendors=None, conventions=None, relations=()):
        self._units: Mapping[str, Unit] = MappingProxyType(units)
        self._conventions: Mapping[str, Convention] = MappingProxyType(dict(conventions or {}))
        self._relations: tuple[Relation, ...] = tuple(relations)
        self._source_kinds: Mapping[str, SourceKind] = MappingProxyType(source_kinds)
        self._facets: Mapping[str, Facet] = MappingProxyType(facets)
        self._providers: Mapping[str, Provider] = MappingProxyType(providers)
        self._vendors: Mapping[str, Vendor] = MappingProxyType(vendors or {})
        self._harnesses: Mapping[str, Harness] = MappingProxyType(harnesses)
        self._domains: Mapping[str, Domain] = MappingProxyType(domains)
        self._refinements: Mapping[tuple[str, str], Refinement] = MappingProxyType(
            refinements or {}
        )
        # A Registry describes one loaded checkout. File-backed vocabularies
        # must not glob that checkout again for every parameterised facet.
        self._named_lists = {
            name: cache(producer) if producer is not None else None
            for name, producer in named_lists.items()
        }
        self._families: Mapping[str, Family] = MappingProxyType(families or {})
        self._harness_versions = frozenset(v for h in harnesses.values() for v in h.versions)

    @staticmethod
    def _get(kind: str, table: Mapping[str, Any], id_: str):
        try:
            return table[id_]
        except (KeyError, TypeError):
            raise UnknownIdError(kind, str(id_), table) from None

    def facet(self, id_: str) -> Facet:
        if id_ in self._facets:
            return self._facets[id_]
        for facet in self._facets.values():
            if facet.parameter is None:
                continue
            producer = self._named_lists[facet.parameter.values_from]
            if producer is not None and id_ in producer():
                return replace(facet, id=id_)
        raise UnknownIdError("facet", str(id_), self._known_facet_ids())

    def _known_facet_ids(self) -> tuple[str, ...]:
        ids = list(self._facets)
        for facet in self._facets.values():
            if facet.parameter is None:
                continue
            producer = self._named_lists[facet.parameter.values_from]
            if producer is not None:
                ids.extend(producer())
        return tuple(ids)

    def unit(self, id_: str) -> Unit:
        return self._get("unit", self._units, id_)

    def source_kind(self, id_: str) -> SourceKind:
        return self._get("source_kind", self._source_kinds, id_)

    def provider(self, id_: str) -> Provider:
        return self._get("provider", self._providers, id_)

    def vendor(self, id_: str) -> Vendor:
        return self._get("vendor", self._vendors, id_)

    def plan_owner(self, id_: str) -> Provider | Vendor:
        """Who may sell a subscription plan: a provider or a subscription-only vendor."""
        return self._get("plan owner", {**self._providers, **self._vendors}, id_)

    def harness(self, id_: str) -> Harness:
        """A harness by name (`claude-code`), not by version."""
        return self._get("harness", self._harnesses, id_)

    def domain(self, id_: str) -> Domain:
        return self._get("domain", self._domains, id_)

    def family(self, id_: str) -> Family:
        return self._get("family", self._families, id_)

    def families(self) -> tuple[Family, ...]:
        return tuple(self._families.values())

    def refinement(self, parent_domain: str, id_: str) -> Refinement:
        try:
            return self._refinements[(parent_domain, id_)]
        except (KeyError, TypeError):
            known = (refinement.id for refinement in self._refinements.values()
                     if refinement.parent_domain == parent_domain)
            raise UnknownIdError("refinement", str(id_), known) from None

    def refinement_by_weight_key(self, weight_key: str) -> Refinement:
        parent, separator, id_ = weight_key.partition("/")
        if not separator:
            raise UnknownIdError("refinement", weight_key, (
                refinement.weight_key for refinement in self._refinements.values()
            ))
        return self.refinement(parent, id_)

    def facets(self) -> tuple[Facet, ...]:
        return tuple(self._facets.values())

    def not_applicable_facts(self, class_id: str | None) -> Mapping[str, str]:
        """Facet id to the rule's sentence, for each fact that cannot exist for ``class_id``."""
        if class_id is None:
            return MappingProxyType({})
        return MappingProxyType({
            facet.id: facet.not_applicable_to[class_id]
            for facet in self._facets.values() if class_id in facet.not_applicable_to
        })

    def conventions(self) -> Mapping[str, Convention]:
        """Every registered convention by id, in registry order."""
        return self._conventions

    def relations(self) -> tuple[Relation, ...]:
        return self._relations

    def proof_open(self, facet_id: str) -> bool:
        """True when the facet's proof block has its epoch: it opens at the current definition
        version and ``epoch_versions`` holds that version. A block that opens above the
        definition version is pending. The loader refuses every other combination.

        It says nothing of any record. A record is read under the block only when its own
        epoch root is ``def<opens>``; an epoch entered with a later ``since`` day makes this
        true before any record falls in it."""
        facet = self.facet(facet_id)
        proof = facet.proof
        if proof is None or proof.opens > facet.definition_version:
            return False
        if proof.opens == facet.definition_version \
                and any(version == proof.opens for version, _ in facet.epoch_versions):
            return True
        raise RegistryError(f"facet {facet_id!r}: proof opens {proof.opens} with definition_version "
                            f"{facet.definition_version} and no epoch for it")

    def units(self) -> tuple[Unit, ...]:
        return tuple(self._units.values())

    def source_kinds(self) -> tuple[SourceKind, ...]:
        return tuple(self._source_kinds.values())

    def providers(self) -> tuple[Provider, ...]:
        return tuple(self._providers.values())

    def vendors(self) -> tuple[Vendor, ...]:
        return tuple(self._vendors.values())

    def harnesses(self) -> tuple[Harness, ...]:
        return tuple(self._harnesses.values())

    def domains(self) -> tuple[Domain, ...]:
        return tuple(self._domains.values())

    def refinements(self) -> tuple[Refinement, ...]:
        return tuple(self._refinements.values())

    def resolve_harness(self, raw: str | None) -> str:
        """The registered `name@major.minor` for `raw`, else `unregistered`."""
        m = HARNESS_REF.match((raw or "").strip())
        if not m:
            return UNREGISTERED
        canonical = f"{m.group(1)}@{int(m.group(2))}.{int(m.group(3))}"
        return canonical if canonical in self._harness_versions else UNREGISTERED

    def allowed_values(self, facet: Facet) -> frozenset[str] | None:
        """The values an enum or set facet admits; `None` for an open list
        (a code standard such as ISO 3166, or a list validated elsewhere)."""
        vt = facet.value_type
        if vt.values is not None:
            return frozenset(vt.values)
        if vt.values_from is None:
            return None
        producer = self._named_lists[vt.values_from]
        return producer() if producer else None


# ── loading and validation ─────────────────────────────────────────────────


def _named_lists(repo_root: Path, raw: Mapping[str, list[dict]]) -> dict[str, Callable[[], frozenset[str]] | None]:
    """Every name a `values_from` may use. `None` marks an open list whose
    members are validated where the values are written, not here."""

    def ids(name: str, key: str = "id") -> Callable[[], frozenset[str]]:
        return lambda: frozenset(str(e.get(key)) for e in raw.get(name, []))

    def harness_versions() -> frozenset[str]:
        return frozenset(str(v.get("id")) for h in raw.get("harnesses", []) for v in h.get("versions") or [])

    def plan_surfaces() -> frozenset[str]:
        harnesses = (str(h.get("id")) for h in raw.get("harnesses", []))
        return frozenset((*PLAN_SURFACES, CODING_TOOL_OPEN, *(CODING_TOOL + h for h in harnesses)))

    def model_classes() -> frozenset[str]:
        from schema.classes import CLASS_BY_ID
        return frozenset(CLASS_BY_ID)

    def architecture_types() -> frozenset[str]:
        from schema.enums import ArchitectureType
        return frozenset(a.value for a in ArchitectureType)

    def stems(directory: str, pattern: str) -> Callable[[], frozenset[str]]:
        return lambda: frozenset(
            p.stem for p in (repo_root / directory).glob(pattern)
            if not p.name.startswith("_") and p.name not in {"README.md", "LICENSE.md", "AUTHORING.md"})

    return {
        "registry:providers": ids("providers"),
        "registry:harnesses": harness_versions,
        "registry:domains": ids("domains"),
        "registry:families": ids("families"),
        "plan_surfaces": plan_surfaces,
        "model_classes": model_classes,
        "architecture_types": architecture_types,
        "benchmarks": stems("benchmarks", "*.md"),
        "hardware": stems("hardware", "*.yaml"),
        "iso_3166_1_alpha_2": None,
        "bcp_47": None,
        "model_ids": None,
        "outcome_task_types": None,
    }


class _Errors:
    def __init__(self, root: Path | None = None) -> None:
        self.items: list[str] = []
        self.root = root
        self.location: Path | None = None

    def add(self, where: str, message: str) -> None:
        self.items.append(f"{where}: {message}")
        filename = where.split()[0]
        if self.location is None and self.root is not None and re.fullmatch(r"[a-z-]+\.yaml", filename):
            self.location = self.root / filename

    def raise_if_any(self) -> None:
        if self.items:
            error = RegistryError("invalid registry:\n  " + "\n  ".join(self.items))
            if self.location is not None:
                error._modelspec_path = self.location
            raise error


#: The registry documents parsed during a ``load``, by path and the text they were parsed from,
#: so that a load no other load overlaps parses each file once. ``None`` outside a load, where
#: ``_parse`` parses the file every time. Every load leaves ``None`` when it ends, by return or
#: by error, so a load that overlaps another (two threads; the Worker has one) may parse a file
#: again but never leaves a memo behind. A document is found only under the very text it was
#: parsed from, so whichever load installed the memo, no load reads a document of other file
#: content. Nothing that reads the parsed entries changes them.
_PARSED: dict[tuple[Path, str], Any] | None = None


def _parse(path: Path) -> Any:
    """The document in the file at ``path``; parsed once per load and text (``_PARSED``), and
    again when a load that overlapped this one has ended."""
    text = path.read_text(encoding="utf-8")
    memo = _PARSED
    data = memo.get((path, text)) if memo is not None else None
    if data is None:
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise RegistryError(f"{path}: not valid YAML: {exc}") from exc
        if memo is not None:
            memo[(path, text)] = data
    return data


def _read(root: Path, name: str, key: str, *, optional: bool = False) -> list[dict]:
    """The list of mappings under ``key``; with ``optional``, an absent key is an empty list."""
    path = root / f"{name}.yaml"
    if not path.is_file():
        raise RegistryError(f"missing registry file {path}")
    with private_errors(path, error_type=RegistryError):
        data = _parse(path)
        expected_version = REGISTRY_SCHEMA_VERSIONS[name]
        if data.get("schema_version") != expected_version:
            raise RegistryError(f"{path}: schema_version must be {expected_version}")
        if optional and key not in data:
            return []
        entries = data.get(key)
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise RegistryError(f"{path}: `{key}` must be a list of mappings")
        return entries


def _keys(err: _Errors, where: str, entry: dict, required: set[str], optional: set[str]) -> None:
    # YAML keys need not be strings (a bare `on:` is True), so sort by their written form.
    for k in sorted(required - entry.keys(), key=repr):
        err.add(where, f"missing required field {k!r}")
    for k in sorted(entry.keys() - required - optional, key=repr):
        err.add(where, f"unknown field {k!r}")


def _wall_clock_is_trusted() -> bool:
    """False in the Worker's Pyodide runtime, true everywhere else.

    The Worker loads the registry at module scope, which Cloudflare runs at
    deploy validation and again in its memory snapshot. Workers freeze the
    clock outside a request, so `date.today()` there is not today's date, and
    a "must not be in the future" comparison against it rejects a valid
    record and fails the version upload (error 10021). Data CI, the build and
    the tests all run on a real clock and keep the check.
    """
    return sys.platform != "emscripten"


def _utc_today() -> date:
    """The UTC day: the day the registry's dates are stamped in (MODEL-586)."""
    return _calendar.datetime.now(_calendar.UTC).date()


def _iso_date(value: Any) -> bool:
    try:
        date.fromisoformat(str(value))
        return True
    except ValueError:
        return False


def _https(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("https://")


def _unique(err: _Errors, file: str, entries: list[dict], pattern: re.Pattern, label: str) -> None:
    seen: set[str] = set()
    for e in entries:
        id_ = e.get("id")
        if not isinstance(id_, str) or not pattern.match(id_):
            err.add(f"{file} {id_!r}", f"id must be {label}")
        elif id_ in seen:
            err.add(f"{file} {id_!r}", "duplicate id")
        seen.add(str(id_))


def _described(err: _Errors, where: str, entry: dict, min_words: int = 1) -> None:
    text = entry.get("definition")
    if not isinstance(text, str) or len(text.split()) < min_words:
        err.add(where, f"definition must be at least {min_words} words")


def _load_units_and_kinds(err: _Errors, root: Path) -> tuple[dict, dict]:
    tables = []
    for key in ("units", "source_kinds"):
        entries = _read(root, "facets", key)
        _unique(err, f"facets.yaml {key}", entries, SNAKE_ID, "snake_case")
        for e in entries:
            where = f"facets.yaml {key} {e.get('id')!r}"
            _keys(err, where, e, {"id", "definition"}, set())
            _described(err, where, e)
        tables.append(entries)
    units = {e["id"]: Unit(e["id"], str(e.get("definition", ""))) for e in tables[0] if "id" in e}
    kinds = {e["id"]: SourceKind(e["id"], str(e.get("definition", ""))) for e in tables[1] if "id" in e}
    return units, kinds


def _value_type(err: _Errors, where: str, raw: Any, unit: Any, units: Mapping, lists: Mapping) -> ValueType | None:
    if not isinstance(raw, dict):
        err.add(where, "value_type must be a mapping with a `kind`")
        return None
    kind = raw.get("kind")
    if kind not in KINDS:
        err.add(where, f"value_type.kind {kind!r} must be one of {', '.join(KINDS)}")
        return None
    optional = {"unbounded", "not_offered"} if kind == "number" else set()
    required = {"kind"}
    if kind in ("enum", "set"):
        optional = {"values", "values_from"}
    if kind == "set":
        required = {"kind", "unordered"}
    _keys(err, where, raw, required, optional)
    if kind == "set" and "unordered" in raw and not isinstance(raw["unordered"], bool):
        err.add(where, "unordered must be true or false")
    if kind in ("number", "range"):
        if unit is None:
            err.add(where, f"a {kind} facet needs a unit")
        elif unit not in units:
            err.add(where, f"unit {unit!r} is not registered in facets.yaml units")
    elif unit is not None:
        err.add(where, f"a {kind} facet takes no unit")
    values, values_from = raw.get("values"), raw.get("values_from")
    if kind in ("enum", "set"):
        if (values is None) == (values_from is None):
            err.add(where, f"a {kind} facet needs exactly one of values or values_from")
        if values is not None and (not isinstance(values, list) or not values
                                   or len(set(map(str, values))) != len(values)):
            err.add(where, "values must be a non-empty list without duplicates")
        if values_from is not None and values_from not in lists:
            err.add(where, f"values_from {values_from!r} is not a known list ({', '.join(sorted(lists))})")
    return ValueType(
        kind=kind,
        values=tuple(map(str, values)) if isinstance(values, list) else None,
        values_from=values_from,
        unbounded=bool(raw.get("unbounded", False)),
        not_offered=bool(raw.get("not_offered", False)),
        unordered=raw.get("unordered") is True,
    )


def _value_labels(err: _Errors, where: str, raw: Any, vt: ValueType | None,
                  lists: Mapping) -> tuple[tuple[str, str], ...]:
    """``value_labels``: a label for each named value of an enum or set facet."""
    if raw is None:
        return ()
    if vt is None or vt.kind not in ("enum", "set"):
        err.add(where, "value_labels is only for enum and set facets")
        return ()
    if not isinstance(raw, dict) or not all(
            isinstance(label, str) and label.strip() for label in raw.values()):
        err.add(where, "value_labels must map each value to a non-empty label")
        return ()
    allowed = set(vt.values) if vt.values is not None else None
    producer = lists.get(vt.values_from) if vt.values_from else None
    if allowed is None and producer is not None:
        allowed = set(producer())
    for value in raw:
        if allowed is not None and str(value) not in allowed:
            err.add(where, f"value_labels names {value!r}, which is not one of its values")
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()))


#: The longest sentence a ``not_applicable_to`` rule may carry.
MAX_NOT_APPLICABLE_SENTENCE = 120


def _not_applicable_to(err: _Errors, where: str, e: Mapping) -> dict[str, str]:
    """``not_applicable_to``: model class id to the sentence saying why the fact cannot exist."""
    raw = e.get("not_applicable_to")
    if raw is None:
        return {}
    if e.get("subject") != "model":
        err.add(where, "not_applicable_to applies only to a facet whose subject is model")
        return {}
    if e.get("id") == "model.class":
        err.add(where, "not_applicable_to cannot be set on model.class, which names the class")
        return {}
    if e.get("computed_by") is not None:
        err.add(where, "not_applicable_to cannot be set on a facet with computed_by")
        return {}
    if not isinstance(raw, dict) or not raw:
        err.add(where, "not_applicable_to must map a class id to a sentence")
        return {}
    from schema.classes import CLASS_BY_ID
    out: dict[str, str] = {}
    for class_id, sentence in raw.items():
        if class_id not in CLASS_BY_ID:
            err.add(where, f"not_applicable_to names {class_id!r}, which is not a model class")
        elif not isinstance(sentence, str) or not sentence.strip():
            err.add(where, f"not_applicable_to {class_id!r} needs a non-empty sentence")
        elif len(sentence) > MAX_NOT_APPLICABLE_SENTENCE:
            err.add(where, f"not_applicable_to {class_id!r} sentence is longer than "
                           f"{MAX_NOT_APPLICABLE_SENTENCE} characters")
        elif "\n" in sentence or "\r" in sentence:
            err.add(where, f"not_applicable_to {class_id!r} sentence has a line break")
        elif sentence != sentence.strip():
            err.add(where, f"not_applicable_to {class_id!r} sentence has surrounding whitespace")
        elif sentence[0].isupper():
            err.add(where, f"not_applicable_to {class_id!r} sentence starts with a capital letter")
        elif sentence.endswith("."):
            err.add(where, f"not_applicable_to {class_id!r} sentence ends with a full stop")
        else:
            out[class_id] = sentence
    return out


def _iso_day(value: Any) -> _calendar.date | None:
    """A day, as YAML gives it (a day or its ISO text); ``None`` for anything else, a time included.

    The calendar type itself, as ``epoch_versions`` uses: nothing here is compared with today.
    """
    if isinstance(value, str):
        try:
            value = _calendar.date.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, _calendar.datetime) or not isinstance(value, _calendar.date):
        return None
    return value


def _whole(value: Any, least: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def _words(value: Any) -> tuple[str, ...] | None:
    """A non-empty list of non-empty strings, else ``None``."""
    if not isinstance(value, list) or not value \
            or not all(isinstance(word, str) and word.strip() for word in value):
        return None
    return tuple(value)


def _load_conventions(err: _Errors, root: Path) -> dict[str, Convention]:
    """``conventions`` in facets.yaml (MODEL-646): ruled sentences a proof block may name."""
    out: dict[str, Convention] = {}
    seen: set[str] = set()
    for e in _read(root, "facets", "conventions", optional=True):
        id_ = e.get("id")
        where = f"facets.yaml conventions {id_!r}"
        before = len(err.items)
        _keys(err, where, e, {"id", "rule", "ruling", "sentence"}, set())
        if not isinstance(id_, str) or not id_.strip():
            err.add(where, "id must be a non-empty string")
        elif id_ in seen:
            err.add(where, "duplicate id")
        seen.add(str(id_))
        if e.get("rule") not in PROOF_CONVENTION_RULES:
            err.add(where, f"rule {e.get('rule')!r} is not one of {', '.join(PROOF_CONVENTION_RULES)}")
        sentence = e.get("sentence")
        if not isinstance(sentence, str) or not sentence.strip():
            err.add(where, "sentence must be a non-empty string")
        ruling = e.get("ruling")
        rwhere = f"{where} ruling"
        if not isinstance(ruling, dict):
            err.add(rwhere, "must be a mapping of by, on and ref")
            ruling = {}
        for k in sorted((k for k in ruling if isinstance(k, bool)), key=repr):
            err.add(rwhere, f'key {k!r} is refused: YAML reads a bare on: as a boolean; write it "on":')
        ruling = {k: v for k, v in ruling.items() if not isinstance(k, bool)}
        _keys(err, rwhere, ruling, {"by", "on", "ref"}, set())
        if "by" in ruling and (not isinstance(ruling["by"], str)
                               or ruling["by"] not in CONVENTION_OWNERS):
            err.add(rwhere, f"by {ruling['by']!r} is not an owner ({', '.join(sorted(CONVENTION_OWNERS))})")
        ruled_on = _iso_day(ruling.get("on"))
        if "on" in ruling and ruled_on is None:
            err.add(rwhere, "on must be an ISO day YYYY-MM-DD")
        ref = ruling.get("ref")
        if "ref" in ruling and (not isinstance(ref, str) or not ref.strip()):
            err.add(rwhere, "ref must be a non-empty string")
        if len(err.items) == before:
            out[id_] = Convention(id=id_, sentence=sentence, rule=e["rule"],
                                  ruled_by=ruling["by"], ruled_on=ruled_on, ref=ref)
    return out


def _proof(err: _Errors, where: str, e: Mapping, vt: ValueType | None, definition_version: int,
           epoch_versions: list[tuple[int, date]], conventions: Mapping[str, Convention],
           lists: Mapping) -> ProofSpec | None:
    """A facet's ``proof`` block (MODEL-646), or ``None`` when it has none or it is refused."""
    if "proof" not in e:
        return None
    raw = e["proof"]
    before = len(err.items)
    facet_id = str(e.get("id"))
    if e.get("subject") != "model":
        err.add(where, "proof applies only to a facet whose subject is model")
    if e.get("identity") is True:
        err.add(where, "proof cannot be set on an identity facet")
    if e.get("computed_by") is not None:
        err.add(where, "proof cannot be set on a facet with computed_by")
    if facet_id.startswith("licence."):
        err.add(where, "proof cannot be set on a licence facet")
    pwhere = f"{where} proof"
    if not isinstance(raw, dict):
        err.add(pwhere, "must be a mapping")
        return None
    _keys(err, pwhere, raw, {"opens", "rule", "conventions", "labels"},
          set().union(*_PROOF_RULE_KEYS.values()))
    rule = raw.get("rule")
    if "rule" in raw:
        if not isinstance(rule, str) or rule not in PROOF_TYPE_RULES:
            err.add(pwhere, f"rule {rule!r} is not one of {', '.join(PROOF_TYPE_RULES)}")
        elif vt is not None and PROOF_TYPE_RULES[rule] != vt.kind:
            err.add(pwhere, f"rule {rule!r} reads {PROOF_TYPE_RULES[rule]} facts; this facet is {vt.kind}")
    if rule == "tokens@1" and e.get("unit") != "tokens":
        err.add(pwhere, f"tokens@1 needs a facet whose unit is tokens, not {e.get('unit')!r}")

    opens = raw.get("opens")
    if "opens" in raw:
        if not _whole(opens, 2):
            err.add(pwhere, "opens must be a whole number of 2 or more")
        elif opens < definition_version:
            err.add(pwhere, f"opens {opens} is below definition_version {definition_version}")
        elif opens == definition_version and all(v != opens for v, _ in epoch_versions):
            err.add(pwhere, f"opens {opens} is the definition version, but epoch_versions holds "
                            "no entry for it")

    named = raw.get("conventions")
    if "conventions" in raw:
        if not isinstance(named, list) or not all(isinstance(c, str) for c in named):
            err.add(pwhere, "conventions must be a list of convention ids")
            named = []
        for n, id_ in enumerate(named):
            if id_ in named[:n]:
                err.add(pwhere, f"convention {id_!r} is named twice")
            elif id_ not in conventions:
                err.add(pwhere, f"convention {id_!r} is not registered")
    labels = _words(raw.get("labels"))
    if "labels" in raw and labels is None:
        err.add(pwhere, "labels must be a non-empty list of words")

    if rule != "tokens@1" and raw.keys() & _PROOF_RULE_KEYS["tokens@1"]:
        err.add(pwhere, "minimum and maximum apply only to tokens@1")
    if rule != "date@1" and raw.keys() & _PROOF_RULE_KEYS["date@1"]:
        err.add(pwhere, "not_before applies only to date@1")
    if rule != "set@1" and raw.keys() & _PROOF_RULE_KEYS["set@1"]:
        err.add(pwhere, "io, values and kind_labels apply only to set@1")

    bounds = {}
    for key in ("minimum", "maximum"):
        if key in raw and not _whole(raw[key], 1):
            err.add(pwhere, f"{key} must be a whole number of 1 or more")
        elif key in raw:
            bounds[key] = raw[key]
    if len(bounds) == 2 and bounds["minimum"] >= bounds["maximum"]:
        err.add(pwhere, "minimum must be below maximum")
    not_before = _iso_day(raw.get("not_before"))
    if "not_before" in raw and not_before is None:
        err.add(pwhere, "not_before must be an ISO day YYYY-MM-DD")

    io, values, kind_labels = (), (), ()
    if rule == "set@1":
        for key in ("io", "values"):
            if key not in raw:
                err.add(pwhere, f"missing required field {key!r}")
        if "io" in raw:
            io = _words(raw["io"])
            if io is None:
                err.add(pwhere, "io must be a non-empty list of words")
        if "kind_labels" in raw:
            kind_labels = raw["kind_labels"]
            if not isinstance(kind_labels, list) \
                    or not all(isinstance(w, str) and w.strip() for w in kind_labels):
                err.add(pwhere, "kind_labels must be a list of words")
            kind_labels = tuple(kind_labels) if isinstance(kind_labels, list) else ()
        if "values" in raw:
            values = _proof_values(err, pwhere, raw["values"], vt, lists)

    if len(err.items) > before:
        return None
    return ProofSpec(opens=opens, rule=rule, conventions=tuple(named), labels=labels,
                     values=values, io=io, kind_labels=kind_labels,
                     minimum=bounds.get("minimum"), maximum=bounds.get("maximum"),
                     not_before=not_before)


def _proof_values(err: _Errors, pwhere: str, raw: Any, vt: ValueType | None,
                  lists: Mapping) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """A set proof's ``values``: every allowed value of the facet, each with its words."""
    allowed = None
    if vt is not None and vt.values is not None:
        allowed = set(vt.values)
    elif vt is not None and lists.get(vt.values_from) is not None:
        allowed = set(lists[vt.values_from]())
    if allowed is None:
        err.add(pwhere, "set@1 needs a facet with a closed list of values")
        return ()
    if not isinstance(raw, dict):
        err.add(pwhere, "values must map each allowed value to its words")
        return ()
    if set(map(str, raw)) != allowed or len(raw) != len(allowed):
        err.add(pwhere, "values must name exactly the facet's allowed values")
    out = []
    for value, words in raw.items():
        if _words(words) is None:
            err.add(pwhere, f"values {value!r} needs at least one word")
        else:
            out.append((str(value), tuple(words)))
    return tuple(out)


def _load_relations(err: _Errors, root: Path, facets: Mapping[str, Facet]) -> tuple[Relation, ...]:
    """``relations`` in facets.yaml (MODEL-646): two token facts of one model and their order."""
    out: list[Relation] = []
    seen: dict[tuple, int] = {}
    for n, e in enumerate(_read(root, "facets", "relations", optional=True), 1):
        where = f"facets.yaml relations {n}"
        before = len(err.items)
        _keys(err, where, e, {"left", "op", "right"}, set())
        if isinstance(e.get("left"), str) and e.get("left") == e.get("right"):
            err.add(where, "relates a fact to itself")
        written = tuple(repr(e.get(side)) for side in ("left", "op", "right"))
        if written in seen:
            err.add(where, f"repeats relations {seen[written]}")
        seen.setdefault(written, n)
        if "op" in e and e["op"] not in RELATION_OPS:
            err.add(where, f"op {e['op']!r} must be {' or '.join(RELATION_OPS)}")
        sides = [facets.get(e.get(side)) if isinstance(e.get(side), str) else None
                 for side in ("left", "right")]
        if not all(f is not None and f.proof is not None and f.proof.rule == "tokens@1"
                   for f in sides):
            err.add(where, "both facets need a tokens@1 proof")
        if len(err.items) == before:
            out.append(Relation(left=e["left"], op=e["op"], right=e["right"]))
    return tuple(out)


def _load_facets(err: _Errors, root: Path, units: Mapping, kinds: Mapping, lists: Mapping,
                 conventions: Mapping[str, Convention]) -> dict[str, Facet]:
    entries = _read(root, "facets", "facets")
    _unique(err, "facets.yaml", entries, FACET_ID, "dotted snake_case, such as model.context_window")
    required = {"id", "subject", "value_type", "definition", "tier", "risk", "permitted_source_kinds"}
    optional = {
        "unit", "parameter", "required_qualifiers", "computed_by", "addressable",
        "label", "value_labels", "better", "identity", "definition_version",
        "epoch_versions", "not_applicable_to", "proof",
    }
    out: dict[str, Facet] = {}
    for e in entries:
        where = f"facets.yaml {e.get('id')!r}"
        _keys(err, where, e, required, optional)
        _described(err, where, e, MIN_DEFINITION_WORDS)
        for field_, allowed in (("subject", SUBJECTS), ("tier", TIERS), ("risk", RISKS)):
            if e.get(field_) not in allowed:
                err.add(where, f"{field_} {e.get(field_)!r} must be one of {', '.join(allowed)}")
        vt = _value_type(err, where, e.get("value_type"), e.get("unit"), units, lists)
        psk = e.get("permitted_source_kinds")
        if not isinstance(psk, list) or not psk:
            err.add(where, "permitted_source_kinds must be a non-empty list")
            psk = []
        for k in psk:
            if k not in kinds:
                err.add(where, f"permitted source kind {k!r} is not registered in facets.yaml source_kinds")
        param = e.get("parameter")
        parameter = None
        if param is not None:
            if not isinstance(param, dict) or set(param) != {"name", "values_from"}:
                err.add(where, "parameter must be {name, values_from}")
            elif param["values_from"] not in lists:
                err.add(where, f"parameter values_from {param['values_from']!r} is not a known list")
            else:
                parameter = Parameter(str(param["name"]), str(param["values_from"]))
        label = e.get("label")
        if label is not None and (not isinstance(label, str) or not label.strip()):
            err.add(where, "label must be a non-empty string")
            label = None
        value_labels = _value_labels(err, where, e.get("value_labels"), vt, lists)
        rq = e.get("required_qualifiers", [])
        if not isinstance(rq, list) or not all(isinstance(q, str) for q in rq):
            err.add(where, "required_qualifiers must be a list of names")
            rq = []
        better = e.get("better")
        if vt is not None and vt.kind == "number":
            if better not in BETTER:
                err.add(where, f"a number facet needs better: one of {', '.join(BETTER)}")
                better = None
        elif better is not None:
            err.add(where, "better applies only to a number facet")
            better = None
        addressable = e.get("addressable", True)
        if not isinstance(addressable, bool):
            err.add(where, "addressable must be true or false")
            addressable = True
        identity = e.get("identity", False)
        if not isinstance(identity, bool):
            err.add(where, "identity must be true or false")
            identity = False
        definition_version = e.get("definition_version", 1)
        if isinstance(definition_version, bool) or not isinstance(definition_version, int) \
                or definition_version < 1:
            err.add(where, "definition_version must be a whole number of 1 or more")
            definition_version = 1
        epoch_versions: list[tuple[int, date]] = []
        for item in e.get("epoch_versions") or ():
            version = item.get("version") if isinstance(item, Mapping) else None
            since = item.get("since") if isinstance(item, Mapping) else None
            # The calendar type itself, not the module's ``date`` (the Worker's frozen clock
            # replaces that one): a registry day is never compared with today here.
            if isinstance(since, str):
                try:
                    since = _calendar.date.fromisoformat(since)
                except ValueError:
                    since = None
            if isinstance(version, bool) or not isinstance(version, int) \
                    or not 2 <= version <= definition_version \
                    or not isinstance(since, _calendar.date) \
                    or set(item) != {"version", "since"} \
                    or (epoch_versions and (version <= epoch_versions[-1][0]
                                            or since <= epoch_versions[-1][1])):
                err.add(where, "epoch_versions: each entry is {version, since}, a definition "
                               "version from 2 up and its ISO day, both rising")
                epoch_versions = []
                break
            epoch_versions.append((version, since))
        not_applicable_to = _not_applicable_to(err, where, e)
        proof = _proof(err, where, e, vt, definition_version, epoch_versions, conventions, lists)
        if vt is None or not isinstance(e.get("id"), str):
            continue
        out.setdefault(e["id"], Facet(
            id=e["id"], subject=e.get("subject"), value_type=vt,
            definition=" ".join(str(e.get("definition", "")).split()),
            tier=e.get("tier"), risk=e.get("risk"), permitted_source_kinds=tuple(psk),
            unit=e.get("unit"), parameter=parameter, required_qualifiers=tuple(rq),
            computed_by=e.get("computed_by"), addressable=addressable,
            label=label, value_labels=value_labels, better=better, identity=identity,
            definition_version=definition_version, epoch_versions=tuple(epoch_versions),
            not_applicable_to=MappingProxyType(not_applicable_to), proof=proof,
            preference_values=(
                tuple(sorted(lists[vt.values_from]()))
                if (
                    vt.kind == "enum"
                    and vt.values_from in lists
                    and lists[vt.values_from] is not None
                )
                else vt.values
            ),
        ))
    return out


def _sourced(err: _Errors, where: str, raw: Any, extra: set[str] = frozenset()) -> dict | None:
    """`unknown`, or a mapping with a value, an https source and a read date."""
    if raw == "unknown":
        return None
    if not isinstance(raw, dict):
        err.add(where, "must be `unknown` or a mapping with value, source and read")
        return None
    _keys(err, where, raw, {"value", "source", "read"}, {"note"} | set(extra))
    if "source" in raw and not _https(raw["source"]):
        err.add(where, "source must be an https URL")
    if "read" in raw and not _iso_date(raw["read"]):
        err.add(where, "read must be a date YYYY-MM-DD")
    return raw


def _lab_ids(root: Path) -> set[str] | None:
    """Lab ids in ``labs.yaml`` beside the registry files, or ``None`` when there is none.

    The public checkout has no ``labs.yaml`` (it is private data), so there a provider's
    ``lab`` gets the format check only; with the labs registry loaded it must name a known lab.
    """
    path = root / "labs.yaml"
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = data.get("labs") if isinstance(data, dict) else None
    return {str(r.get("id")) for r in rows or [] if isinstance(r, dict)}


def _load_providers(err: _Errors, root: Path) -> dict[str, Provider]:
    entries = _read(root, "providers", "providers")
    _unique(err, "providers.yaml", entries, KEBAB_ID, "kebab-case")
    required = {"id", "name", "url", "kind", "jurisdiction", "attestations"}
    availability: set[str] | None = None
    lab_ids = _lab_ids(root)
    out: dict[str, Provider] = {}
    for e in entries:
        where = f"providers.yaml {e.get('id')!r}"
        _keys(err, where, e, required, {"v1_availability_field", "lab", "trust_centre",
                                           "trust_centre_checked", "trust_centre_searched"})
        trust_centre = e.get("trust_centre")
        checked = e.get("trust_centre_checked")
        searched = e.get("trust_centre_searched")
        if trust_centre is not None and trust_centre != "none":
            err.add(where, "trust_centre must be `none` when present")
            trust_centre = None
        elif trust_centre == "none":
            if not _iso_date(checked):
                err.add(where, "trust_centre `none` needs trust_centre_checked as an ISO date")
                trust_centre = None
            elif _wall_clock_is_trusted() \
                    and date.fromisoformat(str(checked)) > _utc_today():
                err.add(where, "trust_centre_checked must not be in the future")
                trust_centre = None
            if not (isinstance(searched, list) and searched and all(_https(u) for u in searched)):
                err.add(where, "trust_centre `none` needs trust_centre_searched as a non-empty list of https URLs")
                trust_centre = None
        elif checked is not None or searched is not None:
            err.add(where, "trust_centre_checked and trust_centre_searched need trust_centre: none")
        lab = e.get("lab")
        if lab is not None:
            if not isinstance(lab, str) or not KEBAB_ID.fullmatch(lab):
                err.add(where, "lab must be a kebab-case lab id")
                lab = None
            elif e.get("kind") != "lab_api":
                err.add(where, "lab is allowed only on a lab_api provider")
                lab = None
            elif lab_ids is not None and lab not in lab_ids:
                err.add(where, f"lab {lab!r} is not in labs.yaml")
                lab = None
        if not _https(e.get("url")):
            err.add(where, "url must be an https URL")
        if e.get("kind") not in PROVIDER_KINDS:
            err.add(where, f"kind {e.get('kind')!r} must be one of {', '.join(PROVIDER_KINDS)}")
        field_ = e.get("v1_availability_field")
        if field_ is not None:
            if availability is None:
                from schema.availability import Availability, PlatformEntry
                availability = {n for n, f in Availability.model_fields.items() if f.annotation is PlatformEntry}
            if field_ not in availability:
                err.add(where, f"v1_availability_field {field_!r} is not a platform field on Availability")
        j = _sourced(err, f"{where} jurisdiction", e.get("jurisdiction"), {"entity", "shown_by", "basis"})
        jurisdiction = Jurisdiction()
        if j is not None:
            if not COUNTRY.match(str(j.get("value", ""))):
                err.add(f"{where} jurisdiction", "value must be an ISO 3166-1 alpha-2 code")
            if j.get("shown_by") not in SHOWN_BY:
                err.add(f"{where} jurisdiction", f"shown_by must be one of {', '.join(SHOWN_BY)}")
            if j.get("basis") not in BASES:
                err.add(f"{where} jurisdiction", f"basis must be one of {', '.join(BASES)}")
            if not j.get("entity"):
                err.add(f"{where} jurisdiction", "entity must name the contracting entity")
            jurisdiction = Jurisdiction(
                value=str(j.get("value")), source=j.get("source"), read=str(j.get("read")),
                note=str(j.get("note", "")), entity=str(j.get("entity", "")),
                shown_by=str(j.get("shown_by", "")), basis=str(j.get("basis", "")))
        attestations: dict[str, Sourced] = {}
        raw_att = e.get("attestations")
        if not isinstance(raw_att, dict):
            err.add(where, "attestations must be a mapping of name to `unknown` or a sourced value")
            raw_att = {}
        for name, raw in raw_att.items():
            a = _sourced(err, f"{where} attestation {name!r}", raw)
            attestations[str(name)] = Sourced() if a is None else Sourced(
                value=str(a.get("value")), source=a.get("source"), read=str(a.get("read")),
                note=str(a.get("note", "")))
        if isinstance(e.get("id"), str):
            out.setdefault(e["id"], Provider(
                id=e["id"], name=str(e.get("name", "")), url=str(e.get("url", "")),
                kind=str(e.get("kind", "")), jurisdiction=jurisdiction,
                attestations=MappingProxyType(attestations), v1_availability_field=field_,
                lab=lab, trust_centre=trust_centre,
                trust_centre_checked=str(checked) if trust_centre else None,
                trust_centre_searched=tuple(searched) if trust_centre else ()))
    return out


def _load_vendors(err: _Errors, root: Path, providers: Mapping[str, Provider]) -> dict[str, Vendor]:
    """`subscription_vendors` in providers.yaml (MODEL-205). Absent means none."""
    entries = _parse(root / "providers.yaml").get("subscription_vendors", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        err.add("providers.yaml", "`subscription_vendors` must be a list of mappings")
        return {}
    _unique(err, "providers.yaml subscription_vendors", entries, KEBAB_ID, "kebab-case")
    out: dict[str, Vendor] = {}
    for e in entries:
        where = f"providers.yaml subscription vendor {e.get('id')!r}"
        _keys(err, where, e, {"id", "name", "url"}, {"note"})
        if not _https(e.get("url")):
            err.add(where, "url must be an https URL")
        if e.get("id") in providers:
            err.add(where, "id is already a provider: a vendor sells plans only")
        if isinstance(e.get("id"), str):
            out.setdefault(e["id"], Vendor(
                id=e["id"], name=str(e.get("name", "")), url=str(e.get("url", "")),
                note=str(e.get("note", ""))))
    return out


def _load_harnesses(err: _Errors, root: Path) -> dict[str, Harness]:
    entries = _read(root, "harnesses", "harnesses")
    _unique(err, "harnesses.yaml", entries, KEBAB_ID, "kebab-case")
    out: dict[str, Harness] = {}
    for e in entries:
        where = f"harnesses.yaml {e.get('id')!r}"
        _keys(err, where, e, {"id", "name", "url", "versions"}, {"url_note"})
        url = e.get("url")
        if url is None and not e.get("url_note"):
            err.add(where, "a harness with no public url needs a url_note saying why")
        elif url is not None and not _https(url):
            err.add(where, "url must be an https URL or null")
        records: list[HarnessVersion] = []
        versions = e.get("versions")
        if not isinstance(versions, list) or not versions:
            err.add(where, "versions must be a non-empty list")
            versions = []
        for v in versions:
            if not isinstance(v, dict):
                err.add(where, "each version must be a mapping")
                continue
            vid = v.get("id")
            vwhere = f"{where} version {vid!r}"
            _keys(err, vwhere, v, {"id", "source", "read"}, {"note"})
            if not re.fullmatch(rf"{re.escape(str(e.get('id')))}@\d+\.\d+", str(vid)):
                err.add(vwhere, "version id must be canonical name@major.minor")
            if v.get("source") is not None and not _https(v.get("source")):
                err.add(vwhere, "source must be an https URL or null")
            if v.get("source") is None and url is not None:
                err.add(vwhere, "a version of a public harness needs a source")
            if not _iso_date(v.get("read")):
                err.add(vwhere, "read must be a date YYYY-MM-DD")
            records.append(HarnessVersion(str(vid), v.get("source"), str(v.get("read")), str(v.get("note", ""))))
        if len({r.id for r in records}) != len(records):
            err.add(where, "duplicate version id")
        if isinstance(e.get("id"), str):
            out.setdefault(e["id"], Harness(
                id=e["id"], name=str(e.get("name", "")), url=url,
                version_records=tuple(records), url_note=str(e.get("url_note", ""))))
    return out


def _load_domains(err: _Errors, root: Path) -> dict[str, Domain]:
    entries = _read(root, "domains", "domains")
    _unique(err, "domains.yaml", entries, SNAKE_ID, "snake_case")
    out: dict[str, Domain] = {}
    for e in entries:
        where = f"domains.yaml {e.get('id')!r}"
        _keys(err, where, e, {"id", "name", "definition"}, {"proxy_only", "default_benchmark"})
        _described(err, where, e, MIN_DEFINITION_WORDS)
        if not isinstance(e.get("proxy_only", False), bool):
            err.add(where, "proxy_only must be true or false")
        default = e.get("default_benchmark")
        if default is not None and not (isinstance(default, str) and SNAKE_ID.match(default)):
            err.add(where, "default_benchmark must be a snake_case benchmark id")
        if isinstance(e.get("id"), str):
            out.setdefault(e["id"], Domain(
                id=e["id"], name=str(e.get("name", "")),
                definition=" ".join(str(e.get("definition", "")).split()),
                proxy_only=e.get("proxy_only", False) is True,
                default_benchmark=e.get("default_benchmark") if isinstance(
                    e.get("default_benchmark"), str) else None))
    return out


def _load_refinements(
    err: _Errors,
    root: Path,
    domains: Mapping[str, Domain],
    model_classes: frozenset[str],
) -> dict[tuple[str, str], Refinement]:
    entries = _read(root, "refinements", "refinements")
    out: dict[tuple[str, str], Refinement] = {}
    for entry in entries:
        id_ = entry.get("id")
        parent = entry.get("parent_domain")
        where = f"refinements.yaml {parent!r}/{id_!r}"
        _keys(
            err,
            where,
            entry,
            {"id", "parent_domain", "kind", "name", "definition", "eligible_classes"},
            set(),
        )
        if not isinstance(id_, str) or not SNAKE_ID.fullmatch(id_):
            err.add(where, "id must be snake_case")
        if parent != "any" and parent not in domains:
            err.add(where, f"parent_domain {parent!r} is not registered in domains.yaml")
        if entry.get("kind") not in REFINEMENT_KINDS:
            err.add(where, f"kind {entry.get('kind')!r} must be one of {', '.join(REFINEMENT_KINDS)}")
        if not isinstance(entry.get("name"), str) or not entry.get("name", "").strip():
            err.add(where, "name must be a non-empty string")
        eligible_classes = entry.get("eligible_classes")
        if (
            not isinstance(eligible_classes, list)
            or not eligible_classes
            or not all(isinstance(class_id, str) for class_id in eligible_classes)
            or len(set(eligible_classes)) != len(eligible_classes)
        ):
            err.add(where, "eligible_classes must be a non-empty list without duplicates")
            eligible_classes = []
        for class_id in eligible_classes:
            if class_id not in model_classes:
                err.add(
                    where,
                    f"eligible_classes names unregistered model class {class_id!r}",
                )
        _described(err, where, entry, MIN_DEFINITION_WORDS)
        key = (str(parent), str(id_))
        if key in out:
            err.add(where, "duplicate id within parent_domain")
            continue
        if not isinstance(id_, str) or not isinstance(parent, str):
            continue
        out[key] = Refinement(
            id=id_,
            parent_domain=parent,
            kind=entry.get("kind"),
            name=str(entry.get("name", "")),
            definition=" ".join(str(entry.get("definition", "")).split()),
            eligible_classes=tuple(eligible_classes),
        )
    return out


def _load_families(err: _Errors, entries: list[dict]) -> dict[str, Family]:
    _unique(err, "families.yaml", entries, FAMILY_ID, "lab/family, such as anthropic/claude-opus")
    out: dict[str, Family] = {}
    for e in entries:
        where = f"families.yaml {e.get('id')!r}"
        _keys(err, where, e, {"id", "name", "prefix"}, set())
        id_, prefix = e.get("id"), e.get("prefix")
        if not isinstance(e.get("name"), str) or not e.get("name", "").strip():
            err.add(where, "name must be a non-empty string")
        if not isinstance(id_, str) or not isinstance(prefix, str):
            err.add(where, "id and prefix must be strings")
            continue
        lab = id_.partition("/")[0]
        if not prefix.startswith(lab + "/") or prefix == lab + "/":
            err.add(where, f"prefix must start with {lab}/ and name more than the lab")
        out.setdefault(id_, Family(id=id_, name=str(e.get("name")), prefix=prefix))
    return out


def load(root: Path | None = None, *, repo_root: Path | None = None) -> Registry:
    """Read and validate every registry file under `root` (default `registry/`).

    Raises `RegistryError` listing every problem found, not just the first.
    `repo_root` is where file-backed lists (benchmark pages, hardware SKUs) are
    read from; it defaults to this repository.
    """
    global _PARSED
    root = Path(root) if root is not None else REGISTRY_DIR
    repo_root = Path(repo_root) if repo_root is not None else REPO_ROOT
    _PARSED = {}
    try:
        return _load_registry(root, repo_root)
    finally:
        _PARSED = None


def _load_registry(root: Path, repo_root: Path) -> Registry:
    with private_errors(root, error_type=RegistryError):
        err = _Errors(root)
        raw = {
            "providers": _read(root, "providers", "providers"),
            "harnesses": _read(root, "harnesses", "harnesses"),
            "domains": _read(root, "domains", "domains"),
            "refinements": _read(root, "refinements", "refinements"),
            "families": _read(root, "families", "families"),
        }
        lists = _named_lists(repo_root, raw)
        units, kinds = _load_units_and_kinds(err, root)
        conventions = _load_conventions(err, root)
        facets = _load_facets(err, root, units, kinds, lists, conventions)
        relations = _load_relations(err, root, facets)
        providers = _load_providers(err, root)
        vendors = _load_vendors(err, root, providers)
        harnesses = _load_harnesses(err, root)
        domains = _load_domains(err, root)
        model_classes = lists["model_classes"]()
        refinements = _load_refinements(err, root, domains, model_classes)
        families = _load_families(err, raw["families"])
        err.raise_if_any()
        return Registry(units=units, source_kinds=kinds, facets=facets, providers=providers,
                        harnesses=harnesses, domains=domains, refinements=refinements,
                        named_lists=lists, families=families, vendors=vendors,
                        conventions=conventions, relations=relations)


def use_root(root: Path) -> None:
    """Read the registry from `root` instead of this checkout (MODEL-246).

    A build over a composed data root (`pipeline.data_source.overlay`) holds
    registry data files that come from the private checkout. This module
    locates its files from its own path, which resolves through the links to the
    public checkout, so the build points it at the composed root explicitly.
    """
    global REPO_ROOT, REGISTRY_DIR
    REPO_ROOT = Path(root)
    REGISTRY_DIR = REPO_ROOT / "registry"
    default.cache_clear()


@cache
def default() -> Registry:
    """The repository's own registries, loaded once."""
    return load()


# Module-level shortcuts over the default registry. Other `decision` modules
# (the contract, the engine) call these rather than holding a Registry.
def facet(id_: str) -> Facet:
    return default().facet(id_)


def provider(id_: str) -> Provider:
    return default().provider(id_)


def plan_owner(id_: str) -> Provider | Vendor:
    return default().plan_owner(id_)


def harness(id_: str) -> Harness:
    return default().harness(id_)


def domain(id_: str) -> Domain:
    return default().domain(id_)
