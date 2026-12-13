"""MODEL-629: provider lifecycle notices keep withdrawn endpoints off the public site."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from decision import lifecycle_notices as ln
from decision.snapshot import SnapshotInputs
from pipeline.data_source import DATA_PATHS

ROOT = Path(__file__).resolve().parents[1]

ROW = {
    "provider": "google-gemini-api",
    "model": "google/gemini-3-7-flash",
    "state": "rerouted",
    "routes_to": "google/gemini-3-8-flash",
    "effective": "2026-12-05",
    "observed": "2026-12-05",
    "source": "https://aistudio.google.com/docs/deprecations",
}


def test_repository_file_parses_and_names_known_offerings():
    notices = ln.load(ROOT)
    assert notices
    offerings = {
        (path.parts[-3], f"{path.parts[-2]}/{path.stem}")
        for path in (ROOT / "offerings").glob("*/*/*.yaml")
    }
    for notice in notices:
        assert (notice.provider, notice.model) in offerings, notice


def test_file_is_public_vocabulary_not_a_frozen_data_path():
    assert str(ln.PATH) not in DATA_PATHS


@pytest.mark.parametrize("change, message", [
    ({"price": 1.0}, "unknown keys"),
    ({"value": 0.75}, "unknown keys"),
    ({"state": "deprecated"}, "state is one of"),
    ({"routes_to": None}, "routes_to"),
    ({"routes_to": "google/gemini-3-7-flash"}, "routes_to"),
    ({"source": "http://example.com"}, "https URL"),
    ({"source": "https://example.com/deprecations"}, "own hosts"),
    ({"source": "https://docs.cloud.google.com/vertex-ai"}, "own hosts"),
    ({"source": "https://user@aistudio.google.com/docs"}, "https URL"),
    ({"provider": "some-new-host"}, "own hosts"),
    ({"effective": "soon"}, "ISO date"),
    ({"model": "Gemini 3.7 Flash"}, "model id"),
])
def test_parse_refuses_rows_that_break_the_rules(change, message):
    with pytest.raises(ln.NoticeError, match=message):
        ln.parse({"notices": [ROW | change]})


def test_parse_refuses_missing_keys_duplicates_and_extra_top_level_keys():
    row = dict(ROW)
    del row["source"]
    with pytest.raises(ln.NoticeError, match="missing keys"):
        ln.parse({"notices": [row]})
    with pytest.raises(ln.NoticeError, match="repeats"):
        ln.parse({"notices": [ROW, ROW]})
    with pytest.raises(ln.NoticeError, match="exactly one key"):
        ln.parse({"notices": [ROW], "prices": []})
    retired = ROW | {"state": "retired"}
    with pytest.raises(ln.NoticeError, match="rerouted notice only"):
        ln.parse({"notices": [retired]})


def test_drop_withdrawn_honours_the_effective_date():
    notices = ln.parse({"notices": [ROW]})
    kept = {"provider": "google-vertex-ai", "model": "google/gemini-3-7-flash"}
    gone = {"provider": "google-gemini-api", "model": "google/gemini-3-7-flash"}
    inputs = SnapshotInputs(offerings=(kept, gone))
    assert ln.drop_withdrawn(inputs, notices, date(2026, 12, 4)).offerings == (kept, gone)
    assert ln.drop_withdrawn(inputs, notices, date(2026, 12, 5)).offerings == (kept,)
    assert ln.drop_withdrawn(inputs, (), date(2027, 1, 1)) is inputs


def test_public_filter_drops_withdrawn_offerings_only_when_asked(monkeypatch):
    from decision import snapshot

    day = date(2026, 12, 5)
    gone = {(n.provider, n.model) for n in ln.load(ROOT) if n.in_effect(day)}
    assert gone
    seen = []
    monkeypatch.setattr(snapshot, "build_snapshot", lambda inputs, **_: seen.append(inputs))

    def offerings(inputs):
        return {(o["provider"], o["model"]) for o in inputs.offerings}

    as_of = date(2026, 9, 23)
    snapshot.build_from_repo(ROOT, premier=None, as_of=as_of, gate=False)
    snapshot.build_from_repo(ROOT, premier=None, as_of=as_of, gate=False,
                             prepare=ln.public_filter(ROOT, day))
    plain, public = (offerings(inputs) for inputs in seen)
    assert gone <= plain
    assert plain - public == gone


def test_load_refuses_a_repeated_key(tmp_path):
    path = tmp_path / ln.PATH
    path.parent.mkdir(parents=True)
    path.write_text(
        "notices:\n"
        "- provider: google-gemini-api\n"
        "  model: google/gemini-3-7-flash\n"
        "  state: retired\n"
        "  state: rerouted\n"
        "  routes_to: google/gemini-3-8-flash\n"
        "  effective: '2026-12-05'\n"
        "  observed: '2026-12-05'\n"
        "  source: https://aistudio.google.com/docs/deprecations\n",
        encoding="utf-8",
    )
    with pytest.raises(ln.NoticeError, match="repeats a key"):
        ln.load(tmp_path)
    assert ln.load(tmp_path / "absent") == ()


def test_landing_cache_key_carries_the_build_day(monkeypatch):
    from pipeline import landing

    calls = []
    monkeypatch.setattr(landing, "_input_digest", lambda root, as_of: "digest")
    monkeypatch.setattr(landing, "_build_data", lambda root, as_of, today, digest: calls.append((today, digest)) or (_ for _ in ()).throw(RuntimeError("stop")))
    for day in (date(2026, 12, 5), date(2026, 12, 6)):
        with pytest.raises(RuntimeError):
            landing.build_data(str(ROOT), date(2026, 9, 23), day)
    (first_day, first), (second_day, second) = calls
    assert (first_day, second_day) == (date(2026, 12, 5), date(2026, 12, 6))
    assert first != second


def test_landing_input_digest_covers_the_notice_file(tmp_path):
    from pipeline.landing import _input_digest

    for name in ("models", "offerings", "benchmarks", "verification", "registry", "decision"):
        (tmp_path / name).mkdir()
    for path in ("pipeline/coverage.py", "pipeline/class_export.py", "api/classes.py",
                 "premier/slice-1.yaml"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("", encoding="utf-8")
    day = date(2026, 9, 23)
    before = _input_digest(tmp_path, day)
    (tmp_path / ln.PATH).write_text("notices: []\n", encoding="utf-8")
    added = _input_digest(tmp_path, day)
    (tmp_path / ln.PATH).write_text("notices: [] # changed\n", encoding="utf-8")
    assert len({before, added, _input_digest(tmp_path, day)}) == 3


def test_parse_refuses_an_excluded_publisher(monkeypatch):
    import decision.excluded as excluded

    monkeypatch.setattr(excluded, "PUBLISHER_NAMES", ("aistudio",))
    with pytest.raises(ln.NoticeError, match="excluded publisher"):
        ln.parse({"notices": [ROW]})


def test_template_previews_apply_the_notices_on_the_build_day(monkeypatch):
    """MODEL-634: a template card's "Best now" is built from the same filtered offerings."""
    from decision import snapshot
    from pipeline import social_cards

    day = date(2026, 12, 5)
    gone = {(n.provider, n.model) for n in ln.load(ROOT) if n.in_effect(day)}
    assert gone
    seen = []
    real = snapshot.build_snapshot

    def spy(inputs, **kwargs):
        seen.append({(o["provider"], o["model"]) for o in inputs.offerings})
        return real(inputs, **kwargs)

    monkeypatch.setattr(snapshot, "build_snapshot", spy)
    social_cards.build_template_previews(ROOT, date(2026, 9, 23), withdrawn_on=day)
    social_cards.build_template_previews(ROOT, date(2026, 9, 23), withdrawn_on=date(2026, 11, 1))
    filtered, unfiltered = seen
    assert not gone & filtered
    assert gone <= unfiltered


def test_template_card_best_now_names_no_withdrawn_offering(monkeypatch):
    """MODEL-634: the rendered card, not just the inputs, drops a withdrawn leader."""
    from decision.snapshot import collect_repo
    from pipeline import social_cards
    from pipeline.load import load_models

    day, as_of = date(2026, 12, 5), date(2026, 9, 23)
    monkeypatch.setattr(ln, "load", lambda root: ())
    before = social_cards.build_template_previews(ROOT, as_of, withdrawn_on=day)
    ids = {m.display_name: m.model_id for m in load_models(ROOT)}
    pairs = {(str(o["provider"]), str(o["model"])) for o in collect_repo(ROOT).offerings}
    target = next((p, name) for p in before for name in p.models[:1]
                  if any(model == ids[name] for _, model in pairs))
    preview, name = target
    notices = tuple(
        ln.Notice(provider=provider, model=model, state="retired", effective=day,
                  observed=day, source="https://aistudio.google.com/docs/deprecations")
        for provider, model in pairs if model == ids[name])
    monkeypatch.setattr(ln, "load", lambda root: notices)
    after = next(p for p in social_cards.build_template_previews(ROOT, as_of, withdrawn_on=day)
                 if p.id == preview.id)
    assert name in social_cards.template_card(preview).content
    card = social_cards.template_card(after)
    assert name not in after.answer
    assert name not in card.content and name not in card.alt


def test_build_site_hands_its_build_day_to_the_template_previews(tmp_path, monkeypatch):
    from pipeline import build as builder
    from pipeline import social_cards
    from tests.build_day import pinned_build_day

    class Stop(BaseException):
        pass

    seen = []

    def spy(root, as_of, withdrawn_on=None):
        seen.append(withdrawn_on)
        raise Stop

    monkeypatch.setattr(social_cards, "build_template_previews", spy)
    day = date(2026, 12, 6)
    with pinned_build_day(day), pytest.raises(Stop):
        builder.main(["--out", str(tmp_path / "dist"), "--root", str(ROOT)])
    assert seen == [day]
