"""Dated data claims carry the data image's date, never the build day (MODEL-615)."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from pipeline import coverage, landing
from pipeline.build import use_case_image_date

ROOT = Path(__file__).resolve().parents[1]
#: A build instant that can never be the image date, so any leak is visible.
BUILT_AT = "2099-01-02T03:04:05+00:00"
BUILD_DAY = BUILT_AT[:10]


@pytest.fixture(scope="module")
def image_day() -> str:
    return use_case_image_date(ROOT).isoformat()


@pytest.fixture(scope="module")
def page(image_day: str) -> str:
    data = landing.build_data(str(ROOT), use_case_image_date(ROOT))
    return landing.render(replace(data, built_at=BUILT_AT), variant="live")


def test_home_prices_and_footer_carry_the_image_date(page: str, image_day: str) -> None:
    from datetime import date

    label = date.fromisoformat(image_day).strftime("%-d %B %Y")
    assert f"Published prices, data as of {label}." in page
    assert f'<span class="snapshot">Data as of {image_day} · ' in page


def test_the_build_day_appears_only_as_the_labelled_build_stamp(page: str) -> None:
    assert f"site built {BUILD_DAY}" in page
    visible = page.split('<script id="')[0] + page.split("</script>")[-1]
    stripped = visible.replace(f"site built {BUILD_DAY}", "")
    assert BUILD_DAY not in stripped
    assert not re.search(r"2 January 2099", page)


def test_coverage_summary_names_the_data_date(image_day: str) -> None:
    data = coverage.from_repo(ROOT, use_case_image_date(ROOT))
    assert data["as_of"] == image_day
    assert coverage.summary(data).startswith(f"Decision snapshot, data as of {image_day}:")


def test_the_site_build_never_dates_data_with_the_build_day() -> None:
    source = (ROOT / "pipeline" / "build.py").read_text(encoding="utf-8")
    body = source[source.index("def build_site("):]
    assert "data_as_of = use_case_image_date(root)" in body
    assert "models=models, as_of=data_as_of)" in body
    # The build day only selects provider lifecycle notices (MODEL-629); it never dates data.
    assert "landing_page.build_data(str(root), data_as_of, withdrawn_on=today)" in body
    assert "built_at=build.built_at" in body
    for leak in ("write_export(ms / \"api\", root=root, models=models, as_of=today)",
                 "build_data(str(root), today)",
                 "build_template_previews(Path(args.root).resolve(), today)"):
        assert leak not in body


def test_the_home_dataset_json_ld_is_dated_by_its_data(tmp_path: Path) -> None:
    import json

    from pipeline import structured_data

    api = tmp_path / "api"
    api.mkdir()
    (api / "build.json").write_text(json.dumps(
        {"built_at": BUILT_AT, "eligibility_as_of": "2026-09-23", "export_schema_version": "3.0"}))
    assert structured_data.dataset(tmp_path)["dateModified"] == "2026-09-23"
    (api / "coverage.json").write_text(json.dumps({"as_of": "2026-09-22"}))
    assert structured_data.dataset(tmp_path)["dateModified"] == "2026-09-22"
