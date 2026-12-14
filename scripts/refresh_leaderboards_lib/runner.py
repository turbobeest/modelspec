"""Top-level refresh run orchestrator."""

from __future__ import annotations

import tempfile
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from decision.model import SourceRef, VerificationActor
from decision.sources import load_sources
from decision.verify import (
    Claim,
    Queue,
    StoredRegions,
    VerificationLog,
    deterministic_extractors,
    run as verify_claims,
)
from scripts import model_160_evidence as readers
from scripts.model_143_evidence import evidence_id, evidence_key
from .arena import (
    _cards_on_benchmarks,
    _count_refused,
    _refresh_arena_boards,
    registry_revision_conflict,
)
from .constants import FIRST_ROW_BOARDS_HELD
from .evidence_rows import _append_evidence, _claim, _new_evidence, _selected_cards
from .first_rows import plan_first_rows
from .helpers import _front, arena_revision_setting
from .matching import _match, _row_is_tracked, align_observation_dating, left_stale_rows
from .models import ARENA_BOARDS, ROOT, RefreshReport, RowFailure
from .planning import _plan_observations, _rewrite_card
from .report import _attach_arena_publish_census, _unwritten_arena_reason
from .retelling import _copy_matched_reading
from .ruling import _unruled_row
from .transport import TermsStore, load_terms

# Bound at import time by scripts.refresh_leaderboards via install_facade.
choose_arena_revision: Any = None
collect_readings: Any = None


def run(*, observed_at: str, dry_run: bool, root: Path = ROOT,
        source_cache: Path | None = None,
        model_ids: Iterable[str] | None = None,
        add_missing: bool = False,
        release_held_boards: bool = False,
        arena_latest: bool | None = None,
        first_rows: bool = False,
        collector: VerificationActor | None = None) -> RefreshReport:
    """Refresh the boards; with ``first_rows``, also file first rows (MODEL-478).

    ``collector`` is the actor the run's claims and verification log lines name. The
    weekly refresh leaves it None and logs ``COLLECTOR``. A run that adds rows
    (``add_missing`` or ``first_rows``) must name its own actor: with none it stops
    before any request. ``first_rows`` files only on the weekly path (no ``model_ids``).
    """
    if (add_missing or first_rows) and collector is None:
        raise ValueError(
            "a run that adds evidence rows (add_missing or first_rows) must name its "
            "collector; none was given"
        )
    if first_rows and model_ids is not None:
        raise ValueError("first rows are filed by the weekly path only, not for model_ids")
    terms = load_terms(root)
    if not terms:
        # Never fall back to treating every host as retaining (S7): stop before any request.
        raise ValueError(
            f"the source-terms register {root / 'registry' / 'source-terms.json'} is "
            "absent or empty; the refresh will not read a board without it"
        )
    date.fromisoformat(observed_at)
    latest = arena_revision_setting(arena_latest)
    chosen = choose_arena_revision(latest)
    premier = _selected_cards(root, model_ids)
    extras: dict[str, Path] = {}
    # Latest mode, and only the weekly path (no explicit model_ids), refreshes
    # every catalogue card on a real Arena board. Pinned mode and an explicit
    # selection stay on the selected cards. A resolver fallback does not expand.
    if model_ids is None and latest and chosen.fallback is None:
        extras = _cards_on_benchmarks(root, set(ARENA_BOARDS), set(premier))
    cards = {**premier, **extras}
    card_groups = [premier, extras] if extras else [premier]
    fronts = {model: _front(path) for model, path in cards.items()}
    tau_urls = {
        str(row["source_url"])
        for front in fronts.values()
        for row in (front.get("benchmarks") or {}).get("evidence") or []
        if row.get("benchmark_id") == "tau3_banking" and row.get("source_url")
    }
    store = TermsStore(source_cache, terms)
    # Latest mode writes Arena rows only when the head resolved and every
    # config was read there. A resolver failure, or any failed head fetch,
    # writes none. The pin stays per config.
    complete = (
        latest and chosen.fallback is None and chosen.sha != readers.ARENA_REVISION
    )
    boards, board_failures = collect_readings(
        observed_at, store, tau_urls, chosen.sha, arena_complete=complete,
        skip_arena=latest and chosen.fallback is not None,
        terms=terms,
    )
    failures = list(board_failures)
    if chosen.fallback:
        failures.insert(0, RowFailure(
            "*", "arena", readers.ARENA_DATASET_API,
            f"resolver fallback: {chosen.fallback}",
        ))
    config_fallback = next(
        (row.reason for row in failures if row.reason.startswith("config fallback:")),
        None,
    )
    effective = chosen.sha
    report_fallback = chosen.fallback or config_fallback
    report = RefreshReport(
        failures=failures,
        arena_revision=effective,
        arena_revision_fallback=report_fallback,
        arena_revision_latest=latest and report_fallback is None,
    )
    registered = load_sources(root / "registry" / "sources.yaml")
    conflict = registry_revision_conflict(registered, boards, effective)
    if conflict:
        report.failures.append(RowFailure(
            "*",
            "arena",
            readers.ARENA_DATASET_API,
            "the registry cites a different revision: " + ", ".join(conflict),
        ))
        boards = [board for board in boards if not board.key.startswith("arena:")]
    queue = Queue(root / "verification")
    regions = StoredRegions(store, registered, cache_documents=True)
    extractors = deterministic_extractors()
    filed_at = datetime.combine(date.fromisoformat(observed_at), datetime.min.time(), UTC)
    pending_updates: dict[Path, list[tuple[tuple[object, ...], dict[str, Any]]]] = {}
    pending_additions: dict[Path, list[dict[str, Any]]] = {}
    claims: list[Claim] = []

    unregistered: set[str] = set()
    for group in card_groups:
        # Catalogue expansion exists so Arena boards move. The Arena scheduler
        # owns those boards. A non-premier card keeps every other row as stored.
        expanded = bool(extras) and group is extras
        for board in boards:
            if board.key.startswith("arena:") or expanded:
                continue
            summary = report.board(board.key)
            if board.source_id not in registered:
                if board.key not in unregistered:
                    unregistered.add(board.key)
                    failure = RowFailure(
                        "*", ",".join(sorted(board.benchmark_ids)), board.source_url,
                        f"source is not registered: {board.source_id}",
                    )
                    report.failures.append(failure)
                    summary["failures"].append(failure.reason)
                continue
            models_read: set[str] = set()
            reconfirmed_models: set[str] = set()
            # Every card row this run plans for the board, decided before any row is
            # marked: the completeness of the read does not depend on processing order.
            tracked = [
                (model_id, row)
                for model_id in group
                for row in (fronts[model_id].get("benchmarks") or {}).get("evidence") or []
                if _row_is_tracked(board, row)
            ]
            for model_id, path in group.items():
                rows = (fronts[model_id].get("benchmarks") or {}).get("evidence") or []
                relevant = [row for row in rows if _row_is_tracked(board, row)]
                if not relevant:
                    if add_missing and (release_held_boards
                                        or board.key not in FIRST_ROW_BOARDS_HELD):
                        additions, failures = _new_evidence(
                            root=root, model_id=model_id, front=fronts[model_id], board=board,
                        )
                        report.failures.extend(failures)
                        summary["failures"].extend(failure.reason for failure in failures)
                        _count_refused(summary, failures)
                        if additions and board.cite_only:
                            report.held_for_review.extend(
                                RowFailure(model_id, str(row["benchmark_id"]), board.source_url,
                                           "new row on a cite-only board, held for review")
                                for row in additions)
                        elif additions:
                            models_read.add(model_id)
                            pending_additions.setdefault(path, []).extend(additions)
                            claims.extend(
                                _claim(model_id, fronts[model_id], row, board, collector)
                                for row in additions
                            )
                            report.added += len(additions)
                    continue
                for row in relevant:
                    if _match(board, row) is not None:
                        models_read.add(model_id)
                kept: list[Mapping[str, Any]] = []
                observations, failures, marks = _plan_observations(
                    model_id, path.relative_to(root).as_posix(), relevant, board,
                    revision=effective, tracked=tracked, front=fronts[model_id],
                    ruled_kept=kept,
                )
                report.ruled_kept.extend((model_id, evidence_key(dict(row))) for row in kept)
                report.failures.extend(failures)
                summary["failures"].extend(failure.reason for failure in failures)
                _count_refused(summary, failures)
                report.not_published.extend(marks)
                for mark in marks:
                    if mark.kind != "newly_marked":
                        continue
                    old = _unruled_row(relevant, mark.benchmark, mark.model, mark.score)
                    updated = dict(old)
                    updated["not_published_since"] = mark.day
                    pending_updates.setdefault(path, []).append((evidence_key(old), updated))
                for observation in observations:
                    old = _unruled_row(relevant, observation.benchmark, observation.model,
                                       observation.old_value)
                    if board.cite_only and observation.changed:
                        # A cited row is never overwritten: a different value is an alert.
                        failure = RowFailure(
                            model_id, observation.benchmark, board.source_url,
                            "mismatch: the cite-only board shows a different value; "
                            "the row is not overwritten",
                        )
                        report.failures.append(failure)
                        report.quarantined.append(failure)
                        summary["failures"].append(failure.reason)
                        continue
                    new, reason = _copy_matched_reading(old, observation, observed_at=observed_at)
                    if new is None:
                        failure = RowFailure(
                            model_id, observation.benchmark, board.source_url,
                            reason or "reading was not rewritten",
                        )
                        report.failures.append(failure)
                        summary["failures"].append(failure.reason)
                        _count_refused(summary, [failure])
                        continue
                    new["evidence_date"] = observation.evidence_date
                    new["observed_at"] = observed_at
                    new["verified_at"] = observed_at
                    new = align_observation_dating(new)
                    new["sources"] = [SourceRef(
                        source_id=board.source_id,
                        snapshot_ref=board.snapshot_ref,
                        cited_regions=["rows"],
                        retrieved_at=(filed_at if board.cite_only else None),
                    ).model_dump(mode="json")]
                    new["id"] = evidence_id(model_id, new)
                    pending_updates.setdefault(path, []).append((evidence_key(old), new))
                    if not board.cite_only:  # a cited row has no page copy to verify against
                        claims.append(_claim(model_id, fronts[model_id], new, board, collector))
                    if observation.changed:
                        report.changes.append(observation.score_change())
                    else:
                        report.reconfirmed.append(observation)
                        reconfirmed_models.add(model_id)
            summary["models_reconfirmed"] += len(reconfirmed_models)
            summary["models_read"] += len(models_read)
            summary["values_changed"] = sum(
                1 for change in report.changes
                if change.source == board.source_url
                and change.benchmark in board.benchmark_ids
            )

    _refresh_arena_boards(
        root=root,
        report=report,
        boards=boards,
        premier=premier,
        extras=extras,
        fronts=fronts,
        registered=registered,
        regions=regions,
        extractors=extractors,
        observed_at=observed_at,
        revision=effective,
        gate=chosen.fallback is None and not conflict,
        add_missing=add_missing,
        pending_updates=pending_updates,
        pending_additions=pending_additions,
        claims=claims,
        collector=collector,
    )
    if first_rows and _unwritten_arena_reason(report) is None:
        assert collector is not None  # checked on entry
        for path, model_id, row, board in plan_first_rows(
            root=root, report=report, boards=boards, terms=terms, regions=regions,
            extractors=extractors, observed_at=observed_at, collector=collector,
            pending_additions=pending_additions,
        ):
            pending_additions.setdefault(path, []).append(row)
            claims.append(_claim(model_id, _front(path), row, board, collector,
                                 card_identity=True))
            report.added += 1
    elif first_rows:
        report.first_rows_considered = True

    model_of = {path: model for model, path in cards.items()}
    refreshed = {
        (model_of[card], key)
        for card, updates in pending_updates.items() for key, _new in updates
    }
    # A ruled row the board still shows at its value was read this run; it is not stale.
    refreshed.update(report.ruled_kept)
    # Only the premier (lineup) cards: the extras group is the Arena catalogue expansion and
    # the freshness layer's lineup check does not cover it.
    report.left_stale = left_stale_rows(
        {model: fronts[model] for model in premier}, refreshed, registered,
        observed_at=observed_at)

    if dry_run or (not pending_updates and not pending_additions):
        return _attach_arena_publish_census(report, root, boards)

    for path, additions in pending_additions.items():
        _append_evidence(path, additions)
    for path, updates in pending_updates.items():
        _rewrite_card(path, updates)
    # Verify only this refresh's claims. The repository queue can contain unrelated
    # collection work; processing it here would make a score refresh mutate another
    # ticket's files. The real queue receives the same collected/checked events after
    # the isolated run, while the canonical verification log is written directly.
    with tempfile.TemporaryDirectory(prefix="modelspec-refresh-verify-") as temporary:
        isolated = Queue(Path(temporary) / "verification")
        for claim in claims:
            isolated.file(claim, at=filed_at)
        verification = verify_claims(
            isolated,
            VerificationLog(root / "verification"),
            StoredRegions(store, registered),
            deterministic_extractors(),
            today=date.fromisoformat(observed_at),
        )
    for claim in claims:
        queue.file(claim, at=filed_at)
    for result in verification.results:
        queue.checked(result, at=filed_at)
    changed_ids = {claim.target.id for claim in claims}
    claims_by_id = {claim.target.id: claim for claim in claims}
    for result in verification.results:
        if result.target.id not in changed_ids or result.outcome == "verified":
            continue
        claim = claims_by_id[result.target.id]
        failure = RowFailure(
            claim.subject,
            claim.field,
            str(registered[claim.sources[0].source_id].url),
            result.reason or result.outcome,
        )
        report.quarantined.append(failure)
    return _attach_arena_publish_census(report, root, boards)
