"""Read current private records for the shared premier-set selection rules."""

from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from pathlib import Path

import yaml

from decision.excluded import excluded_sources
from decision.model import value_hash
from decision.registry import default as default_registry
from decision.snapshot import (
    LoadedSnapshot, SnapshotBuildError, audit_build, build_snapshot, collect_repo, narrow,
)
from pipeline.data_source import check_private
from scripts.premier_inputs import require_inputs

# The approved lineup counted the lab API as one recorded provider, and a
# cite-only guaranteed fact as verified when the verification log records it.
# Both switches default to that lineup. A snapshot citation alone does not.
COUNT_LAB_API = True
CITE_ONLY_FACTS_COUNT_AS_VERIFIED = True
# The approved lineup computed clause 5 from offering prices while they were
# verified. A source-terms reclassification that makes a price cited must not
# silently change the lineup, so a cited price counts while the verification
# log's last verified reading of it has the same value (MODEL-673). A changed
# value stops counting, and so does a cited price the log never verified.
CITE_ONLY_PRICES_COUNT_AS_VERIFIED = True


def _verified_record(index: LoadedSnapshot, record_id: str | None) -> bool:
    if record_id is None:
        return False
    record = index.record(record_id)
    return (
        not record.get("citation")
        and (record.get("verification") or {}).get("outcome") == "verified"
    )


def _admitted_score(index: LoadedSnapshot, evidence) -> bool:
    """A board score counts when it is verified, or cited from a cite-only host.

    MODEL-437 (2026-10-21) counts cited scores; ``docs/design/cite-only-sources.md``
    admits cite-only facts to the premier lineup. The snapshot marks a cited row
    (``EvidenceValue.cited``) and its record carries ``citation.status: cited``
    with no verification. An uncited row still needs its own ``verified`` record
    (MODEL-670).
    """
    if evidence.record_id is None:
        return False
    if evidence.verified:
        return _verified_record(index, evidence.record_id)
    record = index.record(evidence.record_id)
    return (
        evidence.cited
        and (record.get("citation") or {}).get("status") == "cited"
        and (record.get("verification") or {}).get("outcome") in (None, "verified")
    )


def _cited_or_verified(index: LoadedSnapshot, record_id: str | None) -> bool:
    if record_id is None:
        return False
    record = index.record(record_id)
    return (record.get("verification") or {}).get("outcome") == "verified"


def price_spellings(value) -> frozenset[str]:
    """Every ``value_hash`` a logged reading of this number may carry, so the log's readings of
    one number are one value however JSON spells it: an integer and an exactly equal float
    (also past 2**53), and ``0``, ``0.0`` and ``-0.0`` as one zero. Exact, never rounded
    (MODEL-656). A boolean, a non-number and a non-finite float have none: they never match."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return frozenset()
    if isinstance(value, float) and not math.isfinite(value):
        return frozenset()
    forms: list = [value]  # a list: a set would fold 1 and 1.0, or 0.0 and -0.0, into one
    if isinstance(value, float) and value.is_integer():
        forms.append(int(value))
    if isinstance(value, int):
        try:
            spelled = float(value)
        except OverflowError:
            spelled = None
        if spelled is not None and int(spelled) == value:
            forms.append(spelled)
    if value == 0:
        forms.extend((0, 0.0, -0.0))
    return frozenset(value_hash(form) for form in forms)


def cited_price_reading(fact_id: str, value, log_rows: dict) -> dict | None:
    """The reading a cited price counts through for clause 5, or None (MODEL-673).

    It counts while ``CITE_ONLY_PRICES_COUNT_AS_VERIFIED`` is on, the latest counting
    ``verified`` row on the fact (date, then line order) read this value, and the latest
    counting row of any outcome on this value (in any of its ``price_spellings``) is that
    ``verified`` one: a later mismatch or other verdict on the same number revokes it.
    ``log_rows`` is ``premier_slice1.log_rows_by_target``. Both clause-5 paths call this.
    """
    spellings = price_spellings(value)
    if not CITE_ONLY_PRICES_COUNT_AS_VERIFIED or not spellings:
        return None
    rows = log_rows.get(("fact", str(fact_id))) or ()
    verified = [row for row in rows if row[2].get("outcome") == "verified"]
    if not verified:
        return None
    last = max(verified, key=lambda row: row[:2])
    if str(last[2]["target"]["value_hash"]) not in spellings:
        return None
    latest = max((row for row in rows if str(row[2]["target"]["value_hash"]) in spellings),
                 key=lambda row: row[:2])
    if latest[2].get("outcome") != "verified":
        return None
    return {"cited": True, "date": last[2]["date"]}


def price_reading(index: LoadedSnapshot, price, log_rows: dict) -> dict | None:
    """How one known price counts for clause 5, or None when it does not.

    A price counts through its own ``verified`` record, as before, or through a cited record
    that ``cited_price_reading`` admits (MODEL-673).
    """
    if price.record_id is None or isinstance(price.value, bool):
        return None
    record = index.record(price.record_id)
    if _verified_record(index, price.record_id):
        return {"cited": False, "date": record["verification"]["date"]}
    if (record.get("citation") or {}).get("status") != "cited":
        return None
    return cited_price_reading(str(price.record_id), price.value, log_rows)


def _guaranteed_verified(
    index: LoadedSnapshot, model_id: str, facets: set[str], logged: bool,
) -> bool:
    if CITE_ONLY_FACTS_COUNT_AS_VERIFIED and logged:
        return True
    check = _cited_or_verified if CITE_ONLY_FACTS_COUNT_AS_VERIFIED else _verified_record
    return all(check(index, index.fact(model_id, facet).record_id) for facet in facets)


REVIEWER_MARKER = "Reviewer addition."


def reviewer_clauses_from(rows) -> dict:
    """Clause-4 entries a reviewer wrote: the text starts with the marker.

    Anything else, including the admission drafter's placeholder, is not one.
    """
    found = {}
    for row in rows:
        clauses = [
            clause for clause in row.get("clauses", [])
            if clause.get("clause") == 4
            and (clause.get("note") or clause.get("reason") or "")
            .strip().startswith(REVIEWER_MARKER)
        ]
        if clauses:
            found[row["model_id"]] = clauses
    return found


def load_inputs(root: Path, as_of: date, *, private: bool = False) -> dict:
    """Adapt admitted records without writing a snapshot or changing the lineup. ``private``
    (``--private-data``): MODEL-491's counting rule; off, main's."""
    from scripts.premier_slice1 import (
        MAJOR_PLATFORMS,
        SLICE_CLASSES,
        leaderboards,
        load_cards,
        local_candidate_universe,
        log_rows_by_target,
        slice1_board_id,
    )

    require_inputs(Path(root) / "premier" / "inputs", ["slice-2.yaml"])
    root = check_private(root)
    cards = load_cards(root, private=private)
    inputs = collect_repo(root, private=private)
    audit_inputs = inputs  # MODEL-520: the gate audits what production audits
    registry = default_registry()
    identity_values = {
        part: registry.allowed_values(registry.facet(f"offering.{part}"))
        for part in ("provider", "region", "tier")
    }
    offerings = [
        offering for offering in inputs.offerings
        if all(allowed is None or offering[part] in allowed
               for part, allowed in identity_values.items())
    ]
    if len(offerings) != len(inputs.offerings):
        logging.getLogger(__name__).warning(
            "%d offerings have unregistered identities; excluded from live selection",
            len(inputs.offerings) - len(offerings),
        )
    # Only model and metered-offering records participate in these clauses.
    # Historical invalid offering identities cannot supply a provider or price.
    # ``narrow`` keeps the dropped rows' ids for the held-row check: their failed
    # verdicts still hold rows the data has (MODEL-601).
    inputs = narrow(inputs, offerings=offerings, subscriptions=(), hardware=(),
                    hardware_fit_records=())
    snapshot = build_snapshot(
        inputs, registry=registry, guard=excluded_sources(), as_of=as_of,
    )
    index = LoadedSnapshot(
        snapshot.envelope(key=None, ed25519_signer=None),
        include_archive=True,
        signature_verified=False,
    )
    active = {
        model["id"] for model in inputs.models
        if model["lifecycle"] != "retired" and cards[model["id"]]["status"] != "sunset"
    }
    guaranteed = {
        facet.id for facet in registry.facets()
        if facet.subject == "model" and facet.tier == "guaranteed"
        and facet.computed_by is None
    }
    # MODEL-495: the facets each active card lacks under the premier completeness gate.
    missing_facets: dict[str, set[str]] = {}
    audit_args = dict(registry=registry, premier=sorted(active), as_of=as_of,
                      guard=excluded_sources())
    completeness_audit = "full"
    unregistered = [
        {part: offering[part] for part in ("model", "provider", "region", "tier")}
        for offering in audit_inputs.offerings if offering not in offerings
    ]
    try:
        gaps = audit_build(audit_inputs, **audit_args).gaps
    except SnapshotBuildError:
        # An unregistered offering identity stops the full audit; fall back to
        # the filtered inputs rather than stop the proposer.
        logging.getLogger(__name__).warning(
            "full-input audit failed; the completeness gate uses filtered inputs")
        completeness_audit = "filtered-fallback"
        gaps = audit_build(inputs, **audit_args).gaps
    for gap in gaps:
        missing_facets.setdefault(gap.model, set()).add(gap.facet)
    for model_id, card in cards.items():
        card["completeness_gaps"] = sorted(missing_facets.get(model_id, ()))
        if model_id not in active:
            card["status"] = "sunset"
        if not COUNT_LAB_API:
            card["platforms"] = [name for name in card["platforms"] if name != "lab_api"]
        card["guaranteed_facts_verified"] = model_id in active and _guaranteed_verified(
            index, model_id, guaranteed, bool(card["guaranteed_facts_verified"]),
        )

    major_providers = {
        provider.id: provider.v1_availability_field
        for provider in registry.providers()
        if provider.v1_availability_field in MAJOR_PLATFORMS
    }
    for offering in inputs.offerings:
        model_id = offering["model"]
        card = cards.get(model_id)
        platform = major_providers.get(offering["provider"])
        if card is not None and model_id in active and platform:
            card["platforms"].append(platform)
    for card in cards.values():
        card["platforms"] = sorted(set(card["platforms"]))

    earliest = as_of - timedelta(days=365)
    pinned_domain = {board["id"]: board["domain"] for board in leaderboards()}
    boards = {}
    # MODEL-670: a pinned board's reading that is older than a year, kept so a
    # removed seat can say its reading fell outside the window.
    stale_readings: dict[str, dict[str, str]] = {}
    evidence_by_model = {}
    for model_id, evidence in index.corpus_evidence():
        card = cards.get(model_id)
        if (
            card is None
            or card["class_id"] not in SLICE_CLASSES
            or (evidence.date is not None and evidence.date > as_of)
            or not _admitted_score(index, evidence)
        ):
            continue
        record = index.record(evidence.record_id)
        if model_id in active:
            evidence_by_model.setdefault(model_id, evidence)
        if evidence.date is None:
            continue
        metric = inputs.benchmark_metadata.get(evidence.benchmark_id)
        if metric is None or not inputs.benchmark_domains.get(evidence.benchmark_id):
            continue
        stale = evidence.date < earliest
        if stale and not (record.get("source_url") or evidence.source_ids):
            continue
        url = record.get("source_url") or index.source_url(evidence.source_ids[0])
        board_id = slice1_board_id(
            evidence.benchmark_id,
            harness=evidence.harness,
            version=evidence.version,
            source_url=url,
            configuration=record.get("configuration"),
        )
        if board_id not in pinned_domain:
            continue
        if stale:
            readings = stale_readings.setdefault(board_id, {})
            day = evidence.date.isoformat()
            readings[model_id] = max(readings.get(model_id, day), day)
            continue
        board = boards.setdefault(board_id, {
            "id": board_id,
            "domain": pinned_domain[board_id],
            "url": url,
            "direction": metric.get("direction", "higher_is_better"),
            "rows": [],
        })
        board["rows"].append({
            "name": record.get("model_id_as_evaluated") or model_id,
            "model_id": model_id,
            "score": evidence.value,
            "date": evidence.date.isoformat(),
            "org": card["provider"],
            "url": url,
        })

    cheapest = {}
    # MODEL-673: models with a known price that does not count, for the clause-5 lapse reason.
    unverified_prices = set()
    log_rows = log_rows_by_target(root, private=private)
    for offering in inputs.offerings:
        model_id = offering["model"]
        if model_id not in evidence_by_model:
            continue
        offering_id = "/".join(
            str(offering[key]) for key in ("provider", "model", "region", "tier")
        )
        prices = [index.fact(offering_id, f"offering.price.{kind}")
                  for kind in ("input", "output")]
        if not all(
            price.state == "known"
            and isinstance(price.value, (int, float)) and not isinstance(price.value, bool)
            and math.isfinite(price.value) and price.value >= 0
            for price in prices
        ):
            continue
        readings = [price_reading(index, price, log_rows) for price in prices]
        if not all(readings):
            unverified_prices.add(model_id)
            continue
        cited = any(reading["cited"] for reading in readings)
        candidate = {
            "model_id": model_id,
            "class": cards[model_id]["class_id"],
            "input_price_per_million": prices[0].value,
            "output_price_per_million": prices[1].value,
            "benchmark_id": evidence_by_model[model_id].benchmark_id,
            "source_url": index.source_url(prices[0].sources[0]),
            "read_date": str(readings[0]["date"])[:10],
            "prices_verified": not cited,
            "has_admitted_evidence": True,
        }
        if cited:
            candidate["prices_cited"] = True
        price_key = (prices[0].value, prices[1].value)
        current = cheapest.get(model_id)
        if current is None or price_key < (
            current["input_price_per_million"], current["output_price_per_million"],
        ):
            cheapest[model_id] = candidate

    slice2 = yaml.safe_load((root / "premier/inputs/slice-2.yaml").read_text())
    current = yaml.safe_load((root / "premier/slice-1.yaml").read_text())
    reviewer_clauses = reviewer_clauses_from(current.get("models", []))
    return {
        "cards": cards,
        "boards": sorted(boards.values(), key=lambda board: board["id"]),
        "budget_candidates": list(cheapest.values()),
        "local_candidates": local_candidate_universe(slice2["local"]["candidates"], root,
                                                     private=private),
        "slice2": slice2,
        "reviewer_clauses": reviewer_clauses,
        "aliases": {},
        "completeness_audit": completeness_audit,
        "unregistered_offerings": unregistered if completeness_audit != "full" else [],
        "stale_readings": stale_readings,
        "unverified_prices": sorted(unverified_prices - set(cheapest)),
    }
