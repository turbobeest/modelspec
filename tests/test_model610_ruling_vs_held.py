"""MODEL-610: a past-date build keeps a later-ruled fact held while its listing stands.

A ruled fact whose ruling is dated after a build's cutoff is not known to that build
(``_Compiler._ruling_known``, MODEL-551). When a held listing of that fact stands at the cutoff
(#1242: its end comes only after it), the fact is served as held as of that date, not as a gap.
With no standing listing, or one recorded after the cutoff, the later ruling still leaves a
gap; a ruling on or before the cutoff still files the fact. Every fixture is synthetic.
"""

import json
import socket
from datetime import UTC, datetime, timedelta

import pytest

import tests.test_model603_verify_gate as base
from decision.cited_change import fact_epoch
from decision.held_list import HELD_FILE, end_after_refile
from decision.quarantine_clearing import line_hash
from decision.snapshot import HELD_LISTED, _compile, collect_repo
from tests import test_model607_retained_ruling as r607
from tests.test_model603_held_listing_end import bound, listing
from tests.test_model603_verify_gate import SUBJECT

CW = r607.CW
NOW = datetime.now(UTC)
TODAY = NOW.date()
PAST = TODAY - timedelta(days=2)  # the listing's day: after the split, before the ruling
SPLIT_AT = (NOW - timedelta(days=3)).replace(microsecond=0).isoformat()
LISTED_AT = (NOW - timedelta(days=2)).replace(microsecond=0).isoformat()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture
def data(tmp_path, monkeypatch):
    found = base.Data(tmp_path / "data", monkeypatch)
    found.facts = [dict(id=f"{SUBJECT}#{CW}", facet=CW, value=262144, state="known",
                        sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                      cited_regions=["model-spec"])])]
    found.write()
    found.epoch = fact_epoch(found.fact)
    found.attempt_lines = [r607.split_line(found.epoch, at=SPLIT_AT)]
    found.write()
    (found.root / "benchmarks").mkdir(exist_ok=True)
    return found


def list_held(data, at=LISTED_AT):
    entry = listing(CW, at=at, value_hash=bound(262144, CW),
                    line=line_hash(data.attempt_lines[0]))
    entry["reason"] = "split"
    (data.root / HELD_FILE).write_text(json.dumps(entry, sort_keys=True) + "\n")


def rule_and_end(data):
    """The owner rules today, and the listing's end is logged today (``end_after_refile``)."""
    r607.file(data)
    out = end_after_refile(data.root, SUBJECT, CW, write=True)
    assert out["outcome"] == "ended" and out["written"], out


def compiled(data, as_of):
    return _compile(collect_repo(data.root, private=True), None, None, as_of, False)


def test_a_later_ruled_fact_with_a_standing_listing_is_held_at_a_past_cutoff(data):
    list_held(data)
    rule_and_end(data)
    c = compiled(data, PAST)
    assert c.rejected[(SUBJECT, CW)] == (HELD_LISTED, ())  # its sources are never read
    assert CW not in c.facts.get(SUBJECT, {})
    assert (SUBJECT, CW) in c.held_listed()


def test_a_later_ruled_fact_with_no_listing_is_still_a_gap(data):
    r607.file(data)
    c = compiled(data, PAST)
    assert c.rejected[(SUBJECT, CW)] == ("invalid_citation", ())  # no source named
    assert CW not in c.facts.get(SUBJECT, {})
    assert c.held_listed() == set()


def test_a_listing_recorded_after_the_cutoff_holds_nothing_there(data):
    """A listing the past build could not know yet does not hide its gap."""
    list_held(data, at=(NOW - timedelta(days=1)).replace(microsecond=0).isoformat())  # PAST+1
    rule_and_end(data)
    c = compiled(data, PAST)
    assert c.rejected[(SUBJECT, CW)] == ("invalid_citation", ())
    assert CW not in c.facts.get(SUBJECT, {})


def test_a_ruling_on_or_before_the_cutoff_still_files(data):
    list_held(data)
    rule_and_end(data)
    for as_of in (TODAY, None):
        c = compiled(data, as_of)
        assert (SUBJECT, CW) not in c.rejected
        assert c.facts[SUBJECT][CW][:2] == ["known", 1000000]

