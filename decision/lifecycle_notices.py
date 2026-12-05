"""Provider lifecycle notices: keep withdrawn endpoints off the public site (MODEL-629).

The public site renders the frozen data image. A provider may shut an endpoint
down, or reroute it to another model, after the image's date. The public build
reads ``registry/lifecycle-notices.yaml`` (public provider announcements, one
row per provider and model) and drops a metered offering from its decisions once
its notice is in effect on the build day.

The file carries lifecycle facts only. ``load`` refuses any key outside
``_KEYS``, so prices, scores and other card values cannot ride along.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PATH = Path("registry") / "lifecycle-notices.yaml"
STATES = frozenset({"retired", "rerouted"})
_KEYS = frozenset({"provider", "model", "state", "routes_to", "effective", "observed", "source"})
_REQUIRED = _KEYS - {"routes_to"}
_PROVIDER = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_MODEL = re.compile(r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9.-]*$")
#: The hosts of each provider's own lifecycle pages. A notice cites one of its provider's
#: hosts, and a provider not listed here takes no notice: adding one is a reviewed code change.
PROVIDER_HOSTS: Mapping[str, frozenset[str]] = {
    "google-gemini-api": frozenset({"aistudio.google.com", "ai.google.dev"}),
    "google-vertex-ai": frozenset({"docs.cloud.google.com", "cloud.google.com"}),
}


class NoticeError(ValueError):
    """``registry/lifecycle-notices.yaml`` breaks one of its rules."""


@dataclass(frozen=True)
class Notice:
    provider: str
    model: str
    state: str
    effective: date
    observed: date
    source: str
    routes_to: str | None = None

    def in_effect(self, on: date) -> bool:
        return self.effective <= on


def _date(row: int, key: str, value: Any) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise NoticeError(f"notice {row}: {key} is not an ISO date") from None


def parse(raw: Any) -> tuple[Notice, ...]:
    """Validate the file's parsed content and return its notices."""
    if not isinstance(raw, Mapping) or set(raw) != {"notices"} or not isinstance(raw["notices"], list):
        raise NoticeError("the file holds exactly one key, notices, a list")
    from decision.excluded import excluded_publisher

    notices: list[Notice] = []
    seen: set[tuple[str, str]] = set()
    for row, item in enumerate(raw["notices"], 1):
        if not isinstance(item, Mapping):
            raise NoticeError(f"notice {row}: not a mapping")
        keys = set(item)
        if keys - _KEYS:
            raise NoticeError(f"notice {row}: unknown keys {sorted(keys - _KEYS)}")
        if _REQUIRED - keys:
            raise NoticeError(f"notice {row}: missing keys {sorted(_REQUIRED - keys)}")
        provider, model, state = str(item["provider"]), str(item["model"]), str(item["state"])
        if not _PROVIDER.match(provider):
            raise NoticeError(f"notice {row}: provider is not a provider id")
        if not _MODEL.match(model):
            raise NoticeError(f"notice {row}: model is not a model id")
        if state not in STATES:
            raise NoticeError(f"notice {row}: state is one of {sorted(STATES)}")
        routes_to = item.get("routes_to")
        if state == "rerouted":
            if not isinstance(routes_to, str) or not _MODEL.match(routes_to) or routes_to == model:
                raise NoticeError(f"notice {row}: a rerouted notice names another model in routes_to")
        elif routes_to is not None:
            raise NoticeError(f"notice {row}: routes_to belongs to a rerouted notice only")
        source = str(item["source"])
        parts = urlsplit(source)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.port:
            raise NoticeError(f"notice {row}: source is an https URL")
        if excluded_publisher(source):
            raise NoticeError(f"notice {row}: source is an excluded publisher")
        if parts.hostname not in PROVIDER_HOSTS.get(provider, frozenset()):
            raise NoticeError(f"notice {row}: source is not one of {provider}'s own hosts")
        if (provider, model) in seen:
            raise NoticeError(f"notice {row}: repeats {provider} {model}")
        seen.add((provider, model))
        notices.append(Notice(
            provider=provider, model=model, state=state,
            effective=_date(row, "effective", item["effective"]),
            observed=_date(row, "observed", item["observed"]),
            source=source, routes_to=routes_to,
        ))
    return tuple(notices)


def load(root: Path) -> tuple[Notice, ...]:
    """The repository's notices; none when the file is absent."""
    path = Path(root) / PATH
    if not path.is_file():
        return ()
    from schema.yaml_loader import DuplicateKeyError, load_yaml_unique

    try:
        raw = load_yaml_unique(path.read_text(encoding="utf-8"))
    except DuplicateKeyError:
        raise NoticeError(f"{PATH} repeats a key") from None
    return parse(raw)


def today() -> date:
    """The build day: the UTC calendar day, the same clock as ``build.built_at``."""
    return datetime.now(UTC).date()


def withdrawn(notices: Iterable[Notice], on: date) -> frozenset[tuple[str, str]]:
    """(provider, model) pairs whose endpoint is withdrawn on ``on``."""
    return frozenset((n.provider, n.model) for n in notices if n.in_effect(on))


def drop_withdrawn(inputs: Any, notices: Iterable[Notice], on: date) -> Any:
    """``SnapshotInputs`` without the metered offerings withdrawn on ``on``."""
    gone = withdrawn(notices, on)
    if not gone:
        return inputs

    def kept(offering: Any) -> bool:
        get = offering.get if isinstance(offering, Mapping) else lambda key: getattr(offering, key, None)
        return (str(get("provider")), str(get("model"))) not in gone

    return replace(inputs, offerings=tuple(o for o in inputs.offerings if kept(o)))


def public_filter(root: Path, on: date) -> Callable[[Any], Any]:
    """The ``prepare`` hook of ``decision.snapshot.build_from_repo`` for the public site."""
    notices = load(root)
    return lambda inputs: drop_withdrawn(inputs, notices, on)
