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
from decision.proof_record import PROOF_RETAINED_RULE, PROOF_RULE, proof_problem, words_problem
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

    # Attempting multi-page not_disclosed now fails with page_too_short.
    refused = proof_gate.prove_not_disclosed(
        subject=SUBJECT, facet=FACET, source_ids=["s1", "s2"]
    )
    assert refused.outcome == "refused" and refused.reason == "page_too_short"

    # Page s1 is later updated with enough text (at a later second) and re-read cleanly.
    log_path = data.root / ATTEMPTS_FILE
    # Backdate the first refusal & attempt by 2 minutes so the second read is cleanly later.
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
    rebuilt_refs = []
    for raw in rpath.read_text().splitlines():
        obj = json.loads(raw)
        obj["at"] = earlier
        rebuilt_refs.append(json.dumps(obj, sort_keys=True, ensure_ascii=False))
    rpath.write_text("\n".join(rebuilt_refs) + "\n", encoding="utf-8")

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
        dropped, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
    ) is not None

    # 2. Wrong rule (PROOF_RETAINED_RULE for cite-only pages) fails.
    wrong_rule = copy.deepcopy(fact)
    wrong_rule["derivation"]["cited_change"]["rule"] = PROOF_RETAINED_RULE
    assert proof_problem(
        wrong_rule, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
    ) is not None

    # 3. Adding words or non-empty spans fails words_problem & proof_problem.
    with_words = copy.deepcopy(fact)
    with_words["derivation"]["cited_change"]["silences"][0]["readers"][0]["words"] = [
        {"role": "quote", "text": "x"}
    ]
    assert words_problem(with_words["derivation"]["cited_change"], False) is not None
    assert proof_problem(
        with_words, SUBJECT, log=log, verdicts={}, sources=sources, cutoff=today,
    ) is not None

    # 4. Cutoff before the silence read day fails.
    assert proof_problem(
        fact, SUBJECT, log=log, verdicts={}, sources=sources,
        cutoff=today - timedelta(days=1),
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
        fact, SUBJECT, log=stale_log, verdicts={}, sources=sources, cutoff=today,
    ) is not None
