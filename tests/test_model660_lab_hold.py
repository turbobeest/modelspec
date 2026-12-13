"""MODEL-660: a hold on a model's own fact does not suppress the lab record it inherits.

``origin.lab_jurisdiction`` is a lab-level record (``decision.labs``): the build copies the lab's
verified fact onto each of the lab's models, in place of what the card states. A held listing
(``decision.held_list``) names one fact by its subject and facet. A listing on the card's own
``origin.lab_jurisdiction`` fact names that card fact, not the lab record that replaces it, so it
does not hold the inherited record. A listing that names the lab record (subject ``lab:<id>``)
holds it on every model that inherits it. Without an inherited record the card's own fact is
served, and a listing on it still holds it. Every fixture is synthetic and offline.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from decision.cited_change import fact_epoch
from decision.contract import parse_spec
from decision.filter import apply
from decision.held_list import RULE
from decision.hold_evidence import refusal_line
from decision.labs import FACET, Lab
from decision.model import fact_verification_value, value_hash
from decision.quarantine_clearing import line_hash
from decision.registry import facet as facets
from decision.resolve import resolve
from decision.snapshot import (
    HELD_LISTED,
    SnapshotInputs,
    _compile,
    build_snapshot,
    load_built_snapshot,
)
from tests.snapshot_records import SOURCES, fact, model, verification

AS_OF = date(2026, 10, 8)
LISTED_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
CW = "model.context_window"
SUBJECT = "acme/widget"
OTHER = "acme/gadget"
LAB = Lab(
    id="acme",
    entity="Acme Inc.",
    parent_entity=None,
    note="Read the filing.",
    read_date="2026-10-01",
    state="known",
    value=("US",),
    sources=({"source_id": "src-lab-docs", "snapshot_ref": "sha256:" + "ab" * 32,
              "cited_regions": ["r1"]},),
    entity_code="US",
)


pytestmark = pytest.mark.usefixtures("private_mode_register")


def card(mid: str, *, jurisdiction: bool = True) -> dict:
    """A card that states its own verified ``origin.lab_jurisdiction`` (the lab's set)."""
    base = model(mid)
    own = [fact("model", mid, FACET, ["US"])] if jurisdiction else []
    return {**base, "facts": [*base["facts"], *own]}


def listing(subject: str, facet: str, filed: dict) -> tuple[dict, str]:
    """A ``refused`` listing of ``filed`` (the fact as filed at ``subject``) and the gate's own
    refusal line it names, as ``held_list.entry_problem`` resolves them."""
    bound = value_hash(fact_verification_value(filed))
    line = refusal_line(subject=subject, facet=facet, value_hash=bound, reason="quarantined",
                        epoch=fact_epoch(filed), source_id="src-lab-docs", fetched=False,
                        at=LISTED_AT - timedelta(hours=1))
    raw = json.dumps(line, sort_keys=True)
    entry = {"rule": RULE, "subject": subject, "facet": facet, "fact_id": f"{subject}#{facet}",
             "value_hash": bound, "reason": "refused", "line": line_hash(raw), "verdicts": [],
             "recorded_at": LISTED_AT.isoformat()}
    return entry, raw


def own_fact(models: list[dict], mid: str, facet: str) -> dict:
    found = next(m for m in models if m["id"] == mid)
    return next(f for f in found["facts"] if f["facet"] == facet)


def compiled(models, held=(), *, labs=None, lab_outcome="verified"):
    entries = [entry for entry, _ in held]
    refusals = [raw for _, raw in held]
    lab_verdicts = [] if lab_outcome is None else [
        verification("fact", LAB.fact()["id"], lab_outcome, value=["US"])]
    inputs = SnapshotInputs(models=models, sources=SOURCES, verifications=lab_verdicts,
                            labs={"acme": LAB} if labs is None else labs, held=entries,
                            cited_refusal_lines=refusals)
    return _compile(inputs, None, None, AS_OF, False)


def us_feasible(c) -> tuple[str, ...]:
    """The models ``origin.lab_jurisdiction in {US}`` keeps, over a build of ``c``'s inputs."""
    index = load_built_snapshot(build_snapshot(c.inputs, as_of=AS_OF), source="model-660")
    parsed = parse_spec({"spec_version": 1, "where": ["origin.lab_jurisdiction in {US}"],
                         "optimize": {"max": CW}}, facets=facets)
    return apply(resolve(parsed, facets=facets), index).feasible


@pytest.mark.parametrize("held_facet", [FACET, CW], ids=["own-jurisdiction", "own-other-fact"])
def test_a_hold_on_a_models_own_fact_keeps_the_inherited_lab_record(held_facet):
    models = [card(SUBJECT), card(OTHER)]
    held = [listing(SUBJECT, held_facet, own_fact(models, SUBJECT, held_facet))]
    c = compiled(models, held)
    assert (SUBJECT, held_facet) in c.held_listed()  # the card's own listing stands
    assert c.facts[SUBJECT][FACET][:2] == ["known", ["US"]]
    assert (SUBJECT, FACET) not in c.rejected
    assert c.fact_records[SUBJECT][FACET] == LAB.fact()["id"]  # the lab record, inherited
    assert us_feasible(c) == (OTHER, SUBJECT)


def test_a_hold_that_names_the_lab_record_suppresses_it_on_every_model():
    models = [card(SUBJECT), card(OTHER, jurisdiction=False)]
    held = [listing(f"lab:{LAB.id}", FACET, LAB.fact())]
    c = compiled(models, held)
    assert (f"lab:{LAB.id}", FACET) in c.held_listed()
    for mid in (SUBJECT, OTHER):
        assert FACET not in c.facts[mid]
        assert c.rejected[(mid, FACET)][0] == HELD_LISTED
    assert us_feasible(c) == ()


def test_a_verdict_that_names_the_lab_record_keeps_it_out():
    models = [card(SUBJECT, jurisdiction=False)]
    c = compiled(models, lab_outcome="mismatch")
    assert FACET not in c.facts[SUBJECT]
    assert us_feasible(c) == ()


@pytest.mark.parametrize("labs", [{}, None], ids=["no-lab-record", "lab-record-unverified"])
def test_a_hold_on_a_models_own_fact_still_suppresses_that_fact(labs):
    models = [card(SUBJECT), card(OTHER)]
    held = [listing(SUBJECT, FACET, own_fact(models, SUBJECT, FACET))]
    c = compiled(models, held, labs=labs, lab_outcome=None if labs is None else "verified")
    assert FACET not in c.facts[SUBJECT]
    assert c.rejected[(SUBJECT, FACET)][0] == HELD_LISTED
    assert c.facts[OTHER][FACET][:2] == ["known", ["US"]]
    assert us_feasible(c) == (OTHER,)


#: A cite-only host (``registry/source-retention.json``): a lab record that cites it is served
#: as cited, and its verdict hold (``_Compiler._fact_hold``) runs.
CITED_SOURCES = {**SOURCES, "src-lab-cite": "https://www.perplexity.ai/legal"}
CITED_LAB = Lab(**{**LAB.__dict__, "sources": ({"source_id": "src-lab-cite",
                                                "snapshot_ref": "sha256:" + "cd" * 32,
                                                "cited_regions": ["r1"]},)})


@pytest.mark.parametrize("target, kept", [
    (f"{SUBJECT}#{FACET}", True),  # a verdict on the model's own fact
    (CITED_LAB.fact()["id"], False),  # a verdict that names the lab record
], ids=["own-fact-verdict", "lab-record-verdict"])
def test_a_verdict_hold_on_a_cited_lab_record_names_the_lab(target, kept):
    lab_id = CITED_LAB.fact()["id"]
    verdicts = [verification("fact", lab_id, "verified", value=["US"]),
                verification("fact", target, "mismatch", day="2026-09-25", value=["US"])]
    inputs = SnapshotInputs(models=[card(SUBJECT)], sources=CITED_SOURCES,
                            verifications=verdicts, labs={"acme": CITED_LAB})
    c = _compile(inputs, None, None, AS_OF, False)
    if kept:
        assert c.facts[SUBJECT][FACET][:2] == ["known", ["US"]]
        assert c.fact_records[SUBJECT][FACET] == lab_id
        assert us_feasible(c) == (SUBJECT,)
    else:
        assert c.fact_records.get(SUBJECT, {}).get(FACET) != lab_id
