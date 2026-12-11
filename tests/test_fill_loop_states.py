"""MODEL-645: the fill loop's states, one for each work item.

Every id and host is invented; the record lines are built by hand, in the shapes the record
accepts.
"""

from __future__ import annotations

import copy
from datetime import date
from types import MappingProxyType

from scripts.fill_loop import record
from scripts.fill_loop.config import Config, FactScope, Rung
from scripts.fill_loop.hosts import Location
from scripts.fill_loop.states import BLOCKED, STATES, Placed, place, stands
from scripts.fill_loop.worklist import ROWS, Item

TODAY = date(2026, 12, 9)
MODEL = "acme/widget-7b"
LAB = "acme"
FACET = "feature.tool_calling"
PAGE = Rung("model_page", "lab_documentation", '"{name}"')
BLOG = Rung("blog_post", "lab_blog", '"{name}"')
DOCS = Location("docs.acme.example", "/")
OTHER = Location("other.acme.example", "/")
CLASSED = frozenset({"docs.acme.example"})


def config(ladder=("model_page",), searched=True):
    facts = {FACET: FactScope(FACET, searched, False, tuple(ladder))}
    return Config(rungs={r.id: r for r in (PAGE, BLOG)}, discovery='"{name}" {lab}',
                  facts=facts, shared_hosts=MappingProxyType({}),
                  never_paths=())


def item(row="not_disclosed", facet=FACET, reason=None):
    return Item(MODEL, LAB, facet, row, reason)


def entry(decision="candidate", reason=None, address="https://docs.acme.example/widget",
          host="docs.acme.example"):
    return {"address": address, "host": host, "classed": True,
            "decision": decision, "reason": reason, "source_id": None}


OTHER_SKIP = entry("skipped", "host_unclassed", address="https://other.acme.example/w",
                   host="other.acme.example")
NOW_CLASSED = CLASSED | {"other.acme.example"}


def stamp(day):
    return f"{day}T10:00:00Z"


def base(step, day="2026-12-01", run="r1"):
    return {"schema": 1, "step": step, "at": stamp(day), "run": run}


def registered(addrs=(), model=MODEL, day="2026-12-01"):
    return {**base("registered", day), "model": model, "addresses": list(addrs)}


def done(rung="model_page", addrs=(), model=MODEL, day="2026-12-01", search="s1"):
    return {**base("search_done", day), "search": search, "model": model, "rung": rung,
            "addresses": list(addrs), "dropped": 0, "credits": 2}


def started(rung="model_page", model=MODEL, day="2026-12-01", search="s1"):
    return {**base("search_started", day), "search": search, "model": model, "rung": rung,
            "query": "q", "charged": 2}


def failed(rung="model_page", model=MODEL, day="2026-12-01", search="s1"):
    return {**base("search_failed", day), "search": search, "model": model, "rung": rung,
            "failure": "timeout", "credits": None}


def placed(it=None, *, cfg=None, locs=(DOCS,), classified=CLASSED, lines=(), today=TODAY):
    return place(it or item(), config=cfg or config(), locs=locs, classified=classified,
                 lines=list(lines), today=today)


def test_fixture_lines_are_ones_the_record_accepts(tmp_path):
    lines = [registered([entry()]), started(), done(addrs=[entry()]), failed(rung="x")]
    for line in lines:
        record.append(tmp_path, line)
    assert list(record.read(tmp_path)) == lines


def test_each_case_lands_in_exactly_one_state():
    cases = {
        "no_ladder": placed(cfg=config(searched=False)),
        "no_first_party_host": placed(locs=()),
        "host_unclassed_lab": placed(locs=(OTHER,)),
        "to_search": placed(),
        "to_read": placed(lines=[registered(), done(addrs=[entry("known")])]),
        "host_unclassed_address": placed(
            lines=[registered(), done(addrs=[OTHER_SKIP])]),
        "resting": placed(lines=[registered(), done()]),
    }
    assert {k: (v.state, v.reason) for k, v in cases.items()} == {
        "no_ladder": ("blocked", "no_ladder"),
        "no_first_party_host": ("blocked", "no_first_party_host"),
        "host_unclassed_lab": ("blocked", "host_unclassed"),
        "to_search": ("to_search", None),
        "to_read": ("to_read", None),
        "host_unclassed_address": ("blocked", "host_unclassed"),
        "resting": ("resting", None),
    }


def test_the_names_are_pinned():
    assert STATES == ("to_search", "to_read", "filed", "conflict", "found_by_one",
                      "withdrawn", "resting", "blocked")
    assert BLOCKED == ("no_first_party_host", "host_unclassed", "no_ladder", "login",
                       "convention_missing", "earlier_verdict")


def test_a_not_disclosed_row_with_no_search_record_is_to_search():
    got = placed(item("not_disclosed"))
    assert (got.state, got.missing) == ("to_search", ("model_page",))


def test_a_search_older_than_90_days_makes_the_item_to_search_again():
    old = [registered(day="2026-09-01"), done(day="2026-09-01")]
    assert placed(lines=old).state == "to_search"
    fresh = [registered(day="2026-12-01"), done(day="2026-10-20")]
    assert placed(lines=fresh).state == "resting"


def test_a_started_search_alone_leaves_the_rung_missing():
    assert placed(lines=[registered(), started()]).missing == ("model_page",)
    assert placed(lines=[registered(), started(), failed()]).state == "to_search"


def test_place_never_returns_a_state_outside_the_set():
    lines_set = ([], [registered()], [registered(), done()],
                 [registered(), done(addrs=[entry("known")])],
                 [registered(), done(addrs=[OTHER_SKIP])])
    for row in ROWS:
        for locs in ((), (DOCS,), (OTHER,)):
            for cfg in (config(), config(searched=False), config(ladder=())):
                for lines in lines_set:
                    got = placed(item(row), cfg=cfg, locs=locs, lines=lines)
                    assert got.state in STATES
                    assert (got.reason in BLOCKED) == (got.state == "blocked")
                    assert (got.reason is None) == (got.state != "blocked")


def test_rule_1_wins_over_a_lab_with_no_location():
    got = placed(cfg=config(searched=False), locs=())
    assert (got.state, got.reason) == ("blocked", "no_ladder")


def test_a_facet_with_no_config_entry_and_an_empty_ladder_are_blocked_no_ladder():
    assert placed(item(facet="feature.unknown")).reason == "no_ladder"
    got = placed(cfg=config(ladder=()))
    assert (got.state, got.reason, got.missing) == ("blocked", "no_ladder", ())


def test_rule_2_wins_over_rule_2b_and_rule_3():
    got = placed(locs=(), lines=[])
    assert (got.state, got.reason) == ("blocked", "no_first_party_host")


def test_a_lab_with_locations_none_on_a_classed_host_is_blocked_before_any_search():
    got = placed(locs=(OTHER,))
    assert (got.state, got.reason, got.missing) == ("blocked", "host_unclassed", ())
    assert placed(locs=(OTHER, DOCS)).state == "to_search"


def test_missing_holds_the_uncovered_rungs_in_the_ladders_order():
    cfg = config(ladder=("model_page", "blog_post"))
    got = placed(cfg=cfg)
    assert got.missing == ("model_page", "blog_post")
    got = placed(cfg=cfg, lines=[registered(), done("model_page")])
    assert got.missing == ("blog_post",)
    cfg = config(ladder=("blog_post", "model_page"))
    assert placed(cfg=cfg).missing == ("blog_post", "model_page")


def test_missing_is_empty_outside_to_search():
    got = placed(lines=[registered(), done(addrs=[entry("candidate")])])
    assert (got.state, got.missing) == ("to_read", ())


def test_the_discovery_step_never_makes_an_item_to_search():
    assert placed(lines=[registered(), done()]).state == "resting"


def test_a_covered_rung_is_not_missing_but_an_uncovered_one_wins_over_to_read():
    cfg = config(ladder=("model_page", "blog_post"))
    lines = [registered([entry("known")]), done("model_page")]
    got = placed(cfg=cfg, lines=lines)
    assert (got.state, got.missing) == ("to_search", ("blog_post",))


def test_an_address_on_the_registered_line_makes_the_item_to_read():
    got = placed(lines=[registered([entry("known")]), done()])
    assert got.state == "to_read"


def test_an_address_of_the_discovery_step_makes_the_item_to_read():
    lines = [registered(), done(), done("discovery", [entry("candidate")], search="s2")]
    assert placed(lines=lines).state == "to_read"


def test_rule_4_reads_the_decision_not_the_reason():
    lines = [registered(), done(addrs=[entry("candidate", "new_host")])]
    assert placed(lines=lines).state == "to_read"


def test_a_candidate_beside_an_unclassed_skip_is_to_read():
    lines = [registered(), done(addrs=[OTHER_SKIP, entry("candidate")])]
    assert placed(lines=lines).state == "to_read"


UNCLASSED_KNOWN = {"address": "https://blog.acme.example/widget", "host": "blog.acme.example",
                   "classed": False, "decision": "known", "reason": None,
                   "source_id": "src-acme-blog"}


def test_a_known_address_on_an_unclassed_host_alone_blocks_the_item():
    for lines in ([registered([UNCLASSED_KNOWN]), done()],
                  [registered(), done(addrs=[UNCLASSED_KNOWN])]):
        got = placed(locs=(DOCS, OTHER), lines=lines)
        assert (got.state, got.reason) == ("blocked", "host_unclassed")


def test_a_classed_address_beside_an_unclassed_known_one_is_to_read():
    for lines in ([registered([UNCLASSED_KNOWN, entry("known")]), done()],
                  [registered([UNCLASSED_KNOWN]), done(addrs=[entry("candidate")])]):
        assert placed(locs=(DOCS, OTHER), lines=lines).state == "to_read"


def test_a_known_address_written_unclassed_on_a_host_classed_today_is_to_read():
    today = CLASSED | {"blog.acme.example"}
    for lines in ([registered([UNCLASSED_KNOWN]), done()],
                  [registered(), done(addrs=[UNCLASSED_KNOWN])]):
        assert placed(locs=(DOCS, OTHER), classified=today, lines=lines).state == "to_read"


def test_an_address_written_classed_on_a_host_not_classed_today_does_not_open_the_item():
    """The lab keeps a classed location (other.acme.example); the address's host lost its
    class after its line was written."""
    today = frozenset({"other.acme.example"})
    for lines in ([registered([entry("known")]), done()],
                  [registered(), done(addrs=[entry("known")])]):
        got = placed(locs=(DOCS, OTHER), classified=today, lines=lines)
        assert (got.state, got.reason) == ("blocked", "host_unclassed")
    got = placed(locs=(DOCS, OTHER), classified=today,
                 lines=[registered(), done(addrs=[entry("candidate")])])
    assert (got.state, got.reason) == ("blocked", "host_unclassed")


def test_a_search_that_skipped_a_host_since_classed_no_longer_stands():
    lines = [registered(), done(addrs=[OTHER_SKIP])]
    assert stands(lines, MODEL, "model_page", classified=CLASSED, today=TODAY)
    for today_classes in (NOW_CLASSED, CLASSED | {"acme.example"}):  # itself, or a parent domain
        assert not stands(lines, MODEL, "model_page", classified=today_classes, today=TODAY)
    assert not stands([registered()], MODEL, "model_page", classified=CLASSED, today=TODAY)


def test_an_item_blocked_by_a_skipped_address_is_searched_again_once_its_host_is_classed():
    lines = [registered(), done(addrs=[OTHER_SKIP])]
    got = placed(locs=(DOCS, OTHER), lines=lines)
    assert (got.state, got.reason) == ("blocked", "host_unclassed")
    got = placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines)
    assert (got.state, got.missing) == ("to_search", ("model_page",))


def test_the_new_search_stands_and_opens_the_item():
    found = entry("candidate", address="https://other.acme.example/w", host="other.acme.example")
    lines = [registered(), done(addrs=[OTHER_SKIP]),
             done(addrs=[found], day="2026-12-05", search="s2")]
    assert stands(lines, MODEL, "model_page", classified=NOW_CLASSED, today=TODAY)
    assert placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines).state == "to_read"


def test_a_failed_new_search_leaves_the_rung_to_search():
    lines = [registered(), done(addrs=[OTHER_SKIP]), started(day="2026-12-05", search="s2"),
             failed(day="2026-12-05", search="s2")]
    assert placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines).state == "to_search"


def test_a_skip_in_the_discovery_search_keeps_the_item_blocked_until_that_search_is_made():
    lines = [registered(), done(), done("discovery", [OTHER_SKIP], search="s2")]
    got = placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines)
    assert (got.state, got.reason, got.missing) == ("blocked", "host_unclassed", ())


def test_no_other_address_on_a_host_classed_today_makes_a_search_not_stand():
    """Only an address skipped as ``host_unclassed`` does. Every other verdict on that host,
    whatever ``classed`` flag it was written with, leaves the search standing and no rung to
    search."""
    there = {"address": "https://other.acme.example/w", "host": "other.acme.example"}
    kept = [[], [entry("candidate", **there)], [entry("known", **there)],
            [{**entry("candidate", **there), "classed": False}],
            [{**entry("known", **there), "classed": False}],
            *([entry("skipped", reason, **there)] for reason in
              ("excluded_source", "new_host", "not_lab_authored", "over_rung_limit"))]
    for addrs in kept:
        lines = [registered(), done(addrs=addrs)]
        assert stands(lines, MODEL, "model_page", classified=NOW_CLASSED, today=TODAY)
        assert placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines).missing == ()


def test_only_the_newest_line_of_the_search_itself_decides_whether_it_stands():
    """The skip on a host classed today leaves this rung's search standing when it is held by
    an older line of the rung, by another rung's line, by another model's line, or by the
    ``registered`` line (which a run writes with ``known`` entries only)."""
    for lines in ([registered(), done(addrs=[OTHER_SKIP], day="2026-11-20"), done(search="s2")],
                  [registered(), done(), done("blog_post", [OTHER_SKIP], search="s2")],
                  [registered(), done(), done("discovery", [OTHER_SKIP], search="s2")],
                  [registered(), done(), done(addrs=[OTHER_SKIP], model="acme/other-1b")],
                  [registered([OTHER_SKIP]), done()]):
        assert stands(lines, MODEL, "model_page", classified=NOW_CLASSED, today=TODAY)
        assert placed(locs=(DOCS, OTHER), classified=NOW_CLASSED, lines=lines).missing == ()


def test_other_skips_alone_leave_the_item_resting():
    for reason in ("excluded_source", "new_host", "not_lab_authored", "over_rung_limit"):
        lines = [registered(), done(addrs=[entry("skipped", reason)])]
        assert placed(lines=lines).state == "resting"


def test_an_address_of_another_model_does_not_count():
    lines = [registered(), done(), done(addrs=[entry("known")], model="acme/other-1b")]
    assert placed(lines=lines).state == "resting"


def test_the_row_does_not_change_the_state():
    lines = [registered(), done(addrs=[entry("known")])]
    states = {row: placed(item(row, reason="why" if row == "rejected" else None),
                          lines=lines).state for row in ROWS}
    assert set(states.values()) == {"to_read"}


def test_place_is_pure():
    lines = [registered([entry("known")]), done(addrs=[entry()])]
    before = copy.deepcopy(lines)
    first = placed(lines=lines)
    assert placed(lines=lines) == first
    assert lines == before
    assert isinstance(first, Placed)
