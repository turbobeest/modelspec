"""MODEL-645: the fill loop's search record, one append-only JSON-lines file.

Every id, host and address is invented, under ``.example``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import MappingProxyType

import pytest

from scripts.fill_loop import record
from scripts.fill_loop.record import (
    FAILURES,
    FILE,
    STEPS,
    STOPS,
    RecordError,
    addresses,
    append,
    charged_in_month,
    covered,
    plain_address,
    read,
)
from scripts.fill_loop.states import STATES

ROOT = Path(__file__).resolve().parents[1]
AT = "2026-12-01T10:00:00Z"
TODAY = date(2026, 12, 9)


def entry(address="https://docs.acme.example/widget", **over):
    out = {"address": address, "host": "docs.acme.example", "classed": True,
           "decision": "candidate", "reason": None, "source_id": None}
    out.update(over)
    return out


def base(step, at=AT, run="r1"):
    return {"schema": 1, "step": step, "at": at, "run": run}


def registered(model="acme/widget-7b", at=AT, addrs=None):
    return {**base("registered", at), "model": model,
            "addresses": [entry()] if addrs is None else addrs}


def started(search="s1", rung="context", at=AT, charged=2, model="acme/widget-7b"):
    return {**base("search_started", at), "search": search, "model": model, "rung": rung,
            "query": 'acme "widget 7b" context window', "charged": charged}


def done(search="s1", rung="context", at=AT, credits=2, addrs=None, model="acme/widget-7b"):
    return {**base("search_done", at), "search": search, "model": model, "rung": rung,
            "addresses": [entry()] if addrs is None else addrs, "dropped": 0,
            "credits": credits}


def failed(search="s1", rung="context", failure="timeout", at=AT, credits=None):
    return {**base("search_failed", at), "search": search, "model": "acme/widget-7b",
            "rung": rung, "failure": failure, "credits": credits}


def run_line(**over):
    out = {**base("run"), "balance_before": 900, "balance_after": 896, "charged": 4,
           "searches": 2, "stopped": None, "items": {"to_read": 1, "to_search": 3}}
    out.update(over)
    return out


def test_append_then_read_round_trips_each_step(tmp_path):
    lines = [registered(), started(), done(), failed(), run_line(),
             run_line(balance_after=None, stopped="time")]
    for line in lines:
        append(tmp_path, line)
    assert read(tmp_path) == tuple(lines)
    assert {line["step"] for line in lines} == set(STEPS)
    raw = (tmp_path / FILE).read_bytes()
    assert raw.endswith(b"\n") and raw.count(b"\n") == len(lines)
    assert FAILURES == ("missing", "timeout", "exit", "output")
    assert STOPS == ("credits_run", "credits_month", "balance_floor", "time", "search_failed",
                     "error")


def test_read_of_an_absent_file_is_empty(tmp_path):
    assert read(tmp_path) == ()


@pytest.mark.parametrize("key", ["title", "description", "markdown", "url"])
def test_append_refuses_a_key_outside_the_shape(tmp_path, key):
    with pytest.raises(RecordError) as err:
        append(tmp_path, {**done(), key: "Result Text"})
    assert "Result Text" not in str(err.value)
    bad_entry = entry()
    bad_entry[key] = "Result Text"
    with pytest.raises(RecordError):
        append(tmp_path, done(addrs=[bad_entry]))
    assert not (tmp_path / FILE).exists()


def test_append_refuses_a_missing_key(tmp_path):
    line = done()
    del line["dropped"]
    with pytest.raises(RecordError, match="dropped"):
        append(tmp_path, line)
    bad = entry()
    del bad["source_id"]
    with pytest.raises(RecordError):
        append(tmp_path, done(addrs=[bad]))


@pytest.mark.parametrize("line", [
    {**done(), "schema": 2},
    {**done(), "schema": True},
    {**done(), "step": "found"},
    {**done(), "at": "2026-12-01 10:00:00"},
    {**done(), "at": "2026-12-01T10:00:00+00:00"},
    {**done(), "at": "2026-13-01T10:00:00Z"},
    {**done(), "at": "2026-02-30T10:00:00Z"},
    {**done(), "at": "2026-12-01T24:00:00Z"},
    {**done(), "at": "２０２６-12-01T10:00:00Z"},
    {**done(), "run": "r\x85x"},
    {**done(), "model": "a\x80b"},
    {**started(), "query": "a\x9fb"},
    {**done(addrs=[entry(source_id="a\x90b")])},
    {**done(), "run": 7},
    {**done(), "search": ""},
    {**done(), "model": "has space"},
    {**done(), "rung": "bad\nrung"},
    {**done(), "credits": -1},
    {**done(), "credits": 2.0},
    {**done(), "credits": True},
    {**done(), "dropped": "3"},
    {**done(), "addresses": "https://docs.acme.example/"},
    {**started(), "query": ""},
    {**started(), "query": "two\nlines"},
    {**started(), "query": "x" * 501},
    {**started(), "charged": None},
    {**failed(), "failure": "boom"},
    {**run_line(), "stopped": "tired"},
    {**run_line(), "balance_before": None},
    {**run_line(), "balance_after": -1},
    {**run_line(), "items": {"to_read": -1}},
    {**run_line(), "items": {"to_read": "1"}},
    {**run_line(), "items": [1]},
    {**run_line(), "items": {"two words": 1}},
    {**run_line(), "searches": 1.5},
    {**run_line(), "items": {"invented_state": 1}},
    {**run_line(), "items": MappingProxyType({"to_read": 1})},
    done(addrs=[MappingProxyType(entry())]),
])
def test_append_checks_every_value_type(tmp_path, line):
    with pytest.raises(RecordError):
        append(tmp_path, line)
    assert not (tmp_path / FILE).exists()


@pytest.mark.parametrize("over", [
    {"address": "ftp://docs.acme.example/x"},
    {"address": "https://localhost/x"},
    {"address": "https://docs.acme.example/has space"},
    {"host": "Docs.Acme.Example"},
    {"host": "has space.example"},
    {"host": "h" * 254},
    {"classed": "yes"},
    {"classed": 1},
    {"decision": "found"},
    {"reason": "tired"},
    {"reason": 3},
    {"source_id": "has space"},
    {"source_id": "x\x00y"},
    {"source_id": "s" * 201},
    {"source_id": 5},
    {"reason": "new_host"},
    {"decision": "known", "reason": "new_host", "source_id": "acme-docs"},
    {"decision": "skipped"},
])
def test_append_checks_each_address_entry_field(tmp_path, over):
    with pytest.raises(RecordError):
        append(tmp_path, done(addrs=[entry(), entry(**over)]))
    assert not (tmp_path / FILE).exists()


def test_an_empty_host_and_known_reasons_are_accepted(tmp_path):
    append(tmp_path, done(addrs=[
        entry(host="", classed=False, decision="skipped", reason="new_host"),
        entry(decision="known", source_id="acme-docs"),
    ]))
    assert len(read(tmp_path)) == 1


def test_an_error_never_quotes_the_refused_value(tmp_path):
    secret = "Secret Title Text"
    with pytest.raises(RecordError) as err:
        append(tmp_path, done(addrs=[entry(), entry(), entry(host=secret)]))
    message = str(err.value)
    assert secret not in message
    assert message == "search_done: addresses[2].host is not a host"
    with pytest.raises(RecordError) as err:
        append(tmp_path, done(addrs=[entry(address=f"https://x.example/{secret}")]))
    assert secret not in str(err.value) and "x.example" not in str(err.value)


def test_plain_address_rule():
    assert plain_address("https://docs.acme.example/a?b=c#d")
    assert plain_address("http://docs.acme.example")
    assert plain_address("https://docs.acme.example.:8443/x")
    assert plain_address("https://docs.acme.example:65535/")
    assert plain_address("https://docs.acme.example/a@b")
    assert plain_address("https://" + "a" * (253 - len(".example")) + ".example/")
    for bad in ["", "https://docs.acme.example/" + "a" * 2000,
                "https://" + "a" * (254 - len(".example")) + ".example/",
                "https://" + "a" * 1980 + ".example/", "https://docs.acme.example/a b",
                "https://docs.acme.example/\x00", "https://docs.acme.example/\\x",
                "https://docs.acme.example/é", 'https://docs.acme.example/"', "ftp://a.example/",
                "https://localhost/", "https://user@docs.acme.example/",
                "https://user:pw@docs.acme.example/", "https://docs.acme.example@evil.example/",
                "https://./", "https://a..b/", "https://.a.example/", "https://example/",
                "https://docs.acme.example:0/", "https://docs.acme.example:65536/",
                "https://docs.acme.example:abc/", "https://docs.acme.example:/",
                "https://docs.acme.example:", "http://docs.acme.example.:/x",
                "javascript:alert(1)", "//docs.acme.example/",
                None, 5, b"https://docs.acme.example/", ["https://docs.acme.example/"]]:
        assert plain_address(bad) is False


ESCAPED_FRAGMENTS = ["https://docs.acme.example/a%23b", "https://docs.acme.example/a%2523b",
                     "https://docs.acme.example/a%23:~:text=b",
                     "https://docs.acme.example/a:~:text=b",
                     "https://docs.acme.example/a#:~:text=b",
                     "https://docs.acme.example/a%3A~%3Atext=b",
                     "https://docs.acme.example/a%3a%7E%3atext=b",
                     "https://docs.acme.example/a?q=%253A%257E%253Ab"]


@pytest.mark.parametrize("address", ESCAPED_FRAGMENTS)
def test_an_escaped_fragment_or_a_fragment_directive_is_not_a_plain_address(address):
    assert plain_address(address) is False


@pytest.mark.parametrize("address", ESCAPED_FRAGMENTS)
def test_the_record_refuses_a_line_holding_an_escaped_fragment(tmp_path, address):
    with pytest.raises(RecordError) as err:
        append(tmp_path, done(addrs=[entry(address=address)]))
    assert "text=b" not in str(err.value) and "%23" not in str(err.value)
    assert not (tmp_path / FILE).exists()
    (tmp_path / "verification").mkdir(exist_ok=True)
    (tmp_path / FILE).write_text(json.dumps(done(addrs=[entry(address=address)])) + "\n")
    with pytest.raises(RecordError, match=r"line 1\b"):
        read(tmp_path)


def test_a_query_string_stays_in_a_plain_address():
    assert plain_address("https://docs.acme.example/a?version=2&lang=en%20us")


# Hosts a search result may carry: the record's host rule refuses the first group.
REFUSED_HOSTS = ["a_b.example", "a~b.example", "a%41.example", "a!b.example", "a(b.example",
                 "a$b.example", "a'b.example", "a*b.example", "a+b.example", "a,b.example",
                 "a;b.example", "a=b.example", "a&b.example", "[2001:db8::192.0.2.7]",
                 "[2001:db8::1]"]
ACCEPTED_HOSTS = ["Docs.Acme.EXAMPLE", "docs.acme.example.", "docs.acme.example:8443",
                  "192.0.2.7", "xn--bcher-kva.example", "a-b.example"]


@pytest.mark.parametrize("host", REFUSED_HOSTS)
def test_plain_address_refuses_a_host_the_record_would_refuse(host):
    assert plain_address(f"https://{host}/widget-7b") is False


def test_every_plain_address_has_a_host_the_record_accepts(tmp_path):
    """The invariant: for each address ``plain_address`` accepts, the host ``hosts.judge``
    reports for it passes the record's host check, so a ``search_done`` can be written."""
    from decision.excluded import excluded_sources
    from scripts.fill_loop.config import Config
    from scripts.fill_loop.hosts import judge

    config = Config(rungs={}, discovery="", facts={}, shared_hosts={},
                    never_paths=())
    accepted = []
    for host in REFUSED_HOSTS + ACCEPTED_HOSTS:
        for address in (f"https://{host}/widget-7b", f"http://{host}", f"https://{host}/a?b#c"):
            if not plain_address(address):
                continue
            accepted.append(host)
            (verdict,) = judge([address], locs=(), sources={}, classified=frozenset(),
                               config=config, guard=excluded_sources())
            append(tmp_path, done(addrs=[{"address": verdict.address, "host": verdict.host,
                                          "classed": verdict.classed,
                                          "decision": verdict.decision,
                                          "reason": verdict.reason,
                                          "source_id": verdict.source_id}]))
    assert set(accepted) == set(ACCEPTED_HOSTS)


def test_the_file_and_its_parent_are_created_on_the_first_append(tmp_path):
    data = tmp_path / "data"
    append(data, started())
    assert (data / FILE).is_file()


def test_a_started_search_with_no_end_is_charged_and_not_covered(tmp_path):
    append(tmp_path, started(search="s9", charged=2))
    lines = read(tmp_path)
    assert charged_in_month(lines, "2026-12") == 2
    assert covered(lines, "acme/widget-7b", "context", today=TODAY) is False
    assert addresses(lines, "acme/widget-7b", ["context"], today=TODAY) == ()


def test_a_failed_search_does_not_cover_but_stays_charged():
    lines = (started(), failed())
    assert covered(lines, "acme/widget-7b", "context", today=TODAY) is False
    assert charged_in_month(lines, "2026-12") == 2


def test_the_larger_of_charged_and_credits_counts():
    assert charged_in_month((started(charged=2), done(credits=5)), "2026-12") == 5
    assert charged_in_month((started(charged=6), done(credits=1)), "2026-12") == 6
    assert charged_in_month((started(search="a"), done(search="b", credits=9)),
                            "2026-12") == 2
    assert charged_in_month((started(search="a"), started(search="b"), done(search="a")),
                            "2026-12") == 4


def test_a_failed_search_that_reported_more_counts_what_it_reported():
    assert charged_in_month((started(charged=2), failed(credits=7)), "2026-12") == 7
    assert charged_in_month((started(charged=6), failed(credits=1)), "2026-12") == 6
    assert charged_in_month((started(charged=2), failed(credits=None)), "2026-12") == 2
    assert charged_in_month((started(charged=2), done(credits=3), failed(credits=7)),
                            "2026-12") == 7
    other_run = {**failed(credits=9), "run": "r-other"}
    assert charged_in_month((started(charged=2), other_run), "2026-12") == 2


@pytest.mark.parametrize("credits", [0, 7, None])
def test_a_failed_line_holds_its_reported_credits_or_null(tmp_path, credits):
    append(tmp_path, failed(credits=credits))
    assert read(tmp_path)[0]["credits"] == credits


def test_a_failed_line_without_credits_is_refused(tmp_path):
    line = failed()
    del line["credits"]
    with pytest.raises(RecordError, match="search_failed: credits is missing"):
        append(tmp_path, line)


@pytest.mark.parametrize("credits", ["2", -1, True, 2.5, [2]])
def test_a_failed_lines_credits_of_the_wrong_type_is_refused(tmp_path, credits):
    with pytest.raises(RecordError, match="search_failed: credits"):
        append(tmp_path, failed(credits=credits))


def test_a_run_line_may_say_it_ended_in_an_error(tmp_path):
    line = {**base("run"), "balance_before": 900, "balance_after": None, "charged": 2,
            "searches": 1, "stopped": "error", "items": {"to_search": 1}}
    append(tmp_path, line)
    assert read(tmp_path)[0]["stopped"] == "error"


def test_reported_is_the_largest_closing_credits_of_each_search():
    lines = (started(), done(credits=5), failed(credits=7), failed(search="s2", credits=None),
             {**done(credits=3), "run": "r-other"}, done(search="s3", credits=0))
    assert record.reported(lines) == {("r1", "s1"): 7, ("r-other", "s1"): 3, ("r1", "s3"): 0}


def test_the_month_counts_by_reported(monkeypatch):
    monkeypatch.setattr(record, "reported", lambda lines: {("r1", "s1"): 11})
    assert charged_in_month((started(),), "2026-12") == 11


def test_a_line_that_appears_twice_counts_twice():
    assert charged_in_month((started(), started()), "2026-12") == 4


def test_the_month_is_the_started_lines_utc_month():
    last = started(search="a", at="2026-11-30T23:59:59Z")
    first = started(search="b", at="2026-12-01T00:00:00Z")
    done_late = done(search="a", at="2026-12-01T00:00:05Z", credits=7)
    lines = (last, first, done_late)
    assert charged_in_month(lines, "2026-11") == 7
    assert charged_in_month(lines, "2026-12") == 2
    assert charged_in_month(lines, "2027-01") == 0


def test_a_search_older_than_90_days_does_not_cover():
    on_the_line = done(at="2026-09-10T00:00:00Z")  # 90 days before the 9th of December
    too_old = done(at="2026-09-09T23:59:59Z")
    assert covered((on_the_line,), "acme/widget-7b", "context", today=TODAY) is True
    assert covered((too_old,), "acme/widget-7b", "context", today=TODAY) is False
    assert addresses((too_old,), "acme/widget-7b", ["context"], today=TODAY) == ()


def test_covered_is_for_the_model_and_the_rung():
    lines = (done(),)
    assert covered(lines, "acme/widget-7b", "context", today=TODAY)
    assert not covered(lines, "acme/other-1b", "context", today=TODAY)
    assert not covered(lines, "acme/widget-7b", "price", today=TODAY)


def test_the_rung_registered_looks_for_the_registered_line():
    assert covered((registered(),), "acme/widget-7b", "registered", today=TODAY)
    assert not covered((registered(),), "acme/other-1b", "registered", today=TODAY)
    assert not covered((done(),), "acme/widget-7b", "registered", today=TODAY)


def test_addresses_take_the_newest_line_for_each_rung_only():
    old = done(search="a", at="2026-11-01T00:00:00Z",
               addrs=[entry("https://docs.acme.example/old")])
    new = done(search="b", at="2026-12-02T00:00:00Z",
               addrs=[entry("https://docs.acme.example/new")])
    price = done(search="c", rung="price", at="2026-11-05T00:00:00Z",
                 addrs=[entry("https://docs.acme.example/price")])
    reg = registered(addrs=[entry("https://docs.acme.example/reg")])
    other = done(search="d", model="acme/other-1b", addrs=[entry("https://x.example/o")])
    found = addresses((old, new, price, reg, other), "acme/widget-7b",
                      ["context", "price"], today=TODAY)
    assert sorted(item["address"] for item in found) == [
        "https://docs.acme.example/new", "https://docs.acme.example/price",
        "https://docs.acme.example/reg"]
    only = addresses((old, new, price, reg), "acme/widget-7b", ["context"], today=TODAY)
    assert sorted(item["address"] for item in only) == [
        "https://docs.acme.example/new", "https://docs.acme.example/reg"]


def test_the_newest_is_chosen_by_at_then_by_position_not_by_file_order():
    a = done(search="a", at="2026-12-03T00:00:00Z", addrs=[entry("https://docs.acme.example/a")])
    b = done(search="b", at="2026-12-02T00:00:00Z", addrs=[entry("https://docs.acme.example/b")])
    # a merged file may hold the newer line first
    found = addresses((a, b), "acme/widget-7b", ["context"], today=TODAY)
    assert [item["address"] for item in found] == ["https://docs.acme.example/a"]
    c = done(search="c", at="2026-12-03T00:00:00Z", addrs=[entry("https://docs.acme.example/c")])
    found = addresses((a, c), "acme/widget-7b", ["context"], today=TODAY)
    assert [item["address"] for item in found] == ["https://docs.acme.example/c"]


def test_a_torn_last_line_raises_with_its_number(tmp_path):
    append(tmp_path, started())
    append(tmp_path, done())
    path = tmp_path / FILE
    path.write_bytes(path.read_bytes() + b'{"schema": 1, "step": "run", "at": "2026')
    with pytest.raises(RecordError, match=r"line 3\b") as err:
        read(tmp_path)
    assert "schema" not in str(err.value)


def test_an_unfinished_but_valid_last_line_still_raises(tmp_path):
    append(tmp_path, started())
    path = tmp_path / FILE
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    with pytest.raises(RecordError, match=r"line 1\b"):
        read(tmp_path)


def test_append_will_not_glue_onto_a_torn_line(tmp_path):
    append(tmp_path, started())
    path = tmp_path / FILE
    path.write_bytes(path.read_bytes() + b'{"torn')
    before = path.read_bytes()
    with pytest.raises(RecordError):
        append(tmp_path, done())
    assert path.read_bytes() == before


@pytest.mark.parametrize("content, number", [
    (b"\n", 1),
    (b"\n\n", 1),
    (b"[1, 2]\n", 1),
    (b"3\n", 1),
    (b"null\n", 1),
    (b"not json\n", 1),
    (b'{"step": "found"}\n', 1),
    (b"\xff\xfe\n", 1),
])
def test_read_refuses_a_line_that_is_not_a_record(tmp_path, content, number):
    (tmp_path / "verification").mkdir()
    (tmp_path / FILE).write_bytes(content)
    with pytest.raises(RecordError, match=rf"line {number}\b"):
        read(tmp_path)


def test_a_blank_line_in_the_middle_raises_with_its_number(tmp_path):
    append(tmp_path, started())
    path = tmp_path / FILE
    path.write_bytes(path.read_bytes() + b"\n")
    append_raw = json.dumps(done(), sort_keys=True).encode() + b"\n"
    path.write_bytes(path.read_bytes() + append_raw)
    with pytest.raises(RecordError, match=r"line 2\b"):
        read(tmp_path)


def test_read_refuses_a_line_append_would_have_refused(tmp_path):
    (tmp_path / "verification").mkdir()
    bad = {**done(), "title": "Result Text"}
    good = json.dumps(started(), sort_keys=True)
    (tmp_path / FILE).write_text(good + "\n" + json.dumps(bad) + "\n")
    with pytest.raises(RecordError, match=r"line 2\b") as err:
        read(tmp_path)
    assert "Result Text" not in str(err.value)
    wrong_type = {**done(), "credits": "2"}
    (tmp_path / FILE).write_text(json.dumps(wrong_type) + "\n")
    with pytest.raises(RecordError, match=r"line 1\b"):
        read(tmp_path)


def _repeated_key_lines() -> list[str]:
    top = json.dumps(started())[:-1] + ', "query": "acme widget"}'
    nested = json.dumps(done()).replace(
        '"address": "https://docs.acme.example/widget"',
        '"address": "Result Text words", "address": "https://docs.acme.example/widget"')
    return [top, nested]


@pytest.mark.parametrize("text", _repeated_key_lines(), ids=["top-level", "address-entry"])
def test_read_refuses_a_repeated_key(tmp_path, text):
    (tmp_path / "verification").mkdir()
    (tmp_path / FILE).write_text(json.dumps(started()) + "\n" + text + "\n")
    with pytest.raises(RecordError, match=r"line 2: a key is repeated") as err:
        read(tmp_path)
    assert "Result Text" not in str(err.value) and "acme widget" not in str(err.value)


def test_read_refuses_a_deeply_nested_line(tmp_path):
    (tmp_path / "verification").mkdir()
    (tmp_path / FILE).write_bytes(b'{"step": ' + b"[" * 100000 + b"\n")
    with pytest.raises(RecordError, match=r"line 1\b"):
        read(tmp_path)


def test_an_empty_file_reads_as_empty(tmp_path):
    (tmp_path / "verification").mkdir()
    (tmp_path / FILE).write_bytes(b"")
    assert read(tmp_path) == ()


def test_two_appends_from_two_processes_keep_both_lines(tmp_path):
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.fill_loop.record import append\n"
        "who = sys.argv[2]\n"
        "for n in range(25):\n"
        "    append(Path(sys.argv[1]), {'schema': 1, 'step': 'search_failed',\n"
        "        'at': '2026-12-01T10:00:00Z', 'run': who, 'search': f'{who}-{n}',\n"
        "        'model': 'acme/widget-7b', 'rung': 'context', 'failure': 'exit',\n"
        "        'credits': None})\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), who], env=env,
                              cwd=ROOT) for who in ("a", "b", "c")]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0]
    lines = read(tmp_path)
    assert len(lines) == 75
    assert {line["search"] for line in lines} == {f"{w}-{n}" for w in "abc" for n in range(25)}


def test_a_second_writer_waits_while_the_first_holds_the_lock(tmp_path):
    from decision.log_segments import log_lock

    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.fill_loop.record import append\n"
        "print('ready', flush=True)\n"
        "append(Path(sys.argv[1]), {'schema': 1, 'step': 'search_failed',\n"
        "    'at': '2026-12-01T10:00:00Z', 'run': 'b', 'search': 'b-1',\n"
        "    'model': 'acme/widget-7b', 'rung': 'context', 'failure': 'exit',\n"
        "    'credits': None})\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    path = tmp_path / FILE
    with log_lock(path):
        second = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], env=env,
                                  cwd=ROOT, stdout=subprocess.PIPE)
        try:
            assert second.stdout.readline() == b"ready\n"
            with pytest.raises(subprocess.TimeoutExpired):
                second.wait(timeout=1.5)
            assert not path.exists() or path.read_bytes() == b""
        except BaseException:
            second.kill()
            raise
    assert second.wait(timeout=60) == 0
    second.stdout.close()
    assert [line["search"] for line in read(tmp_path)] == ["b-1"]


def test_the_record_is_fsynced_before_its_lock_is_released(tmp_path, monkeypatch):
    import fcntl

    synced = []
    real = os.fsync

    def spy(fd):
        probe = os.open(tmp_path / "verification", os.O_RDONLY)
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = False
        except BlockingIOError:
            held = True
        finally:
            os.close(probe)
        synced.append((os.readlink(f"/proc/self/fd/{fd}"), held))
        real(fd)

    monkeypatch.setattr(record.os, "fsync", spy)
    append(tmp_path, started())
    assert synced == [(str((tmp_path / FILE).resolve()), True)]


def test_the_record_is_a_log_under_the_append_only_guard():
    from scripts.append_only_guard import is_log

    assert is_log(FILE)


def test_the_module_names_no_text_key():
    banned = {"found", "quote", "quotes", "quoted", "quoted_text", "excerpt", "excerpts",
              "snippet", "snippets", "page_text", "text", "evidence", "context", "diff", "url",
              "path", "name", "page", "title", "description"}
    shapes = record._SHAPES
    keys = {key for shape in shapes.values() for key in shape} | set(record._ADDRESS_KEYS)
    assert not keys & banned


@pytest.mark.parametrize("month", ["", "2026", "2026-12-01", "2026-13", "2026-00", "26-12",
                                   "２０２６-12", "2026-1", None, 202612])
def test_charged_in_month_refuses_a_month_that_is_not_one(month):
    with pytest.raises(ValueError):
        charged_in_month((started(),), month)


def test_addresses_refuses_a_rung_name_in_place_of_a_collection():
    with pytest.raises(TypeError):
        addresses((done(),), "acme/widget-7b", "context", today=TODAY)


def test_an_end_belongs_to_the_start_of_its_own_run():
    jan = started(search="s1", at="2026-01-05T00:00:00Z")
    jan["run"] = "r-jan"
    jan_end = {**done(search="s1", at="2026-01-05T00:01:00Z", credits=9), "run": "r-jan"}
    dec = started(search="s1", at="2026-12-05T00:00:00Z")
    dec["run"] = "r-dec"
    lines = (jan, jan_end, dec)
    assert charged_in_month(lines, "2026-01") == 9
    assert charged_in_month(lines, "2026-12") == 2


def test_a_line_given_as_a_mapping_that_is_not_a_dict_is_written(tmp_path):
    append(tmp_path, MappingProxyType(started()))
    assert read(tmp_path) == (started(),)


@pytest.mark.parametrize("wrap", [b"%s\r", b" %s", b"%s ", b"\t%s"],
                         ids=["crlf", "leading-space", "trailing-space", "leading-tab"])
def test_read_refuses_a_line_with_anything_around_its_object(tmp_path, wrap):
    good = json.dumps(started(), sort_keys=True).encode()
    (tmp_path / "verification").mkdir()
    (tmp_path / FILE).write_bytes(good + b"\n" + wrap % good + b"\n")
    with pytest.raises(RecordError, match=r"line 2\b"):
        read(tmp_path)


def test_a_short_write_leaves_its_bytes_and_the_record_refusing(tmp_path, monkeypatch):
    append(tmp_path, started())
    before = (tmp_path / FILE).read_bytes()
    real = os.write
    monkeypatch.setattr(record.os, "write", lambda fd, payload: real(fd, payload[:10]))
    with pytest.raises(OSError):
        append(tmp_path, done())
    monkeypatch.undo()
    raw = (tmp_path / FILE).read_bytes()
    assert raw.startswith(before) and len(raw) == len(before) + 10
    with pytest.raises(RecordError):
        append(tmp_path, done())
    with pytest.raises(RecordError, match=r"line 2\b"):
        read(tmp_path)


def test_every_line_written_before_these_checks_still_reads(tmp_path):
    old = [registered(), started(),
           done(addrs=[entry(address="https://docs.acme.example:8443/a?b=c")]), failed(),
           run_line(items={name: 0 for name in STATES}, balance_after=None, stopped="error")]
    (tmp_path / "verification").mkdir()
    # the bytes `append` writes today: json.dumps(dict(line), sort_keys=True) and one newline
    (tmp_path / FILE).write_bytes(
        b"".join(json.dumps(row, sort_keys=True).encode() + b"\n" for row in old))
    assert read(tmp_path) == tuple(old)
    append(tmp_path, started(search="s2"))
    assert len(read(tmp_path)) == len(old) + 1
