"""The platform namespace residency is determined against (MODEL-79).

Shared library home for ``platform_slugs``, ``is_local_runtime``,
``ResidencyScope``, ``NonDisclosure``, and ``LOCAL_RUNTIMES`` so library
packages never import from ``scripts/residency/platforms.py``.
"""

from __future__ import annotations

from enum import Enum

from schema.availability import Availability, PlatformEntry


class ResidencyScope(str, Enum):
    """What kind of answer a platform's residency is — the sentinel lives here."""

    DETERMINED = "determined"
    UNDETERMINED = "undetermined"
    UNBOUNDED = "unbounded"


class NonDisclosure(str, Enum):
    """Why an `UNDETERMINED` platform has no region list."""

    NO_COMMITMENT = "no-commitment"
    UNREACHED = "unreached"


LOCAL_RUNTIMES = frozenset(
    {
        "ollama",
        "lm_studio",
        "gpt4all",
        "jan_ai",
        "mlx_community",
        "open_webui",
        "samsung_gauss",
        "tii_falcon",
        "zero_one_ai",
    }
)


def platform_slugs() -> tuple[str, ...]:
    """Every named platform on `Availability`, in declaration order."""
    return tuple(
        name
        for name, field in Availability.model_fields.items()
        if field.annotation is PlatformEntry
    )


def is_local_runtime(slug: str) -> bool:
    """True when residency is a property of the operator's machine, not the platform."""
    return slug in LOCAL_RUNTIMES


def requires_determination() -> tuple[str, ...]:
    """The platforms a human has to go and read a document for."""
    return tuple(s for s in platform_slugs() if not is_local_runtime(s))


def unknown_slugs(slugs: object) -> tuple[str, ...]:
    """Any of `slugs` that is not a platform on `Availability`, sorted."""
    known = set(platform_slugs())
    return tuple(sorted(s for s in slugs if s not in known))  # type: ignore[union-attr]
