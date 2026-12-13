"""MODEL-645: one bounded run of the fill loop, and its command.

Every run here builds a small invented data tree in ``tmp_path`` with the engine's own private
build, and searches through a fake runner: no test reaches the search tool or the network, and
an autouse fixture makes the real default runner fail the test if it is ever called. Every id
and host is invented, under ``.example``.
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import os
import shutil
import signal
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from decision import retention
from decision.model import value_hash
from scripts.fill_loop import __main__ as fill_main
from scripts.fill_loop import record
from scripts.fill_loop import run as run_module
from scripts.fill_loop.config import Config, FactScope, Rung
from scripts.fill_loop.limits import (
    MAX_CREDITS_PER_MONTH,
    MAX_CREDITS_PER_RUN,
    MAX_RUN_SECONDS,
    MIN_BALANCE,
    SEARCH_CHARGE,
    SEARCH_MAX_AGE_DAYS,
)
from scripts.fill_loop.record import STOPS
from scripts.fill_loop.run import Busy, NeedsPerson, allowance, order, run_once
from scripts.fill_loop.states import DISCOVERY, STATES, Placed
from scripts.fill_loop.worklist import ROWS, Item

ENGINE = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
TITLE = "Invented Result Title 4417"
EXCERPT = "invented result excerpt words 9083"
ACME = "acme/widget-7b"
ACME_DOCS = "https://docs.acme.example/models"
PAGE = "https://docs.acme.example/widget-7b"
OUTSIDE = "https://elsewhere.example/widget-7b"
MONTH_LINE_DAY = "2026-12-01"


def _fill_loop_yaml() -> dict:
    return yaml.safe_load((ENGINE / "registry" / "fill-loop.yaml").read_text(encoding="utf-8"))


def _rungs_per_classed_model() -> int:
    """The searches one lineup model with no fact and a classed location asks for: the union of
    the searched facts' ladders, and the discovery search."""
    raw = _fill_loop_yaml()
    return len({rung for fact in raw["facts"] if fact["searched"] for rung in fact["ladder"]}) + 1


PER_MODEL = _rungs_per_classed_model()


# ── the data tree ─────────────────────────────────────────────────────────────────────

def _source(sid, url, publisher, kind="lab_documentation"):
    return dict(id=sid, url=url, kind=kind, publisher=publisher, fetch="http",
                normaliser="text-default",
                cited_regions=[dict(id="model-spec", locator=dict(kind="page", value=""))])


SOURCES = [
    _source("src-acme-docs", ACME_DOCS, "acme"),
    _source("src-acme-blog", "https://blog.acme.example/news", "acme", kind="lab_announcement"),
    _source("src-other-docs", "https://docs.other.example/models", "other"),
]
TERMS = {"docs.acme.example": "restricts"}


def write_tree(data: Path, lineup, *, sources=SOURCES, terms=TERMS) -> Path:
    """A private data tree the engine builds: each lineup model is a card whose one fact, its
    class, is verified and cites ``source``."""
    for sub in ("models", "benchmarks", "premier", "registry", "verification"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    for name in ("providers.yaml", "harnesses.yaml"):
        shutil.copy(ENGINE / "registry" / name, data / "registry" / name)
    log = []
    for mid, display, source in lineup:
        cited = dict(source_id=source, snapshot_ref="sha256:" + "0" * 64,
                     cited_regions=["model-spec"])
        fact = dict(id=f"{mid}#model.class", facet="model.class", value="text-generator",
                    state="known", sources=[cited])
        card = yaml.safe_dump({"display_name": display, "model_id": mid, "facts": [fact]},
                              sort_keys=False)
        path = data / "models" / f"{mid}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{card}---\nbody\n")
        log.append({"target": {"kind": "fact", "id": fact["id"],
                               "value_hash": value_hash("text-generator")},
                    "collector": {"agent": "c", "model_family": "gpt-5", "method": "m"},
                    "verifier": {"agent": "v", "model_family": "claude-sonnet-5", "method": "m2"},
                    "method": "m2", "outcome": "verified", "date": "2026-11-01", "diff": None})
    (data / "verification" / "log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))
    (data / "registry" / "sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": list(sources)}))
    (data / "registry" / "source-terms.json").write_text(json.dumps(terms))
    (data / "premier" / "slice-1.yaml").write_text(yaml.safe_dump(
        {"schema_version": 1,
         "models": [{"model_id": mid, "display_name": display} for mid, display, _ in lineup]}))
    return data


def acme(n):
    return [(f"acme/widget-{i}b", f"Widget {i}B", "src-acme-docs") for i in range(1, n + 1)]


@pytest.fixture
def tree(tmp_path):
    def make(lineup=None, **kw):
        return write_tree(tmp_path / "data", lineup or [(ACME, "Widget 7B", "src-acme-docs")], **kw)
    return make


@pytest.fixture
def state(tmp_path):
    return tmp_path / "state"


# ── the fake runner and the clocks ────────────────────────────────────────────────────

class Fake:
    """Stands in for the search tool: the balance, then the results each search returns."""

    def __init__(self, balance=100_000, addresses=(PAGE, OUTSIDE), credits=SEARCH_CHARGE,
                 fail_at=None, balances=None, check=None, clock=None, bad_body=False):
        self.balances = list(balances) if balances is not None else None
        self.balance, self.addresses, self.credits = balance, addresses, credits
        self.fail_at, self.check, self.clock, self.bad_body = fail_at, check, clock, bad_body
        self.calls: list[list[str]] = []

    @property
    def searches(self) -> list[str]:
        return [argv[2] for argv in self.calls if argv[1] == "search"]

    def __call__(self, argv, env, timeout):
        self.calls.append(list(argv))
        if self.check:
            self.check()
        if argv[1] == "credit-usage":
            value = self.balances.pop(0) if self.balances is not None else self.balance
            if value is None:
                return 1, b""
            return 0, json.dumps({"success": True, "data": {"remainingCredits": value}}).encode()
        if self.clock is not None:
            self.clock.t += self.clock.per_search
        if self.fail_at is not None and len(self.searches) - 1 == self.fail_at:  # 0-based
            return 1, b""
        if self.bad_body:  # a parsed body with a count and no list of results
            return 0, json.dumps({"success": True, "data": [],
                                  "creditsUsed": self.credits}).encode()
        web = [{"url": a, "title": TITLE, "description": EXCERPT, "position": n}
               for n, a in enumerate(self.addresses, 1)]
        return 0, json.dumps({"success": True, "data": {"web": web},
                              "creditsUsed": self.credits}).encode()


class Clock:
    """The run's monotonic clock: time passes only while a search runs (the fake ticks it)."""

    def __init__(self, per_search=0.0):
        self.t, self.per_search = 0.0, per_search

    def __call__(self):
        return self.t


def fixed_now(moment=NOW):
    return lambda: moment


def _never(*args, **kwargs):
    raise AssertionError("the real search tool was called")


@pytest.fixture(autouse=True)
def no_real_runner(monkeypatch):
    """The real default runner raises if called, in ``run_once`` and in the command."""
    monkeypatch.setitem(run_once.__kwdefaults__, "runner", _never)
    monkeypatch.setattr(fill_main, "cli_runner", _never)


def go(data, state_dir, fake, **kw):
    kw.setdefault("clock", Clock())
    kw.setdefault("now", fixed_now())
    return run_once(ENGINE, data, state_dir, runner=fake, **kw)


def lines(data):
    return list(record.read(data))


def steps(data):
    return [line["step"] for line in lines(data)]


def line(step, at=f"{MONTH_LINE_DAY}T08:00:00Z", run="prior", **fields):
    return {"schema": 1, "step": step, "at": at, "run": run, **fields}


def started(model=ACME, rung="model_page", at=f"{MONTH_LINE_DAY}T08:00:00Z", charged=SEARCH_CHARGE,
            search="prior-1", run="prior"):
    return line("search_started", at=at, run=run, search=search, model=model, rung=rung,
                query='"q"', charged=charged)


def seed(data, *rows):
    for row in rows:
        record.append(data, row)


# ── a run, in order ───────────────────────────────────────────────────────────────────

def test_a_run_searches_registers_and_records(tree, state):
    data = tree()
    fake = Fake()
    summary = go(data, state, fake)
    got = lines(data)
    assert [x["step"] for x in got] == (
        ["registered"] + ["search_started", "search_done"] * PER_MODEL + ["run"])
    reg = got[0]
    assert reg["model"] == ACME
    assert reg["addresses"] == [{"address": ACME_DOCS, "host": "docs.acme.example", "classed": True,
                                 "decision": "known", "reason": None, "source_id": "src-acme-docs"}]
    rungs = [x["rung"] for x in got if x["step"] == "search_started"]
    assert rungs[-1] == DISCOVERY and len(set(rungs)) == len(rungs) == PER_MODEL
    done = got[2]
    assert [e["decision"] for e in done["addresses"]] == ["candidate", "skipped"]
    assert done["addresses"][1]["reason"] == "new_host"
    run_line = got[-1]
    assert run_line["searches"] == PER_MODEL == summary.searches
    assert run_line["charged"] == PER_MODEL * SEARCH_CHARGE == summary.charged
    assert run_line["stopped"] is None and summary.stopped is None
    assert run_line["balance_before"] == run_line["balance_after"] == fake.balance
    assert summary.run == run_line["run"] and int(summary.run, 16) >= 0
    assert all(x["run"] == summary.run for x in got)
    assert fake.calls[0][1] == "credit-usage" and fake.calls[-1][1] == "credit-usage"


def test_each_search_id_is_the_run_and_a_counter(tree, state):
    data = tree()
    summary = go(data, state, Fake())
    ids = [x["search"] for x in lines(data) if x["step"] == "search_started"]
    assert ids == [f"{summary.run}-{n}" for n in range(1, PER_MODEL + 1)]
    done = [(x["run"], x["search"]) for x in lines(data) if x["step"] == "search_done"]
    assert done == [(summary.run, i) for i in ids]


def test_a_search_is_started_in_the_record_before_the_tool_runs(tree, state):
    data = tree()
    seen = []

    def check():
        seen.append(steps(data))

    fake = Fake(check=check)
    go(data, state, fake)
    assert len(fake.searches) == PER_MODEL
    assert len(seen) == PER_MODEL + 2  # each search, and a balance read before and after
    for before in seen[1:-1]:
        assert before[-1] == "search_started"


# ── the stops ─────────────────────────────────────────────────────────────────────────

def _stop_case(stop, data):
    """The fake, the clock and the searches expected before ``stop`` holds."""
    if stop == "credits_run":
        return Fake(), Clock(), MAX_CREDITS_PER_RUN // SEARCH_CHARGE
    if stop == "credits_month":
        seed(data, started(charged=MAX_CREDITS_PER_MONTH - 2 * SEARCH_CHARGE))
        return Fake(), Clock(), 2
    if stop == "balance_floor":
        return Fake(balance=MIN_BALANCE + 2 * SEARCH_CHARGE), Clock(), 2
    if stop == "time":
        clock = Clock(per_search=MAX_RUN_SECONDS / 1.9)
        return Fake(clock=clock), clock, 2
    assert stop == "search_failed"
    return Fake(fail_at=2), Clock(), 3


@pytest.mark.parametrize("stop", [s for s in STOPS if s != "error"])
def test_each_limit_stops_the_run(stop, tree, state):
    """Every stop but ``error``, which the error tests below cover."""
    data = tree(acme(MAX_CREDITS_PER_RUN // SEARCH_CHARGE // PER_MODEL + 2))
    fake, clock, expected = _stop_case(stop, data)
    before = len(lines(data))
    summary = go(data, state, fake, clock=clock)
    got = lines(data)[before:]
    assert len(fake.searches) == expected == summary.searches
    assert sum(x["step"] == "search_started" for x in got) == expected
    assert got[-1]["step"] == "run" and got[-1]["stopped"] == stop == summary.stopped
    last_search = max(i for i, x in enumerate(got) if x["step"].startswith("search_"))
    ending = "search_failed" if stop == "search_failed" else "search_done"
    assert got[last_search]["step"] == ending
    assert not any(x["step"].startswith("search_") for x in got[last_search + 1:])


def test_the_time_stop_holds_at_the_limit_itself(tree, state):
    data = tree()
    fake = Fake()
    readings = iter([0.0] + [float(MAX_RUN_SECONDS)] * 100)
    summary = go(data, state, fake, clock=lambda: next(readings))
    assert fake.searches == [] and summary.stopped == "time"


def test_the_run_never_charges_more_than_40(tree, state):
    data = tree(acme(MAX_CREDITS_PER_RUN // SEARCH_CHARGE // PER_MODEL + 3))
    fake = Fake()
    summary = go(data, state, fake)
    assert summary.charged <= MAX_CREDITS_PER_RUN
    assert record.charged_in_month(lines(data), NOW.strftime("%Y-%m")) <= MAX_CREDITS_PER_RUN
    assert summary.stopped == "credits_run"


def test_when_the_run_and_the_month_limits_both_bind_the_run_limit_names_the_stop(tree, state):
    data = tree(acme(MAX_CREDITS_PER_RUN // SEARCH_CHARGE // PER_MODEL + 2))
    seed(data, started(charged=MAX_CREDITS_PER_MONTH - MAX_CREDITS_PER_RUN))
    fake = Fake()
    summary = go(data, state, fake)
    assert len(fake.searches) == MAX_CREDITS_PER_RUN // SEARCH_CHARGE
    assert summary.stopped == "credits_run" == lines(data)[-1]["stopped"]
    assert record.charged_in_month(lines(data), NOW.strftime("%Y-%m")) == MAX_CREDITS_PER_MONTH


def test_at_400_in_the_month_nothing_is_searched(tree, state):
    data = tree()
    seed(data, started(charged=MAX_CREDITS_PER_MONTH),
         started(at="2026-11-30T23:00:00Z", charged=MAX_CREDITS_PER_MONTH, search="prior-2"))
    fake = Fake()
    summary = go(data, state, fake)
    assert fake.searches == [] and summary.searches == 0
    assert summary.stopped == "credits_month"


def test_another_months_charges_do_not_count(tree, state):
    data = tree()
    seed(data, started(at="2026-11-30T23:00:00Z", charged=MAX_CREDITS_PER_MONTH))
    fake = Fake()
    assert go(data, state, fake).searches == PER_MODEL


def test_a_balance_of_501_searches_nothing(tree, state):
    data = tree()
    fake = Fake(balance=MIN_BALANCE + SEARCH_CHARGE - 1)
    summary = go(data, state, fake)
    assert fake.searches == [] and summary.stopped == "balance_floor"
    assert lines(data)[-1]["balance_before"] == MIN_BALANCE + SEARCH_CHARGE - 1


def test_the_runs_charge_follows_the_months_rule(tree, state):
    """A search the tool reports at more than the charge counts at what it reported, in the run
    as in the month, and the run stops on what it was charged."""
    data = tree(acme(4))
    fake = Fake(credits=5)
    summary = go(data, state, fake)
    month = record.charged_in_month(lines(data), NOW.strftime("%Y-%m"))
    assert summary.charged == month == lines(data)[-1]["charged"] == 5 * len(fake.searches)
    assert summary.stopped == "credits_run"
    assert MAX_CREDITS_PER_RUN - SEARCH_CHARGE < summary.charged <= MAX_CREDITS_PER_RUN


REPORTED_HIGH = SEARCH_CHARGE + 5  # a charge the tool reports above the one assumed


def test_a_search_reported_above_the_charge_counts_in_full(tree, state):
    data = tree(acme(MAX_CREDITS_PER_RUN // SEARCH_CHARGE // PER_MODEL + 2))
    fake = Fake(credits=REPORTED_HIGH)
    summary = go(data, state, fake)
    got = lines(data)
    n = len(fake.searches)
    assert summary.searches == n == sum(x["step"] == "search_started" for x in got)
    assert all(x["credits"] == REPORTED_HIGH for x in got if x["step"] == "search_done")
    assert summary.charged == n * REPORTED_HIGH == got[-1]["charged"]
    assert summary.stopped == "credits_run"
    assert MAX_CREDITS_PER_RUN - summary.charged < SEARCH_CHARGE
    # The last search started while at least one charge was left, and none after the stop.
    assert MAX_CREDITS_PER_RUN - (summary.charged - REPORTED_HIGH) >= SEARCH_CHARGE
    assert summary.charged <= MAX_CREDITS_PER_RUN + (REPORTED_HIGH - SEARCH_CHARGE)
    assert [x["step"] for x in got[-2:]] == ["search_done", "run"]


def test_a_search_reported_at_nothing_still_counts_the_charge(tree, state):
    data = tree(acme(MAX_CREDITS_PER_RUN // SEARCH_CHARGE // PER_MODEL + 2))
    fake = Fake(credits=0)
    summary = go(data, state, fake)
    got = lines(data)
    assert all(x["credits"] == 0 for x in got if x["step"] == "search_done")
    assert len(fake.searches) == summary.searches == MAX_CREDITS_PER_RUN // SEARCH_CHARGE
    assert summary.charged == summary.searches * SEARCH_CHARGE
    assert summary.stopped == "credits_run"


def test_a_refused_end_keeps_the_reported_charge_for_the_next_run(tree, state, monkeypatch):
    data = tree()
    seed(data, started(charged=MAX_CREDITS_PER_MONTH - REPORTED_HIGH - 2 * SEARCH_CHARGE))
    real = run_module.judge

    def refused(*args, **kwargs):
        return tuple(dataclasses.replace(v, decision="invented") for v in real(*args, **kwargs))

    monkeypatch.setattr(run_module, "judge", refused)
    first = go(data, state, Fake(credits=REPORTED_HIGH))
    failed = [x for x in lines(data) if x["step"] == "search_failed"]
    assert len(failed) == 1 and failed[0]["credits"] == REPORTED_HIGH
    assert first.searches == 1 and first.charged == REPORTED_HIGH
    month = NOW.strftime("%Y-%m")
    assert record.charged_in_month(lines(data), month) == MAX_CREDITS_PER_MONTH - 2 * SEARCH_CHARGE
    monkeypatch.setattr(run_module, "judge", real)
    second = go(data, state, Fake())
    assert second.searches == 2 and second.stopped == "credits_month"


def test_a_lines_time_never_goes_back_before_the_runs_start(tree, state):
    data = tree()
    start = datetime(2026, 12, 1, 0, 0, 5, tzinfo=UTC)
    moments = iter([start] + [datetime(2026, 11, 1, 0, 0, s, tzinfo=UTC) for s in range(50)])
    summary = go(data, state, Fake(), now=lambda: next(moments))
    got = lines(data)
    assert got and all(x["at"] == "2026-12-01T00:00:05Z" for x in got)
    assert record.charged_in_month(got, "2026-12") == summary.charged > 0
    assert record.charged_in_month(got, "2026-11") == 0


def test_a_wall_clock_that_jumps_ahead_does_not_move_a_lines_month(tree, state):
    data = tree()
    start = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)
    moments = iter([start] + [start + timedelta(days=40)] * 100)
    summary = go(data, state, Fake(), now=lambda: next(moments))
    got = lines(data)
    assert got and all(x["at"] == "2026-12-31T23:00:00Z" for x in got)
    assert record.charged_in_month(got, "2026-12") == summary.charged > 0


BAD_BODY_CREDITS = 100


def test_a_failed_search_keeps_the_count_of_a_body_it_could_not_use(tree, state):
    data = tree()
    seed(data, started(charged=MAX_CREDITS_PER_MONTH - BAD_BODY_CREDITS - 2 * SEARCH_CHARGE))
    first = go(data, state, Fake(bad_body=True, credits=BAD_BODY_CREDITS))
    failed = [x for x in lines(data) if x["step"] == "search_failed"]
    assert len(failed) == 1 and failed[0]["failure"] == "output"
    assert failed[0]["credits"] == BAD_BODY_CREDITS
    assert first.searches == 1 and first.charged == BAD_BODY_CREDITS
    assert first.stopped == "search_failed" and lines(data)[-1]["charged"] == BAD_BODY_CREDITS
    month = NOW.strftime("%Y-%m")
    assert record.charged_in_month(lines(data), month) == MAX_CREDITS_PER_MONTH - 2 * SEARCH_CHARGE
    second = go(data, state, Fake())
    assert second.searches == 2 and second.stopped == "credits_month"


def test_a_killed_run_is_charged_and_its_rung_searched_again(tree, state):
    data = tree()
    killed = started(at="2026-12-09T09:00:00Z", search="dead-1", run="dead")
    seed(data, started(charged=MAX_CREDITS_PER_MONTH - 3 * SEARCH_CHARGE), killed)
    fake = Fake()
    summary = go(data, state, fake)
    # The killed search still counts: 3 charges were left, and only 2 are spent.
    assert summary.searches == 2 and summary.stopped == "credits_month"
    rungs = [x["rung"] for x in lines(data)[2:] if x["step"] == "search_started"]
    assert "model_page" in rungs


def test_the_day_and_the_month_are_read_once_at_the_start(tree, state):
    data = tree()
    seed(data, started(at="2026-11-30T08:00:00Z", charged=MAX_CREDITS_PER_MONTH - SEARCH_CHARGE))
    moments = iter([datetime(2026, 11, 30, 23, 59, 58, tzinfo=UTC)]
                   + [datetime(2026, 12, 1, 0, 0, s, tzinfo=UTC) for s in range(50)])
    clock = Clock(per_search=5)
    fake = Fake(clock=clock)
    summary = go(data, state, fake, now=lambda: next(moments), clock=clock)
    assert summary.searches == 1 and summary.stopped == "credits_month"
    # Each line is the start plus the time elapsed on the monotonic clock: the search took 5s.
    new = lines(data)[1:]
    assert [x["at"] for x in new] == ["2026-11-30T23:59:58Z", "2026-11-30T23:59:58Z",
                                      "2026-12-01T00:00:03Z", "2026-12-01T00:00:03Z"]


# ── torn record, balance and data that cannot be read ────────────────────────────────

def test_a_torn_record_exits_2_before_any_search(tree, state, capfd):
    data = tree()
    seed(data, started())
    path = data / record.FILE
    with path.open("ab") as fh:
        fh.write(b'{"schema": 1, "step": "search_st')
    torn = path.read_bytes()
    fake = Fake()
    with pytest.raises(NeedsPerson):
        go(data, state, fake)
    assert fake.calls == []
    code = _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake)
    assert code == 2 and fake.calls == []
    assert path.read_bytes() == torn
    assert json.loads(capfd.readouterr().out)["searches"] == 0


def test_an_unreadable_balance_exits_2_before_any_search(tree, state):
    data = tree()
    fake = Fake(balances=[None])
    with pytest.raises(NeedsPerson):
        go(data, state, fake)
    assert fake.searches == [] and not (data / record.FILE).exists()


def test_data_that_does_not_build_exits_2_before_any_search(tree, state):
    data = tree()
    (data / "registry" / "source-terms.json").write_text("not json")
    fake = Fake()
    with pytest.raises(NeedsPerson):
        go(data, state, fake)
    assert fake.searches == [] and not (data / record.FILE).exists()


# ── order ─────────────────────────────────────────────────────────────────────────────

RUNG_A = Rung("model_page", "lab_documentation", '"{name}"')
RUNG_B = Rung("api_reference", "lab_documentation", '"{name}" api')
RUNG_C = Rung("release_post", "lab_announcement", '"{name}" release')


def _config():
    facts = {"f.one": FactScope("f.one", True, False, ("release_post", "model_page")),
             "f.two": FactScope("f.two", True, False, ("api_reference", "model_page"))}
    return Config(rungs={r.id: r for r in (RUNG_A, RUNG_B, RUNG_C)}, discovery='"{name}" {lab}',
                  facts=facts, shared_hosts={}, never_paths=())


def _placed(model, *missing, facet="f.one", state_="to_search"):
    return Placed(Item(model, model.split("/")[0], facet, "none", None), state_, None,
                  tuple(missing) if state_ == "to_search" else ())


def _done(model, rung, day):
    return {"schema": 1, "step": "search_done", "at": f"{day}T10:00:00Z", "run": "r",
            "search": f"{model}-{rung}", "model": model, "rung": rung, "addresses": [],
            "dropped": 0, "credits": SEARCH_CHARGE}


def test_labs_take_turns():
    placed = [_placed(m, "model_page") for m in
              ("acme/a", "acme/b", "acme/c", "other/x", "other/y", "zeta/q")]
    got = order(placed, config=_config(), lines=(), classified=frozenset(), today=NOW.date())
    assert [m for m, _ in got] == ["acme/a", "other/x", "zeta/q", "acme/b", "other/y", "acme/c"]


def test_labs_take_turns_in_a_run(tree, state):
    data = tree([("acme/widget-1b", "Widget 1B", "src-acme-docs"),
                 ("acme/widget-2b", "Widget 2B", "src-acme-docs"),
                 ("other/gadget-1b", "Gadget 1B", "src-other-docs")])
    go(data, state, Fake())
    models = [x["model"] for x in lines(data) if x["step"] == "search_started"]
    seen = list(dict.fromkeys(models))
    assert seen == ["acme/widget-1b", "other/gadget-1b", "acme/widget-2b"]


def test_inside_a_lab_the_longest_unsearched_model_comes_first():
    old = (NOW.date() - timedelta(days=SEARCH_MAX_AGE_DAYS + 30)).isoformat()
    older = (NOW.date() - timedelta(days=SEARCH_MAX_AGE_DAYS + 60)).isoformat()
    lines_ = [{**_done("acme/a", "model_page", old), "step": "search_started", "query": '"q"',
               "charged": SEARCH_CHARGE},
              {**_done("acme/b", "model_page", older), "step": "search_started", "query": '"q"',
               "charged": SEARCH_CHARGE}]
    for row in lines_:
        del row["addresses"], row["dropped"], row["credits"]
    # Discovery stands for all three, so each model's one rung to search is the model page.
    lines_ += [_done(m, DISCOVERY, "2026-12-01") for m in ("acme/a", "acme/b", "acme/c")]
    placed = [_placed("acme/a", "model_page"), _placed("acme/b", "model_page"),
              _placed("acme/c", "model_page")]
    got = [m for m, _ in order(placed, config=_config(), lines=lines_, classified=frozenset(),
                               today=NOW.date())]
    assert got == ["acme/c", "acme/b", "acme/a"]


def test_a_models_rungs_are_the_union_in_config_order_with_discovery_last():
    placed = [_placed("acme/a", "release_post", "model_page", facet="f.one"),
              _placed("acme/a", "api_reference", "model_page", facet="f.two")]
    assert order(placed, config=_config(), lines=(), classified=frozenset(),
                 today=NOW.date()) == (
        ("acme/a", ("model_page", "api_reference", "release_post", DISCOVERY)),)


def test_a_model_with_nothing_to_search_and_discovery_covered_is_left_out():
    placed = [_placed("acme/a", state_="resting"), _placed("acme/b", state_="blocked")]
    lines_ = [_done("acme/a", DISCOVERY, "2026-12-01")]
    assert order(placed, config=_config(), lines=lines_, classified=frozenset(),
                 today=NOW.date()) == (
        ("acme/b", (DISCOVERY,)),)


BLOG_SKIP = {"address": "https://blog.acme.example/w", "host": "blog.acme.example",
             "classed": False, "decision": "skipped", "reason": "host_unclassed",
             "source_id": None}


def test_a_discovery_search_that_skipped_a_host_since_classed_is_planned_again():
    skip = {"address": "https://blog.acme.example/w", "host": "blog.acme.example",
            "classed": False, "decision": "skipped", "reason": "host_unclassed", "source_id": None}
    lines_ = [{**_done("acme/a", DISCOVERY, "2026-12-01"), "addresses": [skip]}]
    placed = [_placed("acme/a", state_="blocked")]
    assert order(placed, config=_config(), lines=lines_, classified=frozenset(),
                 today=NOW.date()) == ()
    assert order(placed, config=_config(), lines=lines_,
                 classified=frozenset({"blog.acme.example"}), today=NOW.date()) == (
        ("acme/a", (DISCOVERY,)),)


def test_a_discovery_search_is_planned_again_for_no_other_address_and_no_other_line():
    """On a host classed today, every verdict but ``host_unclassed`` leaves the discovery
    search standing, and so does that skip in a line of another rung or another model."""
    there = {**BLOG_SKIP, "reason": None}
    held = [{**there, "decision": "candidate"}, {**there, "decision": "known"},
            *({**there, "reason": reason} for reason in
              ("excluded_source", "new_host", "not_lab_authored", "over_rung_limit"))]
    placed = [_placed("acme/a", state_="blocked")]
    for lines_ in ([{**_done("acme/a", DISCOVERY, "2026-12-01"), "addresses": held}],
                   [_done("acme/a", DISCOVERY, "2026-12-01"),
                    {**_done("acme/a", "model_page", "2026-12-01"), "addresses": [BLOG_SKIP]},
                    {**_done("acme/b", DISCOVERY, "2026-12-01"), "addresses": [BLOG_SKIP]}]):
        assert order(placed, config=_config(), lines=lines_,
                     classified=frozenset({"blog.acme.example"}), today=NOW.date()) == ()


def test_a_host_that_gains_a_class_is_searched_again_once(tree, state):
    data = tree()  # its lab has a second location, blog.acme.example, with no terms class
    blog = "https://blog.acme.example/widget-7b"
    assert go(data, state, Fake(addresses=(blog,))).searches == PER_MODEL
    assert {e["reason"] for x in lines(data) if x["step"] == "search_done"
            for e in x["addresses"]} == {"host_unclassed"}
    assert go(data, state, Fake(addresses=(blog,))).searches == 0
    (data / "registry" / "source-terms.json").write_text(
        json.dumps({**TERMS, "blog.acme.example": "restricts"}))
    retention.cite_only_hosts.cache_clear()  # the register is cached for the process
    assert go(data, state, Fake(addresses=(blog,))).searches == PER_MODEL
    newest = [x for x in lines(data) if x["step"] == "search_done"][-PER_MODEL:]
    assert {e["decision"] for x in newest for e in x["addresses"]} == {"candidate"}
    assert go(data, state, Fake(addresses=(blog,))).searches == 0


def test_a_host_that_gains_a_class_adds_no_search_when_no_search_skipped_an_address_on_it(
        tree, state):
    data = tree()
    assert go(data, state, Fake()).searches == PER_MODEL  # a candidate and a new host each
    (data / "registry" / "source-terms.json").write_text(
        json.dumps({**TERMS, "blog.acme.example": "restricts", "elsewhere.example": "restricts"}))
    retention.cite_only_hosts.cache_clear()  # the register is cached for the process
    assert go(data, state, Fake()).searches == 0


def test_only_the_rung_whose_search_skipped_the_host_is_searched_again(tree, state):
    data = tree(terms={**TERMS, "blog.acme.example": "restricts"})
    raw = _fill_loop_yaml()
    ladder = sorted({rung for fact in raw["facts"] if fact["searched"] for rung in fact["ladder"]})
    assert "model_page" in ladder
    seed(data, line("registered", model=ACME, addresses=[]),
         *(line("search_done", search=f"prior-{n}", model=ACME, rung=rung,
                addresses=[BLOG_SKIP] if rung == "model_page" else [], dropped=0,
                credits=SEARCH_CHARGE)
           for n, rung in enumerate((*ladder, DISCOVERY), start=1)))
    assert go(data, state, Fake()).searches == 1
    assert [x["rung"] for x in lines(data) if x["step"] == "search_started"] == ["model_page"]
    assert go(data, state, Fake()).searches == 0


def test_no_rung_is_searched_twice_for_a_model_in_a_run(tree, state):
    data = tree(acme(2))
    go(data, state, Fake())
    pairs = [(x["model"], x["rung"]) for x in lines(data) if x["step"] == "search_started"]
    assert len(pairs) == len(set(pairs)) == 2 * PER_MODEL


# ── locations and what a search finds ─────────────────────────────────────────────────

def test_a_lab_with_no_location_gets_only_the_discovery_search(tree, state):
    data = tree([("nolab/thing-1", "Thing 1", "src-acme-docs"),
                 ("other/gadget-1b", "Gadget 1B", "src-other-docs")])
    fake = Fake()
    go(data, state, fake)
    got = [x for x in lines(data) if x["step"] == "search_started"]
    assert sorted((x["model"], x["rung"]) for x in got) == [
        ("nolab/thing-1", DISCOVERY), ("other/gadget-1b", DISCOVERY)]
    assert not any("site:" in q for q in fake.searches)


def test_a_result_outside_the_labs_locations_is_recorded_as_new_host_never_candidate(tree, state):
    data = tree([(ACME, 'Widget "7B" site:evil.example', "src-acme-docs")])
    fake = Fake(addresses=("https://evil.example/widget-7b",
                           "https://docs.acme.example.evil.example/widget-7b", PAGE))
    go(data, state, fake)
    site_limited = fake.searches[0]
    assert site_limited.startswith('"Widget 7B site:evil.example"')
    assert site_limited.endswith(" site:docs.acme.example")
    assert site_limited.count('"') == 2
    for done in (x for x in lines(data) if x["step"] == "search_done"):
        assert [(e["decision"], e["reason"]) for e in done["addresses"]] == [
            ("skipped", "new_host"), ("skipped", "new_host"), ("candidate", None)]


def test_a_result_on_the_labs_unclassed_host_is_judged_against_every_location(tree, state):
    data = tree()
    fake = Fake(addresses=("https://blog.acme.example/widget-7b",))
    go(data, state, fake)
    assert "blog.acme.example" not in fake.searches[0]
    done = next(x for x in lines(data) if x["step"] == "search_done")
    verdicts = [(e["decision"], e["reason"]) for e in done["addresses"]]
    assert verdicts == [("skipped", "host_unclassed")]


def test_an_address_whose_host_the_record_refuses_is_dropped(tree, state):
    data = tree()
    fake = Fake(addresses=("https://a_b.example/widget-7b", PAGE))
    summary = go(data, state, fake)
    done = [x for x in lines(data) if x["step"] == "search_done"]
    assert len(done) == PER_MODEL and summary.stopped is None
    assert all(x["dropped"] == 1 and [e["address"] for e in x["addresses"]] == [PAGE]
               for x in done)


def test_a_verdict_the_record_refuses_ends_the_search_as_failed(tree, state, monkeypatch):
    """The record refuses the search_done line after the charge (here a verdict with a
    decision outside the record's set, made by the test): the search ends as failed."""
    data = tree()
    real = run_module.judge

    def refused(*args, **kwargs):
        return tuple(dataclasses.replace(v, decision="invented") for v in real(*args, **kwargs))

    monkeypatch.setattr(run_module, "judge", refused)
    fake = Fake()
    summary = go(data, state, fake)
    got = lines(data)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert got[2]["failure"] == "output" and summary.stopped == "search_failed"
    assert summary.charged == SEARCH_CHARGE and len(fake.searches) == 1
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2


def test_nothing_written_holds_a_title_or_an_excerpt(tree, state, capfd):
    data = tree()
    fake = Fake()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 0
    out, err = capfd.readouterr()
    written = (data / record.FILE).read_bytes()
    assert len(fake.searches) == PER_MODEL
    for text in (TITLE, EXCERPT):
        assert text.encode() not in written
        assert text not in out and text not in err


# ── the registered line ───────────────────────────────────────────────────────────────

def test_a_registered_line_is_written_again_once_older_than_the_search_age(tree, state):
    data = tree()
    stale = (NOW.date() - timedelta(days=SEARCH_MAX_AGE_DAYS + 1)).isoformat()
    seed(data, line("registered", at=f"{stale}T08:00:00Z", model=ACME, addresses=[]))
    go(data, state, Fake())
    assert steps(data).count("registered") == 2


def test_a_fresh_registered_line_is_not_written_again(tree, state):
    data = tree()
    seed(data, line("registered", model=ACME, addresses=[]))
    go(data, state, Fake())
    assert steps(data).count("registered") == 1


# ── states in the summary ─────────────────────────────────────────────────────────────

def test_the_summary_counts_every_item_by_its_state_at_the_end(tree, state):
    data = tree()
    dry = go(data, state, Fake(), dry_run=True)
    assert set(dry.items) == set(STATES)
    total = sum(dry.items.values())
    assert dry.items["to_search"] == total > 0
    summary = go(data, state, Fake())
    assert set(summary.items) == set(STATES) and sum(summary.items.values()) == total
    assert summary.items["to_search"] == 0 and summary.items["to_read"] == total
    assert lines(data)[-1]["items"] == dict(summary.items)


# ── dry run and the lock ──────────────────────────────────────────────────────────────

def _files(root: Path) -> dict[str, tuple[int, str]]:
    return {str(p.relative_to(root)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_a_dry_run_writes_nothing_and_calls_no_runner(tree, state, capfd):
    data = tree()
    before = _files(data)
    fake = Fake()
    summary = go(data, state, fake, dry_run=True)
    assert fake.calls == [] and _files(data) == before
    assert summary.searches == summary.charged == 0 and summary.stopped is None
    err = capfd.readouterr().err
    assert _said(err) == [
        f"fill loop: dry run: {PER_MODEL} searches planned for 1 models; nothing searched"]
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state), "--dry-run"],
                 fake) == 0
    assert fake.calls == [] and _files(data) == before
    assert json.loads(capfd.readouterr().out)["searches"] == 0


def test_a_run_leaves_nothing_behind_but_the_record(tree, state):
    data = tree()
    before = _files(data)
    go(data, state, Fake())
    after = _files(data)
    assert set(after) - set(before) == {record.FILE}
    assert {k: v for k, v in after.items() if k != record.FILE} == before
    assert [p.name for p in state.iterdir()] == ["fill-loop.lock"]


def test_the_lock_is_not_inherited_by_the_search_child(tree, state):
    data = tree()
    lock = (state / "fill-loop.lock").resolve()
    held = []

    def check():
        for fd in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if target == str(lock):
                held.append(os.get_inheritable(int(fd)))

    go(data, state, Fake(check=check))
    assert held and not any(held)


def test_a_second_run_while_the_lock_is_held_exits_4(tree, state, capfd):
    data = tree()
    state.mkdir(mode=0o700)
    fd = os.open(state / "fill-loop.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fake = Fake()
        with pytest.raises(Busy):
            go(data, state, fake)
        assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 4
        assert fake.calls == [] and not (data / record.FILE).exists()
        assert json.loads(capfd.readouterr().out.splitlines()[-1])["searches"] == 0
    finally:
        os.close(fd)


def test_the_state_directory_may_not_be_inside_the_data(tree):
    data = tree()
    fake = Fake()
    with pytest.raises(NeedsPerson):
        go(data, data / "state", fake)
    assert fake.calls == [] and not (data / "state").exists()


# ── what a model's name or the config can do to a query ──────────────────────────────

def test_a_name_that_cannot_be_made_safe_skips_the_model_and_needs_a_person(tree, state, capfd):
    data = tree([("acme/widget-1b", '""', "src-acme-docs"),
                 ("acme/widget-2b", "Widget 2B", "src-acme-docs")])
    fake = Fake()
    code = _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake)
    assert code == 2
    models = {x["model"] for x in lines(data) if x["step"] == "search_started"}
    assert models == {"acme/widget-2b"} and steps(data)[-1] == "run"
    err = capfd.readouterr().err
    assert "widget" not in err and "acme" not in err


def test_a_query_search_would_refuse_skips_the_model_before_any_search(tree, state, monkeypatch):
    data = tree()
    monkeypatch.setattr(run_module, "sendable", lambda query: False)
    fake = Fake()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    assert fake.searches == [] and "search_started" not in steps(data)


def test_a_template_that_cannot_be_filled_stops_before_any_search(tree, state, monkeypatch):
    data = tree()
    real = run_module.load

    def broken(root, registry):
        return dataclasses.replace(real(root, registry), discovery='"{name}" {lab} {other}')

    monkeypatch.setattr(run_module, "load", broken)
    fake = Fake()
    with pytest.raises(NeedsPerson):
        go(data, state, fake)
    assert fake.searches == [] and not (data / record.FILE).exists()


# ── the balance after, and a failed search ────────────────────────────────────────────

def test_a_failed_search_writes_the_run_line_and_exits_2(tree, state, capfd):
    data = tree()
    fake = Fake(fail_at=0)
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    got = lines(data)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert got[-1]["stopped"] == "search_failed" and got[-1]["charged"] == SEARCH_CHARGE
    assert json.loads(capfd.readouterr().out)["stopped"] == "search_failed"


def test_a_command_that_ran_nothing_prints_the_summarys_line(tree, state, capfd):
    empty = run_module.Summary.empty()
    assert empty.line() == {"run": None, "searches": 0, "charged": 0, "stopped": None,
                            "items": {name: 0 for name in STATES}}
    assert not hasattr(fill_main, "_nothing_run")
    data = tree()
    (data / record.FILE).write_bytes(b"torn")
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 2
    assert json.loads(capfd.readouterr().out) == empty.line()


def test_a_search_reported_at_a_fraction_counts_it_rounded_up(tree, state):
    data = tree()
    summary = go(data, state, Fake(credits=SEARCH_CHARGE + 0.5))
    done = [x for x in lines(data) if x["step"] == "search_done"]
    assert {x["credits"] for x in done} == {SEARCH_CHARGE + 1}
    assert summary.charged == PER_MODEL * (SEARCH_CHARGE + 1)


def test_a_second_balance_read_that_fails_is_null_and_does_not_change_the_exit(tree, state):
    data = tree()
    fake = Fake(balances=[100_000, None])
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 0
    assert lines(data)[-1]["balance_after"] is None


# ── allowance ─────────────────────────────────────────────────────────────────────────

def test_allowance_is_the_smallest_limit_and_names_the_first_that_binds():
    assert allowance(100_000, 0) == (MAX_CREDITS_PER_RUN, None)
    assert allowance(100_000, MAX_CREDITS_PER_MONTH - 10) == (10, None)
    assert allowance(MIN_BALANCE + 6, 0) == (6, None)
    assert allowance(MIN_BALANCE + 1, 0) == (1, "balance_floor")
    assert allowance(MIN_BALANCE + 1, MAX_CREDITS_PER_MONTH) == (0, "credits_month")
    assert allowance(MIN_BALANCE - 50, MAX_CREDITS_PER_MONTH + 50) == (0, "credits_month")
    assert allowance(0, 0) == (0, "balance_floor")


# ── the command ───────────────────────────────────────────────────────────────────────

NO_RECORD = "fill loop: no record file: the month's charge starts at 0"


def _said(err: str) -> list[str]:
    """The lines on stderr, less the one that says the record file is absent."""
    return [x for x in err.strip().splitlines() if x != NO_RECORD]


def _main(argv, fake):
    """The command, with the module's runner replaced by ``fake`` for the call."""
    saved = fill_main.cli_runner
    fill_main.cli_runner = fake
    try:
        return fill_main.main(argv)
    finally:
        fill_main.cli_runner = saved


def test_the_command_prints_one_json_line_with_the_summarys_keys(tree, state, capfd, monkeypatch):
    data = tree()
    real = run_module.work_items

    def noisy(*args, **kwargs):
        print("a module printing to stdout")
        os.write(1, b"a module writing to descriptor 1\n")
        return real(*args, **kwargs)

    monkeypatch.setattr(run_module, "work_items", noisy)
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 0
    out, err = capfd.readouterr()
    assert out.count("\n") == 1
    summary = json.loads(out)
    assert set(summary) == {"run", "searches", "charged", "stopped", "items"}
    assert set(summary["items"]) == set(STATES)
    assert summary["searches"] == PER_MODEL
    assert "a module printing" in err
    for private in ("acme", "widget", "example", "site:", "http"):
        assert private not in err.replace("a module printing to stdout", "").replace(
            "a module writing to descriptor 1", "")


def test_an_unexpected_error_exits_2_naming_only_its_type(tree, state, capfd, monkeypatch):
    data = tree()

    def boom(*args, **kwargs):
        raise RuntimeError("SECRET message text")

    monkeypatch.setattr(run_module, "judge", boom)
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 2
    out, err = capfd.readouterr()
    assert "RuntimeError" in err and "SECRET" not in err and "SECRET" not in out
    assert len(_said(err)) == 1
    printed = json.loads(out)
    assert printed["searches"] == 1 and printed["charged"] == SEARCH_CHARGE
    got = lines(data)
    assert printed["run"] == got[-1]["run"]
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert got[2]["failure"] == "output" and got[2]["credits"] == SEARCH_CHARGE
    assert got[-1]["searches"] == 1 and got[-1]["charged"] == SEARCH_CHARGE
    assert got[-1]["stopped"] == "error" and printed["stopped"] == "error"


def test_an_error_before_the_tool_returns_closes_the_search_with_no_credits(tree, state):
    data = tree()

    def check():
        if fake.calls[-1][1] == "search":
            raise RuntimeError("SECRET")

    fake = Fake(check=check)
    with pytest.raises(NeedsPerson) as caught:
        go(data, state, fake)
    assert "SECRET" not in str(caught.value) and caught.value.__cause__ is None
    got = lines(data)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert got[2]["credits"] is None
    summary = caught.value.summary
    assert summary.searches == 1 and summary.charged == SEARCH_CHARGE
    assert summary.run == got[-1]["run"]


def test_a_search_whose_started_line_was_not_written_is_not_counted(tree, state, monkeypatch):
    data = tree()
    real = record.append

    def refuse_started(where, line):
        if line["step"] == "search_started":
            raise OSError("disk full")
        real(where, line)

    monkeypatch.setattr(record, "append", refuse_started)
    fake = Fake()
    with pytest.raises(NeedsPerson) as caught:
        go(data, state, fake)
    assert fake.searches == []
    assert caught.value.summary.searches == 0 and caught.value.summary.charged == 0
    assert [x["step"] for x in lines(data)] == ["registered", "run"]
    assert lines(data)[-1]["searches"] == 0


class _BrokenStdout:
    def write(self, text):
        raise BrokenPipeError

    def flush(self):
        pass


def test_a_stdout_that_cannot_be_written_exits_2_without_a_traceback(tree, state, capfd,
                                                                      monkeypatch):
    data = tree()
    monkeypatch.setattr("sys.stdout", _BrokenStdout())
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 2
    err = capfd.readouterr().err
    assert "BrokenPipeError" in err and "Traceback" not in err
    assert steps(data)[-1] == "run"


class _BrokenStream:
    def write(self, text):
        raise OSError("stream closed")

    def flush(self):
        raise OSError("stream closed")


def test_a_run_whose_stderr_cannot_be_written_still_prints_its_counts(tree, state, capfd,
                                                                      monkeypatch):
    data = tree()
    monkeypatch.setattr("sys.stderr", _BrokenStream())
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 0
    printed = json.loads(capfd.readouterr().out)
    assert printed["searches"] == PER_MODEL and printed["charged"] == PER_MODEL * SEARCH_CHARGE
    assert printed["run"] == lines(data)[-1]["run"]


def test_a_search_whose_end_cannot_be_written_is_counted_at_what_was_reported(
        tree, state, capfd, monkeypatch):
    data = tree()
    real = record.append
    started_ = []

    def refuse_after_start(where, line):
        if started_:
            raise OSError("disk full")
        real(where, line)
        if line["step"] == "search_started":
            started_.append(line)

    monkeypatch.setattr(record, "append", refuse_after_start)
    fake = Fake(credits=REPORTED_HIGH)
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    printed = json.loads(capfd.readouterr().out)
    assert printed["searches"] == 1 and printed["charged"] == REPORTED_HIGH
    assert printed["stopped"] == "error"
    assert [x["step"] for x in lines(data)] == ["registered", "search_started"]


@pytest.mark.parametrize("raised", [KeyboardInterrupt(), SystemExit(7)],
                         ids=["KeyboardInterrupt", "SystemExit-7"])
def test_any_other_exit_from_inside_the_run_is_exit_2(tree, state, capfd, raised):
    data = tree()

    def check():
        raise raised

    try:
        code = _main(["run", "--data-dir", str(data), "--state-dir", str(state)],
                     Fake(check=check))
    except BaseException as escaped:  # noqa: BLE001  (the test reports what left main)
        pytest.fail(f"{type(escaped).__name__} left main")
    assert code == 2
    err = capfd.readouterr().err
    assert len(_said(err)) == 1 and type(raised).__name__ in err
    assert "Traceback" not in err


def test_an_interrupt_during_a_search_closes_it_and_prints_the_line(tree, state, capfd):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806

    def check():
        if fake.calls[-1][1] == "search":
            raise KeyboardInterrupt

    fake = Fake(check=check)
    assert _main(RUN, fake) == 2
    out, err = capfd.readouterr()
    got, printed = lines(data), json.loads(out)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert (got[2]["failure"], got[2]["credits"]) == ("output", None)
    assert (got[3]["stopped"], got[3]["searches"], got[3]["charged"]) == ("error", 1, SEARCH_CHARGE)
    assert (printed["run"], printed["searches"], printed["charged"], printed["stopped"]) == (
        got[3]["run"], 1, SEARCH_CHARGE, "error")
    assert _said(err) == ["fill loop: needs a person: interrupted (KeyboardInterrupt)"]


def _interrupted(*args, **kwargs):
    raise KeyboardInterrupt


def test_an_interrupt_after_the_tool_returned_keeps_what_it_reported(tree, state, capfd,
                                                                     monkeypatch):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806
    # The interrupt lands where the run judges the addresses: the tool has returned its count.
    monkeypatch.setattr(run_module, "judge", _interrupted)
    fake = Fake(credits=REPORTED_HIGH)
    assert _main(RUN, fake) == 2
    out, err = capfd.readouterr()
    got = lines(data)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert (got[2]["failure"], got[2]["credits"]) == ("output", REPORTED_HIGH)
    assert record.charged_in_month(got, got[1]["at"][:7]) == REPORTED_HIGH
    assert got[3]["charged"] == REPORTED_HIGH == json.loads(out)["charged"]
    assert _said(err) == ["fill loop: needs a person: interrupted (KeyboardInterrupt)"]


def test_an_interrupt_at_the_closing_balance_read_writes_the_run_line(tree, state, capfd):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806

    def check():
        if fake.calls[-1][1] == "credit-usage" and len(fake.calls) > 1:
            raise KeyboardInterrupt

    fake = Fake(check=check)
    assert _main(RUN, fake) == 2
    got, printed = lines(data), json.loads(capfd.readouterr().out)
    assert "search_failed" not in steps(data)
    assert (got[-1]["step"], got[-1]["stopped"], got[-1]["searches"]) == ("run", "error", PER_MODEL)
    assert (printed["searches"], printed["charged"]) == (PER_MODEL, PER_MODEL * SEARCH_CHARGE)


def test_a_terminate_signal_during_a_search_is_recorded_like_an_interrupt(tree, state, capfd):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806

    def check():
        # The handler the command set is called as a function: no signal is sent.
        if fake.calls[-1][1] == "search":
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    fake = Fake(check=check)
    previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        assert _main(RUN, fake) == 2
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, previous)
    out, err = capfd.readouterr()
    assert steps(data) == ["registered", "search_started", "search_failed", "run"]
    assert (json.loads(out)["searches"], json.loads(out)["stopped"]) == (1, "error")
    assert _said(err) == ["fill loop: needs a person: interrupted (SystemExit)"]


def test_the_terminate_handler_is_put_back_and_never_replaces_one_that_was_set(tree, state,
                                                                               monkeypatch):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806
    real, seen = fill_main.run_once, []

    def watched(*args, **kwargs):
        seen.append(signal.getsignal(signal.SIGTERM))
        return real(*args, **kwargs)

    monkeypatch.setattr(fill_main, "run_once", watched)
    dry = [*RUN, "--dry-run"]
    previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        assert _main(dry, Fake()) == 0
        assert callable(seen[0]) and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        assert _main(dry, Fake()) == 0
        assert seen[1] is signal.SIG_IGN and signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_a_failure_kind_survives_a_closing_line_written_at_the_second_try(tree, state, monkeypatch):
    data = tree()
    real = record.append
    refused = []

    def refuse_the_first_failed(where, line):
        if line["step"] == "search_failed" and not refused:
            refused.append(line)
            raise OSError("disk full")
        real(where, line)

    monkeypatch.setattr(record, "append", refuse_the_first_failed)
    # The first search exits 1, which is the failure kind "exit".
    with pytest.raises(NeedsPerson, match="^the record cannot be written$"):
        go(data, state, Fake(fail_at=0))
    got = lines(data)
    assert [x["step"] for x in got] == ["registered", "search_started", "search_failed", "run"]
    assert got[2]["failure"] == "exit" and got[3]["stopped"] == "error"


def test_an_interrupt_when_the_record_cannot_be_written_still_prints_the_charge(
        tree, state, capfd, monkeypatch):
    data = tree()
    RUN = ["run", "--data-dir", str(data), "--state-dir", str(state)]  # noqa: N806
    real = record.append
    started_ = []

    def refuse_after_start(where, line):
        if started_:
            raise OSError("disk full")
        real(where, line)
        if line["step"] == "search_started":
            started_.append(line)

    monkeypatch.setattr(record, "append", refuse_after_start)
    monkeypatch.setattr(run_module, "judge", _interrupted)
    assert _main(RUN, Fake(credits=REPORTED_HIGH)) == 2
    out, err = capfd.readouterr()
    printed = json.loads(out)
    assert (printed["searches"], printed["charged"], printed["stopped"]) == (
        1, REPORTED_HIGH, "error")
    assert steps(data) == ["registered", "search_started"]
    assert _said(err) == ["fill loop: needs a person: interrupted (KeyboardInterrupt)"]


def test_the_page_reads_what_a_run_wrote(tree, state, tmp_path, capfd):
    data = tree()
    summary = go(data, state, Fake(credits=SEARCH_CHARGE + 1))
    capfd.readouterr()
    out = tmp_path / "page.md"
    assert _main(["digest", "--data-dir", str(data), "--out", str(out),
                  "--date", NOW.date().isoformat()], Fake()) == 0
    assert json.loads(capfd.readouterr().out)["items"] == dict(summary.items)
    text = out.read_text()
    for name, count in summary.items.items():
        assert f"- {name}: {count}" in text.splitlines()
    assert (f"## Credits charged in {NOW:%Y-%m}: {summary.charged} of {MAX_CREDITS_PER_MONTH}"
            in text)
    assert f"## Runs in the 8 days to {NOW.date().isoformat()}: 1" in text
    assert f"The last run: {summary.run}, started " in text
    assert f", {summary.searches} searches, finished" in text


def test_the_worklist_into_a_closed_pipe_exits_2_without_a_traceback(tree):
    import subprocess
    import sys

    data = tree()
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        child = subprocess.run(
            [sys.executable, "-m", "scripts.fill_loop", "worklist", "--data-dir", str(data),
             "--date", "2026-12-09"],
            cwd=ENGINE, stdout=write_end, stderr=subprocess.PIPE, timeout=120,
            env={**os.environ, "PYTHONPATH": str(ENGINE), "PYTHONDONTWRITEBYTECODE": "1"})
    finally:
        os.close(write_end)
    err = child.stderr.decode()
    assert child.returncode == 2
    assert "Traceback" not in err and "Exception ignored" not in err
    assert "BrokenPipeError" in err


def test_a_bad_argument_is_not_echoed(tree, capsys):
    data = tree()
    for argv in (["run", "--data-dir", str(data), "--SECRET-flag"],
                 ["SECRET-command", "--data-dir", str(data)],
                 ["run", "--data-dir", str(data), "--date", "SECRET-day"],
                 ["worklist", "--data-dir", str(data), "--date", "SECRET-day"]):
        with pytest.raises(SystemExit) as exc:
            _main(argv, Fake())
        assert exc.value.code == 2
        out, err = capsys.readouterr()
        assert "SECRET" not in out and "SECRET" not in err


@pytest.mark.parametrize("dry", [False, True], ids=["run", "dry-run"])
def test_a_run_needs_a_state_directory(tree, tmp_path, monkeypatch, capsys, dry):
    data = tree()
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    fake = Fake()
    with pytest.raises(SystemExit) as exc:
        _main(["run", "--data-dir", str(data), *(["--dry-run"] if dry else [])], fake)
    assert exc.value.code == 2
    assert fake.calls == [] and not (data / record.FILE).exists()
    assert list(system_tmp.iterdir()) == []


def test_a_state_directory_it_creates_is_the_callers_alone(tree, state):
    data = tree()
    go(data, state, Fake(), dry_run=True)
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / run_module.LOCK).stat().st_mode & 0o777 == 0o600


def test_a_missing_state_directory_and_its_parents_are_made_and_hold_the_lock(tree, state):
    data = tree()
    deep = state / "a" / "b"
    go(data, deep, Fake(), dry_run=True)
    assert deep.stat().st_mode & 0o777 == 0o700
    assert [p.name for p in deep.iterdir()] == [run_module.LOCK]


def test_the_lock_is_made_in_the_directory_that_was_checked(tree, state, monkeypatch):
    """The state directory swapped for a symbolic link after its owner is checked: the lock
    is still made in the directory that was checked, not where the link points."""
    data = tree()
    state.mkdir(mode=0o700)
    checked = state.parent / "checked-state"
    elsewhere = state.parent / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    real = os.geteuid
    swapped = []

    def geteuid():
        if not swapped:
            swapped.append(True)
            state.rename(checked)
            state.symlink_to(elsewhere)
        return real()

    monkeypatch.setattr(os, "geteuid", geteuid)
    go(data, state, Fake(), dry_run=True)
    assert swapped
    assert list(elsewhere.iterdir()) == []
    assert [p.name for p in checked.iterdir()] == [run_module.LOCK]


def _symlinked(state: Path, monkeypatch) -> None:
    real = state.parent / "real-state"
    real.mkdir(mode=0o700)
    state.symlink_to(real)


def _a_file(state: Path, monkeypatch) -> None:
    state.write_text("")


def _mode(mode: int):
    def make(state: Path, monkeypatch) -> None:
        state.mkdir(mode=0o700)
        state.chmod(mode)
    return make


def _someone_elses(state: Path, monkeypatch) -> None:
    state.mkdir(mode=0o700)
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)


SYMLINK = "the state directory is a symbolic link"
NOT_DIRECTORY = "the state directory is not a directory"
NOT_OWNED = "the state directory is not owned by this user"
WRITABLE = "the state directory may be written by group or others"


@pytest.mark.parametrize("make, message", [
    (_symlinked, SYMLINK), (_a_file, NOT_DIRECTORY), (_mode(0o770), WRITABLE),
    (_mode(0o702), WRITABLE), (_mode(0o1777), WRITABLE), (_someone_elses, NOT_OWNED)],
    ids=["symlink", "file", "group-writable", "other-writable", "shared-temp", "not-owned"])
def test_a_state_directory_that_is_not_the_callers_alone_is_refused(tree, state, capfd,
                                                                     monkeypatch, make,
                                                                     message):
    data = tree()
    make(state, monkeypatch)
    fake = Fake()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    with pytest.raises(NeedsPerson, match=f"^{message}$"):
        go(data, state, fake, dry_run=True)
    assert fake.calls == [] and not (data / record.FILE).exists()
    err = capfd.readouterr().err
    assert f"needs a person: {message}" in err and len(err.strip().splitlines()) == 1
    assert not any(p.name == run_module.LOCK for p in state.parent.rglob("*"))


def test_a_lock_file_that_is_a_symbolic_link_is_refused(tree, state, capfd):
    data = tree()
    state.mkdir(mode=0o700)
    target = state.parent / "elsewhere"
    target.write_text("")
    (state / run_module.LOCK).symlink_to(target)
    fake = Fake()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    assert fake.calls == [] and not (data / record.FILE).exists()
    assert "needs a person: the lock file is a symbolic link" in capfd.readouterr().err
    assert target.read_text() == ""


def test_text_a_module_kept_for_stdout_reaches_stderr_not_stdout():
    import subprocess
    import sys

    code = ("import sys\n"
            "from scripts.fill_loop.__main__ import _emit, _stdout_to_stderr\n"
            "held = sys.stdout\n"
            "with _stdout_to_stderr():\n"
            "    held.write('text a module wrote to the stream it kept\\n')\n"
            "sys.exit(_emit({'run': None}, 0))\n")
    child = subprocess.run([sys.executable, "-c", code], cwd=ENGINE, capture_output=True,
                           timeout=60,
                           env={**os.environ, "PYTHONPATH": str(ENGINE),
                                "PYTHONDONTWRITEBYTECODE": "1"})
    assert child.returncode == 0
    assert child.stdout.decode().splitlines() == ['{"run": null}']
    assert "text a module wrote to the stream it kept" in child.stderr.decode()


def test_a_run_says_when_the_record_is_absent(tree, state, capfd):
    data = tree()
    go(data, state, Fake(), dry_run=True)
    assert NO_RECORD in capfd.readouterr().err.splitlines()
    seed(data, started())
    go(data, state, Fake(), dry_run=True)
    assert "no record file" not in capfd.readouterr().err


def test_the_worklist_prints_its_count_rows_and_items(tree, capfd):
    data = tree()
    fake = Fake()
    assert _main(["worklist", "--data-dir", str(data), "--date", "2026-12-09"], fake) == 0
    out = json.loads(capfd.readouterr().out)
    assert set(out) == {"count", "rows", "items"}
    assert set(out["rows"]) == set(ROWS) and sum(out["rows"].values()) == out["count"]
    assert out["count"] == len(out["items"]) > 0
    assert {item["model"] for item in out["items"]} == {ACME}
    assert fake.calls == []


def test_the_default_runner_is_never_used(tree, state):
    """The autouse fixture is in force: a run left to its default runner fails."""
    data = tree()
    with pytest.raises(AssertionError, match="the real search tool was called"):
        run_once(ENGINE, data, state, clock=Clock(), now=fixed_now())
    with pytest.raises(AssertionError, match="the real search tool was called"):
        fill_main.cli_runner(["firecrawl"], {}, 1)



# ── a lab with many locations ────────────────────────────────────────────────

MANY = 40
WIDE = {"acme.example": "restricts"}


def _many_sources():
    return [_source(f"src-acme-{i:02d}", f"https://docs-{i:02d}.acme.example/models", "acme")
            for i in range(MANY)]


def test_a_lab_with_more_site_terms_than_fit_is_searched_under_the_leading_ones(tree, state, capfd):
    data = tree([(ACME, "Widget 7B", "src-acme-00")], sources=_many_sources(), terms=WIDE)
    fake = Fake(addresses=(f"https://docs-{MANY - 1:02d}.acme.example/widget-7b",))
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 0
    _out, err = capfd.readouterr()
    started_ = [x for x in lines(data) if x["step"] == "search_started"]
    assert len(started_) == PER_MODEL
    for row in started_:
        words = row["query"]
        assert len(words) <= 500
        if row["rung"] == DISCOVERY:
            assert "site:" not in words
            continue
        held = words.count("site:")
        assert 1 <= held < MANY
        assert [f"site:docs-{i:02d}.acme.example" in words for i in range(MANY)] == [
            i < held for i in range(MANY)]
        assert len(words) + len(f" OR site:docs-{held:02d}.acme.example") > 500
    done_ = [x for x in lines(data) if x["step"] == "search_done"]
    assert done_[0]["addresses"][0]["decision"] == "candidate"  # on a location the query left out
    assert ("fill loop: 1 models searched with fewer site terms than their lab has classed "
            "locations") in _said(err)


def test_a_lab_whose_site_terms_fit_is_searched_under_all_of_them(tree, state, capfd):
    data = tree()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 0
    ladder = [x["query"] for x in lines(data)
              if x["step"] == "search_started" and x["rung"] != DISCOVERY]
    assert ladder and all(q.endswith(" site:docs.acme.example") for q in ladder)
    assert "fewer site terms" not in capfd.readouterr().err


def test_a_name_that_leaves_no_room_for_one_site_term_still_skips_the_model(tree, state, capfd):
    data = tree([(ACME, "W" * 480, "src-acme-docs")])
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], Fake()) == 2
    assert "search_started" not in steps(data)
    assert "fill loop: 1 models skipped: their search words could not be made" in _said(
        capfd.readouterr().err)


# ── the registered line ───────────────────────────────────────────────────────────────

def test_a_registered_address_with_a_fragment_is_written_without_it(tree, state):
    rows = [_source("src-acme-docs", ACME_DOCS + "#:~:text=Widget%207B", "acme"), *SOURCES[1:]]
    data = tree(sources=rows)
    go(data, state, Fake())
    first = lines(data)[0]
    assert first["step"] == "registered"
    assert first["addresses"] == [
        {"address": ACME_DOCS, "host": "docs.acme.example", "classed": True,
         "decision": "known", "reason": None, "source_id": "src-acme-docs"}]


def test_the_registered_addresses_are_worked_out_once_for_each_model(tree, state, monkeypatch):
    asked = []
    real = run_module.cited_sources

    def counting(built, model):
        asked.append(model)
        return real(built, model)

    monkeypatch.setattr(run_module, "cited_sources", counting)
    summary = go(tree(), state, Fake(), dry_run=True)
    assert sum(summary.items.values()) > 1 and asked == [ACME]


@pytest.mark.parametrize("stop", ["credits_month", "balance_floor", "time"])
def test_a_run_stopped_before_its_first_search_writes_no_registered_line(stop, tree, state):
    data = tree()
    fake, kw = Fake(), {}
    if stop == "credits_month":
        seed(data, started(charged=MAX_CREDITS_PER_MONTH))
    elif stop == "balance_floor":
        fake = Fake(balance=MIN_BALANCE + SEARCH_CHARGE - 1)
    else:
        readings = iter([0.0] + [float(MAX_RUN_SECONDS)] * 100)
        kw["clock"] = lambda: next(readings)
    before = len(lines(data))
    summary = go(data, state, fake, **kw)
    assert summary.stopped == stop and fake.searches == []
    assert [x["step"] for x in lines(data)[before:]] == ["run"]


def test_a_run_that_is_not_stopped_makes_the_same_searches_as_it_planned(tree, state, capfd):
    """A pin: the searches of a run, and their number, are those its plan names, with the
    registered line written first."""
    data = tree()
    go(data, state, Fake(), dry_run=True)
    planned = _said(capfd.readouterr().err)
    fake = Fake()
    go(data, state, fake)
    assert planned == [
        f"fill loop: dry run: {PER_MODEL} searches planned for 1 models; nothing searched"]
    assert len(fake.searches) == PER_MODEL
    assert steps(data)[0] == "registered"
    assert steps(data).count("search_started") == PER_MODEL


def test_a_model_whose_registered_line_is_written_is_searched_as_before(tree, state):
    """A pin: a model whose registered line is already in the record gets no second one, and
    its searches are those a run makes for it with no such line."""
    plain = Fake()
    go(tree(), state, plain)
    data = tree()
    (data / record.FILE).unlink()  # the first run's record
    shutil.rmtree(state)
    seed(data, line("registered", model=ACME, addresses=[]))
    seeded = Fake()
    go(data, state, seeded)
    assert plain.searches and seeded.searches == plain.searches
    assert len(seeded.searches) == PER_MODEL
    assert steps(data).count("registered") == 1


def test_a_data_tree_with_no_source_registry_exits_2_before_any_search(tree, state, capfd):
    data = tree()
    (data / "registry" / "sources.yaml").unlink()
    fake = Fake()
    assert _main(["run", "--data-dir", str(data), "--state-dir", str(state)], fake) == 2
    assert fake.searches == [] and not (data / record.FILE).exists()
    assert "needs a person: the data does not build (FileNotFoundError)" in capfd.readouterr().err
