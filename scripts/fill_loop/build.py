"""The private build the fill loop reads (MODEL-645).

The engine's own calls, in the order ``scripts/data_trust/__main__.py`` makes them: the
data directory named, the code and the data overlaid in a temporary root, the registry
and the inputs read from it, and the lineup's audit build with the excluded-source guard.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import MappingProxyType

import yaml

from decision import retention
from decision.excluded import excluded_sources
from decision.model import Source
from decision.registry import Registry
from decision.registry import load as load_registry
from decision.snapshot import BuildAudit, audit_build, collect_repo, load_premier
from decision.sources import load_sources
from pipeline.data_source import overlay

PREMIER = "premier/slice-1.yaml"


@dataclass(frozen=True)
class Built:
    audit: BuildAudit
    registry: Registry
    sources: Mapping[str, Source]
    premier: tuple[str, ...]
    names: Mapping[str, str]  # model id -> display_name from premier/slice-1.yaml
    classified: frozenset[str]  # retention.classified_hosts()


def _names(path: Path) -> dict[str, str]:
    """Each lineup entry's ``display_name`` by model id, read as ``load_premier`` reads the
    ids; an entry with none is named by the part of its id after the ``/``."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    names: dict[str, str] = {}
    for item in (data.get("models") if isinstance(data, Mapping) else data) or []:
        mid, name = ((item.get("id") or item.get("model_id"), item.get("display_name"))
                     if isinstance(item, Mapping) else (item, None))
        if isinstance(mid, str) and mid:
            names[mid] = name if isinstance(name, str) and name.strip() else mid.split("/", 1)[-1]
    return names


@contextmanager
def private_build(engine: Path, data: Path, *, as_of: date) -> Iterator[Built]:
    """The private data's lineup, built by the engine at ``engine``. The data directory is
    named, and the overlaid root exists, only inside the ``with``. A terms register that
    cannot be read raises ``TermsRegisterUnreadable``: no host is then taken as unclassed."""
    with retention.using_data_dir(data):
        classified = retention.classified_hosts()
        if classified is None:
            raise retention.TermsRegisterUnreadable("no terms register was read")
        with tempfile.TemporaryDirectory(prefix="modelspec-fill-loop-overlay-") as tmp:
            root = overlay(Path(engine), Path(data), Path(tmp))
            if not (root / "registry" / "sources.yaml").is_file():
                raise FileNotFoundError("registry/sources.yaml")
            registry = load_registry(root / "registry", repo_root=root)
            inputs = collect_repo(root, private=True)
            premier = load_premier(root / PREMIER)
            audit = audit_build(inputs, registry=registry, premier=premier, as_of=as_of,
                                guard=excluded_sources())
            yield Built(
                audit=audit,
                registry=registry,
                sources=MappingProxyType(load_sources(root / "registry" / "sources.yaml")),
                premier=premier,
                names=MappingProxyType(_names(root / PREMIER)),
                classified=frozenset(classified),
            )
