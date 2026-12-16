"""MODEL-646 remaining local gaps (offline, synthetic fixtures only):

1. Fill-loop step 3 §8.6 five-condition ``not_disclosed`` evaluator
   (``scripts/fill_loop/not_disclosed.py``): every condition missing alone blocks eligibility.
2. Multi-page silence re-read and change detection
   (``decision.cited_change.reread_required``, ``reread_silences_required``, ``reread``,
   ``reread_silences``).
3. Type 3 YAML ``datetime.date`` normalization in ``decision/repo_load.py`` and
   ``decision/cited_change.py:lookup`` (Controller Note #33).
4. Open-facet preflight investigation on ruled, cleared and released facts using offline
   synthetic fixtures only (Controller Note #43).
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from decision import cited_change as gate
from decision import held_list, hold_evidence, proof_gate, registry, repo_load
from decision.cited_change import (
    HELD_FOR_OWNER,
    MAX_PAGE_CHARS,
    reread,
    reread_required,
    reread_silences,
    reread_silences_required,
)
from decision.cited_reader import TEMPLATE_V2, sha256, text_sha256
from decision.model import value_hash
from decision.proof import STALE_KIND
from decision.proof_record import PROOF_RULE, proof_problem
from decision.quarantine_clearing import AttemptLog, line_hash
from decision.retention import using_data_dir
from decision.snapshot import build_snapshot, collect_repo, load_snapshot_bytes
from decision.verify import VerificationLog
from scripts import check_held_listings, cited_offering
from scripts.fill_loop import config as fl_config
from scripts.fill_loop.hosts import Location
from scripts.fill_loop.not_disclosed import check_not_disclosed
from tests.test_proof_gate import (
    EPOCH,
    FACET,
    OTHER_URL,
    PAGE,
    PROVED,
    QUIET_PAGE,
    SILENT,
    SUBJECT,
    URL,
    Acme,
    open_facet,
    pair,
    serve,
)
from tests.test_reader_template_v2 import answering

TODAY = date(2026, 12, 16)
HEX64 = "a" * 64
QUIET_PAGE_2 = QUIET_PAGE.replace(b"gardens", b"harbours")
QUIET_PAGE_2_MOD = QUIET_PAGE_2.replace(b"harbours", b"canals")
SHORT_PAGE = b"<html><body><h1>Widget 7B</h1><p>Loading...</p></body></html>"
TRUNCATED_PAGE = (
    b"<html><body><h1>Widget 7B</h1><p>"
    + (b"Widget 7B answers general questions about astronomy. " * ((MAX_PAGE_CHARS // 40) + 50))
    + b"</p></body></html>"
)
RELEASE_PAGE = b"<html><body><h1>Widget 7B</h1><p>Released March 5, 2026.</p></body></html>"
RELEASE_PROVED = {"quote": "Released March 5, 2026", "support": [], "value": "2026-03-05"}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def families(monkeypatch):
    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


@pytest.fixture
def fl_cfg():
    root = Path(__file__).resolve().parent.parent
    return fl_config.load(root, registry.default())


def _addr(address: str, *, decision: str = "known", reason: str | None = None,
          source_id: str | None = None, host: str = "docs.acme.example",
          classed: bool = True) -> dict:
    return {
        "address": address,
        "host": host,
        "classed": classed,
        "decision": decision,
        "reason": reason,
        "source_id": source_id,
    }


def _search_done(model: str, rung: str, addresses: list[dict], *,
                 at: str = "2026-12-15T10:00:00Z") -> dict:
    return {
        "schema": 1,
        "step": "search_done",
        "at": at,
        "run": "r1",
        "search": f"s-{rung}",
        "model": model,
        "rung": rung,
        "addresses": addresses,
        "dropped": 0,
        "credits": 2,
    }


def _silence_line(
    url: str,
    *,
    subject: str = SUBJECT,
    facet: str = FACET,
    epoch: str = EPOCH,
    at: str = "2026-12-15T12:00:00+00:00",
    outcome: str = "silence",
    agreed: bool | None = True,
    kind: str | None = "silent",
    readers: list[dict] | None = None,
    template: str | None = TEMPLATE_V2,
    page_sha256: str | None = None,
    text_sha256_hex: str | None = None,
) -> str:
    if readers is None:
        readers = [
            {
                "reader_id": "reader-a",
                "family": "family-a",
                "version": "1.0",
                "value": None,
                "reader_value": None,
                "proof": "silent",
                "reason": None,
                "check": None,
                "rule": "tokens@1",
                "spans": [],
            },
            {
                "reader_id": "reader-b",
                "family": "family-b",
                "version": "1.0",
                "value": None,
                "reader_value": None,
                "proof": "silent",
                "reason": None,
                "check": None,
                "rule": "tokens@1",
                "spans": [],
            },
        ]
    entry: dict = {
        "subject": subject,
        "facet": facet,
        "url": url,
        "epoch": epoch,
        "page_sha256": page_sha256 or sha256(f"page:{url}"),
        "text_sha256": text_sha256_hex or sha256(f"text:{url}"),
        "prompt_sha256": "c" * 64,
        "region_sha256": "d" * 64,
        "at": at,
        "complete": True,
        "harness": True,
        "agreed": agreed,
        "agreed_value": None,
        "readers": readers,
        "outcome": outcome,
    }
    if template is not None:
        entry["template"] = template
    if kind is not None:
        entry["kind"] = kind
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def _baseline_not_disclosed_inputs(fl_cfg):
    rungs = fl_cfg.facts[FACET].ladder
    search_lines = [
        _search_done(SUBJECT, rungs[0], [_addr(URL, source_id="s1")]),
        _search_done(SUBJECT, rungs[1], [_addr(OTHER_URL, source_id="s2")]),
        *(_search_done(SUBJECT, r, []) for r in rungs[2:]),
    ]
    raw_lines = [
        _silence_line(URL, at="2026-12-15T12:00:00+00:00"),
        _silence_line(OTHER_URL, at="2026-12-15T12:05:00+00:00"),
    ]
    return dict(
        model=SUBJECT,
        facet=FACET,
        epoch=EPOCH,
        config=fl_cfg,
        locs=(Location("docs.acme.example", "/"),),
        classified=frozenset({"docs.acme.example"}),
        search_lines=search_lines,
        attempt_log=AttemptLog(raw_lines),
        refusals=(),
        source_urls={"s1": URL, "s2": OTHER_URL},
        today=TODAY,
    )


# ── 1. Fill-loop step 3 §8.6 five-condition evaluator ──────────────────────────────────────────


def test_section_8_6_all_five_conditions_met_is_eligible(fl_cfg):
    res = check_not_disclosed(**_baseline_not_disclosed_inputs(fl_cfg))
    assert res.eligible is True
    assert res.missing_conditions == ()
    assert res.silent_urls == (URL, OTHER_URL)
    assert res.silent_source_ids == ("s1", "s2")
    assert res.first_rung_urls == (URL,)
    assert res.blocked_reasons == ()


def test_section_8_6_condition_1_missing_or_stale_ladder_rung_blocks(fl_cfg):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    kw["search_lines"] = kw["search_lines"][:-1]  # last rung missing
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert "ladder_search_incomplete" in res.missing_conditions

    kw_stale = _baseline_not_disclosed_inputs(fl_cfg)
    kw_stale["search_lines"][-1]["at"] = "2026-08-01T10:00:00Z"  # > 90 days old
    res_stale = check_not_disclosed(**kw_stale)
    assert res_stale.eligible is False
    assert "ladder_search_incomplete" in res_stale.missing_conditions


def test_section_8_6_condition_2_first_rung_unread_or_single_page_blocks(fl_cfg):
    # Two silent pages on later rungs, but first rung (model_page) was never read.
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    p3 = "https://docs.acme.example/models/widget-7b/overview"
    kw["search_lines"][2]["addresses"] = [_addr(p3, source_id="s3")]
    kw["source_urls"] = {"s1": URL, "s2": OTHER_URL, "s3": p3}
    kw["attempt_log"] = AttemptLog([
        _silence_line(OTHER_URL, at="2026-12-15T12:00:00+00:00"),
        _silence_line(p3, at="2026-12-15T12:05:00+00:00"),
    ])
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert res.missing_conditions == ("first_rung_unread",)

    # First rung read, but only 1 official page read overall.
    kw_one = _baseline_not_disclosed_inputs(fl_cfg)
    kw_one["attempt_log"] = AttemptLog([_silence_line(URL)])
    res_one = check_not_disclosed(**kw_one)
    assert res_one.eligible is False
    assert res_one.missing_conditions == ("fewer_than_two_silences",)


def test_section_8_6_condition_3_truncated_or_too_short_disqualifies_and_recovers(fl_cfg):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    ref = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash="sha256:" + "0" * 64,
        reason="page_too_short",
        epoch=EPOCH,
        source_id="s2",
        fetched=True,
        at=datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC),
    )
    kw["refusals"] = [json.dumps(ref, sort_keys=True, ensure_ascii=False)]
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert "fewer_than_two_silences" in res.missing_conditions
    assert "page_blocked" in res.missing_conditions
    assert "refusal:page_too_short" in res.blocked_reasons

    # After a later clean silence read of s2 (12:15 > 12:05), both conditions 3 and 4 recover.
    kw["attempt_log"] = AttemptLog([
        *kw["attempt_log"].lines,
        _silence_line(OTHER_URL, at="2026-12-15T12:15:00+00:00"),
    ])
    res_recovered = check_not_disclosed(**kw)
    assert res_recovered.eligible is True
    assert res_recovered.blocked_reasons == ()


def test_section_8_6_distinct_content_and_refusal_url_or_renamed_sid(fl_cfg):
    # Two URLs with identical page_sha256 or identical text_sha256 cannot count as two silences.
    kw_dup_page = _baseline_not_disclosed_inputs(fl_cfg)
    kw_dup_page["attempt_log"] = AttemptLog([
        _silence_line(URL, at="2026-12-15T12:00:00+00:00", page_sha256=HEX64),
        _silence_line(OTHER_URL, at="2026-12-15T12:05:00+00:00", page_sha256=HEX64),
    ])
    res_dup_page = check_not_disclosed(**kw_dup_page)
    assert res_dup_page.eligible is False
    assert "fewer_than_two_silences" in res_dup_page.missing_conditions

    kw_dup_text = _baseline_not_disclosed_inputs(fl_cfg)
    kw_dup_text["attempt_log"] = AttemptLog([
        _silence_line(URL, at="2026-12-15T12:00:00+00:00", text_sha256_hex=HEX64),
        _silence_line(OTHER_URL, at="2026-12-15T12:05:00+00:00", text_sha256_hex=HEX64),
    ])
    res_dup_text = check_not_disclosed(**kw_dup_text)
    assert res_dup_text.eligible is False
    assert "fewer_than_two_silences" in res_dup_text.missing_conditions

    # Refusal logged under an alias source_id resolving to OTHER_URL still disqualifies OTHER_URL.
    kw_alias = _baseline_not_disclosed_inputs(fl_cfg)
    kw_alias["source_urls"] = {"s1": URL, "s2": OTHER_URL, "s2-alias": OTHER_URL}
    ref_alias = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash="sha256:" + "0" * 64,
        reason="page_truncated",
        epoch=EPOCH,
        source_id="s2-alias",
        fetched=True,
        at=datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC),
    )
    kw_alias["refusals"] = [json.dumps(ref_alias, sort_keys=True, ensure_ascii=False)]
    res_alias = check_not_disclosed(**kw_alias)
    assert res_alias.eligible is False
    assert "fewer_than_two_silences" in res_alias.missing_conditions
    assert "refusal:page_truncated" in res_alias.blocked_reasons

    # Refusal whose source_id was renamed/deleted from source_urls fails closed.
    kw_renamed = _baseline_not_disclosed_inputs(fl_cfg)
    ref_renamed = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash="sha256:" + "0" * 64,
        reason="page_too_short",
        epoch=EPOCH,
        source_id="s2-deleted",
        fetched=True,
        at=datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC),
    )
    kw_renamed["refusals"] = [json.dumps(ref_renamed, sort_keys=True, ensure_ascii=False)]
    res_renamed = check_not_disclosed(**kw_renamed)
    assert res_renamed.eligible is False
    assert "fewer_than_two_silences" in res_renamed.missing_conditions
    assert "page_blocked" in res_renamed.missing_conditions

    # Earlier clean silence followed by a newer refused silence disqualifies the page.
    kw_regressed = _baseline_not_disclosed_inputs(fl_cfg)
    kw_regressed["attempt_log"] = AttemptLog([
        _silence_line(URL, at="2026-12-15T12:00:00+00:00"),
        _silence_line(OTHER_URL, at="2026-12-15T12:01:00+00:00"),
        _silence_line(OTHER_URL, at="2026-12-15T12:05:00+00:00"),
    ])
    ref_latest = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash="sha256:" + "0" * 64,
        reason="page_too_short",
        epoch=EPOCH,
        source_id="s2",
        fetched=True,
        at=datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC),
    )
    kw_regressed["refusals"] = [json.dumps(ref_latest, sort_keys=True, ensure_ascii=False)]
    res_regressed = check_not_disclosed(**kw_regressed)
    assert res_regressed.eligible is False
    assert "fewer_than_two_silences" in res_regressed.missing_conditions
    assert "page_blocked" in res_regressed.missing_conditions


@pytest.mark.parametrize("skip_reason, blocks", [
    ("host_unclassed", True),
    ("new_host", True),
    ("not_lab_authored", False),
    ("excluded_source", False),
    ("over_rung_limit", False),
])
def test_section_8_6_condition_4_blocked_page_vs_benign_skip(fl_cfg, skip_reason, blocks):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    kw["search_lines"][2]["addresses"] = [
        _addr(
            "https://other.acme.example/spec",
            host="other.acme.example",
            classed=False,
            decision="skipped",
            reason=skip_reason,
        )
    ]
    res = check_not_disclosed(**kw)
    assert res.eligible is (not blocks)
    assert ("page_blocked" in res.missing_conditions) is blocks


@pytest.mark.parametrize("refusal_reason", [
    "engine_reader_reads",
    "redirect_to_cite_only_host",
    "redirect_to_retaining_host",
    "host_unreadable",
    "page_reads_exhausted",
])
def test_section_8_6_condition_4_fails_closed_on_any_uncleared_refusal(fl_cfg, refusal_reason):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    ref = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash="sha256:" + "0" * 64,
        reason=refusal_reason,
        epoch=EPOCH,
        source_id="s2",
        fetched=True,
        at=datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC),
    )
    kw["refusals"] = [json.dumps(ref, sort_keys=True, ensure_ascii=False)]
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert "page_blocked" in res.missing_conditions
    assert f"refusal:{refusal_reason}" in res.blocked_reasons

    # A strictly later clean silence read of s2 clears the refusal.
    kw["attempt_log"] = AttemptLog([
        *kw["attempt_log"].lines,
        _silence_line(OTHER_URL, at="2026-12-15T12:15:00+00:00"),
    ])
    res_cleared = check_not_disclosed(**kw)
    assert res_cleared.eligible is True
    assert res_cleared.blocked_reasons == ()


def test_section_8_6_condition_4_unclassed_open_candidate_blocks(fl_cfg):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    kw["search_lines"][2]["addresses"] = [
        _addr(
            "https://unclassed.acme.example/models/widget-7b",
            host="unclassed.acme.example",
            classed=False,
            decision="candidate",
            reason=None,
        )
    ]
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert "page_blocked" in res.missing_conditions
    assert "search:host_unclassed" in res.blocked_reasons


def test_section_8_6_omitted_source_urls_and_two_resolved_source_ids_required(fl_cfg):
    # Omitting source_urls must not raise; source_ids on search_lines still resolve cleanly.
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    del kw["source_urls"]
    res_default = check_not_disclosed(**kw)
    assert res_default.eligible is True
    assert res_default.silent_source_ids == ("s1", "s2")

    # Two distinct silent URLs where one has no resolved source_id must NOT be eligible.
    kw_unreg = _baseline_not_disclosed_inputs(fl_cfg)
    kw_unreg["search_lines"][1]["addresses"] = [_addr(OTHER_URL, source_id=None)]
    kw_unreg["source_urls"] = {"s1": URL}
    res_unreg = check_not_disclosed(**kw_unreg)
    assert res_unreg.eligible is False
    assert res_unreg.silent_urls == (URL, OTHER_URL)
    assert res_unreg.silent_source_ids == ("s1",)
    assert "fewer_than_two_source_ids" in res_unreg.missing_conditions


def test_section_8_6_and_prove_not_disclosed_later_nonsilent_read_cancels_silence(
    fl_cfg, tmp_path, monkeypatch
):
    # 1. check_not_disclosed: later counted @2 not_found read on OTHER_URL cancels earlier silence.
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    unproved_readers = [
        {
            "reader_id": "reader-a",
            "family": "family-a",
            "version": "1.0",
            "value": None,
            "reader_value": 128000,
            "proof": "unproved",
            "reason": "quote_not_on_page",
            "check": None,
            "rule": "tokens@1",
            "spans": [],
        },
        {
            "reader_id": "reader-b",
            "family": "family-b",
            "version": "1.0",
            "value": None,
            "reader_value": None,
            "proof": "silent",
            "reason": None,
            "check": None,
            "rule": "tokens@1",
            "spans": [],
        },
    ]
    later_not_found = _silence_line(
        OTHER_URL,
        at="2026-12-15T12:10:00+00:00",
        outcome="not_found",
        agreed=False,
        kind=None,
        readers=unproved_readers,
    )
    kw["attempt_log"] = AttemptLog([*kw["attempt_log"].lines, later_not_found])
    res_canceled = check_not_disclosed(**kw)
    assert res_canceled.eligible is False
    assert "fewer_than_two_silences" in res_canceled.missing_conditions
    assert res_canceled.silent_urls == (URL,)

    # 2. prove_not_disclosed: later counted @2 not_found read on s2 also cancels earlier silence.
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET)
    data.fact = {
        "facet": FACET,
        "value": None,
        "state": "unknown",
        "sources": [],
        "checked_sources": [],
    }
    data.write()
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 15, 12, 10, 0, tzinfo=UTC)
    out1 = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE}), now=t0, accept_not_disclosed=False,
    )
    assert out1.reason == "silent"
    out2 = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(SILENT, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2}), now=t1, accept_not_disclosed=False,
    )
    assert out2.reason == "silent"
    # Now s2 gets a later counted @2 non-silent read (not_found: bad quote + silence).
    bad_quote = {"quote": "definitely not on the page", "support": [], "value": 128000}
    out3 = proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(bad_quote, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2_MOD}), now=t2, accept_not_disclosed=False,
    )
    assert out3.reason == "not_found"

    res_gate = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=("s1", "s2"), now=t2,
    )
    assert res_gate.outcome == "refused" and res_gate.reason == "silent"
    assert "latest read" in res_gate.detail

    # Earlier not_found followed by a strictly newer clean silence on s2 succeeds.
    data_rec = Acme(tmp_path / "rec", monkeypatch)
    data_rec.fact = {
        "facet": FACET,
        "value": None,
        "state": "unknown",
        "sources": [],
        "checked_sources": [],
    }
    data_rec.write()
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE}), now=t0, accept_not_disclosed=False,
    ).reason == "silent"
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(bad_quote, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2}), now=t1, accept_not_disclosed=False,
    ).reason == "not_found"
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(SILENT, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2_MOD}), now=t2, accept_not_disclosed=False,
    ).reason == "silent"
    res_ok = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=("s1", "s2"), now=t2,
    )
    assert res_ok.changed is True and res_ok.record is not None


def test_section_8_6_condition_5_conflict_and_v1_epoch_block(fl_cfg):
    # Conflict between two proved values in the epoch blocks with waiting_outcome.
    kw_conflict = _baseline_not_disclosed_inputs(fl_cfg)
    conflict_readers = [
        {
            "reader_id": "reader-a",
            "family": "family-a",
            "version": "1.0",
            "value": 128000,
            "reader_value": 128000,
            "proof": "proved",
            "reason": None,
            "check": None,
            "rule": "tokens@1",
            "spans": [{"role": "quote", "line": 1, "length": 11}],
        },
        {
            "reader_id": "reader-b",
            "family": "family-b",
            "version": "1.0",
            "value": 256000,
            "reader_value": 256000,
            "proof": "proved",
            "reason": None,
            "check": None,
            "rule": "tokens@1",
            "spans": [{"role": "quote", "line": 2, "length": 11}],
        },
    ]
    conflict_raw = _silence_line(
        "https://docs.acme.example/models/widget-7b/conflict",
        at="2026-12-15T12:10:00+00:00",
        outcome="conflict",
        agreed=False,
        kind="conflict",
        readers=conflict_readers,
    )
    kw_conflict["attempt_log"] = AttemptLog([*kw_conflict["attempt_log"].lines, conflict_raw])
    res_conflict = check_not_disclosed(**kw_conflict)
    assert res_conflict.eligible is False
    assert "waiting_outcome" in res_conflict.missing_conditions

    # A template @1 line in the epoch blocks with epoch_not_v2.
    kw_v1 = _baseline_not_disclosed_inputs(fl_cfg)
    v1_raw = _silence_line(
        URL,
        at="2026-12-15T11:50:00+00:00",
        template=None,
        kind=None,
    )
    kw_v1["attempt_log"] = AttemptLog([v1_raw, *kw_v1["attempt_log"].lines])
    res_v1 = check_not_disclosed(**kw_v1)
    assert res_v1.eligible is False
    assert "epoch_not_v2" in res_v1.missing_conditions


def test_section_8_6_condition_5_waiting_found_by_one_or_conflict_blocks(fl_cfg):
    kw = _baseline_not_disclosed_inputs(fl_cfg)
    fbo_readers = [
        {
            "reader_id": "reader-a",
            "family": "family-a",
            "version": "1.0",
            "value": 128000,
            "reader_value": 128000,
            "proof": "proved",
            "reason": None,
            "check": None,
            "rule": "tokens@1",
            "spans": [{"role": "quote", "line": 1, "length": 11}],
        },
        {
            "reader_id": "reader-b",
            "family": "family-b",
            "version": "1.0",
            "value": None,
            "reader_value": None,
            "proof": "silent",
            "reason": None,
            "check": None,
            "rule": "tokens@1",
            "spans": [],
        },
    ]
    fbo_raw = _silence_line(
        "https://docs.acme.example/models/widget-7b/extra",
        at="2026-12-15T12:10:00+00:00",
        outcome="found_by_one",
        agreed=None,
        kind=None,
        readers=fbo_readers,
    )
    kw["attempt_log"] = AttemptLog([*kw["attempt_log"].lines, fbo_raw])
    res = check_not_disclosed(**kw)
    assert res.eligible is False
    assert "waiting_outcome" in res.missing_conditions

    # A stale line marking that found_by_one removes the block.
    stale_raw = json.dumps(
        {
            "template": TEMPLATE_V2,
            "kind": STALE_KIND,
            "harness": True,
            "own_fetch": True,
            "subject": SUBJECT,
            "facet": FACET,
            "epoch": EPOCH,
            "at": "2026-12-15T12:20:00+00:00",
            "stale": [line_hash(fbo_raw)],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    kw["attempt_log"] = AttemptLog([*kw["attempt_log"].lines, stale_raw])
    res_after_stale = check_not_disclosed(**kw)
    assert res_after_stale.eligible is True


# ── 2. Multi-page silence re-read and change detection ─────────────────────────────────────────


def _seed_multi_silence_card(data: Acme) -> dict:
    """Write a card with a multi-page ``silences`` proof block for QUIET_PAGE & QUIET_PAGE_2."""
    t1 = text_sha256(QUIET_PAGE)
    t2 = text_sha256(QUIET_PAGE_2)
    p1 = sha256(QUIET_PAGE)
    p2 = sha256(QUIET_PAGE_2)
    block = {
        "rule": PROOF_RULE,
        "decided_by": "Jamie 2026-12-09 (MODEL-646)",
        "template": TEMPLATE_V2,
        "read_date": "2026-12-15",
        "sha256": p1,
        "text_sha256": t1,
        "url": URL,
        "epoch": EPOCH,
        "agreement": "sha256:" + "1" * 64,
        "previous_value": None,
        "previous_sources": [],
        "resolved_urls": [],
        "readers": [],
        "silences": [
            {
                "source_id": "s1",
                "url": URL,
                "read_date": "2026-12-15",
                "sha256": p1,
                "text_sha256": t1,
                "agreement": "sha256:" + "1" * 64,
                "readers": [],
            },
            {
                "source_id": "s2",
                "url": OTHER_URL,
                "read_date": "2026-12-15",
                "sha256": p2,
                "text_sha256": t2,
                "agreement": "sha256:" + "2" * 64,
                "readers": [],
            },
        ],
    }
    data.fact = {
        "facet": FACET,
        "value": None,
        "state": "not_disclosed",
        "sources": [
            {
                "source_id": "s1",
                "snapshot_ref": f"sha256:{p1}",
                "retrieved_at": "2026-12-15T12:00:00+00:00",
                "cited_regions": ["page"],
            },
            {
                "source_id": "s2",
                "snapshot_ref": f"sha256:{p2}",
                "retrieved_at": "2026-12-15T12:05:00+00:00",
                "cited_regions": ["page"],
            },
        ],
        "derivation": {"cited_change": block},
    }
    data.write()
    return {"subject": SUBJECT, "facet": FACET}


def test_reread_silences_required_detects_exact_changed_pages(tmp_path, monkeypatch):
    data = Acme(tmp_path, monkeypatch)
    _seed_multi_silence_card(data)
    fact = data.fact
    # Byte-level churn (script tag) with identical visible text is NOT a change.
    churn = QUIET_PAGE_2.replace(b"</body>", b"<script>var ts=999;</script></body>")
    assert reread_required(fact, QUIET_PAGE, source_id="s1") is False
    assert reread_required(fact, churn, source_id="s2") is False
    assert reread_required(fact, QUIET_PAGE_2_MOD, source_id="s2") is True
    assert reread_silences_required(fact, {"s1": QUIET_PAGE, "s2": churn}) == ()
    assert reread_silences_required(fact, {"s1": QUIET_PAGE, "s2": QUIET_PAGE_2_MOD}) == ("s2",)
    assert reread_silences_required(fact, {"s1": QUIET_PAGE}) == ("s2",)


def test_reread_silences_current_changed_confirmed_and_flagged(tmp_path, monkeypatch):
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET)
    ref = _seed_multi_silence_card(data)

    # 1. Both pages unchanged -> current, zero reader calls.
    calls: list[str] = []
    res_current = reread_silences(
        ref,
        readers=pair(PROVED, PROVED, calls=calls),
        request=serve({URL: QUIET_PAGE, OTHER_URL: QUIET_PAGE_2}),
    )
    assert res_current.outcome == "current"
    assert calls == []

    # 2. Second page changes and still cleanly silent -> confirmed.
    res_conf = reread_silences(
        ref,
        readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE, OTHER_URL: QUIET_PAGE_2_MOD}),
    )
    assert res_conf.outcome == "confirmed"

    # 3. Second page changes to a short bot wall -> flagged page_too_short and refusal logged.
    res_short = reread_silences(
        ref,
        readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE, OTHER_URL: SHORT_PAGE}),
    )
    assert res_short.outcome == "flagged" and res_short.reason == "page_too_short"
    logged_refusals = [
        json.loads(line) for line in hold_evidence.read_refusals(
            data.root / hold_evidence.REFUSALS_FILE)
    ]
    assert any(
        r.get("reason") == "page_too_short" and r.get("source_id") == "s2"
        for r in logged_refusals
    )

    # 3b. Second page changes to a truncated page -> flagged page_truncated and refusal logged.
    data_trunc = Acme(tmp_path / "trunc", monkeypatch)
    ref_trunc = _seed_multi_silence_card(data_trunc)
    res_trunc = reread_silences(
        ref_trunc,
        readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE, OTHER_URL: TRUNCATED_PAGE}),
    )
    assert res_trunc.outcome == "flagged" and res_trunc.reason == "page_truncated"
    trunc_refusals = [
        json.loads(line) for line in hold_evidence.read_refusals(
            data_trunc.root / hold_evidence.REFUSALS_FILE)
    ]
    assert any(
        r.get("reason") == "page_truncated" and r.get("source_id") == "s2"
        for r in trunc_refusals
    )

    # 4. Second page changes and now proves 128000 -> changed with proof record!
    data_fresh = Acme(tmp_path / "fresh", monkeypatch)
    ref_fresh = _seed_multi_silence_card(data_fresh)
    res_changed = reread_silences(
        ref_fresh,
        readers=pair(PROVED, PROVED),
        request=serve({URL: QUIET_PAGE, OTHER_URL: PAGE}),
    )
    assert res_changed.outcome == "changed"
    assert res_changed.record is not None and res_changed.record["value"] == 128000

    # 5. Single-source reread() on multi-page silence block: current, confirmed, flagged, changed.
    res_single_cur = reread(
        ref_fresh,
        source_id="s2",
        readers=pair(PROVED, PROVED),
        request=serve({OTHER_URL: QUIET_PAGE_2}),
    )
    assert res_single_cur.outcome == "current"

    data_single = Acme(tmp_path / "single", monkeypatch)
    ref_single = _seed_multi_silence_card(data_single)
    res_single_conf = reread(
        ref_single,
        source_id="s2",
        readers=pair(SILENT, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2_MOD}),
    )
    assert res_single_conf.outcome == "confirmed"

    res_single_short = reread(
        ref_single,
        source_id="s2",
        readers=pair(SILENT, SILENT),
        request=serve({OTHER_URL: SHORT_PAGE}),
    )
    assert res_single_short.outcome == "flagged" and res_single_short.reason == "page_too_short"

    data_single_chg = Acme(tmp_path / "single_chg", monkeypatch)
    ref_single_chg = _seed_multi_silence_card(data_single_chg)
    res_single_chg = reread(
        ref_single_chg,
        source_id="s2",
        readers=pair(PROVED, PROVED),
        request=serve({OTHER_URL: PAGE}),
    )
    assert res_single_chg.outcome == "changed"
    assert res_single_chg.record is not None and res_single_chg.record["value"] == 128000


def test_reread_silences_refusal_paths(tmp_path, monkeypatch):
    # 1. Duplicate source_id in block["silences"] -> flagged not_a_cited_change.
    data_dup = Acme(tmp_path / "dup", monkeypatch)
    open_facet(monkeypatch, FACET)
    ref_dup = _seed_multi_silence_card(data_dup)
    silences = data_dup.fact["derivation"]["cited_change"]["silences"]
    silences[1] = {**silences[1], "source_id": "s1"}
    data_dup.write()
    res_dup = reread_silences(
        ref_dup, readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
    )
    assert res_dup.outcome == "flagged" and res_dup.reason == "not_a_cited_change"

    # 2. Unregistered source_id -> flagged registry_lookup_failed.
    data_unreg = Acme(tmp_path / "unreg", monkeypatch)
    ref_unreg = _seed_multi_silence_card(data_unreg)
    data_unreg.fact["derivation"]["cited_change"]["silences"][1]["source_id"] = "s-missing"
    data_unreg.write()
    res_unreg = reread_silences(
        ref_unreg, readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
    )
    assert res_unreg.outcome == "flagged" and res_unreg.reason == "registry_lookup_failed"

    # 3. Fewer than 2 silence entries -> flagged not_a_cited_change.
    data_one = Acme(tmp_path / "one", monkeypatch)
    ref_one = _seed_multi_silence_card(data_one)
    data_one.fact["derivation"]["cited_change"]["silences"] = [
        data_one.fact["derivation"]["cited_change"]["silences"][0]
    ]
    data_one.write()
    res_one = reread_silences(
        ref_one, readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
    )
    assert res_one.outcome == "flagged" and res_one.reason == "not_a_cited_change"

    # 4. Template not open on this facet -> flagged template_not_open.
    data_closed = Acme(tmp_path / "closed", monkeypatch)
    ref_closed = _seed_multi_silence_card(data_closed)
    monkeypatch.setattr(gate, "_reads_v2", lambda *a, **kw: False)
    res_closed = reread_silences(
        ref_closed,
        readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE, OTHER_URL: QUIET_PAGE_2}),
    )
    assert res_closed.outcome == "flagged" and res_closed.reason == "template_not_open"


def test_check_held_listings_propagates_source_kinds_for_multi_silence_end(tmp_path, monkeypatch):
    """scripts/check_held_listings.inspect passes source_kinds so an ended multi-page
    not_disclosed proof with an extra non-permitted checked source resolves cleanly."""
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET)
    # Add an extra non-permitted source (independent_evaluator) to sources.yaml.
    data.sources.append({
        "id": "s-board",
        "kind": "independent_evaluator",
        "url": "https://board.example/scores",
        "publisher": "board",
        "fetch": "conditional_http",
        "normaliser": "text-default",
        "cited_regions": [{"id": "page", "locator": {"kind": "page", "value": ""}}],
    })
    data.fact = {
        "facet": FACET,
        "value": None,
        "state": "unknown",
        "sources": [],
        "checked_sources": ["s-board"],
    }
    data.write()

    # Log a refusal and held listing at t0, then resolve via multi-page not_disclosed today.
    now = datetime.now(UTC).replace(microsecond=0)
    today = max(now.date(), held_list._known_now())
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    ref = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash=value_hash(None),
        reason="page_unreadable",
        epoch=EPOCH,
        source_id="s1",
        fetched=False,
        at=t0,
    )
    ref_raw = json.dumps(ref, sort_keys=True, ensure_ascii=False)
    ref_path = data.root / hold_evidence.REFUSALS_FILE
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    ref_path.write_text(ref_raw + "\n", encoding="utf-8")
    listing = {
        "rule": held_list.RULE,
        "subject": SUBJECT,
        "facet": FACET,
        "fact_id": f"{SUBJECT}#{FACET}",
        "reason": "refused",
        "line": line_hash(ref_raw),
        "value_hash": value_hash(None),
        "verdicts": [],
        "recorded_at": t0.isoformat(),
    }
    held_path = data.root / held_list.HELD_FILE
    held_path.write_text(json.dumps(listing, sort_keys=True) + "\n", encoding="utf-8")

    # Log clean silences on s1 and s2 at t1 > t0 and file the multi-page not_disclosed proof.
    t1 = now - timedelta(minutes=5)
    t2 = now
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1", readers=pair(SILENT, SILENT),
        request=serve({URL: QUIET_PAGE}), now=t1, accept_not_disclosed=False,
    ).reason == "silent"
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2", readers=pair(SILENT, SILENT),
        request=serve({OTHER_URL: QUIET_PAGE_2}), now=t2, accept_not_disclosed=False,
    ).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=("s1", "s2"), now=t2,
    )
    assert out.changed and out.record is not None
    cited_offering.apply(out, data_dir=data.root)

    # Preserve non-permitted checked_sources on the card and append the held-listing end row.
    card_path = data.root / "models" / "acme" / "widget-7b.md"
    raw_card = card_path.read_text(encoding="utf-8")
    front_text, body_text = raw_card.split("---", 2)[1:]
    front = yaml.safe_load(front_text)
    fact_row = next(f for f in front["facts"] if f["facet"] == FACET)
    fact_row["checked_sources"] = ["s-board"]
    card_path.write_text(
        f"---\n{yaml.safe_dump(front, sort_keys=False)}---{body_text}",
        encoding="utf-8",
    )
    VerificationLog(data.root / gate.VERIFICATION_LOG).append(
        held_list.end_row(entry=listing, fact=fact_row, on=today)
    )

    report = check_held_listings.inspect(data.root, as_of=today)
    assert report["ended"] == 1
    assert report["unresolved_count"] == 0


# ── 3. Type 3 YAML date normalization (Controller Note #33) ────────────────────────────────────


def test_repo_load_and_lookup_normalize_unquoted_yaml_dates(tmp_path, monkeypatch):
    data = Acme(tmp_path, monkeypatch)
    rel_facet = "model.release_date"
    open_facet(monkeypatch, rel_facet)
    data.fact = {
        "facet": rel_facet,
        "value": None,
        "state": "not_disclosed",
        "sources": [
            {
                "source_id": "s1",
                "snapshot_ref": "sha256:" + "0" * 64,
                "cited_regions": ["page"],
            }
        ],
        "checked_sources": [],
    }
    data.write()

    out = proof_gate.prove(
        subject=SUBJECT,
        facet=rel_facet,
        source_id="s1",
        readers=[
            answering("reader-a", RELEASE_PROVED),
            answering("reader-b", RELEASE_PROVED),
        ],
        request=serve({URL: RELEASE_PAGE}),
    )
    assert out.changed and out.record is not None and out.record["value"] == "2026-03-05"
    cited_offering.apply(out, data_dir=data.root)

    # Rewrite the card on disk with UNQUOTED YAML dates (what hand-edited / YAML-dumped cards have).
    card_path = data.root / "models" / "acme" / "widget-7b.md"
    raw = card_path.read_text(encoding="utf-8")
    unquoted = raw.replace("'2026-03-05'", "2026-03-05").replace('"2026-03-05"', "2026-03-05")
    # Also unquote read_date to verify nested derivation dates normalize too.
    today_iso = datetime.now(UTC).date().isoformat()
    unquoted = unquoted.replace(f"'{today_iso}'", today_iso).replace(f'"{today_iso}"', today_iso)
    card_path.write_text(unquoted, encoding="utf-8")

    # Confirm raw PyYAML SafeLoader really produces datetime.date objects here.
    raw_front = yaml.safe_load(unquoted.split("---", 2)[1])
    raw_fact = next(f for f in raw_front["facts"] if f["facet"] == rel_facet)
    assert type(raw_fact["value"]) is date
    assert type(raw_fact["derivation"]["cited_change"]["read_date"]) is date

    # Both repo_load.load_models, collect_repo -> build_snapshot, and cited_change.lookup normalize
    # bare date objects to ISO strings so proof_problem admits the fact cleanly!
    with using_data_dir(data.root):
        loaded = repo_load.load_models(data.root, private=False)
        card = next(m for m in loaded if m.model_id == SUBJECT)
        assert rel_facet not in card.withheld_facets
        norm_fact = next(f for f in card.front["facts"] if f["facet"] == rel_facet)
        assert norm_fact["value"] == "2026-03-05"
        assert norm_fact["derivation"]["cited_change"]["read_date"] == today_iso

        inputs = collect_repo(data.root, private=False)
        built = build_snapshot(inputs)
        index = load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
        shown = index.fact(SUBJECT, rel_facet)
        assert shown.state == "known" and shown.value == "2026-03-05"

        found = gate.lookup(SUBJECT, rel_facet, data.root)
        assert found.fact["value"] == "2026-03-05"
        log = AttemptLog.read(data.root / "verification/cited-attempts.jsonl")
        sources = {s["id"]: s["url"] for s in data.sources}
        assert proof_problem(
            found.fact, SUBJECT, log=log, verdicts={}, sources=sources,
            cutoff=datetime.now(UTC).date(), refusals=(),
        ) is None

    # Confirm normalize_yaml_dates leaves datetime.datetime untouched and normalize_fact_dates
    # preserves effective_from/effective_until as datetime.date while normalizing value/derivation.
    dt = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
    assert repo_load.normalize_yaml_dates({"d": date(2026, 3, 5), "dt": dt}) == {
        "d": "2026-03-05",
        "dt": dt,
    }
    norm_eff = repo_load.normalize_fact_dates({
        "facet": rel_facet,
        "value": date(2026, 3, 5),
        "derivation": {"cited_change": {"read_date": date(2026, 12, 16)}},
        "effective_from": date(2026, 9, 2),
        "effective_until": date(2026, 12, 31),
    })
    assert norm_eff["value"] == "2026-03-05"
    assert norm_eff["derivation"]["cited_change"]["read_date"] == "2026-12-16"
    assert norm_eff["effective_from"] == date(2026, 9, 2)
    assert norm_eff["effective_until"] == date(2026, 12, 31)


# ── 4. Open-facet preflight investigation (Controller Note #43, offline fixtures only) ─────────


@pytest.mark.parametrize("kind, derivation", [
    (
        "ruled",
        {
            "owner_ruling": {
                "subject": SUBJECT,
                "facet": FACET,
                "ruled_at": "2026-12-10",
                "ruled_by": "jamie",
            }
        },
    ),
    (
        "cleared",
        {
            "quarantine_clearing": {
                "rule": "quarantine-clearing@1",
                "epoch": "def2:clear:" + "0" * 64,
            }
        },
    ),
    (
        "released",
        {
            "stale_hold_release": {
                "rule": "stale-hold-release@1",
                "agreement": "sha256:" + "0" * 64,
            }
        },
    ),
])
def test_open_facet_preflight_ruled_cleared_released_refused_and_held_for_owner(
    tmp_path, monkeypatch, kind, derivation
):
    """Controller Note #43 (offline synthetic fixtures): ruled, cleared and released facts on an
    open facet are refused ``proof_not_admitted`` by ``prove``; ruled facts are flagged
    ``proof_not_admitted`` ('held for the owner') by ``reread`` without fetching."""
    data = Acme(tmp_path, monkeypatch)
    open_facet(monkeypatch, FACET)
    data.fact = {
        "facet": FACET,
        "value": 131072,
        "state": "known",
        "sources": [
            {
                "source_id": "s1",
                "snapshot_ref": "sha256:" + "0" * 64,
                "cited_regions": ["page"],
            }
        ],
        "derivation": derivation,
    }
    data.write()

    req = serve({URL: PAGE})
    calls: list[str] = []
    out = proof_gate.prove(
        subject=SUBJECT,
        facet=FACET,
        source_id="s1",
        readers=pair(PROVED, PROVED, calls=calls),
        request=req,
    )
    assert out.outcome == "refused" and out.reason == "proof_not_admitted"
    assert calls == [] and req.calls == []

    # For ruled facts, reread routes through _reread_ruled -> prove -> flagged held for the owner.
    if kind == "ruled":
        rr = reread(
            {"subject": SUBJECT, "facet": FACET},
            source_id="s1",
            readers=pair(PROVED, PROVED, calls=calls),
            request=req,
        )
        assert rr.outcome == "flagged" and rr.reason == "proof_not_admitted"
        assert HELD_FOR_OWNER in rr.detail
        assert calls == [] and req.calls == []
