"""The derived-recompute reader for hardware-fit facts (MODEL-577).

A ``model.fits_hardware`` or ``model.hardware_fit_indeterminate`` fact is not
read from a page. ModelSpec derives it (``decision.hardware.compute_fit@1``)
from three inputs that live in the data repository itself: the card's
``model.weights_openness``, the card's ``model.parameters_total`` and the
device files in ``hardware/``. The fact cites the ``modelspec_estimate``
source, and its ``snapshot_ref`` is the hash of ``hardware/``, not a stored
page copy. So ``StoredRegions`` never finds it and ``verify`` cannot read it.

This reader checks such a fact by recomputing it from those in-repo inputs,
with its own arithmetic (it does not call the collector's ``compute_fit``).

The rule that matters most: a recompute is never a reading of a page fact.

- It refuses every facet but the two derived ones. ``model.parameters_total``,
  ``model.weights_openness`` and every other page fact are refused, whatever
  their source.
- It refuses a derived fact unless its one source is a ``modelspec_estimate``
  whose ``snapshot_ref`` is the hash of the ``hardware/`` it reads, and unless
  each input the card's derivation names is the in-repo value. It reads no
  retained copy: the derivation's ``model_snapshot_ref`` is provenance, checked
  for form only.
- ``counts_for`` keeps a logged recompute row from deciding any other facet,
  so a recompute row on a page fact never counts as its second key.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from decision.fact_state import has_value
from decision.hardware import DeviceInput
from decision.model import (
    DERIVED_FACETS,
    DERIVED_RECOMPUTE_METHOD,
    DETERMINISTIC,
    VerificationActor,
    verification_row_counts,
)

#: The one source kind a derived fact may cite (``permitted_source_kinds``).
SOURCE_KIND = "modelspec_estimate"
#: The derivation this reader knows how to recompute.
DERIVATION_METHOD = "decision.hardware.compute_fit@1"
RECOMPUTE_METHOD = DERIVED_RECOMPUTE_METHOD
RECOMPUTE = VerificationActor(
    agent="modelspec-derived-recompute", model_family=DETERMINISTIC, method=RECOMPUTE_METHOD,
)

# Recomputed here, not imported from the collector's implementation.
_QUANT_BYTES = (2.0, 2.0, 1.0, 1.0, 0.75, 0.625, 0.5)
_WORKING_ALLOWANCE = 0.25
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_FORMULA = (
    "parameters_total * bytes_per_parameter <= "
    "memory_capacity_gb * (1 - working_allowance) * 1e9"
)


class RecomputeRefusedError(ValueError):
    """The fact is not one this reader may recompute; nothing is verified."""


def is_derived_facet(facet: object) -> bool:
    return facet in DERIVED_FACETS


def counts_for(method: object, target_id: object) -> bool:
    """Whether a logged row of ``method`` may decide the fact ``target_id``.

    A derived-recompute row decides only a derived facet. On any other fact it
    never counts, verified or not: a recompute is not a reading of a page. The
    rule itself is in ``verification_row_counts``; this asks it.
    """
    row = {"outcome": "verified", "method": method,
           "collector": {"model_family": "openai"},
           "verifier": {"model_family": DETERMINISTIC, "method": method},
           "target": {"kind": "fact", "id": target_id}}
    return verification_row_counts(row)


def _inside(base: Path, relative: Path) -> Path | None:
    """``base / relative`` when it stays inside ``base`` (the data root) after symlinks,
    else ``None``. A ``models`` or ``hardware`` folder that links outside is refused too."""
    if relative.is_absolute() or ".." in relative.parts:
        return None
    resolved_base = base.resolve()
    path = (base / relative).resolve()
    return path if path.is_relative_to(resolved_base) else None


_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _read_inside(root: Path, relative: Path, refused: str) -> bytes:
    """The bytes of ``root / relative``, read by walking descriptors down from the root.

    The data root is opened once. Each folder below it is opened relative to its
    parent's descriptor with ``O_NOFOLLOW | O_DIRECTORY``, and the file relative to its
    folder's descriptor with ``O_NOFOLLOW``, so no link is followed below the root and
    nothing depends on re-resolving a path: a folder or file swapped for a link while it
    is read is refused (``refused``: it changed while it was read), never read. A path
    that already resolves outside the root is refused with ``refused``.
    """
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise RecomputeRefusedError(refused)
    if _inside(root, relative) is None:
        raise RecomputeRefusedError(refused)
    changed = RecomputeRefusedError(f"{refused}: it changed while it was read")
    try:
        fd = os.open(root.resolve(), os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    except OSError:
        raise RecomputeRefusedError(refused) from None
    try:
        for part in relative.parts[:-1]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | _CLOEXEC,
                                dir_fd=fd)
            except FileNotFoundError:
                raise RecomputeRefusedError(refused) from None
            except OSError:
                raise changed from None
            os.close(fd)
            fd = child
        try:
            file_fd = os.open(relative.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC,
                              dir_fd=fd)
        except FileNotFoundError:
            raise RecomputeRefusedError(refused) from None
        except OSError:
            raise changed from None
    finally:
        os.close(fd)
    with os.fdopen(file_fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise RecomputeRefusedError(refused)
        return handle.read()


def _hardware_files(root: Path) -> list[tuple[str, bytes]]:
    """The device files under ``root/hardware``, each read once; one that resolves
    outside the data root is refused."""
    files = []
    for path in sorted((root / "hardware").glob("*.yaml")):
        if path.name == "_schema.yaml":
            continue
        files.append((path.name, _read_inside(
            root, Path("hardware") / path.name,
            "a device file resolves outside the data repository")))
    return files


def _safe_load(text: str, what: str) -> Any:
    """``yaml.safe_load``, with a file it cannot parse refused rather than raised."""
    try:
        return yaml.safe_load(text)
    except RecursionError:
        raise RecomputeRefusedError(f"{what} is nested too deeply to parse") from None
    except yaml.YAMLError:
        raise RecomputeRefusedError(f"{what} is not valid YAML") from None


def _devices_from(files: Iterable[tuple[str, bytes]]) -> tuple[DeviceInput, ...]:
    rows = []
    for _name, body in files:
        raw = _safe_load(body.decode("utf-8", errors="replace"), "a device file")
        if not isinstance(raw, Mapping):
            raise RecomputeRefusedError("a device file is not a mapping")
        capacity = (raw.get("memory") or {}).get("capacity_gb")
        if capacity is None:
            continue
        rows.append(DeviceInput(
            raw["id"],
            float(capacity),
            raw.get("single_device_fit", True),
            raw.get("single_device_fit_reason"),
        ))
    return tuple(rows)


def _manifest_of(files: Iterable[tuple[str, bytes]]) -> str:
    digest = hashlib.sha256()
    for name, body in files:
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(body)
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def hardware_snapshot(root: Path) -> tuple[str, tuple[DeviceInput, ...]]:
    """The manifest hash of ``root/hardware`` and its devices, from one read of each file.

    The hash and the device parse use the same bytes, so a file that changes
    between the two can never be hashed in one state and parsed in another.
    """
    manifest, files = _hardware_manifest(root)
    return manifest, _devices_from(files)


def _hardware_manifest(root: Path) -> tuple[str, list[tuple[str, bytes]]]:
    """The manifest hash of ``root/hardware`` and the bytes it was taken from."""
    files = _hardware_files(root)
    return _manifest_of(files), files


def hardware_registry_hash(root: Path) -> str:
    """The manifest hash of ``root/hardware`` that a derived fact cites."""
    return _manifest_of(_hardware_files(root))


def hardware_devices(root: Path) -> tuple[DeviceInput, ...]:
    return _devices_from(_hardware_files(root))


def recompute_fit(
    weights_openness: str | None,
    parameters_total: int | None,
    devices: Iterable[DeviceInput],
) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    """Membership and indeterminate devices, without the collector's fit implementation."""
    rows = tuple(devices)
    if weights_openness == "closed_weights":
        return (), ()
    if weights_openness != "open_weights" or parameters_total is None:
        return None, tuple(sorted(device.id for device in rows))
    fits: list[str] = []
    indeterminate: list[str] = []
    for device in rows:
        if not device.single_device_fit:
            indeterminate.append(device.id)
            continue
        usable_bytes = device.memory_capacity_gb * (1 - _WORKING_ALLOWANCE) * 1e9
        if any(parameters_total * width <= usable_bytes for width in _QUANT_BYTES):
            fits.append(device.id)
    return tuple(sorted(fits)), tuple(sorted(indeterminate))


def card_facts(root: Path, subject: str) -> dict[str, Mapping[str, Any]]:
    """The card's facts by facet, read from ``root/models/<subject>.md``."""
    relative = Path("models") / f"{subject}.md"
    if relative.is_absolute() or ".." in relative.parts:
        raise RecomputeRefusedError("no card in this data repository for the subject")
    body = _read_inside(root, relative, "no card in this data repository for the subject")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise RecomputeRefusedError("the card is not valid UTF-8") from None
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise RecomputeRefusedError("the card has no front matter")
    front = _safe_load(parts[1], "the card's front matter") or {}
    if not isinstance(front, Mapping) or not isinstance(front.get("facts") or [], list) \
            or not all(isinstance(fact, Mapping) for fact in front.get("facts") or []):
        raise RecomputeRefusedError("the card's front matter is not a mapping of facts")
    if front.get("model_id") != subject:
        raise RecomputeRefusedError("the card names another model")
    return {str(fact.get("facet")): fact for fact in front.get("facts") or []}


def _known(facts: Mapping[str, Mapping[str, Any]], facet: str) -> Mapping[str, Any]:
    fact = facts.get(facet)
    if fact is None or not has_value(fact.get("state")):
        raise RecomputeRefusedError(f"input {facet} is not a known fact on the card")
    return fact


def recompute(
    root: Path | None,
    *,
    subject: str,
    facet: str,
    sources: Sequence[tuple[str, str]],
    source_kind: Callable[[str], str | None],
) -> tuple[str, ...]:
    """The value of a derived fact, recomputed from in-repo inputs.

    ``sources`` are the claim's ``(source_id, snapshot_ref)`` pairs. Raises
    ``RecomputeRefusedError`` for anything that is not a derived fact on in-repo inputs.
    """
    if not is_derived_facet(facet):
        raise RecomputeRefusedError(
            f"{facet} is not a derived fact: a recompute is never a reading of a page fact")
    if root is None:
        raise RecomputeRefusedError("no data root: a derived recompute reads only in-repo data")
    if len(sources) != 1 or source_kind(sources[0][0]) != SOURCE_KIND:
        raise RecomputeRefusedError(f"a derived fact cites exactly one {SOURCE_KIND} source")
    source_id, snapshot_ref = sources[0]
    # Hash first, then parse the same bytes: a stale claim is refused before any parse.
    manifest, files = _hardware_manifest(root)
    if snapshot_ref != manifest:
        raise RecomputeRefusedError("the cited snapshot is not the in-repo hardware registry")
    devices = _devices_from(files)
    facts = card_facts(root, subject)
    fact = facts.get(facet)
    if fact is None:
        raise RecomputeRefusedError(f"the card files no {facet}")
    cited = [(ref.get("source_id"), ref.get("snapshot_ref")) for ref in fact.get("sources") or []]
    if cited != [(source_id, snapshot_ref)]:
        raise RecomputeRefusedError("the card's fact cites other sources than the claim")
    derivation = fact.get("derivation") or {}
    inputs = derivation.get("inputs") if isinstance(derivation, Mapping) else None
    if derivation.get("method") != DERIVATION_METHOD or not isinstance(inputs, Mapping):
        raise RecomputeRefusedError(f"the card's fact is not derived by {DERIVATION_METHOD}")
    if inputs.get("hardware_registry_sha256") != manifest:
        raise RecomputeRefusedError("the derivation is not bound to the in-repo hardware registry")
    if inputs.get("hardware_device_count") != len(devices):
        raise RecomputeRefusedError("the derivation's device count differs from the in-repo registry")
    if inputs.get("working_allowance") != _WORKING_ALLOWANCE:
        raise RecomputeRefusedError("the derivation names another working allowance")
    if derivation.get("formula") != _FORMULA:
        raise RecomputeRefusedError("the derivation names another formula")
    try:
        widths = ast.literal_eval(str(inputs.get("quant_bytes")))
        named = {float(w) for w in widths.values()} if isinstance(widths, dict) else None
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError, OverflowError):
        named = None
    if named != set(_QUANT_BYTES):
        raise RecomputeRefusedError("the derivation names other quantisation widths")
    snapshot = inputs.get("model_snapshot_ref")
    if not isinstance(snapshot, str) or not _SHA256.fullmatch(snapshot):
        raise RecomputeRefusedError("the derivation records no model_snapshot_ref")
    openness = _known(facts, "model.weights_openness").get("value")
    if inputs.get("weights_openness") != openness:
        raise RecomputeRefusedError("the derivation's weights_openness is not the card's")
    parameters: int | None = None
    if openness == "open_weights":
        value = _known(facts, "model.parameters_total").get("value")
        if isinstance(value, bool) or not isinstance(value, int):
            raise RecomputeRefusedError("the card's model.parameters_total is not a whole number")
        if inputs.get("parameters_total") != value:
            raise RecomputeRefusedError("the derivation's parameters_total is not the card's")
        parameters = value
    elif openness != "closed_weights":
        raise RecomputeRefusedError("the card's weights openness leaves the fit unknown")
    elif inputs.get("parameters_total") is not None:
        raise RecomputeRefusedError("a closed-weights derivation names a parameter count")
    fits, indeterminate = recompute_fit(openness, parameters, devices)
    if fits is None:
        raise RecomputeRefusedError("the in-repo inputs leave every device unknown")
    if inputs.get("has_device_unknowns") != str(bool(indeterminate)).lower():
        raise RecomputeRefusedError("the derivation's has_device_unknowns differs from the inputs")
    return fits if facet == "model.fits_hardware" else indeterminate


__all__ = [
    "DERIVATION_METHOD", "DERIVED_FACETS", "RECOMPUTE", "RECOMPUTE_METHOD", "RecomputeRefusedError",
    "SOURCE_KIND", "card_facts", "counts_for", "hardware_devices", "hardware_registry_hash",
    "hardware_snapshot",
    "is_derived_facet", "recompute", "recompute_fit",
]
