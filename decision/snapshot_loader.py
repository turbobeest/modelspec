"""Lightweight runtime snapshot loader for the Worker and decision clients (MODEL-684).

Verifies snapshot content hashes and HMAC-SHA256 (or pinned Ed25519) signatures,
unpacks columnar record tables, and builds the in-memory bitset index without
importing any offline compiler, card-loading, or repository-reading modules.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import json
import math
import os
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from decision.fact_state import (
    FACT_STATES,
    NOT_APPLICABLE,
    FactState,
    does_not_apply,
    has_value,
)
from decision.json_stream import JSONStreamReader

FORMAT = "modelspec.decision-snapshot"
FORMAT_VERSION = 2
KEY_ENV = "MODELSPEC_SNAPSHOT_KEY"
SIGNATURE_ALG = "hmac-sha256"
ED25519_KEY_ENV = "MODELSPEC_SNAPSHOT_ED25519_KEY"
ED25519_SIGNATURE_ALG = "ed25519"
PUBLIC_KEY_SET_PATH = Path(__file__).with_name("snapshot_keys.json")
UNPROVISIONED_SIGNATURE_STATUS = "unsigned (ed25519 key not yet provisioned)"

Lifecycle = Literal["active", "deprecated", "retired"]
Directness = Literal["direct", "proxy"]
LIFECYCLES = ("active", "deprecated", "retired")

#: A number facet may hold these literals instead of a number (MODEL-133).
UNBOUNDED = "unbounded"
NOT_OFFERED = "not_offered"


# ── errors ─────────────────────────────────────────────────────────────────


class SnapshotError(ValueError):
    """A snapshot could not be built or read."""


class SnapshotBuildError(SnapshotError):
    """The inputs cannot make a snapshot."""


class SnapshotIntegrityError(SnapshotError):
    """A snapshot file failed its format, hash or signature check."""



@dataclass(frozen=True)
class FactValue:
    state: FactState
    value: Any = None
    sources: tuple[str, ...] = ()
    record_id: str | None = field(default=None, compare=False)
    #: The fact's ``measurement`` block when ModelSpec measured it (MODEL-212).
    measurement: Mapping[str, Any] | None = field(default=None, compare=False)

    @property
    def interval(self) -> tuple[float, float] | None:
        """The 95% interval of a measured median, or ``None``."""
        if self.measurement is None:
            return None
        low, high = self.measurement["interval"]
        return float(low), float(high)


UNKNOWN = FactValue("unknown")


@dataclass(frozen=True)
class EvidenceValue:
    benchmark_id: str
    version: str | None
    subcategory: str | None
    value: float
    unit: str | None
    measured_by: str | None
    effort: str | None
    harness: str | None
    #: The evidence date; ``None`` when the source gave less than a full date.
    date: date | None
    source_ids: tuple[str, ...]
    verified: bool = True
    #: Set by ``evidence_for_domain`` only: how directly the benchmark measures
    #: the domain asked about. An addition to the agreed field list.
    directness: Directness | None = None
    record_id: str | None = field(default=None, compare=False)
    date_type: str | None = None
    source_snapshot: str | None = None
    interval: tuple[float, float] | None = None
    n: int | None = None
    quality_flags: tuple[str, ...] = ()
    cited: bool = False

    @property
    def admitted(self) -> bool:
        return self.verified or self.cited


@dataclass(frozen=True)
class CapabilityEstimateValue:
    value: float
    low: float
    high: float
    sd: float


@dataclass(frozen=True)
class CapabilityDriverValue:
    record_id: str
    benchmark_id: str
    version: str | None
    loading: float
    weight: float
    recency_weight: float


@dataclass(frozen=True)
class RefinementEstimateValue:
    """A nested refinement estimate and how many tagged measurements moved it."""

    estimate: CapabilityEstimateValue
    #: 0 means no refinement evidence: the parent estimate, widened.
    evidence_count: int


def refinement_fallback_value(base: Any, prior_sd: float) -> RefinementEstimateValue:
    from decision.capability import refinement_fallback

    fallback = refinement_fallback(base, prior_sd)
    return RefinementEstimateValue(
        CapabilityEstimateValue(fallback.value, fallback.low, fallback.high, fallback.sd), 0
    )


class _Drivers(dict[tuple[str, str], tuple[CapabilityDriverValue, ...]]):
    """Materialise provenance only for a model/dimension being explained."""

    def __init__(self, raw: Mapping[str, Mapping[str, Any]] | None):
        super().__init__()
        self._raw = raw or {}

    def __missing__(self, pair):
        model_id, key = pair
        value = tuple(
            CapabilityDriverValue(
                record_id=row[0], benchmark_id=row[1], version=row[2],
                loading=float(row[3]), weight=float(row[4]),
                recency_weight=float(row[5]),
            )
            for row in self._raw.get(model_id, {}).get(key, ())
        )
        self[pair] = value
        return value


@dataclass(frozen=True)
class Bitset3:
    """Disjoint bitsets over ``candidates()``: bit ``i`` is candidate ``i``.

    ``not_applicable`` holds the candidates the fact cannot exist for (MODEL-638): a test on
    it neither passes, fails nor is unknown for them.
    """

    passing: int
    failing: int
    unknown: int
    not_applicable: int = 0

    def __post_init__(self) -> None:
        if (self.passing & self.failing or self.passing & self.unknown
                or self.failing & self.unknown
                or self.not_applicable & (self.passing | self.failing | self.unknown)):
            raise ValueError("a Bitset3's sets must be disjoint")


@runtime_checkable
class SnapshotIndex(Protocol):
    snapshot_id: str

    def candidates(self) -> Sequence[str]: ...

    def lifecycle(self, cid: str) -> Lifecycle: ...

    def fact(self, cid: str, facet_id: str) -> FactValue: ...

    def ids_where(self, facet_id: str, op: str, arg: Any) -> Bitset3: ...

    def evidence(self, cid: str, benchmark_id: str, *, measured_by: set[str] | None = None,
                 effort: str | None = None, harness: str | None = None,
                 after: date | None = None) -> Sequence[EvidenceValue]: ...

    def evidence_where(
        self,
        benchmark_id: str,
        op: str,
        arg: Any,
        *,
        measured_by: set[str] | None = None,
        effort: str | None = None,
        harness: str | None = None,
        after: date | None = None,
        direct: bool = False,
        domains: Iterable[str] = (),
    ) -> Bitset3: ...

    def direct_for(self, benchmark_id: str, domains: Iterable[str] = ()) -> bool: ...

    def evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[EvidenceValue]: ...

    def capability_estimate(
        self, cid: str, domain_id: str
    ) -> CapabilityEstimateValue | None: ...

    def capability_drivers(
        self, cid: str, domain_id: str
    ) -> Sequence[CapabilityDriverValue]: ...

    def evidence_record(self, cid: str, record_id: str) -> EvidenceValue | None: ...

    def kind(self, cid: str) -> Literal["model", "offering"]: ...

    def model_of(self, cid: str) -> str: ...

    def subscription_offerings(self) -> Sequence[Mapping[str, Any]]: ...


@runtime_checkable
class ExplanationIndex(SnapshotIndex, Protocol):
    """Snapshot metadata and retained records needed to transport a decision."""

    def require_explanation_records(self) -> None: ...
    def source_url(self, source_id: str) -> str: ...
    def record(self, record_id: str) -> Mapping[str, Any]: ...
    def facet_ids(self) -> tuple[str, ...]: ...
    def domain_ids(self) -> tuple[str, ...]: ...
    def benchmark_ids(self) -> tuple[str, ...]: ...
    def corpus_evidence(self) -> Iterator[tuple[str, EvidenceValue]]: ...
    def benchmark_domain_tags(self) -> dict[str, tuple[tuple[str, str], ...]]: ...
    def hardware_device(self, device_id: str) -> Mapping[str, Any] | None: ...
    def hardware_fit_records(self, model: str, sku: str) -> Sequence[Mapping[str, Any]]: ...



def check_identity_region(region: str) -> None:
    """Refuse an offering region that is neither registered nor an ISO alpha-2 code."""
    from decision.regions import require_identity_region

    try:
        require_identity_region(region)
    except ValueError as exc:
        raise SnapshotError(str(exc)) from exc


def check_stored_region(oid: str, value: Any, error: type[SnapshotError] = SnapshotError) -> None:
    """Refuse a known ``offering.region`` value that is neither a registered name
    nor a country set (MODEL-326, MODEL-671), naming the offering and the facet."""
    from decision.regions import stored_region_error

    reason = stored_region_error(value)
    if reason is not None:
        raise error(f"offering {oid}: offering.region {reason}")
    if isinstance(value, str):
        check_identity_region(value)


def check_snapshot_offering_regions(content: Mapping[str, Any]) -> None:
    """Refuse a snapshot whose offering identity region is not registered.

    Lineup and archive are both checked, so a load that skips the archive
    still refuses a bad region stored there. A known string fact is checked
    too: the identity name and a sourced region name must each be registered.
    A list of alpha-2 codes is a country set, not an identity name (MODEL-326).
    Any other known value is malformed and refused (MODEL-671).
    """
    from decision.regions import identity_region

    for section_name in ("lineup", "archive"):
        section = content.get(section_name) or {}
        candidates = section.get("candidates") or ()
        column = (section.get("facets") or {}).get("offering.region") or {}
        by_local = {
            row: (state, value)
            for row, state, value in zip(
                column.get("row") or (), column.get("state") or (), column.get("value") or (),
            )
        }
        for local, cand in enumerate(candidates):
            if cand.get("kind") != "offering":
                continue
            oid = str(cand.get("id") or "")
            check_identity_region(identity_region(oid))
            stored = by_local.get(local)
            if stored is not None and has_value(stored[0]):
                check_stored_region(oid, stored[1])


# ── canonical form, hash and signature ─────────────────────────────────────


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def content_hash(content: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(content)).hexdigest()


def snapshot_id_for(digest: str) -> str:
    return "snap_" + digest.removeprefix("sha256:")[:16]


def _key_bytes(key: bytes | str | None) -> bytes | None:
    if key is None or key == "" or key == b"":
        return None
    return key.encode("utf-8") if isinstance(key, str) else key


def _sign(digest: str, key: bytes) -> str:
    return hmac.new(key, digest.encode("ascii"), hashlib.sha256).hexdigest()


_FROM_ENV: Any = object()


def env_key() -> bytes | None:
    """The signing key from ``MODELSPEC_SNAPSHOT_KEY``, or ``None``."""
    return _key_bytes(os.environ.get(KEY_ENV))


def load_public_keys(path: str | Path | None = None) -> dict[str, bytes]:
    """Read the pinned Ed25519 key set shipped by the CLI and public site."""
    path = PUBLIC_KEY_SET_PATH if path is None else path
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise SnapshotIntegrityError(f"could not read the pinned snapshot keys: {exc}") from exc
    if (not isinstance(raw, dict) or raw.get("format") != "modelspec.snapshot-keys"
            or raw.get("version") != 1 or not isinstance(raw.get("keys"), list)):
        raise SnapshotIntegrityError("the pinned snapshot key set has an invalid format")
    keys: dict[str, bytes] = {}
    for row in raw["keys"]:
        try:
            if row["alg"] != ED25519_SIGNATURE_ALG:
                raise ValueError("unsupported algorithm")
            key_id = str(row["key_id"])
            public = base64.b64decode(row["public_key"], validate=True)
            if not key_id or len(public) != 32 or key_id in keys:
                raise ValueError("invalid key")
        except (KeyError, TypeError, ValueError) as exc:
            raise SnapshotIntegrityError(
                "the pinned snapshot key set contains an invalid key"
            ) from exc
        keys[key_id] = public
    return keys


VOCABULARY_SIGNATURES_FIELD = "signatures"
_VOCABULARY_DOMAIN = "modelspec.vocabulary\n"


def vocabulary_digest(vocabulary: Mapping[str, Any]) -> str:
    """SHA-256 of the vocabulary with its own ``signatures`` block left out."""
    body = {k: v for k, v in vocabulary.items() if k != VOCABULARY_SIGNATURES_FIELD}
    return "sha256:" + hashlib.sha256(canonical_json(body)).hexdigest()


def _vocabulary_message(vocabulary: Mapping[str, Any]) -> bytes:
    return (_VOCABULARY_DOMAIN + vocabulary_digest(vocabulary)).encode("ascii")



def _pack_row(row: Any) -> Any:
    """One record-table row as an array of shifted positions, or the row as loaded.

    A JSON row holds ``None`` or an int object for every field, several
    hundred bytes per record in the Worker. Packed, position ``p`` is stored
    as ``p + 1`` and an absent field as 0, in two bytes per field (four when a
    position needs them). ``_unpack_record`` reads back exactly the loaded
    row. A row that is not a list of ``None`` and non-negative ints is
    returned unchanged (MODEL-417).
    """
    if type(row) is not list or -1 in row:
        return row
    try:
        shifted = [0 if position is None else position + 1 for position in row]
        try:
            return array("H", shifted)
        except OverflowError:
            return array("I", shifted)
    except (TypeError, OverflowError):
        return row


#: The streaming loader packs each row as soon as it is decoded, so the JSON
#: lists of a whole table are never held at once (MODEL-417).
_RECORD_TABLE_TRANSFORMS = {"rows": {"*": {None: _pack_row}}}
_SNAPSHOT_TRANSFORMS = {"record_table": _RECORD_TABLE_TRANSFORMS,
                        "hardware_fit_record_table": _RECORD_TABLE_TRANSFORMS}


def _unpack_record(table: Mapping[str, Any], rid: str) -> dict[str, Any]:
    record: dict[str, Any] = {}
    row = table["rows"][rid]
    if type(row) is array:
        row = [None if position == 0 else position - 1 for position in row]
    for path, position in zip(table["fields"], row):
        if position is None:
            continue
        target = record
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = json.loads(table["values"][position])
    return record


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _key(value: Any) -> tuple[str, Any]:
    if isinstance(value, str):
        return "str", value
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, int | float):
        return "number", value
    return "json", json.dumps(value, sort_keys=True)


def _ordered(value: Any) -> Any:
    if value == UNBOUNDED:
        return math.inf
    if isinstance(value, date):
        return value.isoformat()
    return value


def _holds(value: Any, op: str, arg: Any) -> bool:
    """Whether a known value satisfies ``op arg``."""
    if op in ("=", "=="):
        if isinstance(value, list):
            return isinstance(arg, (list, tuple, set, frozenset)) and sorted(value) == sorted(arg)
        return _ordered(value) == _ordered(arg)
    if op == "!=":
        return not _holds(value, "=", arg)
    if op in ("in", "not_in"):
        members = {_key(_ordered(a)) for a in arg}
        found = (any(_key(v) in members for v in value) if isinstance(value, list)
                 else _key(_ordered(value)) in members)
        return found if op == "in" else not found
    if op == "contains":
        return isinstance(value, list) and arg in value
    if op == "contains_all":
        return isinstance(value, list) and set(arg) <= set(value)
    if op == "contains_any":
        return isinstance(value, list) and bool(set(arg) & set(value))
    if op in ("<", "<=", ">", ">=", "between"):
        if value == NOT_OFFERED or isinstance(value, (list, bool)):
            return False
        v = _ordered(value)
        try:
            if op == "between":
                low, high = arg
                return _ordered(low) <= v <= _ordered(high)
            a = _ordered(arg)
            return {"<": v < a, "<=": v <= a, ">": v > a, ">=": v >= a}[op]
        except TypeError as exc:
            raise SnapshotError(f"cannot compare {value!r} {op} {arg!r}") from exc
    raise SnapshotError(f"unknown operator {op!r}")


def _or_all(masks: Iterable[int]) -> int:
    combined = 0
    for mask in masks:
        combined |= mask
    return combined


def _equality_key(value: Any) -> tuple[str, Any]:
    ordered = _ordered(value)
    if isinstance(ordered, list):
        return "list", tuple(sorted(_key(_ordered(member)) for member in ordered))
    return "scalar", _key(ordered)


class _FacetBitsets:
    """Bitsets for one facet, built once from its known values."""

    def __init__(self, rows: Iterable[tuple[int, Any]], *, alternatives: bool = False):
        self.alternatives = alternatives
        self.known = 0
        self.collections = 0
        self.exact: dict[tuple[str, Any], int] = {}
        self.members: dict[tuple[str, Any], int] = {}
        self.contains: dict[tuple[str, Any], int] = {}
        ordered: dict[Any, int] = {}
        self._ordered_usable = True
        for row, raw in rows:
            bit = 1 << row
            self.known |= bit
            values = raw if alternatives else (raw,)
            for value in values:
                key = _equality_key(value)
                self.exact[key] = self.exact.get(key, 0) | bit
                members = value if isinstance(value, list) and not alternatives else (value,)
                if isinstance(value, list) and not alternatives:
                    self.collections |= bit
                for member in members:
                    member_key = _key(_ordered(member))
                    self.members[member_key] = self.members.get(member_key, 0) | bit
                    if isinstance(value, list) and not alternatives:
                        self.contains[member_key] = self.contains.get(member_key, 0) | bit
                if value == NOT_OFFERED or isinstance(value, (list, bool)):
                    continue
                try:
                    ordered_value = _ordered(value)
                    ordered[ordered_value] = ordered.get(ordered_value, 0) | bit
                except (TypeError, ValueError):
                    self._ordered_usable = False
        try:
            self.ordered_values = tuple(sorted(ordered))
        except TypeError:
            self._ordered_usable = False
            self.ordered_values = ()
        prefixes = [0]
        for value in self.ordered_values:
            prefixes.append(prefixes[-1] | ordered[value])
        self.prefixes = tuple(prefixes)

    def _ordered(self, op: str, arg: Any) -> int | None:
        if not self._ordered_usable:
            return None
        try:
            if op == "between":
                low, high = (_ordered(value) for value in arg)
                left = bisect_left(self.ordered_values, low)
                right = bisect_right(self.ordered_values, high)
                return 0 if left > right else self.prefixes[right] & ~self.prefixes[left]
            value = _ordered(arg)
            if op == "<":
                return self.prefixes[bisect_left(self.ordered_values, value)]
            if op == "<=":
                return self.prefixes[bisect_right(self.ordered_values, value)]
            if op == ">":
                return self.prefixes[-1] & ~self.prefixes[bisect_right(self.ordered_values, value)]
            if op == ">=":
                return self.prefixes[-1] & ~self.prefixes[bisect_left(self.ordered_values, value)]
        except (TypeError, ValueError):
            return None
        return None

    def passing(self, op: str, arg: Any) -> int | None:
        if op in ("=", "=="):
            return self.exact.get(_equality_key(arg), 0)
        if op == "!=":
            key = _equality_key(arg)
            if self.alternatives:
                passing = 0
                for value_key, bits in self.exact.items():
                    if value_key != key:
                        passing |= bits
                return passing
            return self.known & ~self.exact.get(key, 0)
        if op in ("in", "not_in"):
            hit = 0
            for value in arg:
                hit |= self.members.get(_key(_ordered(value)), 0)
            return self.known & (hit if op == "in" else ~hit)
        if op == "contains":
            return self.contains.get(_key(_ordered(arg)), 0)
        if op in ("contains_all", "contains_any"):
            values = tuple(arg)
            if op == "contains_all":
                if not values:
                    return self.collections
                passing = self.known
                for value in values:
                    passing &= self.contains.get(_key(_ordered(value)), 0)
                return passing
            passing = 0
            for value in values:
                passing |= self.contains.get(_key(_ordered(value)), 0)
            return passing
        if op in ("<", "<=", ">", ">=", "between"):
            return self._ordered(op, arg)
        return None


class _Evidence(dict[str, tuple[EvidenceValue, ...]]):
    """Materialise one candidate's evidence on first access.

    An offering answers its model's evidence: capability belongs to the model,
    and an offering is that model as one provider sells it. The offering's own
    measurements of a benchmark, when it has any, replace its model's for that
    benchmark. The stored snapshot keeps evidence under its subject only.
    """

    def __init__(self, rows: Mapping[str, Sequence[Sequence[Any]]],
                 model_of: Mapping[str, str], cited: frozenset[str] = frozenset()):
        super().__init__()
        self.rows = rows
        self.model_of = model_of
        self.cited = cited
        self._parsed_records: dict[tuple[str, str], EvidenceValue] = {}
        self.records = {
            (model_of.get(cid, cid), row[10]): row
            for cid, candidate_rows in rows.items()
            for row in candidate_rows
            if len(row) > 10 and row[10] is not None
        }

    @staticmethod
    def _value(row: Sequence[Any], cited: frozenset[str] = frozenset()) -> EvidenceValue:
        is_cited = len(row) > 10 and row[10] in cited
        return EvidenceValue(
            benchmark_id=row[0], version=row[1], subcategory=row[2], value=row[3],
            unit=row[4], measured_by=row[5], effort=row[6], harness=row[7],
            date=_date(row[8]), source_ids=tuple(row[9]),
            record_id=row[10] if len(row) > 10 else None,
            date_type=row[11] if len(row) > 11 else None,
            source_snapshot=row[12] if len(row) > 12 else None,
            interval=tuple(row[13]) if len(row) > 13 and row[13] is not None else None,
            n=row[14] if len(row) > 14 else None,
            quality_flags=tuple(row[15]) if len(row) > 15 else (),
            verified=not is_cited, cited=is_cited,
        )

    def record(self, cid: str, record_id: str) -> EvidenceValue | None:
        key = self.model_of.get(cid, cid), record_id
        row = self.records.get(key)
        if row is None:
            return None
        if key not in self._parsed_records:
            self._parsed_records[key] = self._value(row, self.cited)
        return self._parsed_records[key]

    def _rows(self, cid: str) -> list[Sequence[Any]]:
        own = list(self.rows.get(cid, ()))
        model = self.model_of.get(cid, cid)
        if model == cid:
            return own
        measured = {r[0] for r in own}
        inherited = [r for r in self.rows.get(model, ()) if r[0] not in measured]
        return sorted(own + inherited, key=lambda r: (r[0], r[8] or "", r[3], canonical_json(r)))

    def __missing__(self, cid: str) -> tuple[EvidenceValue, ...]:
        self[cid] = tuple(self._value(row, self.cited) for row in self._rows(cid))
        return self[cid]


class LoadedSnapshot:
    """The in-memory index over one snapshot. Implements ``SnapshotIndex``."""

    def __init__(self, envelope: Mapping[str, Any], *, include_archive: bool,
                 signature_verified: bool, signature_status: str | None = None,
                 signature_key_id: str | None = None):
        content = envelope["content"]
        check_snapshot_offering_regions(content)
        self.snapshot_id: str = envelope["snapshot_id"]
        self.content_hash: str = envelope["content_hash"]
        self.signature_verified = signature_verified
        self.signature_status = signature_status or (
            "verified" if signature_verified else UNPROVISIONED_SIGNATURE_STATUS
        )
        self.signature_key_id = signature_key_id
        self.publisher_signature = envelope.get("signature")
        self.as_of = _date(content.get("as_of"))
        self.valid_from = _date(content.get("valid_from"))
        self.valid_until = _date(content.get("valid_until"))
        self.excluded: dict[str, int] = dict(content.get("excluded") or {})
        #: Per kept subject, the ``excluded`` counts (MODEL-224); ``None`` when
        #: the snapshot predates the key and held anything back.
        self._held_back: dict[str, dict[str, int]] | None = (
            content["held_back"] if "held_back" in content
            else None if self.excluded else {}
        )
        #: Active models the build left out because they are not in the premier set.
        self.out_of_lineup: int = int(content.get("out_of_lineup") or 0)
        self._subscription_offerings = tuple(
            {
                "id": row["id"],
                "provider": row["provider"],
                "plan": row["plan"],
                "name": row["name"],
                "facts": {
                    facet_id: FactValue(
                        state, value, tuple(sources),
                        content.get("fact_records", {}).get(row["id"], {}).get(facet_id),
                    )
                    for facet_id, (state, value, sources) in row.get("facts", {}).items()
                },
            }
            for row in content.get("subscriptions", ())
        )
        self._sources: dict[str, str] = dict(content["sources"])
        self._hardware = content.get("hardware") or {}
        self._hardware_fit_record_ids = tuple(content.get("hardware_fit_record_ids") or ())
        self._hardware_fit = (None if self._hardware_fit_record_ids
                              else tuple(content.get("hardware_fit_records") or ()))
        self._hardware_fit_record_table = content.get("hardware_fit_record_table")
        self._records = content.get("records", {})
        self._record_table = content.get("record_table")
        self._cited_fact_records = frozenset(content.get("cited_fact_records", ()))
        self._cited_evidence_records = frozenset(content.get("cited_evidence_records", ()))
        self.explanation_rebuild_required = (
            None
            if "fact_records" in content and ("record_table" in content or "records" in content)
            else "snapshot predates retained verification records; rebuild it before explaining"
        )
        self._corpus_sections = (content["lineup"], content["archive"])
        sections = [content["lineup"]] + ([content["archive"]] if include_archive else [])

        rows: list[tuple[dict[str, Any], dict[str, Any], int]] = []
        for section in sections:
            for i, cand in enumerate(section["candidates"]):
                rows.append((cand, section, i))
        rows.sort(key=lambda r: r[0]["id"])
        self._ids: tuple[str, ...] = tuple(r[0]["id"] for r in rows)
        self._row = {cid: i for i, cid in enumerate(self._ids)}
        self._meta = {r[0]["id"]: r[0] for r in rows}
        self._all = (1 << len(self._ids)) - 1

        facts: dict[str, dict[int, FactValue]] = {}
        for section in sections:
            local = [c["id"] for c in section["candidates"]]
            for facet_id, col in section["facets"].items():
                target = facts.setdefault(facet_id, {})
                measured = col.get("measurement") or [None] * len(col["row"])
                for r, state, value, srcs, measurement in zip(
                        col["row"], col["state"], col["value"], col["sources"], measured):
                    target[self._row[local[r]]] = FactValue(
                        state, value, tuple(srcs),
                        content.get("fact_records", {}).get(local[r], {}).get(facet_id),
                        measurement)
        # An offering is its model as sold: it answers its model's facets.
        subjects = content.get("facet_subjects") or {}
        for facet_id, by_row in facts.items():
            if subjects.get(facet_id) != "model":
                continue
            for cid, meta in self._meta.items():
                if meta["kind"] == "offering":
                    row, model_row = self._row[cid], self._row.get(meta["model"])
                    if row not in by_row and model_row in by_row:
                        by_row[row] = by_row[model_row]
        self._facts = facts

        self._facet_bits = {
            facet_id: _FacetBitsets(
                (row, fv.value) for row, fv in by_row.items() if has_value(fv.state)
            )
            for facet_id, by_row in facts.items()
        }
        #: Facet -> the rows it does not apply to (MODEL-638), offerings included.
        self._not_applicable: dict[str, int] = {}
        for facet_id, by_row in facts.items():
            bits = _or_all(1 << row for row, fv in by_row.items() if does_not_apply(fv.state))
            if bits:
                self._not_applicable[facet_id] = bits

        self._evidence = _Evidence({cid: rows for section in sections
                                    for cid, rows in section["evidence"].items()},
                                   {cid: meta["model"] for cid, meta in self._meta.items()},
                                   self._cited_evidence_records)
        self._evidence_bits: dict[tuple[Any, ...], _FacetBitsets] = {}
        self._benchmarks = tuple(sorted(content["benchmark_domains"]))
        capability = content.get("capability") or {}
        # Parse the learned lookup once.  Domain objectives are the page's
        # default, so reconstructing these values throughout filtering,
        # optimisation and explanation made the first Worker request pay the
        # same JSON-to-object cost repeatedly.
        self._capability_estimates = {
            (model_id, domain_id): CapabilityEstimateValue(*map(float, row))
            for model_id, domains in (capability.get("estimates") or {}).items()
            for domain_id, row in domains.items()
        }
        self._capability_drivers = _Drivers(capability.get("drivers"))
        self._estimate_cited_records = capability.get("cited_records") or {}
        # Refinements (MODEL-190): stored estimates exist only where a model
        # has refinement evidence; everyone else falls back at read time.
        self._refinements: Mapping[str, Mapping[str, Any]] = content.get("refinements") or {}
        self._refinement_prior_sd = {
            key: float(value)
            for key, value in (capability.get("refinement_prior_sd") or {}).items()
        }
        self._refinement_estimates = {
            (model_id, key): (CapabilityEstimateValue(*map(float, row[:4])), int(row[4]))
            for model_id, keys in (capability.get("refinement_estimates") or {}).items()
            for key, row in keys.items()
        }
        self._refinement_drivers = _Drivers(capability.get("refinement_drivers"))
        self._fitted_models = frozenset(model for model, _ in self._capability_estimates)
        self.capability_method = capability.get("method")
        self.capability_items = capability.get("items") or {}
        self.capability_source_offsets = capability.get("source_offsets") or {}
        self._domains: dict[str, list[tuple[str, str]]] = {}
        for bench, tags in content["benchmark_domains"].items():
            for domain_id, directness in tags:
                self._domains.setdefault(domain_id, []).append((bench, directness))
        self._benchmark_domain_tags = {
            benchmark: tuple(sorted(tuple(tag) for tag in content["benchmark_domains"][benchmark]))
            for benchmark in self._benchmarks
        }

    # SnapshotIndex -----------------------------------------------------------

    def require_current(self, today: date | None = None) -> None:
        """Refuse live use outside the price periods resolved into this snapshot."""
        today = datetime.now(UTC).date() if today is None else today
        if self.valid_from is not None and today < self.valid_from:
            raise SnapshotError(
                f"snapshot {self.snapshot_id} is not yet valid; prices start {self.valid_from}")
        if self.valid_until is not None and today >= self.valid_until:
            raise SnapshotError(
                f"snapshot {self.snapshot_id} expired at {self.valid_until}; rebuild its prices")

    def candidates(self) -> Sequence[str]:
        return self._ids

    def subscription_offerings(self) -> Sequence[Mapping[str, Any]]:
        return self._subscription_offerings

    def _check(self, cid: str) -> int:
        try:
            return self._row[cid]
        except KeyError:
            raise KeyError(f"{cid!r} is not a candidate in snapshot {self.snapshot_id}") from None

    def lifecycle(self, cid: str) -> Lifecycle:
        self._check(cid)
        return self._meta[cid]["lifecycle"]

    def fact(self, cid: str, facet_id: str) -> FactValue:
        return self._facts.get(facet_id, {}).get(self._check(cid), UNKNOWN)

    def cited_facts(self, cid: str) -> tuple[str, ...]:
        """Cited fact records for a candidate, including inherited model facts or a plan."""
        if cid in self._row:
            row = self._row[cid]
            facts = (column[row] for column in self._facts.values() if row in column)
        else:
            plan = next((plan for plan in self._subscription_offerings if plan["id"] == cid), None)
            if plan is None:
                return ()
            facts = iter(plan["facts"].values())
        return tuple(sorted({fact.record_id for fact in facts
                             if fact.record_id in self._cited_fact_records}))

    def cited_evidence(self, cid: str) -> tuple[str, ...]:
        """Cited scores used by this candidate, respecting offering overrides."""
        if not self._cited_evidence_records or cid not in self._row:
            return ()
        return tuple(sorted(row.record_id for row in self._evidence[cid] if row.cited))

    def ids_where(self, facet_id: str, op: str, arg: Any) -> Bitset3:
        """Candidates passing, failing, unknown or not applicable on ``facet op arg``.

        Operators: ``=`` (or ``==``), ``!=``, ``<``, ``<=``, ``>``, ``>=``,
        ``between`` (a (low, high) pair, inclusive), ``in``, ``not_in``,
        ``contains``, ``contains_all``, ``contains_any`` (on set facets) and
        ``known``. A ``not_applicable`` row is in ``not_applicable`` for every
        operator, ``known`` included; any other state but ``known`` is unknown;
        ``known`` itself is never unknown. ``unbounded`` exceeds every number;
        ``not_offered`` fails every ordered comparison.

        Membership on ``offering.region`` compares a requested region name with
        the stored name, as ``=`` does, and a requested country code with the
        countries the stored name guarantees. A name that guarantees none is
        unknown on a code, not a fail. ``known``, ``=`` and ``!=`` compare the
        identity name. A stored country set reads as ``decision.regions`` says
        (MODEL-326, MODEL-671).
        """
        if facet_id == "offering.region":
            from decision.regions import is_membership_op

            if is_membership_op(op):
                return self._region_membership(op, arg)
            if op in ("=", "!="):
                return self._region_equality(op, arg)
        column = self._facet_bits.get(facet_id)
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get(facet_id, 0)
        if op == "known":
            return Bitset3(known, self._all & ~known & ~not_applicable, 0, not_applicable)
        passing = None if column is None else column.passing(op, arg)
        if passing is None:
            passing = 0
            by_row = self._facts.get(facet_id, {})
            for row in self._rows(known):
                if _holds(by_row[row].value, op, arg):
                    passing |= 1 << row
        failing = known & ~passing
        unknown = self._all & ~known & ~not_applicable
        if facet_id == "model.fits_hardware" and op in {
            "contains", "contains_all", "contains_any",
        }:
            indeterminate = (self._hardware_indeterminate(column, op, arg)
                             & ~passing & ~not_applicable)
            unknown |= indeterminate
            failing &= ~indeterminate
        return Bitset3(passing, failing, unknown, not_applicable)

    def _region_equality(self, op: str, arg: Any) -> Bitset3:
        """``=`` or ``!=`` on ``offering.region``: a stored name compares the name; a
        stored country set is the name only when it proves it, and is unknown when it
        only partly overlaps what the name guarantees (MODEL-671)."""
        from decision.regions import region_equals

        column = self._facet_bits.get("offering.region")
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get("offering.region", 0)
        by_row = self._facts.get("offering.region", {})
        passing = failing = undecided = 0
        for row in self._rows(known):
            bit = 1 << row
            equal = region_equals(by_row[row].value, arg)
            if equal is None:
                undecided |= bit
            elif equal is (op == "="):
                passing |= bit
            else:
                failing |= bit
        unknown = (self._all & ~known & ~not_applicable) | undecided
        return Bitset3(passing, failing, unknown, not_applicable)

    def _region_membership(self, op: str, arg: Any) -> Bitset3:
        """Pass, fail, unknown or not applicable for a membership test on ``offering.region``.

        A missing fact stays unknown, and one that does not apply stays not applicable. A
        requested region name matches the stored name (MODEL-659). On a requested country
        code, a known name with no country guarantee is unknown too, so a global offering
        is not eliminated, and a known country set that misses the request fails.
        """
        from decision.regions import countries_of, region_matches

        column = self._facet_bits.get("offering.region")
        known = 0 if column is None else column.known
        not_applicable = self._not_applicable.get("offering.region", 0)
        by_row = self._facts.get("offering.region", {})
        passing = failing = unguaranteed = 0
        for row in self._rows(known):
            bit = 1 << row
            stored = by_row[row].value
            matched = region_matches(stored, countries_of(stored), op, arg)
            if matched is None:
                unguaranteed |= bit
            elif matched:
                passing |= bit
            else:
                failing |= bit
        unknown = (self._all & ~known & ~not_applicable) | unguaranteed
        return Bitset3(passing, failing, unknown, not_applicable)

    def _hardware_indeterminate(self, fits: _FacetBitsets | None, op: str, arg: Any) -> int:
        """Rows whose fit on a named device is unknown and could still satisfy ``op``.

        A device a row fits counts as passing, one it is indeterminate on as
        unknown, so ``contains_all`` stays may-qualify when every named device
        is one or the other and at least one is unknown.
        """
        values = [arg] if op == "contains" else list(arg)
        refused = self._facet_bits.get("model.hardware_fit_indeterminate")

        def bits(column: _FacetBitsets | None, value: Any) -> int:
            return 0 if column is None else column.passing("contains", value) or 0

        if op != "contains_all":
            return _or_all(bits(refused, value) for value in values)
        if not values:
            return 0
        reachable = self._all
        for value in values:
            reachable &= bits(fits, value) | bits(refused, value)
        return reachable

    def evidence_where(
        self,
        benchmark_id: str,
        op: str,
        arg: Any,
        *,
        measured_by: set[str] | None = None,
        effort: str | None = None,
        harness: str | None = None,
        after: date | None = None,
        direct: bool = False,
        domains: Iterable[str] = (),
    ) -> Bitset3:
        """Three-valued evidence condition, indexed lazily per qualifier set.

        ``direct`` admits the benchmark only when it is direct for one of
        ``domains``, the capabilities asked about (see ``direct_for``).
        """
        admits = not direct or self.direct_for(benchmark_id, domains)
        key = (
            benchmark_id,
            None if measured_by is None else frozenset(measured_by),
            effort,
            harness,
            after,
            admits,
        )
        column = self._evidence_bits.get(key)
        if column is None:
            admitted = []
            for row, cid in enumerate(self._ids if admits else ()):
                values = tuple(
                    evidence.value
                    for evidence in self.evidence(
                        cid,
                        benchmark_id,
                        measured_by=measured_by,
                        effort=effort,
                        harness=harness,
                        after=after,
                    )
                )
                if values:
                    admitted.append((row, values))
            column = _FacetBitsets(admitted, alternatives=True)
            self._evidence_bits[key] = column
        passing = column.passing(op, arg)
        if passing is None:
            passing = 0
            for row, cid in enumerate(self._ids if admits else ()):
                values = self.evidence(
                    cid,
                    benchmark_id,
                    measured_by=measured_by,
                    effort=effort,
                    harness=harness,
                    after=after,
                )
                if any(_holds(value.value, op, arg) for value in values):
                    passing |= 1 << row
        return Bitset3(passing, column.known & ~passing, self._all & ~column.known)

    def evidence(self, cid: str, benchmark_id: str, *, measured_by: set[str] | None = None,
                 effort: str | None = None, harness: str | None = None,
                 after: date | None = None) -> Sequence[EvidenceValue]:
        """Evidence for one benchmark; ``after`` is exclusive. Unknown dates never pass it."""
        self._check(cid)
        return tuple(
            e for e in self._evidence[cid]
            if e.benchmark_id == benchmark_id
            and (measured_by is None or e.measured_by in measured_by)
            and (effort is None or e.effort == effort)
            and (harness is None or e.harness == harness)
            and (after is None or (e.date is not None and e.date > after)))

    def direct_for(self, benchmark_id: str, domains: Iterable[str] = ()) -> bool:
        """Whether ``benchmark_id`` directly measures a capability asked about.

        Directness is relative to the request (design §4.1): the benchmark must
        be tagged ``direct`` for one of ``domains``. With no domain asked
        about, a ``direct`` tag for any domain is enough.
        """
        return any((benchmark_id, "direct") in self._domains.get(domain_id, ())
                   for domain_id in (set(domains) or self._domains))

    def evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[EvidenceValue]:
        self._check(cid)
        directness = dict(self._domains.get(domain_id, ()))
        return tuple(
            EvidenceValue(**{**e.__dict__, "directness": directness[e.benchmark_id]})
            for e in self._evidence[cid] if e.benchmark_id in directness)

    def capability_estimate(
        self, cid: str, domain_id: str
    ) -> CapabilityEstimateValue | None:
        self._check(cid)
        model_id = self._meta[cid]["model"]
        return self._capability_estimates.get((model_id, domain_id))

    def capability_drivers(
        self, cid: str, domain_id: str
    ) -> Sequence[CapabilityDriverValue]:
        self._check(cid)
        model_id = self._meta[cid]["model"]
        return self._capability_drivers[model_id, domain_id]

    def estimate_cited_records(self, cid: str, dimension: str) -> tuple[str, ...]:
        """All citations used by the fitted estimate, including unshown drivers."""
        return tuple(self._estimate_cited_records.get(self.model_of(cid), {}).get(dimension, ()))

    def refinement_keys(self) -> tuple[str, ...]:
        """Every registered refinement's weight key, when the snapshot carries them."""
        return tuple(self._refinements)

    def refinement_benchmarks(self, key: str) -> tuple[tuple[str, str], ...]:
        """The (benchmark, directness) tags of one refinement."""
        return tuple((b, d) for b, d in self._refinements[key]["benchmarks"])

    def refinement_eligible_classes(self, key: str) -> tuple[str, ...]:
        return tuple(self._refinements[key]["eligible_classes"])

    def refinement_eligible(self, cid: str, key: str) -> bool:
        classes = self.refinement_eligible_classes(key)
        return self.fact(self.model_of(cid), "model.class").value in classes

    def refinement_estimate(self, cid: str, key: str) -> RefinementEstimateValue | None:
        """The nested estimate, or the parent estimate widened when unmeasured."""
        from decision.capability import ANY_PARENT, population_prior, refinement_parent

        if key not in self._refinements or not self.refinement_eligible(cid, key):
            return None
        stored = self._refinement_estimates.get((self.model_of(cid), key))
        if stored is not None:
            return RefinementEstimateValue(stored[0], stored[1])
        prior_sd = self._refinement_prior_sd.get(key)
        if prior_sd is None:
            return None
        parent = refinement_parent(key)
        if parent == ANY_PARENT:
            base = population_prior() if self.model_of(cid) in self._fitted_models else None
        else:
            base = self.capability_estimate(cid, parent)
        return None if base is None else refinement_fallback_value(base, prior_sd)

    def refinement_drivers(self, cid: str, key: str) -> Sequence[CapabilityDriverValue]:
        self._check(cid)
        return self._refinement_drivers[self.model_of(cid), key]

    def evidence_record(self, cid: str, record_id: str) -> EvidenceValue | None:
        """Return retained model evidence by record ID in constant time."""
        self._check(cid)
        return self._evidence.record(self._meta[cid]["model"], record_id)

    # beyond the protocol -----------------------------------------------------

    def require_explanation_records(self) -> None:
        """Refuse explanations from a snapshot built before provenance retention."""
        if self.explanation_rebuild_required is not None:
            raise SnapshotError(self.explanation_rebuild_required)

    def held_back(self, cid: str) -> dict[str, int] | None:
        """Why ``cid``'s own records stayed out, by reason, or ``None`` when unknown.

        ``None`` means the snapshot predates ``content.held_back`` and held
        something back, so a subject's share cannot be recovered. A subject
        with nothing held back gets ``{}``.
        """
        if self._held_back is None:
            return None
        return dict(self._held_back.get(cid, {}))

    def kind(self, cid: str) -> Literal["model", "offering"]:
        self._check(cid)
        return self._meta[cid]["kind"]

    def model_of(self, cid: str) -> str:
        self._check(cid)
        return self._meta[cid]["model"]

    def record(self, record_id: str) -> Mapping[str, Any]:
        """The admitted record with its winning verification, retained verbatim."""
        if record_id not in self._records:
            table = self._record_table
            if (self._hardware_fit_record_table is not None
                    and record_id in self._hardware_fit_record_table["rows"]):
                table = self._hardware_fit_record_table
            if table is not None:
                self._records[record_id] = _unpack_record(table, record_id)
        return self._records[record_id]

    def hardware_device(self, device_id: str) -> Mapping[str, Any] | None:
        """Sourced memory metadata, unknown for snapshots built before MODEL-348."""
        return self._hardware.get(device_id)

    def hardware_fit_records(self, model: str, sku: str) -> tuple[Mapping[str, Any], ...]:
        """Admitted measurements and inputs for one model/SKU, without guessing defaults."""
        if self._hardware_fit is None:
            self._hardware_fit = tuple(self.record(rid) for rid in self._hardware_fit_record_ids)
        return tuple(row for row in self._hardware_fit if row["model"] == model and row["sku"] == sku)

    def facet_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._facts))

    def domain_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._domains))

    def benchmark_ids(self) -> tuple[str, ...]:
        return self._benchmarks

    def corpus_evidence(self) -> Iterator[tuple[str, EvidenceValue]]:
        """Every stored evidence row of the snapshot, lineup and archive, as (model, row).

        The fit that built the snapshot read this whole corpus, so a refit must
        too: it must not change with ``include_archive``.
        """
        for section in self._corpus_sections:
            model_of = {c["id"]: c["model"] for c in section["candidates"]}
            for subject in sorted(section["evidence"]):
                for row in section["evidence"][subject]:
                    yield model_of[subject], _Evidence._value(row, self._cited_evidence_records)

    def benchmark_domain_tags(self) -> dict[str, tuple[tuple[str, str], ...]]:
        """Each benchmark's (domain, directness) tags, sorted by domain."""
        return dict(self._benchmark_domain_tags)

    def source_url(self, source_id: str) -> str:
        return self._sources[source_id]

    def ids(self, bits: int) -> tuple[str, ...]:
        """The candidate IDs a bitset names."""
        return tuple(self._ids[r] for r in self._rows(bits))

    @staticmethod
    def _rows(bits: int) -> Iterable[int]:
        row = 0
        while bits:
            if bits & 1:
                yield row
            bits >>= 1
            row += 1


def verify_hmac_signature(digest: str, signature: Mapping[str, Any] | None,
                          key: bytes | str | None, *, source: str) -> None:
    """Authenticate an already checked content hash with the publisher's key."""
    key = _key_bytes(key)
    if not signature:
        raise SnapshotIntegrityError(f"{source}: unsigned snapshot, but a key was given")
    if (key is None or signature.get("alg") != SIGNATURE_ALG
            or not hmac.compare_digest(str(signature.get("value")), _sign(digest, key))):
        raise SnapshotIntegrityError(f"{source}: signature does not verify with this key")


def _stream_canonical_envelope(data: bytes) -> tuple[dict[str, Any], str] | None:
    prefix = '{"content":{'
    with io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(data)),
                          encoding="utf-8", newline="") as stream:
        if stream.read(len(prefix)) != prefix:
            return None
        digest = hashlib.sha256()
        reader = JSONStreamReader(stream, initial="{", digest=digest,
                                  transforms=_SNAPSHOT_TRANSFORMS)
        content = reader.read_value()
        suffix = reader.remainder().lstrip()
        envelope = json.loads("{" + suffix[1:]) if suffix.startswith(",") else {}
        if "content" in envelope:
            raise ValueError("duplicate content member")
        envelope["content"] = content
        return envelope, "sha256:" + digest.hexdigest()


def load_snapshot_bytes(
    data: bytes,
    *,
    key: bytes | str | None = _FROM_ENV,
    public_keys: Mapping[str, bytes] | None | Any = _FROM_ENV,
    include_archive: bool = False,
    source: str = "snapshot bytes",
) -> LoadedSnapshot:
    """Check and index a gzipped snapshot already held in memory."""
    try:
        try:
            streamed = _stream_canonical_envelope(data)
        except RecursionError:
            # Preserve the standard decoder's greater depth for legacy files.
            streamed = None
        if streamed is not None and streamed[1] != streamed[0].get("content_hash"):
            # Only canonical writer output is checked by its streamed digest.
            # Any other encoding is hashed from its decoded content, which must
            # not hold the streaming loader's packed rows.
            streamed = None
        if streamed is not None:
            envelope, stored_digest = streamed
        else:
            text = gzip.decompress(data).decode("utf-8")
            if text.startswith('{"content":{'):
                content, end = json.JSONDecoder().raw_decode(text, len('{"content":'))
                suffix = text[end:].lstrip()
                envelope = json.loads("{" + suffix[1:]) if suffix.startswith(",") else {}
                if "content" in envelope:
                    raise ValueError("duplicate content member")
                envelope["content"] = content
            else:
                envelope = json.loads(text)
            stored_digest = None
            del text
    except (OSError, EOFError, ValueError) as exc:
        raise SnapshotIntegrityError(f"{source}: not a gzipped JSON snapshot: {exc}") from exc
    if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
        raise SnapshotIntegrityError(f"{source}: not a {FORMAT} file")
    if envelope.get("format_version") not in {1, FORMAT_VERSION}:
        raise SnapshotIntegrityError(
            f"{source}: format version {envelope.get('format_version')!r}, "
            f"expected {FORMAT_VERSION}"
        )
    # Canonical writer output can be checked directly. Other JSON encodings
    # retain the original semantic hash check, including the signature check.
    digest = stored_digest
    if digest != envelope.get("content_hash") or digest is None:
        digest = content_hash(envelope["content"])
    if digest != envelope.get("content_hash"):
        raise SnapshotIntegrityError(f"{source}: content hash mismatch: the snapshot was altered")
    if envelope.get("snapshot_id") != snapshot_id_for(digest):
        raise SnapshotIntegrityError(f"{source}: snapshot ID does not match its content hash")
    key = env_key() if key is _FROM_ENV else _key_bytes(key)
    verified = False
    signature_status = UNPROVISIONED_SIGNATURE_STATUS
    signature_key_id = None
    if key is not None:
        verify_hmac_signature(digest, envelope.get("signature"), key, source=source)
        verified = True
        signature_status = "verified (hmac-sha256)"
    else:
        pinned = load_public_keys() if public_keys is _FROM_ENV else dict(public_keys or {})
        if pinned:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            signatures = envelope.get("signatures")
            if not isinstance(signatures, list):
                raise SnapshotIntegrityError(f"{source}: Ed25519 signature is missing")
            known_signature = False
            for signature in signatures:
                if not isinstance(signature, Mapping):
                    continue
                key_id = str(signature.get("key_id") or "")
                if signature.get("alg") != ED25519_SIGNATURE_ALG or key_id not in pinned:
                    continue
                known_signature = True
                try:
                    value = base64.b64decode(str(signature.get("value") or ""), validate=True)
                    Ed25519PublicKey.from_public_bytes(pinned[key_id]).verify(
                        value, digest.encode("ascii")
                    )
                except (ValueError, TypeError, InvalidSignature):
                    continue
                verified = True
                signature_key_id = key_id
                signature_status = f"verified (ed25519 key {key_id})"
                break
            if not verified:
                reason = "does not verify" if known_signature else "uses no pinned key"
                raise SnapshotIntegrityError(f"{source}: Ed25519 signature {reason}")
    return LoadedSnapshot(
        envelope,
        include_archive=include_archive,
        signature_verified=verified,
        signature_status=signature_status,
        signature_key_id=signature_key_id,
    )


def load_snapshot(path: str | Path, *, key: bytes | str | None = _FROM_ENV,
                  public_keys: Mapping[str, bytes] | None | Any = _FROM_ENV,
                  include_archive: bool = False) -> LoadedSnapshot:
    """Read, check and index a snapshot.

    The content hash is always checked. The HMAC key defaults to
    ``MODELSPEC_SNAPSHOT_KEY``. Without an HMAC key, the loader uses the pinned
    Ed25519 public key set. Retired models are left out unless
    ``include_archive``.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SnapshotIntegrityError(f"{path}: not a gzipped JSON snapshot: {exc}") from exc
    return load_snapshot_bytes(
        data,
        key=key,
        public_keys=public_keys,
        include_archive=include_archive,
        source=str(path),
    )
