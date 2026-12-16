"""MODEL-603: the verify gate's four changes. Every fixture is synthetic.

1. ``key-value-match@1`` abstains when it does not find the model's name, and its old
   "name not found" mismatches no longer hold a fact under the private rule.
2. An absence is no reading: an absent key never "verifies" ``not_disclosed``, and two readers'
   agreed absence confirms a fact filed ``not_disclosed`` on a retaining page.
3. A logged split is re-read once the reader pair changed (a reader's version).
4. A stale mismatch hold is released, and the value filed, on a new two-family agreement.

The riskiest rule throughout: no change counts one reading twice, turns "label not found" into
evidence, or releases a hold without a new two-family agreement after it.
"""

import json
import socket
from datetime import UTC, date, datetime

import pytest
import yaml
from decision.cited_change import (
    held_rows,
    quarantine_rows,
    retained_agreement,
    stating_private,
)
from decision.cited_reader import ATTEMPTS_FILE, TEMPLATE_V2, Reader
from decision.model import (
    SourceRef,
    TargetRef,
    VerificationActor,
    verification_row_counts,
)
from decision.quarantine_clearing import (
    AttemptLog,
    epoch_problem,
    line_hash,
    split_set_aside,
    stale_splits,
)
from decision.retention import _clear_caches
from decision.snapshot import _Compiler
from decision.stale_hold_release import (
    METHOD,
    ReleaseInputs,
    attach,
    gate_inputs,
    prepare,
    release_problem,
)
from decision.verify import Claim, KeyValueExtractor, compare, verify

SUBJECT = "acme/widget-7b"
FACET = "model.input_modalities"
URL = "https://huggingface.co/acme/Widget-7B/resolve/main/README.md"
CITE_ONLY = "https://docs.acme.test/widget-7b/release"
FILED = ["text", "image", "video"]
LONG = ("Widget 7B is a model by Acme. " * 20).encode()  # enough visible text to show silence
PAGE = b"# Widget 7B\n\nWidget 7B reads text, images and video in one model.\n"
HEX = "a" * 64


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tests.test_reader_template_v2 import close_facet

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))
    # These tests exercise @1 gate reads on FACET (MODEL-603); keep FACET on @1 after 2026-12-21.
    close_facet(monkeypatch, FACET)


def reader(rid, family, value=FILED, version="1.0"):
    return Reader(rid, family, version,
                  lambda prompt: f'<<<JSON {{"value": {json.dumps(value)}}} JSON>>>')


def pair(value=FILED, other=None, codex="1.0"):
    return [reader("codex", "gpt-5", value, codex),
            reader("claude", "claude-sonnet-5", value if other is None else other)]


def serve(page=PAGE, url=URL):
    return lambda u: (200, None, {url: page}[u])


def source(sid, url, **kw):
    row = dict(id=sid, url=url, kind="lab_documentation", publisher="acme", fetch="http",
               normaliser="text-default",
               cited_regions=[dict(id="model-spec", locator=dict(kind="page", value=""))])
    row.update(kw)
    return row


def mismatch_row(diff, *, method="key-value-match@1", value_hash="sha256:" + "b" * 64,
                 fact_id=f"{SUBJECT}#{FACET}", day="2026-09-25", outcome="mismatch"):
    return {"target": {"kind": "fact", "id": fact_id, "value_hash": value_hash},
            "collector": {"agent": "c", "model_family": "gpt-5", "method": "m"},
            "verifier": {"agent": "modelspec-verify", "model_family": "deterministic",
                         "method": method},
            "method": method, "outcome": outcome, "date": day,
            "diff": None if diff is None else json.dumps(diff)}


NAME_NOT_FOUND = [{"field": "model", "expected": "Widget 7B", "found": None}]


class Data:
    def __init__(self, root, monkeypatch):
        self.root = root
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(root))
        self.sources = [source("readme", URL),
                        source("note", CITE_ONLY, kind="lab_announcement")]
        self.facts = [dict(id=f"{SUBJECT}#{FACET}", facet=FACET, value=list(FILED),
                           state="known",
                           sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                         cited_regions=["model-spec"])])]
        self.terms = {"huggingface.co": "restricts", "docs.acme.test": "forbids"}
        self.log_rows = []
        self.attempt_lines = []
        self.write()

    @property
    def fact(self):
        return self.facts[0]

    def write(self):
        for sub in ("models/acme", "registry", "verification"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        card = yaml.safe_dump({"display_name": "Widget 7B", "model_id": SUBJECT,
                               "facts": self.facts}, sort_keys=False)
        (self.root / "models/acme/widget-7b.md").write_text(f"---\n{card}---\nbody\n")
        (self.root / "registry/sources.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "sources": self.sources}))
        (self.root / "registry/source-terms.json").write_text(json.dumps(self.terms))
        (self.root / "verification/log.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in self.log_rows))
        if self.attempt_lines:
            (self.root / ATTEMPTS_FILE).write_text("".join(x + "\n" for x in self.attempt_lines))
        _clear_caches()

    def attempts(self):
        path = self.root / ATTEMPTS_FILE
        return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []


@pytest.fixture
def data(tmp_path, monkeypatch):
    return Data(tmp_path / "data", monkeypatch)


def run(private=None, **kw):
    args = dict(subject=SUBJECT, facet=FACET, source_id="readme", readers=pair(),
                request=serve())
    args.update(kw)
    return retained_agreement(private=private, **args)


# --- case 1: the key-value reader abstains on a missing name ------------------------------------


def kv_claim(value, *, field="model.context_window", label="context window"):
    return Claim(target=TargetRef(kind="fact", id=f"{SUBJECT}#{field}"), subject=SUBJECT,
                 names=("Widget 7B",), field=field, value=value,
                 collector=VerificationActor(agent="c", model_family="gpt-5", method="m"),
                 sources=(SourceRef(source_id="s", snapshot_ref="sha256:" + HEX,
                                    cited_regions=["page"]),),
                 unit="tokens" if field == "model.context_window" else None, label=label,
                 state="known" if value is not None else "not_disclosed")


class _Regions:
    def __init__(self, text):
        self._text = text

    def text(self, source_id, copy_ref, region_id):
        return self._text


def test_key_value_reader_abstains_when_the_models_name_is_not_found():
    text = "Context window: 32768\nUnit: tokens\nLicence: MIT\n"
    reader = KeyValueExtractor()
    assert reader.accepts(text)
    assert reader.extract(kv_claim(32768), text) == []
    result = verify(kv_claim(32768), _Regions(text), [reader], today=date(2026, 12, 3))
    assert result.outcome == "skipped" and result.verification is None


def test_key_value_reader_still_reads_a_named_section_that_states_the_key():
    named = "Model: Widget 7B\nContext window: 32768\nUnit: tokens\n"
    assert verify(kv_claim(32768), _Regions(named), [KeyValueExtractor()],
                  today=date(2026, 12, 3)).outcome == "verified"
    wrong = "Model: Widget 7B\nContext window: 8192\nUnit: tokens\n"
    assert verify(kv_claim(32768), _Regions(wrong), [KeyValueExtractor()],
                  today=date(2026, 12, 3)).outcome == "mismatch"
    # Another model's section is not this model's reading either: it abstains, as before.
    sibling = "Model: Widget 13B\nContext window: 32768\nUnit: tokens\n"
    assert KeyValueExtractor().extract(kv_claim(32768), sibling) == []
    assert compare(kv_claim(32768), [])[0].field == "value"


def test_an_absent_key_is_no_reading_against_a_value():
    text = "Model: Widget 7B\nLicence: MIT\n"
    reader = KeyValueExtractor()
    assert reader.extract(kv_claim(32768), text) == []
    # Before MODEL-603 this was a "value" mismatch with nothing found.
    result = verify(kv_claim(32768), _Regions(text), [reader], today=date(2026, 12, 3))
    assert result.outcome == "skipped", result
    # An absence claim keeps its named, scoped reading for the absence rules; the rule-15 gate
    # counts it as no reading (``test_the_engine_veto_skips_an_absence_verdict``).
    assert [r.value for r in reader.extract(kv_claim(None), text)] == [None]


def test_a_name_not_found_mismatch_counts_no_more_under_the_private_rule_only():
    row = mismatch_row(NAME_NOT_FOUND)
    assert verification_row_counts(row, retire=False)
    assert not verification_row_counts(row, retire=True)
    # Anything else stays a mismatch: a sibling, a value, another reader, an unreadable diff.
    for other in (mismatch_row([{"field": "model", "expected": "Widget 7B",
                                 "found": "Widget 13B"}]),
                  mismatch_row([*NAME_NOT_FOUND, {"field": "value", "expected": 1,
                                                  "found": 2}]),
                  mismatch_row(NAME_NOT_FOUND, method="model-page-label-match@1"),
                  mismatch_row([]),
                  {**mismatch_row(NAME_NOT_FOUND), "diff": "not json"}):
        assert verification_row_counts(other, retire=True), other


def test_the_gate_reads_past_a_name_not_found_hold_only_on_the_private_rule(data):
    data.log_rows = [mismatch_row(NAME_NOT_FOUND)]
    data.write()
    assert run().reason == "quarantined"
    out = run(private=True)
    assert out.changed, (out.reason, out.detail)
    # A real mismatch still holds it on the private rule.
    data.log_rows = [mismatch_row([{"field": "value", "expected": FILED, "found": ["text"]}],
                                  day="2026-12-01")]
    data.write()
    assert run(private=True).reason == "quarantined"


# --- case 2: an absence is no reading ------------------------------------------------------------


def not_disclosed(data):
    data.fact.update(state="not_disclosed", value=None)
    data.write()


def test_the_engine_veto_skips_an_absence_verdict(data):
    not_disclosed(data)
    page = b"Model: Widget 7B\nLicence: MIT\n" + LONG
    out = run(readers=pair(None), request=serve(page))
    assert out.reason != "engine_reader_reads", out.detail


def test_two_readers_confirm_a_filed_not_disclosed_on_a_retaining_page(data):
    from decision.cited_change import _confirmation_problem, lookup

    not_disclosed(data)
    out = run(readers=pair(None), request=serve(LONG))
    assert out.changed, (out.reason, out.detail)
    assert out.record["value"] is None and out.record["state"] == "not_disclosed"
    (line,) = data.attempts()
    assert line["kind"] == "confirmation" and line["agreed_value"] is None
    assert _confirmation_problem(SUBJECT, lookup(SUBJECT, FACET), out.record,
                                 datetime.now(UTC)) is None


def test_an_absence_files_nothing_unless_two_readers_agree_on_not_disclosed(data):
    not_disclosed(data)
    assert run(readers=pair(None, ["text"]), request=serve(LONG)).reason == "readers_disagree"
    assert data.attempts()[-1]["kind"] == "split"


def test_an_absence_on_a_known_fact_still_files_nothing(data):
    assert run(readers=pair(None), request=serve(LONG)).reason == "no_value"
    assert data.attempts()[-1].get("kind") == "silent"


def test_one_reader_twice_never_confirms_an_absence(data):
    not_disclosed(data)
    twice = [reader("codex", "gpt-5", None), reader("codex", "gpt-5", None)]
    assert run(readers=twice, request=serve(LONG)).reason == "reader_families_not_distinct"
    assert data.attempts() == []


def test_a_short_page_does_not_show_silence(data):
    not_disclosed(data)
    assert run(readers=pair(None), request=serve(b"Widget 7B.")).reason == "page_too_short"


def test_the_build_test_refuses_a_not_disclosed_block_on_a_silent_line(data):
    """A line the gate tagged ``silent`` (any read before MODEL-603, or on a known fact) never
    backs a not_disclosed confirmation: only a ``confirmation`` tag does."""
    from decision.cited_change import _confirmation_problem, lookup

    not_disclosed(data)
    out = run(readers=pair(None), request=serve(LONG))
    raw = (data.root / ATTEMPTS_FILE).read_text().replace('"kind": "confirmation"',
                                                          '"kind": "silent"')
    (data.root / ATTEMPTS_FILE).write_text(raw)
    assert _confirmation_problem(SUBJECT, lookup(SUBJECT, FACET), out.record,
                                 datetime.now(UTC)) is not None


# --- case 3: a split is re-read once the reader pair changed -------------------------------------


def split_line(codex="1.0", agreed=False):
    return json.dumps({"subject": SUBJECT, "facet": FACET, "epoch": "initial", "url": URL,
                       "complete": True, "harness": True, "agreed": agreed, "kind": "split",
                       "prompt_sha256": HEX, "page_sha256": HEX, "text_sha256": HEX,
                       "readers": [{"reader_id": "codex", "family": "gpt-5", "version": codex,
                                    "value": ["text"]},
                                   {"reader_id": "claude", "family": "claude-sonnet-5",
                                    "version": "1.0", "value": FILED}]}, sort_keys=True)


def test_a_split_blocks_the_same_readers_and_is_reread_by_a_changed_version(data):
    data.attempt_lines = [split_line()]
    data.write()
    assert run().reason == "prior_attempt_disagreed"
    out = run(readers=pair(codex="2.0"))
    assert out.changed, (out.reason, out.detail)


def test_a_split_by_the_new_pair_blocks_again(data):
    data.attempt_lines = [split_line()]
    data.write()
    assert run(readers=pair(FILED, ["text"], codex="2.0")).reason == "readers_disagree"
    for codex in ("1.0", "2.0"):
        assert run(readers=pair(codex=codex)).reason == "prior_attempt_disagreed"
    assert run(readers=pair(codex="3.0")).changed  # a third version is a re-read again


def test_a_malformed_or_seeded_split_is_never_set_aside(data):
    for line in (split_line(agreed=None),
                 json.dumps({**json.loads(split_line()), "harness": False, "seeded": True})):
        data.attempt_lines = [line]
        data.write()
        assert run(readers=pair(codex="2.0")).reason == "prior_attempt_disagreed"
        reread = json.loads(split_line(codex="2.0"))
        reread.update(agreed=True, agreed_value=FILED,
                      readers=[{**r, "value": FILED} for r in reread["readers"]])
        assert epoch_problem([json.loads(line), reread], FILED, FACET)
        assert not epoch_problem([json.loads(split_line()), reread], FILED, FACET)


def test_epoch_problem_sets_aside_a_split_only_after_a_complete_reread_by_another_pair():
    split = json.loads(split_line())
    same = {**json.loads(split_line()), "agreed": True, "agreed_value": FILED,
            "readers": [{**r, "value": FILED} for r in split["readers"]]}
    changed = {**same, "readers": [{**same["readers"][0], "version": "2.0"},
                                   same["readers"][1]]}
    incomplete = {**changed, "complete": False, "agreed": None}
    assert epoch_problem([split, same], FILED, FACET) is not None
    assert epoch_problem([split, incomplete], FILED, FACET) is not None
    assert epoch_problem([split, changed], FILED, FACET) is None
    assert epoch_problem([changed, split], FILED, FACET) is not None  # order matters
    assert stale_splits([split, changed]) == {0}
    assert not split_set_aside(split, None)


# --- case 4: a stale hold is released on a new two-family agreement ------------------------------

SID = "note"
VALUE = "2026-04-24"
RD = "model.release_date"


def agreement_line(*, at="2026-12-03T23:07:48+00:00", value=VALUE, families=("gpt-5",
                   "claude-sonnet-5"), ids=("codex", "claude"), url=CITE_ONLY, agreed=True,
                   epoch="initial", complete=True, other=None):
    readers = [{"reader_id": ids[0], "family": families[0], "version": "1.0", "value": value},
               {"reader_id": ids[1], "family": families[1], "version": "1.0",
                "value": value if other is None else other}]
    return json.dumps({"subject": SUBJECT, "facet": RD, "url": url, "epoch": epoch,
                       "page_sha256": "c" * 64, "text_sha256": "d" * 64,
                       "prompt_sha256": "e" * 64, "at": at, "complete": complete,
                       "harness": True, "agreed": agreed,
                       "agreed_value": value if agreed else None,
                       "readers": readers, "own_fetch": True}, sort_keys=True)


@pytest.fixture
def held(data):
    data.facts = [dict(id=f"{SUBJECT}#{RD}", facet=RD, value="2026-08-12", state="known",
                       sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                     cited_regions=["model-spec"])])]
    data.log_rows = [mismatch_row([{"field": "value", "expected": "2026-08-12",
                                    "found": "2026-04-24"}], fact_id=f"{SUBJECT}#{RD}",
                                  value_hash="sha256:" + "f" * 64)]
    data.attempt_lines = [agreement_line()]
    data.write()
    return data


def prepared(data, **kw):
    out = prepare(subject=SUBJECT, facet=RD, source_id=SID, data_dir=data.root,
                  now=datetime(2026, 12, 4, tzinfo=UTC), **kw)
    return out


def file_release(data, out):
    data.facts = [out.fact]
    data.log_rows.append(json.loads(out.row.model_dump_json()))
    data.write()


def holds(data, fact=None):
    with stating_private(True):
        return quarantine_rows((f"{SUBJECT}#{RD}",), fact or data.facts[0], data.root)


def problem(data, fact=None, *, line=None):
    fact = fact or data.facts[0]
    with stating_private(True):
        (key, verdict), = [(k, v) for k, v in held_rows(
            _Compiler._verification_log(data.log_rows, retire=True), (f"{SUBJECT}#{RD}",),
            fact)]
    inputs = gate_inputs(data.root)
    ranked = _Compiler._verification_log(data.log_rows, retire=True)
    return release_problem(fact, SUBJECT, key, verdict, log=inputs.log(), sources=inputs.sources,
                           releases=ranked.releases)


def test_a_new_two_family_agreement_releases_the_hold_and_files_the_value(held):
    assert len(holds(held)) == 1
    out = prepared(held)
    assert out.problem is None, out.problem
    assert out.fact["value"] == VALUE and out.fact["sources"][0]["source_id"] == SID
    assert out.row.method == METHOD and out.row.target.id == f"{SUBJECT}#{RD}"
    # Not released until the release is recorded in the verification log.
    held.facts = [out.fact]
    held.write()
    assert len(holds(held)) == 1
    file_release(held, out)
    assert holds(held) == []
    assert problem(held) is None
    # The release row is never a verdict.
    assert not verification_row_counts(held.log_rows[-1], retire=False)
    assert not verification_row_counts(held.log_rows[-1], retire=True)


def test_a_caller_that_attaches_no_inputs_keeps_the_hold(held):
    out = prepared(held)
    file_release(held, out)
    ranked = _Compiler._verification_log(held.log_rows, retire=True)
    assert len(held_rows(ranked, (f"{SUBJECT}#{RD}",), held.facts[0])) == 1
    attach(ranked, gate_inputs(held.root))
    assert held_rows(ranked, (f"{SUBJECT}#{RD}",), held.facts[0]) == []
    assert len(holds(held)) == 0
    with stating_private(False):  # the public rule never reads a release
        assert len(quarantine_rows((f"{SUBJECT}#{RD}",), held.facts[0], held.root)) == 1


@pytest.mark.parametrize("line,why", [
    (agreement_line(at="2026-09-25T20:00:00+00:00"), "later day"),
    (agreement_line(families=("gpt-5", "openai")), "two distinct known families"),
    (agreement_line(ids=("codex", "codex")), "two distinct known families"),
    (agreement_line(other="2026-04-25", agreed=False), "agreement on a value"),
    (agreement_line(complete=False, agreed=None), "agreement on a value"),
])
def test_no_release_without_a_new_two_family_agreement_after_the_hold(held, line, why):
    held.attempt_lines = [line]
    held.write()
    out = prepared(held)
    assert out.problem is not None and out.fact is None, why


def test_a_disagreement_since_the_hold_blocks_the_release(held):
    for later in (agreement_line(at="2026-12-04T01:00:00+00:00", value="2026-05-01"),
                  agreement_line(at="2026-11-01T01:00:00+00:00", other="2026-05-01",
                                 agreed=False)):
        held.attempt_lines = [agreement_line(), later]
        held.write()
        assert prepared(held).problem is not None


def test_an_agreed_absence_since_the_hold_is_no_disagreement(held):
    held.attempt_lines = [json.dumps({**json.loads(agreement_line(
        at="2026-11-27T10:00:00+00:00", url=URL)), "agreed_value": None, "readers": [
            {"reader_id": "codex", "family": "gpt-5", "version": "1.0", "value": None},
            {"reader_id": "claude", "family": "claude-sonnet-5", "version": "1.0",
             "value": None}]}, sort_keys=True), agreement_line()]
    held.write()
    assert prepared(held).problem is None


def test_only_a_permitted_lab_owned_classed_source(held):
    for change in (dict(publisher="someone-else"), dict(kind="benchmark_author"),
                   dict(kind="third_party_article")):
        held.sources[1] = source("note", CITE_ONLY, **{"kind": "lab_announcement", **change})
        held.write()
        assert prepared(held).problem is not None, change


def test_an_unreachable_verdict_is_never_released(held):
    held.log_rows = [mismatch_row(None, fact_id=f"{SUBJECT}#{RD}", outcome="unreachable",
                                  value_hash="sha256:" + "f" * 64)]
    held.write()
    assert prepared(held).problem is not None


def test_a_record_that_names_another_verdict_or_agreement_is_not_released(held):
    out = prepared(held)
    file_release(held, out)
    block = held.facts[0]["derivation"]["cited_change"]["hold_release"]
    for field, wrong in (("verdict_sha256", "sha256:" + "0" * 64),
                         ("agreement", "sha256:" + "0" * 64),
                         ("verdict_date", "2026-09-26")):
        fact = json.loads(json.dumps(held.facts[0]))
        fact["derivation"]["cited_change"]["hold_release"][field] = wrong
        assert problem(held, fact) is not None, field
        assert len(holds(held, fact)) == 1
    assert block["rule"] == "two-family-stale-hold-release@1"


def test_a_copied_agreement_line_is_the_same_reading(held):
    """The block names the agreement by its line's hash at its first occurrence: a byte-identical
    copy appended later is the same reading and adds nothing."""
    held.attempt_lines = [agreement_line(), agreement_line()]
    held.write()
    out = prepared(held)
    assert out.problem is None
    log = AttemptLog((held.root / ATTEMPTS_FILE).read_text().split("\n"))
    digest = out.fact["derivation"]["cited_change"]["hold_release"]["agreement"]
    assert [n for n, raw in enumerate(log.lines) if line_hash(raw) == digest] == [0, 1]


def test_the_release_inputs_are_read_on_first_use(held):
    calls = []
    inputs = gate_inputs(held.root)
    counted = ReleaseInputs(lambda: calls.append(1) or inputs.log(), inputs.sources)
    ranked = attach(_Compiler._verification_log(held.log_rows, retire=True), counted)
    held_rows(ranked, (f"{SUBJECT}#{RD}",), held.facts[0])
    assert calls == []  # no release block: nothing read


def test_the_script_writes_the_fact_claim_and_release_row(held, monkeypatch):
    from scripts import release_stale_hold

    args = ["--data-dir", str(held.root), "--subject", SUBJECT, "--facet", RD, "--source", SID]
    assert release_stale_hold.main(args) == 0
    assert "2026-08-12" in (held.root / "models/acme/widget-7b.md").read_text()
    assert release_stale_hold.main([*args, "--write"]) == 0
    card = (held.root / "models/acme/widget-7b.md").read_text()
    assert VALUE in card and "hold_release" in card
    segments = list((held.root / "verification").glob("log-*.jsonl"))
    assert len(segments) == 1
    (row,) = [json.loads(x) for x in segments[0].read_text().splitlines()]
    assert row["method"] == METHOD and (held.root / "verification/log.jsonl").read_text() \
        == "".join(json.dumps(r) + "\n" for r in held.log_rows)
    assert holds(held, yaml.safe_load(card.split("---")[1])["facts"][0]) == []


def test_a_name_not_found_row_is_kept_aside_for_listings_and_clearings_never_ranked():
    """Under the private rule the row is no verdict, but a held listing read in its clearing
    epoch, and a clearing line that cleared it, still find the verdict they name."""
    row = mismatch_row(NAME_NOT_FOUND)
    key = ("fact", f"{SUBJECT}#{FACET}", row["target"]["value_hash"])
    private = _Compiler._verification_log([row], retire=True)
    assert key not in private and private.abstained == {key: row}
    public = _Compiler._verification_log([row], retire=False)
    assert key in public and public.abstained == {}


def test_a_seeded_or_one_family_line_never_sets_a_split_aside():
    split = json.loads(split_line())
    good = {**json.loads(split_line(codex="2.0")), "agreed": True, "agreed_value": FILED,
            "prompt_sha256": HEX, "page_sha256": HEX, "text_sha256": HEX}
    good["readers"] = [{**r, "value": FILED} for r in good["readers"]]
    assert epoch_problem([split, good], FILED, FACET) is None
    for bad in ({**good, "harness": False, "seeded": True},
                {**good, "prompt_sha256": None},
                {**good, "readers": [good["readers"][0],
                                     {**good["readers"][0], "reader_id": "codex-2"}]}):
        assert epoch_problem([split, bad], FILED, FACET) is not None


def test_the_writer_takes_no_mismatch_but_a_name_not_found_one_when_nothing_holds(held):
    # A real mismatch a later verified row outranks holds nothing, and is not released here.
    verified = {**held.log_rows[0], "outcome": "verified", "diff": None, "date": "2026-10-01"}
    held.log_rows.append(verified)
    held.write()
    assert holds(held) == []
    assert prepared(held).problem is not None
    held.log_rows = [mismatch_row(NAME_NOT_FOUND, fact_id=f"{SUBJECT}#{RD}",
                                  value_hash="sha256:" + "f" * 64)]
    held.write()
    assert holds(held) == [] and prepared(held).problem is None


def test_the_private_build_reads_the_sources_a_release_needs(held):
    from decision.snapshot import collect_repo

    out = prepared(held)
    file_release(held, out)
    assert collect_repo(held.root, private=True).release_sources["note"]["publisher"] == "acme"
    assert collect_repo(held.root, private=False).release_sources == {}


def test_an_agreed_absence_never_erases_a_split_since_the_hold(held):
    pair_b = [{"reader_id": "codex", "family": "gpt-5", "version": "2.0", "value": None},
              {"reader_id": "claude", "family": "claude-sonnet-5", "version": "1.0",
               "value": None}]
    split = agreement_line(at="2026-12-04T01:00:00+00:00", other="2026-05-01", agreed=False)
    absence = json.dumps({**json.loads(agreement_line(at="2026-12-04T02:00:00+00:00")),
                          "agreed_value": None, "readers": pair_b}, sort_keys=True)
    held.attempt_lines = [agreement_line(), split, absence]
    held.write()
    assert prepared(held).problem is not None


def test_a_release_block_is_checked_even_when_its_verdict_no_longer_counts(held):
    held.log_rows = [mismatch_row(NAME_NOT_FOUND, fact_id=f"{SUBJECT}#{RD}",
                                  value_hash="sha256:" + "f" * 64)]
    held.write()
    out = prepared(held)
    assert out.problem is None
    held.facts = [out.fact]  # filed without its release row
    held.write()
    assert len(holds(held)) == 1
    held.log_rows.append(json.loads(out.row.model_dump_json()))
    held.write()
    assert holds(held) == []
    forged = json.loads(json.dumps(out.fact))
    forged["derivation"]["cited_change"]["hold_release"]["agreement"] = "sha256:" + "0" * 64
    assert len(holds(held, forged)) == 1


def test_a_copied_agreement_line_never_sets_a_split_aside(held):
    """A byte-identical copy of the agreement, after a split, is the same reading: it does not
    set the split aside, so the release is refused."""
    split = json.dumps({**json.loads(agreement_line(at="2026-12-04T01:00:00+00:00",
                                                    other="2026-05-01", agreed=False)),
                        "readers": [{"reader_id": "codex", "family": "gpt-5", "version": "2.0",
                                     "value": VALUE},
                                    {"reader_id": "claude", "family": "claude-sonnet-5",
                                     "version": "1.0", "value": "2026-05-01"}]}, sort_keys=True)
    held.attempt_lines = [agreement_line(), split, agreement_line()]
    held.write()
    assert prepared(held).problem is not None


def test_a_release_block_for_another_fact_holds_this_one(held):
    out = prepared(held)
    file_release(held, out)
    other = json.loads(json.dumps(out.fact))
    other["id"] = f"{SUBJECT}#model.lifecycle"
    other["facet"] = "model.lifecycle"
    with stating_private(True):
        assert len(quarantine_rows((f"{SUBJECT}#model.lifecycle",), other, held.root)) == 1


# --- MODEL-646: under template @2 only a conflict takes a release out ----------------------------

_RESULTS = {"filed": ("proved", "proved"), "conflict": ("proved", "proved"),
            "found_by_one": ("proved", "silent"), "not_found": ("failed", "failed")}


def proof_line(outcome, values=(VALUE, VALUE), *, at="2026-12-04T01:00:00+00:00"):
    """A complete template @2 read of the release's source, as ``read_page_v2`` logs it."""
    entry = json.loads(agreement_line(at=at, value=values[0], other=values[1]))
    entry.update(template=TEMPLATE_V2, outcome=outcome,
                 agreed={"filed": True, "conflict": False}.get(outcome),
                 agreed_value=values[0] if outcome == "filed" else None)
    if outcome == "conflict":
        entry["kind"] = "split"
    for reader, result in zip(entry["readers"], _RESULTS[outcome], strict=True):
        reader["proof"] = result
        if result != "proved":
            reader["value"] = None
    return json.dumps(entry, sort_keys=True)


@pytest.mark.parametrize("outcome, values", [("found_by_one", (VALUE, None)),
                                             ("not_found", ("2026-05-01", None))])
def test_a_template_2_read_since_the_hold_that_is_no_conflict_keeps_the_release(held, outcome,
                                                                               values):
    held.attempt_lines = [agreement_line(), proof_line(outcome, values)]
    held.write()
    out = prepared(held)
    assert out.problem is None, out.problem


def test_a_template_2_read_since_the_hold_proving_another_value_takes_the_release_out(held):
    held.attempt_lines = [agreement_line(), proof_line("found_by_one", ("2026-05-01", None))]
    held.write()
    assert prepared(held).problem == "a proof since the verdict is of another value"


def test_a_template_2_conflict_since_the_hold_takes_the_release_out(held):
    held.attempt_lines = [agreement_line(), proof_line("conflict", (VALUE, "2026-05-01"))]
    held.write()
    assert prepared(held).problem == "a conflict since the verdict"


def test_the_writer_takes_no_template_2_read_as_the_agreement(held):
    held.attempt_lines = [proof_line("filed")]
    held.write()
    assert prepared(held).problem == "no logged two-family agreement on a value read this source"
    held.attempt_lines = [agreement_line(), proof_line("filed")]
    held.write()
    out = prepared(held)
    assert out.problem is None, out.problem
    assert out.fact["derivation"]["cited_change"]["hold_release"]["agreement"] \
        == line_hash(agreement_line())
