"""MODEL-646 fill-loop amendments (MODEL-645 §8.6):

1. Rejected-silence reason logging: when the gate refuses a silence because the page was
   cut short (``page_truncated``) or too short (``page_too_short``), it logs a
   ``gate-refusal@1`` line in ``verification/cited-refusals.jsonl`` (for both template @2
   and template @1), with no page words leaked.
2. Multi-page agreed-silence / ``not_disclosed`` aggregation: ``proof_gate.prove_not_disclosed``
   and ``scripts.prove_fact --not-disclosed-sources`` write ``not_disclosed`` from logged @2
   agreed silences on two or more distinct registered pages, verified fail-closed by
   ``proof_record.proof_problem``, ``decision.snapshot``, ``pipeline.load``,
   ``decision.held_list.refiled_at`` and ``decision.owner_ruling.cited_change_logged``.
"""

from __future__ import annotations

import copy
import json
import socket
from datetime import UTC, datetime, timedelta

import pytest
from decision import cited_change as gate
from decision import held_list, hold_evidence, owner_ruling, proof_gate, repo_load
from decision.cited_change import MAX_PAGE_CHARS, cited_change
from decision.cited_reader import ATTEMPTS_FILE, Reader
from decision.hold_evidence import REFUSAL_FIELDS, REFUSAL_RULE, REFUSALS_FILE, read_refusals
from decision.proof import STALE_KIND
from decision.proof_record import (
    PROOF_RETAINED_RULE,
    PROOF_RULE,
    proof_not_disclosed_record,
    proof_problem,
    silence_refusal_reason,
    words_problem,
)
from decision.quarantine_clearing import AttemptLog
from decision.retention import using_data_dir
from decision.snapshot import build_snapshot, collect_repo, load_snapshot_bytes
from scripts import cited_offering, prove_fact

from tests.test_proof_gate import (
    EPOCH,
    FACET,
    KEPT_URL,
    OTHER_URL,
    PAGE,
    PROVED,
    QUIET_PAGE,
    SILENT,
    SUBJECT,
    URL,
    Acme,
    _source,
    lines,
    open_facet,
    pair,
    serve,
)
from tests.test_reader_template_v2 import assert_no_words, close_facet, wrapped

SHORT_PAGE = b"<html><body><h1>Widget 7B</h1><p>Loading...</p></body></html>"
TRUNCATED_PAGE = (
    b"<html><body><h1>Widget 7B</h1><p>"
    + (b"Widget 7B answers general questions about astronomy. " * ((MAX_PAGE_CHARS // 40) + 50))
    + b"</p></body></html>"
)
QUIET_PAGE_2 = QUIET_PAGE.replace(b"gardens", b"harbours")
QUIET_PAGE_3 = QUIET_PAGE.replace(b"gardens", b"meadows")
KEPT_URL_2 = "https://kb.acme.example/widget-7b/specs"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture(autouse=True)
def families(monkeypatch):
    monkeypatch.setattr(gate, "KNOWN_FAMILIES", gate.KNOWN_FAMILIES | {"family-a", "family-b"})


@pytest.fixture
def data(tmp_path, monkeypatch):
    found = Acme(tmp_path, monkeypatch)
    found.sources.append(_source("kb2", KEPT_URL_2))
    found.fact = dict(
        facet=FACET,
        value=None,
        state="unknown",
        sources=[],
        checked_sources=[],
    )
    found.write()
    return found


@pytest.fixture
def opened(monkeypatch):
    open_facet(monkeypatch, FACET)
    return EPOCH


def _raw_refusals(data: Acme) -> list[str]:
    return read_refusals(data.root / REFUSALS_FILE)


def _parsed_refusals(data: Acme) -> list[dict]:
    return [json.loads(raw) for raw in _raw_refusals(data)]


def _read_silent(
    source_id: str,
    url: str,
    body: bytes = QUIET_PAGE,
    *,
    accept_not_disclosed: bool = False,
) -> gate.CitedChange:
    return proof_gate.prove(
        subject=SUBJECT,
        facet=FACET,
        source_id=source_id,
        readers=pair(SILENT, SILENT),
        request=serve({url: body}),
        accept_not_disclosed=accept_not_disclosed,
    )


def _apply_and_build(data: Acme, outcome: gate.CitedChange):
    assert outcome.changed, (outcome.outcome, outcome.reason, outcome.detail)
    cited_offering.apply(outcome, data_dir=data.root)
    with using_data_dir(data.root):
        inputs = collect_repo(data.root, private=False)
        built = build_snapshot(inputs)
        index = load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
        loaded = repo_load.load_models(data.root, private=False)
    return index, loaded


# ── 1. Rejected-silence reason logging ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("body, expected_reason", [
    (SHORT_PAGE, "page_too_short"),
    (TRUNCATED_PAGE, "page_truncated"),
])
@pytest.mark.parametrize("accept", [False, True])
def test_v2_rejected_silence_logs_reason_in_refusal_log(
    data, opened, body, expected_reason, accept
):
    if accept:
        data.fact.update(state="not_disclosed", value=None)
        data.write()
    out = _read_silent("s1", URL, body, accept_not_disclosed=accept)
    assert out.outcome == "refused" and out.reason == expected_reason
    attempt = lines(data)[-1]
    assert attempt["outcome"] == "silence" and attempt["kind"] == "silent"
    refusals = _parsed_refusals(data)
    assert len(refusals) == 1
    ref = refusals[0]
    assert set(ref) == set(REFUSAL_FIELDS)
    assert ref["rule"] == REFUSAL_RULE
    assert ref["kind"] == "refusal"
    assert ref["reason"] == expected_reason
    assert ref["subject"] == SUBJECT
    assert ref["facet"] == FACET
    assert ref["source_id"] == "s1"
    assert ref["epoch"] == EPOCH
    assert ref["fetched"] is True
    assert ref["at"] == attempt["at"]
    assert_no_words((data.root / REFUSALS_FILE).read_bytes(), "Loading...", "astronomy")


def test_v2_clean_quiet_page_logs_no_silence_page_refusal(data, opened):
    out = _read_silent("s1", URL, QUIET_PAGE, accept_not_disclosed=False)
    assert out.outcome == "refused" and out.reason == "silent"
    assert _parsed_refusals(data) == []


def test_v1_rejected_silence_logs_page_too_short_and_page_truncated(data, monkeypatch):
    close_facet(monkeypatch, FACET)
    data.fact.update(
        state="not_disclosed",
        value=None,
        sources=[dict(source_id="s1", snapshot_ref="sha256:" + "0" * 64, cited_regions=["page"])],
    )
    data.write()
    v1_silent = [
        Reader("codex-test", "openai", "1.0", lambda _p: wrapped({"value": None})),
        Reader("claude-test", "anthropic", "1.0", lambda _p: wrapped({"value": None})),
    ]
    out_short = cited_change(
        subject=SUBJECT,
        facet=FACET,
        source_id="s1",
        readers=v1_silent,
        request=serve({URL: SHORT_PAGE}),
        accept_not_disclosed=True,
    )
    assert out_short.reason == "page_too_short"
    out_trunc = cited_change(
        subject=SUBJECT,
        facet=FACET,
        source_id="s1",
        readers=v1_silent,
        request=serve({URL: TRUNCATED_PAGE}),
        accept_not_disclosed=True,
    )
    assert out_trunc.reason == "page_truncated"
    reasons = [r["reason"] for r in _parsed_refusals(data)]
    assert reasons == ["page_too_short", "page_truncated"]
    assert all(set(r) == set(REFUSAL_FIELDS) and r["rule"] == REFUSAL_RULE
               for r in _parsed_refusals(data))


# ── 2. Multi-page not_disclosed aggregation: happy paths ────────────────────────────────────────


def test_multi_page_not_disclosed_writes_and_stands_in_build_and_loader(data, opened):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.changed and out.record is not None
    rec = out.record
    assert rec["value"] is None and rec["state"] == "not_disclosed"
    assert [s["source_id"] for s in rec["sources"]] == ["s1", "s2"]
    block = rec["derivation"]["cited_change"]
    assert block["rule"] == PROOF_RULE
    assert len(block["silences"]) == 2
    assert [s["source_id"] for s in block["silences"]] == ["s1", "s2"]
    assert words_problem(block, False) is None

    index, loaded = _apply_and_build(data, out)
    shown = index.fact(SUBJECT, FACET)
    assert shown.state == "not_disclosed" and shown.value is None
    card = next(m for m in loaded if m.model_id == SUBJECT)
    assert FACET not in card.withheld_facets
    cited = [f for f in card.cited_facts if f["facet"] == FACET]
    assert len(cited) == 1
    assert [s["source_id"] for s in cited[0]["sources"]] == ["s1", "s2"]

    # owner_ruling.cited_change_logged and held_list.refiled_at both recognise the block.
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    found = gate.lookup(SUBJECT, FACET, data.root)
    assert owner_ruling.cited_change_logged(found.fact, SUBJECT, log.entries) is True
    sources = {s["id"]: s["url"] for s in data.sources}
    refiled = held_list.refiled_at(
        found.fact,
        SUBJECT,
        log=log,
        verdicts={},
        sources=sources,
        cutoff=datetime.now(UTC).date(),
        refusals=_raw_refusals(data),
    )
    assert refiled is not None


def test_multi_page_not_disclosed_retaining_and_mixed_host_rules(data, opened, monkeypatch):
    monkeypatch.setattr(gate, "_engine_reads", lambda *a: None)
    assert _read_silent("kb", KEPT_URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("kb2", KEPT_URL_2, QUIET_PAGE_2).reason == "silent"
    out_kept = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["kb", "kb2"]
    )
    assert out_kept.changed
    assert out_kept.record["derivation"]["cited_change"]["rule"] == PROOF_RETAINED_RULE
    assert words_problem(out_kept.record["derivation"]["cited_change"], True) is None

    # Mixed cite-only + retaining uses PROOF_RULE and passes proof_problem.
    assert _read_silent("s1", URL, QUIET_PAGE_3).reason == "silent"
    out_mixed = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "kb"]
    )
    assert out_mixed.changed
    assert out_mixed.record["derivation"]["cited_change"]["rule"] == PROOF_RULE
    index, loaded = _apply_and_build(data, out_mixed)
    assert index.fact(SUBJECT, FACET).state == "not_disclosed"
    card = next(m for m in loaded if m.model_id == SUBJECT)
    assert FACET not in card.withheld_facets


def test_prove_fact_cli_not_disclosed_sources_writes_and_ends_held_listing(data, opened, capsys):
    # Pre-seed an earlier standing held listing in EPOCH so we verify ending it too.
    t0 = datetime.now(UTC) - timedelta(hours=1)
    from decision.model import fact_verification_value
    from decision.model import value_hash as vh_of

    ref = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash=vh_of(fact_verification_value(data.fact)),
        reason="not_first_party",
        epoch=EPOCH,
        source_id="s1",
        fetched=False,
        at=t0,
    )
    hold_evidence.log_refusal(ref, data_dir=data.root)
    raw_ref = json.dumps(ref, sort_keys=True, ensure_ascii=False)
    listing = held_list.line(
        subject=SUBJECT,
        facet=FACET,
        value_hash=vh_of(fact_verification_value(data.fact)),
        reason="refused",
        attempt_line=raw_ref,
        at=t0,
    )
    hpath = data.root / held_list.HELD_FILE
    hpath.parent.mkdir(parents=True, exist_ok=True)
    hpath.write_text(held_list.dumps(listing) + "\n", encoding="utf-8")

    # Log 3 clean agreed silences.
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    p0_url = "https://docs.acme.example/p0"
    assert _read_silent("p0", p0_url, QUIET_PAGE_3).reason == "silent"

    code = prove_fact.main([
        "--data-dir", str(data.root),
        "--subject", SUBJECT,
        "--facet", FACET,
        "--not-disclosed-sources", "s1", "s2", "p0",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "cited_change"
    assert payload["written"]["claim"] is True
    assert payload["written"]["card"] == "models/acme/widget-7b.md"
    assert (payload["listing"] or {}).get("outcome") == "ended"


def test_clean_reread_after_earlier_page_too_short_succeeds(data, opened):
    # First read of s1 is too short -> logged as page_too_short refusal.
    assert _read_silent("s1", URL, SHORT_PAGE).reason == "page_too_short"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    assert len(_parsed_refusals(data)) == 1

    # Attempting multi-page not_disclosed now fails with page_too_short and logs NO extra refusal.
    refused = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert refused.outcome == "refused" and refused.reason == "page_too_short"
    assert len(_parsed_refusals(data)) == 1

    # Page s1 is later updated with enough text (at a later second) and re-read cleanly.
    log_path = data.root / ATTEMPTS_FILE
    # Backdate ONLY the first s1 attempt and its single original refusal by 2 minutes.
    old_attempt = json.loads(log_path.read_text().splitlines()[0])
    earlier = (datetime.fromisoformat(old_attempt["at"]) - timedelta(minutes=2)).isoformat()
    rebuilt_attempts = []
    for raw in log_path.read_text().splitlines():
        obj = json.loads(raw)
        if obj["url"] == URL:
            obj["at"] = earlier
        rebuilt_attempts.append(json.dumps(obj, sort_keys=True, ensure_ascii=False))
    log_path.write_text("\n".join(rebuilt_attempts) + "\n", encoding="utf-8")
    rpath = data.root / REFUSALS_FILE
    orig_refs = rpath.read_text().splitlines()
    assert len(orig_refs) == 1
    orig_ref = json.loads(orig_refs[0])
    assert orig_ref["source_id"] == "s1" and orig_ref["reason"] == "page_too_short"
    orig_ref["at"] = earlier
    rpath.write_text(json.dumps(orig_ref, sort_keys=True, ensure_ascii=False) + "\n",
                     encoding="utf-8")

    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.changed
    index, _ = _apply_and_build(data, out)
    assert index.fact(SUBJECT, FACET).state == "not_disclosed"


# ── 3. Multi-page not_disclosed: fail-closed refusals & tamper checks ──────────────────────────


def test_multi_page_not_disclosed_refuses_bad_source_lists_and_missing_silences(data, opened):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1"]
    ).reason == "silent"
    assert proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s1"]
    ).reason == "silent"
    assert proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "missing"]
    ).reason == "registry_lookup_failed"
    assert proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    ).reason == "silent"


def test_multi_page_not_disclosed_refuses_truncated_or_short_silent_page(data, opened):
    assert _read_silent("s1", URL, TRUNCATED_PAGE).reason == "page_truncated"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "page_truncated"


def test_multi_page_not_disclosed_refuses_waiting_found_by_one_or_proved_value(data, opened):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    # A waiting found_by_one on a third page blocks not_disclosed (condition 5).
    p0_url = "https://docs.acme.example/p0"
    fbo = proof_gate.prove(
        subject=SUBJECT,
        facet=FACET,
        source_id="p0",
        readers=pair(PROVED, SILENT),
        request=serve({p0_url: PAGE}),
    )
    assert fbo.reason == "found_by_one"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "found_by_one"


def test_multi_page_not_disclosed_refuses_filed_known_fact(data, opened):
    data.fact.update(state="known", value=131072)
    data.write()
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "silent"


def test_proof_problem_rejects_tampered_multi_page_silence_and_refused_page(data, opened):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {s["id"]: s["url"] for s in data.sources}
    today = datetime.now(UTC).date()
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=_raw_refusals(data),
    ) is None

    # 1. Dropping one source ref fails proof_problem.
    dropped = copy.deepcopy(fact)
    dropped["sources"] = dropped["sources"][:1]
    assert proof_problem(
        dropped, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today, refusals=(),
    ) is not None

    # 2. Wrong rule (PROOF_RETAINED_RULE for cite-only pages) fails.
    wrong_rule = copy.deepcopy(fact)
    wrong_rule["derivation"]["cited_change"]["rule"] = PROOF_RETAINED_RULE
    assert proof_problem(
        wrong_rule, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today, refusals=(),
    ) is not None

    # 3. Adding words or non-empty spans fails words_problem & proof_problem.
    with_words = copy.deepcopy(fact)
    with_words["derivation"]["cited_change"]["silences"][0]["readers"][0]["words"] = [
        {"role": "quote", "text": "x"}
    ]
    assert words_problem(with_words["derivation"]["cited_change"], False) is not None
    assert proof_problem(
        with_words, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today, refusals=(),
    ) is not None

    # 4. Cutoff before the silence read day fails.
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=today - timedelta(days=1), refusals=(),
    ) is not None

    # 5. A page_too_short refusal logged for s1 at the silence timestamp fails proof_problem
    #    and causes the build and site loader to withhold the fact.
    s1_line = next(e for e in log.entries if e.get("url") == URL and e.get("outcome") == "silence")
    from decision.model import fact_verification_value
    from decision.model import value_hash as vh_of

    bad_ref = hold_evidence.refusal_line(
        subject=SUBJECT,
        facet=FACET,
        value_hash=vh_of(fact_verification_value(fact)),
        reason="page_too_short",
        epoch=EPOCH,
        source_id="s1",
        fetched=True,
        at=datetime.fromisoformat(s1_line["at"]),
    )
    hold_evidence.log_refusal(bad_ref, data_dir=data.root)
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=_raw_refusals(data),
    ) is not None
    with using_data_dir(data.root):
        inputs = collect_repo(data.root, private=False)
        built = build_snapshot(inputs)
        index = load_snapshot_bytes(built.to_bytes(None), key=None, public_keys={})
        loaded = repo_load.load_models(data.root, private=False)
    assert index.fact(SUBJECT, FACET).state == "unknown"
    card = next(m for m in loaded if m.model_id == SUBJECT)
    assert FACET in card.withheld_facets

    # 6. A stale line naming one of the silence agreements also fails proof_problem.
    ag = fact["derivation"]["cited_change"]["silences"][1]["agreement"]
    stale_entry = {
        "template": "cited-reader-prompt@2",
        "kind": STALE_KIND,
        "harness": True,
        "own_fetch": True,
        "subject": SUBJECT,
        "facet": FACET,
        "epoch": EPOCH,
        "at": s1_line["at"],
        "stale": [ag],
    }
    stale_log = AttemptLog(
        [*log.lines, json.dumps(stale_entry, sort_keys=True, ensure_ascii=False)]
    )
    assert proof_problem(
        fact, SUBJECT, log=stale_log, verdicts={}, sources=sources, cutoff=today, refusals=(),
    ) is not None


# ── 4. Cross-family review regression tests (B1, B2, B3, nits, coverage) ───────────────────────


def test_b1_prove_not_disclosed_refusal_does_not_poison_first_source(data, opened):
    """B1: when s1 is clean and s2 is page_too_short, calling prove_not_disclosed([s1, s2])
    refuses with page_too_short and leaves s1 unpoisoned so prove_not_disclosed([s1, p0])
    succeeds immediately and builds."""
    p0_url = "https://docs.acme.example/p0"
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, SHORT_PAGE).reason == "page_too_short"
    assert _read_silent("p0", p0_url, QUIET_PAGE_3).reason == "silent"

    before_refs = _parsed_refusals(data)
    assert len(before_refs) == 1
    assert before_refs[0]["source_id"] == "s2" and before_refs[0]["reason"] == "page_too_short"

    refused = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert refused.outcome == "refused" and refused.reason == "page_too_short"
    # No refusal line written against s1!
    assert _parsed_refusals(data) == before_refs

    # s1 + p0 immediately succeeds and stands in build + loader.
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "p0"]
    )
    assert out.changed
    index, loaded = _apply_and_build(data, out)
    assert index.fact(SUBJECT, FACET).state == "not_disclosed"
    card = next(m for m in loaded if m.model_id == SUBJECT)
    assert FACET not in card.withheld_facets


def test_b2_silence_refusal_matched_by_url_across_source_id_aliases(data, opened):
    """B2: registering the same URL under A (s1) and B (s1_alias) cannot launder a rejected
    page_too_short read via A into a clean silence under B."""
    data.sources.append(_source("s1_alias", URL))
    data.write()

    assert _read_silent("s1", URL, SHORT_PAGE).reason == "page_too_short"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1_alias", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "page_too_short"

    # Even if a tampered card cites s1_alias + s2 on those logged lines, proof_problem rejects it.
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    s1_raw, s1_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == URL
    )
    s2_raw, s2_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == OTHER_URL
    )
    by_id = {s["id"]: s for s in data.sources}
    rec = proof_not_disclosed_record(
        subject=SUBJECT,
        facet_id=FACET,
        epoch=EPOCH,
        entries=[
            {"source_id": "s1_alias", "row": by_id["s1_alias"], "line": s1_raw, "entry": s1_entry},
            {"source_id": "s2", "row": by_id["s2"], "line": s2_raw, "entry": s2_entry},
        ],
        previous=None,
        previous_sources=[],
    )
    tampered_fact = {
        "facet": FACET,
        "value": None,
        "state": "not_disclosed",
        "sources": rec["sources"],
        "derivation": rec["derivation"],
    }
    sources = {s["id"]: s["url"] for s in data.sources}
    prob = proof_problem(
        tampered_fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=datetime.now(UTC).date(), refusals=_raw_refusals(data),
    )
    assert prob is not None and "page_too_short" in prob


def test_b2_silence_refusal_fails_closed_when_source_id_renamed(data, opened):
    """B2: renaming/deleting a source ID in registry/sources.yaml after a page_too_short refusal
    must fail closed rather than laundering the rejected page."""
    assert _read_silent("s1", URL, SHORT_PAGE).reason == "page_too_short"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"

    # Rename s1 -> s1_renamed in registry/sources.yaml so s1 is no longer in sources.
    for row in data.sources:
        if row["id"] == "s1":
            row["id"] = "s1_renamed"
    data.write()

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1_renamed", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "page_too_short"

    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    s1_raw, s1_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == URL
    )
    s2_raw, s2_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == OTHER_URL
    )
    by_id = {s["id"]: s for s in data.sources}
    rec = proof_not_disclosed_record(
        subject=SUBJECT,
        facet_id=FACET,
        epoch=EPOCH,
        entries=[
            {
                "source_id": "s1_renamed",
                "row": by_id["s1_renamed"],
                "line": s1_raw,
                "entry": s1_entry,
            },
            {"source_id": "s2", "row": by_id["s2"], "line": s2_raw, "entry": s2_entry},
        ],
        previous=None,
        previous_sources=[],
    )
    tampered_fact = {
        "facet": FACET,
        "value": None,
        "state": "not_disclosed",
        "sources": rec["sources"],
        "derivation": rec["derivation"],
    }
    sources = {s["id"]: s["url"] for s in data.sources}
    prob = proof_problem(
        tampered_fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=datetime.now(UTC).date(), refusals=_raw_refusals(data),
    )
    assert prob is not None and "page_too_short" in prob


def test_b2_same_second_boundary_and_later_read_isolation(data, opened):
    """B2: (1) a refusal at read_at still refuses even when next_read_at == read_at;
    (2) a refusal from a later read (read_2 after read_1) does NOT block an earlier proof
    built on read_1."""
    t1 = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    t2 = t1 + timedelta(minutes=5)

    # 1. Same-second boundary directly on silence_refusal_reason.
    from decision.model import fact_verification_value
    from decision.model import value_hash as vh_of

    ref_t1 = hold_evidence.refusal_line(
        subject=SUBJECT, facet=FACET,
        value_hash=vh_of(fact_verification_value(data.fact)),
        reason="page_too_short", epoch=EPOCH, source_id="s1", fetched=True, at=t1,
    )
    raw_ref_t1 = json.dumps(ref_t1, sort_keys=True, ensure_ascii=False)
    assert silence_refusal_reason(
        [raw_ref_t1], subject=SUBJECT, facet=FACET, epoch=EPOCH, source_id="s1",
        read_at=t1, next_read_at=t1, sources={"s1": URL}, url=URL,
    ) == "page_too_short"

    # 2. Clean read_1 at t1 -> filed as not_disclosed -> later read_2 at t2 is page_too_short.
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    # Backdate both clean reads to t1.
    log_path = data.root / ATTEMPTS_FILE
    rebuilt = []
    for raw in log_path.read_text().splitlines():
        obj = json.loads(raw)
        obj["at"] = t1.isoformat()
        rebuilt.append(json.dumps(obj, sort_keys=True, ensure_ascii=False))
    log_path.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"], now=t1
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)

    # Later read_2 of s1 at t2 fails with page_too_short (logged at t2 > t1).
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1",
        readers=pair(SILENT, SILENT), request=serve({URL: SHORT_PAGE}), now=t2,
    ).reason == "page_too_short"
    # Ensure read_2 attempt and refusal timestamps are t2 > t1.
    attempt_lines = log_path.read_text().splitlines()
    last_attempt = json.loads(attempt_lines[-1])
    last_attempt["at"] = t2.isoformat()
    attempt_lines[-1] = json.dumps(last_attempt, sort_keys=True, ensure_ascii=False)
    log_path.write_text("\n".join(attempt_lines) + "\n", encoding="utf-8")
    rpath = data.root / REFUSALS_FILE
    ref_lines = rpath.read_text().splitlines()
    last_ref = json.loads(ref_lines[-1])
    last_ref["at"] = t2.isoformat()
    ref_lines[-1] = json.dumps(last_ref, sort_keys=True, ensure_ascii=False)
    rpath.write_text("\n".join(ref_lines) + "\n", encoding="utf-8")

    # Earlier proof built on read_1 at t1 still stands!
    log = AttemptLog.read(log_path)
    sources = {s["id"]: s["url"] for s in data.sources}
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=datetime.now(UTC).date(), refusals=_raw_refusals(data),
    ) is None


def test_b3_other_source_unread_blocks_multi_page_not_disclosed_and_proof_problem(data, opened):
    """B3: a fact citing permitted source p0 cannot be filed not_disclosed using only [s1, s2]
    (must refuse with other_source_unread in both prove_not_disclosed and proof_problem)."""
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"

    # First produce a valid multi-page proof on [s1, s2] while the fact cites nothing.
    clean_out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert clean_out.changed

    # Now make the card fact cite permitted source p0.
    data.fact.update(
        sources=[dict(source_id="p0", snapshot_ref="sha256:" + "0" * 64, cited_regions=["page"])]
    )
    data.write()
    refused = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert refused.outcome == "refused" and refused.reason == "other_source_unread"

    # Citing an alias pointing to the SAME URL as s1 IS covered and allowed.
    data.sources.append(_source("s1_alias", URL))
    data.fact.update(
        sources=[dict(source_id="s1_alias", snapshot_ref="sha256:" + "0" * 64,
                      cited_regions=["page"])]
    )
    data.write()
    assert proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    ).changed

    # Tampered proof_problem checks: uncovered permitted source in sources, checked_sources,
    # or previous_sources all fail with other_source_unread.
    data.fact.update(sources=[])
    data.sources.append({
        **_source("blog1", "https://blog.acme.example/post"),
        "kind": "third_party_blog",
    })
    data.write()
    cited_offering.apply(clean_out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {s["id"]: s["url"] for s in data.sources}
    source_kinds = {s["id"]: s["kind"] for s in data.sources}
    today = datetime.now(UTC).date()

    extra_cited = copy.deepcopy(fact)
    extra_cited["sources"].append(
        dict(source_id="p0", snapshot_ref="sha256:" + "0" * 64, cited_regions=["page"])
    )
    prob_cited = proof_problem(
        extra_cited, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=(), source_kinds=source_kinds,
    )
    assert prob_cited is not None and "other_source_unread" in prob_cited

    extra_checked = copy.deepcopy(fact)
    extra_checked["checked_sources"] = ["p0"]
    prob_checked = proof_problem(
        extra_checked, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=(), source_kinds=source_kinds,
    )
    assert prob_checked is not None and "other_source_unread" in prob_checked

    extra_prev = copy.deepcopy(fact)
    extra_prev["derivation"]["cited_change"]["previous_sources"] = ["p0"]
    prob_prev = proof_problem(
        extra_prev, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=(), source_kinds=source_kinds,
    )
    assert prob_prev is not None and "other_source_unread" in prob_prev
    # Also fails closed when source_kinds is omitted.
    prob_prev_no_kinds = proof_problem(
        extra_prev, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today, refusals=(),
    )
    assert prob_prev_no_kinds is not None and "other_source_unread" in prob_prev_no_kinds

    # A non-permitted kind in previous_sources is allowed when source_kinds is supplied.
    non_permitted_prev = copy.deepcopy(fact)
    non_permitted_prev["derivation"]["cited_change"]["previous_sources"] = ["blog1"]
    assert proof_problem(
        non_permitted_prev, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=(), source_kinds=source_kinds,
    ) is None


def test_distinct_page_content_required_across_silences(data, opened):
    """Redirect aliases or trailing-slash URL variants serving identical page content cannot pass
    as two distinct silent pages."""
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE).reason == "silent"

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.outcome == "refused" and out.reason == "silent"
    assert "distinct page content" in out.detail

    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    s1_raw, s1_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == URL
    )
    s2_raw, s2_entry = next(
        (r, e) for r, e in zip(log.lines, log.entries, strict=True) if e.get("url") == OTHER_URL
    )
    by_id = {s["id"]: s for s in data.sources}
    with pytest.raises(ValueError, match="distinct page and text hashes"):
        proof_not_disclosed_record(
            subject=SUBJECT, facet_id=FACET, epoch=EPOCH,
            entries=[
                {"source_id": "s1", "row": by_id["s1"], "line": s1_raw, "entry": s1_entry},
                {"source_id": "s2", "row": by_id["s2"], "line": s2_raw, "entry": s2_entry},
            ],
            previous=None, previous_sources=[],
        )

    # Also verify proof_problem rejects duplicate sha256/text_sha256 in silences.
    # Build a valid fact first with distinct content, then tamper its hashes to collide.
    p0_url = "https://docs.acme.example/p0"
    assert _read_silent("p0", p0_url, QUIET_PAGE_3).reason == "silent"
    valid_out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "p0"]
    )
    assert valid_out.changed
    cited_offering.apply(valid_out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    dup_hash = copy.deepcopy(fact)
    dup_hash["derivation"]["cited_change"]["silences"][1]["text_sha256"] = (
        dup_hash["derivation"]["cited_change"]["silences"][0]["text_sha256"]
    )
    sources = {s["id"]: s["url"] for s in data.sources}
    prob = proof_problem(
        dup_hash, SUBJECT, log=AttemptLog.read(data.root / ATTEMPTS_FILE),
        verdicts={}, sources=sources, cutoff=datetime.now(UTC).date(), refusals=(),
    )
    assert prob is not None and "distinct page content" in prob


def test_proof_problem_requires_refusals_keyword_argument(data, opened):
    with pytest.raises(TypeError):
        proof_problem(  # type: ignore[call-arg]
            {}, SUBJECT, log=AttemptLog([]), verdicts={}, sources={},
            cutoff=datetime.now(UTC).date(),
        )


def test_log_refusal_fails_loudly_for_silence_page_refusals(data, monkeypatch):
    with pytest.raises(RuntimeError, match="page_too_short"):
        gate._log_refusal(
            "page_too_short", subject="acme/does-not-exist", facet=FACET,
            source_id="s1", fetched=True, now=datetime.now(UTC), epoch=EPOCH,
        )
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    with pytest.raises(RuntimeError, match="page_truncated"):
        gate._log_refusal(
            "page_truncated", subject=SUBJECT, facet=FACET,
            source_id="s1", fetched=True, now=datetime.now(UTC), epoch=EPOCH,
        )


def test_repo_load_reads_refusals_log_once_per_load(data, opened, monkeypatch):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    # Write a second card with a proof block so load_models validates two proof facts.
    card_path = data.root / "models" / "acme" / "widget-7b.md"
    second_card = card_path.read_text(encoding="utf-8").replace(
        "model_id: acme/widget-7b", "model_id: acme/widget-8b"
    )
    (data.root / "models" / "acme" / "widget-8b.md").write_text(second_card, encoding="utf-8")

    calls = 0
    real_read = hold_evidence.read_refusals

    def counted_read(path):
        nonlocal calls
        calls += 1
        return real_read(path)

    monkeypatch.setattr(hold_evidence, "read_refusals", counted_read)
    with using_data_dir(data.root):
        loaded = repo_load.load_models(data.root, private=False)
    assert len(loaded) >= 2
    assert calls == 1


def test_prove_fact_cli_rejects_accept_not_disclosed_with_not_disclosed_sources(data, capsys):
    with pytest.raises(SystemExit) as exc:
        prove_fact.main([
            "--data-dir", str(data.root),
            "--subject", SUBJECT,
            "--facet", FACET,
            "--not-disclosed-sources", "s1", "s2",
            "--accept-not-disclosed",
        ])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--accept-not-disclosed" in err and "--not-disclosed-sources" in err


def test_single_page_silence_refusal_branch_in_proof_problem(data, opened):
    """Single-page silence proof in proof_record.py rejects when a page_too_short refusal is
    logged for that silent page."""
    data.fact.update(state="not_disclosed", value=None, sources=[])
    data.write()
    out = _read_silent("s1", URL, QUIET_PAGE, accept_not_disclosed=True)
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {s["id"]: s["url"] for s in data.sources}
    today = datetime.now(UTC).date()
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=_raw_refusals(data),
    ) is None

    s1_line = next(e for e in log.entries if e.get("url") == URL and e.get("outcome") == "silence")
    from decision.model import fact_verification_value
    from decision.model import value_hash as vh_of

    bad_ref = hold_evidence.refusal_line(
        subject=SUBJECT, facet=FACET,
        value_hash=vh_of(fact_verification_value(fact)),
        reason="page_too_short", epoch=EPOCH, source_id="s1", fetched=True,
        at=datetime.fromisoformat(s1_line["at"]),
    )
    hold_evidence.log_refusal(bad_ref, data_dir=data.root)
    prob = proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
        refusals=_raw_refusals(data),
    )
    assert prob is not None and "page_too_short" in prob


def test_multi_page_not_disclosed_upcoming_epoch(data, monkeypatch):
    """prove_not_disclosed(..., upcoming_epoch=True) writes in the scheduled future epoch and
    stands in proof_problem both before and on the opening day."""
    today = datetime.now(UTC).date()
    future_open = today + timedelta(days=3)
    open_facet(monkeypatch, FACET, since=future_open)

    now = datetime.now(UTC).replace(microsecond=0)
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s1",
        readers=pair(SILENT, SILENT), request=serve({URL: QUIET_PAGE}),
        now=now, upcoming_epoch=True,
    ).reason == "silent"
    assert proof_gate.prove(
        subject=SUBJECT, facet=FACET, source_id="s2",
        readers=pair(SILENT, SILENT), request=serve({OTHER_URL: QUIET_PAGE_2}),
        now=now, upcoming_epoch=True,
    ).reason == "silent"

    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"],
        now=now, upcoming_epoch=True,
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {s["id"]: s["url"] for s in data.sources}
    source_kinds = {s["id"]: s["kind"] for s in data.sources}
    with using_data_dir(data.root):
        assert proof_problem(
            fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
            refusals=_raw_refusals(data), source_kinds=source_kinds,
        ) is None
        assert proof_problem(
            fact, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=future_open,
            refusals=_raw_refusals(data), source_kinds=source_kinds,
        ) is None


def test_owner_ruling_cited_change_logged_rejects_tampered_multi_page_silence(data, opened):
    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    assert owner_ruling.cited_change_logged(fact, SUBJECT, log.entries) is True

    # Tampered URL on second silence entry fails.
    bad_url = copy.deepcopy(fact)
    bad_url["derivation"]["cited_change"]["silences"][1]["url"] = "https://docs.acme.example/fake"
    assert owner_ruling.cited_change_logged(bad_url, SUBJECT, log.entries) is False

    # Tampered agreement digest on second silence entry fails.
    bad_ag = copy.deepcopy(fact)
    bad_ag["derivation"]["cited_change"]["silences"][1]["agreement"] = "0" * 64
    assert owner_ruling.cited_change_logged(bad_ag, SUBJECT, log.entries) is False

    # Duplicated first silence entry as second fails.
    dup_entry = copy.deepcopy(fact)
    dup_entry["derivation"]["cited_change"]["silences"][1] = copy.deepcopy(
        dup_entry["derivation"]["cited_change"]["silences"][0]
    )
    assert owner_ruling.cited_change_logged(dup_entry, SUBJECT, log.entries) is False

    # Tampered prompt_sha256 on second silence entry fails.
    bad_prompt = copy.deepcopy(fact)
    bad_prompt["derivation"]["cited_change"]["silences"][1]["readers"][0]["prompt_sha256"] = (
        "f" * 64
    )
    assert owner_ruling.cited_change_logged(bad_prompt, SUBJECT, log.entries) is False


def test_refiled_at_returns_timestamp_of_latest_silence(data, opened):
    """held_list.refiled_at returns the exact timestamp of the latest silence entry regardless
    of silence list order."""
    t_early = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=20)
    t_late = t_early + timedelta(minutes=10)

    assert _read_silent("s1", URL, QUIET_PAGE).reason == "silent"
    assert _read_silent("s2", OTHER_URL, QUIET_PAGE_2).reason == "silent"
    log_path = data.root / ATTEMPTS_FILE
    rebuilt = []
    for raw in log_path.read_text().splitlines():
        obj = json.loads(raw)
        obj["at"] = t_early.isoformat() if obj["url"] == URL else t_late.isoformat()
        rebuilt.append(json.dumps(obj, sort_keys=True, ensure_ascii=False))
    log_path.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")

    # Pass [s2, s1] so the later silence is first and the earlier silence is second.
    out = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s2", "s1"]
    )
    assert out.changed
    cited_offering.apply(out, data_dir=data.root)
    fact = dict(gate.lookup(SUBJECT, FACET, data.root).fact)
    log = AttemptLog.read(log_path)
    sources = {s["id"]: s["url"] for s in data.sources}
    source_kinds = {s["id"]: s["kind"] for s in data.sources}
    got = held_list.refiled_at(
        fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=datetime.now(UTC).date(), refusals=_raw_refusals(data),
        source_kinds=source_kinds,
    )
    assert got == t_late
