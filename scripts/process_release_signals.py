#!/usr/bin/env python3
"""Process one pending release-signal work item, from Grok Bot or the watcher.

The hourly workflow calls this script once per matrix item. Processing one item
per branch keeps unrelated card changes out of the same pull request.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import httpx

from decision.model import DETERMINISTIC, VerificationActor
from decision.sources import get_source_response
from release_signals.contract import ReleaseSignal
from release_signals.pipeline import (
    FIRECRAWL_RUN_CEILING,
    FetchResult,
    FirecrawlBudget,
    RequiredSourceError,
    draft_signal,
    gather_signal,
    hub_scope_for_signal,
    require_allowed_source,
    resolve_signal,
    update_existing_card,
)
from release_signals.scope import out_of_scope_reason
from release_signals.watchlist import dispatch
from scripts import refresh_leaderboards

ROOT = Path(__file__).resolve().parents[1]
#: The actor a release-signal run's board rows and verification log lines name
#: (MODEL-511 item 3): this deterministic job, not the weekly refresh.
BOARD_COLLECTOR = VerificationActor(
    agent="release-signals",
    model_family=DETERMINISTIC,
    method="release-signal-board-rows@1",
)
#: An empty or failed Hub read. Out of scope is never inferred from this.
HUB_METADATA_UNREAD = "Hub metadata could not be read"


def summary(results: Sequence[Mapping[str, object]]) -> str:
    """Group out-of-scope reasons the way the watcher summary groups them.

    `_report_reason` folds a derivative and an interpretability artefact to
    one count each. A row that names an unread Hub stays on today's path and
    is not counted as out of scope. The unread note is one line for the run.
    """
    from scripts.release_watch import _report_reason

    reasons: Counter[str] = Counter()
    for row in results:
        if row.get("status") != "out_of_scope":
            continue
        reason = row.get("reason")
        if isinstance(reason, str):
            reasons[_report_reason(reason)] += 1
    lines = [f"- {reason}: {count}" for reason, count in sorted(reasons.items())]
    if any(row.get("hub_metadata") == HUB_METADATA_UNREAD for row in results):
        lines.append(f"{HUB_METADATA_UNREAD}.")
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _fetch(url: str) -> FetchResult:
    require_allowed_source(url)
    with httpx.Client() as client:
        response = get_source_response(
            client, url,
            headers={"User-Agent": "ModelSpec-Release-Signals/1.0"},
            timeout=60,
        )
    response.raise_for_status()
    hops = tuple(str(hop.url) for hop in response.history)
    result = FetchResult(
        url=str(response.url),
        body=response.content,
        content_type=response.headers.get("content-type", "application/octet-stream"),
        # Every hop, so a cite-only one keeps no bytes downstream (S7).
        resolved_urls=(*hops, str(response.url)) if hops else (),
    )
    require_allowed_source(result.url)
    return result


def work_items(payload: dict) -> list[dict[str, object]]:
    """Return every pending signal and due re-check as an isolated work item."""
    items = [
        {
            "signal_id": ReleaseSignal.from_queue(row).signal_id,
            "recheck_day": 0,
            "pr_url": None,
        }
        for row in payload.get("signals") or []
    ]
    items.extend(
        {
            "signal_id": ReleaseSignal.from_queue(row["signal"]).signal_id,
            "recheck_day": int(row["day"]),
            "pr_url": row.get("pr_url"),
        }
        for row in payload.get("rechecks") or []
    )
    return items


def _select_signal(
    payload: dict, *, signal_id: str | None, recheck_day: int | None,
) -> tuple[ReleaseSignal | None, dict | None]:
    candidates: list[tuple[ReleaseSignal, dict | None]] = [
        (ReleaseSignal.from_queue(row), None) for row in payload.get("signals") or []
    ]
    candidates.extend(
        (ReleaseSignal.from_queue(row["signal"]), row)
        for row in payload.get("rechecks") or []
    )
    if signal_id is None:
        return candidates[0] if candidates else (None, None)
    matches = [
        (signal, recheck) for signal, recheck in candidates
        if signal.signal_id == signal_id
        and (0 if recheck is None else int(recheck["day"])) == (recheck_day or 0)
    ]
    if len(matches) != 1:
        raise ValueError(
            f"pending work item is not unique: signal_id={signal_id!r}, "
            f"recheck_day={recheck_day or 0}"
        )
    return matches[0]


def process(
    pending: Path,
    result_path: Path,
    *,
    root: Path = ROOT,
    audit_path: Path | None = None,
    report_path: Path | None = None,
    signal_id: str | None = None,
    recheck_day: int | None = None,
    closed_unmerged_pr: str | None = None,
    price_fetcher=None,
    firecrawl_cap: int = 0,
    firecrawl_transport: httpx.BaseTransport | None = None,
) -> dict:
    """Process one queued signal or re-check.

    `firecrawl_cap` (MODEL-698) is the most Firecrawl credits the Finder may spend rendering a
    page whose plain read failed or came back a JavaScript shell. 0, the default, never spends.
    """
    payload = json.loads(pending.read_text(encoding="utf-8"))
    signal, recheck = _select_signal(
        payload, signal_id=signal_id, recheck_day=recheck_day
    )
    hub = None

    def finish(result: dict) -> dict:
        if signal is not None:
            # MODEL-697: the lane is routing metadata, never evidence. It names the registry's
            # own handle and lab, not the post URL (A6).
            result["dispatch"] = dispatch(signal).to_dict()
        if hub is not None and (hub.reason or hub.unread):
            result["summary"] = summary([result]).rstrip("\n")
        result_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return result

    if signal is None:
        result = {"status": "empty"}
    elif closed_unmerged_pr:
        if recheck is None or recheck.get("pr_url") != closed_unmerged_pr:
            raise ValueError("a closed-unmerged PR must belong to the selected re-check")
        result = {
            "status": "closed_unmerged",
            "signal_id": signal.signal_id,
            "model_id": None,
            "candidates": [],
            "recheck_day": recheck.get("day"),
            "recheck_due": recheck.get("due"),
            "pr_url": closed_unmerged_pr,
            "reason": "the original new-model PR was closed without merge",
        }
    elif signal.signal_id.startswith("test-"):
        result = {
            "status": "ignored",
            "signal_id": signal.signal_id,
            "model_id": None,
            "candidates": [],
            "recheck_day": recheck.get("day") if recheck else None,
            "recheck_due": recheck.get("due") if recheck else None,
            "pr_url": recheck.get("pr_url") if recheck else None,
            "reason": "test signal",
        }
    elif reason := out_of_scope_reason(signal.provider, signal.model_name):
        result = {
            "status": "out_of_scope",
            "signal_id": signal.signal_id,
            "model_id": None,
            "candidates": [],
            "recheck_day": recheck.get("day") if recheck else None,
            "recheck_due": recheck.get("due") if recheck else None,
            "pr_url": recheck.get("pr_url") if recheck else None,
            "reason": reason,
        }
    else:
        hub = hub_scope_for_signal(signal, root, _fetch)
        if hub is not None and hub.reason:
            result = {
                "status": "out_of_scope",
                "signal_id": signal.signal_id,
                "model_id": None,
                "candidates": [],
                "recheck_day": recheck.get("day") if recheck else None,
                "recheck_due": recheck.get("due") if recheck else None,
                "pr_url": recheck.get("pr_url") if recheck else None,
                "reason": hub.reason,
            }
        elif hub is not None and hub.hold:
            # No task on the Hub: identity review decides, not a card draft.
            result = {
                "status": "uncertain",
                "signal_id": signal.signal_id,
                "model_id": None,
                "candidates": [],
                "recheck_day": recheck.get("day") if recheck else None,
                "recheck_due": recheck.get("due") if recheck else None,
                "pr_url": recheck.get("pr_url") if recheck else None,
                "reason": hub.hold,
            }
        else:
            resolution = resolve_signal(signal, root)
            result = {
                "status": resolution.status,
                "signal_id": signal.signal_id,
                "model_id": resolution.model_id,
                "candidates": list(resolution.candidates),
                "recheck_day": recheck.get("day") if recheck else None,
                "recheck_due": recheck.get("due") if recheck else None,
                "pr_url": recheck.get("pr_url") if recheck else None,
            }
            if hub is not None and hub.unread:
                result["hub_metadata"] = HUB_METADATA_UNREAD
            if resolution.status == "uncertain":
                result["reason"] = resolution.reason
            if result["status"] == "new":
                from decision.sources import load_sources
                from scripts.admission_drafter import load_source_terms
                from scripts.offering_fetch import OfferingFetcher, OfferingHTTPFetcher

                with ExitStack() as resources:
                    if price_fetcher is None:
                        terms = load_source_terms(root)
                        lab = resolution.model_id.split("/", 1)[0]
                        client = resources.enter_context(httpx.Client())
                        price_fetcher = resources.enter_context(OfferingFetcher(
                            OfferingHTTPFetcher(client, lab=lab, terms=terms),
                            lab=lab, terms=terms,
                            sources=load_sources(root / "registry/sources.yaml"),
                        ))
                    drafted = draft_signal(
                        signal,
                        root=root,
                        fetch=_fetch,
                        read_date=datetime.now(UTC).date(),
                        firecrawl_budget=FirecrawlBudget(
                            firecrawl_cap, transport=firecrawl_transport),
                        discover_huggingface=True,
                        price_fetcher=price_fetcher,
                    )
                if drafted.resolution.status == "uncertain":
                    result.update({
                        "status": "uncertain",
                        "model_id": None,
                        "candidates": list(drafted.resolution.candidates),
                        "reason": drafted.resolution.reason,
                    })
                    return finish(result)
                result["card"] = (
                    str(drafted.card_path.relative_to(root)) if drafted.card_path else None
                )
                result["sources"] = list(drafted.evidence_urls)
                result["firecrawl_credits"] = drafted.firecrawl_credits
                if drafted.rendered_urls:
                    result["rendered"] = len(drafted.rendered_urls)
                if firecrawl_cap and drafted.firecrawl_stop:
                    result["firecrawl_stop"] = drafted.firecrawl_stop
                result["gather_failures"] = list(drafted.gather_failures)
                result["offering"] = (
                    str(drafted.offering_path.relative_to(root)) if drafted.offering_path else None
                )
                result["price_gaps"] = list(drafted.price_gaps)
                result["price_sources"] = list(drafted.price_sources)
                if drafted.models_dev == "not_listed":
                    result["models_dev"] = drafted.models_dev
                    result["primary_host"] = drafted.primary_host
                    if drafted.primary_kind:
                        result["primary_kind"] = drafted.primary_kind
                if drafted.identity_basis:
                    result["identity_basis"] = drafted.identity_basis
                report = refresh_leaderboards.run(
                    observed_at=datetime.now(UTC).date().isoformat(),
                    dry_run=False,
                    root=root,
                    source_cache=Path(os.environ.get(
                        "MODELSPEC_SOURCE_CACHE", "/tmp/modelspec-source-copies"
                    )),
                    model_ids=(resolution.model_id,),
                    add_missing=True,
                    collector=BOARD_COLLECTOR,
                )
                if report_path:
                    refresh_leaderboards.write_report_json(report_path, report)
                result.update({
                    "evidence_added": report.added,
                    "failures": len(report.failures),
                    "quarantined": len(report.quarantined),
                })
            elif result["status"] == "existing":
                gathered = gather_signal(
                    signal,
                    root=root,
                    fetch=_fetch,
                    discover_huggingface=True,
                )
                if gathered.resolution.status != "existing":
                    # The catalogue match stands. A later source that cannot
                    # restate the lab is logged, and the score refresh still runs.
                    result["identity_error"] = gathered.resolution.reason
                    result["gather_failures"] = list(gathered.gather_failures)
                else:
                    result["sources"] = list(gathered.evidence_urls)
                    result["gather_failures"] = list(gathered.gather_failures)
                    result["card"] = str(update_existing_card(
                        gathered, root=root, read_date=datetime.now(UTC).date()
                    ).relative_to(root))
                report = refresh_leaderboards.run(
                    observed_at=datetime.now(UTC).date().isoformat(),
                    dry_run=False,
                    root=root,
                    source_cache=Path(
                        os.environ.get("MODELSPEC_SOURCE_CACHE", "/tmp/modelspec-source-copies")
                    ),
                    model_ids=(resolution.model_id,),
                )
                if audit_path:
                    refresh_leaderboards.write_audit(audit_path, report.changes)
                if report_path:
                    refresh_leaderboards.write_report_json(report_path, report)
                result.update({
                    "score_changes": len(report.changes),
                    "reconfirmed": len(report.reconfirmed),
                    "failures": len(report.failures),
                    "quarantined": len(report.quarantined),
                })
    return finish(result)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pending", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--audit-json", type=Path)
    parser.add_argument("--report-json", type=Path)
    parser.add_argument("--signal-id")
    parser.add_argument("--recheck-day", type=int)
    parser.add_argument("--closed-unmerged-pr")
    parser.add_argument(
        "--firecrawl-cap", type=int, default=0, choices=range(0, FIRECRAWL_RUN_CEILING + 1),
        metavar=f"0..{FIRECRAWL_RUN_CEILING}",
        help="Firecrawl credits the Finder may spend on a failed or JavaScript-shell page "
             "(MODEL-698). 0, the default, never spends; any other cap also needs "
             "FIRECRAWL_API_KEY and a team balance above the floor.",
    )
    args = parser.parse_args()
    try:
        result = process(
            args.pending,
            args.result,
            root=args.root,
            audit_path=args.audit_json,
            report_path=args.report_json,
            signal_id=args.signal_id,
            recheck_day=args.recheck_day,
            closed_unmerged_pr=args.closed_unmerged_pr,
            firecrawl_cap=args.firecrawl_cap,
        )
    except RequiredSourceError as exc:
        # Leave the queue and the card unchanged. Exit 2 is a retry, not an acknowledgement.
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
