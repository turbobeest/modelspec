"""MODEL-645: the fill loop's weekly page, and its command.

The page is tested on an in-memory build made by the public ``audit_build`` and on record
lines built by hand, in the shapes the record accepts; the command on a small data tree in
``tmp_path``. Every id and host is invented, under ``.example``.
"""

from __future__ import annotations

import builtins
import copy
import dataclasses
import json
import os
import stat
from datetime import date
from pathlib import Path
from types import MappingProxyType

import pytest

from decision.model import Source
from decision.registry import default
from decision.snapshot import SnapshotInputs, audit_build
from scripts.fill_loop import __main__ as fill_main
from scripts.fill_loop import record
from scripts.fill_loop.build import Built
from scripts.fill_loop.config import Config, FactScope, Rung
from scripts.fill_loop.digest import ERROR, digest, placed_items
from scripts.fill_loop.limits import MAX_CREDITS_PER_MONTH, SEARCH_CHARGE
from scripts.fill_loop.record import STOPS
from scripts.fill_loop.states import BLOCKED, STATES
from tests.snapshot_records import fact, model
from tests.test_fill_loop_run import write_tree

ENGINE = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 9)
TOOLS = "feature.tool_calling"
STREAMING = "feature.streaming"
PAGE = Rung("model_page", "lab_documentation", '"{name}"')
BLOG = Rung("blog_post", "lab_announcement", '"{name}"')
CONFIG = Config(
    rungs={r.id: r for r in (PAGE, BLOG)}, discovery='"{name}" {lab}',
    facts={TOOLS: FactScope(TOOLS, True, False, ("model_page",)),
           STREAMING: FactScope(STREAMING, True, False, ("model_page", "blog_post"))},
    shared_hosts=MappingProxyType({"hub.example": 1}), never_paths=())

W1, W2 = "acme/widget-1b", "acme/widget-2b"
GIZMO, DOOHICKEY = "beta/gizmo-1b", "gamma/doohickey-1b"
GHOST = "acme/ghost-9b"  # in the lineup, with no card
REJECTED_REASON = "a reason the build gave"


def _source(sid, url, publisher, kind="lab_documentation"):
    return Source(id=sid, url=url, kind=kind, publisher=publisher)


SOURCES = {s.id: s for s in [
    _source("src-acme-docs", "https://docs.acme.example/models", "acme"),
    _source("src-acme-hub", "https://hub.example/acme/widget-1b", "acme"),
    _source("src-gamma-docs", "https://gamma-docs.example/models", "gamma"),
    _source("src-acme-mirror", "https://mirror.example/acme", "acme"),
    _source("src-other-mirror", "https://mirror.example/other", "other"),
    _source("src-acme-joint", "https://hub.example/joint/a", "acme"),
    _source("src-beta-joint", "https://hub.example/joint/b", "beta"),
]}
# gamma-docs.example and news.example and rumor.example have no terms class.
CLASSIFIED = frozenset({"acme.example", "hub.example", "blog.example", "gizmo.example",
                        "mirror.example"})


def card(mid, *rows):
    return model(mid, facts=[fact("model", mid, "model.class", "text-generator",
                                  source="src-acme-docs"),
                             fact("model", mid, "model.weights_openness", "open_weights",
                                  source="src-acme-docs"),
                             *rows])


def built() -> Built:
    models = [card(W1), card(W2, fact("model", W2, TOOLS, None, state="not_disclosed",
                                      source="src-acme-docs")),
              card(GIZMO), card(DOOHICKEY)]
    premier = [m["id"] for m in models] + [GHOST]
    audit = audit_build(SnapshotInputs(models=models, offerings=[],
                                       sources={s.id: str(s.url) for s in SOURCES.values()}),
                        registry=default(), premier=premier, as_of=TODAY, guard=None)
    audit = dataclasses.replace(
        audit, rejected={**audit.rejected, (DOOHICKEY, STREAMING): REJECTED_REASON})
    return Built(audit=audit, registry=default(), sources=MappingProxyType(SOURCES),
                 premier=tuple(premier), names={}, classified=CLASSIFIED)


@pytest.fixture(scope="module")
def the_build():
    return built()


# ── the record ────────────────────────────────────────────────────────────────────────

def entry(address, host, decision="skipped", reason="new_host", source_id=None, classed=False):
    return {"address": address, "host": host, "classed": classed, "decision": decision,
            "reason": reason, "source_id": source_id}


def candidate(address, host):
    return entry(address, host, "candidate", None, classed=True)


def known(address, host, sid):
    return entry(address, host, "known", None, sid, classed=True)


def line(step, run, at, **fields):
    return {"schema": 1, "step": step, "at": at, "run": run, **fields}


def started(run, n, mid, rung, at):
    return line("search_started", run, at, search=f"{run}-{n}", model=mid, rung=rung,
                query="q", charged=SEARCH_CHARGE)


def done(run, n, mid, rung, at, addrs=(), credits=SEARCH_CHARGE):
    return line("search_done", run, at, search=f"{run}-{n}", model=mid, rung=rung,
                addresses=list(addrs), dropped=0, credits=credits)


def failed(run, n, mid, rung, at, credits=None):
    return line("search_failed", run, at, search=f"{run}-{n}", model=mid, rung=rung,
                failure="timeout", credits=credits)


def run_line(run, at, *, before, after, charged, searches, stopped):
    return line("run", run, at, balance_before=before, balance_after=after, charged=charged,
                searches=searches, stopped=stopped, items={name: 0 for name in STATES})


NEWS_1 = entry("https://news.example/widget", "news.example")
BLOG_1 = entry("https://blog.example/w", "blog.example", classed=True)
RUMOR = entry("https://rumor.example/w", "rumor.example")
HIDDEN = entry("https://hidden.example/x", "")  # a host the plain-address rule refuses
ON_A_LOCATION = entry("https://docs.acme.example:8443/x", "docs.acme.example", classed=True)


def lines():
    """Four runs: one last month, three in the week to TODAY."""
    d1, d2, d3 = "2026-12-07T12:00:0", "2026-12-08T09:00:0", "2026-12-08T13:00:0"
    return [
        started("r0", 1, W2, "blog_post", "2026-11-20T12:00:00Z"),
        failed("r0", 1, W2, "blog_post", "2026-11-20T12:00:01Z"),
        run_line("r0", "2026-11-20T12:00:02Z", before=1010, after=1008, charged=2, searches=1,
                 stopped="search_failed"),
        line("registered", "r1", d1 + "0Z", model=W1,
             addresses=[known("https://docs.acme.example/models", "docs.acme.example",
                              "src-acme-docs")]),
        started("r1", 1, W1, "model_page", d1 + "1Z"),
        done("r1", 1, W1, "model_page", d1 + "2Z",
             [candidate("https://docs.acme.example/widget-1b", "docs.acme.example"),
              NEWS_1, BLOG_1, RUMOR, HIDDEN]),
        started("r1", 2, W1, "blog_post", d1 + "3Z"),
        done("r1", 2, W1, "blog_post", d1 + "4Z",
             [known("https://hub.example/acme/widget-1b", "hub.example", "src-acme-hub")],
             credits=SEARCH_CHARGE + 3),
        started("r1", 3, W1, "discovery", d1 + "5Z"),
        done("r1", 3, W1, "discovery", d1 + "6Z",
             [entry("https://news.example/other", "news.example")]),
        line("registered", "r1", d1 + "7Z", model=W2, addresses=[]),
        started("r1", 4, W2, "model_page", d1 + "8Z"),
        done("r1", 4, W2, "model_page", d1 + "9Z",
             [entry("https://news.example/2b", "news.example"),
              entry("https://blog.example/2b", "blog.example", classed=True), ON_A_LOCATION]),
        started("r1", 5, GIZMO, "discovery", "2026-12-07T12:00:10Z"),
        done("r1", 5, GIZMO, "discovery", "2026-12-07T12:00:11Z",
             [entry("https://gizmo.example/g", "gizmo.example", classed=True)]),
        run_line("r1", "2026-12-07T12:00:12Z", before=1000, after=990, charged=13, searches=5,
                 stopped=None),
        started("r2", 1, W2, "blog_post", d2 + "0Z"),
        failed("r2", 1, W2, "blog_post", d2 + "1Z"),
        run_line("r2", d2 + "2Z", before=990, after=988, charged=2, searches=1,
                 stopped="search_failed"),
        started("r3", 1, DOOHICKEY, "discovery", d3 + "0Z"),
        run_line("r3", d3 + "5Z", before=988, after=None, charged=2, searches=1,
                 stopped="error"),
    ]


def page(the_build, record_lines=None, today=TODAY):
    return digest(the_build, CONFIG, lines() if record_lines is None else record_lines,
                  today=today)


def section(text, heading):
    """The lines of the section whose heading starts with ``heading``, heading included."""
    out, inside = [], False
    for row in text.splitlines():
        if row.startswith("## "):
            inside = row.startswith(f"## {heading}")
        if inside:
            out.append(row)
    assert out, f"no section {heading!r}"
    return out


def test_the_fixture_lines_are_ones_the_record_accepts(tmp_path):
    for row in lines():
        record.append(tmp_path, row)
    assert list(record.read(tmp_path)) == lines()


# ── the sections ──────────────────────────────────────────────────────────────────────

def test_the_sections_come_in_their_order(the_build):
    headings = [row for row in page(the_build).splitlines() if row.startswith("## ")]
    starts = ["Items by state", "Blocked items by reason", "Lineup ids with no card",
              "Labs with no first-party page registered",
              "Hosts found for a lab and not registered for it", "Where each lab publishes",
              "Candidates by fact",
              "The first pass", "Credits charged in", "Runs in the 8 days to"]
    assert len(headings) == len(starts)
    for heading, start in zip(headings, starts, strict=True):
        assert heading.startswith(f"## {start}")


def test_items_by_state_counts_every_state_and_lists_resting_and_blocked(the_build):
    rows = section(page(the_build), "Items by state")
    assert rows[0] == "## Items by state: 8"
    counts = {"to_search": 1, "to_read": 2, "resting": 1, "blocked": 4}
    for name in STATES:
        assert f"- {name}: {counts.get(name, 0)}" in rows
    assert "### resting: 1" in rows and "### blocked: 4" in rows
    assert f"- {W2} {TOOLS}: row not_disclosed" in rows
    assert f"- {GIZMO} {TOOLS}: row none; no_first_party_host" in rows
    assert f"- {DOOHICKEY} {STREAMING}: row rejected ({REJECTED_REASON}); host_unclassed" in rows
    resting = rows.index("### resting: 1")
    blocked = rows.index("### blocked: 4")
    assert resting < rows.index(f"- {W2} {TOOLS}: row not_disclosed") < blocked


def test_blocked_items_are_counted_by_every_reason(the_build):
    rows = section(page(the_build), "Blocked items by reason")
    assert rows[0] == "## Blocked items by reason: 4"
    counts = {"no_first_party_host": 2, "host_unclassed": 2}
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {reason}: {counts.get(reason, 0)}" for reason in BLOCKED]


def test_a_lineup_id_with_no_card_is_counted_and_named(the_build):
    rows = section(page(the_build), "Lineup ids with no card")
    assert rows[0] == "## Lineup ids with no card: 1"
    assert f"- {GHOST}" in rows


def test_labs_with_no_first_party_page_carry_their_item_counts(the_build):
    rows = section(page(the_build), "Labs with no first-party page registered")
    assert rows[0] == "## Labs with no first-party page registered: 1"
    assert [r for r in rows if r.startswith("- ")] == ["- beta: 2 items"]


def test_each_labs_locations_then_the_hosts_and_prefixes_that_need_a_rule(the_build):
    rows = section(page(the_build), "Where each lab publishes")
    assert rows[0] == "## Where each lab publishes: 3 labs"
    assert "- acme: docs.acme.example/ (classed); hub.example/acme/ (classed)" in rows
    assert "- beta: no location" in rows
    assert "- gamma: gamma-docs.example/ (no terms class)" in rows
    hosts = rows.index("Shared hosts that need a rule: 1")
    prefixes = rows.index("Shared-host prefixes more than one lab gives: 1")
    assert rows[hosts + 2] == "- mirror.example"
    assert rows[prefixes + 2] == "- hub.example/joint/"


def test_new_hosts_put_the_unclassed_first_then_the_most_models(the_build):
    rows = section(page(the_build), "Hosts found for a lab and not registered for it")
    assert rows[0] == "## Hosts found for a lab and not registered for it: 4"
    assert [r for r in rows if r.startswith("- ")] == [
        "- news.example for acme: no terms class, 2 models",
        "- rumor.example for acme: no terms class, 1 model",
        "- blog.example for acme: classed, 2 models",
        "- gizmo.example for beta: classed, 1 model",
    ]
    assert "Addresses whose host is not shown (not a plain address): 1" in rows


def test_a_host_that_is_not_plain_is_only_counted(the_build):
    text = page(the_build)
    assert "hidden.example" not in text
    weird = [*lines(), done("r9", 1, W1, "discovery", "2026-12-08T14:00:00Z",
                            [entry("https://odd.example/x", "nodot")])]
    text = page(the_build, weird)
    assert "nodot" not in text
    assert "Addresses whose host is not shown (not a plain address): 2" in text


def test_candidates_are_counted_by_fact(the_build):
    rows = section(page(the_build), "Candidates by fact")
    assert rows[0] == "## Candidates by fact: 2 facts"
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {TOOLS}: 1 item with a new candidate, 1 new address, 1 known address",
        f"- {STREAMING}: 1 item with a new candidate, 1 new address, 2 known addresses",
    ]


def test_candidates_count_each_address_once(the_build):
    again = done("r6", 1, W2, "model_page", "2026-12-09T08:00:00Z",
                 [candidate("https://docs.acme.example/widget-1b", "docs.acme.example"),
                  known("https://docs.acme.example/models", "docs.acme.example",
                        "src-acme-docs")])
    rows = section(page(the_build, [*lines(), again]), "Candidates by fact")
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {TOOLS}: 2 items with a new candidate, 1 new address, 1 known address",
        f"- {STREAMING}: 2 items with a new candidate, 1 new address, 2 known addresses",
    ]


def test_a_known_address_on_an_unclassed_host_is_not_counted(the_build):
    unclassed = line("registered", "r6", "2026-12-09T08:00:00Z", model=W2,
                     addresses=[entry("https://gamma-docs.example/w2", "gamma-docs.example",
                                      "known", None, "src-gamma-docs")])
    rows = section(page(the_build, [*lines(), unclassed]), "Candidates by fact")
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {TOOLS}: 1 item with a new candidate, 1 new address, 1 known address",
        f"- {STREAMING}: 1 item with a new candidate, 1 new address, 2 known addresses",
    ]


def test_the_known_count_judges_a_host_by_todays_classes_not_the_written_flag(the_build):
    """A line written ``classed`` false on a host classed today counts; one written
    ``classed`` true on a host with no class today does not."""
    unflagged = line("registered", "r6", "2026-12-09T08:00:00Z", model=W2,
                     addresses=[entry("https://docs.acme.example/w2-extra", "docs.acme.example",
                                      "known", None, "src-acme-docs", classed=False)])
    rows = section(page(the_build, [*lines(), unflagged]), "Candidates by fact")
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {TOOLS}: 1 item with a new candidate, 1 new address, 2 known addresses",
        f"- {STREAMING}: 1 item with a new candidate, 1 new address, 3 known addresses",
    ]
    stale = line("registered", "r6", "2026-12-09T08:00:00Z", model=W2,
                 addresses=[entry("https://gamma-docs.example/w2", "gamma-docs.example",
                                  "known", None, "src-gamma-docs", classed=True)])
    rows = section(page(the_build, [*lines(), stale]), "Candidates by fact")
    assert [r for r in rows if r.startswith("- ")] == [
        f"- {TOOLS}: 1 item with a new candidate, 1 new address, 1 known address",
        f"- {STREAMING}: 1 item with a new candidate, 1 new address, 2 known addresses",
    ]


def test_the_page_reads_a_searchs_credits_by_the_records_rule(the_build, monkeypatch):
    from scripts.fill_loop import digest as digest_module

    calls = []
    real = record.reported

    def spy(record_lines):
        calls.append(1)
        return real(record_lines)

    monkeypatch.setattr(record, "reported", spy)
    digest_module._credits(lines(), TODAY)
    assert calls


def test_the_first_pass_counts_search_steps_done_of_the_total(the_build):
    rows = section(page(the_build), "The first pass")
    assert rows[0] == "## The first pass: 5 of 8 search steps done"
    assert [r for r in rows if r.startswith("- ")] == [
        "- acme: 4 of 6", "- beta: 1 of 1", "- gamma: 0 of 1"]


def test_the_months_credits_the_last_balance_differences_and_cut_off_searches(the_build):
    rows = section(page(the_build), "Credits charged in")
    assert rows[0] == f"## Credits charged in 2026-12: 17 of {MAX_CREDITS_PER_MONTH}"
    assert record.charged_in_month(lines(), "2026-12") == 17
    assert "- last balance: 988 (read before the run)" in rows
    assert "- searches whose reported credits differ from their charge: 1, difference +3" in rows
    assert f"- searches cut off before their end: 1, counted at {SEARCH_CHARGE} credits" in rows


def test_runs_are_counted_by_what_stopped_them_and_errors_are_named(the_build):
    rows = section(page(the_build), "Runs in the 8 days to")
    assert rows[0] == "## Runs in the 8 days to 2026-12-09: 3"
    assert "- finished with nothing left to do: 1" in rows
    assert ERROR in STOPS
    counts = {"search_failed": 1, ERROR: 1}
    for stop in STOPS:
        assert f"- stopped by {stop}: {counts.get(stop, 0)}" in rows
    assert "Runs that ended on an error: r3 (2026-12-08T13:00:00Z)" in rows
    assert "- ended without a run line: 0" in rows
    assert "Runs that ended without a run line: none" in rows
    assert "The last run: r3, started 2026-12-08T13:00:00Z, 1 search, stopped by error" in rows


def test_a_run_is_dated_by_its_first_line_in_the_record_not_its_earliest_at(the_build):
    shuffled = [*lines(),
                started("r4", 1, W2, "blog_post", "2026-12-09T08:00:09Z"),
                failed("r4", 1, W2, "blog_post", "2026-12-09T08:00:01Z", credits=SEARCH_CHARGE),
                run_line("r4", "2026-12-09T08:00:10Z", before=980, after=978, charged=2,
                         searches=1, stopped="search_failed")]
    text = page(the_build, shuffled)
    assert ("The last run: r4, started 2026-12-09T08:00:09Z, 1 search, stopped by "
            "search_failed") in text
    assert "- last balance: 978" in text


def test_a_run_with_nothing_left_to_do_reads_as_finished(the_build):
    finished = [*lines(), run_line("r5", "2026-12-09T08:00:00Z", before=980, after=980,
                                   charged=0, searches=0, stopped=None)]
    text = page(the_build, finished)
    assert "The last run: r5, started 2026-12-09T08:00:00Z, 0 searches, finished" in text
    assert "- finished with nothing left to do: 2" in text


def test_an_empty_record_gives_a_page_that_says_nothing_has_run(the_build):
    text = page(the_build, [])
    assert "Nothing has run yet." in text
    assert "## Runs in the 8 days to 2026-12-09: 0" in text
    assert "## Items by state: 8" in text
    assert "- to_search: 4" in text and "- blocked: 4" in text
    assert "## The first pass: 0 of 8 search steps done" in text
    assert f"## Credits charged in 2026-12: 0 of {MAX_CREDITS_PER_MONTH}" in text
    assert "- last balance: none read yet" in text
    assert "## Hosts found for a lab and not registered for it: 0" in text
    assert "- runs that ended on an error: none" not in text  # the line is not a list item
    assert "Runs that ended on an error: none" in text


NO_RUN_LINE = "no run line (the run was killed, or was still going when this page was written)"


def test_a_record_with_no_run_line_names_its_one_run_as_the_last(the_build):
    killed = [started("r6", 1, W1, "model_page", "2026-12-09T08:00:00Z")]
    text = page(the_build, killed)
    assert "Nothing has run yet." not in text
    assert f"The last run: r6, started 2026-12-09T08:00:00Z, 1 search, {NO_RUN_LINE}" in text
    assert f"- searches cut off before their end: 1, counted at {SEARCH_CHARGE} credits" in text


def test_a_run_killed_between_searches_is_the_last_run_and_is_counted(the_build):
    killed = [*lines(), started("r7", 1, W1, "model_page", "2026-12-09T08:00:00Z"),
              done("r7", 1, W1, "model_page", "2026-12-09T08:00:01Z")]
    text = page(the_build, killed)
    assert f"## Credits charged in 2026-12: 19 of {MAX_CREDITS_PER_MONTH}" in text
    rows = section(text, "Runs in the 8 days to")
    assert rows[0] == "## Runs in the 8 days to 2026-12-09: 4"
    assert "- ended without a run line: 1" in rows
    assert "- finished with nothing left to do: 1" in rows
    assert "Runs that ended without a run line: r7 (2026-12-09T08:00:00Z)" in rows
    assert "Runs that ended on an error: r3 (2026-12-08T13:00:00Z)" in rows
    assert f"The last run: r7, started 2026-12-09T08:00:00Z, 1 search, {NO_RUN_LINE}" in rows


def test_a_killed_run_with_a_search_cut_off_is_counted_as_both(the_build):
    killed = [*lines(), started("r8", 1, W1, "model_page", "2026-12-09T08:00:00Z"),
              done("r8", 1, W1, "model_page", "2026-12-09T08:00:01Z"),
              started("r8", 2, W1, "blog_post", "2026-12-09T08:00:02Z")]
    text = page(the_build, killed)
    assert ("- searches cut off before their end: 2, counted at "
            f"{2 * SEARCH_CHARGE} credits") in text
    assert f"The last run: r8, started 2026-12-09T08:00:00Z, 2 searches, {NO_RUN_LINE}" in text
    assert "Runs that ended without a run line: r8 (2026-12-09T08:00:00Z)" in text


def test_a_killed_run_before_the_week_is_not_counted_but_is_still_the_last_run(the_build):
    late = [*lines(), started("r9", 1, W1, "model_page", "2026-11-25T08:00:00Z"),
            done("r9", 1, W1, "model_page", "2026-11-25T08:00:01Z")]
    rows = section(page(the_build, late), "Runs in the 8 days to")
    assert rows[0] == "## Runs in the 8 days to 2026-12-09: 3"
    assert "- ended without a run line: 0" in rows
    assert "Runs that ended without a run line: none" in rows
    assert f"The last run: r9, started 2026-11-25T08:00:00Z, 1 search, {NO_RUN_LINE}" in rows


def test_the_months_runs_are_checked_against_the_balance_they_moved(the_build):
    line_ = "- runs whose balance moved by other than their charge: "
    credits = section(page(the_build), "Credits charged in")
    assert line_ + "1 of 2 compared, difference -3" in credits
    assert line_ + "0 of 0 compared, difference 0" in page(the_build, [])
    r5 = run_line("r5", "2026-12-09T08:00:00Z", before=988, after=978, charged=2, searches=1,
                  stopped=None)
    assert line_ + "2 of 3 compared, difference +5" in page(the_build, [*lines(), r5])
    doubled = run_line("r1", "2026-12-07T12:00:12Z", before=1000, after=990, charged=13,
                       searches=5, stopped=None)
    assert line_ + "1 of 2 compared, difference -3" in page(the_build, [*lines(), doubled])


def test_days_with_no_line_in_the_record_are_named(the_build):
    rows = section(page(the_build), "Runs in the 8 days to")
    assert "- days with no run in the record: 5" in rows
    assert ("Days with no run in the record: 2026-12-02, 2026-12-03, 2026-12-04, 2026-12-05, "
            "2026-12-06") in rows


def test_the_pages_own_day_and_the_days_before_the_record_began_are_not_missing(the_build):
    young = [started("r6", 1, W1, "model_page", "2026-12-07T08:00:00Z")]
    rows = section(page(the_build, young), "Runs in the 8 days to")
    assert "- days with no run in the record: 1" in rows
    assert "Days with no run in the record: 2026-12-08" in rows
    empty = section(page(the_build, []), "Runs in the 8 days to")
    assert "- days with no run in the record: 0" in empty
    assert "Days with no run in the record: none" in empty and empty[-1] == "Nothing has run yet."


def test_a_run_on_the_day_of_last_weeks_page_is_on_this_weeks(the_build):
    def with_run_on(day):
        return [*lines(), run_line("r5", f"{day}T23:00:00Z", before=988, after=988, charged=0,
                                   searches=0, stopped=None)]
    assert "## Runs in the 8 days to 2026-12-09: 4" in page(the_build, with_run_on("2026-12-02"))
    assert "## Runs in the 8 days to 2026-12-09: 3" in page(the_build, with_run_on("2026-12-01"))


def test_the_last_balance_follows_the_records_order_as_the_last_run_does(the_build):
    merged = [run_line("rb", "2026-12-09T09:00:00Z", before=700, after=690, charged=10,
                       searches=5, stopped=None),
              run_line("ra", "2026-12-08T09:00:00Z", before=800, after=790, charged=10,
                       searches=5, stopped=None)]
    text = page(the_build, merged)
    assert "- last balance: 790" in text
    assert "The last run: ra, started 2026-12-08T09:00:00Z, 5 searches, finished" in text


def test_a_started_line_the_merge_doubled_is_one_search_of_a_killed_run(the_build):
    row = started("r6", 1, W1, "model_page", "2026-12-09T08:00:00Z")
    assert (f"The last run: r6, started 2026-12-09T08:00:00Z, 1 search, {NO_RUN_LINE}"
            in page(the_build, [row, row]))


def test_the_page_never_holds_a_query_or_a_record_field_it_does_not_report(the_build):
    secret = [dict(row, query="SECRET QUERY WORDS") if row["step"] == "search_started" else row
              for row in lines()]
    assert "SECRET" not in page(the_build, secret)


# ── purity ────────────────────────────────────────────────────────────────────────────

def test_the_function_writes_no_file_and_reads_none(the_build, tmp_path, monkeypatch):
    the_lines = lines()
    kept = copy.deepcopy(the_lines)
    monkeypatch.chdir(tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError("the page opened a file")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(os, "open", refuse)
    first = digest(the_build, CONFIG, the_lines, today=TODAY)
    second = digest(the_build, CONFIG, the_lines, today=TODAY)
    monkeypatch.undo()
    assert first == second
    assert the_lines == kept
    assert list(tmp_path.iterdir()) == []


def test_the_day_comes_in_as_today(the_build):
    later = page(the_build, today=date(2027, 1, 20))
    assert "## Credits charged in 2027-01: 0 of" in later
    assert "## Runs in the 8 days to 2027-01-20: 0" in later
    assert "The last run: r3" in later  # the newest run, whenever it was


def test_placed_items_are_the_states_the_page_counts(the_build):
    placed = placed_items(the_build, CONFIG, lines(), today=TODAY)
    assert len(placed) == 8
    assert sum(p.state == "blocked" for p in placed) == 4


# ── the command ───────────────────────────────────────────────────────────────────────

def _never(*args, **kwargs):
    raise AssertionError("the search tool was called")


@pytest.fixture(autouse=True)
def no_search_tool(monkeypatch):
    monkeypatch.setattr(fill_main, "cli_runner", _never)


@pytest.fixture
def data(tmp_path):
    return write_tree(tmp_path / "data", [("acme/widget-7b", "Widget 7B", "src-acme-docs")])


def test_the_command_writes_the_page_0600_and_prints_the_counts(data, tmp_path, capfd):
    out = tmp_path / "pages" / "week.md"
    out.parent.mkdir()
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out),
                           "--date", "2026-12-09"]) == 0
    printed, err = capfd.readouterr()
    assert printed.count("\n") == 1
    counts = json.loads(printed)
    assert set(counts) == {"items"} and set(counts["items"]) == set(STATES)
    assert sum(counts["items"].values()) > 0
    assert "acme" not in printed and "acme" not in err
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    text = out.read_text(encoding="utf-8")
    assert "- acme: blog.acme.example/ (no terms class); docs.acme.example/ (classed)" in text
    assert "Nothing has run yet." in text
    assert sorted(p.name for p in out.parent.iterdir()) == ["week.md"]
    assert not (data / record.FILE).exists()


def test_the_page_is_0600_from_its_first_byte_and_replaces_the_old_one(data, tmp_path,
                                                                       monkeypatch):
    out = tmp_path / "week.md"
    out.write_text("an older page\n")
    out.chmod(0o644)
    modes = []
    real = os.replace

    def watch(src, dst):
        modes.append((stat.S_IMODE(os.stat(src).st_mode), Path(src).read_text()[:2]))
        real(src, dst)

    monkeypatch.setattr(os, "replace", watch)
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 0
    assert modes == [(0o600, "# ")]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "an older page" not in out.read_text()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data", "week.md"]


def test_an_out_path_in_the_engine_or_the_data_is_refused(data, tmp_path, capfd):
    link = tmp_path / "link"
    link.symlink_to(data)
    for out in (ENGINE / "fill-loop-digest-refused.md", data / "week.md",
                link / "week.md", ENGINE):
        try:
            assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 2
            if out != ENGINE:
                assert not out.exists()
        finally:
            if out != ENGINE and out.is_file():
                out.unlink()
        printed, err = capfd.readouterr()
        assert printed == "" and "--out" in err


def test_a_record_that_cannot_be_read_writes_nothing(data, tmp_path, capfd):
    (data / record.FILE).write_text('{"torn": ')
    out = tmp_path / "week.md"
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 2
    printed, err = capfd.readouterr()
    assert printed == "" and "line 1" in err
    assert not out.exists()


def test_data_that_does_not_build_writes_nothing(data, tmp_path, capfd):
    (data / "registry" / "sources.yaml").write_text(": not yaml [")
    out = tmp_path / "week.md"
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 2
    printed, err = capfd.readouterr()
    assert printed == "" and "does not build" in err and "acme" not in err
    assert not out.exists()


def test_the_command_needs_out(data, capfd):
    with pytest.raises(SystemExit) as exc:
        fill_main.main(["digest", "--data-dir", str(data)])
    assert exc.value.code == 2


def test_a_page_that_cannot_be_written_exits_2(data, tmp_path, capfd):
    out = tmp_path / "missing-dir" / "week.md"
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 2
    printed, err = capfd.readouterr()
    assert printed == "" and "could not be written" in err
    assert not out.parent.exists()


def test_an_error_while_the_page_is_made_is_not_called_a_build_failure(data, tmp_path, capfd,
                                                                       monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("SECRET")

    monkeypatch.setattr(fill_main, "digest", broken)
    out = tmp_path / "week.md"
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", str(out)]) == 2
    printed, err = capfd.readouterr()
    assert printed == "" and not out.exists()
    assert "needs a person: the page could not be made (RuntimeError)" in err
    assert "does not build" not in err and "SECRET" not in err


def test_a_relative_out_is_written_under_the_working_directory(data, tmp_path, monkeypatch):
    pages = tmp_path / "pages"
    pages.mkdir()
    monkeypatch.chdir(pages)
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", "week.md",
                           "--date", "2026-12-09"]) == 0
    assert stat.S_IMODE((pages / "week.md").stat().st_mode) == 0o600
    assert sorted(p.name for p in pages.iterdir()) == ["week.md"]


def test_a_relative_out_that_lands_in_the_data_is_refused(data, monkeypatch, capfd):
    monkeypatch.chdir(data)
    assert fill_main.main(["digest", "--data-dir", str(data), "--out", "week.md"]) == 2
    assert not (data / "week.md").exists() and "--out" in capfd.readouterr().err
