"""The models.dev seeder must not re-card a model the catalogue already holds.

--new-only used to mean "no file at this provider/slug path". That re-proposed
GLM-5.2 every day as mistral/zai-glm-5-2 and qwen/glm-5-2 after it was merged
onto zhipu/glm-5-2. Identity is an explicit registry, never a display-name match.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

from scripts import seed_models_dev as seeder  # noqa: E402
from scripts.seed_models_dev import (  # noqa: E402
    KNOWN_IDENTITIES_PATH,
    LabIndex,
    already_held,
    held_by_lab,
    load_known_identities,
    models_dev_identity,
    seeder_file_path,
    seeder_model_id,
)

ZHIPU_GLM = "zhipu/glm-5-2"
MISTRAL_GLM = "mistral/zai-glm-5-2"
ALIBABA_GLM = "alibaba/glm-5.2"
QWEN_GLM = "qwen/glm-5-2"


def _write_card(models_dir: Path, model_id: str) -> Path:
    provider, slug = model_id.split("/", 1)
    path = models_dir / provider / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"model_id: {model_id}\n", encoding="utf-8")
    return path


def _held(
    tmp_path: Path,
    *,
    models_dev_id: str,
    seeder_id: str,
    known: dict[str, str],
    new_only: bool = True,
    file_exists: bool = False,
) -> str | None:
    file_path = tmp_path / f"{seeder_id}.md"
    if file_exists:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("existing\n", encoding="utf-8")
    return already_held(
        models_dev_id=models_dev_id,
        seeder_id=seeder_id,
        file_path=file_path,
        models_dir=tmp_path,
        known=known,
        new_only=new_only,
    )


def test_live_registry_maps_glm_5_2_and_only_private_cards_are_absent() -> None:
    known = load_known_identities()
    assert known[MISTRAL_GLM] == ZHIPU_GLM
    assert known[ALIBABA_GLM] == ZHIPU_GLM
    assert known[QWEN_GLM] == ZHIPU_GLM
    missing = {
        canonical for canonical in known.values()
        if not (REPO_ROOT / "models" / f"{canonical}.md").is_file()
    }
    # The public catalogue is frozen; these cards belong to modelspec-data.
    assert missing == {"mistral/mistral-large-4", "moonshot/kimi-k3-1-pro"}


def test_glm_5_2_under_mistral_or_qwen_is_not_proposed(tmp_path: Path) -> None:
    _write_card(tmp_path, ZHIPU_GLM)
    known = {MISTRAL_GLM: ZHIPU_GLM, ALIBABA_GLM: ZHIPU_GLM, QWEN_GLM: ZHIPU_GLM}
    assert (
        _held(tmp_path, models_dev_id=MISTRAL_GLM, seeder_id=MISTRAL_GLM, known=known)
        == f"known:{ZHIPU_GLM}"
    )
    assert (
        _held(tmp_path, models_dev_id=ALIBABA_GLM, seeder_id=QWEN_GLM, known=known)
        == f"known:{ZHIPU_GLM}"
    )


def test_genuinely_new_model_is_still_proposed(tmp_path: Path) -> None:
    _write_card(tmp_path, ZHIPU_GLM)
    known = {MISTRAL_GLM: ZHIPU_GLM, ALIBABA_GLM: ZHIPU_GLM, QWEN_GLM: ZHIPU_GLM}
    assert (
        _held(
            tmp_path,
            models_dev_id="acme/brand-new-9b",
            seeder_id="acme/brand-new-9b",
            known=known,
        )
        is None
    )


def test_same_display_name_without_a_registry_row_is_still_proposed(tmp_path: Path) -> None:
    """A models.dev row named GLM-5.2 that is not in the registry stays NEW."""
    _write_card(tmp_path, ZHIPU_GLM)
    known = {MISTRAL_GLM: ZHIPU_GLM, ALIBABA_GLM: ZHIPU_GLM, QWEN_GLM: ZHIPU_GLM}
    assert (
        _held(
            tmp_path,
            models_dev_id="greenpt/glm-5.2",
            seeder_id="greenpt/glm-5-2",
            known=known,
        )
        is None
    )


def test_known_identity_without_a_canonical_card_is_still_proposed(tmp_path: Path) -> None:
    known = {MISTRAL_GLM: ZHIPU_GLM}
    assert (
        _held(tmp_path, models_dev_id=MISTRAL_GLM, seeder_id=MISTRAL_GLM, known=known)
        is None
    )


def test_new_only_still_skips_an_existing_file_at_the_seeder_path(tmp_path: Path) -> None:
    assert (
        _held(
            tmp_path,
            models_dev_id="openai/gpt-5-nano",
            seeder_id="openai/gpt-5-nano",
            known={},
            file_exists=True,
        )
        == "exists"
    )


def test_conflicting_registry_rows_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "identities.yaml"
    path.write_text(
        yaml.dump(
            {
                "identities": [
                    {"models_dev": MISTRAL_GLM, "canonical": ZHIPU_GLM},
                    {"models_dev": MISTRAL_GLM, "canonical": "mistral/glm-5-2"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="conflicting identity"):
        load_known_identities(path)


def test_models_dev_and_seeder_ids_are_explicit() -> None:
    raw = {"id": "glm-5.2", "name": "GLM-5.2"}
    qwen = {"slug": "qwen"}
    assert models_dev_identity("alibaba", raw, "glm-5.2") == ALIBABA_GLM
    assert seeder_model_id(qwen, raw, "glm-5.2") == QWEN_GLM
    assert seeder_file_path(Path("models"), qwen, raw, "glm-5.2") == Path(
        "models/qwen/glm-5-2.md"
    )


def test_registry_file_is_next_to_the_seeder() -> None:
    assert KNOWN_IDENTITIES_PATH == REPO_ROOT / "scripts" / "models_dev_known_identities.yaml"
    assert KNOWN_IDENTITIES_PATH.is_file()


def test_new_cards_record_the_day_the_seeder_created_them() -> None:
    card = seeder.build_model_card(
        {
            "id": "brand-new-model",
            "name": "Brand New Model",
            "release_date": "2026-09-27",
            "modalities": {"input": ["text"], "output": ["text"]},
        },
        "openai",
        seeder.PROVIDER_MAP["openai"],
    )

    today = datetime.now(timezone.utc).date().isoformat()
    assert card.card_created == today
    assert card.card_updated == today


@pytest.mark.parametrize(
    "inputs,outputs,expected_flags",
    [
        (["text"], ["text"], (False, False, False, False, False, False)),
        (["text", "image", "video"], ["text"], (True, False, False, False, True, False)),
        (["text"], ["video"], (False, False, False, False, False, True)),
        (["image"], ["text"], (True, False, False, False, False, False)),
        (["text"], ["image"], (False, True, False, False, False, False)),
        (["audio"], ["text"], (False, False, True, False, False, False)),
        (["text"], ["audio"], (False, False, False, True, False, False)),
        (
            ["image", "audio", "video"], ["image", "audio", "video"],
            (True, True, True, True, True, True),
        ),
    ],
    ids=["text-only", "video-input", "video-output", "image-input", "image-output",
         "audio-input", "audio-output", "all-both-directions"],
)
def test_seeded_modality_flags_match_the_written_lists(inputs, outputs, expected_flags) -> None:
    card = seeder.build_model_card(
        {"id": "fixture", "modalities": {"input": inputs, "output": outputs}},
        "openai",
        seeder.PROVIDER_MAP["openai"],
    )
    written = yaml.safe_load(card.to_yaml().split("---", 2)[1])["modalities"]

    assert written["input"] == inputs
    assert written["output"] == outputs
    assert (
        written["vision"]["supported"],
        written["image_generation"]["supported"],
        written["audio"]["input_supported"],
        written["audio"]["output_supported"],
        written["video"]["input_supported"],
        written["video"]["output_supported"],
    ) == expected_flags


def _rehost_card(models_dir: Path) -> None:
    path = models_dir / "zhipu" / "glm-5-3.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "model_id: zhipu/glm-5-3\n"
        "display_name: GLM-5.3\n"
        "provider: zhipu\n"
        "provider_display: Z.ai\n"
        "release_date: '2026-08-14'\n"
        "sources:\n"
        "  huggingface_url: https://huggingface.co/zai-org/GLM-5.3\n"
        "---\n",
        encoding="utf-8",
    )


ZHIPU_GLM_53 = "zhipu/glm-5-3"
MISTRAL_GLM_53 = "mistral/zai-glm-5-3"
_DUPLICATE_53 = (
    "POSSIBLE DUPLICATE of zhipu/glm-5-3: "
    "same normalized display name and release date"
)


def test_glm_5_3_shaped_rehost_in_the_same_lab_is_held(tmp_path, monkeypatch, capsys) -> None:
    """Same display name inside zhipu: the card zhipu holds, not a new one (MODEL-604).

    Until MODEL-604 this was proposed and flagged POSSIBLE DUPLICATE (MODEL-122).
    """
    _rehost_card(tmp_path / "models")
    raw = {
        "id": "zai-org/glm-5-3-rehost",
        "name": "GLM-5.3",
        "family": "glm",
        "release_date": "2026-08-14",
        "modalities": {"input": ["text"], "output": ["text"]},
        "reasoning": True,
        "open_weights": True,
    }
    api = {"upstage": {"name": "Upstage", "models": {"zai-org/glm-5-3-rehost": raw}}}
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only", "--dry-run"])
    seeder.main()
    out = capsys.readouterr().out
    assert [ln for ln in out.splitlines() if ln.startswith("    NEW")] == []
    assert "    SKIP upstage/zai-org/glm-5-3-rehost (already zhipu/glm-5-3)" in out

    report = tmp_path / "attribution.md"
    monkeypatch.setattr(
        sys,
        "argv",
        ["seed_models_dev.py", "--new-only", "--attribution-report", str(report)],
    )
    seeder.main()
    assert not (tmp_path / "models" / "zhipu" / "zai-org-glm-5-3-rehost.md").exists()


def test_glm_5_3_mistral_listing_is_already_held(tmp_path: Path) -> None:
    known = load_known_identities()
    assert known[MISTRAL_GLM_53] == ZHIPU_GLM_53
    _write_card(tmp_path, ZHIPU_GLM_53)
    assert (
        _held(
            tmp_path,
            models_dev_id=MISTRAL_GLM_53,
            seeder_id=MISTRAL_GLM_53,
            known=known,
        )
        == f"known:{ZHIPU_GLM_53}"
    )


def test_genuinely_new_model_is_proposed_without_a_duplicate_flag(
    tmp_path, monkeypatch, capsys
) -> None:
    _rehost_card(tmp_path / "models")
    raw = {
        "id": "brand-new-9b",
        "name": "Brand New 9B",
        "release_date": "2026-01-01",
        "modalities": {"input": ["text"], "output": ["text"]},
    }
    api = {"openai": {"name": "OpenAI", "models": {"brand-new-9b": raw}}}
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only", "--dry-run"])
    seeder.main()
    new_lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    NEW")]
    assert new_lines == ["    NEW ? openai/brand-new-9b (creator to be judged: openai)"]
    assert all("POSSIBLE DUPLICATE" not in line for line in new_lines)


def test_same_huggingface_repo_is_proposed_and_flagged(tmp_path, monkeypatch, capsys) -> None:
    _rehost_card(tmp_path / "models")
    raw = {
        "id": "zai-org/GLM-5.3",
        "name": "Totally Different",
        "release_date": "2026-09-01",
        "modalities": {"input": ["text"], "output": ["text"]},
    }
    api = {"upstage": {"name": "Upstage", "models": {"zai-org/GLM-5.3": raw}}}
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only", "--dry-run"])
    seeder.main()
    new_lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    NEW")]
    assert new_lines == [
        "    NEW zhipu/zai-org-glm-5-3  "
        "POSSIBLE DUPLICATE of zhipu/glm-5-3: same Hugging Face repo zai-org/glm-5.3"
    ]


# Source IDs checked against data#99 at 68f3a774, not reconstructed from slugs.
REVIEWED_LISTINGS = [
    (
        "mistral/deepseek-v4-1-flash-1017",
        "already deepseek/deepseek-flash",
    ),
    ("google/gemini-pro-latest", "not a model: rolling alias with no fixed model identity"),
    ("mistral/mistral-large-4-0-8", "already mistral/mistral-large-4"),
    ("moonshotai/kimi-k3.1-pro-highspeed", "already moonshot/kimi-k3-1-pro"),
    ("mistral/zai-glm-5-3-flash", "already zhipu/glm-5-3-flash"),
]


def _reviewed_catalogue(models_dir: Path) -> None:
    for model_id in (
        "deepseek/deepseek-flash",
        "mistral/mistral-large-4",
        "moonshot/kimi-k3-1-pro",
        "zhipu/glm-5-3-flash",
    ):
        _write_card(models_dir, model_id)


def _survey_listing(models_dev_id: str, tmp_path: Path, monkeypatch, capsys) -> str:
    provider, model_id = models_dev_id.split("/", 1)
    api = {provider: {"models": {model_id: {"id": model_id, "name": model_id}}}}
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only", "--dry-run"])
    seeder.main()
    return capsys.readouterr().out


@pytest.mark.parametrize("models_dev_id,reason", REVIEWED_LISTINGS)
def test_reviewed_daily_rows_are_skipped_with_reasons(
    models_dev_id, reason, tmp_path, monkeypatch, capsys
) -> None:
    _reviewed_catalogue(tmp_path / "models")
    output = _survey_listing(models_dev_id, tmp_path, monkeypatch, capsys)
    assert f"    SKIP {models_dev_id} ({reason})" in output
    assert "    NEW" not in output
    assert "Total cards created:     0" in output


@pytest.mark.parametrize(
    "models_dev_id",
    [
        "mistral/deepseek-v99-flash",
        "google/gemini-pro-latest-successor",
        "mistral/mistral-large-99",
        "moonshotai/kimi-k99-pro-highspeed",
        "mistral/zai-glm-99-flash",
    ],
)
def test_new_ids_from_the_reviewed_orgs_are_still_proposed(
    models_dev_id, tmp_path, monkeypatch, capsys
) -> None:
    _reviewed_catalogue(tmp_path / "models")
    output = _survey_listing(models_dev_id, tmp_path, monkeypatch, capsys)
    new_lines = [line for line in output.splitlines() if line.startswith("    NEW")]
    assert len(new_lines) == 1
    assert models_dev_id.split("/", 1)[1] in new_lines[0]
    assert "Total cards created:     1" in output


@pytest.mark.parametrize(
    "models_dev_id,canonical",
    [
        ("mistral/deepseek-v4-1-flash-1017", "deepseek/deepseek-flash"),
        ("mistral/mistral-large-4-0-8", "mistral/mistral-large-4"),
        ("moonshotai/kimi-k3.1-pro-highspeed", "moonshot/kimi-k3-1-pro"),
        ("mistral/zai-glm-5-3-flash", "zhipu/glm-5-3-flash"),
    ],
)
def test_reviewed_identities_only_skip_when_the_canonical_card_exists(
    models_dev_id, canonical, tmp_path
) -> None:
    known = load_known_identities()
    assert known[models_dev_id] == canonical
    args = dict(
        models_dev_id=models_dev_id,
        seeder_id="fixture/new-listing",
        known=known,
    )
    assert _held(tmp_path, **args) is None
    _write_card(tmp_path, canonical)
    assert _held(tmp_path, **args) == f"known:{canonical}"


@pytest.mark.parametrize("new_only", [True, False])
def test_rolling_alias_is_skipped_without_a_canonical_card(tmp_path, new_only) -> None:
    known = load_known_identities()
    assert "google/gemini-pro-latest" not in known
    assert already_held(
        models_dev_id="google/gemini-pro-latest",
        seeder_id="google/gemini-pro-latest",
        file_path=tmp_path / "google/gemini-pro-latest.md",
        models_dir=tmp_path,
        known=known,
        skipped=seeder.load_skipped_listings(),
        new_only=new_only,
    ) == "not-model:rolling alias with no fixed model identity"


def test_non_model_skip_matches_only_the_exact_source_id(tmp_path) -> None:
    assert already_held(
        models_dev_id="fixture/gemini-pro-latest",
        seeder_id="google/gemini-pro-latest",
        file_path=tmp_path / "google/gemini-pro-latest.md",
        models_dir=tmp_path,
        known=load_known_identities(),
        skipped=seeder.load_skipped_listings(),
        new_only=True,
    ) is None


def test_rolling_alias_is_not_written_or_queued(tmp_path, monkeypatch, capsys) -> None:
    api = {"google": {"models": {"gemini-pro-latest": {"id": "gemini-pro-latest"}}}}
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("TEXT_MODEL_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only"])
    seeder.main()
    output = capsys.readouterr().out
    assert "    SKIP google/gemini-pro-latest (not a model: rolling alias" in output
    assert "Skipped, not a model:    1" in output
    assert "Total cards created:     0" in output
    assert "Creator not established: 0" in output
    assert not (tmp_path / "models").exists()


@pytest.mark.parametrize("reason", [None, "", "  "])
def test_non_model_skip_requires_a_review_reason(tmp_path, reason) -> None:
    path = tmp_path / "identities.yaml"
    path.write_text(yaml.safe_dump({
        "identities": [],
        "skips": [{"models_dev": "google/gemini-pro-latest", "reason": reason}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="skip row needs a reason"):
        seeder.load_skipped_listings(path)


# MODEL-604: lab-prefixed ids and same-lab display names.


def _lab_catalogue(models_dir: Path) -> None:
    for slug, name in (("glm-5-2", "GLM-5.2"), ("glm-5-3", "GLM-5.3")):
        path = models_dir / "zhipu" / f"{slug}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nmodel_id: zhipu/{slug}\ndisplay_name: {name}\nprovider: zhipu\n---\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize(
    "file_slug,name,expected",
    [
        ("zhipu-glm-5-3", "GLM-5.3", "zhipu/glm-5-3"),
        ("zhipu-glm-5-2", "GLM-5.2", "zhipu/glm-5-2"),
        # Either match alone is enough.
        ("zhipu-glm-5-3", "", "zhipu/glm-5-3"),
        ("glm-5-3-0814", "glm-5.3", "zhipu/glm-5-3"),
    ],
)
def test_lab_prefixed_ids_map_to_the_existing_card(tmp_path, file_slug, name, expected) -> None:
    _lab_catalogue(tmp_path)
    index = LabIndex.from_disk(tmp_path)
    assert held_by_lab(lab="zhipu", file_slug=file_slug, display_name=name, index=index) == expected


@pytest.mark.parametrize(
    "lab,file_slug,name",
    [
        ("zhipu", "zhipu-glm-6", "GLM-6"),  # genuinely new in the same lab
        ("zhipu", "glm-6", "GLM-6"),
        ("zhipu", "zhipu-glm-5-3-air", "GLM-5.3 Air"),  # suffix near-name
        ("zhipu", "glm-5-3-air", "GLM-5.3-Air"),
        ("zhipu", "zhipu-glm-5", "GLM-5"),  # prefix of an existing slug
        ("zhipu", "openai-glm-5-3", "GLM 5.3"),  # another lab's prefix only
        ("zhipu", "zhipu", ""),
        ("mistral", "zhipu-glm-5-3", "GLM-5.3"),  # same name in another lab
    ],
)
def test_new_and_near_name_models_are_not_held(tmp_path, lab, file_slug, name) -> None:
    _lab_catalogue(tmp_path)
    index = LabIndex.from_disk(tmp_path)
    assert held_by_lab(lab=lab, file_slug=file_slug, display_name=name, index=index) is None


def test_lab_prefixed_twins_match_in_either_order(tmp_path) -> None:
    index = LabIndex.from_disk(tmp_path)
    assert held_by_lab(lab="zhipu", file_slug="zhipu-glm-6", display_name="", index=index) is None
    index.add("zhipu", "glm-6", "GLM-6")
    assert held_by_lab(lab="zhipu", file_slug="zhipu-glm-6", display_name="", index=index) == (
        "zhipu/glm-6"
    )
    index = LabIndex()
    index.add("zhipu", "zhipu-glm-7", "Zhipu GLM 7")
    assert held_by_lab(lab="zhipu", file_slug="glm-7", display_name="GLM-7", index=index) == (
        "zhipu/zhipu-glm-7"
    )


def test_own_path_and_name_only_off_are_not_held(tmp_path) -> None:
    _lab_catalogue(tmp_path)
    index = LabIndex.from_disk(tmp_path)
    # Rewriting zhipu/glm-5-3 itself (a run without --new-only) is not a duplicate.
    assert held_by_lab(lab="zhipu", file_slug="glm-5-3", display_name="GLM-5.3", index=index) is None
    # strip_only: the pre-attribution check never matches on a name, and
    # never adds a prefix to the listing's id.
    assert (
        held_by_lab(
            lab="zhipu", file_slug="glm-5-3-0814", display_name="GLM-5.3", index=index,
            strip_only=True,
        )
        is None
    )
    index.add("upstage", "upstage-z-ai-glm-6", "Solar")
    assert (
        held_by_lab(
            lab="upstage", file_slug="z-ai-glm-6", display_name="", index=index, strip_only=True
        )
        is None
    )
    assert held_by_lab(
        lab="zhipu", file_slug="zhipu-glm-5-3", display_name="", index=index, strip_only=True
    ) == "zhipu/glm-5-3"


def test_a_rewritten_card_forgets_its_old_name() -> None:
    index = LabIndex()
    index.add("zhipu", "glm-6", "Old name")
    index.add("zhipu", "glm-6", "New name")
    assert held_by_lab(lab="zhipu", file_slug="glm-6-x", display_name="Old name", index=index) is None
    assert held_by_lab(lab="zhipu", file_slug="glm-6-x", display_name="New name", index=index) == (
        "zhipu/glm-6"
    )


def _run_survey(tmp_path, monkeypatch, capsys, api) -> str:
    """Dry run where every listing's creator is settled as zhipu.

    ZHIPU/GLM-5.3 on another page needs the judge in production; the judge is
    not called in tests, so the decision is fixed here.
    """
    from scripts import attribution

    def settled(self, ev, *, deterministic_only=False):
        return attribution.Attribution(
            ev.listing, "zhipu", attribution.DETERMINISTIC, "test", ev.candidates
        )

    monkeypatch.setattr(attribution.Attributor, "decide", settled)
    monkeypatch.setattr(seeder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(seeder, "fetch_models_dev", lambda: api)
    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only", "--dry-run"])
    seeder.main()
    return capsys.readouterr().out


def _listing(model_id: str, name: str) -> dict:
    return {
        "id": model_id,
        "name": name,
        "release_date": "2026-08-14",
        "modalities": {"input": ["text"], "output": ["text"]},
    }


def _zhipu_rows(*ids_and_names: tuple[str, str]) -> dict:
    return {model_id: _listing(model_id, name) for model_id, name in ids_and_names}


_DATA_168_ROWS = (
    ("ZHIPU/GLM-5.3", "GLM-5.3"),
    # A different name: the lab prefix alone holds it.
    ("ZHIPU/GLM-5.2", "Zhipu GLM 5.2"),
    ("ZHIPU/GLM-6", "GLM-6"),
    ("ZHIPU/GLM-5.3-Air", "GLM-5.3 Air"),
)


def _upstage_card_named_glm_6(models_dir: Path) -> None:
    path = models_dir / "upstage" / "solar-glm-6.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\nmodel_id: upstage/solar-glm-6\ndisplay_name: GLM-6\nprovider: upstage\n---\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("rows", [_DATA_168_ROWS, tuple(reversed(_DATA_168_ROWS))])
def test_zhipu_prefixed_listings_are_not_proposed(tmp_path, monkeypatch, capsys, rows) -> None:
    """The data#168 shape: ZHIPU/GLM-5.3 slugifies to zhipu-glm-5-3.

    An Upstage card that shares GLM-6's name is another lab: GLM-6 stays new.
    """
    _lab_catalogue(tmp_path / "models")
    _upstage_card_named_glm_6(tmp_path / "models")
    api = {"upstage": {"models": _zhipu_rows(*rows)}}
    out = _run_survey(tmp_path, monkeypatch, capsys, api)
    new_lines = sorted(ln.split()[1] for ln in out.splitlines() if ln.startswith("    NEW"))
    assert new_lines == ["zhipu/zhipu-glm-5-3-air", "zhipu/zhipu-glm-6"]
    assert "SKIP upstage/ZHIPU/GLM-5.3 (already zhipu/glm-5-3)" in out
    assert "SKIP upstage/ZHIPU/GLM-5.2 (already zhipu/glm-5-2)" in out

    monkeypatch.setattr(sys, "argv", ["seed_models_dev.py", "--new-only"])
    seeder.main()
    zhipu = sorted(p.stem for p in (tmp_path / "models" / "zhipu").glob("*.md"))
    assert zhipu == ["glm-5-2", "glm-5-3", "zhipu-glm-5-3-air", "zhipu-glm-6"]


@pytest.mark.parametrize(
    "rows",
    [
        (("ZHIPU/GLM-8", "GLM-8"), ("glm-8", "GLM 8")),
        (("glm-8", "GLM 8"), ("ZHIPU/GLM-8", "GLM-8")),
    ],
)
def test_a_lab_prefixed_twin_in_the_same_run_is_proposed_once(
    tmp_path, monkeypatch, capsys, rows
) -> None:
    _lab_catalogue(tmp_path / "models")
    out = _run_survey(tmp_path, monkeypatch, capsys, {"upstage": {"models": _zhipu_rows(*rows)}})
    new_lines = [ln for ln in out.splitlines() if ln.startswith("    NEW")]
    assert len(new_lines) == 1, out


def test_a_nameless_listing_matches_on_the_name_its_card_would_get(
    tmp_path, monkeypatch, capsys
) -> None:
    _lab_catalogue(tmp_path / "models")
    path = tmp_path / "models" / "zhipu" / "glm-6-preview.md"
    path.write_text(
        "---\nmodel_id: zhipu/glm-6-preview\ndisplay_name: ZHIPU/GLM-6\nprovider: zhipu\n---\n",
        encoding="utf-8",
    )
    raw = {"id": "ZHIPU/GLM-6", "modalities": {"input": ["text"], "output": ["text"]}}
    out = _run_survey(tmp_path, monkeypatch, capsys, {"upstage": {"models": {"ZHIPU/GLM-6": raw}}})
    assert [ln for ln in out.splitlines() if ln.startswith("    NEW")] == []
    assert "SKIP upstage/ZHIPU/GLM-6 (already zhipu/glm-6-preview)" in out
