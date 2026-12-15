"""Multi-benchmark board adapters (Epoch, MathArena, METR, MTEB, SWE-bench, Vending)."""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable

from decision.sources import CopyStore
from scripts import model_160_evidence as readers

from ..constants import MATHARENA_BOARDS
from ..models import MTEB_BOARDS, MTEB_ROW, BoardReading, RowFailure
from ..transport import _reading_from_projection, _reason


def collect_epoch_readings(
    *, observed_at: str, store: CopyStore, fetch: Callable[..., bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch Epoch's single CC BY 4.0 zip archive and project its four CSV boards."""
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    try:
        archive_url = readers.EPOCH_ZIP
        raw = fetch(archive_url)
        raw_ref = store.put(raw, source_url=archive_url)
        epoch = {
            "frontiermath_tiers_1_3_v2": (
                "frontiermath_tiers_1_3_v2.csv",
                "model-143-evidence-epoch-frontiermath-tiers-1-3-v2-csv",
                "https://epoch.ai/frontiermath",
            ),
            "gpqa_diamond": (
                "gpqa_diamond.csv",
                "model-143-evidence-epoch-gpqa-diamond-csv",
                "https://epoch.ai/benchmarks/gpqa-diamond",
            ),
            "swe_bench_verified": (
                "swe_bench_verified.csv",
                "model-160-epoch-swe-bench-verified-csv",
                "https://epoch.ai/benchmarks/swe-bench-verified",
            ),
            "simpleqa_verified": (
                "simpleqa_verified.csv",
                "model-160-epoch-simpleqa-verified-csv",
                "https://epoch.ai/benchmarks/simpleqa-verified",
            ),
        }
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for benchmark, (name, source_id, page_url) in epoch.items():
                projected = readers.project_epoch(
                    archive.read(name).decode(), url=page_url,
                    page_ref=f"{raw_ref} {archive_url}#{name}", read_date=observed_at,
                )
                readings.append(_reading_from_projection(
                    key=f"epoch:{benchmark}", source_id=source_id, benchmarks=(benchmark,),
                    source_url=page_url, projected=projected, observed_at=observed_at,
                    value_field="mean_score", fraction=True, store=store, raw_ref=raw_ref,
                    card_urls=(page_url,),
                ))
    except Exception as exc:
        failures.append(RowFailure("*", "epoch", readers.EPOCH_ZIP, _reason(exc)))
    return readings, failures


def collect_matharena_readings(
    *, store: CopyStore, fetch: Callable[..., bytes], collect: Callable[..., None],
) -> list[RowFailure]:
    """Fetch the MathArena index and collect each registered competition."""
    matharena = {
        "matharena": ("model-160-matharena-aime-2026", "aime_2026", readers.MATHARENA_URL),
        **{f"matharena:{benchmark}": (source_id, benchmark, url)
           for benchmark, (source_id, url) in MATHARENA_BOARDS.items()},
    }
    try:
        index = fetch(readers.MATHARENA_INDEX)
        index_ref = store.put(index, source_url=readers.MATHARENA_INDEX)
    except Exception as exc:
        return [RowFailure("*", "matharena", readers.MATHARENA_INDEX, _reason(exc))]

    for key, (source_id, benchmark, url) in matharena.items():
        def project(body: bytes, *, url: str, page_ref: str, observed_at: str,
                    competition: str = url.rsplit("/", 1)[1]) -> bytes:
            return readers.project_matharena(
                body, url=url, read_date=observed_at,
                page_ref=f"{page_ref}; index {index_ref} {readers.MATHARENA_INDEX}",
                deprecated=readers.matharena_deprecated(index.decode(), competition))
        collect(key, source_id, (benchmark,), url, url, project, "accuracy")
    return []


def collect_metr_readings(
    *, observed_at: str, store: CopyStore, fetch: Callable[..., bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch and project METR Time Horizon p50 and p80 readings."""
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    try:
        raw = fetch(readers.METR_URL)
        raw_ref = store.put(raw, source_url=readers.METR_URL)
        projected = readers.project_metr(raw, url=readers.METR_URL, page_ref=raw_ref,
                                         read_date=observed_at)
        for benchmark, label in (("metr_time_horizon_50", "p50_horizon_length"),
                                 ("metr_time_horizon_80", "p80_horizon_length")):
            readings.append(_reading_from_projection(
                key=f"metr:{benchmark}", source_id="model-160-metr-time-horizon-1-1",
                benchmarks=(benchmark,), source_url=readers.METR_URL,
                projected=projected, observed_at=observed_at, value_field=label,
                store=store, raw_ref=raw_ref, card_urls=(readers.METR_URL,),
            ))
    except Exception as exc:
        failures.append(RowFailure("*", "metr", readers.METR_URL, _reason(exc)))
    return readings, failures


def collect_mteb_readings(
    *, observed_at: str, store: CopyStore, fetch: Callable[..., bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch and project every registered MTEB board."""
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    for key, url, source_id, columns, unit in MTEB_BOARDS:
        try:
            raw = fetch(url)
            raw_ref = store.put(raw, source_url=url)
            projected = readers.project_mteb(raw, url=url, page_ref=raw_ref,
                                             read_date=observed_at)
            for benchmark, label in columns.items():
                readings.append(_reading_from_projection(
                    key=f"mteb:{benchmark}", source_id=source_id,
                    benchmarks=(benchmark,), source_url=url, projected=projected,
                    observed_at=observed_at, value_field=label, fraction=True,
                    store=store, raw_ref=raw_ref, card_urls=(url,),
                    row_template={**MTEB_ROW, "unit": unit},
                ))
        except Exception as exc:
            failures.append(RowFailure("*", f"mteb:{key}", url, _reason(exc)))
    return readings, failures


def collect_swebench_readings(
    *, observed_at: str, store: CopyStore, fetch: Callable[..., bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Fetch and project the Verified and Multilingual SWE-bench boards."""
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    try:
        raw = fetch(readers.SWEBENCH_URL)
        raw_ref = store.put(raw, source_url=readers.SWEBENCH_URL)
        for board_name, benchmark in (("Verified", "swe_bench_verified"),
                                      ("Multilingual", "swe_bench_multilingual")):
            projected = readers.project_swebench(raw.decode(), board_name,
                                                 url=readers.SWEBENCH_URL,
                                                 page_ref=raw_ref, read_date=observed_at)
            readings.append(_reading_from_projection(
                key=f"swebench:{benchmark}", source_id="model-160-swebench-leaderboard",
                benchmarks=(benchmark,), source_url=readers.SWEBENCH_URL,
                projected=projected, observed_at=observed_at, value_field="resolve_rate",
                store=store, raw_ref=raw_ref, card_urls=(readers.SWEBENCH_URL,),
            ))
    except Exception as exc:
        failures.append(RowFailure("*", "swebench", readers.SWEBENCH_URL, _reason(exc)))
    return readings, failures


def collect_vending_readings(
    *, observed_at: str, store: CopyStore, fetch: Callable[..., bytes],
) -> tuple[list[BoardReading], list[RowFailure]]:
    """Locate and project the Vending-Bench 2 JS data chunk."""
    readings: list[BoardReading] = []
    failures: list[RowFailure] = []
    try:
        page = fetch(readers.VENDING_URL).decode()
        for chunk_path in sorted(set(re.findall(r"/_app/immutable/[\w./-]+\.js", page))):
            chunk_url = "https://andonlabs.com" + chunk_path
            raw = fetch(chunk_url)
            if readers.vending_marker(raw) is None:
                continue
            raw_ref = store.put(raw, source_url=chunk_url)
            projected = readers.project_vending(raw.decode(), url=readers.VENDING_URL,
                                                page_ref=f"{raw_ref} {chunk_url}",
                                                read_date=observed_at)
            readings.append(_reading_from_projection(
                key="vending", source_id="model-160-vending-bench-2",
                benchmarks=("vending_bench_2",), source_url=readers.VENDING_URL,
                projected=projected, observed_at=observed_at, value_field="money_balance",
                store=store, raw_ref=raw_ref, card_urls=(readers.VENDING_URL,),
            ))
            break
        else:
            raise ValueError("Vending-Bench data chunk not found")
    except Exception as exc:
        failures.append(RowFailure("*", "vending_bench_2", readers.VENDING_URL, _reason(exc)))
    return readings, failures
