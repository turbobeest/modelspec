"""MODEL-646, phase 5: the rolling re-read of a proved fact and the held list of an @2 line.

``cited_change.reread`` sends a fact whose epoch reads under template @2 to the gate entry for a
proof (``proof_gate.prove``), whatever its block's rule, with the page it fetched by its host's
class: a host that lets us keep copies is read on the retaining path. A proved value that is the
filed value by ``proof.value_key`` is ``confirmed``, another is ``changed``. A ruled, cleared or
released fact on such an epoch is refused ``proof_not_admitted`` and held for the owner. A fact
whose epoch reads under @1 is re-read by the @1 gate as before. The held list compares an @2
line's values by ``proof.value_key`` and an @1 line's by ``cited_reader.canonical``.

The owner rules on an @2 conflict by the line hashes of its lines, exactly those
``proof.conflict`` names in the ruling's epoch and the epoch of the proof block it rests on, and
picks one proved value. The filer drops the proof block; the ruling's epoch stands only on a
ruling line the owner-ruling log holds. On a page whose host lets us keep copies the section holds
the proving quote, cut from the gate's own fresh fetch. ``scripts.show_proof`` prints each span's
line from a fresh fetch and writes nothing.

The fact's proof block is opened for each test's own length only. Readers are ``Reader`` objects
with a fake ``ask``; the transport is injected; the socket guard is on. Every id, host, name and
page here is invented.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime

import pytest

from decision import cited_change as gate
from decision import proof_gate
from decision.cited_change import RULE, fact_epoch, reread
from decision.cited_reader import TEMPLATE_V2, text_sha256
from decision.proof_record import PROOF_RETAINED_RULE, PROOF_RULE, is_proof
from decision.quarantine_clearing import AttemptLog
from tests import test_held_list as held
from tests.test_proof_gate import (
    EPOCH,
    FACET,
    FILED,
    KEPT_URL,
    OTHER_PAGE,
    PAGE,
    SUBJECT,
    URL,
    WORDS,
    Acme,
    page,
    pair,
    serve,
    v1_pair,
)
from tests.test_reader_template_v2 import answering, assert_no_words, close_facet, open_facet

#: The page with other shipping notes: its visible text changed, its value did not.
CHANGED = page(note="FIG-KETTLE-7")
FACT = {"subject": SUBJECT, "facet": FACET}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def families(monkeypatch):
    """Two invented reader lineages the gate's identity test knows."""
    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Acme(tmp_path / "data", monkeypatch)


@pytest.fixture
def opened(monkeypatch):
    assert open_facet(monkeypatch, FACET) == 3
    return EPOCH


@pytest.fixture
def proves(monkeypatch):
    """Every call of ``proof_gate.prove``, by its keyword arguments, and its result."""
    calls: list[dict] = []
    real = proof_gate.prove

    def spy(**kw):
        calls.append(kw)
        return real(**kw)
    monkeypatch.setattr(proof_gate, "prove", spy)
    return calls


def counting(calls):
    from tests.test_reader_template_v2 import PROVED

    return [answering("reader-a", PROVED, calls), answering("reader-b", PROVED, calls)]


def v1_block(data, *, value=FILED, **more):
    """An @1 cited-change block on the card, of a page text no page here has."""
    data.fact["value"] = value
    data.fact["derivation"] = {"cited_change": {
        "rule": RULE, "read_date": "2026-11-01", "sha256": "5" * 64, "text_sha256": "4" * 64,
        "url": URL, "previous_value": None, "previous_sources": ["s1"], "resolved_urls": [],
        "readers": [], **more}}
    data.write()


def no_words(data, out):
    assert_no_words(data.logged_bytes(), *WORDS)
    assert_no_words(json.dumps([out.record, out.detail]).encode("utf-8"), *WORDS)


# --- the route to prove --------------------------------------------------------------------------


def test_a_proof_fact_whose_page_changed_is_read_again_by_prove(data, opened, proves):
    filed = proof_gate.prove(subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(),
                             request=serve())
    data.file(filed.record)
    epoch = fact_epoch(data.fact)
    calls: list[str] = []
    assert reread(FACT, source_id="s1", readers=counting(calls),
                  request=serve()).outcome == "current"
    assert calls == [] and len(proves) == 1
    request = serve({URL: CHANGED})
    out = reread(FACT, source_id="s1", readers=pair(), request=request)
    assert out.outcome == "confirmed" and out.reason is None, (out.reason, out.detail)
    block = out.record["derivation"]["cited_change"]
    assert is_proof(out.record) and block["rule"] == PROOF_RULE
    assert (block["epoch"], block["text_sha256"]) == (epoch, text_sha256(CHANGED))
    assert request.calls == [URL]  # fetched once, by the re-read
    call = proves[-1]
    assert call["page"] == (CHANGED, ()) and call["own_page"] is False
    assert call["accept_not_disclosed"] is False
    no_words(data, out)


def test_a_proof_retained_fact_on_a_retaining_host_is_fetched_as_retaining_and_proved(
        data, opened, proves, monkeypatch):
    data.fact["sources"] = [dict(source_id="kb", snapshot_ref="sha256:" + "0" * 64,
                                 cited_regions=["page"])]
    data.write()
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    filed = proof_gate.prove(subject=SUBJECT, facet=FACET, source_id="kb", readers=pair(),
                             request=serve({KEPT_URL: PAGE}))
    assert filed.record["derivation"]["cited_change"]["rule"] == PROOF_RETAINED_RULE
    data.file(filed.record)
    request = serve({KEPT_URL: CHANGED})
    out = reread(FACT, source_id="kb", readers=pair(), request=request)
    assert out.outcome == "confirmed", (out.reason, out.detail)
    assert out.record["derivation"]["cited_change"]["rule"] == PROOF_RETAINED_RULE
    assert request.calls == [KEPT_URL] and proves[-1]["page"] == (CHANGED, ())


def test_an_at1_block_on_an_epoch_that_reads_under_at2_is_proved_not_flagged(
        data, opened, proves):
    v1_block(data)
    out = reread(FACT, source_id="s1", readers=pair(), request=serve())
    assert out.outcome == "changed" and out.reason is None, (out.reason, out.detail)
    block = out.record["derivation"]["cited_change"]
    assert block["rule"] == PROOF_RULE and block["previous_value"] == FILED
    assert block["epoch"] == fact_epoch(data.fact) and out.record["value"] == 128000
    assert len(proves) == 1 and proves[0]["page"] == (PAGE, ())
    no_words(data, out)


@pytest.mark.parametrize("filed", [128000, 128000.0])
def test_a_value_filed_under_at1_is_confirmed_when_canonical_reads_it_as_the_proved_one(
        data, opened, filed):
    v1_block(data, value=filed)
    out = reread(FACT, source_id="s1", readers=pair(), request=serve())
    assert out.outcome == "confirmed", (out.reason, out.detail)
    assert out.record["value"] == 128000 and type(out.record["value"]) is int


def test_a_proof_filed_value_in_another_value_key_spelling_is_changed(data, opened):
    filed = proof_gate.prove(subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(),
                             request=serve())
    data.file(filed.record)
    data.fact["value"] = 128000.0  # canonical reads it as 128000; value_key does not
    data.write()
    assert is_proof(data.fact)
    out = reread(FACT, source_id="s1", readers=pair(), request=serve({URL: CHANGED}))
    assert out.outcome == "changed", (out.reason, out.detail)
    assert out.record["value"] == 128000 and type(out.record["value"]) is int


# --- held for the owner --------------------------------------------------------------------------


def test_a_ruled_fact_on_an_epoch_that_reads_under_at2_is_held_for_the_owner(
        data, opened, proves):
    data.fact["derivation"] = {"owner_ruling": {"ruled_at": "2026-12-05T09:00:00+00:00"}}
    data.write()
    assert fact_epoch(data.fact) == EPOCH
    calls: list[str] = []
    request = serve()
    out = reread(FACT, source_id="s1", readers=counting(calls), request=request)
    assert (out.outcome, out.reason, out.record) == ("flagged", "proof_not_admitted", None)
    assert out.detail.startswith(gate.HELD_FOR_OWNER + ": ")
    assert calls == [] and request.calls == [] and len(proves) == 1
    assert data.refusals()[-1]["reason"] == "proof_not_admitted"
    assert data.raws() == []


@pytest.mark.parametrize("more", [{"clearing_epoch": "c" * 16},
                                  {"hold_release": {"rule": "two-family-stale-hold-release@1"}}],
                         ids=["cleared", "released"])
def test_a_cleared_or_released_fact_on_an_epoch_that_reads_under_at2_is_held_for_the_owner(
        data, opened, proves, more):
    v1_block(data, **more)
    calls: list[str] = []
    out = reread(FACT, source_id="s1", readers=counting(calls), request=serve())
    assert (out.outcome, out.reason, out.record) == ("flagged", "proof_not_admitted", None)
    assert out.detail.startswith(gate.HELD_FOR_OWNER + ": ")
    assert calls == [] and len(proves) == 1
    assert data.refusals()[-1]["reason"] == "proof_not_admitted"


@pytest.mark.parametrize("more", [{"clearing_epoch": "c" * 16},
                                  {"hold_release": {"rule": "two-family-stale-hold-release@1"}}],
                         ids=["cleared", "released"])
def test_a_cleared_or_released_fact_whose_page_text_is_unchanged_is_current(
        data, opened, proves, more):
    v1_block(data, text_sha256=text_sha256(PAGE), **more)
    calls: list[str] = []
    request = serve()
    out = reread(FACT, source_id="s1", readers=counting(calls), request=request)
    assert (out.outcome, out.reason, out.record) == ("current", None, None)
    assert calls == [] and proves == [] and request.calls == [URL]


def test_another_fact_the_proof_gate_does_not_admit_keeps_its_own_detail(data, opened, proves):
    v1_block(data, rule="two-readers-other-rule@1")
    calls: list[str] = []
    out = reread(FACT, source_id="s1", readers=counting(calls), request=serve())
    assert (out.outcome, out.reason, out.record) == ("flagged", "proof_not_admitted", None)
    assert not out.detail.startswith(gate.HELD_FOR_OWNER)
    assert out.detail == "the fact's cited-change block is of a rule this gate does not read"
    assert calls == [] and len(proves) == 1


# --- an epoch that reads under @1 ----------------------------------------------------------------


def test_an_at1_epoch_is_reread_by_the_at1_gate_as_before(data, monkeypatch):
    close_facet(monkeypatch, FACET)
    monkeypatch.setattr(proof_gate, "prove", lambda **kw: pytest.fail("prove was called"))
    v1_block(data)
    out = reread(FACT, source_id="s1", readers=v1_pair(128000), request=serve())
    assert out.outcome == "changed" and out.record["value"] == 128000
    assert out.record["derivation"]["cited_change"]["rule"] == RULE
    assert "template" not in json.loads(data.raws()[-1])


def test_an_open_facet_whose_epoch_holds_an_at1_line_is_reread_by_the_at1_gate(
        data, opened, monkeypatch):
    from tests.test_proof_gate import _seed

    monkeypatch.setattr(proof_gate, "prove", lambda **kw: pytest.fail("prove was called"))
    v1_block(data)
    _seed(data, epoch=fact_epoch(data.fact))
    out = reread(FACT, source_id="s1", readers=v1_pair(), request=serve())
    assert (out.outcome, out.reason) == ("flagged", "prior_attempt_disagreed"), out.detail


def test_an_attempt_log_that_cannot_be_read_on_an_open_facet_is_flagged(
        data, opened, monkeypatch):
    from decision.cited_reader import ATTEMPTS_FILE

    monkeypatch.setattr(proof_gate, "prove", lambda **kw: pytest.fail("prove was called"))
    v1_block(data)
    path = data.root / ATTEMPTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{this line is not JSON\n")
    request = serve()
    out = reread(FACT, source_id="s1", readers=pair(), request=request)
    assert (out.outcome, out.reason, out.record) == ("flagged", "registry_lookup_failed", None)
    assert out.detail == "attempt log: JSONDecodeError" and request.calls == []


def test_a_ruled_fact_on_an_at1_epoch_is_read_on_the_ruled_path(data, monkeypatch):
    monkeypatch.setattr(proof_gate, "prove", lambda **kw: pytest.fail("prove was called"))
    data.fact["derivation"] = {"owner_ruling": {"ruled_at": "2026-12-05T09:00:00+00:00"}}
    data.write()
    request = serve()
    out = reread(FACT, source_id="s1", readers=v1_pair(128000), request=request)
    assert out.reason != "proof_not_admitted"
    assert request.calls[0] == URL  # the ruled path fetches the page first


# --- the held list compares an @2 line by value_key ----------------------------------------------


def _split(*, template, filed=held.VALUE):
    """A split line of two readers whose values are one number in two spellings."""
    line = held.attempt(values=(held.VALUE, float(held.VALUE)), filed=filed)
    line.update(agreed=False, agreed_value=None)
    if template:
        line.update(template=TEMPLATE_V2, outcome="conflict")
    return line


def test_entry_problem_compares_an_at2_lines_values_by_value_key():
    from decision.held_list import entry_problem

    def problem(line):
        return entry_problem(held.listing(line), fact=held.held_fact(),
                             log=AttemptLog([held.raw(line)]), verdicts={})

    assert problem(_split(template=True)) is None
    assert problem(_split(template=True, filed=float(held.VALUE))) \
        == "the attempt was read against another value of the fact"
    assert problem(_split(template=False)) \
        == "a split hold names an attempt whose readers did not disagree"


def test_evidence_problem_compares_an_at2_lines_values_by_value_key():
    from decision.held_list import evidence_problem

    def problem(line):
        return evidence_problem(held.listing(line), log=AttemptLog([held.raw(line)]))

    assert problem(_split(template=True)) is None
    assert problem(_split(template=False)) \
        == "a split hold names an attempt whose readers did not disagree"


# --- the owner's ruling on an @2 conflict --------------------------------------------------------


def today():
    """The UTC day, read when a test runs."""
    return datetime.now(UTC).date().isoformat()


TABLE = (OTHER_PAGE.index(b"<table>"), OTHER_PAGE.index(b"</table>") + len(b"</table>"))
NOTES = (OTHER_PAGE.index(b"<p>"), OTHER_PAGE.index(b"</p>") + len(b"</p>"))


def card_fact(data):
    import yaml

    front = (data.root / "models/acme/widget-7b.md").read_text().split("---")[1]
    return next(f for f in yaml.safe_load(front)["facts"] if f["facet"] == FACET)


def tree(data):
    """Every file under the data directory, by its bytes."""
    return {p.relative_to(data.root).as_posix(): p.read_bytes()
            for p in sorted(data.root.rglob("*")) if p.is_file()}


def ruled_lines(data):
    from decision.owner_ruling import RULINGS_FILE

    path = data.root / RULINGS_FILE
    return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []


def ruling_args(data, **kw):
    out = dict(subject=SUBJECT, facet=FACET, epoch=fact_epoch(data.fact), value=200000,
               state="known", ruled_by="jamie", ruled_at=today(), ticket="MODEL-646",
               source_ids=["s1", "s2"], basis="two token counts on two pages: 1 picked")
    out.update(kw)
    return out


def file_ruling(data, **kw):
    from scripts import file_owner_ruling as filer

    result = filer.plan(data_dir=data.root, **ruling_args(data, **kw))
    filer.apply(result)
    return result


def ruling_refused(data, reason, **kw):
    from scripts import file_owner_ruling as filer

    before = tree(data)
    with pytest.raises(filer.Refused) as caught:
        file_ruling(data, **kw)
    assert caught.value.reason == reason, (caught.value.reason, caught.value.detail)
    assert tree(data) == before
    return caught.value


def served(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot

    (data.root / "benchmarks").mkdir(exist_ok=True)
    return load_built_snapshot(build_snapshot(collect_repo(data.root, private=True))) \
        .fact(SUBJECT, FACET)


def gate_fetches(monkeypatch, pages):
    """The gate's own transport serves ``pages``: a read made through it is ``own_fetch``."""
    monkeypatch.setattr(gate, "_http_once", serve(pages))


def two_page_conflict(data, monkeypatch):
    """128000 proved on one page and 200000 on another, both by the gate's own fetch, in the
    fact's epoch: a conflict across two lines and two pages."""
    from tests.test_proof_gate import BIG, OTHER_URL, refused, run

    gate_fetches(monkeypatch, {URL: PAGE, OTHER_URL: OTHER_PAGE})
    assert run(request=None).changed
    refused("conflict", source_id="s2", readers=pair(BIG, BIG), request=None)
    return data.raws()


def proved_then_conflict(data, monkeypatch):
    """A proved fact (128000, in the fact's first epoch), then 200000 proved on another page in
    its re-read epoch: a conflict across two lines, two pages and two epochs."""
    from tests.test_proof_gate import BIG, OTHER_URL, refused, run

    gate_fetches(monkeypatch, {URL: PAGE, OTHER_URL: OTHER_PAGE})
    filed = run(request=None)
    assert filed.changed
    from scripts.cited_offering import new_fact

    data.fact = new_fact(data.fact, filed.record)  # the card fact as the engine writes it
    data.write()
    refused("conflict", source_id="s2", readers=pair(BIG, BIG), request=None)
    return data.raws()


def test_a_ruling_on_a_conflict_across_two_pages_resolves_its_line_hashes_and_stands(
        data, opened, monkeypatch):
    from decision.quarantine_clearing import line_hash

    first, second = two_page_conflict(data, monkeypatch)
    assert fact_epoch(data.fact) == EPOCH
    file_ruling(data)
    (line,) = ruled_lines(data)
    assert line["epoch"] == EPOCH and line["resolves"] == [line_hash(first), line_hash(second)]
    fact = card_fact(data)
    assert (fact["value"], fact["state"]) == (200000, "known")
    assert set(fact["derivation"]) == {"owner_ruling"}
    shown = served(data)
    assert (shown.state, shown.value) == ("known", 200000)


def test_a_filed_ruling_on_a_proved_fact_drops_its_proof_block_and_the_build_serves_it(
        data, opened, monkeypatch):
    from decision.owner_ruling import conflict_lines, ruled_epoch
    from decision.quarantine_clearing import line_hash

    first, second = proved_then_conflict(data, monkeypatch)
    epoch = fact_epoch(data.fact)
    assert is_proof(data.fact) and epoch.startswith("reread:")
    # The conflict spans the proof block's epoch and the fact's re-read epoch.
    assert [json.loads(x)["epoch"] for x in (first, second)] == [EPOCH, epoch]
    entries = [json.loads(x) for x in data.raws()]
    assert conflict_lines(SUBJECT, FACET, epoch, entries) == (line_hash(first), line_hash(second))
    file_ruling(data, epoch=epoch)
    (line,) = ruled_lines(data)
    assert line["epoch"] == epoch and line["resolves"] == [line_hash(first), line_hash(second)]
    fact = card_fact(data)
    assert fact["derivation"] == {"owner_ruling": line} and not is_proof(fact)
    assert ruled_epoch(fact, subject=SUBJECT, rulings=[line], attempts=entries) == epoch
    assert ruled_epoch(fact) == fact_epoch(fact) != epoch  # the card alone names no epoch
    shown = served(data)
    assert (shown.state, shown.value) == ("known", 200000)


def test_a_card_whose_ruling_names_a_reread_epoch_the_log_does_not_hold_is_not_served(
        data, opened, monkeypatch):
    from decision.owner_ruling import RULINGS_FILE, ruled_epoch

    proved_then_conflict(data, monkeypatch)
    epoch = fact_epoch(data.fact)
    file_ruling(data, epoch=epoch)
    (line,) = ruled_lines(data)
    fact = card_fact(data)
    entries = [json.loads(x) for x in data.raws()]
    assert ruled_epoch(fact, subject=SUBJECT, rulings=[line], attempts=entries) == epoch
    for other in ({**line, "epoch": EPOCH}, {**line, "subject": "acme/gizmo-3"},
                  {**line, "facet": "model.max_output_tokens"}):
        assert ruled_epoch(fact, subject=SUBJECT, rulings=[other], attempts=entries) \
            == fact_epoch(fact)
        (data.root / RULINGS_FILE).write_text(json.dumps(other, sort_keys=True) + "\n")
        assert served(data).value != 200000


def test_an_at1_ruled_fact_keeps_todays_epoch():
    from decision.cited_reader import epoch_root
    from decision.owner_ruling import REOPEN_MARK, ruled_epoch

    reread_epoch = "reread:" + "4" * 64
    ruling = {"subject": SUBJECT, "facet": FACET, "epoch": reread_epoch,
              "ruled_at": "2026-12-05"}
    kept = {"facet": FACET, "derivation": {
        "cited_change": {"rule": RULE, "text_sha256": "4" * 64}, "owner_ruling": ruling}}
    assert ruled_epoch(kept) == ruled_epoch(kept, subject=SUBJECT, rulings=[ruling],
                                            attempts=[]) == fact_epoch(kept) == reread_epoch
    root = epoch_root(FACET, "2026-12-05")
    plain = {"facet": FACET, "derivation": {"owner_ruling": {**ruling, "epoch": root}}}
    assert ruled_epoch(plain) == ruled_epoch(plain, subject=SUBJECT, rulings=[ruling],
                                             attempts=[]) == root
    reopened = root + REOPEN_MARK + "e" * 64
    plain["derivation"]["owner_ruling"]["epoch"] = reopened
    assert ruled_epoch(plain) == ruled_epoch(plain, subject=SUBJECT, rulings=[],
                                             attempts=[]) == reopened
    # Pinned from tests/test_owner_ruling.py: a ruling on a template @1 split never names the
    # re-read epoch of a fact with no cited-change block, even where the log holds it.
    b = _blocking()
    split = b.v1(kind="split", epoch=reread_epoch)
    line = {**ruling, "resolves": [b.attempt_id(split)]}
    blockless = {"facet": FACET, "derivation": {"owner_ruling": line}}
    assert ruled_epoch(blockless, subject=SUBJECT, rulings=[line], attempts=[split]) \
        == fact_epoch(blockless) != reread_epoch


def test_a_reopened_epoch_of_a_logged_reread_ruling_extends_it():
    from decision.owner_ruling import REOPEN_MARK, ruled_epoch
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    base = "reread:" + "4" * 64
    split = b.v2("conflict", epoch=base)
    reopened = base + REOPEN_MARK + "e" * 64
    fact = {"facet": FACET, "derivation": {"owner_ruling": {"epoch": reopened,
                                                            "ruled_at": "2026-12-05"}}}
    line = {"subject": SUBJECT, "facet": FACET, "epoch": base,
            "resolves": [line_hash(b.raw(split))]}
    assert ruled_epoch(fact, subject=SUBJECT, rulings=[line], attempts=[split]) == reopened
    assert ruled_epoch(fact, subject=SUBJECT, rulings=[], attempts=[split]) == fact_epoch(fact)
    assert ruled_epoch(fact, subject=SUBJECT, rulings=[line], attempts=[]) == fact_epoch(fact)


# --- ruling_problem on @2 lines ------------------------------------------------------------------


def _blocking():
    from tests import test_proof_blocking as blocking

    return blocking


def ruling_on(*lines, value=None, **kw):
    """A ruling that resolves ``lines`` by their line hashes."""
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    out = b._ruling(lines[0], resolves=[line_hash(b.raw(x)) for x in lines], **kw)
    out["value"] = b.LARGE if value is None else value
    return out


def problem_of(ruling, *log):
    from datetime import date

    from decision.owner_ruling import ruling_problem

    return ruling_problem(ruling, attempts=list(log), sources={}, today=date(2026, 12, 12))


def test_a_ruling_that_picks_a_proved_value_of_an_at2_conflict_stands_to_its_sources():
    b = _blocking()
    split = b.v2("conflict")
    for value in (b.SMALL, b.LARGE):
        assert problem_of(ruling_on(split, value=value), split)[0] == "source_mismatch"


@pytest.mark.parametrize("change", [{"value": 65536}, {"value": 128000.0},
                                    {"value": None, "state": "not_disclosed"}])
def test_a_ruling_that_picks_neither_proved_value_is_refused(change):
    b = _blocking()
    split = b.v2("conflict")
    ruling = ruling_on(split)
    ruling.update(change)
    assert problem_of(ruling, split)[0] == "value_invalid"


def test_a_ruling_whose_resolves_are_not_exactly_the_conflicts_lines_is_refused():
    b = _blocking()
    one = b.v2("found_by_one", (b.SMALL, None))
    other = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/2")
    quiet = b.v2("silence", url=b.URL + "/3")
    log = (one, other, quiet)
    assert problem_of(ruling_on(one, other), *log)[0] == "source_mismatch"
    for lines in ((other,), (one,), (one, other, quiet)):
        assert problem_of(ruling_on(*lines), *log)[0] == "no_disagreement", lines
    by_id = ruling_on(one, other)
    by_id["resolves"] = [b.attempt_id(one), b.attempt_id(other)]
    assert problem_of(by_id, *log)[0] == "no_disagreement"


def test_a_line_a_stale_line_names_is_never_resolved():
    b = _blocking()
    split = b.v2("conflict")
    one = b.v2("found_by_one", (b.SMALL, None), url=b.URL + "/2")
    other = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/3")
    log = (split, b.stale(split), one, other)
    assert problem_of(ruling_on(split), *log)[0] == "no_disagreement"
    assert problem_of(ruling_on(split, one, other), *log)[0] == "no_disagreement"
    assert problem_of(ruling_on(one, other), *log)[0] == "source_mismatch"


def test_a_conflict_across_a_reread_epoch_and_the_epoch_its_proof_rests_on_is_ruled():
    b = _blocking()
    reread_epoch = "reread:" + b.TEXT
    filed = b.v2("filed")  # the proved read whose page text names the re-read epoch
    later = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/2", epoch=reread_epoch,
                 text_sha256="6" * 64)
    ruling = ruling_on(filed, later, epoch=reread_epoch)
    assert problem_of(ruling, filed, later)[0] == "source_mismatch"
    elsewhere = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/2", epoch="def2",
                     text_sha256="6" * 64)
    assert problem_of(ruling_on(filed, elsewhere, epoch=reread_epoch), filed, elsewhere)[0] \
        == "no_disagreement"
    unrelated = b.v2("filed", text_sha256="7" * 64)
    assert problem_of(ruling_on(unrelated, later, epoch=reread_epoch), unrelated, later)[0] \
        == "no_disagreement"


@pytest.mark.parametrize("change", [{"own_fetch": None}, {"seeded": True},
                                    {"at": "2026-12-13T09:00:00+00:00"}])
def test_a_resolved_line_not_read_by_the_gates_own_fetch_or_after_the_ruling_is_refused(change):
    b = _blocking()
    split = b.v2("conflict", **change)
    want = "bad_ruling_date" if "at" in change else "no_disagreement"
    assert problem_of(ruling_on(split), split)[0] == want


def test_resolved_attempts_finds_an_at2_line_by_its_line_hash_and_an_at1_line_by_attempt_id():
    from decision.owner_ruling import resolved_attempts
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    split, old = b.v2("conflict"), b.v1(kind="split")
    log = [split, old]
    assert resolved_attempts({"resolves": [line_hash(b.raw(split))]}, log) \
        == {line_hash(b.raw(split)): split}
    assert resolved_attempts({"resolves": [b.attempt_id(split)]}, log) == {}
    # Pinned: an @1 line is found by its attempt_id, never by its line hash.
    assert resolved_attempts({"resolves": [b.attempt_id(old)]}, log) == {b.attempt_id(old): old}
    assert resolved_attempts({"resolves": [line_hash(b.raw(old))]}, log) == {}


# --- the section of a ruling on a page whose host lets us keep copies ----------------------------


def _kept_line(value, quote, **kw):
    """An @2 read on a retaining page: each proved reader's quote span holds its hash."""
    from decision.cited_reader import sha256
    from decision.page_lines import fold

    b = _blocking()
    line = b.v2("filed", (value, value), **kw)
    for reader in line["readers"]:
        reader["spans"] = [{"role": "quote", "line": 4, "length": len(fold(quote)),
                            "sha256": sha256(fold(quote))}]
    return line


def _kept_ruling(lines, cut):
    from decision.owner_ruling import SECTION, cut_section

    ruling = ruling_on(*lines, value=200000)
    ruling[SECTION] = cut_section(OTHER_PAGE, *cut)
    return ruling


def test_a_section_on_a_retaining_page_holds_the_proving_quote_from_a_table_row():
    from decision.owner_ruling import section_problem

    lines = [_kept_line(128000, "128K tokens"),
             _kept_line(200000, "200K tokens", url=KEPT_URL + "/2")]
    assert section_problem(_kept_ruling(lines, TABLE), lines) is None
    problem = section_problem(_kept_ruling(lines, NOTES), lines)
    assert problem is not None and problem[0] == "section_invalid"
    # A quote across the row's cells is in the folded page lines, not in the folded markup.
    across = [lines[0], _kept_line(200000, "Widget 7B | 200K tokens", url=KEPT_URL + "/2")]
    assert section_problem(_kept_ruling(across, TABLE), across) is None


def test_section_problem_keeps_its_at1_result():
    # Pinned from tests/test_model607_retained_ruling.py: the ruled value must appear verbatim.
    from decision.owner_ruling import SECTION, cut_section, section_problem

    b = _blocking()
    split = b.v1(kind="split")
    copy = b"<p>no number here</p>"
    ruling = b._ruling(split)
    ruling[SECTION] = {**cut_section(copy, 0, len(copy)), "page_sha256": b.PAGE}
    assert section_problem(ruling, [split]) == (
        "section_invalid", "the ruled value does not appear verbatim in the section")


def kept_conflict(data, monkeypatch):
    """128000 and 200000 proved, by the gate's own fetch, on two pages whose host lets us keep
    copies."""
    from tests.test_proof_gate import BIG, KEPT_OTHER_URL, _source, refused, run

    data.sources.append(_source("kb2", KEPT_OTHER_URL))
    data.fact["sources"] = [dict(source_id="kb", snapshot_ref="sha256:" + "0" * 64,
                                 cited_regions=["page"])]
    data.write()
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    gate_fetches(monkeypatch, {KEPT_URL: PAGE, KEPT_OTHER_URL: OTHER_PAGE})
    assert run(source_id="kb", request=None).changed
    refused("conflict", source_id="kb2", readers=pair(BIG, BIG), request=None)
    return data.raws()


def test_a_ruling_on_a_retaining_conflict_cuts_its_section_from_the_gates_own_fetch(
        data, opened, monkeypatch):
    from decision.owner_ruling import SECTION
    from tests.test_proof_gate import KEPT_OTHER_URL

    kept_conflict(data, monkeypatch)
    fresh = serve({KEPT_OTHER_URL: OTHER_PAGE})
    monkeypatch.setattr(gate, "_http_once", fresh)
    file_ruling(data, source_ids=["kb", "kb2"], section=TABLE)
    assert fresh.calls == [KEPT_OTHER_URL]
    (line,) = ruled_lines(data)
    section = line[SECTION]
    assert section["text"] == OTHER_PAGE[slice(*TABLE)].decode()
    assert section["page_sha256"] == gate.sha256(OTHER_PAGE)
    assert card_fact(data)["value"] == 200000


def test_a_retaining_section_is_never_cut_from_a_copy_handed_in(data, opened, monkeypatch):
    from tests.test_proof_gate import KEPT_OTHER_URL

    kept_conflict(data, monkeypatch)
    fresh = serve({KEPT_OTHER_URL: OTHER_PAGE})
    monkeypatch.setattr(gate, "_http_once", fresh)
    ruling_refused(data, "section_invalid", source_ids=["kb", "kb2"], section=TABLE,
                   copy=OTHER_PAGE)
    assert fresh.calls == []


def test_a_retaining_section_whose_fresh_page_text_changed_is_refused(data, opened,
                                                                      monkeypatch):
    from tests.test_proof_gate import KEPT_OTHER_URL, page

    kept_conflict(data, monkeypatch)
    changed = page("200K tokens", note="PEAR-LADDER-17")
    monkeypatch.setattr(gate, "_http_once", serve({KEPT_OTHER_URL: changed}))
    ruling_refused(data, "section_invalid", source_ids=["kb", "kb2"], section=TABLE)


def test_a_retaining_section_without_the_proving_quote_is_refused(data, opened, monkeypatch):
    from tests.test_proof_gate import KEPT_OTHER_URL

    kept_conflict(data, monkeypatch)
    monkeypatch.setattr(gate, "_http_once", serve({KEPT_OTHER_URL: OTHER_PAGE}))
    ruling_refused(data, "section_invalid", source_ids=["kb", "kb2"], section=NOTES)


def test_a_retaining_ruling_that_picks_neither_proved_value_is_refused_before_a_fetch(
        data, opened, monkeypatch):
    kept_conflict(data, monkeypatch)
    fresh = serve()
    monkeypatch.setattr(gate, "_http_once", fresh)
    ruling_refused(data, "value_invalid", source_ids=["kb", "kb2"], section=TABLE, value=65536)
    assert fresh.calls == []


def test_the_filers_refusals_that_need_no_fetch_come_before_its_fetch(data, opened, monkeypatch):
    from tests.test_proof_gate import KEPT_OTHER_URL

    kept_conflict(data, monkeypatch)
    monkeypatch.setattr(gate, "_http_once", serve({KEPT_OTHER_URL: OTHER_PAGE}))
    file_ruling(data, source_ids=["kb", "kb2"], section=TABLE)
    fresh = serve({KEPT_OTHER_URL: OTHER_PAGE})
    monkeypatch.setattr(gate, "_http_once", fresh)
    ruling_refused(data, "duplicate_ruling", source_ids=["kb", "kb2"], section=TABLE,
                   value=128000)
    assert fresh.calls == []


@pytest.mark.parametrize("reason,field", [
    ("not_owner", {"ruled_by": "someone-else"}),
    ("no_ticket", {"ticket": "TICKET-1"}),
    ("basis_invalid", {"basis": "see https://kb.acme.example/notes"}),
    ("bad_ruling_date", {"ruled_at": "2999-01-01"}),
])
def test_a_retaining_ruling_with_an_invalid_field_is_refused_with_no_fetch(
        data, opened, monkeypatch, reason, field):
    kept_conflict(data, monkeypatch)
    monkeypatch.setattr(gate, "_http_once",
                        lambda *a, **k: pytest.fail("a page was fetched for an invalid ruling"))
    ruling_refused(data, reason, source_ids=["kb", "kb2"], section=TABLE, **field)


def test_the_attempt_log_keeps_each_lines_text_from_a_relative_path(tmp_path, monkeypatch):
    from decision.cited_reader import ATTEMPTS_FILE
    from decision.owner_ruling import read_lines, resolved_attempts
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    split = b.v2("conflict")
    respelled = json.dumps(split)
    path = tmp_path / ATTEMPTS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(respelled + "\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    from pathlib import Path

    (line,) = read_lines(Path(ATTEMPTS_FILE))
    assert line.raw == respelled
    names = {"resolves": [line_hash(b.raw(split)), line_hash(respelled)]}
    assert resolved_attempts(names, read_lines(Path(ATTEMPTS_FILE))) == {}


def test_a_rerun_of_a_retaining_ruling_written_part_way_takes_the_filed_section(
        data, opened, monkeypatch):
    from scripts import file_owner_ruling as filer
    from tests.test_proof_gate import KEPT_OTHER_URL, page

    kept_conflict(data, monkeypatch)
    monkeypatch.setattr(gate, "_http_once", serve({KEPT_OTHER_URL: OTHER_PAGE}))
    result = filer.plan(data_dir=data.root, **ruling_args(data, source_ids=["kb", "kb2"],
                                                          section=TABLE))
    filer.append_exact(result.rulings, result.ruling_line)  # the write stopped here
    (line,) = ruled_lines(data)
    changed = serve({KEPT_OTHER_URL: page("200K tokens", note="PEAR-LADDER-17")})
    monkeypatch.setattr(gate, "_http_once", changed)
    file_ruling(data, source_ids=["kb", "kb2"], section=TABLE)
    assert changed.calls == [] and ruled_lines(data) == [line]
    assert card_fact(data)["value"] == 200000


def test_a_reread_epoch_counts_only_the_epoch_of_the_read_its_proof_block_rests_on():
    from decision.owner_ruling import conflict_lines, proof_scope
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    reread_epoch = "reread:" + b.TEXT
    older = b.v2("filed", (b.LARGE, b.LARGE), epoch="def2", url=b.URL + "/old")
    rests = b.v2("filed", epoch="def3")
    unconfirmed = b.v2("found_by_one", (b.LARGE, None), epoch="def4", url=b.URL + "/4")
    log = [older, rests, unconfirmed]
    # Two earlier epochs read the page text the re-read epoch is named by; the block rests on
    # the latest read that files, so only its epoch is counted.
    assert proof_scope(b.SUBJECT, b.FACET, reread_epoch, log) == (reread_epoch, "def3")
    assert conflict_lines(b.SUBJECT, b.FACET, reread_epoch, log) is None
    assert problem_of(ruling_on(older, rests, epoch=reread_epoch), *log)[0] == "no_disagreement"
    later = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/2", epoch=reread_epoch,
                 text_sha256="6" * 64)
    assert conflict_lines(b.SUBJECT, b.FACET, reread_epoch, [*log, later]) \
        == (line_hash(b.raw(rests)), line_hash(b.raw(later)))
    yes = {**b.confirm(unconfirmed), "epoch": "def4", "url": b.URL + "/4"}
    assert proof_scope(b.SUBJECT, b.FACET, reread_epoch, [*log, yes]) == (reread_epoch, "def4")
    no = {**yes, "states": False}
    assert proof_scope(b.SUBJECT, b.FACET, reread_epoch, [*log, no]) == (reread_epoch, "def3")


def _logged(tmp_path, *lines):
    """The attempt log holding ``lines`` byte for byte, read as the build reads it."""
    from decision.cited_reader import ATTEMPTS_FILE
    from decision.owner_ruling import read_lines

    path = tmp_path / ATTEMPTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return read_lines(path)


def test_a_template_2_line_respelled_in_the_log_is_named_by_no_id(tmp_path):
    from decision.owner_ruling import _proof_logged, conflict_lines, resolved_attempts
    from decision.quarantine_clearing import line_hash

    b = _blocking()
    split = b.v2("conflict")
    respelled = json.dumps(split)  # the same object, its keys in another order
    assert respelled != b.raw(split) and json.loads(respelled) == split
    names = {"resolves": [line_hash(b.raw(split)), line_hash(respelled)]}
    assert set(resolved_attempts(names, _logged(tmp_path, b.raw(split)))) \
        == {line_hash(b.raw(split))}
    assert resolved_attempts(names, _logged(tmp_path, respelled)) == {}
    assert conflict_lines(b.SUBJECT, b.FACET, b.EPOCH, _logged(tmp_path, b.raw(split))) \
        == (line_hash(b.raw(split)),)
    with pytest.raises(ValueError):
        conflict_lines(b.SUBJECT, b.FACET, b.EPOCH, _logged(tmp_path, respelled))
    filed = b.v2("filed")
    block = {"agreement": line_hash(b.raw(filed)), "url": b.URL, "sha256": b.PAGE,
             "text_sha256": b.TEXT, "epoch": b.EPOCH, "readers": [{"prompt_sha256": b.PROMPT}]}
    assert _proof_logged(block, b.SUBJECT, b.FACET, _logged(tmp_path, b.raw(filed)))
    assert not _proof_logged(block, b.SUBJECT, b.FACET, _logged(tmp_path, json.dumps(filed)))
    # A template @1 line is named by its attempt_id, whatever its spelling.
    v1 = b.v1()
    assert list(resolved_attempts({"resolves": [b.attempt_id(v1)]},
                                  _logged(tmp_path, json.dumps(v1)))) == [b.attempt_id(v1)]


def test_a_conflict_beside_a_respelled_template_2_line_is_a_failed_lookup(tmp_path):
    from datetime import date

    from decision.owner_ruling import ruling_problem

    b = _blocking()
    split = b.v2("conflict")
    other = b.v2("found_by_one", (b.SMALL, None), url=b.URL + "/2")
    attempts = _logged(tmp_path, b.raw(split), json.dumps(other))
    assert ruling_problem(ruling_on(split), attempts=attempts, sources={},
                          today=date(2026, 12, 12))[0] == "registry_lookup_failed"


def test_the_filer_refuses_a_conflict_beside_a_respelled_line_as_a_failed_lookup(
        data, opened, monkeypatch):
    from decision.cited_reader import ATTEMPTS_FILE

    first, second = two_page_conflict(data, monkeypatch)
    respelled = json.dumps(dict(reversed(json.loads(second).items())))
    assert respelled != second
    (data.root / ATTEMPTS_FILE).write_text(first + "\n" + respelled + "\n", encoding="utf-8")
    ruling_refused(data, "registry_lookup_failed")


def test_the_ruled_value_is_one_a_reader_proved_never_a_failed_readers():
    b = _blocking()
    one = b.v2("found_by_one", (b.SMALL, None), url=b.URL + "/2")
    one["readers"][1].update(proof="failed", value=65536, reason="no_proof", check="read")
    other = b.v2("filed", (b.LARGE, b.LARGE), url=b.URL + "/3")
    assert problem_of(ruling_on(one, other, value=65536), one, other)[0] == "value_invalid"
    assert problem_of(ruling_on(one, other, value=b.LARGE), one, other)[0] == "source_mismatch"


def test_a_not_disclosed_proof_is_reread_with_its_silence_accepted_on_the_gates_own_page(
        data, opened, proves, monkeypatch):
    from tests.test_proof_gate import QUIET_PAGE
    from tests.test_reader_template_v2 import SILENT

    data.fact.update(value=None, state="not_disclosed")
    data.write()
    filed = proof_gate.prove(subject=SUBJECT, facet=FACET, source_id="s1",
                             readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
                             accept_not_disclosed=True)
    assert filed.changed
    data.file(filed.record)
    quieter = QUIET_PAGE.replace(b"gardens", b"orchards")
    gate_fetches(monkeypatch, {URL: quieter})
    out = reread(FACT, source_id="s1", readers=pair(SILENT, SILENT), request=None)
    assert proves[-1]["accept_not_disclosed"] is True and proves[-1]["own_page"] is True
    assert out.outcome == "confirmed", (out.reason, out.detail)


# --- cited_change_logged and new_fact ------------------------------------------------------------


def test_cited_change_logged_holds_for_a_confirmed_found_by_one_proof_block(data, opened):
    from decision.owner_ruling import cited_change_logged
    from tests.test_proof_gate import missing, run
    from tests.test_reader_template_v2 import PROVED

    out = run(readers=[answering("reader-a", PROVED), missing()])
    assert out.changed
    data.file(out.record)
    entries = [json.loads(x) for x in data.raws()]
    block = data.fact["derivation"]["cited_change"]
    assert "confirm" in block and entries[1]["agreed"] is None
    assert cited_change_logged(data.fact, SUBJECT, entries)
    for change in ({"agreement": "sha256:" + "9" * 64}, {"confirm": "sha256:" + "9" * 64},
                   {"text_sha256": "9" * 64}, {"epoch": "def2"}, {"url": URL + "/2"}):
        forged = {**data.fact, "derivation": {"cited_change": {**block, **change}}}
        assert not cited_change_logged(forged, SUBJECT, entries), change
    unconfirmed = {k: v for k, v in block.items()
                   if k not in ("confirm", "found_by_one_confirmed")}
    assert not cited_change_logged({**data.fact, "derivation": {"cited_change": unconfirmed}},
                                   SUBJECT, entries)
    assert not cited_change_logged(data.fact, SUBJECT, entries[:1])
    from decision.quarantine_clearing import line_hash

    said_no = {**entries[2], "states": False}
    no_raw = json.dumps(said_no, sort_keys=True, ensure_ascii=False)
    forged = {**data.fact, "derivation": {"cited_change": {**block, "confirm": line_hash(no_raw)}}}
    assert not cited_change_logged(forged, SUBJECT, [*entries[:2], said_no])


def test_cited_change_logged_keeps_its_at1_result():
    # Pinned from tests/test_owner_ruling.py: an @1 block is bound to a complete agreed harness
    # attempt that read its page and text with the prompt each recorded reader was sent.
    from decision.owner_ruling import cited_change_logged

    b = _blocking()
    agreed = b.v1((b.SMALL, b.SMALL))
    block = {"rule": RULE, "sha256": b.PAGE, "text_sha256": b.TEXT,
             "readers": [{"prompt_sha256": b.PROMPT}, {"prompt_sha256": b.PROMPT}]}
    fact = {"facet": FACET, "derivation": {"cited_change": block}}
    assert cited_change_logged(fact, SUBJECT, [agreed])
    fact["derivation"]["cited_change"] = {**block, "text_sha256": "9" * 64}
    assert not cited_change_logged(fact, SUBJECT, [agreed])


def test_new_fact_drops_a_proof_block_and_keeps_an_at1_block():
    from scripts.file_owner_ruling import new_fact

    ruling = {"value": 200000, "state": "known", "epoch": EPOCH}
    proved = {"facet": FACET, "value": 1, "state": "known", "sources": [],
              "derivation": {"cited_change": {"rule": PROOF_RULE, "template": TEMPLATE_V2}}}
    assert new_fact(proved, ruling, [])["derivation"] == {"owner_ruling": ruling}
    # Pinned: an @1 block names the re-read epoch the ruling is in, and is kept.
    at1 = {**proved, "derivation": {"cited_change": {"rule": RULE}}}
    assert new_fact(at1, ruling, [])["derivation"] == {"cited_change": {"rule": RULE},
                                                       "owner_ruling": ruling}


def test_the_filer_keeps_an_at1_split_ruled_by_attempt_id(data, opened):
    from decision.owner_ruling import attempt_id
    from scripts import file_owner_ruling as filer
    from tests.test_proof_gate import _seed

    _seed(data, epoch=EPOCH, kind="split", own_fetch=True, page_sha256="1" * 64,
          prompt_sha256="3" * 64, at="2026-12-11T09:00:00+00:00")
    (entry,) = [json.loads(x) for x in data.raws()]
    result = filer.plan(data_dir=data.root, **ruling_args(data, value=2, source_ids=["s1"]))
    assert result.ruling["resolves"] == [attempt_id(entry)]


# --- the review screen ---------------------------------------------------------------------------


def show(data, line, request, capsys):
    from scripts.show_proof import main

    code = main(["--data-dir", str(data.root), "--line", line], request=request)
    return code, capsys.readouterr().out


def test_show_proof_prints_each_spans_line_and_writes_nothing(data, opened, capsys):
    from decision.quarantine_clearing import line_hash
    from tests.test_proof_gate import _conflict_across_two_pages

    first, _ = _conflict_across_two_pages(data)
    before = tree(data)
    request = serve()
    code, out = show(data, line_hash(first), request, capsys)
    assert code == 0 and request.calls == [URL]
    assert out.count("Widget 7B | 128K tokens") == 2  # one quote span for each reader
    assert "the page has changed" not in out
    assert tree(data) == before


def test_show_proof_says_the_page_has_changed_for_a_cite_only_line_whose_text_changed(
        data, opened, capsys):
    from decision.quarantine_clearing import line_hash
    from tests.test_proof_gate import _conflict_across_two_pages

    first, _ = _conflict_across_two_pages(data)
    before = tree(data)
    code, out = show(data, line_hash(first), serve({URL: CHANGED}), capsys)
    assert code == 0 and "the page has changed" in out and "128K tokens" not in out
    assert tree(data) == before


def test_show_proof_finds_a_retained_quote_by_its_hash_and_says_when_it_moved(
        data, opened, monkeypatch, capsys):
    from decision.quarantine_clearing import line_hash
    from tests.test_proof_gate import KEPT_URL, MOVED

    kept, _ = kept_conflict(data, monkeypatch)
    before = tree(data)
    code, out = show(data, line_hash(kept), serve({KEPT_URL: CHANGED}), capsys)
    assert code == 0 and "128K tokens" in out and "the page has changed" not in out
    code, out = show(data, line_hash(kept), serve({KEPT_URL: MOVED}), capsys)
    assert code == 0 and "the page has changed" in out
    assert tree(data) == before


def test_show_proof_refuses_an_unclassed_host_an_unknown_line_and_a_failed_fetch(
        data, opened, capsys):
    from decision.cited_reader import ATTEMPTS_FILE
    from decision.quarantine_clearing import line_hash
    from tests.test_proof_gate import _conflict_across_two_pages

    first, _ = _conflict_across_two_pages(data)
    other = {**json.loads(first), "url": "https://plain.example/widget-7b"}
    raw = json.dumps(other, sort_keys=True, ensure_ascii=False)
    with (data.root / ATTEMPTS_FILE).open("a") as fh:
        fh.write(raw + "\n")
    before = tree(data)
    request = serve({"https://plain.example/widget-7b": PAGE})
    assert show(data, line_hash(raw), request, capsys)[0] == 1 and request.calls == []
    assert show(data, "sha256:" + "9" * 64, serve(), capsys)[0] == 1
    assert show(data, line_hash(first), serve({URL: (500, None, b"")}), capsys)[0] == 1
    assert tree(data) == before


@pytest.mark.parametrize("argv", [[], ["--line", "sha256:" + "9" * 64],
                                  ["--data-dir", "d", "--line", "9" * 64],
                                  ["--data-dir", "d", "--line", "sha256:short"]])
def test_show_proof_exits_2_on_bad_arguments(argv, capsys):
    from scripts.show_proof import main

    assert main(argv, request=serve()) == 2


def test_lines_for_holds_no_line_for_a_span_with_no_hash_when_the_page_text_changed():
    from scripts.show_proof import lines_for

    line = {"text_sha256": text_sha256(PAGE), "readers": [
        {"spans": [{"role": "quote", "line": 3, "length": 11},
                   {"role": "header", "line": 2, "length": 22}]}]}
    assert [role for role, _ in lines_for(PAGE, line)] == ["quote", "header"]
    assert all(text is not None for _, text in lines_for(PAGE, line))
    assert lines_for(CHANGED, line) == [("quote", None), ("header", None)]
