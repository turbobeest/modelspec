"""The daily coverage report (MODEL-215): measure every target, state every breach.

Each check is a pure function over data already read: a premier build audit,
the models.dev payload, the latest workflow runs, and the newest refresh pull
requests. ``measure`` reads them.
A check that could not read its input reports ``error``, and a check that
measured nothing reports ``error`` too: an empty check is never a met target.

Targets and thresholds: ``scripts/slo/targets.yaml``. Prose:
``docs/method/coverage-slo.md``.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml

TARGETS_PATH = Path(__file__).with_name("targets.yaml")
REPO = "turbobeest/modelspec"
PRICE_PREFIX = "offering.price."
SPEED_FACETS = ("offering.speed.throughput", "offering.speed.time_to_first_token")
RELEASE_STAGES = {
    "release-card-lag": "card_at",
    "release-price-lag": "price_at",
    "release-score-lag": "score_at",
    "release-decidable-lag": "decidable_at",
}

Status = Literal["met", "breach", "error", "not_in_force"]
#: The one workflow state that is switched on (MODEL-574).
ACTIVE = "active"


# ── configuration ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Target:
    id: str
    title: str
    in_force: bool
    params: Mapping[str, Any]


@dataclass(frozen=True)
class WorkflowRepo:
    """A repository whose scheduled workflows ``workflow-health`` watches.

    ``dir`` is its checkout, relative to this repository's root; the workflow
    list and cadences come from the files there. Without one, the files are
    read through the contents API. ``token_env`` names the
    environment variable holding a token that can read its Actions runs; none
    means the job's own token. A repository that is not ``public`` appears in
    this public report only as counts: never a workflow name, run URL, date or
    error text (MODEL-421).
    """

    repo: str
    dir: str | None = None
    token_env: str | None = None
    public: bool = True
    #: The environment variable carrying the pass/fail result of a separate job
    #: that checked this repository with its token. When set, the report reads
    #: that one word instead of the repository (MODEL-421): the job that holds
    #: the private token writes nothing public, so pass or fail is all it hands on.
    result_env: str | None = None

    @property
    def name(self) -> str:
        return self.repo.split("/")[-1]


@dataclass(frozen=True)
class WatchedWorkflow:
    """One workflow and how old its newest run may be (none: no schedule)."""

    repo: str
    file: str
    cadence_hours: float | None = None
    max_age_hours: float | None = None
    #: GitHub's ``state`` for the workflow (MODEL-574). Anything but ``active``
    #: (``disabled_manually``, ``disabled_inactivity``, ...) is switched off: it
    #: is listed as disabled, never red or overdue, and its runs are not read.
    state: str = "active"

    @property
    def enabled(self) -> bool:
        return self.state == ACTIVE

    @property
    def key(self) -> str:
        return f"{self.repo.split('/')[-1]}/{self.file}"


@dataclass(frozen=True)
class Config:
    report_url: str
    notify: tuple[str, ...]
    escalate_after_hours: float
    issue_label: str
    targets: tuple[Target, ...]
    domain_map: Mapping[str, tuple[str, ...]]
    workflow_repos: tuple[WorkflowRepo, ...]
    stale_factor: float
    unscheduled: tuple[WatchedWorkflow, ...]

    @property
    def private_repos(self) -> frozenset[str]:
        return frozenset(r.repo for r in self.workflow_repos if not r.public)

    def target(self, target_id: str) -> Target:
        for t in self.targets:
            if t.id == target_id:
                return t
        raise KeyError(target_id)


def load_config(path: Path = TARGETS_PATH) -> Config:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    targets = []
    for raw in data["targets"]:
        raw = dict(raw)
        targets.append(Target(id=raw.pop("id"), title=raw.pop("title"),
                              in_force=bool(raw.pop("in_force")), params=raw))
    return Config(
        report_url=str(data["report_url"]),
        notify=tuple(data.get("notify") or ()),
        escalate_after_hours=float(data["escalate_after_hours"]),
        issue_label=str(data["issue_label"]),
        targets=tuple(targets),
        domain_map={k: tuple(v) for k, v in data["domain_map"].items()},
        workflow_repos=tuple(WorkflowRepo(repo=r["repo"], dir=r.get("dir"),
                                          token_env=r.get("token_env"),
                                          public=bool(r["public"]),
                                          result_env=r.get("result_env"))
                             for r in data["workflow_health"]["repos"]),
        stale_factor=float(data["workflow_health"]["stale_factor"]),
        unscheduled=tuple(WatchedWorkflow(repo=w["repo"], file=w["file"])
                          for w in data["workflow_health"].get("unscheduled") or ()),
    )


# ── results ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Finding:
    subject: str
    detail: str


@dataclass(frozen=True)
class Result:
    target: str
    title: str
    status: Status
    measured: int
    findings: tuple[Finding, ...]
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Check:
    """What one check saw: how many things it measured, and what failed."""

    measured: int = 0
    findings: tuple[Finding, ...] = ()
    errors: tuple[str, ...] = ()


def settle(target: Target, check: Check) -> Result:
    """A target's status. Only a check that measured something and found nothing is met."""
    findings = tuple(sorted(set(check.findings), key=lambda f: (f.subject, f.detail)))
    errors = tuple(check.errors)
    if not target.in_force:
        status: Status = "not_in_force"
    elif errors:
        status = "error"
    elif check.measured == 0:
        status = "error"
        errors = ("nothing was measured, so the target cannot be called met",)
    elif findings:
        status = "breach"
    else:
        status = "met"
    return Result(target.id, target.title, status, check.measured, findings, errors)


@dataclass(frozen=True)
class Report:
    as_of: date
    generated_at: datetime
    commit: str | None
    snapshot_id: str | None
    results: tuple[Result, ...]
    run_url: str | None = None
    release_coverage: Mapping[str, Any] | None = None

    @property
    def status(self) -> Literal["met", "breach"]:
        """``met`` only when every in-force target was measured and met."""
        return "met" if all(r.status in ("met", "not_in_force") for r in self.results) \
            else "breach"

    def to_json(self) -> dict[str, Any]:
        return {
            "format": "modelspec.coverage-report",
            "format_version": 1,
            "as_of": self.as_of.isoformat(),
            "generated_at": self.generated_at.isoformat(timespec="seconds"),
            "commit": self.commit,
            "snapshot_id": self.snapshot_id,
            "run_url": self.run_url,
            "status": self.status,
            "counts": {s: sum(r.status == s for r in self.results)
                       for s in ("met", "breach", "error", "not_in_force")},
            "targets": [
                {"id": r.target, "title": r.title, "status": r.status, "measured": r.measured,
                 "errors": list(r.errors),
                 "findings": [{"subject": f.subject, "detail": f.detail} for f in r.findings]}
                for r in self.results
            ],
            **({"release_coverage": self.release_coverage}
               if self.release_coverage is not None else {}),
        }


@dataclass(frozen=True)
class Release:
    model_id: str
    discovered_at: datetime
    discovery_source: str = "release_date"
    card_at: datetime | None = None
    price_at: datetime | None = None
    score_at: datetime | None = None
    decidable_at: datetime | None = None
    premier_eligible: bool = False
    unknown_stages: tuple[str, ...] = ()
    identity_unknown: bool = False


@dataclass(frozen=True)
class ReleaseHistory:
    releases: tuple[Release, ...] = ()
    errors: tuple[str, ...] = ()
    snapshot_history: bool = False
    snapshot_observed_at: datetime | None = None


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lo = int(position)
    hi = min(lo + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (position - lo), 6)


def release_report(history: ReleaseHistory, config: Config, *, now: datetime,
                   counts_only: bool = True, last: int | None = None) -> Report:
    """Measure elapsed days, including pending work, in each stage's rolling window.

    A pending lag is a lower bound, not a completion. Missing snapshot history
    cannot establish either completion or absence. Private output contains
    counts only; even percentile timings and raw errors stay in private detail.
    """
    releases = sorted((r for r in history.releases if r.discovered_at <= now),
                      key=lambda r: (r.discovered_at, r.model_id), reverse=True)
    if last is not None:
        releases = releases[:last]
    results, summaries, rows = [], {}, {}
    for target_id, attr in RELEASE_STAGES.items():
        target = config.target(target_id)
        oldest = now - timedelta(days=int(target.params["window_days"]))
        selected = [r for r in releases if r.discovered_at >= oldest
                    and (attr != "decidable_at" or r.premier_eligible or r.identity_unknown)]
        errors = list(history.errors)
        lags, findings = [], []
        completed = pending = unknown = missing_history = 0
        for release in selected:
            unknown_stage = release.identity_unknown or target_id in release.unknown_stages
            stamp = None if release.identity_unknown else getattr(release, attr)
            stamp = stamp if stamp is not None and stamp <= now else None
            pending_at = now
            if attr == "decidable_at" and stamp is None and not release.identity_unknown:
                observed_at = history.snapshot_observed_at
                unknown_stage = unknown_stage or not history.snapshot_history
                if observed_at is not None:
                    unknown_stage = unknown_stage or not (
                        release.discovered_at <= observed_at <= now
                        and observed_at.astimezone(UTC).date() == now.astimezone(UTC).date())
                    pending_at = observed_at
            lag = None if unknown_stage else max(
                0.0, ((stamp or pending_at) - release.discovered_at).total_seconds() / 86400)
            late = lag is not None and lag > float(target.params["max_lag_days"])
            if lag is not None:
                lags.append(lag)
                completed += stamp is not None
                pending += stamp is None
            else:
                unknown += 1
                missing_history += not release.identity_unknown
            if late:
                findings.append(Finding(
                    release.model_id,
                    f"{'completed in' if stamp else 'pending for at least'} {lag:.6g} days; "
                    f"limit {target.params['max_lag_days']} days"))
            if not counts_only:
                row = rows.setdefault(release.model_id, {
                    "model_id": release.model_id,
                    "discovered_at": release.discovered_at.isoformat(),
                    "discovery_source": release.discovery_source,
                    "identity_state": "unknown" if release.identity_unknown else "resolved",
                    "premier_eligible": release.premier_eligible, "stages": {},
                })
                row["stages"][target_id] = {
                    "completed_at": stamp.isoformat() if stamp else None,
                    "lag_days": round(lag, 6) if lag is not None else None,
                    "state": "unknown" if unknown_stage else "complete" if stamp else "pending",
                    "late": late,
                }
        if missing_history:
            errors.append(f"{missing_history} release(s) have no current snapshot observation or "
                          "first inclusion timestamp" if attr == "decidable_at" else
                          f"{missing_history} release(s) have no first stage timestamp "
                          "before the import")
        summaries[target_id] = {
            "measured": len(lags), "completed": completed, "pending": pending,
            "unknown": unknown, "late": len(findings),
            "errors": len(errors),
            **({"p50_days": _percentile(lags, .5), "p90_days": _percentile(lags, .9)}
               if not counts_only else {}),
        }
        if counts_only:
            findings = ([Finding("modelspec-data", f"{len(findings)} of {len(selected)} "
                                 "release(s) late; details in the private repository")]
                        if findings else [])
            errors = [f"{len(errors)} release history input error(s)"] if errors else []
        results.append(settle(target, Check(len(lags), tuple(findings), tuple(errors))))
    coverage = {"counts_only": counts_only, "stages": summaries,
                **({"releases": list(rows.values())} if not counts_only else {})}
    return Report(now.date(), now, None, None, tuple(results), release_coverage=coverage)


def public_release_report(data: Mapping[str, Any], config: Config, *, now: datetime) -> Report:
    """Accept only today's numeric counts across the private/public job boundary."""
    if data.get("as_of") != now.date().isoformat():
        raise ValueError("release counts must be from the current UTC day")
    summaries, results = {}, []
    try:
        if data["release_coverage"]["counts_only"] is not True:
            raise ValueError("release counts must come from a counts-only report")
        for target_id in RELEASE_STAGES:
            source = data["release_coverage"]["stages"][target_id]
            counts = {k: source[k] for k in
                      ("measured", "completed", "pending", "unknown", "late", "errors")}
            if (any(type(v) is not int or v < 0 for v in counts.values())
                    or counts["completed"] + counts["pending"] != counts["measured"]
                    or counts["late"] > counts["measured"]):
                raise ValueError("release counts are inconsistent")
            findings = (Finding("modelspec-data", f"{counts['late']} of {counts['measured']} "
                                "release(s) late; details in the private repository"),
                        ) if counts["late"] else ()
            errors = (f"{counts['errors']} release history input error(s)",
                      ) if counts["errors"] else ()
            results.append(settle(config.target(target_id), Check(counts["measured"],
                                                                 findings, errors)))
            summaries[target_id] = counts
    except (KeyError, TypeError):
        raise ValueError("release counts are incomplete") from None
    return Report(now.date(), now, None, None, tuple(results),
                  release_coverage={"counts_only": True, "stages": summaries})


# ── the lineup, as a premier build sees it ─────────────────────────────────


@dataclass(frozen=True)
class Lineup:
    """The active premier models, their offerings, and the domains they claim."""

    models: tuple[str, ...]
    offerings: Mapping[str, tuple[str, ...]]
    claims: Mapping[str, tuple[str, ...]]

    def subjects(self) -> set[str]:
        return set(self.models) | {o for os in self.offerings.values() for o in os}


def lineup_of(content: Mapping[str, Any], premier: Mapping[str, Any]) -> Lineup:
    models, offerings = [], defaultdict(list)
    for c in content["lineup"]["candidates"]:
        if c["kind"] == "model":
            models.append(c["id"])
        else:
            offerings[c["model"]].append(c["id"])
    claims = {
        str(m["model_id"]): tuple(sorted({str(cl["domain"]) for cl in m.get("clauses") or ()
                                          if cl.get("domain")}))
        for m in premier.get("models") or ()
    }
    return Lineup(tuple(sorted(models)), {m: tuple(sorted(o)) for m, o in offerings.items()},
                  claims)


def _verified_on(record: Mapping[str, Any]) -> date | None:
    verification = record.get("verification") or {}
    try:
        return date.fromisoformat(str(verification.get("date")))
    except ValueError:
        return None


def _age(as_of: date, day: date | None) -> str:
    return "undated" if day is None else f"{(as_of - day).days} days ago ({day.isoformat()})"


# ── checks over the snapshot ───────────────────────────────────────────────


def check_domain_evidence(lineup: Lineup, evidence: Mapping[str, Sequence[Any]],
                          benchmark_domains: Mapping[str, Iterable[Sequence[str]]],
                          domain_map: Mapping[str, Sequence[str]]) -> Check:
    """Each claimed premier domain needs one admitted row on a benchmark tagged for it."""
    tagged: dict[str, set[str]] = defaultdict(set)
    for bid, tags in benchmark_domains.items():
        for domain_id, _directness in tags:
            tagged[str(domain_id)].add(bid)
    findings, errors, measured = [], [], 0
    for mid in lineup.models:
        have = {e.benchmark_id for e in evidence.get(mid, ())}
        for claim in lineup.claims.get(mid, ()):
            if claim not in domain_map:
                errors.append(f"premier domain {claim!r} has no entry in domain_map")
                continue
            measured += 1
            wanted = set().union(*(tagged[d] for d in domain_map[claim]))
            if not have & wanted:
                findings.append(Finding(mid, f"no verified evidence in {claim} "
                                             f"({', '.join(domain_map[claim])})"))
    return Check(measured, tuple(findings), tuple(sorted(set(errors))))


def check_live_reading_age(lineup: Lineup, evidence: Mapping[str, Sequence[Any]],
                           record: Callable[[str], Mapping[str, Any]], as_of: date,
                           max_age_days: int) -> Check:
    """Days since ModelSpec last read each live board row, per model and benchmark.

    A live reading is a row with ``date_type: evaluated``. Its evidence date is
    the board's run or observation date, which a re-read does not move; the
    reading's age is its winning verification's date.
    """
    findings, measured = [], 0
    for mid in lineup.models:
        newest: dict[str, date | None] = {}
        for e in evidence.get(mid, ()):
            if e.date_type != "evaluated":
                continue
            read = _verified_on(record(e.record_id)) if e.record_id else None
            current = newest.get(e.benchmark_id)
            if e.benchmark_id not in newest or (
                    read is not None and (current is None or read > current)):
                newest[e.benchmark_id] = read
        for bid, day in sorted(newest.items()):
            measured += 1
            if day is None or (as_of - day).days > max_age_days:
                findings.append(Finding(mid, f"{bid}: last read {_age(as_of, day)}"))
    return Check(measured, tuple(findings))


def check_thin_evidence(lineup: Lineup, evidence: Mapping[str, Sequence[Any]],
                        min_benchmarks: int) -> Check:
    findings = []
    for mid in lineup.models:
        n = len({e.benchmark_id for e in evidence.get(mid, ())})
        if n < min_benchmarks:
            findings.append(Finding(mid, f"admitted evidence on {n} benchmark(s), "
                                         f"fewer than {min_benchmarks}"))
    return Check(len(lineup.models), tuple(findings))


def check_unclassified_evidence(excluded: Mapping[str | None, Mapping[str, int]],
                                admitted: int) -> Check:
    """Evidence rows kept out for want of ``measured_by`` (MODEL-239).

    Any such row is a breach: the source was verified, but nobody said who
    measured it, and that is never inferred. The fix is on the card.
    """
    findings = [Finding(str(sid), f"{counts['unclassified']} evidence row(s) kept out: "
                                   "no measured_by")
                for sid, counts in excluded.items() if counts.get("unclassified")]
    return Check(admitted + sum(int(c.get("unclassified", 0)) for c in excluded.values()),
                 tuple(findings))


def check_facts_verified(lineup: Lineup, authored: Mapping[str, Sequence[str]],
                         rejected: Mapping[tuple[str, str], str],
                         gaps: Iterable[Any]) -> Check:
    """Every stated fact on a lineup subject was admitted.

    A fact stated as ``unknown`` is honest and not a breach; a guaranteed facet
    with no fact at all is (the completeness gate's gap).
    """
    subjects = lineup.subjects()
    found: dict[tuple[str, str], str] = {}
    for (sid, facet), reason in rejected.items():
        if sid in subjects and reason != "unknown":
            found[(sid, facet)] = reason
    for g in gaps:
        if g.subject in subjects and (g.subject, g.facet) not in found:
            found[(g.subject, g.facet)] = g.reason
    considered = {(s, f) for s in subjects for f in authored.get(s, ())} | set(found)
    return Check(len(considered), tuple(Finding(sid, f"{facet}: {reason}")
                                 for (sid, facet), reason in found.items()))


def check_fact_age(subjects: Iterable[str], fact_records: Mapping[str, Mapping[str, str]],
                   record: Callable[[str], Mapping[str, Any]], as_of: date, max_age_days: int,
                   facet_filter: Callable[[str], bool], label: str) -> Check:
    """The oldest winning verification of each subject's matching facts.

    A subject with no verified matching fact is a finding: it was not re-read.
    """
    findings, measured = [], 0
    for sid in sorted(subjects):
        days = [(_verified_on(record(rid)), facet)
                for facet, rid in (fact_records.get(sid) or {}).items() if facet_filter(facet)]
        measured += 1
        if not days:
            findings.append(Finding(sid, f"no verified {label} facts"))
            continue
        stale = [(d, f) for d, f in days if d is None or (as_of - d).days > max_age_days]
        if stale:
            oldest = min((d for d, _ in stale if d is not None), default=None)
            findings.append(Finding(sid, f"{len(stale)} of {len(days)} {label} fact(s) last "
                                         f"re-read over {max_age_days} days ago; oldest "
                                         f"{_age(as_of, oldest)}"))
    return Check(measured, tuple(findings))


def check_plans(subscriptions: Sequence[Mapping[str, Any]],
                fact_records: Mapping[str, Mapping[str, str]],
                record: Callable[[str], Mapping[str, Any]],
                rejected: Mapping[tuple[str, str], str], as_of: date,
                max_age_days: int) -> Check:
    ids = [str(s["id"]) for s in subscriptions]
    age = check_fact_age(ids, fact_records, record, as_of, max_age_days,
                         lambda _facet: True, "plan")
    unverified = tuple(Finding(sid, f"{facet}: {reason}")
                       for (sid, facet), reason in rejected.items()
                       if "/subscription/" in sid and reason != "unknown")
    return Check(age.measured, age.findings + unverified)


def check_speed(lineup: Lineup, fact_records: Mapping[str, Mapping[str, str]],
                record: Callable[[str], Mapping[str, Any]],
                rejected: Mapping[tuple[str, str], str], as_of: date,
                max_age_days: int) -> Check:
    """Each lineup offering needs a ModelSpec speed measurement ending in the window."""
    findings, measured = [], 0
    for offerings in lineup.offerings.values():
        for oid in offerings:
            measured += 1
            for facet in SPEED_FACETS:
                rid = (fact_records.get(oid) or {}).get(facet)
                measurement = record(rid).get("measurement") if rid else None
                if not measurement:
                    why = rejected.get((oid, facet))
                    findings.append(Finding(oid, f"{facet}: no ModelSpec measurement"
                                                 + (f" ({why})" if why else "")))
                    continue
                end = datetime.fromisoformat(
                    str(measurement["window"]["end"]).replace("Z", "+00:00")).date()
                if (as_of - end).days > max_age_days:
                    findings.append(Finding(oid, f"{facet}: measured {_age(as_of, end)}"))
    return Check(measured, tuple(findings))


# ── checks over the release feeds ──────────────────────────────────────────


def check_new_model_cards(api_data: Mapping[str, Any] | None, fetch_error: str | None,
                          models_dir: Path, as_of: date, grace_days: int,
                          window_days: int) -> tuple[Check, tuple[str, ...]]:
    """Listings on a tracked lab's models.dev page, released in the window, with no card.

    A listing is held when the seeder would skip it (a known identity or the
    seeder's own path), when a card with the same file slug exists under any
    lab, or when a card shares its name and release day or its Hugging Face
    repo. Returns the check and the tracked pages absent from the payload.
    """
    if api_data is None:
        return Check(errors=(f"models.dev could not be read: {fetch_error}",)), ()
    from scripts import seed_models_dev as seeder

    known = seeder.load_known_identities()
    identities = seeder.load_catalogue_identities(models_dir)
    slugs = {p.stem for p in models_dir.glob("*/*.md")}
    oldest, newest = as_of - timedelta(days=window_days), as_of - timedelta(days=grace_days)
    findings, absent, measured = [], [], 0
    for pid, cfg in seeder.PROVIDER_MAP.items():
        page = api_data.get(pid)
        if not isinstance(page, Mapping):
            absent.append(pid)
            continue
        measured += 1
        for key, raw in (page.get("models") or {}).items():
            try:
                released = date.fromisoformat(seeder.release_day(raw.get("release_date")))
            except ValueError:
                continue
            if not oldest <= released <= newest:
                continue
            file_slug = seeder.slugify(raw.get("id", key))
            md_id = seeder.models_dev_identity(pid, raw, key)
            held = file_slug in slugs or seeder.already_held(
                models_dev_id=md_id, seeder_id=f"{cfg['slug']}/{file_slug}",
                file_path=models_dir / cfg["slug"] / f"{file_slug}.md",
                models_dir=models_dir, known=known, new_only=True,
            ) or seeder.catalogue_duplicate_warning(
                display_name=str(raw.get("name") or ""), release_date=raw.get("release_date"),
                listing=raw, identities=identities,
                proposed_model_id=f"{cfg['slug']}/{file_slug}",
            )
            if not held:
                findings.append(Finding(md_id, f"{raw.get('name') or key}, released "
                                               f"{released.isoformat()}, has no card"))
    return Check(measured, tuple(findings)), tuple(absent)


def check_lab_feeds(lineup: Lineup, absent_pages: Sequence[str]) -> Check:
    from scripts import seed_models_dev as seeder

    tracked = {cfg["slug"]: pid for pid, cfg in seeder.PROVIDER_MAP.items()}
    labs: dict[str, list[str]] = defaultdict(list)
    for mid in lineup.models:
        labs[mid.split("/", 1)[0]].append(mid)
    findings = []
    for lab, models in sorted(labs.items()):
        if lab not in tracked:
            findings.append(Finding(lab, f"no release feed tracks this lab; lineup models: "
                                         f"{', '.join(sorted(models))}"))
        elif tracked[lab] in absent_pages:
            findings.append(Finding(lab, f"models.dev has no {tracked[lab]!r} page"))
    return Check(len(labs), tuple(findings))


# ── checks over the workflows ──────────────────────────────────────────────


def _when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


#: Conclusions that leave a workflow green. ``skipped`` is a job switched off by
#: its own ``if:`` (a production switch), not a failure. Everything else,
#: ``cancelled`` and ``timed_out`` included, is red.
GREEN = frozenset({"success", "skipped", "neutral"})


#: What a run listing that failed reads as. Raw ``gh`` stderr and exception
#: text never reach the report: this job's output is public (MODEL-421).
UNREADABLE = "could not read run status"

#: A failure to list one repository's workflows: (repository, message).
ListingError = tuple[str, str]


def fetch_workflow_files(repo: str, gh: Gh) -> dict[str, str] | None:
    """A repository's workflow files on main, through the contents API.

    One call lists ``.github/workflows`` and one reads each YAML file. Nothing
    is checked out, so no commit subject of a private repository reaches this
    job's public log. ``None`` when any call fails; the stderr is dropped.
    """
    try:
        listing = json.loads(gh(["api", f"repos/{repo}/contents/.github/workflows?ref=main"]))
        names = [e["path"] for e in listing if e.get("type") == "file"
                 and str(e.get("name", "")).endswith((".yml", ".yaml"))]
        return {path.rsplit("/", 1)[-1]: gh(["api", "-H", "Accept: application/vnd.github.raw",
                                             f"repos/{repo}/contents/{path}?ref=main"])
                for path in names}
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        return None


def fetch_workflow_states(repo: str, gh: Gh) -> dict[str, str] | None:
    """Each workflow file's ``state`` on GitHub, keyed by file name (MODEL-574).

    One call per repository (``actions/workflows``, 100 a page; a second page
    only past 100 workflows). ``None`` when any call fails or the answer is
    malformed; the stderr is dropped, as for the runs (MODEL-421).
    """
    states: dict[str, str] = {}
    try:
        for page in range(1, 11):
            body = json.loads(gh(["api", f"repos/{repo}/actions/workflows"
                                         f"?per_page=100&page={page}"]))
            listed = body["workflows"]
            if not isinstance(listed, list):
                return None
            for w in listed:
                path, state = w["path"], w["state"]
                if not isinstance(path, str) or not isinstance(state, str) or not state.strip():
                    return None
                if path.startswith(".github/workflows/"):
                    states[path.rsplit("/", 1)[-1]] = state
            if len(listed) < 100 or page * 100 >= int(body["total_count"]):
                return states
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        return None
    return None


def with_states(watched: Sequence[WatchedWorkflow], clients: Mapping[str, Gh | str]
                ) -> tuple[tuple[WatchedWorkflow, ...], tuple[ListingError, ...]]:
    """``watched`` with each workflow's GitHub state, and the repositories unread.

    Fails closed: a repository whose states cannot be read, or whose listing
    leaves out any watched workflow, is an error, and every workflow of that
    repository stays ``active``, so a red one is still red.
    """
    states: dict[str, dict[str, str] | None] = {}
    for repo in dict.fromkeys(w.repo for w in watched):
        gh = clients.get(repo)
        got = fetch_workflow_states(repo, gh) if callable(gh) else None
        if got is not None and any(w.repo == repo and w.file not in got for w in watched):
            got = None
        states[repo] = got
    errors = tuple((repo, "its workflow states could not be read, so a disabled "
                          "workflow cannot be told from a red one")
                   for repo, got in states.items() if got is None)
    return tuple(replace(w, state=states[w.repo][w.file]) if states[w.repo] else w
                 for w in watched), errors


def discover_workflows(root: Path, config: Config,
                       dirs: Mapping[str, Path] | None = None,
                       skip: str | None = None,
                       clients: Mapping[str, Gh | str] | None = None,
                       ) -> tuple[tuple[WatchedWorkflow, ...], tuple[ListingError, ...]]:
    """Every scheduled workflow in the watched repositories, from its cron lines.

    Each workflow may go ``stale_factor`` times its cadence without a run. A
    repository with a ``dir`` is read from that checkout (``dirs`` overrides
    it); one without is read through the API with its client. A repository
    whose files cannot be read is an error, never an empty list. ``skip`` is a
    workflow key to leave out: the run measuring the others, which cannot
    judge itself.
    """
    from scripts.slo.schedule import scheduled_in, workflow_files

    watched: list[WatchedWorkflow] = []
    errors: list[ListingError] = []
    for r in config.workflow_repos:
        base = (dirs or {}).get(r.repo) or (root / r.dir if r.dir else None)
        files: dict[str, str] | None = None
        if base is not None:
            workflow_dir = base / ".github" / "workflows"
            files = workflow_files(workflow_dir) if workflow_dir.is_dir() else None
        else:
            gh = (clients or {}).get(r.repo)
            files = fetch_workflow_files(r.repo, gh) if callable(gh) else None
        if files is None:
            errors.append((r.repo, "its workflow files could not be read, so its scheduled "
                                   "workflows cannot be listed"))
            continue
        found, bad = scheduled_in(files)
        errors.extend((r.repo, e) for e in bad)
        if not found:
            errors.append((r.repo, "no scheduled workflow found"))
        watched.extend(WatchedWorkflow(r.repo, s.file, s.cadence_hours,
                                       s.cadence_hours * config.stale_factor)
                       for s in found)
    have = {w.key for w in watched}
    watched.extend(w for w in config.unscheduled if w.key not in have)
    return tuple(w for w in watched if w.key != skip), tuple(errors)


def _hours(hours: float) -> str:
    return f"{hours / 24:g} d" if hours >= 48 and hours % 24 == 0 else f"{hours:.0f} h"


#: A run's ``status`` on GitHub. Any other value, a padded one included, is
#: unreadable (MODEL-576): only an exact ``completed`` is judged by its conclusion.
RUN_STATUSES = frozenset({"requested", "queued", "pending", "waiting", "in_progress",
                          "completed"})


#: A completed run's ``conclusion`` on GitHub. Any other value is unreadable.
RUN_CONCLUSIONS = frozenset({"success", "failure", "neutral", "cancelled", "skipped",
                             "timed_out", "action_required", "stale", "startup_failure"})


#: How far past ``now`` a run's ``created_at`` may be and still read as a time
#: GitHub gave it: allowance for the clock skew between GitHub and the runner
#: that measures (MODEL-594). A run dated later than that is unreadable.
RUN_CLOCK_SKEW = timedelta(minutes=5)

#: A run's ``created_at`` as GitHub writes it: an RFC 3339 time with a zone.
#: ``datetime.fromisoformat`` alone also takes forms GitHub never writes, some
#: of which shift the time (an offset of ``+00:60``), so they are unreadable.
RUN_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?"
                      r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII)


def _count(value: Any) -> bool:
    """A positive whole number: a run's ``id`` or ``run_number``, never a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _newest_first(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Runs by ``created_at``, newest first; ties go to the higher ``run_number``,
    then the higher ``id`` (MODEL-594), so input order never decides."""
    return sorted(runs, key=lambda r: (_when(r["created_at"]), r["run_number"], r["id"]),
                  reverse=True)


def _readable_runs(runs: Any, now: datetime) -> bool:
    """Whether a run listing can be judged at all (MODEL-576).

    Fails closed, as an unreadable workflow state does (MODEL-574): the listing
    must be a list, and every run in it a mapping with a known ``status``
    (``RUN_STATUSES``), a ``created_at`` in RFC 3339 with a zone (``RUN_TIME``),
    is no later than ``now`` plus ``RUN_CLOCK_SKEW``, and a positive whole
    ``id`` and ``run_number``, the ``id`` unique in the listing (MODEL-594: a
    future-dated run would sort first and hide newer ones; equal times are
    ordered by ``run_number``, then ``id``).
    A ``completed`` run must also have a known ``conclusion``
    (``RUN_CONCLUSIONS``). A queued or in-progress run has none yet; that is
    normal, not unreadable. One that does have a conclusion is unreadable: its
    conclusion would otherwise go unjudged.
    """
    if not isinstance(runs, (list, tuple)):
        return False
    ids = set()
    for r in runs:
        if not isinstance(r, Mapping) or not isinstance(r.get("status"), str) \
                or r["status"] not in RUN_STATUSES or not isinstance(r.get("created_at"), str) \
                or not RUN_TIME.fullmatch(r["created_at"]) \
                or not _count(r.get("id")) or not _count(r.get("run_number")) \
                or r["id"] in ids:
            return False
        ids.add(r["id"])
        try:
            created = _when(r["created_at"])
            if created.tzinfo is None or created > now + RUN_CLOCK_SKEW:
                return False
        except (ValueError, OverflowError):
            return False
        if r["status"] == "completed":
            if not isinstance(r.get("conclusion"), str) or r["conclusion"] not in RUN_CONCLUSIONS:
                return False
        elif r.get("conclusion") is not None:
            return False
    return True


def _red(w: WatchedWorkflow, runs: Sequence[Mapping[str, Any]], now: datetime) -> list[str]:
    """Why one workflow is red, naming each run; empty when it is green.

    A disabled workflow is never red: it is switched off, not failing. The
    runs must be readable (``_readable_runs``); ``check_workflows`` reports an
    unreadable listing as an error before it gets here.
    """
    if not w.enabled:
        return []
    why = []
    newest_first = _newest_first(runs)
    done = [r for r in newest_first if r.get("status") == "completed"]
    if done and done[0].get("conclusion") not in GREEN:
        latest = done[0]
        streak = next((i for i, r in enumerate(done) if r.get("conclusion") in GREEN),
                      len(done))
        why.append(f"latest run concluded {latest.get('conclusion')} on "
                   f"{latest['created_at']}; {streak} red run(s) in a row: "
                   f"{latest.get('html_url', '')}")
    if w.max_age_hours is None:
        if not newest_first:
            why.append("no run on main")
        return why
    cadence = (f"scheduled every {_hours(w.cadence_hours or 0)}, "
               f"limit {_hours(w.max_age_hours)}")
    if not newest_first:
        return [*why, f"no run on main; {cadence}"]
    newest = newest_first[0]
    hours = (now - _when(newest["created_at"])).total_seconds() / 3600
    if hours > w.max_age_hours:
        why.append(f"has not run for {hours:.0f} h; {cadence}; "
                   f"last run: {newest.get('html_url', '')}")
    return why


def check_workflows(runs: Mapping[str, Sequence[Mapping[str, Any]] | str],
                    watched: Sequence[WatchedWorkflow], now: datetime,
                    errors: Sequence[ListingError] = (),
                    private: frozenset[str] = frozenset(),
                    results: Mapping[str, str] | None = None) -> Check:
    """Each watched workflow's newest run on main: red when it failed or is overdue.

    The newest completed run must have concluded green; a cancelled or
    timed-out run is red. A scheduled workflow is overdue when its newest run
    of any kind, finished or not, started more than ``max_age_hours`` ago.
    Each finding names the run and links to it.

    A run listing that is not readable (MODEL-576: a run with no ``status``, a
    completed run with no ``conclusion``; MODEL-594: a run dated in the
    future, or one with no ``run_number`` or ``id`` to order it by) is an
    error, never a pass.

    A repository in ``private`` is reported only as counts: how many of its
    scheduled workflows are red and how many could not be read. The names,
    runs and reasons go to that repository's own workflow-health issue
    (``python -m scripts.slo workflows --private-detail``), never here.

    ``results`` maps a private repository to the result of the separate job
    that checked it (``success``, ``failure``, ``cancelled``, ``skipped``):
    pass, red, or not measured.

    A disabled workflow (MODEL-574) is left out: not red, not overdue, and not
    counted in a private repository's total. Its state was read, so it counts
    as measured: a repository whose every workflow is switched off is not an
    empty check. The callers list it separately as disabled.
    """
    disabled = sum(not w.enabled for w in watched)
    watched = [w for w in watched if w.enabled]
    findings: list[Finding] = []
    out: list[str] = [f"{repo}: {msg}" for repo, msg in errors if repo not in private]
    measured = disabled
    total: dict[str, int] = defaultdict(int)
    red: dict[str, int] = defaultdict(int)
    unread: dict[str, int] = defaultdict(int)
    for w in watched:
        total[w.repo] += 1
        got = runs.get(w.key)
        if got is None or isinstance(got, str) or not _readable_runs(got, now):
            if w.repo in private:
                unread[w.repo] += 1
            elif got is None or isinstance(got, str):
                out.append(f"{w.key}: {got or 'runs not fetched'}")
            else:
                out.append(f"{w.key}: {UNREADABLE}")
            continue
        measured += 1
        why = _red(w, got, now)
        if w.repo in private:
            red[w.repo] += bool(why)
        else:
            findings.extend(Finding(w.key, detail) for detail in why)
    unlisted = {repo for repo, _ in errors if repo in private}
    for repo in sorted(private & (set(total) | unlisted)):
        name, n = repo.split("/")[-1], total[repo]
        if repo in unlisted:
            out.append(f"{name}: could not list its scheduled workflows")
        if unread[repo]:
            out.append(f"{name}: {UNREADABLE} of {unread[repo]} of {n} scheduled workflow(s)")
        if red[repo]:
            findings.append(Finding(name, f"{red[repo]} of {n} scheduled workflow(s) red; "
                                          f"the names and runs are in {name}'s own "
                                          "workflow-health issue"))
    for repo, result in sorted((results or {}).items()):
        name = repo.split("/")[-1]
        if result == "success":
            measured += 1
        elif result == "failure":
            measured += 1
            findings.append(Finding(name, "scheduled workflow(s) red or unreadable; the names "
                                          f"and runs are in {name}'s own workflow-health issue"))
        else:
            word = result if result in ("cancelled", "skipped") else "no result"
            out.append(f"{name}: {UNREADABLE} (its check: {word})")
    return Check(measured, tuple(findings), tuple(out))


# ── checks over the refresh pull requests ──────────────────────────────────


def check_refresh_prs(prs: Mapping[str, Sequence[Mapping[str, Any]] | str],
                      branches: Sequence[str], now: datetime, max_open_days: float) -> Check:
    """The newest pull request on each scheduled refresh branch merged in time.

    A refresh only resets a reading's age when its PR merges, because the report
    reads main. The newest PR on the branch is a finding when it has gone
    unmerged, open or closed, for more than ``max_open_days`` since it opened.
    A branch with no PR yet has nothing unmerged.
    """
    findings, errors, measured = [], [], 0
    for branch in branches:
        got = prs.get(branch)
        if got is None or isinstance(got, str):
            errors.append(f"{branch}: pull requests could not be read: {got or 'not fetched'}")
            continue
        measured += 1
        if not got:
            continue
        latest = max(got, key=lambda pr: pr["created_at"])
        if latest.get("merged_at"):
            continue
        days = (now - _when(latest["created_at"])).total_seconds() / 86400
        if days <= max_open_days:
            continue
        state = ("still open" if latest.get("state") == "open"
                 else f"closed unmerged on {str(latest.get('closed_at'))[:10]}")
        findings.append(Finding(branch, f"#{latest['number']} opened "
                                        f"{latest['created_at'][:10]}, {state}; "
                                        f"{days:.0f} days without merging, limit "
                                        f"{max_open_days:g}: {latest['html_url']}"))
    return Check(measured, tuple(findings), tuple(errors))


# ── checks over the production determinations bundle ───────────────────────


ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
HEALTH_USER_AGENT = "modelspec-coverage-slo"
MAX_HEALTH_BYTES = 65536


def _bounded(value: Any, *, limit: int = 40) -> Any:
    """Keep structured finding values short and bounded."""
    if isinstance(value, (bool, int, type(None))):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "..."
    return type(value).__name__


def fetch_determinations_health(
    health_url: str, *, timeout: float = 10.0,
) -> dict[str, Any] | str:
    """Read the public ``determinations`` block from ``/v1/health`` (MODEL-676).

    Returns the parsed ``determinations`` mapping on HTTP 200 valid JSON, or a
    concise bounded error string when the request fails, times out, returns
    non-200, or lacks a JSON object ``determinations`` field. Raw response
    bodies are never returned.
    """
    if not isinstance(health_url, str) or not health_url.startswith(("https://", "http://")):
        return "unsupported health URL scheme"
    request = urllib.request.Request(
        health_url,
        headers={"User-Agent": HEALTH_USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                return f"HTTP {status}"
            raw = response.read(MAX_HEALTH_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return "request timed out"
        if isinstance(reason, BaseException):
            return f"request failed ({type(reason).__name__})"
        return "request failed (URLError)"
    except TimeoutError:
        return "request timed out"
    except (OSError, http.client.HTTPException) as exc:
        return f"request failed ({type(exc).__name__})"
    if len(raw) > MAX_HEALTH_BYTES:
        return "health response exceeded size limit"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "invalid JSON in health response"
    if not isinstance(payload, Mapping):
        return "health response is not a JSON object"
    determinations = payload.get("determinations")
    if not isinstance(determinations, Mapping):
        return "health response missing determinations object"
    return dict(determinations)


def check_determinations_freshness(
    health: Mapping[str, Any] | str | None, today: date, max_age_days: int,
) -> Check:
    """Production policy determinations bundle is loaded and within ``max_age_days`` (MODEL-676)."""
    if health is None:
        return Check(errors=("determinations health was not fetched",))
    if isinstance(health, str):
        return Check(
            errors=(f"determinations health could not be read: {health or 'not fetched'}",),
        )
    if not isinstance(health, Mapping):
        return Check(errors=("determinations health payload is not a mapping",))

    bound = health.get("bound")
    loaded = health.get("loaded")
    state = health.get("state")
    if bound is not True or loaded is not True or state != "loaded":
        return Check(
            measured=1,
            findings=(Finding(
                "determinations",
                f"determinations bundle is not loaded (state={_bounded(state)!r}, "
                f"bound={_bounded(bound)!r}, loaded={_bounded(loaded)!r})",
            ),),
        )

    raw_date = health.get("generated_on")
    if not isinstance(raw_date, str) or not ISO_DATE.fullmatch(raw_date):
        return Check(
            measured=1,
            findings=(Finding("determinations", "missing or invalid generated_on"),),
        )
    try:
        generated_date = date.fromisoformat(raw_date)
    except ValueError:
        return Check(
            measured=1,
            findings=(Finding("determinations", "missing or invalid generated_on"),),
        )

    age_days = (today - generated_date).days
    if age_days < -1:
        return Check(
            measured=1,
            findings=(Finding(
                "determinations",
                f"generated_on {generated_date.isoformat()} is in the future "
                f"({-age_days} days ahead of {today.isoformat()})",
            ),),
        )
    if age_days > max_age_days:
        return Check(
            measured=1,
            findings=(Finding(
                "determinations",
                f"generated_on {generated_date.isoformat()} is {age_days} days old "
                f"(limit: {max_age_days} days)",
            ),),
        )
    return Check(measured=1)


# ── reading the inputs ─────────────────────────────────────────────────────


#: ``gh`` with arguments and optional stdin, returning stdout; a failure raises.
Gh = Callable[..., str]


def gh_cli(args: Sequence[str], stdin: str | None = None) -> str:
    done = subprocess.run(["gh", *args], check=True, capture_output=True, text=True,
                          input=stdin)
    return done.stdout


def gh_with_token(token: str) -> Gh:
    """``gh`` authenticated with ``token`` instead of the ambient ``GH_TOKEN``."""

    def gh(args: Sequence[str], stdin: str | None = None) -> str:
        env = {**os.environ, "GH_TOKEN": token}
        done = subprocess.run(["gh", *args], check=True, capture_output=True, text=True,
                              input=stdin, env=env)
        return done.stdout

    return gh


def repo_clients(config: Config, gh: Gh = gh_cli,
                 environ: Mapping[str, str] = os.environ,
                 with_token: Callable[[str], Gh] = gh_with_token) -> dict[str, Gh | str]:
    """A ``gh`` per watched repository, or why there is none (its token is unset)."""
    out: dict[str, Gh | str] = {}
    for r in config.workflow_repos:
        if r.token_env is None:
            out[r.repo] = gh
        elif environ.get(r.token_env):
            out[r.repo] = with_token(environ[r.token_env])
        else:
            out[r.repo] = f"{r.token_env} is not set"
    return out


def fetch_runs(watched: Sequence[WatchedWorkflow], clients: Mapping[str, Gh | str]
               ) -> dict[str, Sequence[Mapping[str, Any]] | str]:
    """One REST call per enabled workflow: its ten newest runs on main.

    A failed call reads as ``UNREADABLE``. The ``gh`` stderr is dropped, not
    kept: it can name a private repository's workflows.
    """
    out: dict[str, Sequence[Mapping[str, Any]] | str] = {}
    for w in watched:
        if not w.enabled:
            continue
        gh = clients.get(w.repo, UNREADABLE)
        if isinstance(gh, str):
            out[w.key] = gh
            continue
        try:
            body = gh(["api", f"repos/{w.repo}/actions/workflows/{w.file}/runs"
                              "?branch=main&per_page=10&exclude_pull_requests=true"])
            out[w.key] = json.loads(body)["workflow_runs"]
        except (subprocess.CalledProcessError, ValueError, KeyError):
            out[w.key] = UNREADABLE
    return out


def fetch_refresh_prs(branches: Sequence[str], gh: Gh = gh_cli,
                      repo: str = REPO) -> dict[str, Sequence[Mapping[str, Any]] | str]:
    """One REST call per refresh branch: its five newest pull requests, any state."""
    owner = repo.split("/", 1)[0]
    out: dict[str, Sequence[Mapping[str, Any]] | str] = {}
    for branch in branches:
        try:
            body = gh(["api", f"repos/{repo}/pulls?state=all&head={owner}:{branch}"
                              "&sort=created&direction=desc&per_page=5"])
            out[branch] = json.loads(body)
        except (subprocess.CalledProcessError, ValueError):
            # MODEL-421: no raw gh stderr in the public report.
            out[branch] = "could not read pull requests"
    return out


def fetch_models_dev() -> tuple[dict | None, str | None]:
    from scripts import seed_models_dev as seeder

    try:
        return seeder.fetch_models_dev(), None
    except seeder.SourceError as exc:
        return None, str(exc)


@dataclass
class Inputs:
    """Everything ``measure`` reads, so a test can supply each one."""

    audit: Any
    premier: Mapping[str, Any]
    authored: Mapping[str, Sequence[str]]
    models_dev: tuple[Mapping[str, Any] | None, str | None]
    runs: Mapping[str, Sequence[Mapping[str, Any]] | str]
    models_dir: Path
    refresh_prs: Mapping[str, Sequence[Mapping[str, Any]] | str] = field(default_factory=dict)
    #: The workflows ``runs`` is keyed by, and what stopped any being listed.
    watched: Sequence[WatchedWorkflow] = ()
    watch_errors: Sequence[ListingError] = ()
    #: Private repository -> the result of the job that checked it.
    private_results: Mapping[str, str] = field(default_factory=dict)
    extra_findings: Mapping[str, Sequence[Finding]] = field(default_factory=dict)
    release_history: ReleaseHistory | None = None
    determinations_health: Mapping[str, Any] | str | None = None


def authored_facts(snapshot_inputs: Any) -> dict[str, list[str]]:
    """Subject -> the facets its records state, whatever their verification."""
    out: dict[str, list[str]] = defaultdict(list)
    for m in snapshot_inputs.models:
        out[str(m["id"])].extend(str(f["facet"]) for f in m.get("facts") or ())
    for o in snapshot_inputs.offerings:
        oid = f"{o['provider']}/{o['model']}/{o['region']}/{o['tier']}"
        out[oid].extend(str(f["facet"]) for f in o.get("facts") or ())
    return out


def read_workflow_health(root: Path, config: Config, *, gh: Gh = gh_cli,
                         dirs: Mapping[str, Path] | None = None,
                         environ: Mapping[str, str] = os.environ,
                         skip: str | None = None,
                         with_token: Callable[[str], Gh] = gh_with_token,
                         ) -> tuple[tuple[WatchedWorkflow, ...], tuple[ListingError, ...],
                                    dict[str, Sequence[Mapping[str, Any]] | str]]:
    """The watched workflows with their states, the errors listing them, and their runs.

    A workflow whose state is not ``active`` keeps its place in ``watched``
    (``WatchedWorkflow.enabled`` is false) so it can be listed as disabled; its
    runs are not read.
    """
    clients = repo_clients(config, gh, environ, with_token)
    watched, errors = discover_workflows(root, config, dirs, skip, clients)
    watched, state_errors = with_states(watched, clients)
    return watched, errors + state_errors, fetch_runs(watched, clients)


def read_repo(root: Path, as_of: date, *, gh: Gh = gh_cli,
              models_dev: tuple[dict | None, str | None] | None = None,
              workflow_dirs: Mapping[str, Path] | None = None,
              determinations_health: Mapping[str, Any] | str | None = None) -> Inputs:
    """Build the premier audit from the checkout and read the network inputs."""
    from decision.excluded import excluded_sources
    from decision.snapshot import audit_build, collect_repo, default_registry, load_premier

    premier_path = root / "premier" / "slice-1.yaml"
    snapshot_inputs = collect_repo(root)
    audit = audit_build(snapshot_inputs, registry=default_registry(),
                        premier=load_premier(premier_path), as_of=as_of,
                        guard=excluded_sources())
    config = load_config()
    # A repository whose check ran in its own job is read from that job's result.
    results = {r.repo: os.environ[r.result_env] for r in config.workflow_repos
               if r.result_env and r.result_env in os.environ}
    direct = replace(config, workflow_repos=tuple(r for r in config.workflow_repos
                                                  if r.repo not in results))
    watched, watch_errors, runs = read_workflow_health(root, direct, gh=gh, dirs=workflow_dirs)
    det_health = (
        determinations_health
        if determinations_health is not None
        else fetch_determinations_health(
            str(config.target("determinations-freshness").params["health_url"])
        )
    )
    return Inputs(
        audit=audit,
        premier=yaml.safe_load(premier_path.read_text(encoding="utf-8")),
        authored=authored_facts(snapshot_inputs),
        models_dev=models_dev if models_dev is not None else fetch_models_dev(),
        runs=runs,
        models_dir=root / "models",
        refresh_prs=fetch_refresh_prs(config.target("refresh-pr-merged").params["branches"], gh),
        watched=watched,
        watch_errors=watch_errors,
        private_results=results,
        determinations_health=det_health,
    )


# ── the report ─────────────────────────────────────────────────────────────


def measure(inputs: Inputs, config: Config, *, as_of: date, now: datetime,
            commit: str | None = None, run_url: str | None = None) -> Report:
    from decision.snapshot import load_built_snapshot

    audit = inputs.audit
    content = audit.snapshot.content
    index = load_built_snapshot(audit.snapshot)
    lineup = lineup_of(content, inputs.premier)
    evidence: dict[str, list[Any]] = defaultdict(list)
    lineup_models = set(lineup.models)
    for mid, row in index.corpus_evidence():
        if mid in lineup_models:
            evidence[mid].append(row)
    fact_records = content.get("fact_records") or {}
    record = index.record
    t = config.target

    new_cards, absent = check_new_model_cards(
        inputs.models_dev[0], inputs.models_dev[1], inputs.models_dir, as_of,
        int(t("new-model-cards").params["grace_days"]),
        int(t("new-model-cards").params["window_days"]))
    offerings = [o for os in lineup.offerings.values() for o in os]
    checks: dict[str, Check] = {
        "new-model-cards": new_cards,
        "lab-release-feeds": check_lab_feeds(lineup, absent),
        "lineup-domain-evidence": check_domain_evidence(
            lineup, evidence, content.get("benchmark_domains") or {}, config.domain_map),
        "live-reading-age": check_live_reading_age(
            lineup, evidence, record, as_of, int(t("live-reading-age").params["max_age_days"])),
        "thin-evidence": check_thin_evidence(
            lineup, evidence, int(t("thin-evidence").params["min_benchmarks"])),
        "unclassified-evidence": check_unclassified_evidence(
            audit.excluded, sum(1 for _ in index.corpus_evidence())),
        "lineup-facts-verified": check_facts_verified(
            lineup, inputs.authored, audit.rejected, audit.gaps),
        "offering-price-age": check_fact_age(
            offerings, fact_records, record, as_of,
            int(t("offering-price-age").params["max_age_days"]),
            lambda facet: facet.startswith(PRICE_PREFIX), "price"),
        "plan-age": check_plans(
            content.get("subscriptions") or [], fact_records, record, audit.rejected, as_of,
            int(t("plan-age").params["max_age_days"])),
        "premier-speed-age": check_speed(
            lineup, fact_records, record, audit.rejected, as_of,
            int(t("premier-speed-age").params["max_age_days"])),
        # Public: a private repository's workflows appear only as counts.
        "workflow-health": check_workflows(inputs.runs, inputs.watched, now,
                                           inputs.watch_errors, config.private_repos,
                                           inputs.private_results),
        "refresh-pr-merged": check_refresh_prs(
            inputs.refresh_prs, t("refresh-pr-merged").params["branches"], now,
            float(t("refresh-pr-merged").params["max_open_days"])),
        "determinations-freshness": check_determinations_freshness(
            inputs.determinations_health, as_of,
            int(t("determinations-freshness").params["max_age_days"])),
    }
    releases = release_report(
        inputs.release_history or ReleaseHistory(errors=("release history was not supplied",)),
        config, now=now)
    checks.update({r.target: Check(r.measured, r.findings, r.errors) for r in releases.results})
    missing = {x.id for x in config.targets} ^ set(checks)
    if missing:
        raise ValueError(f"targets and checks disagree: {sorted(missing)}")
    results = []
    for target in config.targets:
        check = checks[target.id]
        staged = tuple(inputs.extra_findings.get(target.id, ()))
        if staged:
            check = Check(check.measured or len(staged), check.findings + staged, check.errors)
        results.append(settle(target, check))
    return Report(as_of=as_of, generated_at=now, commit=commit,
                  snapshot_id=audit.snapshot.snapshot_id, results=tuple(results),
                  run_url=run_url, release_coverage=releases.release_coverage)


def report_from_json(data: Mapping[str, Any]) -> Report:
    """Read back ``Report.to_json``, for the alert step."""
    return Report(
        as_of=date.fromisoformat(data["as_of"]),
        generated_at=datetime.fromisoformat(data["generated_at"]),
        commit=data.get("commit"),
        snapshot_id=data.get("snapshot_id"),
        run_url=data.get("run_url"),
        release_coverage=data.get("release_coverage"),
        results=tuple(
            Result(t["id"], t["title"], t["status"], int(t["measured"]),
                   tuple(Finding(f["subject"], f["detail"]) for f in t["findings"]),
                   tuple(t["errors"]))
            for t in data["targets"]
        ),
    )


def now_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)
