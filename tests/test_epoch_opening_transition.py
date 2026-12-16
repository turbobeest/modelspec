"""MODEL-646, phase 6: epoch-opening held-listing transition rule (section 9.11) and private
diagnostic tool (section 10, ``scripts/check_held_listings.py``).

Tests cover:
- ``upcoming_epoch_root`` before, on, and after a scheduled future ``since`` day;
- before ``since`` day, both an old-epoch held listing and a re-read upcoming-epoch listing resolve;
- on ``since`` day, a held listing that was re-read resolves while one that was not fails the build
  with counts and fixed phrases only (no subject ID or value);
- ``prove(..., upcoming_epoch=True)`` reads in the upcoming epoch before ``since`` day, produces a
  proof block accepted by ``proof_record.proof_problem`` both before and on ``since`` day, and logs
  refusals in the upcoming epoch;
- ``scripts/check_held_listings.py`` names unresolved listings on private data, previews a future
  opening day with ``--as-of``, and simulates opening a facet in memory with ``--open-facet``.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, date, datetime, timedelta

import pytest

from decision import cited_change as gate
from decision import held_list, hold_evidence, proof_gate, registry, repo_load
from decision.cited_reader import (
    ATTEMPTS_FILE,
    Reader,
    epoch_root,
    future_epoch_roots,
    next_epoch_root,
    upcoming_epoch_root,
)
from decision.model import fact_verification_value, value_hash
from decision.proof_record import proof_problem
from decision.quarantine_clearing import AttemptLog
from decision.retention import using_data_dir
from decision.snapshot import SnapshotBuildError, _Compiler, collect_repo
from scripts import check_held_listings
from tests.test_proof_gate import (
    FACET,
    PAGE,
    PROVED,
    SUBJECT,
    Acme,
    close_facet,
    open_facet,
    wrapped,
)

BEFORE = date(2026, 12, 10)
OPEN_DAY = date(2026, 12, 12)
AFTER = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


def _refusal_entry(data: Acme, *, epoch: str, at: datetime, reason: str = "not_first_party"):
    fact = gate.lookup(SUBJECT, FACET, data.root).fact
    vh = value_hash(fact_verification_value(fact))
    ref = hold_evidence.refusal_line(
        subject=SUBJECT, facet=FACET, value_hash=vh, reason=reason,
        epoch=epoch, source_id="s1", fetched=False, at=at,
    )
    hold_evidence.log_refusal(ref, data_dir=data.root)
    raw = json.dumps(ref, sort_keys=True, ensure_ascii=False)
    listing = held_list.line(
        subject=SUBJECT, facet=FACET, value_hash=vh, reason="refused",
        attempt_line=raw, at=at,
    )
    return listing, raw


def _write_held(data: Acme, entries: list[dict]) -> None:
    path = data.root / held_list.HELD_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(held_list.dumps(e) for e in entries) + "\n", encoding="utf-8")


def test_upcoming_epoch_root_lifecycle(monkeypatch) -> None:
    # A facet with no proof block or a pending proof block has no upcoming epoch;
    # all ten shipped proof facets schedule theirs.
    assert upcoming_epoch_root("model.weights_openness", BEFORE) is None
    with pytest.MonkeyPatch.context() as mp:
        close_facet(mp, "model.input_modalities")
        assert upcoming_epoch_root("model.input_modalities", BEFORE) is None
    assert upcoming_epoch_root(FACET, BEFORE) == "def3"
    assert upcoming_epoch_root(FACET, date(2026, 12, 18)) is None
    for yn in (
        "feature.tool_calling",
        "feature.structured_output",
        "feature.effort_controls",
        "feature.batch",
        "feature.streaming",
    ):
        assert upcoming_epoch_root(yn, date(2026, 12, 18)) == "def2", yn
        assert upcoming_epoch_root(yn, date(2026, 12, 19)) is None, yn
    assert upcoming_epoch_root("model.release_date", date(2026, 12, 19)) == "def2"
    assert upcoming_epoch_root("model.release_date", date(2026, 12, 20)) is None
    for set_facet in ("model.input_modalities", "model.output_modalities"):
        assert upcoming_epoch_root(set_facet, date(2026, 12, 20)) == "def2", set_facet
        assert upcoming_epoch_root(set_facet, date(2026, 12, 21)) is None, set_facet
    open_facet(monkeypatch, FACET, since=OPEN_DAY)
    assert epoch_root(FACET, BEFORE) == "def2"
    assert upcoming_epoch_root(FACET, BEFORE) == "def3"
    assert epoch_root(FACET, OPEN_DAY) == "def3"
    assert upcoming_epoch_root(FACET, OPEN_DAY) is None
    assert epoch_root(FACET, AFTER) == "def3"
    assert upcoming_epoch_root(FACET, AFTER) is None


def test_held_listing_transition_before_and_on_opening_day(tmp_path, monkeypatch) -> None:
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET, since=OPEN_DAY)

    # 1. An old def2 listing resolves before OPEN_DAY, then fails ON OPEN_DAY (counts only).
    old_listing, _ = _refusal_entry(
        data, epoch="def2", at=datetime(2026, 12, 8, 12, tzinfo=UTC)
    )
    _write_held(data, [old_listing])

    with using_data_dir(data.root):
        fact = gate.lookup(SUBJECT, FACET, data.root).fact
        log = AttemptLog.read(data.root / ATTEMPTS_FILE)
        refusals = hold_evidence.read_refusals(data.root / hold_evidence.REFUSALS_FILE)

        # Before OPEN_DAY: old def2 listing resolves.
        listed, problems = held_list.standing(
            [old_listing], fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
            log=log, verdicts={}, cutoff=BEFORE, refusals=refusals, at=BEFORE,
        )
        assert problems == [] and (SUBJECT, FACET) in listed

        # On OPEN_DAY: old def2 listing fails; build error carries counts and fixed phrases only.
        listed_open, problems_open = held_list.standing(
            [old_listing], fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
            log=log, verdicts={}, cutoff=OPEN_DAY, refusals=refusals, at=OPEN_DAY,
        )
        assert len(problems_open) == 1
        assert listed_open == set()

        inputs = collect_repo(data.root, private=False)
        inputs = inputs.__class__(
            **{**inputs.__dict__, "held": (old_listing,),
               "cited_refusal_lines": tuple(refusals)}
        )
        comp = _Compiler(inputs, registry.default(), None, as_of=OPEN_DAY)
        with pytest.raises(SnapshotBuildError) as exc:
            comp.held_listed()
        msg = str(exc.value)
        assert "1 listing(s) do not resolve" in msg
        assert SUBJECT not in msg
        assert FACET not in msg

        # 2. Re-read / re-list in upcoming def3 before OPEN_DAY: resolves before & on OPEN_DAY.
        new_listing, _ = _refusal_entry(
            data, epoch="def3", at=datetime(2026, 12, 10, 12, tzinfo=UTC)
        )
        _write_held(data, [old_listing, new_listing])
        refusals = hold_evidence.read_refusals(data.root / hold_evidence.REFUSALS_FILE)

        for day in (BEFORE, OPEN_DAY, AFTER):
            listed_d, probs_d = held_list.standing(
                [old_listing, new_listing],
                fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
                log=log, verdicts={}, cutoff=day, refusals=refusals, at=day,
            )
            assert probs_d == [], day
            assert (SUBJECT, FACET) in listed_d, day


def test_prove_upcoming_epoch_files_proof_and_logs_refusal_in_upcoming_epoch(
    tmp_path, monkeypatch
) -> None:
    data = Acme(tmp_path, monkeypatch)
    today = datetime.now(UTC).date()
    future_open = today + timedelta(days=5)
    open_facet(monkeypatch, FACET, since=future_open)

    # Without upcoming_epoch, prove refuses before future_open because fact_epoch is def2.
    readers = [
        Reader("codex-test", "openai", "1.0", lambda _p: wrapped(PROVED)),
        Reader("claude-test", "anthropic", "1.0", lambda _p: wrapped(PROVED)),
    ]
    res_plain = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=readers,
        page=(PAGE, ("https://docs.acme.example/models/widget-7b",)),
        own_page=True,
    )
    assert res_plain.outcome == "refused" and res_plain.reason == "template_not_open"

    # With upcoming_epoch=True before future_open, prove reads in def3 and builds a proof block.
    res = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=readers,
        page=(PAGE, ("https://docs.acme.example/models/widget-7b",)),
        own_page=True, upcoming_epoch=True,
    )
    assert res.outcome == "cited_change", (res.outcome, res.reason, res.detail)
    rec = res.record
    assert rec["derivation"]["cited_change"]["epoch"] == "def3"

    # That proof block passes proof_problem BOTH before future_open (today) and ON future_open.
    fact = {
        "facet": FACET, "value": rec["value"], "state": rec["state"],
        "sources": [rec["source"]], "derivation": rec["derivation"],
    }
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {"s1": "https://docs.acme.example/models/widget-7b"}
    with using_data_dir(data.root):
        assert proof_problem(fact, SUBJECT, log=log, verdicts={}, sources=sources,
                             cutoff=today, refusals=()) is None
        assert proof_problem(fact, SUBJECT, log=log, verdicts={}, sources=sources,
                             cutoff=future_open, refusals=()) is None

    # On future_open itself, upcoming_epoch=True is refused (no longer upcoming).
    res_on = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=readers,
        page=(PAGE, ("https://docs.acme.example/models/widget-7b",)),
        now=datetime(future_open.year, future_open.month, future_open.day, 10, tzinfo=UTC),
        own_page=True, upcoming_epoch=True,
    )
    assert res_on.outcome == "refused" and res_on.reason == "template_not_open"


def test_prove_upcoming_epoch_logs_pre_read_refusal_under_upcoming_epoch(
    tmp_path, monkeypatch
) -> None:
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET, since=OPEN_DAY)
    before_dt = datetime(2026, 12, 10, 10, tzinfo=UTC)
    readers = [
        Reader("codex-test", "openai", "1.0", lambda _p: wrapped(PROVED)),
        Reader("claude-test", "anthropic", "1.0", lambda _p: wrapped(PROVED)),
    ]

    # Unknown source triggers a pre-read refusal -> refusal line carries epoch "def3".
    res = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="missing-source", readers=readers,
        now=before_dt, upcoming_epoch=True,
    )
    assert res.outcome == "refused" and res.reason == "registry_lookup_failed"
    refusals = hold_evidence.read_refusals(data.root / hold_evidence.REFUSALS_FILE)
    assert refusals and json.loads(refusals[-1])["epoch"] == "def3"


def test_check_held_listings_names_unresolved_and_supports_as_of_and_open_facet(
    tmp_path, monkeypatch, capsys
) -> None:
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET, since=OPEN_DAY)
    old_listing, _ = _refusal_entry(
        data, epoch="def2", at=datetime(2026, 12, 8, 12, tzinfo=UTC)
    )
    _write_held(data, [old_listing])

    # Before OPEN_DAY: exit 0, 0 unresolved.
    rc_before = check_held_listings.main([
        "--data-dir", str(data.root), "--as-of", BEFORE.isoformat(), "--json"
    ])
    assert rc_before == 0
    out_before = json.loads(capsys.readouterr().out)
    assert out_before["unresolved_count"] == 0 and out_before["standing"] == 1

    # On OPEN_DAY: exit 1, names exact subject and facet.
    rc_open = check_held_listings.main([
        "--data-dir", str(data.root), "--as-of", OPEN_DAY.isoformat(), "--json"
    ])
    assert rc_open == 1
    out_open = json.loads(capsys.readouterr().out)
    assert out_open["unresolved_count"] == 1
    assert out_open["unresolved"][0]["subject"] == SUBJECT
    assert out_open["unresolved"][0]["facet"] == FACET
    assert out_open["unresolved"][0]["evidence_epoch"] == "def2"
    assert out_open["unresolved"][0]["allowed_epochs"] == ["def3"]

    # Bad facet for --open-facet exits 2.
    rc_bad = check_held_listings.main([
        "--data-dir", str(data.root), "--open-facet", "not.a.proof.facet"
    ])
    assert rc_bad == 2


def test_historical_as_of_build_resolves_pre_opening_listing_after_epoch_opens(
    tmp_path, monkeypatch
) -> None:
    """After def3 opens on OPEN_DAY (<= today), both snapshot_compiler and repo_load
    still resolve an old def2 listing when building a historical as_of=BEFORE snapshot,
    while rejecting it for as_of=OPEN_DAY and as_of=None."""
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET, since=OPEN_DAY)
    assert next_epoch_root(FACET, BEFORE) == "def3"
    assert next_epoch_root(FACET, OPEN_DAY) is None

    old_listing, _ = _refusal_entry(
        data, epoch="def2", at=datetime(2026, 12, 8, 12, tzinfo=UTC)
    )
    _write_held(data, [old_listing])
    refusals = hold_evidence.read_refusals(data.root / hold_evidence.REFUSALS_FILE)

    with using_data_dir(data.root):
        # 1. repo_load._held_standing at historical as_of=BEFORE resolves; at OPEN_DAY fails.
        stood_before = repo_load._held_standing(
            data.root, data.root / "models", private=True, as_of=BEFORE
        )
        assert (SUBJECT, FACET) in stood_before

        with pytest.raises(repo_load.LoadError) as load_exc:
            repo_load._held_standing(
                data.root, data.root / "models", private=True, as_of=OPEN_DAY
            )
        assert "1 listing(s) do not resolve" in str(load_exc.value)
        assert SUBJECT not in str(load_exc.value)

        # 2. _Compiler.held_listed at historical as_of=BEFORE resolves; at OPEN_DAY fails.
        inputs = collect_repo(data.root, private=False)
        inputs = inputs.__class__(
            **{**inputs.__dict__, "held": (old_listing,),
               "cited_refusal_lines": tuple(refusals)}
        )
        comp_before = _Compiler(inputs, registry.default(), None, as_of=BEFORE)
        assert (SUBJECT, FACET) in comp_before.held_listed()

        comp_open = _Compiler(inputs, registry.default(), None, as_of=OPEN_DAY)
        with pytest.raises(SnapshotBuildError) as snap_exc:
            comp_open.held_listed()
        assert "1 listing(s) do not resolve" in str(snap_exc.value)
        assert SUBJECT not in str(snap_exc.value)


def test_check_held_listings_refuses_public_checkout_and_missing_private_markers(
    tmp_path, capsys
) -> None:
    from schema.data_source import REPO_ROOT

    # Public modelspec checkout must be refused with non-zero exit and empty stdout.
    rc_pub = check_held_listings.main(["--data-dir", str(REPO_ROOT)])
    captured = capsys.readouterr()
    assert rc_pub == 2
    assert captured.out == ""
    assert "refusing" in captured.err

    # Even a directory with verification/held.jsonl but no private source-terms.json is refused.
    fake = tmp_path / "not-private"
    (fake / "verification").mkdir(parents=True)
    (fake / held_list.HELD_FILE).write_text(
        json.dumps({"subject": SUBJECT, "facet": FACET, "line": "sha256:" + "0" * 64}) + "\n",
        encoding="utf-8",
    )
    rc_missing = check_held_listings.main(["--data-dir", str(fake)])
    captured2 = capsys.readouterr()
    assert rc_missing == 2
    assert captured2.out == ""
    assert SUBJECT not in captured2.err and "0" * 64 not in captured2.err


def test_future_epoch_roots_and_multi_epoch_historical_as_of_resolution(
    tmp_path, monkeypatch
) -> None:
    """A facet with multiple epoch_versions (model.context_window: def2 on 2026-11-27, def3 on
    2026-12-18) allows all scheduled future epochs on historical as_of builds (e.g. 2026-10-14),
    so a def3 held listing resolves under historical builds, today, and on opening day, while an
    old def2 listing still fails on opening day and an unregistered epoch (def99) fails always."""
    historical = date(2026, 10, 14)
    pre_open = date(2026, 12, 15)
    open_day = date(2026, 12, 18)

    # 1. future_epoch_roots & next_epoch_root on the shipped multi-epoch facet.
    assert future_epoch_roots(FACET, historical) == ("def2", "def3")
    assert future_epoch_roots(FACET, pre_open) == ("def3",)
    assert future_epoch_roots(FACET, open_day) == ()
    assert future_epoch_roots(FACET, "not-a-date") == ()
    assert future_epoch_roots("no.such.facet", historical) == ()
    assert next_epoch_root(FACET, historical) == "def2"
    assert next_epoch_root(FACET, pre_open) == "def3"
    assert next_epoch_root(FACET, open_day) is None

    # 2. _allowed_epochs on a plain fact across all three dates.
    plain = {"facet": FACET, "value": 131072, "state": "known"}
    assert held_list._allowed_epochs(plain, at=historical) == ("initial", "def2", "def3")
    assert held_list._allowed_epochs(plain, at=pre_open) == ("def2", "def3")
    assert held_list._allowed_epochs(plain, at=open_day) == ("def3",)

    # 3. def3 listing resolves on historical, pre_open, and open_day; def2 fails on open_day;
    #    bogus def99 fails on ALL three dates.
    data = Acme(tmp_path, monkeypatch)
    def3_listing, _ = _refusal_entry(
        data, epoch="def3", at=datetime(2026, 12, 15, 12, tzinfo=UTC)
    )
    def2_listing, _ = _refusal_entry(
        data, epoch="def2", at=datetime(2026, 12, 8, 12, tzinfo=UTC)
    )
    bogus_listing, _ = _refusal_entry(
        data, epoch="def99", at=datetime(2026, 12, 15, 12, tzinfo=UTC)
    )

    with using_data_dir(data.root):
        fact = gate.lookup(SUBJECT, FACET, data.root).fact
        log = AttemptLog.read(data.root / ATTEMPTS_FILE)
        refusals = hold_evidence.read_refusals(data.root / hold_evidence.REFUSALS_FILE)

        # def3 listing resolves across all three dates (held_list, repo_load, and _Compiler).
        _write_held(data, [def3_listing])
        inputs = collect_repo(data.root, private=False)
        inputs = inputs.__class__(
            **{**inputs.__dict__, "held": (def3_listing,),
               "cited_refusal_lines": tuple(refusals)}
        )
        for day in (historical, pre_open, open_day):
            listed, probs = held_list.standing(
                [def3_listing],
                fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
                log=log, verdicts={}, cutoff=day, refusals=refusals, at=day,
            )
            assert probs == [] and (SUBJECT, FACET) in listed, day
            assert (SUBJECT, FACET) in repo_load._held_standing(
                data.root, data.root / "models", private=True, as_of=day
            ), day
            comp = _Compiler(inputs, registry.default(), None, as_of=day)
            assert (SUBJECT, FACET) in comp.held_listed(), day

        # Old def2 listing still fails on open_day (strictly fail-closed).
        listed_old, probs_old = held_list.standing(
            [def2_listing],
            fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
            log=log, verdicts={}, cutoff=open_day, refusals=refusals, at=open_day,
        )
        assert len(probs_old) == 1 and listed_old == set()

        # Bogus epoch def99 fails on ALL three dates.
        for day in (historical, pre_open, open_day):
            listed_bad, probs_bad = held_list.standing(
                [bogus_listing],
                fact_at=lambda s, f: fact if (s, f) == (SUBJECT, FACET) else None,
                log=log, verdicts={}, cutoff=day, refusals=refusals, at=day,
            )
            assert len(probs_bad) == 1 and listed_bad == set(), day
