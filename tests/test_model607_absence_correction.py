"""MODEL-607 (a): two readers' agreed absence corrects a filed value to ``not_disclosed``.

On a page whose host retains copies, two readers of distinct families who both answer that the
page does not state the value may correct a filed value to ``not_disclosed`` through the
retained-page correction path (``retained_agreement(correct=True)``, rule
``retained_correction.RULE``); the fact's held listing then ends through the shared
``held_list.end_after_refile``. The riskiest rule: no single reading counts twice, and a missing
answer or a missing tag is never evidence of absence. Every fixture is synthetic.
"""

import json
import socket
from datetime import UTC, date, datetime, timedelta

import pytest
from decision import cited_change as gate_module
from decision.cited_change import retained_agreement
from decision.cited_reader import ATTEMPTS_FILE, Reader
from decision.held_list import HELD_FILE, end_after_refile
from decision.quarantine_clearing import AttemptLog, line_hash
from decision.retained_correction import RULE, correction_problem, filed_fact

import tests.test_model603_verify_gate as base
from tests.test_model603_held_listing_end import bound, card_fact, check, listing
from tests.test_model603_verify_gate import FACET, FILED, LONG, SUBJECT, pair, reader, serve


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tests.test_reader_template_v2 import close_facet

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))
    # These tests exercise @1 absence corrections on FACET (MODEL-607); keep FACET on @1 after
    # 2026-12-21.
    close_facet(monkeypatch, FACET)


@pytest.fixture
def data(tmp_path, monkeypatch):
    found = base.Data(tmp_path / "data", monkeypatch)
    monkeypatch.setattr(gate_module, "_http_once", serve(LONG))  # the gate's own fetch
    return found


def run(**kw):
    args = dict(subject=SUBJECT, facet=FACET, source_id="readme", readers=pair(None),
                correct=True)
    args.update(kw)
    return retained_agreement(**args)


def refile(data, outcome):
    assert outcome.changed, (outcome.reason, outcome.detail)
    record = {k: v for k, v in outcome.record.items() if k not in {"clearings", "read_against"}}
    data.facts = [filed_fact(data.fact, record)]
    data.write()
    return data.fact


def problem(data, fact=None, *, lines=None):
    if lines is not None:
        (data.root / ATTEMPTS_FILE).write_text("".join(x + "\n" for x in lines))
    sources = {r["id"]: r["url"] for r in data.sources}
    return correction_problem(fact or card_fact(data, FACET), SUBJECT,
                              log=AttemptLog.read(data.root / ATTEMPTS_FILE), verdicts={},
                              sources=sources, cutoff=datetime.now(UTC).date() + timedelta(days=1))


def raw_lines(data):
    return (data.root / ATTEMPTS_FILE).read_text().splitlines()


# --- positives -----------------------------------------------------------------------------------


def test_an_agreed_absence_corrects_a_filed_value_when_asked(data):
    out = run()
    assert out.changed, (out.reason, out.detail)
    rec, block = out.record, out.record["derivation"]["cited_change"]
    assert rec["value"] is None and rec["state"] == "not_disclosed"
    assert block["rule"] == RULE and block["previous_value"] == FILED
    assert all(r["value"] is None and r["finding"] == "not_stated" for r in block["readers"])
    (line,) = data.attempts()
    assert line["kind"] == "correction" and line["agreed_value"] is None
    assert block["agreement"] == line_hash(raw_lines(data)[-1])
    refile(data, out)
    assert problem(data) is None


def test_the_build_serves_the_absence_correction_as_not_disclosed(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot

    refile(data, run())
    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root)))
    shown = index.fact(SUBJECT, FACET)
    assert shown.state == "not_disclosed" and shown.value is None
    record = index.record(shown.record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert "derivation" not in record


def test_the_listing_ends_through_end_after_refile(data):
    entry = listing(FACET, value_hash=bound(FILED))
    (data.root / HELD_FILE).write_text(json.dumps(entry, sort_keys=True) + "\n")
    refile(data, run())
    assert check(data, FACET, entry)[1] != []  # before its end row the listing fails as before
    out = end_after_refile(data.root, SUBJECT, FACET, write=True)
    assert out["outcome"] == "ended" and out["written"], out
    data.log_rows = [json.loads(x) for x in
                     (data.root / "verification/log.jsonl").read_text().splitlines()]
    assert check(data, FACET, entry) == (set(), [])


def test_a_reread_of_an_absence_correction_stays_on_the_correction_rule(data):
    refile(data, run())
    monkeyed = serve(LONG + b"More words about Widget 7B.\n")
    gate_module._http_once = monkeyed  # restored by the fixture's monkeypatch
    out = run(correct=False)
    assert out.changed, (out.reason, out.detail)
    assert out.record["derivation"]["cited_change"]["rule"] == RULE
    assert out.record["state"] == "not_disclosed"


# --- negatives: the gate -------------------------------------------------------------------------


def test_without_the_flag_an_absence_on_a_known_fact_files_nothing(data):
    out = run(correct=False)
    assert out.reason == "no_value" and data.attempts()[-1]["kind"] == "silent"


def test_one_family_twice_never_corrects(data):
    twice = [reader("codex", "gpt-5", None), reader("codex-2", "openai", None)]
    assert run(readers=twice).reason == "reader_families_not_distinct"
    assert data.attempts() == []


def test_one_reader_absent_one_stating_is_a_split_not_an_absence(data):
    out = run(readers=pair(None, ["text"]))
    assert out.reason == "readers_disagree" and data.attempts()[-1]["kind"] == "split"
    assert not out.changed


def test_a_reader_with_no_answer_is_no_absence(data):
    silent = Reader("claude", "claude-sonnet-5", "1.0", lambda prompt: "no json here")
    out = run(readers=[reader("codex", "gpt-5", None), silent])
    assert not out.changed and out.reason in {"reader_failed", "reader_unparseable"}, out.reason
    assert all(a.get("complete") is not True for a in data.attempts())


def test_an_earlier_agreement_on_a_value_blocks_the_absence_correction(data):
    from decision.cited_change import RETAINED_RULE  # noqa: F401  (the confirmation path)

    assert retained_agreement(subject=SUBJECT, facet=FACET, source_id="readme",
                              readers=pair()).changed  # a logged agreement on the filed value
    out = run()
    assert not out.changed and out.reason == "prior_attempt_disagreed", out.reason


def test_a_short_page_does_not_show_the_absence(data):
    gate_module._http_once = serve(b"Widget 7B.")
    assert run().reason == "page_too_short"
    # The refused read is logged untagged as a filing: no hand-filed record can reuse it.
    assert data.attempts()[-1]["kind"] == "silent"


def test_a_refused_absence_read_backs_no_correction_in_the_build(data):
    gate_module._http_once = serve(b"Widget 7B.")
    run()
    (line,) = raw_lines(data)
    entry = json.loads(line)
    block = {"rule": RULE, "sha256": entry["page_sha256"], "text_sha256": entry["text_sha256"],
             "url": entry["url"], "previous_value": FILED, "epoch": entry["epoch"],
             "agreement": line_hash(line), "region_sha256": entry.get("region_sha256"),
             "readers": [{**r, "prompt_sha256": entry["prompt_sha256"], "finding": "not_stated"}
                         for r in entry["readers"]]}
    fact = {**data.fact, "value": None, "state": "not_disclosed",
            "sources": [{"source_id": "readme", "snapshot_ref": "sha256:" + entry["page_sha256"],
                         "retrieved_at": entry["at"], "cited_regions": ["model-spec"]}],
            "derivation": {"cited_change": block}}
    assert problem(data, fact) is not None


def test_a_licence_fact_is_never_corrected_to_absent(data):
    data.facts = [dict(id=f"{SUBJECT}#licence.spdx", facet="licence.spdx", value="MIT",
                       state="known", sources=[dict(source_id="readme",
                                                    snapshot_ref="sha256:" + "0" * 64,
                                                    cited_regions=["model-spec"])])]
    data.write()
    out = run(facet="licence.spdx")
    assert not out.changed


# --- negatives: the build's test -----------------------------------------------------------------


def test_a_line_tagged_silent_backs_no_absence_correction(data):
    refile(data, run())
    lines = [x.replace('"kind": "correction"', '"kind": "silent"') for x in raw_lines(data)]
    assert problem(data, lines=lines) is not None


def test_an_untagged_line_backs_no_absence_correction(data):
    refile(data, run())
    lines = []
    for x in raw_lines(data):
        entry = json.loads(x)
        entry.pop("kind")
        lines.append(json.dumps(entry, sort_keys=True))
    assert problem(data, lines=lines) is not None


def test_a_reader_without_an_answer_in_the_line_is_no_absence(data):
    refile(data, run())
    entry = json.loads(raw_lines(data)[0])
    entry["readers"][1].pop("value")
    assert problem(data, lines=[json.dumps(entry, sort_keys=True)]) is not None


def test_an_incomplete_line_is_no_agreement(data):
    refile(data, run())
    entry = json.loads(raw_lines(data)[0])
    entry["complete"] = False
    assert problem(data, lines=[json.dumps(entry, sort_keys=True)]) is not None


def test_one_family_twice_in_the_line_corrects_nothing(data):
    refile(data, run())
    entry = json.loads(raw_lines(data)[0])
    entry["readers"][1]["family"] = entry["readers"][0]["family"]
    assert problem(data, lines=[json.dumps(entry, sort_keys=True)]) is not None


def test_a_block_whose_readers_carry_no_finding_is_refused(data):
    fact = refile(data, run())
    for r in fact["derivation"]["cited_change"]["readers"]:
        r.pop("finding")
    assert problem(data, fact) is not None


def test_a_value_filed_on_an_absence_agreement_is_refused(data):
    fact = refile(data, run())
    assert problem(data, {**fact, "state": "known", "value": ["text"]}) is not None


def test_a_split_after_the_agreement_in_the_epoch_undoes_it(data):
    refile(data, run())
    entry = json.loads(raw_lines(data)[0])
    split = {**entry, "agreed": False, "agreed_value": None, "kind": "split",
             "at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
             "readers": [entry["readers"][0], {**entry["readers"][1], "value": ["text"]}]}
    lines = raw_lines(data) + [json.dumps(split, sort_keys=True)]
    assert problem(data, lines=lines) is not None


def test_a_released_facts_read_never_carries_a_correction_tag(data):
    from decision.cited_change import _facet, _read_kind

    facet_def = _facet(FACET)
    absence = {"complete": True, "agreed": True, "agreed_value": None}
    value = {"complete": True, "agreed": True, "agreed_value": ["text"]}
    common = dict(correct=True, clearing=False, retaining=True, silence=True)
    assert _read_kind(data.fact, facet_def, **common)(absence) == "correction"
    assert _read_kind(data.fact, facet_def, **common, released=True)(absence) == "silent"
    assert _read_kind(data.fact, facet_def, **common, released=True)(value) is None
    assert _read_kind(data.fact, facet_def, **{**common, "silence": False})(absence) == "silent"
