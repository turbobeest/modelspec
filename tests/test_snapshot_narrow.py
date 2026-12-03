"""A narrowed build keeps the held-row check honest (MODEL-601).

The premier lineup builds from the data without its subscription, hardware and hardware-fit rows.
Dropping them with ``dataclasses.replace`` made every failed verdict on those rows look like a
verdict on a row id the data no longer has, so ``held_row_missing`` refused the whole build.
``decision.snapshot.narrow`` drops the rows and keeps their ids as present: a hold on a row the
data still has is neither reported missing nor released, and a hold on a truly vanished id still
fails the build.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from decision.snapshot import SnapshotBuildError, SnapshotInputs, build_snapshot, narrow
from tests.snapshot_records import SOURCES, model, offering, subscription, verification

TODAY = date(2026, 10, 19)
SID = "sambanova/subscription/pro"
PRICE_ID = f"{SID}#offering.subscription.price"


def _inputs(*verdicts) -> SnapshotInputs:
    return SnapshotInputs(
        models=[model("lab/alpha")], offerings=[offering("lab/alpha")],
        subscriptions=[subscription()], sources=dict(SOURCES), verifications=list(verdicts),
        check_held_rows=True)


def _held_price():
    """A failed latest verdict on the subscription's price row, which the data still has."""
    return verification("fact", PRICE_ID, "mismatch", day="2026-10-01", value=20)


def test_a_failed_verdict_on_a_dropped_row_does_not_fail_a_narrowed_build():
    inputs = _inputs(_held_price())
    build_snapshot(inputs, as_of=TODAY)  # the whole data: the row is there, nothing is missing
    # Dropping the rows by hand makes the hold look vanished: the MODEL-601 failure.
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(replace(inputs, subscriptions=()), as_of=TODAY)
    narrowed = narrow(inputs, subscriptions=())
    assert narrowed.subscriptions == ()
    assert ("fact", PRICE_ID) in narrowed.narrowed_row_ids
    build_snapshot(narrowed, as_of=TODAY)


def test_narrowing_releases_no_hold_on_a_vanished_row_id():
    gone = verification("fact", f"{SID}#offering.subscription.price_old", "mismatch",
                        day="2026-10-01", value=20)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(_inputs(_held_price(), gone), subscriptions=()), as_of=TODAY)


def test_narrow_records_only_the_rows_it_drops():
    kept, dropped = offering("lab/alpha"), offering("lab/alpha", provider="groq")
    inputs = replace(_inputs(), offerings=[kept, dropped])
    narrowed = narrow(inputs, offerings=[kept], hardware_fit_records=())
    kept_id = "sambanova/lab/alpha/global/standard#offering.price.input"
    dropped_id = "groq/lab/alpha/global/standard#offering.price.input"
    assert ("fact", dropped_id) in narrowed.narrowed_row_ids
    assert ("fact", kept_id) not in narrowed.narrowed_row_ids
    assert ("fact", PRICE_ID) not in narrowed.narrowed_row_ids  # subscriptions not narrowed
    # A second narrowing adds to the first.
    again = narrow(narrowed, subscriptions=())
    assert {("fact", dropped_id), ("fact", PRICE_ID)} <= again.narrowed_row_ids


def test_narrow_refuses_a_field_whose_row_ids_it_does_not_know():
    with pytest.raises(ValueError, match="models"):
        narrow(_inputs(), models=())


def test_the_premier_lineup_narrows_through_narrow():
    """The lineup's one narrowing goes through ``narrow``, never a bare ``replace``."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / "premier_live.py").read_text(
        encoding="utf-8")
    assert "narrow(inputs, offerings=offerings, subscriptions=()" in source
    assert "replace(inputs" not in source
