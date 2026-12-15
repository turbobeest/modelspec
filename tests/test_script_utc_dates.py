"""MODEL-666: Production scripts stamp UTC calendar dates regardless of local TZ."""

from __future__ import annotations

import ast
import datetime as real_datetime
import os
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

from release_signals import attribution as release_signals_attribution  # noqa: E402
from scripts import attribution, card_confirmed_leaderboard_gaps, seed_models_dev  # noqa: E402

# Non-current historical instant so a drifted monkeypatch can never accidentally
# match wall-clock UTC today: 2024-07-04T02:00:00Z is 2024-07-03 22:00:00 EDT in
# America/New_York (local date = 2024-07-03, UTC date = 2024-07-04).
FIXED_UTC_INSTANT = real_datetime.datetime(
    2024, 7, 4, 2, 0, 0, tzinfo=real_datetime.timezone.utc
)
EXPECTED_UTC_DATE = "2024-07-04"
EXPECTED_NY_LOCAL_DATE = "2024-07-03"


def _make_fixed_datetime_cls(instant_utc: real_datetime.datetime) -> type[real_datetime.datetime]:
    class _FixedDateTime(real_datetime.datetime):
        @classmethod
        def now(cls, tz: real_datetime.tzinfo | None = None) -> real_datetime.datetime:
            if tz is None:
                return instant_utc.astimezone().replace(tzinfo=None)
            return instant_utc.astimezone(tz)

    return _FixedDateTime


@pytest.fixture
def ny_timezone_at_utc_rollover(monkeypatch: pytest.MonkeyPatch):
    """Set TZ=America/New_York and freeze datetime.now at 2024-07-04T02:00:00Z."""
    prev_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    if hasattr(time, "tzset"):
        time.tzset()

    fixed_dt = _make_fixed_datetime_cls(FIXED_UTC_INSTANT)
    monkeypatch.setattr(release_signals_attribution, "datetime", fixed_dt)
    monkeypatch.setattr(attribution, "datetime", fixed_dt)
    monkeypatch.setattr(seed_models_dev, "datetime", fixed_dt)
    monkeypatch.setattr(card_confirmed_leaderboard_gaps, "datetime", fixed_dt)

    try:
        # Sanity check: local date in America/New_York genuinely differs from UTC date.
        assert fixed_dt.now().date().isoformat() == EXPECTED_NY_LOCAL_DATE
        assert fixed_dt.now(real_datetime.timezone.utc).date().isoformat() == EXPECTED_UTC_DATE
        yield fixed_dt
    finally:
        if prev_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = prev_tz
        if hasattr(time, "tzset"):
            time.tzset()


def test_all_three_script_date_helpers_return_utc_date_under_ny_tz(
    ny_timezone_at_utc_rollover: Any,
) -> None:
    assert attribution.utc_today().isoformat() == EXPECTED_UTC_DATE
    assert seed_models_dev.utc_today().isoformat() == EXPECTED_UTC_DATE
    assert card_confirmed_leaderboard_gaps.utc_today().isoformat() == EXPECTED_UTC_DATE


def test_seed_models_dev_stamps_utc_dates_under_ny_tz(
    ny_timezone_at_utc_rollover: Any,
) -> None:
    card = seed_models_dev.build_model_card(
        {
            "id": "utc-check-model",
            "name": "UTC Check Model",
            "release_date": "2026-12-01",
            "modalities": {"input": ["text"], "output": ["text"]},
        },
        "openai",
        seed_models_dev.PROVIDER_MAP["openai"],
    )
    assert card.card_created == EXPECTED_UTC_DATE
    assert card.card_updated == EXPECTED_UTC_DATE


def test_card_confirmed_leaderboard_gaps_stamps_utc_dates_under_ny_tz(
    ny_timezone_at_utc_rollover: Any,
) -> None:
    spec = (
        "example-org/utc-gap-model",
        "example-org/utc-gap-model",
        "UTC Gap Model",
        "example-org",
        "Example Org",
        "utc-gap",
        "US",
        "private",
    )
    hf_meta = {
        "createdAt": "2026-12-01T00:00:00.000Z",
        "lastModified": "2026-12-02T00:00:00.000Z",
        "pipeline_tag": "text-generation",
        "tags": ["transformers"],
        "library_name": "transformers",
        "cardData": {"license": "apache-2.0"},
        "downloads": 100,
        "likes": 5,
    }
    card = card_confirmed_leaderboard_gaps.build_card(spec, hf_meta, None)
    assert card.card_created == EXPECTED_UTC_DATE
    assert card.card_updated == EXPECTED_UTC_DATE
    assert card.sources.last_scraped_huggingface == EXPECTED_UTC_DATE


def test_attribution_ledger_rows_stamp_utc_dates_under_ny_tz(
    ny_timezone_at_utc_rollover: Any, tmp_path: Path
) -> None:
    import dataclasses
    import json

    class StubJev:
        model = "jev-stub"

        def evaluate(self, state: dict, questions: dict) -> dict:
            return {
                "answers": {
                    attribution.CREATOR_Q: {
                        "choice": attribution.CANNOT_ESTABLISH,
                        "probabilities": {attribution.CANNOT_ESTABLISH: 0.7, "acme": 0.3},
                        "confidence": 0.4,
                    },
                    attribution.RESELLER_Q: {"noul": 0.2},
                },
                "usage": {"input_tokens": 10},
            }

    class StubEscalator:
        model = "llm-stub"

        def evaluate(self, state: dict, questions: dict) -> dict:
            return {
                "answers": {
                    attribution.CREATOR_Q: {
                        "choice": "acme",
                        "probabilities": {"acme": 1.0},
                        "confidence": 0.0,
                    },
                    attribution.RESELLER_Q: {"noul": 0.1},
                },
                "usage": {"input_tokens": 12, "output_tokens": 5},
            }

    base_cfg = attribution.load_config()
    cfg = dataclasses.replace(
        base_cfg,
        escalation=dataclasses.replace(
            base_cfg.escalation,
            enabled=True,
            model="llm-stub",
            max_escalations_per_run=5,
        ),
    )
    registry = {
        "acme": attribution.Org(slug="acme", display="Acme Labs", country="US"),
        "host": attribution.Org(slug="host", display="Host Cloud", country="US"),
    }
    ledger = attribution.Ledger(tmp_path / "judgments.jsonl")
    attributor = attribution.Attributor(
        api_data={},
        registry=registry,
        page_orgs={},
        judge=StubJev(),
        config=cfg,
        ledger=ledger,
        escalator=StubEscalator(),
    )
    listing = attribution.Listing(
        platform="openrouter",
        platform_name="OpenRouter",
        listed_id="host/acme-model-1",
        name="Acme Model 1",
        family="acme",
    )
    ev = attribution.Evidence(
        listing=listing,
        bare_id="acme-model-1",
        vendor="host",
        own_prefix=None,
        own_prefix_org=None,
        elsewhere=[],
        prefix_orgs={},
        unregistered_prefixes=[],
        named_orgs={"acme"},
        first_party_orgs=set(),
        candidates=["acme", "host"],
    )

    attributor.decide(ev)

    rows = [
        line
        for line in (tmp_path / "judgments.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 2  # Jev row + escalated LLM row
    parsed = [json.loads(r) for r in rows]
    assert [r["arm"] for r in parsed] == [attribution.ARM_JEV, attribution.ARM_LLM]
    assert all(r["date"] == EXPECTED_UTC_DATE for r in parsed)


@pytest.mark.parametrize(
    "script_rel",
    [
        "release_signals/attribution.py",
        "scripts/attribution.py",
        "scripts/seed_models_dev.py",
        "scripts/card_confirmed_leaderboard_gaps.py",
    ],
)
def test_target_scripts_contain_no_local_date_today_or_naive_datetime_now(
    script_rel: str,
) -> None:
    path = REPO_ROOT / script_rel
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "today" and isinstance(node.func.value, ast.Name) and node.func.value.id == "date":
                offenders.append(f"{script_rel}:{node.lineno} date.today()")
            if (
                node.func.attr == "now"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "datetime"
                and not node.args
                and not any(kw.arg == "tz" for kw in node.keywords)
            ):
                offenders.append(f"{script_rel}:{node.lineno} naive datetime.now()")
    assert offenders == [], f"local-time date calls remain: {offenders}"
