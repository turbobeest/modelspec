"""The fill loop's vocabulary: ``registry/fill-loop.yaml``, read and checked (MODEL-645).

The file names the rungs of pages to look for, each fact's ladder of rungs and its two
switches, the (class, facet) pairs the loop skips, and the hosts that several labs share,
with the first path segments on each that are never a lab's own.
``parse`` collects every problem and raises one ``ConfigError``.
"""

from __future__ import annotations

import re
import string
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from decision.registry import Registry, UnknownIdError

PATH = "registry/fill-loop.yaml"
_TOP = frozenset({"schema_version", "rungs", "discovery", "facts", "not_applicable_skip",
                  "shared_hosts", "never_paths"})
_RUNG = frozenset({"id", "source_kind", "query"})
_FACT = frozenset({"facet", "searched", "read", "ladder"})
_SKIP = frozenset({"classes", "facets"})
_HOST = frozenset({"host", "lab_segments"})
_HOST_OPTIONAL = frozenset({"not_lab_segments"})
# The rung ids that ``record.covered`` and the run give their own meaning.
_RESERVED_RUNGS = ("registered", "discovery")
# What a search engine reads as an operator: a template must not widen or narrow a search.
_SEARCH_SYNTAX = re.compile(r"(?i:site:)|\bOR\b")


class ConfigError(ValueError):
    """``registry/fill-loop.yaml`` breaks one of its rules."""


@dataclass(frozen=True)
class Rung:
    id: str
    source_kind: str
    query: str  # holds {name}


@dataclass(frozen=True)
class FactScope:
    facet: str
    searched: bool
    read: bool
    ladder: tuple[str, ...]


@dataclass(frozen=True)
class Config:
    rungs: Mapping[str, Rung]
    discovery: str  # holds {name} and {lab}
    facts: Mapping[str, FactScope]
    skip: frozenset[tuple[str, str]]  # (class id, facet id)
    shared_hosts: Mapping[str, int]  # host -> path segments a lab owns; 0 = none
    never_paths: tuple[str, ...]
    # shared host -> lower-cased first path segments that are never a lab's own; a host
    # with none is absent
    not_lab_segments: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({}))


def _rows(errors: list[str], raw: Mapping, key: str, keys: frozenset[str],
          optional: frozenset[str] = frozenset()) -> list[Mapping]:
    value = raw.get(key)
    if not isinstance(value, list):
        errors.append(f"{key} is a list")
        return []
    rows: list[Mapping] = []
    for n, row in enumerate(value, 1):
        if not isinstance(row, Mapping):
            errors.append(f"{key} {n}: not a mapping")
        elif row.keys() - keys - optional:
            errors.append(
                f"{key} {n}: unknown keys {sorted(map(str, row.keys() - keys - optional))}")
        elif keys - row.keys():
            errors.append(f"{key} {n}: missing keys {sorted(keys - row.keys())}")
        else:
            rows.append(row)
    return rows


def _strings(errors: list[str], where: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        errors.append(f"{where} is a list of strings")
        return ()
    return tuple(value)


def _template(errors: list[str], where: str, template: str, fields: frozenset[str]) -> None:
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError:
        errors.append(f"{where} is not a template")
        return
    if any(field is not None and (field not in fields or spec or conversion)
           for _text, field, spec, conversion in parsed):
        errors.append(f"{where} holds a field other than "
                      + " and ".join(f"{{{name}}}" for name in sorted(fields, reverse=True)))
    if _SEARCH_SYNTAX.search(template):
        errors.append(f"{where} holds search syntax")


def parse(raw: object, registry: Registry) -> Config:
    """Validate the file's parsed content against ``registry`` and return its config."""
    if not isinstance(raw, Mapping):
        raise ConfigError("the file is a mapping")
    errors: list[str] = []
    if raw.keys() - _TOP:
        errors.append(f"unknown keys {sorted(map(str, raw.keys() - _TOP))}")
    for key in sorted(_TOP - raw.keys()):
        errors.append(f"missing key {key}")
    if "schema_version" in raw and (type(raw["schema_version"]) is not int
                                    or raw["schema_version"] != 1):
        errors.append("schema_version must be 1")
    if errors and not (_TOP <= raw.keys()):
        raise ConfigError("invalid " + PATH + ":\n  " + "\n  ".join(errors))

    from scripts.fill_loop.record import plain_id

    rungs: dict[str, Rung] = {}
    for row in _rows(errors, raw, "rungs", _RUNG):
        rid, kind, query = row["id"], row["source_kind"], row["query"]
        if not isinstance(rid, str):
            errors.append("a rung's id is a string")
            continue
        if not plain_id(rid):
            errors.append(f"rung {rid!r}: the id is not a plain id")
            continue
        if rid in _RESERVED_RUNGS:
            errors.append(f"rung {rid}: the id is reserved")
            continue
        if rid in rungs:
            errors.append(f"rung {rid}: repeated")
            continue
        if not isinstance(kind, str):
            errors.append(f"rung {rid}: source_kind is a string")
            continue
        if not isinstance(query, str) or "{name}" not in query:
            errors.append(f"rung {rid}: query holds {{name}}")
            query = str(query)
        else:
            _template(errors, f"rung {rid}: query", query, frozenset({"name"}))
        rungs[rid] = Rung(rid, kind, query)

    discovery = raw["discovery"]
    if not isinstance(discovery, str) or "{name}" not in discovery or "{lab}" not in discovery:
        errors.append("discovery holds {name} and {lab}")
    else:
        _template(errors, "discovery", discovery, frozenset({"name", "lab"}))

    from api.classes import CLASS_BY_ID

    facts: dict[str, FactScope] = {}
    for row in _rows(errors, raw, "facts", _FACT):
        fid = str(row["facet"])
        searched, read = row["searched"], row["read"]
        if fid in facts:
            errors.append(f"fact {fid}: repeated")
            continue
        if not isinstance(searched, bool) or not isinstance(read, bool):
            errors.append(f"fact {fid}: searched and read are true or false")
            continue
        ladder = _strings(errors, f"fact {fid}: ladder", row["ladder"])
        for rung_id in sorted({r for r in ladder if ladder.count(r) > 1}):
            errors.append(f"fact {fid}: ladder names rung {rung_id} twice")
        if read and not searched:
            errors.append(f"fact {fid}: read is true while searched is false")
        if searched and not ladder:
            errors.append(f"fact {fid}: a searched fact has a ladder")
        try:
            facet = registry.facet(fid)
        except UnknownIdError:
            errors.append(f"fact {fid}: the registry does not know the facet")
            facet = None
        if facet is not None and facet.computed_by is not None:
            errors.append(f"fact {fid}: a computed facet has nothing to find")
        if facet is not None and searched and facet.subject != "model":
            errors.append(f"fact {fid}: a searched fact's subject is model")
        for rung_id in ladder:
            if rung_id not in rungs:
                errors.append(f"fact {fid}: ladder names undefined rung {rung_id}")
            elif facet is not None and rungs[rung_id].source_kind not in facet.permitted_source_kinds:
                errors.append(f"fact {fid}: rung {rung_id} has a source_kind the facet does not permit")
        facts[fid] = FactScope(fid, searched, read, ladder)

    skip: set[tuple[str, str]] = set()
    skip_raw = raw["not_applicable_skip"]
    if not isinstance(skip_raw, Mapping) or skip_raw.keys() - _SKIP or _SKIP - skip_raw.keys():
        errors.append(f"not_applicable_skip holds exactly the keys {sorted(_SKIP)}")
    else:
        classes = _strings(errors, "not_applicable_skip classes", skip_raw["classes"])
        skip_facets = _strings(errors, "not_applicable_skip facets", skip_raw["facets"])
        for class_id in classes:
            if class_id not in CLASS_BY_ID:
                errors.append(f"not_applicable_skip names {class_id!r}, which is not a model class")
        for facet_id in skip_facets:
            try:
                registry.facet(facet_id)
            except UnknownIdError:
                errors.append(f"not_applicable_skip names {facet_id!r}, which the registry does not know")
        skip = {(c, f) for c in classes for f in skip_facets}

    hosts: dict[str, int] = {}
    not_lab: dict[str, frozenset[str]] = {}
    for row in _rows(errors, raw, "shared_hosts", _HOST, _HOST_OPTIONAL):
        host, segments = row["host"], row["lab_segments"]
        if not isinstance(host, str):
            errors.append("a shared host's host is a string")
        elif host in hosts:
            errors.append(f"host {host}: repeated")
        elif type(segments) is not int or segments not in (0, 1, 2):
            errors.append(f"host {host}: lab_segments is 0, 1 or 2")
        else:
            hosts[host] = segments
            never = row.get("not_lab_segments", [])
            if not isinstance(never, list) or not all(
                    isinstance(s, str) and s and "/" not in s for s in never):
                errors.append(f"host {host}: not_lab_segments is a list of path segments")
            elif never:
                not_lab[host] = frozenset(s.lower() for s in never)

    never_paths = _strings(errors, "never_paths", raw["never_paths"])

    if errors:
        raise ConfigError("invalid " + PATH + ":\n  " + "\n  ".join(errors))
    return Config(rungs=MappingProxyType(rungs), discovery=discovery,
                  facts=MappingProxyType(facts), skip=frozenset(skip),
                  shared_hosts=MappingProxyType(hosts), never_paths=never_paths,
                  not_lab_segments=MappingProxyType(not_lab))


def load(root: Path, registry: Registry) -> Config:
    """The repository's config."""
    from schema.yaml_loader import DuplicateKeyError, load_yaml_unique

    try:
        raw = load_yaml_unique((Path(root) / PATH).read_text(encoding="utf-8"))
    except DuplicateKeyError:
        raise ConfigError(f"{PATH} repeats a key") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot load {PATH}: {exc}") from exc
    return parse(raw, registry)
