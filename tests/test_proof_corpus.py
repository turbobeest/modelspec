"""MODEL-646: the corpus of known mistakes as a test (B7, C0).

Two fixtures hold invented pages and the answers a reader might give, each with what
``check_answer`` must return: ``tests/fixtures/proof_corpus.yaml`` (the classes of mistake)
and ``tests/fixtures/proof_corpus_reviews.yaml`` (inputs that were run through the check to
look for a wrong value that comes out proved, or for a true value that is refused).
The rule of the corpus: no wrong input ever comes out as a proved value. A case of kind "wrong"
is never proved, and its reason is the expected one unless that is "any" or absent
(``expect.check`` is advice, not asserted). A case of kind "true" is proved with exactly the
expected value. A case of kind "refused" holds a true value that version 1 refuses on purpose:
it is ``failed``, for any reason. A digest holds each fixture as it stands, and no case is
marked as an expected failure or skipped.
"""

from __future__ import annotations

import hashlib
import re
import socket
from datetime import date
from pathlib import Path

import pytest
import yaml

from decision.page_lines import page_lines
from decision.proof import Answer, Context, check_answer

FIXTURES = Path(__file__).parent / "fixtures"
FILES = ("proof_corpus.yaml", "proof_corpus_reviews.yaml")
CORPUS = {name: yaml.safe_load((FIXTURES / name).read_text(encoding="utf-8"))["cases"]
          for name in FILES}
CASES = [case for name in FILES for case in CORPUS[name]]
KINDS = {"wrong", "true", "refused"}
HOST = "docs.acme.example"
#: A dotted name that ends like a host's. "Widget 7B.2" and "0.10" are not one.
_HOST = re.compile(r"(?<![\w.-])(?:[a-z0-9-]+\.)+(?:com|org|net|io|ai|dev|co|app|cloud|edu|gov"
                   r"|example|test|invalid|local)(?![\w-])", re.I)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Network attempted"))


def _context(case: dict) -> Context:
    return Context(facet=case["facet"], names=tuple(case["names"]),
                   others=tuple(case["others"]), lab_source=case.get("lab_source", True),
                   related=case.get("related") or {},
                   today=date.fromisoformat(str(case.get("today", "2026-12-01"))),
                   keeps_copies=case.get("keeps_copies", True))


def _shown(case: dict) -> str:
    """Every text of a case that stands for a page or for words copied from one."""
    answer = case["answer"]
    return "\n".join([case["title"], case["page_html"], str(answer.get("quote") or ""),
                      *map(str, answer.get("support") or ())])


#: Each fixture file's count of cases and the sha256 of its bytes: an edited, dropped or
#: renamed case fails here until the digest is changed on purpose.
DIGESTS = {
    "proof_corpus.yaml":
        (158, "61d6c84b542918ef5b6f7fed06c0e182c7794cfabb915807399abaafa1c65e19"),
    "proof_corpus_reviews.yaml":
        (369, "9ac4e04508e1dc40bd9bf5ac350b359f8e1feabddbc4e6541d94dce8def69eb0"),
}


def test_the_corpus_is_well_formed() -> None:
    assert set(DIGESTS) == set(FILES)
    for name in FILES:
        count, digest = DIGESTS[name]
        assert len(CORPUS[name]) == count, name
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name
        assert {case["kind"] for case in CORPUS[name]} == KINDS, name


def test_no_id_stands_twice_and_no_page_names_a_real_host() -> None:
    ids = [case["id"] for case in CASES]
    twice = sorted({i for i in ids if ids.count(i) > 1})
    assert not twice, twice
    for case in CASES:
        assert case["kind"] in KINDS, case["id"]
        shown = _shown(case)
        assert "http" not in shown.lower(), case["id"]
        hosts = {m.group().lower() for m in _HOST.finditer(shown)}
        assert hosts <= {HOST}, (case["id"], hosts)


def test_the_host_pattern_sees_a_host() -> None:
    assert [m.group() for m in _HOST.finditer("see docs.acme.example and www.acme.example, "
                                              "Widget 7B.2 at 0.10 or Z4.9")] == \
        ["docs.acme.example", "www.acme.example"]


@pytest.mark.parametrize("case", [pytest.param(case, id=case["id"]) for case in CASES])
def test_a_corpus_case(case: dict) -> None:
    raw = case["answer"]
    answer = Answer(raw["quote"], tuple(raw.get("support") or ()), raw.get("value"))
    got = check_answer(answer, page_lines(case["page_html"].encode()), _context(case))
    expect = case["expect"]
    if case["kind"] == "true":
        assert (got.status, got.value) == ("proved", expect["value"]), got
        return
    if case["kind"] == "refused":
        assert got.status == "failed", got
        return
    assert got.status != "proved", got
    assert got.status == expect["status"], got
    if expect.get("reason", "any") != "any":
        assert got.reason == expect["reason"], got
