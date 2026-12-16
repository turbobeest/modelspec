"""MODEL-605: release and listing-end rows, the gate's cutoff, re-file re-listing, dated prices.

2. The gate bounds a stale-hold release by a cutoff (now plus a small clock skew): a future-dated
   release row releases nothing, at the gate as in the build.
4. The gate and release writers append a held listing's end row themselves after a re-file, so a
   re-file of a once-listed fact to another value never brings its listing back.
5. A dated price's listing ends on a re-file that keeps its listed dates, and only then; one that
   moves them is refused with a fixed phrase.

Items 1 and 3 (a release or end row appended without its fact's re-file) are the data
repository's check. Every fixture is synthetic.
"""

import json
import socket
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml
from decision import held_list
from decision.cited_change import retained_agreement, stating_private
from decision.held_list import DATED_PRICE, end_after_refile, end_row, evidence_problem, line
from decision.quarantine_clearing import AttemptLog
from decision.stale_hold_release import CLOCK_SKEW, gate_cutoff, gate_inputs

import tests.test_model603_verify_gate as base
from tests.test_model603_held_listing_end import card_fact, check, listing, refile
from tests.test_model603_verify_gate import (
    FACET,
    FILED,
    RD,
    SUBJECT,
    file_release,
    holds,
    pair,
    prepared,
    serve,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tests.test_reader_template_v2 import close_facet

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))
    # These tests exercise @1 retained_agreement refiles on FACET (MODEL-605); keep FACET on @1
    # after 2026-12-21.
    close_facet(monkeypatch, FACET)


@pytest.fixture
def data(tmp_path, monkeypatch):
    return base.Data(tmp_path / "data", monkeypatch)


@pytest.fixture
def held(data):
    data.facts = [dict(id=f"{SUBJECT}#{RD}", facet=RD, value="2026-08-12", state="known",
                       sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    data.log_rows = [base.mismatch_row([{"field": "value", "expected": "2026-08-12",
                                         "found": "2026-04-24"}], fact_id=f"{SUBJECT}#{RD}",
                                       value_hash="sha256:" + "f" * 64)]
    data.attempt_lines = [base.agreement_line()]
    data.write()
    return data


def write_listing(data, entry):
    (data.root / "verification/held.jsonl").write_text(json.dumps(entry, sort_keys=True) + "\n")


def segment_rows(data):
    return [json.loads(x) for p in sorted((data.root / "verification").glob("log-*.jsonl"))
            for x in p.read_text().splitlines()]


# --- item 2: the gate's cutoff ------------------------------------------------------------------


def test_the_gate_cutoff_is_now_plus_a_small_skew(data):
    late = datetime(2026, 12, 4, 23, 55, tzinfo=UTC)
    assert gate_cutoff(late) == date(2026, 12, 5)
    assert gate_cutoff(datetime(2026, 12, 4, 12, tzinfo=UTC)) == date(2026, 12, 4)
    assert timedelta(0) < CLOCK_SKEW <= timedelta(hours=1)
    assert gate_inputs(data.root, now=late).cutoff == date(2026, 12, 5)
    assert gate_inputs(data.root, date(2026, 11, 1)).cutoff == date(2026, 11, 1)
    # Never unbounded: a caller that names no cutoff gets now plus the skew.
    assert gate_inputs(data.root).cutoff == gate_cutoff()


def test_a_future_dated_release_row_releases_nothing_at_the_gate(held):
    out = prepared(held)
    row = json.loads(out.row.model_dump_json())
    row["date"] = (gate_cutoff() + timedelta(days=1)).isoformat()
    held.facts = [out.fact]
    held.log_rows.append(row)
    held.write()
    assert holds(held) != []  # the hold stands at the gate
    held.log_rows[-1] = json.loads(out.row.model_dump_json())  # dated on the agreement's day
    held.write()
    assert holds(held) == []


def test_the_site_load_bounds_a_release_by_its_own_cutoff(held):
    from decision.cited_change import held_rows
    from pipeline.load import _correction_inputs

    file_release(held, prepared(held))  # the release row is dated 2026-12-04
    _, verdicts, cutoff = _correction_inputs(held.root, date(2026, 12, 3), True)
    assert cutoff == date(2026, 12, 3) and verdicts.release_inputs.cutoff == cutoff
    with stating_private(True):
        assert held_rows(verdicts, (f"{SUBJECT}#{RD}",), held.facts[0]) != []
    _, verdicts, _ = _correction_inputs(held.root, None, True)
    with stating_private(True):
        assert held_rows(verdicts, (f"{SUBJECT}#{RD}",), held.facts[0]) == []


# --- item 4: the writers end the listing themselves ---------------------------------------------


def test_the_release_writer_ends_the_facts_listing_in_the_same_change(held):
    from scripts import release_stale_hold

    entry = listing(RD)
    write_listing(held, entry)
    args = ["--data-dir", str(held.root), "--subject", SUBJECT, "--facet", RD,
            "--source", base.SID]
    assert release_stale_hold.main([*args, "--write"]) == 0
    rows = segment_rows(held)
    assert [r["method"] for r in rows] == ["stale-hold-release@1", "held-listing-end@1"]
    assert check(held, RD, entry) == (set(), [])


def test_a_refile_to_another_value_does_not_bring_the_listing_back(data, monkeypatch):
    from decision import cited_change as gate_module

    entry = listing(FACET)
    write_listing(data, entry)
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    assert end_after_refile(data.root, SUBJECT, FACET, write=True)["outcome"] == "ended"
    assert check(data, FACET, entry) == (set(), [])
    # A correction to another value: the first end row is bound to the value it ended on, so the
    # listing comes back (the old failure) until the writer appends a new end row.
    monkeypatch.setattr(gate_module, "_http_once", serve())
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(["text", "image"]), correct=True))
    assert card_fact(data, FACET)["value"] != FILED
    assert check(data, FACET, entry)[1] != []
    out = end_after_refile(data.root, SUBJECT, FACET, write=True)
    assert out == {"outcome": "ended", "problem": None, "written": True}
    assert check(data, FACET, entry) == (set(), [])


def test_a_fact_with_no_listing_writes_nothing(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    assert end_after_refile(data.root, SUBJECT, FACET, write=True)["outcome"] == "no_listing"
    assert segment_rows(data) == []


def test_a_fact_not_refiled_is_refused_and_writes_nothing(data):
    write_listing(data, listing(FACET))
    out = held_list.end_listing_after_write(data.root, SUBJECT, FACET)
    assert out["outcome"] == "refused" and not out["written"]
    assert out["problem"] == "the fact as filed rests on no admitted record"
    assert segment_rows(data) == []


def test_the_gate_writer_reports_the_listing_it_checked(tmp_path, monkeypatch):
    from scripts import cited_offering

    from tests import test_cited_offering as offering
    from tests.test_quarantine_clearing import plant, verification

    d = offering.Data(tmp_path / "data", monkeypatch)
    plant(d.root, verification("fact", offering.FACT_ID, "mismatch", day="2026-09-20", value=45))
    out = offering.retention(clear_quarantine=True)
    assert out.changed, (out.reason, out.detail)
    seen = []
    monkeypatch.setattr(held_list, "end_listing_after_write",
                        lambda root, subject, facet: seen.append((subject, facet))
                        or {"outcome": "no_listing", "problem": None, "written": False})
    report = {}
    cited_offering.apply(out, data_dir=d.root, report=report)
    assert seen == [(out.record["subject"], out.record["facet"])]
    assert report["listing"]["outcome"] == "no_listing"


# --- item 5: a dated price's listing -----------------------------------------------------------


OID, PRICE = "openai/openai/gpt-x/global/standard", "offering.price.input"
AT = datetime(2026, 11, 27, 9, tzinfo=UTC)


def price(value=2.5, start="2026-10-01"):
    return {"id": f"{OID}#{PRICE}", "facet": PRICE, "value": value, "state": "known",
            "effective_from": start, "effective_until": None}


def split_line():
    from decision.cited_change import fact_epoch

    return {"subject": OID, "facet": PRICE, "epoch": fact_epoch(price()),
            "url": "https://lab.example.com", "complete": True, "agreed": False,
            "agreed_value": None, "harness": True, "kind": "split",
            "page_sha256": "3" * 64, "text_sha256": "a" * 64, "prompt_sha256": "4" * 64,
            "at": "2026-11-27T08:00:00+00:00", "filed_value": 2.5,
            "readers": [{"reader_id": "a", "family": "openai", "version": "1", "value": 2.5},
                        {"reader_id": "b", "family": "anthropic", "version": "1",
                         "value": 3.0}]}


def price_listing():
    from decision.model import fact_verification_value, value_hash

    raw = json.dumps(split_line(), sort_keys=True, ensure_ascii=False)
    entry = line(subject=OID, facet=PRICE, value_hash=value_hash(fact_verification_value(
        price())), reason="split", attempt_line=raw, at=AT)
    return entry, AttemptLog([raw])


def test_a_dated_price_listings_evidence_is_shown_through_the_filed_dates():
    entry, log = price_listing()
    # Re-filed at another price, the same period: the listed hash is shown with the dates.
    assert evidence_problem(entry, log=log, dates=price(3.0)) is None
    # Moved to another period: the listed dates cannot be shown, by a fixed phrase.
    assert evidence_problem(entry, log=log, dates=price(3.0, "2026-12-01")) == DATED_PRICE
    # No dates given (an undated reading of the hash): as before, never a match.
    assert evidence_problem(entry, log=log) == ("the attempt was read against another value "
                                                "than the listed one")


@pytest.mark.parametrize("start, ends", [("2026-10-01", True), ("2026-12-01", False)])
def test_a_dated_price_listing_ends_only_on_a_refile_that_keeps_its_dates(monkeypatch, start,
                                                                          ends):
    entry, log = price_listing()
    refiled = price(3.0, start)
    later = datetime(2026, 12, 2, 9, tzinfo=UTC)
    monkeypatch.setattr(held_list, "refiled_at", lambda *a, **k: later)
    row = json.loads(end_row(entry=entry, fact=refiled, on=later.date()).model_dump_json())
    verdicts = SimpleNamespace(ends=[row])
    assert held_list.ended(entry, refiled, log=log, verdicts=verdicts, sources={}, history={},
                           cutoff=date(2026, 12, 4)) is ends


def test_the_end_tool_names_the_dated_price_refusal(tmp_path, monkeypatch):
    from decision import cited_change

    entry, log = price_listing()
    (tmp_path / "verification").mkdir()
    (tmp_path / "verification/held.jsonl").write_text(json.dumps(entry) + "\n")
    (tmp_path / "verification/cited-attempts.jsonl").write_text(log.lines[0] + "\n")
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry/sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": []}))
    monkeypatch.setattr(cited_change, "lookup", lambda s, f, root: SimpleNamespace(
        fact=price(3.0, "2026-12-01")))
    out = end_after_refile(tmp_path, OID, PRICE, write=True)
    assert out["outcome"] == "refused" and DATED_PRICE in out["problem"]
    assert not out["written"]


# --- Codex round 1 -----------------------------------------------------------------------------


def test_a_future_dated_end_row_never_makes_an_unresolved_listing_stand(data, monkeypatch):
    from decision import cited_change as gate_module

    entry = listing(FACET)
    monkeypatch.setattr(gate_module, "_http_once", serve())
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(["text", "image"]), correct=True))
    fact = card_fact(data, FACET)
    future = datetime.now(UTC).date() + timedelta(days=1)
    data.log_rows.append(json.loads(end_row(entry=entry, fact=fact, on=future)
                                    .model_dump_json()))
    data.write()
    # A build as of today does not know the row, and the listing (on the old value) does not
    # resolve: the build fails, as without the row; a build that knows the row sees it ended.
    today = datetime.now(UTC).date()
    assert check(data, FACET, entry, cutoff=today)[1] != []
    assert check(data, FACET, entry, cutoff=future) == (set(), [])


def test_the_site_load_resolves_held_listings_as_of_its_own_day(tmp_path, monkeypatch):
    from pipeline import load

    # MODEL-669: a private load needs the terms register, named by the variable
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry/source-terms.json").write_text("{}")
    monkeypatch.setenv("MODELSPEC_DATA_DIR", str(tmp_path))

    seen = []

    def inputs(root, as_of, private=False):
        seen.append(as_of)
        raise load.LoadError("stop")

    monkeypatch.setattr(load, "_correction_inputs", inputs)
    (tmp_path / "verification").mkdir()
    (tmp_path / "verification/held.jsonl").write_text(json.dumps(listing(FACET, line="sha256:"
                                                                         + "2" * 64)) + "\n")
    with pytest.raises(load.LoadError):
        load._held_standing(tmp_path, tmp_path, True, date(2026, 11, 30))
    assert seen == [date(2026, 11, 30)]
