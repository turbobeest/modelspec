"""Pin the site-build day for a full-site fixture (MODEL-634).

Provider lifecycle notices (registry/lifecycle-notices.yaml) drop offerings by date, so page
counts move when the real date passes a notice (next: 2027-01-28). Only the builds whose counts
depend on that use this; every other build keeps the real clock.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date

BUILD_DAY = date(2026, 12, 12)


@contextmanager
def pinned_build_day(day: date = BUILD_DAY):
    """Stamp ``export.make_build`` with ``day``; ``build_site`` derives its day from the stamp."""
    import pytest

    from pipeline import export

    make_build = export.make_build
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(export, "make_build", lambda *args, **kwargs: replace(
            make_build(*args, **kwargs), built_at=f"{day.isoformat()}T12:00:00+00:00"))
        yield
