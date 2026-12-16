"""MODEL-603 round 2a: a held listing ends when its fact is re-filed through an admitted record.

A listing (``verification/held.jsonl``) ends only when the fact, as filed now, rests on an
admitted record whose agreement is later than the listing (a gate filing, a stale-hold release,
a confirmed absence, a confirmation or a correction), and the verification log records the end
(``held_list.end_row``). Otherwise it resolves or fails as before. Every fixture is synthetic.
"""

import json
import socket
from datetime import UTC, date, datetime, timedelta

import pytest
import yaml
from decision import cited_change as gate_module
from decision.cited_change import cited_change, lookup, retained_agreement
from decision.cited_reader import ATTEMPTS_FILE
from decision.held_list import END_AGENT, end_row, is_end_row, standing
from decision.hold_evidence import REFUSALS_FILE, read_refusals
from decision.model import verification_row_counts
from decision.owner_ruling import read_json_log
from decision.quarantine_clearing import AttemptLog
from decision.retained_correction import filed_fact
from decision.snapshot import _Compiler
from decision.stale_hold_release import attach, gate_inputs

import tests.test_model603_verify_gate as base
from tests.test_model603_verify_gate import (
    CITE_ONLY,
    FACET,
    FILED,
    LONG,
    RD,
    SUBJECT,
    VALUE,
    file_release,
    pair,
    prepared,
    serve,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tests.test_reader_template_v2 import close_facet

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))
    # These tests exercise @1 gate filings on RD and FACET (MODEL-603); keep both on @1 after
    # 2026-12-20 / 2026-12-21.
    close_facet(monkeypatch, RD)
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


EARLY = "2026-11-01T00:00:00+00:00"
CUTOFF = datetime.now(UTC).date() + timedelta(days=1)


def bound(value, facet=FACET, state="known"):
    from decision.model import fact_verification_value, value_hash

    return value_hash(fact_verification_value({"facet": facet, "value": value, "state": state}))


LISTED = {FACET: bound(FILED), RD: bound("2026-08-12", RD)}


def refusal(facet, value_hash, at, fact_id=None):
    """The gate's own refusal line for the listed fact and value (``hold_evidence``), logged once
    in the data directory the fixture names, before the listing; its line hash."""
    import os
    from pathlib import Path

    from decision.hold_evidence import REFUSALS_FILE, log_refusal, read_refusals, refusal_line
    from decision.quarantine_clearing import line_hash

    subject, _, fct = (fact_id or f"{SUBJECT}#{facet}").partition("#")
    line = refusal_line(subject=subject, facet=fct, value_hash=value_hash, reason="quarantined",
                        epoch="initial", source_id="readme", fetched=False,
                        at=datetime.fromisoformat(at) - timedelta(hours=1))
    path = Path(os.environ["MODELSPEC_DATA_DIR"]) / REFUSALS_FILE
    want = json.dumps(line, sort_keys=True)
    raws = read_refusals(path) if path.is_file() else []
    if not any(json.loads(r) == line for r in raws):
        log_refusal(line)
        raws = read_refusals(path)
    return line_hash(next(r for r in raws if json.loads(r) == line)) if want else None


def listing(facet, *, at=EARLY, fact_id=None, value_hash=None, line=None):
    value_hash = value_hash or LISTED[facet]
    return {"rule": "held-fact@1", "subject": SUBJECT, "facet": facet,
            "fact_id": fact_id or f"{SUBJECT}#{facet}", "value_hash": value_hash,
            "reason": "refused",
            "line": line or refusal(facet, value_hash, at, fact_id), "verdicts": [],
            "recorded_at": at}


def card_fact(data, facet):
    front = (data.root / "models/acme/widget-7b.md").read_text().split("---")[1]
    return next(f for f in yaml.safe_load(front)["facts"] if f["facet"] == facet)


def check(data, facet, entry=None, fact=None, cutoff=None):
    """``standing`` as the private build calls it, for one listing."""
    entry = entry or listing(facet)
    fact = fact or card_fact(data, facet)
    ranked = attach(_Compiler._verification_log(
        read_json_log(data.root / "verification/log.jsonl"), retire=True), gate_inputs(data.root))
    sources = {r["id"]: r["url"] for r in data.sources}
    return standing([entry], fact_at=lambda s, f: fact if f == facet else None,
                    log=AttemptLog.read(data.root / ATTEMPTS_FILE), verdicts=ranked,
                    sources=sources, history={}, cutoff=cutoff or CUTOFF,
                    refusals=read_refusals(data.root / REFUSALS_FILE)
                    if (data.root / REFUSALS_FILE).is_file() else [])


def end(data, facet, *, entry=None, on=None):
    fact = card_fact(data, facet)
    row = end_row(entry=entry or listing(facet), fact=fact, on=on or datetime.now(UTC).date())
    data.log_rows.append(json.loads(row.model_dump_json()))
    data.write()


def refile(data, outcome):
    assert outcome.changed, (outcome.reason, outcome.detail)
    record = {k: v for k, v in outcome.record.items() if k not in {"clearings", "read_against"}}
    data.facts = [filed_fact(data.fact, record)]
    data.write()


def ends_only_with_its_row(data, facet, entry=None):
    """Before the end row the listing fails as before; with it, the listing has ended."""
    entry = entry or listing(facet)
    assert check(data, facet, entry)[1] != []
    end(data, facet, entry=entry)
    assert check(data, facet, entry) == (set(), [])


# --- each admitted path --------------------------------------------------------------------------


def test_a_confirmation_ends_the_listing(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    ends_only_with_its_row(data, FACET)


def test_a_confirmed_absence_ends_the_listing(data):
    data.fact.update(state="not_disclosed", value=None)
    data.write()
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(None), request=serve(LONG)))
    ends_only_with_its_row(data, FACET, listing(
        FACET, value_hash=bound(None, state="not_disclosed")))


def test_a_correction_ends_the_listing(data, monkeypatch):
    monkeypatch.setattr(gate_module, "_http_once", serve())
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(["text", "image"]), correct=True))
    ends_only_with_its_row(data, FACET)


def test_a_gate_filing_on_a_cite_only_page_ends_the_listing(data):
    data.facts = [dict(id=f"{SUBJECT}#{RD}", facet=RD, value="2026-08-12", state="known",
                       sources=[dict(source_id="note", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    data.write()
    refile(data, cited_change(subject=SUBJECT, facet=RD, source_id="note",
                              readers=pair(VALUE), request=serve(LONG, CITE_ONLY)))
    ends_only_with_its_row(data, RD)


def test_a_stale_hold_release_ends_the_listing(held):
    file_release(held, prepared(held))
    ends_only_with_its_row(held, RD)


# --- negatives -----------------------------------------------------------------------------------


def test_a_forged_end_row_on_a_fact_never_refiled_ends_nothing(data):
    end(data, FACET)
    # The end row is ignored: the listing resolves and stands, exactly as without it.
    assert check(data, FACET) == ({(SUBJECT, FACET)}, [])


def test_an_end_row_dated_before_the_agreement_ends_nothing(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET, on=date(2026, 11, 2))
    assert check(data, FACET)[1] != []


def test_a_listing_recorded_after_the_refile_does_not_end(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET)
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert check(data, FACET, listing(FACET, at=later))[1] != []


def test_an_end_row_for_a_different_fact_ends_nothing(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET, entry=listing(FACET, fact_id=f"{SUBJECT}#model.output_modalities"))
    assert check(data, FACET)[1] != []


def test_an_end_row_for_another_listing_of_the_fact_ends_nothing(data):
    """An end names its listing: an older listing's end never ends a later one."""
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET, entry=listing(FACET, at="2026-10-01T00:00:00+00:00"))
    assert check(data, FACET)[1] != []


def test_a_malformed_listing_does_not_end(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    for entry in ({**listing(FACET), "reason": "other"},
                  {**listing(FACET), "verdicts": ["x"]}):
        end(data, FACET, entry=entry)
        assert check(data, FACET, entry)[1] != []


def test_a_hand_written_minimal_gate_block_ends_nothing(data):
    data.facts = [dict(id=f"{SUBJECT}#{RD}", facet=RD, value="2026-08-12", state="known",
                       sources=[dict(source_id="note", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    data.write()
    refile(data, cited_change(subject=SUBJECT, facet=RD, source_id="note",
                              readers=pair(VALUE), request=serve(LONG, CITE_ONLY)))
    fact = card_fact(data, RD)
    for change in (lambda b: [r.pop("manifest") for r in b["readers"]],
                   lambda b: [r.update(manifest={"forged": True}) for r in b["readers"]],
                   lambda b: b.update(extra=1)):
        forged = json.loads(json.dumps(fact))
        change(forged["derivation"]["cited_change"])
        end(data, RD)
        assert check(data, RD, fact=forged)[1] != []
    assert check(data, RD, fact=fact) == (set(), [])


def test_a_forged_block_ends_nothing(data):
    """A block that no logged agreement made is no admitted record, end row or not."""
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET)
    fact = card_fact(data, FACET)
    fact["derivation"]["cited_change"]["text_sha256"] = "f" * 64
    assert check(data, FACET, fact=fact)[1] != []


def test_a_release_whose_row_is_missing_does_not_end_the_listing(held):
    out = prepared(held)
    held.facts = [out.fact]
    held.write()
    end(held, RD)
    assert check(held, RD)[1] != []


def test_the_end_row_is_never_a_verdict():
    fact = {"facet": FACET, "value": FILED, "state": "known"}
    row = json.loads(end_row(entry=listing(FACET, line="sha256:" + "2" * 64), fact=fact,
                             on=date(2026, 12, 4)).model_dump_json())
    assert is_end_row(row) and row["verifier"]["agent"] == END_AGENT
    assert not verification_row_counts(row, retire=False)
    assert not verification_row_counts(row, retire=True)


def test_the_script_appends_the_end_row_to_the_month_segment(data):
    from scripts import end_held_listing

    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    (data.root / "verification/held.jsonl").write_text(json.dumps(listing(FACET)) + "\n")
    args = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", FACET]
    assert end_held_listing.main(args) == 0
    assert list((data.root / "verification").glob("log-*.jsonl")) == []
    assert end_held_listing.main([*args, "--write"]) == 0
    (segment,) = (data.root / "verification").glob("log-*.jsonl")
    (row,) = [json.loads(x) for x in segment.read_text().splitlines()]
    assert is_end_row(row)
    assert check(data, FACET) == (set(), [])
    assert lookup(SUBJECT, FACET).fact["value"] == FILED


@pytest.mark.parametrize("facet", [FACET])
def test_a_listing_on_a_fact_not_refiled_resolves_or_fails_as_before(data, facet):
    assert check(data, facet) == ({(SUBJECT, facet)}, [])
    assert check(data, facet, listing(facet, line="sha256:" + "2" * 64))[1] != []


def test_a_malformed_end_row_ends_nothing(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    row = json.loads(end_row(entry=listing(FACET), fact=card_fact(data, FACET),
                             on=datetime.now(UTC).date()).model_dump_json())
    for broken in ({**row, "verifier": {"agent": END_AGENT,
                                        "method": row["verifier"]["method"]}},
                   {**row, "collector": {**row["collector"], "model_family": "gpt-5"}}):
        data.log_rows = [broken]
        data.write()
        assert check(data, FACET)[1] != []


def test_a_later_identical_read_that_filed_nothing_does_not_end_the_listing(data):
    """The record rests on the read its own gate call made, not a later identical re-read."""
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    fact = card_fact(data, FACET)
    # The same record, as if filed by a call two hours before the agreement now logged.
    earlier = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0).isoformat()
    fact["sources"][0]["retrieved_at"] = earlier
    end(data, FACET)
    assert check(data, FACET, fact=fact)[1] != []


def test_a_gate_block_missing_a_reader_field_ends_nothing(data):
    data.facts = [dict(id=f"{SUBJECT}#{RD}", facet=RD, value="2026-08-12", state="known",
                       sources=[dict(source_id="note", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    data.write()
    refile(data, cited_change(subject=SUBJECT, facet=RD, source_id="note",
                              readers=pair(VALUE), request=serve(LONG, CITE_ONLY)))
    fact = card_fact(data, RD)
    end(data, RD)
    for change in (lambda r: r.pop("version"), lambda r: r.update(finding="not_stated")):
        forged = json.loads(json.dumps(fact))
        for r in forged["derivation"]["cited_change"]["readers"]:
            change(r)
        assert check(data, RD, fact=forged)[1] != []


# --- a build dated before the re-file (MODEL-603 round 2c) ---------------------------------------

PAST = date(2026, 11, 27)


def test_a_release_after_the_cutoff_leaves_the_listing_standing_not_failing(held):
    """The deepseek shape: a stale-hold release and its listing's end, both after a past cutoff.
    That build withholds the fact as held; a build after them sees the listing ended."""
    file_release(held, prepared(held))
    entry = listing(RD)
    end(held, RD, entry=entry)
    key = (SUBJECT, RD)
    assert check(held, RD, entry, cutoff=PAST) == ({key}, [])
    assert check(held, RD, entry) == (set(), [])


def test_a_refile_before_the_cutoff_with_its_end_after_it_stands(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    today = datetime.now(UTC).date()
    end(data, FACET, on=today)
    # A build as of a past day stands the listing; one as of today sees it ended. A row dated
    # after today is known to no build (MODEL-605: test_model605_hold_rows).
    assert check(data, FACET, cutoff=today - timedelta(days=6)) == ({(SUBJECT, FACET)}, [])
    assert check(data, FACET, cutoff=today) == (set(), [])


def test_an_orphaned_listing_still_fails_a_past_dated_build(data):
    """No gate-logged hold, or no admitted re-file at any time: the listing fails as before,
    at any cutoff."""
    orphan = listing(FACET, line="sha256:" + "2" * 64)
    end(data, FACET, entry=orphan)
    assert check(data, FACET, orphan, cutoff=PAST)[1] != []
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    forged = card_fact(data, FACET)
    forged["derivation"]["cited_change"]["text_sha256"] = "f" * 64
    end(data, FACET)
    for cutoff in (PAST, None):
        assert check(data, FACET, fact=forged, cutoff=cutoff)[1] != []


def test_an_end_row_naming_another_listing_still_fails_a_past_dated_build(data):
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    end(data, FACET, entry=listing(FACET, at="2026-10-01T00:00:00+00:00"))
    assert check(data, FACET, cutoff=PAST)[1] != []


def test_a_listing_whose_own_evidence_is_forged_never_ends_or_stands(data):
    """An end row and a valid re-file do not rescue a listing that names no gate-logged hold:
    it fails a past-dated build and a current one, as it always did."""
    refile(data, retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                                    readers=pair(), request=serve()))
    forged = listing(FACET, line="sha256:" + "2" * 64)
    end(data, FACET, entry=forged)
    for cutoff in (PAST, None):
        assert check(data, FACET, forged, cutoff=cutoff)[1] != []


def test_an_untagged_or_valueless_line_is_no_evidence_for_a_known_listing():
    """A split line logged without the filed value is evidence only for a listing of a fact
    filed with no value (the gate logs ``filed_value`` on every read of a known fact)."""
    from decision.held_list import evidence_problem
    from decision.quarantine_clearing import AttemptLog, line_hash

    line = {"subject": SUBJECT, "facet": FACET, "epoch": "initial", "url": base.URL,
            "complete": True, "harness": True, "agreed": False, "kind": "split",
            "prompt_sha256": "a" * 64, "page_sha256": "a" * 64, "text_sha256": "a" * 64,
            "at": "2026-10-01T00:00:00+00:00",
            "readers": [{"reader_id": "codex", "family": "gpt-5", "version": "1", "value": ["x"]},
                        {"reader_id": "claude", "family": "claude-sonnet-5", "version": "1",
                         "value": ["y"]}]}
    raw = json.dumps(line, sort_keys=True)
    log = AttemptLog([raw])
    entry = {**listing(FACET, line=line_hash(raw)), "reason": "split"}
    assert evidence_problem(entry, log=log) is not None  # known listed value, no filed_value
    absent = {**entry, "value_hash": bound(None, state="not_disclosed")}
    assert evidence_problem(absent, log=log) is None
    filed = json.dumps({**line, "filed_value": FILED}, sort_keys=True)
    entry = {**entry, "line": line_hash(filed)}
    assert evidence_problem(entry, log=AttemptLog([filed])) is None
