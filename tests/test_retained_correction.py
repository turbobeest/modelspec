"""MODEL-573: a logged two-reader agreement may correct a served value read from a retaining page.
MODEL-491 E1 and E2: a rule-16 confirmation is served as cited, and a correction is not held by a
mismatch on the value it replaced.

The gate (``retained_agreement(correct=True)``), the snapshot build and the site loader decide
through one test (``decision.retained_correction.correction_problem``). Bypass tests in the
MODEL-552 style: same family, an earlier epoch, a disagreement in the epoch, a licence fact, a
forged line, a held row. Every page, hash, verdict and attempt is synthetic and built here.
"""

from __future__ import annotations

import copy
import json
import socket
from datetime import UTC, date, datetime

import pytest
from decision.cited_change import REFUSALS, RETAINED_RULE, reread, retained_agreement
from decision.cited_reader import ATTEMPTS_FILE
from decision.quarantine_clearing import AttemptLog, line_hash
from decision.retained_correction import (
    RULE,
    agreement_day,
    confirmation_citation,
    confirmation_problem,
    correction_problem,
    filed_fact,
    is_confirmation,
    is_correction,
    owner_only,
)
from decision.snapshot import _Compiler

from tests import test_retained_agreement as gate
from tests.snapshot_records import verification

_PATCH: list = []


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tests.test_reader_template_v2 import close_facet

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))
    # These tests exercise @1 retained_agreement corrections on gate.FACET (MODEL-573); keep
    # gate.FACET on @1 after 2026-12-21.
    close_facet(monkeypatch, gate.FACET)
    _PATCH[:] = [monkeypatch]


def own(request):
    """Install ``request`` as the gate's own transport (``cited_change._http_once``)."""
    import decision.cited_change as gate_module

    _PATCH[0].setattr(gate_module, "_http_once", request)


# --- the gate -------------------------------------------------------------------------------------

AGREED = ["text", "image"]  # the documented value; the filed one is gate.FILED


@pytest.fixture
def data(tmp_path, monkeypatch):
    return gate.Data(tmp_path / "data", monkeypatch)


def run(*, caller=False, **kw):
    """The gate on its own fetch (``request`` becomes its own transport), or on the caller's."""
    request = kw.pop("request", None) or gate.serve()
    if not caller:
        own(request)
    args = dict(subject=gate.SUBJECT, facet=gate.FACET, source_id="readme",
                readers=gate.pair(AGREED), request=request if caller else None, correct=True)
    args.update(kw)
    return retained_agreement(**args)


def rr(readers, page=gate.PAGE):
    own(gate.serve({gate.URL: page}))
    return reread({"subject": gate.SUBJECT, "facet": gate.FACET}, source_id="readme",
                  readers=readers)


def refused(reason, **kw):
    out = run(**kw)
    assert out.outcome == "refused" and out.reason == reason, (out.reason, out.detail)
    assert out.record is None and reason in REFUSALS
    return out


def file_record(data, record):
    """Write the record into the card as a writer files it (``filed_fact``)."""
    fact = filed_fact(data.fact, record)
    data.fact.clear()
    data.fact.update(fact)
    data.write()


def raw_lines(data):
    return (data.root / ATTEMPTS_FILE).read_text().splitlines()


def test_an_agreed_other_value_corrects_the_filed_one_when_asked(data):
    out = run()
    assert out.changed, (out.reason, out.detail)
    rec = out.record
    block = rec["derivation"]["cited_change"]
    assert rec["value"] == AGREED and rec["state"] == "known"
    assert block["rule"] == RULE != RETAINED_RULE and "MODEL-573" in block["decided_by"]
    assert block["previous_value"] == gate.FILED and block["epoch"] == "initial"
    assert block["agreement"] == line_hash(raw_lines(data)[-1])
    assert "SECRET-PAGE-MARKER" not in json.dumps(rec)


def test_without_the_flag_an_agreed_other_value_is_still_refused(data):
    gate.refused("value_differs", readers=gate.pair(AGREED))


def test_a_confirmation_stays_a_retained_agreement(data):
    out = run(readers=gate.pair())
    assert out.changed and out.record["derivation"]["cited_change"]["rule"] == RETAINED_RULE


def test_an_earlier_logged_agreement_on_the_same_value_counts_with_the_new_one(data):
    # The logged attempt that was refused (value_differs) and a later read agree: no
    # disagreement in the epoch, so the later read corrects.
    gate.refused("value_differs", readers=gate.pair(AGREED))
    out = run()
    assert out.changed and len(gate.Data.attempts(data)) == 2


@pytest.mark.parametrize("readers", [
    [gate.reader("codex", "gpt-5", AGREED), gate.reader("codex-2", "openai", AGREED)],
    [gate.reader("claude", "claude-sonnet-5", AGREED), gate.reader("c2", "anthropic", AGREED)],
])
def test_same_family_readers_are_refused_before_any_read(data, readers):
    request = gate.serve()
    refused("reader_families_not_distinct", readers=readers, request=request)
    assert request.calls == [] and data.attempts() == []


def test_a_disagreement_in_the_epoch_blocks_the_correction(data):
    # The split's readers are the readers asked now (MODEL-603: a split by a changed reader
    # pair is re-read; ``test_model603_verify_gate`` covers that).
    gate.seed(data, complete=True, agreed=False, readers=[
        {"reader_id": "codex", "family": "gpt-5", "version": "1.0", "value": AGREED},
        {"reader_id": "claude", "family": "claude-sonnet-5", "version": "1.0",
         "value": ["text"]}])
    refused("prior_attempt_disagreed")


def test_an_answer_for_another_value_in_an_incomplete_attempt_blocks(data):
    gate.seed(data, readers=[{"reader_id": "codex", "family": "gpt-5", "version": "1",
                              "value": ["video"]}])
    refused("prior_attempt_disagreed")


def test_an_earlier_agreement_on_another_value_blocks(data):
    gate.refused("value_differs", readers=gate.pair(["video"]))
    refused("prior_attempt_disagreed")


def _held(data, value):
    data.log_rows = [verification("fact", f"{gate.SUBJECT}#{gate.FACET}", "mismatch",
                                  day="2026-11-01", value=value)]
    data.write()


@pytest.mark.parametrize("value", [AGREED, ["text"]])
def test_a_held_fact_is_refused_before_any_read(data, value):
    # A mismatch on the agreed value, or on a third value, holds the fact before any read; one on
    # the filed value is the one a correction may replace (MODEL-491 E2, below).
    _held(data, value)
    request = gate.serve()
    refused("quarantined", request=request)
    assert request.calls == [] and data.attempts() == []


def test_the_gate_reads_past_a_mismatch_on_the_value_a_correction_replaces(data):
    # Codex review 1: the gate used to refuse a mismatch on the filed value before any read, so
    # E2 helped only corrections filed already. Now it reads, logs the filed value with the
    # attempt, and the correction stands by the build's own test.
    _held(data, gate.FILED)
    out = run()
    assert out.changed, (out.reason, out.detail)
    assert out.record["value"] == AGREED
    assert data.attempts()[-1]["filed_value"] == gate.FILED


def test_a_mismatch_on_the_filed_value_still_holds_a_confirmation(data):
    _held(data, gate.FILED)
    out = run(readers=gate.pair())
    assert out.outcome == "refused" and out.reason == "quarantined" and out.record is None


def test_without_correct_a_mismatch_on_the_filed_value_holds_before_any_read(data):
    _held(data, gate.FILED)
    request = gate.serve()
    refused("quarantined", request=request, correct=False)
    assert request.calls == [] and data.attempts() == []


def test_a_licence_fact_is_not_corrected(data):
    data.sources[0]["kind"] = "provider_terms"
    data.fact.update(facet="licence.user_cap", value=1000, id=f"{gate.SUBJECT}#licence.user_cap")
    data.write()
    page = b"# Widget terms\n\nThe terms set out how many monthly users a licensee may serve.\n"
    out = refused("value_differs", facet="licence.user_cap", readers=gate.pair(2000),
                  request=gate.serve({gate.URL: page}))
    assert "licence" in out.detail


def test_a_ruled_fact_is_not_corrected(data):
    data.fact["derivation"] = {"owner_ruling": {"rule": "owner-ruling@1"}}
    data.write()
    assert not run().changed


def test_a_cite_only_page_is_still_left_to_cited_change(data):
    refused("host_cite_only", source_id="docs", request=gate.serve({gate.CITE_ONLY: gate.PAGE}))


def test_the_gate_asks_the_builds_own_test_of_the_record_as_filed(data):
    out = run()
    fact = filed_fact(data.fact, out.record)
    log = AttemptLog.read(data.root / ATTEMPTS_FILE)
    sources = {s["id"]: s["url"] for s in data.sources}
    today = datetime.now(UTC).date()
    assert correction_problem(fact, gate.SUBJECT, log=log, verdicts={}, sources=sources,
                              cutoff=today) is None


def test_reread_of_a_correction_stays_on_the_correction_rule(data):
    file_record(data, run().record)
    assert rr(gate.pair(AGREED)).outcome == "current"
    changed = gate.PAGE + b"More text.\n"
    out = rr(gate.pair(AGREED), changed)
    assert out.outcome == "confirmed", (out.reason, out.detail)
    assert out.record["derivation"]["cited_change"]["rule"] == RULE
    file_record(data, out.record)
    out = rr(gate.pair(["text"]), changed + b"x")
    assert out.outcome == "changed" and out.record["value"] == ["text"]
    # A caller's transport re-reads nothing into a correction.
    file_record(data, out.record)
    fact = {"subject": gate.SUBJECT, "facet": gate.FACET}
    out = reread(fact, source_id="readme", readers=gate.pair(["text"]),
                 request=gate.serve({gate.URL: changed + b"xy"}))
    assert out.outcome == "flagged" and out.reason == "correction_not_admitted"


def test_the_gates_correction_is_served_as_cited_by_the_build_and_the_site(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot
    from pipeline.load import load_models

    file_record(data, run().record)
    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root)))
    shown = index.fact(gate.SUBJECT, gate.FACET)
    assert shown.state == "known" and sorted(shown.value) == sorted(AGREED)
    record = index.record(shown.record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert "derivation" not in record
    (card,) = load_models(data.root)
    (cited,) = card.cited_facts
    assert cited["citation"]["status"] == "cited" and "derivation" not in cited
    # The same card with the agreement gone from the log, and a cite-only reference added
    # beside it: withheld on the site, out of the build.
    (data.root / ATTEMPTS_FILE).write_text("")
    data.fact["sources"].append({"source_id": "docs", "snapshot_ref": "sha256:" + "1" * 64,
                                 "cited_regions": ["model-spec"]})
    data.write()
    (card,) = load_models(data.root)
    assert card.cited_facts == [] and card.withheld_facets == (gate.FACET,)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root)))
    assert index.fact(gate.SUBJECT, gate.FACET).state != "known"


# --- the build: a correction enters only through its logged agreement -----------------------------

MID, FACET = "lab/alpha", "model.max_output_tokens"
URL = "https://lab.example.com/docs/models"  # src-lab-docs: a host that retains copies
PAGE, TEXT, PROMPT, REGION = "3" * 64, "a" * 64, "4" * 64, "5" * 64
AT = "2026-10-10T09:00:00+00:00"
FILED, VALUE = 4096, 8192
TODAY = date(2026, 10, 19)
OLD = verification("fact", f"{MID}#{FACET}", "verified", day="2026-09-20", value=FILED)


def agreement(epoch="initial", *, at=AT, values=(VALUE, VALUE), families=("openai", "anthropic"),
              facet=FACET, **kw):
    """A correction's agreement line as the gate logs it: its own fetch, its region hash, and the
    kind it filed (MODEL-491 E4 review), unless ``kw`` says otherwise."""
    kw.setdefault("kind", "correction")
    return {"subject": MID, "facet": facet, "epoch": epoch, "url": URL, "complete": True,
            "agreed": values[0] == values[1], "agreed_value": values[0], "harness": True,
            "page_sha256": PAGE, "text_sha256": TEXT, "prompt_sha256": PROMPT, "at": at,
            "region_sha256": REGION, "own_fetch": True,
            "readers": [{"reader_id": "a", "family": families[0], "version": "1",
                         "value": values[0]},
                        {"reader_id": "b", "family": families[1], "version": "1",
                         "value": values[1]}], **kw}


def raw(attempt):
    """The attempt's line as the gate's ``log_attempt`` writes it."""
    return json.dumps(attempt, sort_keys=True, ensure_ascii=False)


def corrected_row(attempt, *, value=VALUE, facet=FACET, line=None):
    from tests.snapshot_records import fact

    row = fact("model", MID, facet, value, source="src-lab-docs", outcome=None)
    row["sources"] = [{"source_id": "src-lab-docs",
                       "snapshot_ref": f"sha256:{attempt['page_sha256']}",
                       "retrieved_at": attempt["at"], "cited_regions": ["r1"]}]
    row["derivation"] = {"cited_change": {
        "rule": RULE, "sha256": attempt["page_sha256"], "text_sha256": attempt["text_sha256"],
        "url": attempt["url"], "previous_value": FILED, "epoch": attempt["epoch"],
        "agreement": line_hash(raw(attempt) if line is None else line),
        "region_sha256": attempt.get("region_sha256"),
        "readers": [{**r, "prompt_sha256": attempt["prompt_sha256"]} for r in attempt["readers"]]}}
    return row


CITE = "https://www.perplexity.ai/pro"  # a cite-only host


def build(row, attempts, log=(OLD,), *, as_of=TODAY, extra_sources=None):
    from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot

    from tests.snapshot_records import SOURCES, model

    inputs = SnapshotInputs(models=[model(MID, facts=[row])],
                            sources={**SOURCES, **(extra_sources or {})},
                            verifications=list(log),
                            cited_attempt_lines=[a if isinstance(a, str) else raw(a)
                                                 for a in attempts])
    return load_built_snapshot(build_snapshot(inputs, as_of=as_of))


def admitted(index, value=VALUE, facet=FACET):
    shown = index.fact(MID, facet)
    return shown.state == "known" and shown.value == value


def test_the_build_serves_a_correction_as_cited_never_as_verified():
    attempt = agreement()
    index = build(corrected_row(attempt), [attempt])
    assert admitted(index)
    record = index.record(index.fact(MID, FACET).record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert [s["source_id"] for s in record["citation"]["sources"]] == ["src-lab-docs"]
    served = json.dumps(record)
    assert "two-readers" not in served and "agreement" not in served and "derivation" not in served


def test_a_correction_without_its_logged_agreement_is_not_admitted():
    attempt = agreement()
    assert not admitted(build(corrected_row(attempt), []))


@pytest.mark.parametrize("forge", ["respelled", "never_logged", "not_harness", "no_hashes",
                                   "edited_value", "edited_reader"])
def test_a_forged_line_admits_nothing(forge):
    attempt = agreement()
    row, lines = corrected_row(attempt), [raw(attempt)]
    if forge == "respelled":  # the same fields in another spelling: not the logged line
        row = corrected_row(attempt, line=json.dumps(attempt))
    elif forge == "never_logged":  # hashes recomputed for a read that was never logged
        row = corrected_row(agreement(at="2026-10-12T09:00:00+00:00"))
    elif forge == "not_harness":
        seeded = agreement(harness=False)
        row, lines = corrected_row(seeded), [raw(seeded)]
    elif forge == "no_hashes":
        seeded = agreement(prompt_sha256="")
        row, lines = corrected_row(seeded), [raw(seeded)]
    elif forge == "edited_value":
        row["value"] = 16384
    elif forge == "edited_reader":
        row["derivation"]["cited_change"]["readers"][1]["family"] = "google"
    assert not admitted(build(row, lines)) and not admitted(build(row, lines), value=16384)


def test_same_family_readers_correct_nothing_in_the_build():
    attempt = agreement(families=("openai", "openai"))
    assert not admitted(build(corrected_row(attempt), [attempt]))
    attempt = agreement(families=("claude-sonnet-5", "anthropic"))
    assert not admitted(build(corrected_row(attempt), [attempt]))


def test_an_agreement_from_an_earlier_epoch_corrects_nothing():
    attempt = agreement()
    later = agreement("reread:" + "b" * 64, at="2026-10-11T09:00:00+00:00", values=(FILED, FILED),
                      text_sha256="b" * 64)
    assert not admitted(build(corrected_row(attempt), [attempt, later]))
    # An attempt in the corrected record's own re-read epoch is its rolling re-read: it stands.
    own = agreement("reread:" + TEXT, at="2026-10-11T09:00:00+00:00")
    assert admitted(build(corrected_row(attempt), [attempt, own]))


@pytest.mark.parametrize("other", ["disagreed", "other_value", "incomplete_other"])
def test_a_disagreement_in_the_epoch_undoes_the_correction(other):
    attempt = agreement()
    if other == "disagreed":
        extra = agreement(values=(VALUE, FILED), at="2026-10-09T09:00:00+00:00")
    elif other == "other_value":
        extra = agreement(values=(FILED, FILED), at="2026-10-09T09:00:00+00:00")
    else:
        extra = {**agreement(at="2026-10-09T09:00:00+00:00"), "complete": False, "agreed": None,
                 "readers": [{"reader_id": "a", "family": "openai", "version": "1",
                              "value": FILED}]}
        extra.pop("agreed_value")
    for lines in ([extra, attempt], [attempt, extra]):
        assert not admitted(build(corrected_row(attempt), lines))


def test_a_licence_fact_or_identity_field_is_never_corrected():
    assert owner_only("licence.user_cap") and owner_only("offering.api_model_id")
    assert not owner_only(FACET)
    attempt = agreement(facet="licence.user_cap", values=(2000, 2000))
    row = corrected_row(attempt, value=2000, facet="licence.user_cap")
    old = verification("fact", f"{MID}#licence.user_cap", "verified", value=FILED)
    assert not admitted(build(row, [attempt], log=(old,)), value=2000, facet="licence.user_cap")


@pytest.mark.parametrize("held", ["new_value", "third_value", "inline"])
def test_a_held_fact_is_not_corrected(held):
    # A mismatch on the replaced value no longer holds a correction (MODEL-491 E2, below); a
    # verdict on the corrected value, on a third value, or an ``unreachable`` still does.
    attempt = agreement()
    row, log = corrected_row(attempt), [OLD]
    if held == "new_value":
        log.append(verification("fact", f"{MID}#{FACET}", "mismatch", day="2026-10-01",
                                value=VALUE))
    elif held == "third_value":
        log.append(verification("fact", f"{MID}#{FACET}", "mismatch", day="2026-10-01",
                                value=16384))
    else:
        row["verification"] = verification("fact", f"{MID}#{FACET}", "unreachable",
                                            day="2026-10-01", value=FILED)
    assert not admitted(build(row, [attempt], log=log))


def test_a_ruled_or_cleared_record_is_not_a_correction():
    attempt = agreement()
    log = AttemptLog([raw(attempt)])
    sources = {"src-lab-docs": URL}
    row = corrected_row(attempt)
    assert correction_problem(row, MID, log=log, verdicts={}, sources=sources, cutoff=TODAY) \
        is None
    ruled = copy.deepcopy(row)
    ruled["derivation"]["owner_ruling"] = {"rule": "owner-ruling@1"}
    cleared = copy.deepcopy(row)
    cleared["derivation"]["cited_change"]["clearing_epoch"] = "initial"
    for record in (ruled, cleared):
        assert correction_problem(record, MID, log=log, verdicts={}, sources=sources,
                                  cutoff=TODAY) is not None


def test_an_agreement_after_the_builds_cutoff_corrects_nothing():
    attempt = agreement()
    assert not admitted(build(corrected_row(attempt), [attempt], as_of=date(2026, 10, 9)))
    assert admitted(build(corrected_row(attempt), [attempt], as_of=date(2026, 10, 10)))


def test_a_correction_on_a_cite_only_page_takes_the_cite_only_path():
    attempt = {**agreement(), "url": "https://www.perplexity.ai/pro"}
    row = corrected_row(attempt)
    log = AttemptLog([raw(attempt)])
    assert correction_problem(row, MID, log=log, verdicts={},
                              sources={"src-lab-docs": attempt["url"]}, cutoff=TODAY) \
        == "the agreement did not read a page whose host retains copies"


def test_a_failed_correction_stays_out_whatever_else_would_admit_it():
    # Review fix 1: a corrected value is served only through the shared test. A verified verdict
    # on it, or a cite-only reference added beside it, never stands in for the test.
    attempt = agreement()
    row = corrected_row(attempt)
    assert is_correction(row)
    verified = verification("fact", f"{MID}#{FACET}", "verified", day="2026-10-12", value=VALUE)
    assert not admitted(build(row, [], log=(OLD, verified)))
    beside = copy.deepcopy(row)
    beside["sources"].append({"source_id": "src-cite", "snapshot_ref": "sha256:" + "6" * 64,
                              "cited_regions": ["r1"]})
    assert not admitted(build(beside, [], extra_sources={"src-cite": CITE}))
    assert admitted(build(beside, [attempt], extra_sources={"src-cite": CITE}))


def test_a_self_asserted_harness_row_is_not_the_gates_own_fetch():
    # Review fix 2: ``harness: true`` alone is never enough.
    for forged in (agreement(own_fetch=None), agreement(region_sha256=None),
                   agreement(region_sha256="z" * 64)):
        forged = {k: v for k, v in forged.items() if v is not None}
        assert not admitted(build(corrected_row(forged), [forged]))
    other = agreement()
    row = corrected_row(other)
    row["derivation"]["cited_change"]["region_sha256"] = "6" * 64  # not the region logged
    assert not admitted(build(row, [other]))


def test_a_copied_stale_agreement_does_not_move_the_scan_forward():
    # Review fix 3: only the first occurrence counts, and its epoch must be the current one.
    attempt = agreement()
    later = agreement("reread:" + "b" * 64, at="2026-10-11T09:00:00+00:00", values=(FILED, FILED),
                      text_sha256="b" * 64)
    assert not admitted(build(corrected_row(attempt), [attempt, later, attempt]))


def test_a_copied_older_epoch_line_does_not_suppress_a_valid_correction():
    # Review round 2: a byte-identical copy of an older epoch's line, appended after the
    # agreement, is that older line, not a later attempt.
    older = agreement("reread:" + "c" * 64, at="2026-10-01T09:00:00+00:00",
                      values=(FILED, FILED), text_sha256="c" * 64)
    attempt = agreement()
    assert admitted(build(corrected_row(attempt), [older, attempt]))
    assert admitted(build(corrected_row(attempt), [older, attempt, older]))
    # A new line in another epoch after the agreement still undoes it.
    fresh = {**older, "at": "2026-10-11T09:00:00+00:00"}
    assert not admitted(build(corrected_row(attempt), [older, attempt, fresh]))


def test_the_cutoff_is_compared_in_utc():
    # Review fix 4: 02:00 at +05:00 on the 10th is the 9th in UTC; 22:00 at -05:00 on the 9th
    # is the 10th.
    east = agreement(at="2026-10-10T02:00:00+05:00")
    assert admitted(build(corrected_row(east), [east], as_of=date(2026, 10, 9)))
    west = agreement(at="2026-10-09T22:00:00-05:00")
    assert not admitted(build(corrected_row(west), [west], as_of=date(2026, 10, 9)))


def test_every_identity_facet_in_the_registry_is_the_owners():
    # Review fix 5: read from the registry (``identity: true``), never a hand list.
    import yaml as _yaml
    from decision.registry import REGISTRY_DIR

    entries = _yaml.safe_load((REGISTRY_DIR / "facets.yaml").read_text())["facets"]
    identity = {e["id"] for e in entries if e.get("identity") is True}
    assert {"offering.provider", "offering.api_model_id", "offering.router_slug"} <= identity
    assert all(owner_only(f) for f in identity)
    assert not owner_only("model.max_output_tokens") and owner_only("not.a_facet")
    row = corrected_row(agreement(facet="offering.provider", values=("acme", "acme")),
                        value="acme", facet="offering.provider")
    log = AttemptLog([raw(agreement(facet="offering.provider", values=("acme", "acme")))])
    assert correction_problem(row, MID, log=log, verdicts={}, sources={"src-lab-docs": URL},
                              cutoff=TODAY) == "a licence fact or an identity field is the owner's"


def test_the_gate_corrects_only_from_its_own_fetch(data):
    out = run(caller=True)
    assert out.reason == "correction_not_admitted" and "own" in out.detail
    assert data.attempts()[-1].get("own_fetch") is None
    assert run().changed and data.attempts()[-1]["own_fetch"] is True


# --- MODEL-491 E2: a mismatch on the replaced value does not hold a correction -------------------

def _old_mismatch(day="2026-10-01", value=FILED, outcome="mismatch"):
    return verification("fact", f"{MID}#{FACET}", outcome, day=day, value=value)


def test_a_mismatch_on_the_replaced_value_no_longer_holds_the_correction():
    attempt = agreement(filed_value=FILED)
    index = build(corrected_row(attempt), [attempt], log=[_old_mismatch()])
    assert admitted(index)
    record = index.record(index.fact(MID, FACET).record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    log = AttemptLog([raw(attempt)])
    verdicts = {("fact", f"{MID}#{FACET}", _old_mismatch()["target"]["value_hash"]):
                ("2026-10-01", 1, _old_mismatch())}
    assert correction_problem(corrected_row(attempt), MID, log=log, verdicts=verdicts,
                              sources={"src-lab-docs": URL}, cutoff=TODAY) is None


@pytest.mark.parametrize("bypass", ["unreachable", "after_agreement", "filed_is_value",
                                    "no_filed_value", "not_a_correction"])
def test_only_an_earlier_mismatch_on_the_replaced_value_is_set_aside(bypass):
    attempt = agreement(filed_value=FILED)
    row, log = corrected_row(attempt), [_old_mismatch()]
    if bypass == "unreachable":  # an unreachable source says nothing about the old value
        log = [_old_mismatch(outcome="unreachable")]
    elif bypass == "after_agreement":  # a verdict after the agreement is not on what it replaced
        log = [_old_mismatch(day="2026-10-11")]
    elif bypass == "filed_is_value":  # a line logging the corrected value as filed releases nothing
        attempt = agreement(filed_value=VALUE)
        row = corrected_row(attempt)
        log.append(_old_mismatch(value=VALUE))
    elif bypass == "no_filed_value":  # an agreement logged without the filed value
        attempt = agreement()
        row = corrected_row(attempt)
    else:  # a cite-only rule-15 change or a confirmation is not a correction
        row["derivation"]["cited_change"]["rule"] = RETAINED_RULE
    assert not admitted(build(row, [attempt], log=log))


def test_a_third_value_mismatch_is_never_relabelled_by_the_record():
    # Codex review 2: the record's own ``previous_value`` names nothing; the replaced value is the
    # one logged on the agreement's line. A mismatch on a third value still holds the correction.
    attempt = agreement(filed_value=FILED)
    row = corrected_row(attempt)
    row["derivation"]["cited_change"]["previous_value"] = 16384
    third = _old_mismatch(value=16384)
    assert not admitted(build(row, [attempt], log=[third]))
    log = AttemptLog([raw(attempt)])
    verdicts = _Compiler._verification_log([third])
    assert correction_problem(row, MID, log=log, verdicts=verdicts,
                              sources={"src-lab-docs": URL}, cutoff=TODAY) is not None
    # The real replaced value is still set aside, whatever the record states.
    assert admitted(build(row, [attempt], log=[_old_mismatch()]))


# --- MODEL-491 E1: a rule-16 confirmation is served as cited -------------------------------------

def confirmed_row(attempt, *, value=FILED, facet=FACET):
    row = corrected_row(attempt, value=value, facet=facet)
    block = row["derivation"]["cited_change"]
    for key in ("epoch", "agreement", "region_sha256"):
        block.pop(key)
    block.update(rule=RETAINED_RULE, previous_value=value)
    return row


def confirming(**kw):
    """A confirmation's attempt: the filed value, logged before ``own_fetch`` existed."""
    attempt = agreement(values=kw.pop("values", (FILED, FILED)), **kw)
    attempt.pop("own_fetch")
    attempt.pop("region_sha256")
    attempt["kind"] = "confirmation"  # as the gate writes it now
    return attempt


def test_a_confirmation_is_served_as_cited_when_nothing_else_admits_it():
    attempt = confirming()
    row = confirmed_row(attempt)
    assert is_confirmation(row) and not is_correction(row)
    assert not admitted(build(row, [], log=()), value=FILED)  # no logged agreement: nothing
    index = build(row, [attempt], log=())
    assert admitted(index, value=FILED)
    record = index.record(index.fact(MID, FACET).record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert [s["source_id"] for s in record["citation"]["sources"]] == ["src-lab-docs"]


def test_the_verified_path_wins_over_a_confirmation():
    attempt = confirming()
    index = build(confirmed_row(attempt), [attempt], log=(OLD,))
    assert admitted(index, value=FILED)
    record = index.record(index.fact(MID, FACET).record_id)
    assert record["verification"] is not None and record.get("citation") is None
    assert confirmation_citation(confirmed_row(attempt), MID, log=AttemptLog([raw(attempt)]),
                                 verdicts={("fact", f"{MID}#{FACET}",
                                            OLD["target"]["value_hash"]): ("2026-09-20", 1, OLD)},
                                 sources={"src-lab-docs": URL}, cutoff=TODAY) is None


@pytest.mark.parametrize("bypass", [
    "same_family", "unknown_family", "other_value", "disagreed", "incomplete_other",
    "later_epoch", "held_same", "held_other", "inline_unreachable", "licence",
    "cite_only", "after_cutoff", "not_harness", "no_hashes", "edited_sha", "edited_reader",
    "edited_value", "ruled", "cleared", "not_disclosed", "respelled_other_subject"])
def test_a_confirmation_that_fails_the_shared_test_admits_nothing(bypass):
    attempt, lines, log, sources = confirming(), None, [], None
    facet, value = FACET, FILED
    if bypass == "same_family":
        attempt = confirming(families=("openai", "openai"))
    elif bypass == "unknown_family":
        attempt = confirming(families=("unknown", "anthropic"))
    elif bypass == "other_value":  # the readers agreed on another value than the filed one
        attempt = confirming(values=(VALUE, VALUE))
    elif bypass == "disagreed":
        lines = [confirming(values=(FILED, VALUE), at="2026-10-09T09:00:00+00:00"), attempt]
    elif bypass == "incomplete_other":
        extra = {**confirming(at="2026-10-09T09:00:00+00:00"), "complete": False, "agreed": None,
                 "readers": [{"reader_id": "a", "family": "openai", "version": "1",
                              "value": VALUE}]}
        extra.pop("agreed_value")
        lines = [attempt, extra]
    elif bypass == "later_epoch":
        lines = [attempt, confirming(epoch="reread:" + "b" * 64, text_sha256="b" * 64,
                                     at="2026-10-11T09:00:00+00:00")]
    elif bypass == "held_same":
        log = [_old_mismatch(value=FILED)]
    elif bypass == "held_other":
        log = [_old_mismatch(value=VALUE)]
    elif bypass == "licence":
        facet, value = "licence.user_cap", 2000
        attempt = confirming(facet=facet, values=(2000, 2000))
    elif bypass == "cite_only":
        attempt = {**confirming(), "url": CITE}
        sources = {"src-lab-docs": CITE}
    elif bypass == "not_harness":
        attempt = confirming(harness=False)
    elif bypass == "no_hashes":
        attempt = confirming(prompt_sha256="")
    row = confirmed_row(attempt, value=value, facet=facet)
    block = row["derivation"]["cited_change"]
    if bypass == "inline_unreachable":
        row["verification"] = _old_mismatch(outcome="unreachable")
    elif bypass == "after_cutoff":
        pass
    elif bypass == "edited_sha":
        block["sha256"] = "6" * 64
    elif bypass == "edited_reader":
        block["readers"][1]["family"] = "google"
    elif bypass == "edited_value":
        row["value"] = 2048
    elif bypass == "ruled":
        row["derivation"]["owner_ruling"] = {"rule": "owner-ruling@1"}
    elif bypass == "cleared":
        block["clearing_epoch"] = "initial"
    elif bypass == "not_disclosed":
        row.update(state="not_disclosed", value=None)
    elif bypass == "respelled_other_subject":
        attempt = {**attempt, "subject": "lab/beta"}
    lines = lines or [attempt]
    as_of = date(2026, 10, 9) if bypass == "after_cutoff" else TODAY
    problem = confirmation_problem(row, MID, log=AttemptLog([raw(a) for a in lines]),
                                   verdicts=_Compiler._verification_log(log),
                                   sources=sources or {"src-lab-docs": URL},
                                   cutoff=as_of)
    assert problem is not None
    if bypass == "cite_only":
        return  # a cite-only reference is rule 14's own cited path, not this one
    shown = build(row, lines, log=log, as_of=as_of).fact(MID, facet)
    assert not (shown.state == "known" and shown.value == row.get("value"))


def test_the_gate_the_build_and_the_site_take_one_decision(tmp_path):
    # The site loader shows a confirmation as cited exactly when the build serves it so.
    from pipeline.load import _confirmed_citation

    attempt = confirming()
    row = confirmed_row(attempt)
    log = AttemptLog([raw(attempt)])
    sources = {"src-lab-docs": URL}
    held = _Compiler._verification_log([_old_mismatch()])
    for verdicts, served in (({}, True), (held, False)):
        shown = _confirmed_citation(row, MID, (log, verdicts, TODAY), sources)
        assert (shown is not None) is served
        assert admitted(build(row, [attempt], log=[] if not verdicts else [_old_mismatch()]),
                        value=FILED) is served


def test_the_gate_refuses_a_confirmation_the_build_would_not_serve(data, monkeypatch):
    # The gate files a confirmation only when the build's own test admits it as filed.
    import decision.retained_correction as rc

    monkeypatch.setattr(rc, "confirmation_problem", lambda *a, **k: "a refusal from the test")
    out = run(readers=gate.pair())
    assert out.outcome == "refused" and out.reason == "confirmation_not_admitted"
    assert out.record is None


def test_a_card_without_a_stated_id_is_ranked_on_its_location_id():
    # The site loader reads the card as written; the build gives it its location id. Both must
    # see the same verified verdict, so the verified path wins on both.
    attempt = confirming()
    row = confirmed_row(attempt)
    row.pop("id")
    verdicts = _Compiler._verification_log([OLD])
    assert confirmation_citation(row, MID, log=AttemptLog([raw(attempt)]), verdicts=verdicts,
                                 sources={"src-lab-docs": URL}, cutoff=TODAY) is None


def test_a_disagreement_in_the_current_reread_epoch_voids_a_confirmation():
    # Codex review 3: a later disagreement in the record's own re-read epoch voids an earlier
    # confirmation, for the build, the site loader and the gate (one test).
    from decision.cited_change import fact_epoch
    from pipeline.load import _confirmed_citation

    attempt = confirming()
    row = confirmed_row(attempt)
    own = fact_epoch(row)
    assert own != attempt["epoch"]
    for later in (confirming(epoch=own, values=(FILED, VALUE), at="2026-10-12T09:00:00+00:00"),
                  confirming(epoch=own, values=(VALUE, VALUE), at="2026-10-12T09:00:00+00:00"),
                  {**confirming(epoch=own, at="2026-10-12T09:00:00+00:00"), "complete": False,
                   "agreed": None, "readers": [{"reader_id": "a", "family": "openai",
                                                "version": "1", "value": VALUE}]}):
        lines = [attempt, later]
        log = AttemptLog([raw(a) for a in lines])
        assert confirmation_problem(row, MID, log=log, verdicts={},
                                    sources={"src-lab-docs": URL}, cutoff=TODAY) is not None
        assert _confirmed_citation(row, MID, (log, {}, TODAY), {"src-lab-docs": URL}) is None
        assert not admitted(build(row, lines, log=()), value=FILED)
    # An agreeing re-read in that epoch keeps it.
    again = confirming(epoch=own, at="2026-10-12T09:00:00+00:00")
    assert admitted(build(row, [attempt, again], log=()), value=FILED)


def test_the_loader_drops_a_confirmation_the_build_rejects_as_stale(monkeypatch):
    # Codex review 4: one staleness test for the build and the site loader.
    import decision.snapshot as snapshot
    from pipeline.load import _confirmed_citation

    attempt = confirming()
    row = confirmed_row(attempt)
    inputs = (AttemptLog([raw(attempt)]), {}, TODAY)
    sources = {"src-lab-docs": URL}
    assert _confirmed_citation(row, MID, inputs, sources, TODAY) is not None
    stale = {**row, "measurement": {"window": {"end": "2026-08-01T00:00:00+00:00"}}}
    monkeypatch.setattr(snapshot, "fact_measurement_stale",
                        lambda fact, as_of: fact.get("measurement") is not None)
    assert _confirmed_citation(stale, MID, inputs, sources, TODAY) is None
    assert _confirmed_citation(row, MID, inputs, sources, TODAY) is not None


def test_the_staleness_helper_is_the_builds_own_test():
    from decision.model import MEASUREMENT_STALE_AFTER_DAYS
    from decision.snapshot import fact_measurement_stale

    measurement = {
        "measured_by": "ModelSpec", "method": "m", "method_url": "https://lab.example.com/m",
        "workload": "w", "effort": "high", "reasoning_tokens": 0, "provenance": "live",
        "run_id": "r", "vantage": "v", "n": 1, "time_slots": 1, "days": 1, "failure_rate": 0,
        "median": 1.0, "iqr": [1.0, 1.0], "interval": [1.0, 1.0],
        "window": {"start": "2026-09-01T00:00:00+00:00", "end": "2026-09-02T00:00:00+00:00"}}
    fact = {"measurement": measurement}
    fresh = date(2026, 9, 2)
    late = date.fromordinal(fresh.toordinal() + MEASUREMENT_STALE_AFTER_DAYS + 1)
    assert not fact_measurement_stale(fact, fresh) and fact_measurement_stale(fact, late)
    assert not fact_measurement_stale({}, late) and not fact_measurement_stale(fact, None)


def test_a_corrected_fact_is_re_read_past_the_mismatch_on_the_value_it_replaced(data):
    # Codex confirm: the gate judged its pre-read hold only against the filed value, so an
    # admitted correction could not be re-read while the mismatch on the value it replaced stayed
    # logged. It now asks the build's own helper, which follows the logged agreements.
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot
    from pipeline.load import load_models

    _held(data, gate.FILED)
    out = run()
    assert out.changed, (out.reason, out.detail)
    file_record(data, out.record)
    (data.root / "benchmarks").mkdir(exist_ok=True)

    def served():
        shown = load_built_snapshot(build_snapshot(collect_repo(data.root))).fact(
            gate.SUBJECT, gate.FACET)
        (card,) = load_models(data.root)
        return (shown.state == "known" and sorted(shown.value) == sorted(AGREED),
                [f["facet"] for f in card.cited_facts] == [gate.FACET])

    assert served() == (True, True)
    changed = gate.PAGE + b"More text.\n"
    out = rr(gate.pair(AGREED), changed)
    assert out.outcome == "confirmed", (out.reason, out.detail)
    assert out.record["derivation"]["cited_change"]["rule"] == RULE
    assert data.attempts()[-1]["filed_value"] == AGREED  # the re-read logs the corrected value
    file_record(data, out.record)
    assert served() == (True, True)  # the build follows the lineage to the replaced value


def test_a_third_value_mismatch_still_blocks_a_re_read_of_a_correction(data):
    _held(data, gate.FILED)
    file_record(data, run().record)
    data.log_rows.append(verification("fact", f"{gate.SUBJECT}#{gate.FACET}", "mismatch",
                                      day="2026-11-02", value=["text"]))
    data.write()
    before = len(data.attempts())
    own(gate.serve({gate.URL: gate.PAGE + b"More text.\n"}))
    out = reread({"subject": gate.SUBJECT, "facet": gate.FACET}, source_id="readme",
                 readers=gate.pair(AGREED))
    assert out.reason == "quarantined" and len(data.attempts()) == before  # no reader asked


def test_a_same_value_reread_of_a_correction_logs_kind_correction(data):
    # MODEL-491 E4 review round 3: a corrected fact re-read on the same value files a correction.
    # Its line logs filed_value equal to agreed_value, so the kind is never inferred from values:
    # the gate writes it into the line, under the line's hash.
    from decision.quarantine_clearing import line_kind

    first = run()
    assert first.changed and data.attempts()[-1]["kind"] == "correction"
    file_record(data, first.record)
    out = rr(gate.pair(AGREED), gate.PAGE + b"More text.\n")
    assert out.outcome == "confirmed", (out.reason, out.detail)
    line = data.attempts()[-1]
    assert line["filed_value"] == line["agreed_value"] and line["kind"] == "correction"
    assert line_kind(line, gate.FACET) == "correction"
    # The same read with the record relabelled as a rule-16 confirmation serves nothing.
    relabelled = copy.deepcopy(out.record)
    relabelled["derivation"]["cited_change"]["rule"] = RETAINED_RULE
    fact = filed_fact(data.fact, relabelled)
    log = AttemptLog(raw_lines(data))
    urls = {"readme": gate.URL}
    assert confirmation_problem(fact, gate.SUBJECT, log=log, verdicts={}, sources=urls,
                                cutoff=datetime.now(UTC).date()) is not None


def test_a_confirmation_read_logs_kind_confirmation(data):
    out = run(readers=gate.pair(), correct=False)
    assert out.changed and data.attempts()[-1]["kind"] == "confirmation"


@pytest.mark.parametrize("line,kind", [
    ({"own_fetch": True}, None),  # untagged: refuses without its positive test
    ({"own_fetch": True, "filed_value": FILED}, None),
    ({}, None),  # untagged, no own fetch: still no proof it was admitted
    ({"own_fetch": True, "filed_value": 2048, "region_sha256": REGION}, None),
    ({"kind": "confirmation", "own_fetch": True}, "confirmation"),
    ({"kind": "correction"}, "correction"),
    ({"kind": "other"}, None),
])
def test_an_untagged_line_refuses_by_default(line, kind):
    from decision.quarantine_clearing import line_kind

    attempt = {**agreement(values=(FILED, FILED)), **line}
    for key in ("own_fetch", "region_sha256", "kind"):
        if key not in line:
            attempt.pop(key, None)
    assert line_kind(attempt, FACET) == kind


# --- MODEL-491: the data-trust audit dates an admitted correction or confirmation ---------------

def _compiled(row, attempts, log=(OLD,), *, as_of=TODAY):
    from decision.registry import default
    from decision.snapshot import SnapshotInputs, _compile

    from tests.snapshot_records import SOURCES, model

    inputs = SnapshotInputs(models=[model(MID, facts=[row])], sources=dict(SOURCES),
                            verifications=list(log),
                            cited_attempt_lines=[raw(a) for a in attempts])
    return inputs, _compile(inputs, default(), None, as_of, False)


def _key(row):
    from decision.model import value_hash

    return MID, row["id"], value_hash(row["value"])


def _dates(row, attempts, log=(OLD,), *, as_of=TODAY):
    from scripts.data_trust.catalogue import _agreement_dates

    return _agreement_dates(*_compiled(row, attempts, log, as_of=as_of))


def test_an_admitted_correction_is_dated_by_its_logged_agreement():
    attempt = agreement(at="2026-10-10T23:30:00-04:00")  # the UTC day is 2026-10-11
    row = corrected_row(attempt)
    row["derivation"]["cited_change"]["read_date"] = "2026-01-01"  # what the record states
    assert _dates(row, [attempt], as_of=date(2026, 10, 19)) == {_key(row): "2026-10-11"}
    log = AttemptLog([raw(attempt)])
    assert agreement_day(row, MID, log=log, verdicts={}, sources={"src-lab-docs": URL},
                         cutoff=TODAY) == date(2026, 10, 11)


def test_a_correction_that_also_carries_a_retaining_ruling_is_never_dated_by_the_ruling():
    from scripts.data_trust.catalogue import _agreement_dates

    attempt = agreement()
    row = corrected_row(attempt)
    row["sources"][0]["retrieved_at"] = "2026-10-12T00:00:00+00:00"  # not the agreement day
    inputs, compiler = _compiled(row, [attempt])
    # The filer keeps an existing derivation block, so the authored fact may carry both.
    row["derivation"]["owner_ruling"] = {"section": {"text": "a section"},
                                         "source_ids": ["src-lab-docs"]}
    # The correction's own test (``agreement_day``) rules, never the ruling's source retrieval
    # (2026-10-12): it refuses the extra block, so the fact stays undated.
    assert _agreement_dates(inputs, compiler) == {}
    del row["derivation"]["owner_ruling"]
    assert _agreement_dates(inputs, compiler) == {_key(row): "2026-10-10"}


def test_an_admitted_confirmation_is_dated_by_its_logged_agreement():
    attempt = confirming()
    row = confirmed_row(attempt)
    assert _dates(row, [attempt], log=()) == {_key(row): "2026-10-10"}


@pytest.mark.parametrize("fails", ["no_line", "same_family", "held", "after_cutoff",
                                   "confirmation_held", "plain_fact"])
def test_a_record_that_fails_the_shared_test_stays_undated(fails):
    attempt, row, log, lines = agreement(), None, [OLD], None
    as_of = TODAY
    if fails == "no_line":
        row, lines = corrected_row(attempt), []
    elif fails == "same_family":
        attempt = agreement(families=("openai", "openai"))
    elif fails == "held":
        log.append(_old_mismatch(value=VALUE))
    elif fails == "after_cutoff":
        as_of = date(2026, 10, 9)
    elif fails == "confirmation_held":
        attempt = confirming()
        row, log = confirmed_row(attempt), [_old_mismatch(value=FILED)]
    else:
        row = corrected_row(attempt)
        row.pop("derivation")
    row = row or corrected_row(attempt)
    assert _dates(row, [attempt] if lines is None else lines, log, as_of=as_of) == {}


def test_only_a_record_the_build_admitted_is_dated():
    # Codex review 1: a date is keyed by (card, fact id, value hash) and given only to the record
    # the build admitted for that subject and facet, never to another with the same id.
    from scripts.data_trust.catalogue import _agreement_dates

    attempt = agreement()
    row = corrected_row(attempt)
    inputs, compiler = _compiled(row, [attempt])
    assert _agreement_dates(inputs, compiler) == {_key(row): "2026-10-10"}
    rid = row["id"]
    kept = compiler.records[rid]
    compiler.records[rid] = {**kept, "value": 16384}  # the served record has another value
    assert _agreement_dates(inputs, compiler) == {}
    compiler.records[rid] = kept
    compiler.fact_records[MID].pop(FACET)  # the build did not admit it
    assert _agreement_dates(inputs, compiler) == {}


def _served(row, attempt, verification=None):
    return {**{k: v for k, v in row.items() if k != "derivation"}, "verification": verification,
            "citation": {"status": "cited", "sources": [
                {"source_id": "src-lab-docs", "url": URL,
                 "snapshot_ref": row["sources"][0]["snapshot_ref"],
                 "retrieved_at": attempt["at"]}]}}


def test_the_audit_dates_only_records_the_shared_test_admits():
    from scripts.data_trust.catalogue import Catalogue, _records

    attempt = agreement()
    row = corrected_row(attempt)
    for dated, want in (({_key(row): "2026-10-10"}, "2026-10-10"), ({}, None),
                        ({(MID, row["id"], "sha256:" + "0" * 64): "2026-10-10"}, None),
                        ({("lab/beta", row["id"], _key(row)[2]): "2026-10-10"}, None)):
        c = Catalogue(sources={"src-lab-docs": {"id": "src-lab-docs", "url": URL}})
        _records(c, [_served(row, attempt)], MID, "fact", {}, dated)
        assert c.facts[0]["read_date"] == want


def test_the_agreement_day_is_authoritative_over_a_logged_verification():
    # Codex review 2: a matching logged verification never sets an admitted correction's date.
    from scripts.data_trust.catalogue import Catalogue, _records

    attempt = agreement()
    row = corrected_row(attempt)
    other = verification("fact", row["id"], "verified", day="2026-11-20", value=VALUE)
    c = Catalogue(sources={"src-lab-docs": {"id": "src-lab-docs", "url": URL}})
    c.verifications[("fact", row["id"])] = other
    c.logged_verifications[("fact", row["id"])] = other
    _records(c, [_served(row, attempt)], MID, "fact", {}, {_key(row): "2026-10-10"})
    assert c.facts[0]["read_date"] == "2026-10-10"
    c = Catalogue(sources={"src-lab-docs": {"id": "src-lab-docs", "url": URL}})
    c.verifications[("fact", row["id"])] = other
    c.logged_verifications[("fact", row["id"])] = other
    _records(c, [_served(row, attempt)], MID, "fact", {}, {})
    assert c.facts[0]["read_date"] != "2026-10-10"


def test_an_untagged_correction_is_not_served_even_with_an_admitting_claim():
    # Codex review of #1203: the build regression for corrections. An older correction line,
    # untagged, with a claim its writer filed for this read, serves nothing; tagged, it serves.
    from decision.snapshot import SnapshotInputs, build_snapshot, load_built_snapshot

    from tests.snapshot_records import SOURCES, model

    claim = {"event": "collected", "at": "2026-10-10T08:59:58+00:00", "claim": {
        "target": {"kind": "fact", "id": f"{MID}#{FACET}"}, "value": VALUE, "field": FACET,
        "names": [MID], "conditions": {},
        "sources": [{"source_id": "src-lab-docs", "snapshot_ref": f"sha256:{PAGE}"}],
        "collector": {"agent": "cited-change-gate", "model_family": "deterministic",
                      "method": RULE}}}

    def served(attempt):
        inputs = SnapshotInputs(models=[model(MID, facts=[corrected_row(attempt)])],
                                sources=dict(SOURCES), verifications=[OLD],
                                cited_attempt_lines=[raw(attempt)],
                                clearing_history={f"{MID}#{FACET}": [claim]})
        return admitted(load_built_snapshot(build_snapshot(inputs, as_of=TODAY)))

    untagged = agreement(filed_value=FILED)
    untagged.pop("kind")
    assert not served(untagged)
    assert served(agreement(filed_value=FILED))
