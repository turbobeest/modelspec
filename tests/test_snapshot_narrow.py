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

from decision.snapshot import (
    FactValue,
    SnapshotBuildError,
    SnapshotInputs,
    build_snapshot,
    load_snapshot_bytes,
    narrow,
)
from tests.snapshot_records import (
    SOURCES,
    embedding_model,
    model,
    offering,
    registry_with_not_applicable,
    subscription,
    verification,
)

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
    assert narrowed.narrowed_rows == {"subscriptions": tuple(inputs.subscriptions)}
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
    assert narrowed.narrowed_rows == {"offerings": (dropped,)}
    # A second narrowing adds to the first.
    again = narrow(narrowed, subscriptions=())
    assert again.narrowed_rows == {"offerings": (dropped,), "subscriptions": (subscription(),)}


OID = "groq/lab/alpha/global/standard"


def _price(fid, value, **window):
    row = {"id": fid, "subject": {"kind": "offering", "id": OID},
           "facet": "offering.price.input", "value": value, "state": "known",
           "sources": [{"source_id": "src-pricing", "snapshot_ref": "sha256:" + "0" * 64,
                        "cited_regions": ["r1"]}]}
    return {**row, **window}


def test_a_hold_on_a_price_entry_not_in_force_stays_missing_after_narrowing():
    """A whole build records only the schedule entry in force at ``as_of``; a hold on another
    entry's own id is missing there, and narrowing must not hide it."""
    now = _price(f"{OID}#price-now", 3.0, effective_until="2026-12-31")
    later = _price(f"{OID}#price-later", 4.0, effective_from="2027-01-01")
    base = offering("lab/alpha", provider="groq")
    facts = [f for f in base["facts"] if f["facet"] != "offering.price.input"]
    groq = {**base, "facts": [*facts, now, later]}
    inputs = replace(_inputs(verification("fact", later["id"], "mismatch", day="2026-10-01",
                                          value=4.0)),
                     offerings=[offering("lab/alpha"), groq])
    kept = [offering("lab/alpha")]
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, offerings=kept), as_of=TODAY)
    # The entry in force is recorded, so a hold on it is no orphan either way.
    held_now = replace(inputs, verifications=[
        verification("fact", now["id"], "mismatch", day="2026-10-01", value=3.0)])
    build_snapshot(held_now, as_of=TODAY)
    build_snapshot(narrow(held_now, offerings=kept), as_of=TODAY)


def test_a_hold_on_an_invalid_hardware_fit_record_stays_missing_after_narrowing():
    """An invalid hardware-fit record is quarantined before its id is recorded; with no ``id``
    at all narrowing does not fail on it."""
    invalid = {"id": "lab/alpha#fit-broken", "model": "lab/alpha"}
    held = verification("fact", invalid["id"], "mismatch", day="2026-10-01")
    inputs = replace(_inputs(held), hardware_fit_records=[invalid, {"model": "lab/alpha"}])
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, hardware_fit_records=()), as_of=TODAY)


def test_a_hold_on_a_malformed_fact_stays_missing_after_narrowing():
    """A fact with no state stops a whole build before its ids are recorded; narrowing does not
    count them as present."""
    facts = [{k: v for k, v in f.items() if k != "state"}
             if f["facet"] == "offering.subscription.price" else f
             for f in subscription()["facts"]]
    inputs = replace(_inputs(_held_price()), subscriptions=[subscription(facts=facts)])
    with pytest.raises(KeyError):
        build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, subscriptions=()), as_of=TODAY)


def test_a_hold_on_a_subscription_the_whole_build_refuses_stays_missing_after_narrowing():
    """A subscription with no name, or a second copy of one, stops the whole build before its
    facts' ids are recorded; narrowing does not count them as present."""
    extra = {**subscription()["facts"][0], "id": f"{SID}#price-copy"}
    held = verification("fact", extra["id"], "mismatch", day="2026-10-01", value=20)
    nameless = {k: v for k, v in subscription(facts=[extra]).items() if k != "name"}
    for rows in ([nameless], [subscription(), subscription(facts=[extra])]):
        inputs = replace(_inputs(held), subscriptions=rows)
        with pytest.raises((KeyError, SnapshotBuildError)):
            build_snapshot(inputs, as_of=TODAY)
        with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
            build_snapshot(narrow(inputs, subscriptions=()), as_of=TODAY)


def test_a_hold_on_a_falsy_fact_id_stays_missing_after_narrowing():
    """A fact whose id is falsy (``0``) and that never reaches ``_admit`` (state unknown) has no
    such id recorded by a whole build; narrowing does not count it as present."""
    zero = {**subscription()["facts"][0], "id": 0, "state": "unknown", "value": None}
    facts = [zero, *subscription()["facts"][1:]]
    held = verification("fact", "0", "mismatch", day="2026-10-01", value=None)
    inputs = replace(_inputs(held), subscriptions=[subscription(facts=facts)])
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, subscriptions=()), as_of=TODAY)


def test_narrow_refuses_a_field_whose_row_ids_it_does_not_know():
    with pytest.raises(ValueError, match="sources"):
        narrow(_inputs(), sources=())
    # Evidence holds are carried by current rows, which a narrowed build would not have.
    with pytest.raises(ValueError, match="evidence"):
        narrow(_inputs(), evidence=())


def test_the_premier_lineup_narrows_through_narrow():
    """The lineup's one narrowing goes through ``narrow``, never a bare ``replace``."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / "premier_live.py").read_text(
        encoding="utf-8")
    assert "narrow(inputs, offerings=offerings, subscriptions=()" in source
    assert "replace(inputs" not in source


def test_the_admission_draft_audit_narrows_and_does_not_run_the_data_held_row_check():
    """The drafter's one-model audit narrows through ``narrow`` (its held list still resolves
    listings on other cards) and leaves the held-row check to whole-data builds."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / "admission_drafter.py"
              ).read_text(encoding="utf-8")
    assert "replace(narrow(inputs, models=[model], offerings=offerings, subscriptions=[]," in source
    assert "evidence=[], check_held_rows=False," in source


def test_a_dropped_model_records_no_held_row_id():
    """Models narrow for the held list only: a hold on a dropped model's fact is still missing."""
    alpha, beta = model("lab/alpha"), model("lab/beta")
    held = verification("fact", "lab/beta#model.context_window", "mismatch", day="2026-10-01")
    inputs = replace(_inputs(held), models=[alpha, beta], offerings=[], subscriptions=[])
    build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, models=[alpha]), as_of=TODAY)


def test_a_dropped_model_takes_its_subject_before_a_dropped_subscription():
    """A model whose id collides with a subscription's stops the whole build before the
    subscription's facts are recorded; narrowing both away does not count them."""
    clash = model(SID)
    inputs = replace(_inputs(_held_price()), models=[model("lab/alpha"), clash])
    with pytest.raises(SnapshotBuildError):
        build_snapshot(inputs, as_of=TODAY)
    with pytest.raises(SnapshotBuildError, match="held_row_missing: 1 failed verdict"):
        build_snapshot(narrow(inputs, models=[model("lab/alpha")], subscriptions=()),
                       as_of=TODAY)


def test_a_dropped_model_sharing_a_kept_subscriptions_subject_stops_the_build():
    clash = model(SID)
    inputs = replace(_inputs(_held_price()), models=[model("lab/alpha"), clash])
    with pytest.raises(SnapshotBuildError):
        build_snapshot(inputs, as_of=TODAY)  # control: the whole build refuses the duplicate
    with pytest.raises(SnapshotBuildError, match="shares subject"):
        build_snapshot(narrow(inputs, models=[model("lab/alpha")]), as_of=TODAY)


def test_a_narrowed_build_carries_a_derived_not_applicable_row(tmp_path):
    """The premier lineup is a narrowed build: it derives the state as a whole build does
    (MODEL-638)."""
    registry = registry_with_not_applicable(tmp_path, {
        "feature.tool_calling": {
            "vectoriser": "this kind of model returns vectors or scores, not generated text"}})
    embed = embedding_model("lab/embed")
    inputs = replace(_inputs(), models=[model("lab/alpha"), embed],
                     offerings=[offering("lab/alpha"), offering("lab/embed")])
    whole = build_snapshot(inputs, registry=registry, as_of=TODAY)
    narrowed = build_snapshot(narrow(inputs, subscriptions=()), registry=registry, as_of=TODAY)
    for built in (whole, narrowed):
        index = load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
        for cid in ("lab/embed", "sambanova/lab/embed/global/standard"):
            assert index.fact(cid, "feature.tool_calling") == FactValue("not_applicable")
