"""Inventory filed records and legacy card claims without dropping invalid rows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from schema.benchmark import unknown_key_paths
from schema.yaml_loader import duplicate_key_diagnostics, load_yaml
from decision.labs import Lab
from decision.owner_ruling import RepeatedKeyError, loads
from decision.model import (
    evidence_verification_value,
    fact_verification_value,
    matching_value_hashes,
    unordered_facet,
    verification_row_counts,
)


def day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class Finding:
    id: str
    field: str
    rule: str
    severity: str = "error"


@dataclass
class Catalogue:
    models: dict[str, dict] = field(default_factory=dict)
    offerings: dict[str, dict] = field(default_factory=dict)
    labs: dict[str, Lab] = field(default_factory=dict)
    boards: dict[str, dict] = field(default_factory=dict)
    sources: dict[str, dict] = field(default_factory=dict)
    facts: list[dict] = field(default_factory=list)
    legacy: list[dict] = field(default_factory=list)
    claims: dict = field(default_factory=dict)
    served_counts: dict = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    # Authoring/storage diagnostics cover every file, independent of admission.
    inventory_findings: list[Finding] = field(default_factory=list)
    verifications: dict[tuple[str, str], dict] = field(default_factory=dict)
    # The verification log as read, kept after calibration for cited records.
    logged_verifications: dict[tuple[str, str], dict] = field(default_factory=dict)
    # MODEL-491: whether the audit reads the private data, so the retired rows stop counting.
    # The caller states it (``load(..., private=True)``); nothing looks it up.
    retire: bool = False


def _yaml_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            raise ValueError("missing front matter")
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        text = "\n".join(lines[1:end])
    return text


def load(root: Path, *, source_root: Path | None = None, private: bool = False) -> Catalogue:
    c = Catalogue(retire=private)

    def read(path):
        try:
            text = _yaml_text(path)
            line_offset = path.suffix == ".md"
            for item in duplicate_key_diagnostics(text):
                mark = item.problem_mark
                c.inventory_findings.append(Finding(
                    f"{path.relative_to(root)}:{mark.line + 1 + line_offset}:{mark.column + 1}",
                    "document", "duplicate_yaml_key",
                ))
            return load_yaml(text)
        except (ValueError, StopIteration, yaml.YAMLError, OSError):
            c.findings.append(Finding(str(path.relative_to(root)), "document", "parse"))
            return None

    source_path = root / "registry/sources.yaml"
    sources = read(source_path) if source_path.exists() else {}
    if not isinstance(sources, dict):
        c.findings.append(Finding("registry/sources.yaml", "sources", "parse"))
        sources = {}
    for row in (sources or {}).get("sources", []):
        if isinstance(row, dict) and row.get("id"):
            if row["id"] in c.sources:
                c.findings.append(Finding(row["id"], "id", "duplicate_id"))
            c.sources[row["id"]] = row
    for directory in ("registry", "premier"):
        for path in sorted((root / directory).rglob("*.yaml")):
            if path != source_path:
                read(path)
    from decision.log_segments import log_files

    # The legacy file, then its monthly segments in name order (MODEL-599); a finding names the
    # file it is in.
    for log in log_files(root / "verification/log.jsonl"):
        name = log.relative_to(root).as_posix()
        for index, line in enumerate(log.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                # The build's refusing reader (MODEL-554): a row that repeats a key, in any
                # spelling, is a finding and never counts as its last value.
                v = loads(line)
                if not verification_row_counts(v, retire=c.retire):
                    continue
                key = (v["target"]["kind"], v["target"]["id"])
                if key not in c.verifications or str(v["date"]) >= str(
                    c.verifications[key]["date"]
                ):
                    c.verifications[key] = v
            except RepeatedKeyError:
                c.findings.append(Finding(f"{name}:{index}", "record",
                                          "duplicate_json_key"))
            except (ValueError, KeyError, TypeError):
                c.findings.append(Finding(f"{name}:{index}", "record", "parse"))

    def add(table, id_, row):
        if id_ in table:
            c.findings.append(Finding(id_, "id", "duplicate_id"))
        table[id_] = row

    for path in sorted((root / "models").rglob("*.md")):
        if path.name in {"README.md", "LICENSE.md", "AUTHORING.md", "CONTRIBUTING.md"}:
            continue
        row = read(path)
        if not isinstance(row, dict) or not row.get("model_id"):
            c.findings.append(Finding(str(path.relative_to(root)), "model_id", "missing_id"))
            continue
        mid = row["model_id"]
        add(c.models, mid, row)
        _records(c, row.get("facts") or [], mid, "fact", row)
        _records(c, (row.get("benchmarks") or {}).get("evidence") or [], mid, "evidence", row)
        _legacy(c, row, mid)
    for path in sorted((root / "benchmarks").glob("*.md")):
        if path.name in {"README.md", "LICENSE.md", "AUTHORING.md", "CONTRIBUTING.md"}:
            continue
        row = read(path)
        if isinstance(row, dict) and row.get("id"):
            c.inventory_findings.extend(
                Finding(str(path.relative_to(root)), field, "unknown_benchmark_key")
                for field in unknown_key_paths(row)
            )
            add(c.boards, row["id"], row)
    for path in sorted((root / "offerings").rglob("*.yaml")):
        rows = read(path)
        if not isinstance(rows, list):
            c.findings.append(Finding(str(path.relative_to(root)), "offerings", "parse"))
            continue
        for row in rows:
            try:
                oid = (
                    f"{row['provider']}/subscription/{row['plan']}"
                    if "plan" in row
                    else f"{row['provider']}/{row['model']}/{row['region']}/{row['tier']}"
                )
                add(c.offerings, oid, row)
                _records(c, row.get("facts") or [], oid, "fact", row)
            except (KeyError, TypeError):
                c.findings.append(Finding(str(path.relative_to(root)), "offering", "missing_id"))
    if not c.models:
        c.findings.append(Finding("catalogue", "models", "empty_catalogue"))
    from scripts.data_trust.retention import inventory

    c.inventory_findings.extend(inventory(source_root if source_root is not None else root))
    return c


def _unordered(facet: Any) -> bool:
    """MODEL-416: an unordered set facet's verification binds its members, not their order."""
    from decision import registry

    try:
        return unordered_facet(registry.facet(str(facet)))
    except KeyError:
        return False


def cited(f: dict) -> bool:
    """A cite-only record (MODEL-411): provenance without machine verification."""
    return isinstance(f.get("citation"), dict) and f["citation"].get("status") == "cited"


def registered_cite_only(c: Catalogue, ref: Any) -> bool:
    """Whether a reference's REGISTERED source URL is cite-only.

    The audit decides this itself from the source registry and never from
    card-authored ``resolved_urls`` or a record's citation status.
    """
    from decision.retention import cite_only_status

    if not isinstance(ref, dict):
        return False
    url = (c.sources.get(ref.get("source_id")) or {}).get("url")
    # A malformed URL is not cite-only here: its record must still be verified.
    return bool(url) and cite_only_status(url) is True


def only_cite_only_sources(c: Catalogue, f: dict) -> bool:
    """True when the record has references and every registered source is cite-only."""
    refs = f.get("sources") or []
    return bool(refs) and all(registered_cite_only(c, ref) for ref in refs)


def retrieved_on(citation: dict, source_ids: set[str]) -> str | None:
    """The latest UTC retrieval day among the named citation sources, or None."""
    days = []
    for source in citation.get("sources") or []:
        if not isinstance(source, dict) or source.get("source_id") not in source_ids:
            continue
        when = source.get("retrieved_at")
        if when is None:
            continue
        try:
            parsed = when if isinstance(when, datetime) else datetime.fromisoformat(str(when))
        except ValueError:
            continue
        if parsed.tzinfo is not None:
            days.append(parsed.astimezone(UTC).date())
    return max(days).isoformat() if days else None


def _records(c, rows, subject, kind, parent, dated=None):
    for index, raw in enumerate(rows):
        if not isinstance(raw, dict):
            c.findings.append(Finding(f"{subject}#{index}", "record", "parse"))
            continue
        facet = raw.get("facet") if kind == "fact" else raw.get("benchmark_id")
        rid = raw.get("id") or (
            f"{subject}#evidence:{index}:{facet}"
            if kind == "evidence"
            else f"{subject}#{facet or index}"
        )
        v = c.verifications.get((kind, rid), raw.get("verification") or {})
        value = raw.get("value") if kind == "fact" else raw.get("score")
        read_date = raw.get("read_date") or raw.get("verified_at")
        if cited(raw):
            if only_cite_only_sources(c, raw):
                # MODEL-411: a fact cited only from registered cite-only sources is
                # dated by their retrieval, never by an old verification left in
                # frozen data; without a retrieval time it stays undated.
                ids = {ref["source_id"] for ref in raw["sources"]}
                v, read_date = {}, retrieved_on(raw["citation"], ids)
            else:
                # A registered retainable source still needs a verification of
                # this value, whatever the citation says (MODEL-422 review).
                v = c.verifications.get((kind, rid)) or c.logged_verifications.get((kind, rid))
                v, read_date = v or {}, None
        # A verification for another value must not reset the current value's age.
        # Hash what the verifier hashed: a dated price binds its period (MODEL-394).
        try:
            checked_value = (
                fact_verification_value(raw) if kind == "fact" else evidence_verification_value(raw)
            )
            recorded = (v.get("target") or {}).get("value_hash") if v else None
            if recorded and matching_value_hashes(
                    checked_value, [recorded],
                    unordered=kind == "fact" and _unordered(facet)):
                read_date = v.get("date") or read_date
            else:
                v = {}
        except (ValueError, TypeError):
            v = {}
        agreed = _dated_key(subject, rid, raw) if kind == "fact" and dated else None
        if agreed is not None and agreed in dated:
            # MODEL-491: an admitted retained-page correction or rule-16 confirmation is dated by
            # its logged agreement, through the build's own test; that day is authoritative, so no
            # logged verification can stand in for it.
            read_date = dated[agreed]
        c.facts.append(
            {
                **raw,
                "id": rid,
                "subject_id": subject,
                "field": facet,
                "kind": kind,
                "value": value,
                "read_date": read_date,
                # A cited record never presents as machine-verified (MODEL-411).
                "verification": {} if cited(raw) else v,
                "names": (parent.get("display_name") or subject, subject),
                "provider": parent.get("provider") or subject.split("/")[0],
            }
        )


def _legacy(c, card, mid):
    """Legacy scalar claims have no per-field citations; do not invent provenance.

    Empty values are unknown. Identity and editorial bookkeeping are not facts.
    Card-wide source links do not establish which source supports which value.
    """
    skip = {
        "facts",
        "sources",
        "model_id",
        "display_name",
        "name",
        "description",
        "guide",
        "downselect",
        "last_updated",
        "created_at",
        "updated_at",
        "card_author",
        "card_created",
        "card_updated",
        "card_schema_version",
    }

    def walk(value, prefix):
        if isinstance(value, dict):
            for key, child in value.items():
                if key not in skip and key != "evidence":
                    walk(child, f"{prefix}.{key}" if prefix else key)
        elif isinstance(value, list):
            for i, child in enumerate(value):
                walk(child, f"{prefix}.{i}")
        elif value is not None and value != "":
            c.facts.append(
                {
                    "id": f"{mid}#legacy:{prefix}",
                    "subject_id": mid,
                    "field": prefix,
                    "kind": "legacy",
                    "value": value,
                    "sources": [],
                    "read_date": None,
                    "verification": {},
                    "names": (card.get("display_name") or mid, mid),
                    "provider": mid.split("/")[0],
                }
            )

    walk(card, "")


def _dated_key(subject: str, rid: str, record: dict) -> tuple[str, str, str] | None:
    """``(subject, fact id, value hash)``: what an agreement date is keyed by, so a date never
    passes to another record with the same id, owner or value."""
    from decision.model import fact_verification_value, value_hash

    try:
        return subject, rid, value_hash(fact_verification_value(record))
    except (ValueError, TypeError):
        return None


def _agreement_dates(inputs, compiler) -> dict[tuple[str, str, str], str]:
    """``(subject, fact id, value hash)`` -> the UTC day of the logged agreement that an admitted
    retained-page correction (MODEL-573) or rule-16 confirmation (MODEL-491 E1) rests on, by the
    build's own tests (``retained_correction.agreement_day``, with the compiler's attempt log,
    ranked verdicts, sources and cutoff). Only a fact the build admitted is dated: the record the
    compiler kept for that subject and facet has the fact's id and value. A served correction
    carries no derivation, so the authored fact is read. A fact that fails its test is not
    dated. An admitted owner ruling on a retaining page (MODEL-607) is dated by the retrieval
    of the copies its ruling cites: the build admits it only when the ruling stands, and no
    verification row ever counts for it (the held-listing end row is not a verdict)."""
    from decision.owner_ruling import retaining_ruling, ruling_block
    from decision.retained_correction import agreement_day, is_confirmation, is_correction
    from decision.snapshot import SnapshotBuildError

    out: dict[tuple[str, str, str], str] = {}
    for row in [*inputs.models, *inputs.offerings, *inputs.subscriptions]:
        for fact in row.get("facts") or ():
            if not isinstance(fact, dict):
                continue
            agreed = is_correction(fact) or is_confirmation(fact)
            ruled = retaining_ruling(fact) and not agreed  # a logged agreement dates it first
            if not (ruled or agreed):
                continue
            rid, subject = fact.get("id"), (fact.get("subject") or {}).get("id")
            if not isinstance(rid, str) or not isinstance(subject, str):
                continue
            admitted = compiler.fact_records.get(subject, {}).get(str(fact.get("facet")))
            served = compiler.records.get(admitted) if admitted == rid else None
            key = _dated_key(subject, rid, fact)
            if served is None or key is None or _dated_key(subject, rid, served) != key:
                continue
            if ruled:
                ids = {str(i) for i in (ruling_block(fact) or {}).get("source_ids") or ()}
                read = retrieved_on({"sources": fact.get("sources") or []}, ids)
                if read is not None:
                    out[key] = read
                continue
            try:
                day = agreement_day(fact, subject, log=compiler._clearing_log(),
                                    verdicts=compiler.log, sources=compiler.sources,
                                    cutoff=compiler._clearing_cutoff(),
                                    clearings=compiler.quarantine_clearings,
                                    history=compiler.inputs.clearing_history)
            except (SnapshotBuildError, ValueError, KeyError, TypeError, AttributeError):
                day = None  # an unreadable record stays undated
            if day is not None:
                out[key] = day.isoformat()
    return out


def calibrate(c: Catalogue, root: Path, registry, as_of: date) -> None:
    """Use the serving collector and compiler, including their admission rules.

    No premier restriction: the audit covers all callable catalogue candidates,
    archive records and subscription facts, not just the featured lineup.
    """
    from decision.excluded import excluded_sources
    from decision.snapshot import _compile, collect_repo
    from scripts.accuracy import _latest_collected_claims

    from pipeline.load import LoadError

    try:
        inputs = collect_repo(root, private=c.retire)
    except (LoadError, yaml.YAMLError):
        c.legacy, c.facts = c.facts, []
        c.findings.append(Finding("snapshot", "build", "snapshot_build"))
        return
    compiler = _compile(inputs, registry, excluded_sources(), as_of, False)
    # Successful serving compilation supersedes diagnostics on ignored prose,
    # files outside the collector globs, and records admission kept back.
    c.findings = [] if inputs.models else [Finding("catalogue", "models", "empty_catalogue")]
    admitted = set(compiler.records)
    c.legacy = [f for f in c.facts if f["id"] not in admitted]
    c.facts = []
    c.logged_verifications = c.verifications
    c.verifications = {}  # The compiler already selected the winning value-hash verification.
    c.labs = {f"lab:{lab_id}": lab for lab_id, lab in compiler.labs.items()}
    c.models = {m["id"]: c.models[m["id"]] for m in inputs.models}
    c.offerings = {}
    for o in [*inputs.offerings, *inputs.subscriptions]:
        oid = (
            f"{o['provider']}/subscription/{o['plan']}"
            if "plan" in o
            else f"{o['provider']}/{o['model']}/{o['region']}/{o['tier']}"
        )
        c.offerings[oid] = o
    dated = _agreement_dates(inputs, compiler)
    for rid, raw in sorted(compiler.records.items()):
        # Hardware retains vendor specifications without independent fact verification.
        if raw.get("kind") == "hardware":
            continue
        kind = "fact" if "facet" in raw else "evidence"
        subject = raw["subject"]["id"]
        parent = c.models.get(subject) or c.offerings.get(subject) or {}
        _records(c, [{**raw, "id": rid}], subject, kind, parent, dated)
    c.claims = {
        (claim.target.kind, claim.target.id): claim
        for claim in _latest_collected_claims(root / "verification/queue/events.jsonl")
    }
    c.served_counts = {
        "facts": sum(f["kind"] == "fact" for f in c.facts),
        "evidence": sum(f["kind"] == "evidence" for f in c.facts),
        "models": len(inputs.models),
        "offerings": len(inputs.offerings) + len(inputs.subscriptions),
        "sources": len(inputs.sources),
        "benchmark_vocabulary": len(inputs.benchmark_domains),
        "facet_vocabulary": len(registry.facets()),
        "unit_vocabulary": len(registry.units()),
        "domain_vocabulary": len(registry.domains()),
    }
