#!/usr/bin/env python3
"""Refresh evidence from registered live boards (MODEL-124 and MODEL-113).

The weekly premier-set refresh updates existing evidence rows. In latest
mode, every catalogue card with a row on a collected Arena board is refreshed
with that board. A board is written whole or left whole. ``ARENA_ROWS_PER_RUN``
counts rewritten rows and stops before the next board would pass it. A release-signal
run may also add evidence to an explicitly selected existing card when one
registered board row matches exactly and the board has an unambiguous metadata
template. The refresh never adds a card or changes identity or licence facts.
The Arena revision is one setting. An explicit ``arena_latest`` argument
wins. Otherwise ``MODELSPEC_ARENA_REVISION`` is ``pinned`` when unset or
empty, or ``latest``. Any other value is an error that names the variable.
``--arena-latest`` requests ``latest``.
Board readers produce one retained projection per board observation. New,
changed and confirmed evidence passes through the normal two-key verification
queue.
"""

from __future__ import annotations


import argparse
import copy
import io
import json
import math
import os
import re
import tempfile
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from decision.credit import credit_for
from decision.excluded import excluded_sources
from decision.log_segments import rotated_log_of
from decision.model import (
    SourceRef,
    TargetRef,
    VerificationActor,
    evidence_verification_value,
)
from decision import verify
from decision.sources import CopyStore, fingerprint_bytes, load_sources, require_source_url
from decision.units import UNITS, unit_id
from decision.verify import (
    Claim,
    Diff,
    Queue,
    StoredRegions,
    VerificationLog,
    deterministic_extractors,
    numbers_agree,
    parse_quantity,
    split_model_cell,
    structured_name_effort,
    verify as verify_one,
)
from decision.verify import (
    run as verify_claims,
)
from scripts import model_160_evidence as readers
from scripts.observation_dates import observation_metadata_date
from scripts.evidence_reread import load_terms as _load_register
from scripts.model_143_evidence import evidence_id, evidence_key, measured_by


from scripts.refresh_leaderboards_lib import models as _mod_models
from scripts.refresh_leaderboards_lib import constants as _mod_constants
from scripts.refresh_leaderboards_lib import helpers as _mod_helpers
from scripts.refresh_leaderboards_lib import matching as _mod_matching
from scripts.refresh_leaderboards_lib import retelling as _mod_retelling
from scripts.refresh_leaderboards_lib import guard_effort as _mod_guard_effort
from scripts.refresh_leaderboards_lib import ruling as _mod_ruling
from scripts.refresh_leaderboards_lib import evidence_rows as _mod_evidence_rows
from scripts.refresh_leaderboards_lib import planning as _mod_planning
from scripts.refresh_leaderboards_lib import arena as _mod_arena
from scripts.refresh_leaderboards_lib import first_rows as _mod_first_rows
from scripts.refresh_leaderboards_lib import pr_body as _mod_pr_body
from scripts.refresh_leaderboards_lib import report as _mod_report
from scripts.refresh_leaderboards_lib import transport as _mod_transport
from scripts.refresh_leaderboards_lib import guard as _mod_guard
from scripts.refresh_leaderboards_lib.adapters import tbench as _mod_adapters_tbench
from scripts.refresh_leaderboards_lib.adapters import web as _mod_adapters_web
from scripts.refresh_leaderboards_lib import runner as _mod_runner
from scripts.refresh_leaderboards_lib import _facade as _mod_facade
from scripts.refresh_leaderboards_lib.adapters import arena as _mod_adapter_arena
from scripts.refresh_leaderboards_lib.adapters import boards as _mod_adapter_boards

from scripts.refresh_leaderboards_lib.adapters.tbench import (
    _project_tbench,
)
from scripts.refresh_leaderboards_lib.adapters.web import (
    _project_finbenchmark,
    _project_osworld,
    _project_scale_hle,
)
from scripts.refresh_leaderboards_lib.constants import (
    DEEPSWE_CARD_URL,
    FINBENCH_URL,
    HLE_URL,
    TBENCH_NAME,
    TBENCH_ROW,
    TBENCH_TITLE,
    TBENCH_URL,
)
from scripts.refresh_leaderboards_lib.models import (
    COLLECTOR,
    FIRST_ROW_LABEL,
    FIRST_ROW_MERGE_CLASS,
    FIRST_ROWS_PER_RUN,
    USER_AGENT,
    BoardReading,
    RowFailure,
    require_allowed_source,
)
from scripts.refresh_leaderboards_lib.report import (
    render_report,
    write_audit,
    write_report_json,
)
from scripts.refresh_leaderboards_lib.runner import run
from scripts.refresh_leaderboards_lib.transport import (
    SCALE_PRO_FINAL,
    RedirectedRead,
    TermsStore,
    _held_back,
    _reading_from_projection,
    _reason,
    accept_arena_cdn,
    accept_scale_pro_final,
    read_in_memory,
)

#: Rendered text-projection sources previously written by ``collect_readings`` whose
#: live collection is now retired (MODEL-423 / MODEL-493-F). Kept as a top-level
#: binding so ``registry/derived-copies.json`` retains machine-checked provenance
#: for historical derived copies without re-enabling live fetches.
RETIRED_DERIVED_SOURCES: tuple[str, ...] = ("model-160-frontiercode",)


def choose_arena_revision(latest: bool) -> readers.ArenaRevision:
    """The pinned Arena revision, unless ``latest`` asks the dataset API.

    A failed lookup keeps the pin. The returned fallback text is the report line.
    """
    if not latest:
        return readers.ArenaRevision(sha=readers.ARENA_REVISION)
    chosen = readers.resolve_arena_revision(_fetch)
    if not readers.valid_arena_revision(chosen.sha):
        return readers.ArenaRevision(
            sha=readers.ARENA_REVISION,
            fallback=chosen.fallback or "resolved sha failed validation",
        )
    return chosen


def _fetch_arena(url: str) -> bytes:
    """The one read that declares the Arena exception."""
    return _fetch(url, accept_final=accept_arena_cdn)


def _fetch_scale_pro(url: str) -> bytes:
    """The one read that declares the Scale SWE-bench Pro exception."""
    return _fetch(url, accept_final=accept_scale_pro_final)



def _fetch_board(url: str, terms: Mapping[str, str], *, scale_pro: bool = False) -> bytes:
    """Read a board: in memory for a held-back host (S7), through ``_fetch`` otherwise.

    ``_fetch`` goes through ``open_retained_source``, which refuses every such host, so a
    held-back board never reaches it. Scale Pro's one declared redirect is read at its
    declared final address directly, still with redirects off.
    """
    if not _held_back(url, terms):
        return _fetch_scale_pro(url) if scale_pro else _fetch(url)
    return read_in_memory(SCALE_PRO_FINAL if scale_pro and url == readers.SCALE_URL else url, terms)


def _fetch(url: str, *, accept_final: Callable[[str, str], bool] | None = None) -> bytes:
    """Read a live board. The read must end on the address it asked for.

    ``accept_final(requested, final)`` is the only way to declare another final
    address; there are two, ``accept_arena_cdn`` and ``accept_scale_pro_final``.
    A cite-only address or hop is refused first, by ``open_retained_source``.
    """
    from decision.retention import open_retained_source

    require_allowed_source(url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with open_retained_source(request, timeout=180) as response:
        final = response.geturl()
        if final != url and not (accept_final is not None and accept_final(url, final)):
            raise RedirectedRead(url, final)
        return response.read()



def collect_readings(observed_at: str, store: CopyStore, tau_urls: Iterable[str],
                     arena_revision: str | None = None, *,
                     arena_complete: bool = False,
                     skip_arena: bool = False,
                     terms: Mapping[str, str] | None = None,
                     ) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch every terms-compatible live board used by the premier snapshot.

    ``arena_revision`` selects the Arena dataset commit. An absent or invalid
    value keeps the pinned revision. The value is checked again before any URL
    is built. ``arena_complete`` requires every Arena config at that revision.
    When one of those fetches fails or the config is missing, this run writes
    no Arena rows and one failure names the gap. It does not read the pin
    instead. ``skip_arena`` writes no Arena rows; the caller reports why.
    Pinned mode still writes each config it could read.
    """
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    if terms and not isinstance(store, TermsStore):
        store = TermsStore(store.root, terms)
    terms = terms or {}

    def fetch(url: str, scale_pro: bool = False) -> bytes:
        return _fetch_board(url, terms, scale_pro=scale_pro)

    revision = arena_revision or readers.ARENA_REVISION
    if not readers.valid_arena_revision(revision):
        revision = readers.ARENA_REVISION

    def collect(key: str, source_id: str, benchmarks: Iterable[str], source_url: str,
                fetch_url: str, projector: Callable[..., bytes], value_field: str,
                *, fraction: bool = False, card_urls: Iterable[str] = (),
                read: Callable[[str], bytes] | None = None,
                row_template: Mapping[str, str] | None = None,
                effort_basis: str | None = None) -> None:
        try:
            require_allowed_source(fetch_url, benchmarks)
            from scripts.evidence_reread import host_class

            if read is None and host_class(fetch_url, terms or {}) in ("cite-only", "forbids"):
                raw = read_in_memory(fetch_url, terms or {})
                raw_ref = fingerprint_bytes(raw)
                projected = projector(raw, url=source_url, page_ref=f"{raw_ref} {fetch_url}",
                                      observed_at=observed_at)
                readings.append(_reading_from_projection(
                    key=key, source_id=source_id, benchmarks=benchmarks, source_url=source_url,
                    projected=projected, observed_at=observed_at, value_field=value_field,
                    store=store, fraction=fraction, card_urls=card_urls or (source_url,),
                    row_template=row_template, effort_basis=effort_basis,
                    page_ref=raw_ref, cite_only=True,
                ))
                return
            raw = (read or fetch)(fetch_url)
            raw_ref = store.put(raw, source_url=fetch_url)
            projected = projector(raw, url=source_url, page_ref=f"{raw_ref} {fetch_url}",
                                  observed_at=observed_at)
            readings.append(_reading_from_projection(
                key=key, source_id=source_id, benchmarks=benchmarks, source_url=source_url,
                projected=projected, observed_at=observed_at, value_field=value_field,
                store=store, fraction=fraction, card_urls=card_urls or (source_url,),
                row_template=row_template, effort_basis=effort_basis, raw_ref=raw_ref,
            ))
        except Exception as exc:  # one failed board must not hide all other board results
            failures.append(RowFailure("*", ",".join(sorted(benchmarks)), source_url,
                                       _reason(exc)))

    if not skip_arena:
        arena_readings, arena_failures = _mod_adapter_arena.collect_arena_readings(
            observed_at=observed_at, store=store, revision=revision,
            arena_complete=arena_complete, fetch_arena_fn=_fetch_arena,
        )
        readings.extend(arena_readings)
        failures.extend(arena_failures)

    epoch_readings, epoch_failures = _mod_adapter_boards.collect_epoch_readings(
        observed_at=observed_at, store=store, fetch=fetch,
    )
    readings.extend(epoch_readings)
    failures.extend(epoch_failures)

    failures.extend(_mod_adapter_boards.collect_matharena_readings(
        store=store, fetch=fetch, collect=collect,
    ))

    metr_readings, metr_failures = _mod_adapter_boards.collect_metr_readings(
        observed_at=observed_at, store=store, fetch=fetch,
    )
    readings.extend(metr_readings)
    failures.extend(metr_failures)

    mteb_readings, mteb_failures = _mod_adapter_boards.collect_mteb_readings(
        observed_at=observed_at, store=store, fetch=fetch,
    )
    readings.extend(mteb_readings)
    failures.extend(mteb_failures)

    # Terminal-Bench 4.1 is its own benchmark, read at the address that serves it. The
    # 4.0 declaration is retired: its address redirects here and its rows are marked
    # not_published_since. The board-name check is what fails if this page changes
    # version (MODEL-493-F); never re-point this id at another version.
    collect("terminal-bench-4-1", "model-493-evidence-terminal-bench-4-1-json",
            ("terminal_bench_v4_1",), TBENCH_URL, TBENCH_URL,
            lambda body, **kw: _project_tbench(
                body.decode(), expected_name=TBENCH_NAME, expected_title=TBENCH_TITLE, **kw),
            "accuracy", card_urls=(TBENCH_URL,),
            row_template=TBENCH_ROW, effort_basis="terminal_bench_v4_0")

    # FrontierCode 1.1 is retired: Cognition replaced https://cognition.com/frontiercode
    # with FrontierCode 2.0 and removed data.json (HTTP 404, 2026-12-14). Existing
    # frontiercode_v1_1 rows are marked not_published_since; never re-point this id at
    # v2.0 (MODEL-493-F).
    osworld_data = "https://osworld-v2.xlang.ai/static/data/leaderboard/official-results.json?v=leaderboard-v21-v1"
    collect("osworld", "model-160-osworld", ("osworld_2",), readers.OSWORLD_URL,
            osworld_data, _project_osworld, "binary_reward",
            card_urls=(readers.OSWORLD_URL,))

    collect("deepswe", "model-160-deepswe-v1-1", ("deepswe_v1_1",),
            readers.DEEPSWE_URL, readers.DEEPSWE_URL,
            lambda body, **kw: readers.project_deepswe(body, read_date=observed_at,
                                                        **{k: v for k, v in kw.items()
                                                           if k != "observed_at"}),
            "pass_at_1", fraction=True, card_urls=(DEEPSWE_CARD_URL,))

    # The remaining MODEL-160 boards already have plain-HTTP projectors.
    collect("scale-pro", "model-160-scale-swe-bench-pro-public", ("swe_bench_pro",),
            readers.SCALE_URL, readers.SCALE_URL,
            lambda body, **kw: readers.project_scale(body.decode(), read_date=observed_at,
                                                      **{k: v for k, v in kw.items()
                                                         if k != "observed_at"}),
            "resolve_rate", card_urls=(readers.SCALE_URL, "https://labs.scale.com/leaderboard/swe_bench_pro"),
            read=lambda url: fetch(url, scale_pro=True))
    collect("scale-hle", "model-143-evidence-scale-hle-json", ("hle",), HLE_URL,
            HLE_URL, lambda body, **kw: _project_scale_hle(body.decode(), **kw), "accuracy")
    collect("cursorbench", "model-160-cursorbench", ("cursorbench_4",), readers.CURSOR_URL,
            readers.CURSOR_URL,
            lambda body, **kw: readers.project_cursorbench(body.decode(), read_date=observed_at,
                                                            **{k: v for k, v in kw.items()
                                                               if k != "observed_at"}),
            "accuracy")
    # MIT-licensed repository; the site asks only to be cited (checked 2026-09-29).
    collect("finbenchmark", "model-192-finance-benchmark-v2", ("finance_benchmark_v2",),
            FINBENCH_URL, FINBENCH_URL,
            lambda body, **kw: _project_finbenchmark(body.decode(), **kw), "pass_at_1")

    swebench_readings, swebench_failures = _mod_adapter_boards.collect_swebench_readings(
        observed_at=observed_at, store=store, fetch=fetch,
    )
    readings.extend(swebench_readings)
    failures.extend(swebench_failures)

    vending_readings, vending_failures = _mod_adapter_boards.collect_vending_readings(
        observed_at=observed_at, store=store, fetch=fetch,
    )
    readings.extend(vending_readings)
    failures.extend(vending_failures)

    for tau_url in sorted(tau_urls):
        slug = re.search(r"/submissions/([^/]+)/", tau_url).group(1)
        collect(f"tau:{slug}", f"model-160-tau-bench-{slug.replace('_', '-')}",
                ("tau3_banking",), tau_url, tau_url,
                lambda body, **kw: readers.project_tau(body, read_date=observed_at,
                                                        **{k: v for k, v in kw.items()
                                                           if k != "observed_at"}),
                "pass_1")
    return readings, failures


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--observed-at", default=datetime.now(UTC).date().isoformat())
    parser.add_argument("--audit-json", type=Path)
    parser.add_argument("--report-json", type=Path)
    parser.add_argument(
        "--arena-latest",
        action="store_true",
        help="Read Arena at the current Hugging Face dataset revision. "
             "A failure keeps the pinned revision and says so in the report.",
    )
    parser.add_argument(
        "--first-rows",
        action="store_true",
        help="Also file first rows on the Arena boards for active cards with no row there "
             f"(MODEL-478), at most {FIRST_ROWS_PER_RUN}. The report's merge class is then "
             f"{FIRST_ROW_MERGE_CLASS} and its label {FIRST_ROW_LABEL}; "
             "the guard needs first_rows=True.",
    )
    args = parser.parse_args(argv)
    # The network collector is wired below; keeping the CLI here makes the pure
    # planning and diff guard independently testable.
    report = run(observed_at=args.observed_at, dry_run=args.dry_run,
                 arena_latest=True if args.arena_latest else None,
                 first_rows=args.first_rows,
                 # The weekly job files its first rows as itself (the guard checks it).
                 collector=COLLECTOR if args.first_rows else None)
    print(render_report(report))
    if args.audit_json:
        write_audit(args.audit_json, report.changes)
    if args.report_json:
        write_report_json(args.report_json, report)


_SUBMODULES = (
    _mod_models,
    _mod_constants,
    _mod_helpers,
    _mod_matching,
    _mod_retelling,
    _mod_guard_effort,
    _mod_ruling,
    _mod_evidence_rows,
    _mod_planning,
    _mod_arena,
    _mod_first_rows,
    _mod_pr_body,
    _mod_report,
    _mod_transport,
    _mod_guard,
    _mod_adapters_tbench,
    _mod_adapters_web,
    _mod_runner,
    _mod_adapter_arena,
    _mod_adapter_boards,
)

_mod_facade.install_facade(
    __name__,
    _SUBMODULES,
    bind_back={
        "choose_arena_revision": (_mod_runner,),
        "collect_readings": (_mod_runner,),
    },
)

if __name__ == "__main__":
    main()
