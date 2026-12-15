"""MODEL-607 (b): the owner's ruling on a page whose host retains copies.

``scripts/file_owner_ruling.py`` files a ruling on a retaining page only when the readers split
in the fact's current epoch, the ruling cites a section of the retained copy the latest split
read (by its hash and byte range, cut by the filer from the copy itself), a reader of each
split stated the ruled value, and the ruled value appears verbatim in that section. The build
asks the same test (``owner_ruling.ruling_problem`` and ``section_problem``), serves the ruled
fact as cited, and the fact's held listing ends on its ruling (``held_list.ruled_at``).

Refused: one reading counted twice, a missing answer or a missing tag taken as evidence, a
ruling that contradicts both readers, and a section that does not contain the value. Every
fixture is synthetic.
"""

import hashlib
import json
import socket
from datetime import UTC, date, datetime, timedelta

import pytest
from decision.cited_change import fact_epoch
from decision.cited_reader import ATTEMPTS_FILE
from decision.held_list import HELD_FILE, end_after_refile
from decision.quarantine_clearing import line_hash
from decision.owner_ruling import (
    FIELDS,
    RULINGS_FILE,
    SECTION,
    attempt_id,
    cut_section,
    ruling_problem,
    section_problem,
    value_in_text,
)
from scripts import file_owner_ruling as filer

import tests.test_model603_verify_gate as base
from tests.test_model603_held_listing_end import bound, card_fact, listing
from tests.test_model603_verify_gate import LONG, SUBJECT, URL

CW = "model.context_window"
LINE = b"- Context Length: 262,144 natively and extensible up to 1,000,000 tokens.\n"
COPY = b"# Widget 7B\n\n## Model Overview\n" + LINE + LONG
START = COPY.index(LINE)
END = START + len(LINE) - 1  # the line without its newline
TODAY = datetime.now(UTC).date().isoformat()
SPLIT_AT = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0).isoformat()
LISTED_AT = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


@pytest.fixture
def data(tmp_path, monkeypatch):
    found = base.Data(tmp_path / "data", monkeypatch)
    found.facts = [dict(id=f"{SUBJECT}#{CW}", facet=CW, value=262144, state="known",
                        sources=[dict(source_id="readme", snapshot_ref="sha256:" + "0" * 64,
                                      cited_regions=["model-spec"])])]
    found.write()
    found.epoch = fact_epoch(found.fact)
    found.attempt_lines = [split_line(found.epoch)]
    found.write()
    return found


def split_line(epoch, *, values=(1000000, 262144), families=("gpt-5", "claude-sonnet-5"),
               ids=("codex", "claude"), kind="split", at=SPLIT_AT, page=COPY, **kw):
    """A split as the gate logs it on a retaining page: its own fetch, the harness, the hashes
    and the ``split`` tag, unless ``kw`` says otherwise."""
    entry = {"subject": SUBJECT, "facet": CW, "url": URL, "epoch": epoch,
             "page_sha256": hashlib.sha256(page).hexdigest(), "text_sha256": "d" * 64,
             "prompt_sha256": "e" * 64, "region_sha256": "f" * 64, "at": at, "complete": True,
             "harness": True, "agreed": False, "agreed_value": None, "own_fetch": True,
             "filed_value": 262144,
             "kind": kind,
             "readers": [{"reader_id": ids[0], "family": families[0], "version": "1.0",
                          "value": values[0]},
                         {"reader_id": ids[1], "family": families[1], "version": "1.0",
                          "value": values[1]}]}
    if kind is None:
        entry.pop("kind")
    entry.update(kw)
    return json.dumps(entry, sort_keys=True)


def args(data, **kw):
    out = dict(subject=SUBJECT, facet=CW, epoch=data.epoch, value=1000000, state="known",
               ruled_by="jamie", ruled_at=TODAY, ticket="MODEL-607", source_ids=["readme"],
               basis="largest supported configuration: 1 section, the value as written",
               copy=COPY, section=(START, END), private=True)
    out.update(kw)
    return out


def state(data):
    paths = [RULINGS_FILE, "verification/queue/events.jsonl", ATTEMPTS_FILE,
             "models/acme/widget-7b.md"]
    return {p: (data.root / p).read_bytes() if (data.root / p).exists() else None for p in paths}


def file(data, **kw):
    result = filer.plan(data_dir=data.root, **args(data, **kw))
    filer.apply(result)
    return result


def refuses(data, reason, **kw):
    before = state(data)
    with pytest.raises(filer.Refused) as caught:
        file(data, **kw)
    assert caught.value.reason == reason, (caught.value.reason, caught.value.detail)
    assert state(data) == before  # nothing written
    return caught.value


def rulings(data):
    path = data.root / RULINGS_FILE
    return [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []


def resolved(data):
    return [json.loads(x) for x in data.attempt_lines]


def urls(data):
    return {s["id"]: s["url"] for s in data.sources}


# --- positives -----------------------------------------------------------------------------------


def test_a_ruling_on_a_retaining_page_files_its_section(data):
    file(data)
    (line,) = rulings(data)
    assert set(line) == {*FIELDS, SECTION}
    section = line[SECTION]
    assert section["page_sha256"] == hashlib.sha256(COPY).hexdigest()
    assert section["text"] == LINE.decode().rstrip("\n")
    assert (section["start"], section["end"]) == (START, END)
    assert line["resolves"] == [attempt_id(resolved(data)[0])]
    fact = card_fact(data, CW)
    assert fact["value"] == 1000000 and fact["state"] == "known"
    assert fact["sources"][0]["snapshot_ref"] == "sha256:" + section["page_sha256"]
    assert fact["derivation"]["owner_ruling"] == line


def test_the_build_serves_the_ruled_fact_as_cited(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot
    from pipeline.load import load_models

    file(data)
    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root, private=True)))
    shown = index.fact(SUBJECT, CW)
    assert shown.state == "known" and shown.value == 1000000
    record = index.record(shown.record_id)
    assert record["verification"] is None and record["citation"]["status"] == "cited"
    assert "derivation" not in record
    (card,) = load_models(data.root)
    assert [f["facet"] for f in card.cited_facts] == [CW]


def test_a_ruling_whose_section_text_was_edited_does_not_stand_in_the_build(data):
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot

    file(data)
    path = data.root / RULINGS_FILE
    (line,) = rulings(data)
    text = line[SECTION]["text"].replace("1,000,000", "2,000,000")
    line[SECTION].update(text=text, sha256=hashlib.sha256(text.encode()).hexdigest())
    path.write_text(json.dumps(line, sort_keys=True) + "\n")
    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root, private=True)))
    assert index.fact(SUBJECT, CW).state != "known"


def test_the_listing_ends_on_the_ruling(data):
    entry = listing(CW, at=LISTED_AT, value_hash=bound(262144, CW),
                    line=line_hash(data.attempt_lines[0]))
    entry["reason"] = "split"
    (data.root / HELD_FILE).write_text(json.dumps(entry, sort_keys=True) + "\n")
    assert end_after_refile(data.root, SUBJECT, CW)["outcome"] == "refused"  # not ruled yet
    file(data)
    out = end_after_refile(data.root, SUBJECT, CW, write=True)
    assert out["outcome"] == "ended" and out["written"], out


def test_the_cli_reads_the_copy_and_the_range(data, tmp_path, capsys):
    copy = tmp_path / "copy.bin"
    copy.write_bytes(COPY)
    argv = ["--data-dir", str(data.root), "--subject", SUBJECT, "--facet", CW,
            "--epoch", data.epoch, "--value", "1000000", "--state", "known",
            "--ruled-by", "jamie", "--ruled-at", TODAY, "--ticket", "MODEL-607",
            "--source", "readme", "--basis", "largest configuration: 1 section",
            "--copy", str(copy), "--section", f"{START}:{END}", "--private-data"]
    assert filer.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "planned"
    assert rulings(data) == []  # a dry run writes nothing


def test_value_in_text_reads_a_whole_number_as_written():
    assert value_in_text(1000000, "up to 1,000,000 tokens")
    assert value_in_text(1000000, "up to 1000000 tokens")
    assert not value_in_text(1000000, "up to 11,000,000 tokens")
    assert not value_in_text(1000000, "up to 1,000,0000 tokens")
    assert not value_in_text(1000000, "up to 1,000,000.5 tokens")
    assert not value_in_text(True, "True")
    assert not value_in_text([1], "1")
    assert value_in_text("2026-04-24", "released 2026-04-24")


@pytest.mark.parametrize("value,text,found", [
    ("pro", "a proprietary licence", False),
    ("pro", "the improv tier", False),
    ("pro", "plan: pro.", True),
    ("pro", "pro", True),
    ("Pro", "the pro plan", False),  # as written: case is kept
    ("C++", "C++ and Rust", True),
    ("C++", "AC++", False),
    ("text_v2", "text_v2s", False),
    ("2026-04-24", "released 2026-04-245", False),
    ("2026-04-24", "(2026-04-24)", True),
    ("", "anything", False),
    (" ", "a b", False),
])
def test_value_in_text_matches_a_text_value_as_a_whole_token(value, text, found):
    assert value_in_text(value, text) is found


# --- negatives -----------------------------------------------------------------------------------


def test_a_section_that_does_not_contain_the_value_is_refused(data):
    other = COPY.index(b"## Model Overview")
    refuses(data, "section_invalid", section=(other, other + len(b"## Model Overview")))


def test_a_ruling_that_contradicts_both_readers_is_refused(data):
    refuses(data, "value_invalid", value=262145, section=(START, END))


def test_a_value_only_a_missing_answer_could_back_is_refused(data):
    # One reader stated nothing: the other's value is the only reading; ruling for a value
    # the silent reader "could have meant" is never backed by its silence.
    data.attempt_lines = [split_line(data.epoch, values=(262144, None))]
    data.write()
    refuses(data, "value_invalid")


def test_an_absence_is_never_ruled_on_a_retaining_page(data):
    data.attempt_lines = [split_line(data.epoch, values=(1000000, None))]
    data.write()
    refuses(data, "value_invalid", value=None, state="not_disclosed")


def test_an_untagged_split_is_no_disagreement(data):
    data.attempt_lines = [split_line(data.epoch, kind=None)]
    data.write()
    refuses(data, "no_disagreement")


def test_a_reader_whose_answer_is_missing_makes_no_split(data):
    entry = json.loads(split_line(data.epoch))
    entry["readers"][1].pop("value")
    data.attempt_lines = [json.dumps(entry, sort_keys=True)]
    data.write()
    refuses(data, "no_disagreement")


def test_one_family_twice_is_no_split(data):
    data.attempt_lines = [split_line(data.epoch, families=("gpt-5", "openai"))]
    data.write()
    refuses(data, "no_disagreement")


def test_one_reading_named_twice_is_refused(data):
    first = attempt_id(resolved(data)[0])
    refuses(data, "no_disagreement", resolves=[first, first])


def test_a_split_in_another_epoch_is_refused(data):
    data.attempt_lines = [split_line(data.epoch + "-old")]
    data.write()
    refuses(data, "no_disagreement")


def test_a_copy_that_is_not_the_one_read_is_refused(data):
    refuses(data, "section_invalid", copy=COPY + b"x")


def test_a_ruling_without_a_section_is_refused_on_a_retaining_page(data):
    refuses(data, "section_invalid", copy=None, section=None)


def test_a_range_outside_the_copy_is_refused(data):
    refuses(data, "section_invalid", section=(START, len(COPY) + 5))


def test_the_section_rests_on_the_latest_split(data):
    later = (datetime.now(UTC) - timedelta(minutes=30)).replace(microsecond=0).isoformat()
    newer = COPY + b"More text.\n"
    data.attempt_lines = [split_line(data.epoch),
                          split_line(data.epoch, at=later, page=newer)]
    data.write()
    refuses(data, "section_invalid")  # the copy given is the older one
    file(data, copy=newer)


# --- the build's test of a line ------------------------------------------------------------------


def ruling_line(data, **kw):
    line = {"subject": SUBJECT, "facet": CW, "epoch": data.epoch, "value": 1000000,
            "state": "known", "ruled_by": "jamie", "ruled_at": TODAY, "ticket": "MODEL-607",
            "source_ids": ["readme"], "resolves": [attempt_id(resolved(data)[0])],
            "basis": "largest configuration: 1 section",
            SECTION: cut_section(COPY, START, END)}
    line.update(kw)
    return line


def test_the_builds_test_admits_the_filers_line(data):
    assert ruling_problem(ruling_line(data), attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date()) is None


@pytest.mark.parametrize("change", [
    lambda s: s.update(text=s["text"].replace("1,000,000", "1,500,000")),  # hash no longer binds
    lambda s: s.update(page_sha256="0" * 64),
    lambda s: s.update(end=s["end"] + 1),
    lambda s: s.pop("start"),
    lambda s: s.update(start=True),
])
def test_the_builds_test_refuses_a_tampered_section(data, change):
    line = ruling_line(data)
    change(line[SECTION])
    assert ruling_problem(line, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date()) is not None


def test_a_rehashed_section_without_the_value_is_refused(data):
    line = ruling_line(data)
    text = "- Context Length: 262,144 natively."
    line[SECTION].update(text=text, sha256=hashlib.sha256(text.encode()).hexdigest(),
                         end=line[SECTION]["start"] + len(text.encode()))
    assert ruling_problem(line, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date())[0] == "section_invalid"


def test_a_section_on_a_cite_only_ruling_is_refused(data):
    line = ruling_line(data)
    line.pop(SECTION)
    assert ruling_problem(line, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date())[0] == "source_mismatch"


def test_section_problem_refuses_a_ruling_both_readers_contradict(data):
    line = ruling_line(data, value=500000)
    assert section_problem(line, resolved(data))[0] == "value_invalid"


def test_fabricated_text_with_the_value_is_refused_where_the_copy_is_held(data, tmp_path,
                                                                          monkeypatch):
    from decision.sources import CopyStore

    line = ruling_line(data)
    original = line[SECTION]["text"]
    fake = "X" * (len(original) - len("1,000,000")) + "1,000,000"
    assert len(fake.encode()) == len(original.encode())
    line[SECTION].update(text=fake, sha256=hashlib.sha256(fake.encode()).hexdigest())
    monkeypatch.setenv("MODELSPEC_SOURCE_CACHE", str(tmp_path / "copies"))
    store = CopyStore()
    store.put(COPY, source_url=URL)
    assert ruling_problem(line, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date())[0] == "section_invalid"
    good = ruling_line(data)
    assert ruling_problem(good, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date()) is None


def test_the_filer_picks_the_latest_split_by_instant_not_by_spelling(data):
    # Lexically "...T23:00:00-05:00" < "...T23:30:00+00:00", but it is the later instant.
    day = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    newer = COPY + b"More text.\n"
    data.attempt_lines = [split_line(data.epoch, at=f"{day}T23:30:00+00:00"),
                          split_line(data.epoch, at=f"{day}T23:00:00-05:00", page=newer)]
    data.write()
    refuses(data, "section_invalid")  # the older copy is not the latest by instant
    file(data, copy=newer)
    fact = card_fact(data, CW)  # the fact cites the copy its section is cut from
    assert fact["sources"][0]["snapshot_ref"] == "sha256:" + hashlib.sha256(newer).hexdigest()
    from decision.snapshot import build_snapshot, collect_repo, load_built_snapshot

    (data.root / "benchmarks").mkdir(exist_ok=True)
    index = load_built_snapshot(build_snapshot(collect_repo(data.root, private=True)))
    assert index.fact(SUBJECT, CW).value == 1000000


def test_resolved_splits_at_one_instant_must_have_read_one_copy(data):
    at = (datetime.now(UTC) - timedelta(minutes=30)).replace(microsecond=0)
    newer = COPY + b"More text.\n"
    data.attempt_lines = [split_line(data.epoch, at=at.isoformat(), page=newer),
                          split_line(data.epoch, at=at.astimezone(
                              __import__("datetime").timezone(timedelta(hours=2))).isoformat())]
    data.write()
    refuses(data, "section_invalid")
    refuses(data, "section_invalid", copy=newer)
    line = ruling_line(data, resolves=[attempt_id(a) for a in resolved(data)])
    line[SECTION] = cut_section(newer, START, END)
    assert ruling_problem(line, attempts=resolved(data), sources=urls(data),
                          today=datetime.now(UTC).date())[0] == "section_invalid"
