#!/usr/bin/env python3
"""Watch primary sources for model releases and file discoveries (MODEL-216).

    python scripts/release_watch.py               # dry run: print what it would file
    python scripts/release_watch.py --post        # file to $SIGNALS_ORIGIN/v1/signals/discovered
    python scripts/release_watch.py --issues      # queue off: one GitHub issue per discovery
    python scripts/release_watch.py --rebaseline  # re-take every source's baseline
    python scripts/release_watch.py --rebaseline --source hf-qwen
    python scripts/release_watch.py --replay watch.json  # offline; never files

Exit status 1 means at least one source or the signal endpoint failed. The
report names each one; the workflow turns that into an issue. Sources that did
answer still file their discoveries on the same run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from release_signals.contract import ReleaseSignal  # noqa: E402
from release_signals.scope import known_pipeline_tag  # noqa: E402
from release_signals.watch import (  # noqa: E402
    BASELINE,
    REGISTRY,
    Fetch,
    Response,
    SourceRun,
    allowed_by_robots,
    extract,
    load_baseline,
    load_catalogue,
    load_registry,
    run_all,
    write_baseline,
)
from release_signals.watchlist import dispatch  # noqa: E402
from scripts.release_watch_filter import (  # noqa: E402
    canonical_signal_id,
    compare_card_additions,
    draft_card,
    filter_releases,
    recall_reports,
    replay_reports,
)


def http_fetch(user_agent: str) -> Fetch:
    client = httpx.Client(
        headers={"User-Agent": user_agent}, follow_redirects=True, timeout=30,
    )

    def fetch(url: str) -> Response:
        # One retry, so a single slow answer is not an outage alert. A second
        # failure is, and it reaches the report as `unreachable`.
        for attempt in (1, 2):
            try:
                response = client.get(url)
            except httpx.TransportError:
                if attempt == 2:
                    raise
            else:
                if response.status_code < 500 or attempt == 2:
                    return Response(response.status_code, response.content)
            time.sleep(5)
        raise AssertionError("unreachable")

    return fetch


def post_discoveries(
    signals: Sequence[ReleaseSignal], *, origin: str, read_key: str,
    client: httpx.Client | None = None,
) -> list[dict]:
    """POST each discovery. 202 is new, 200 is filed before; anything else fails."""
    client = client or httpx.Client(timeout=30)
    outcomes = []
    for signal in signals:
        try:
            response = client.post(
                f"{origin.rstrip('/')}/v1/signals/discovered",
                content=json.dumps(signal.to_dict(), separators=(",", ":")).encode(),
                headers={
                    "Authorization": f"Bearer {read_key}",
                    "Content-Type": "application/json",
                },
            )
            status, detail = response.status_code, response.text[:300]
        except httpx.HTTPError as exc:
            status, detail = 0, f"{type(exc).__name__}: {exc}"
        outcomes.append({
            "signal_id": signal.signal_id,
            "status": status,
            "ok": status in (200, 202),
            "filed": status == 202,
            "detail": "" if status in (200, 202) else detail,
        })
    return outcomes


ISSUE_LABEL = "release-discovery"
ISSUE_ID = re.compile(r"`(watch:[A-Za-z0-9._:-]+)`")


def file_issues(
    signals: Sequence[ReleaseSignal], *, repository: str, token: str,
    client: httpx.Client | None = None,
    groups: Sequence[dict] = (),
) -> list[dict]:
    """While the signal queue is off, file each discovery as one GitHub issue.

    One listing of every issue this label ever carried, open or closed, is the
    dedup set, as the Worker's markers are for the queue. 201 is new, 200 is
    filed before; a failed listing or create fails every row it touches.
    """
    client = client or httpx.Client(timeout=30)
    api = f"https://api.github.com/repos/{repository}/issues"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    filed: set[str] = set()
    url: str | None = f"{api}?labels={ISSUE_LABEL}&state=all&per_page=100"
    try:
        while url:
            response = client.get(url, headers=headers)
            response.raise_for_status()
            for issue in response.json():
                filed.update(
                    canonical_signal_id(identifier)
                    for identifier in ISSUE_ID.findall(issue.get("title") or "")
                )
            url = response.links.get("next", {}).get("url")
    except httpx.HTTPError as exc:
        detail = f"listing {ISSUE_LABEL} issues: {type(exc).__name__}: {exc}"
        return [
            {"signal_id": signal.signal_id, "status": 0, "ok": False, "filed": False,
             "detail": detail}
            for signal in signals
        ]
    outcomes = []
    attachments = {group["signal_id"]: group for group in groups}
    for signal in signals:
        identifier = canonical_signal_id(signal.signal_id)
        if identifier in filed:
            outcomes.append({"signal_id": signal.signal_id, "status": 200, "ok": True,
                             "filed": False, "detail": ""})
            continue
        try:
            response = client.post(api, headers=headers, json={
                "title": f"release discovery: {signal.model_name} ({signal.provider}) "
                         f"`{signal.signal_id}`",
                "body": _issue_body(signal, attachments.get(signal.signal_id)),
                "labels": [ISSUE_LABEL, "new-model"],
            })
            status, detail = response.status_code, response.text[:300]
            if status == 201:
                filed.add(identifier)
        except httpx.HTTPError as exc:
            status, detail = 0, f"{type(exc).__name__}: {exc}"
        outcomes.append({"signal_id": signal.signal_id, "status": status,
                         "ok": status == 201, "filed": status == 201,
                         "detail": "" if status == 201 else detail})
    return outcomes


def _issue_body(signal: ReleaseSignal, group: dict | None = None) -> str:
    evidence = group["evidence"] if group else [{
        "source_id": "discovery", "model_name": signal.model_name,
        "url": signal.first_seen_url,
    }]
    draft = group["draft_card"] if group else draft_card(signal, evidence)
    references = "\n".join(
        f"- `{row['source_id']}`: `{row['model_name']}` at {row['url']}"
        for row in evidence
    )
    return (
        f"The release watcher (MODEL-216) saw **{signal.model_name}** listed at "
        f"{signal.first_seen_url}. Private processing decides whether it is catalogued.\n\n"
        "This is a trigger, not evidence: nothing here may be copied to a card. "
        "The release-signal queue is off (`SIGNALS_ENABLED`), so the watcher files "
        "an issue instead. With the queue on, this would be a pending signal and "
        "`release-signals.yml` would draft the card.\n\n"
        f"```json\n{json.dumps(signal.to_dict(), indent=2)}\n```\n"
        "\n### Discovery evidence\n\n"
        "Source references only. Verify identity and facts before publishing a card.\n\n"
        f"{references}\n\n### Draft card\n\n"
        f"```yaml\n{yaml.safe_dump(draft, sort_keys=False)}```\n"
    )


def _missing_created(run: SourceRun, filtered: dict | None) -> int:
    """Ids this source filed with no created time. A burst or a rejection files nothing."""
    if run.status != "ok":
        return 0
    if filtered is None:
        return sum(seen.created is None for seen in run.new)
    return sum(
        row["source_id"] == run.source.id and row["created"] is None
        for group in filtered["groups"]
        for row in group["evidence"]
    )


def report(runs: Sequence[SourceRun], signals: Sequence[ReleaseSignal],
           posted: Sequence[dict] | None, now: datetime, *, filtered: dict | None = None) -> dict:
    return {
        "observed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": [
            {
                "id": run.source.id,
                "kind": run.source.kind,
                "url": run.source.url,
                "status": run.status,
                "detail": run.detail,
                "listed": run.listed,
                "new": [seen.key for seen in run.new],
                "missing_created": _missing_created(run, filtered),
            }
            for run in runs
        ],
        "discoveries": [signal.to_dict() for signal in signals],
        # MODEL-697: routing metadata only. Every watcher discovery is the standard lane.
        "dispatch": [{"signal_id": signal.signal_id, **dispatch(signal).to_dict()}
                     for signal in signals],
        "posted": list(posted) if posted is not None else None,
        **({key: filtered[key] for key in ("groups", "rejected", "observations")}
           if filtered is not None else {}),
    }


def failures(result: dict) -> list[str]:
    lines = [
        f"- `{row['id']}` {row['status']}: {row['detail']} ({row['url']})"
        for row in result["sources"] if row["status"] != "ok"
    ]
    lines.extend(
        f"- filing refused `{row['signal_id']}`: HTTP {row['status']} {row['detail']}"
        for row in result["posted"] or [] if not row["ok"]
    )
    return lines


def _report_reason(reason: str) -> str:
    if reason == "derivative" or reason.startswith("derivative of "):
        return "derivative"
    if reason == "interpretability artefact" or reason.startswith(
        "interpretability artefact (tag: "
    ):
        return "interpretability artefact"
    return reason


def _kept_observations(result: dict) -> list[dict]:
    dropped = {
        (row.get("source_id"), row.get("source_key"))
        for row in result.get("rejected", [])
    }
    return [
        row for row in result.get("observations", [])
        if (row.get("source_id"), row.get("source_key")) not in dropped
    ]


def _built_on_another_labs_base(row: dict) -> bool:
    base = row.get("base_model")
    key = row.get("source_key")
    if not isinstance(base, str) or not isinstance(key, str):
        return False
    base_owner, base_slash, _rest = base.partition("/")
    key_owner, key_slash, _rest = key.partition("/")
    if not base_slash or not key_slash or not base_owner or not key_owner:
        return False
    return base_owner.casefold() != key_owner.casefold()


def summary(result: dict) -> str:
    ok = sum(row["status"] == "ok" for row in result["sources"])
    lines = [
        f"## Release watch {result['observed_at']}",
        "",
        (f"Replayed {len(result['sources'])} normalized source batches. "
         if result.get("replay") else f"{ok} of {len(result['sources'])} sources answered. ")
        + f"{len(result['discoveries'])} discoveries.",
        f"Filtered out: {len(result.get('rejected', []))} observations.",
    ]
    # OpenRouter and Hugging Face carry a created time. A page source does not,
    # so its count stays on the row and off this line. A zero count stays off too.
    missing = [
        (row["id"], row["missing_created"])
        for row in result["sources"]
        if row.get("missing_created") and row.get("kind") != "page"
    ]
    if missing:
        lines.append("Filed with no created time: " + ", ".join(
            f"`{source_id}` {count}" for source_id, count in missing
        ) + ".")
    reasons = Counter(
        _report_reason(row["reason"]) for row in result.get("rejected", [])
    )
    kept = _kept_observations(result)
    foreign = sum(_built_on_another_labs_base(row) for row in kept)
    if foreign:
        reasons["built on another lab's base"] = foreign
    lines.extend(f"- {reason}: {count}" for reason, count in sorted(reasons.items()))
    unknown = sorted({
        row["pipeline_tag"]
        for row in kept
        if isinstance(row.get("pipeline_tag"), str)
        and not known_pipeline_tag(row["pipeline_tag"])
    })
    if unknown:
        lines.append(
            "Unknown pipeline tags kept in scope: "
            + ", ".join(f"`{tag}`" for tag in unknown)
            + "."
        )
    if result["discoveries"]:
        lines += ["", "| Signal | Model | Lab | Seen at |", "| --- | --- | --- | --- |"]
        lines += [
            f"| `{row['signal_id']}` | {row['model_name']} | {row['provider']} | "
            f"{row['first_seen_url']} |"
            for row in result["discoveries"]
        ]
    if result.get("rejected"):
        lines += [
            "", "### Rejected (not filed)", "",
            "| Model | Lab | Reason | Source | Seen at |",
            "| --- | --- | --- | --- | --- |",
        ]
        lines += [
            f"| {row['model_name']} | {row['provider']} | {row['reason']} | "
            f"`{row['source_id']}` | {row['url']} |"
            for row in result["rejected"]
        ]
    if recall := result.get("recall"):
        lines += [
            "", "### 30-day replay versus card additions", "",
            f"UTC window: {recall['window_start']} through "
            f"{recall['window_end_exclusive']} (exclusive).",
            f"Catalogue revision: `{recall['catalogue_revision']}`.",
            f"{recall['matched_cards']} of {recall['cards_added']} added cards matched "
            "an accepted discovery. Backfilled cards are included.",
            f"Retained artifacts in window: {recall['artifact_count']}.",
            "Missing artifact days: "
            + (", ".join(recall["missing_artifact_days"]) or "none") + ".",
            "Artifact coverage does not prove extraction completeness or live recall.",
            "", "| Card | Added at | Accepted signals | Rejected observations |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| {row['path']} | {row['added_at']} | "
            f"{', '.join(row['matched_signal_ids']) or 'MISSING'} | {len(row['rejected'])} |"
            for row in recall["cards"]
        ]
        if recall["source_failures"]:
            lines += ["", "#### Retained source failures", ""]
            lines += [
                f"- {row['observed_at']} `{row['id']}` {row['status']}: {row['detail']}"
                for row in recall["source_failures"]
            ]
    broken = failures(result)
    if broken:
        lines += ["", "### Outages", "", *broken]
    return "\n".join(lines) + "\n"


def rebaseline(registry_path: Path, baseline_path: Path, only: Sequence[str], now: datetime) -> int:
    registry = load_registry(registry_path)
    fetch = http_fetch(registry.user_agent)
    baseline = (
        {key: set(value) for key, value in load_baseline(baseline_path).items()}
        if baseline_path.is_file() else {}
    )
    status = 0
    for source in registry.sources:
        if only and source.id not in only:
            continue
        if not allowed_by_robots(source.url, registry.user_agent, fetch):
            print(f"{source.id}: robots.txt disallows {source.url}", file=sys.stderr)
            status = 1
            continue
        response = fetch(source.url)
        if response.status != 200:
            print(f"{source.id}: HTTP {response.status}", file=sys.stderr)
            status = 1
            continue
        baseline[source.id] = set(extract(source, response.body, registry))
        print(f"{source.id}: {len(baseline[source.id])} IDs")
    known = {source.id for source in registry.sources}
    write_baseline(baseline_path, {k: v for k, v in baseline.items() if k in known}, now)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--report", type=Path, help="write the JSON report here")
    parser.add_argument("--summary", type=Path, help="write a Markdown summary here")
    parser.add_argument("--replay", type=Path, action="append", default=[],
                        help="offline replay of normalized JSON reports (repeatable; no filing)")
    parser.add_argument("--recall-end", type=date.fromisoformat,
                        help="compare the preceding 30 UTC days, excluding this YYYY-MM-DD")
    parser.add_argument("--catalogue-root", type=Path,
                        help="local catalogue for alias filtering; complete Git history for recall")
    parser.add_argument(
        "--post", action="store_true",
        help="file discoveries; needs SIGNALS_ORIGIN and MODELSPEC_SIGNALS_READ_KEY",
    )
    parser.add_argument(
        "--issues", action="store_true",
        help="file discoveries as GitHub issues; needs GITHUB_REPOSITORY and GH_TOKEN",
    )
    parser.add_argument("--rebaseline", action="store_true")
    parser.add_argument("--source", action="append", default=[],
                        help="with --rebaseline, limit to this source ID (repeatable)")
    args = parser.parse_args(argv)
    now = datetime.now(UTC).replace(microsecond=0)

    if args.post and args.issues:
        parser.error("--post and --issues are two sinks for one run; pick one")
    if args.replay and (args.post or args.issues or args.rebaseline):
        parser.error("--replay is offline and cannot file or rebaseline")
    if args.recall_end and not (
        args.replay and args.recall_end and args.catalogue_root
    ):
        parser.error("recall needs --replay, --recall-end and --catalogue-root together")
    outputs = [path.resolve() for path in (args.report, args.summary) if path]
    inputs = {path.resolve() for path in [args.registry, args.baseline, *args.replay]}
    if len(outputs) != len(set(outputs)) or inputs.intersection(outputs):
        parser.error("output paths must be distinct from inputs and each other")
    if args.catalogue_root and any(
        path.is_relative_to(args.catalogue_root.resolve()) for path in outputs
    ):
        parser.error("recall output paths must be outside the catalogue")
    if args.rebaseline:
        return rebaseline(args.registry, args.baseline, args.source, now)

    registry = load_registry(args.registry)
    catalogue = None
    if not args.recall_end and (args.catalogue_root or not args.replay):
        catalogue_root = args.catalogue_root or ROOT
        if not (catalogue_root / "models").is_dir():
            parser.error("catalogue root must contain a models directory")
        catalogue = load_catalogue(catalogue_root)
    recall = None
    if args.replay:
        try:
            if args.recall_end:
                runs, now, recall = recall_reports(args.replay, registry, args.recall_end)
            else:
                runs, now = replay_reports(args.replay, registry)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"cannot replay normalized reports: {exc}")
    else:
        runs = run_all(
            registry, load_baseline(args.baseline),
            fetch=http_fetch(registry.user_agent), now=now, catalogued=None,
        )
    filtered = filter_releases(runs, now, catalogue=catalogue)
    signals = filtered["signals"]
    posted = None
    if args.post:
        origin = os.environ.get("SIGNALS_ORIGIN", "")
        read_key = os.environ.get("MODELSPEC_SIGNALS_READ_KEY", "")
        if not origin or not read_key:
            parser.error("--post needs SIGNALS_ORIGIN and MODELSPEC_SIGNALS_READ_KEY")
        posted = post_discoveries(signals, origin=origin, read_key=read_key)
    elif args.issues:
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        token = os.environ.get("GH_TOKEN", "")
        if not repository or not token:
            parser.error("--issues needs GITHUB_REPOSITORY and GH_TOKEN")
        posted = file_issues(signals, repository=repository, token=token,
                             groups=filtered["groups"])
    result = report(runs, signals, posted, now, filtered=filtered)
    result["replay"] = bool(args.replay)
    if recall is not None:
        try:
            result["recall"] = compare_card_additions(args.catalogue_root, recall, filtered)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            parser.error(f"cannot compare card additions: {exc}")
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    text = summary(result)
    if args.summary:
        args.summary.write_text(text, encoding="utf-8")
    print(text)
    if recall is not None:
        comparison = result["recall"]
        if (comparison["matched_cards"] != comparison["cards_added"]
                or comparison["missing_artifact_days"] or comparison["source_failures"]):
            return 1
    return 1 if failures(result) else 0


if __name__ == "__main__":
    raise SystemExit(main())
