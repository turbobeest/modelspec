"""MODEL-645: the fill loop's vocabulary file and its limits."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from decision.registry import default
from pipeline.data_source import DATA_PATHS
from scripts.fill_loop import config as cfg
from scripts.fill_loop import limits
from tests.snapshot_records import registry_with_not_applicable

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = yaml.safe_load((ROOT / cfg.PATH).read_text(encoding="utf-8"))


def test_the_shipped_file_loads_and_holds_ten_facts_four_rungs():
    config = cfg.load(ROOT, default())
    assert len(config.facts) == 10
    assert len(config.rungs) == 4
    assert config.skip and all(len(pair) == 2 for pair in config.skip)
    assert config.shared_hosts["arxiv.org"] == 0


def test_the_shipped_segments_that_are_never_a_labs():
    segments = cfg.load(ROOT, default()).not_lab_segments
    assert {"datasets", "spaces", "blog", "models"} <= segments["huggingface.co"]
    assert len(segments["huggingface.co"]) == 20
    assert {"orgs", "topics", "marketplace"} <= segments["github.com"]
    assert len(segments["github.com"]) == 14
    assert "raw.githubusercontent.com" not in segments and "arxiv.org" not in segments


def test_segments_that_are_never_a_labs_are_lower_cased():
    raw = _edited(_set(["shared_hosts", 0], "not_lab_segments", ["Datasets", "blog"]))
    assert cfg.parse(raw, default()).not_lab_segments["huggingface.co"] == frozenset(
        {"datasets", "blog"})


def test_no_fact_is_read_in_step_1():
    assert not any(scope.read for scope in cfg.load(ROOT, default()).facts.values())


def test_the_file_is_public_vocabulary_not_a_frozen_data_path():
    assert cfg.PATH not in DATA_PATHS


def test_every_limit_has_its_value():
    public = {name: value for name, value in vars(limits).items() if name.isupper()}
    assert public == {
        "SEARCH_CHARGE": 2,
        "MAX_CREDITS_PER_RUN": 40,
        "MAX_CREDITS_PER_MONTH": 400,
        "MIN_BALANCE": 500,
        "SEARCH_RESULTS": 8,
        "SEARCH_TIMEOUT_SECONDS": 120,
        "MAX_RUN_SECONDS": 5400,
        "MAX_PAGES_PER_RUNG": 3,
        "SEARCH_MAX_AGE_DAYS": 90,
    }


def _edited(change):
    raw = copy.deepcopy(SHIPPED)
    change(raw)
    return raw


def _fact(raw, facet):
    return next(f for f in raw["facts"] if f["facet"] == facet)


def _set(path, key, value):
    def apply(raw):
        target = raw
        for step in path:
            target = target[step]
        target[key] = value
    return apply


def _drop_ladder_rung(raw):
    raw["rungs"] = [r for r in raw["rungs"] if r["id"] != "release_post"]


def _repeat(key):
    return lambda raw: raw[key].append(copy.deepcopy(raw[key][0]))


@pytest.mark.parametrize("edit, message", [
    (_set([], "extra", 1), "unknown keys"),
    (_set(["rungs", 0], "extra", 1), "rungs 1: unknown keys"),
    (_set(["facts", 0], "extra", 1), "facts 1: unknown keys"),
    (_set(["not_applicable_skip"], "extra", []), "not_applicable_skip holds exactly"),
    (_set(["shared_hosts", 0], "extra", 1), "shared_hosts 1: unknown keys"),
    (_set([], "schema_version", 2), "schema_version must be 1"),
    (_repeat("rungs"), "rung model_page: repeated"),
    (_repeat("facts"), "fact model.context_window: repeated"),
    (_repeat("shared_hosts"), "host huggingface.co: repeated"),
    (_drop_ladder_rung, "undefined rung release_post"),
    (lambda raw: _fact(raw, "model.context_window").update(ladder=[]), "a searched fact has a ladder"),
    (_set(["rungs", 0], "source_kind", "invented_kind"), "does not permit"),
    (lambda raw: _fact(raw, "model.context_window").update(facet="model.unknown_fact"),
     "the registry does not know the facet"),
    (lambda raw: _fact(raw, "model.context_window").update(facet="hardware.weights_gb"),
     "a computed facet"),
    (lambda raw: _fact(raw, "model.context_window").update(searched=False, read=True, ladder=[]),
     "read is true while searched is false"),
    (_set(["rungs", 0], "query", "no placeholder"), "query holds {name}"),
    (_set([], "discovery", '"{name}" official'), "discovery holds {name} and {lab}"),
    (_set([], "discovery", "{lab} official"), "discovery holds {name} and {lab}"),
    (_set(["not_applicable_skip"], "classes", ["vectoriser", "notaclass"]), "not a model class"),
    (_set(["not_applicable_skip"], "facets", ["model.unknown_fact"]), "the registry does not know"),
    (_set(["shared_hosts", 0], "lab_segments", 3), "lab_segments is 0, 1 or 2"),
    (_set(["shared_hosts", 0], "lab_segments", -1), "lab_segments is 0, 1 or 2"),
    (_set(["shared_hosts", 0], "lab_segments", 1.0), "lab_segments is 0, 1 or 2"),
    (_set(["shared_hosts", 0], "lab_segments", True), "lab_segments is 0, 1 or 2"),
    (_set([], "schema_version", True), "schema_version must be 1"),
    (_set([], "schema_version", 1.0), "schema_version must be 1"),
    (lambda raw: raw.pop("never_paths"), "missing key never_paths"),
    (lambda raw: _fact(raw, "model.context_window").update(searched="yes"),
     "fact model.context_window: searched and read are true or false"),
    (lambda raw: _fact(raw, "model.context_window").update(read="no"),
     "fact model.context_window: searched and read are true or false"),
    (_set([], "never_paths", "/blob/"), "never_paths is a list of strings"),
    (_set(["rungs", 0], "id", ["model_page"]), "a rung's id is a string"),
    (_set(["rungs", 0], "id", 7), "a rung's id is a string"),
    (_set(["rungs", 0], "source_kind", 3), "rung model_page: source_kind is a string"),
    (_set(["shared_hosts", 0], "host", ["huggingface.co"]), "a shared host's host is a string"),
    (_set(["shared_hosts", 0], "host", 7), "a shared host's host is a string"),
    (_set(["shared_hosts", 0], "not_lab_segments", "blog"),
     "host huggingface.co: not_lab_segments is a list of path segments"),
    (_set(["shared_hosts", 0], "not_lab_segments", ["blog", ""]),
     "host huggingface.co: not_lab_segments is a list of path segments"),
    (_set(["shared_hosts", 0], "not_lab_segments", ["blog/x"]),
     "host huggingface.co: not_lab_segments is a list of path segments"),
    (_set(["shared_hosts", 0], "not_lab_segments", [3]),
     "host huggingface.co: not_lab_segments is a list of path segments"),
    (lambda raw: _fact(raw, "model.context_window").update(facet="offering.price.input"),
     "fact offering.price.input: a searched fact's subject is model"),
    (lambda raw: _fact(raw, "model.context_window").update(
        ladder=["model_page", "api_reference", "model_page"]),
     "fact model.context_window: ladder names rung model_page twice"),
    (_set(["rungs", 0], "id", "registered"), "rung registered: the id is reserved"),
    (_set(["rungs", 0], "id", "discovery"), "rung discovery: the id is reserved"),
    (_set(["rungs", 0], "id", "two words"), "rung 'two words': the id is not a plain id"),
    (_set(["rungs", 0], "id", ""), "rung '': the id is not a plain id"),
    (_set(["rungs", 0], "query", '"{name}" {lab}'), "rung model_page: query holds a field"),
    (_set(["rungs", 0], "query", '"{name}" {}'), "rung model_page: query holds a field"),
    (_set(["rungs", 0], "query", '"{name}" "{name!r}"'), "rung model_page: query holds a field"),
    (_set(["rungs", 0], "query", '"{name}" {'), "rung model_page: query is not a template"),
    (_set(["rungs", 0], "query", '"{name}" site:acme.example'),
     "rung model_page: query holds search syntax"),
    (_set(["rungs", 0], "query", '"{name}" OR anything'),
     "rung model_page: query holds search syntax"),
    (_set([], "discovery", '"{name}" {lab} {other}'), "discovery holds a field"),
    (_set([], "discovery", '"{name}" {lab} Site:acme.example'), "discovery holds search syntax"),
])
def test_parse_refuses(edit, message):
    with pytest.raises(cfg.ConfigError, match=message.replace("{", r"\{").replace("}", r"\}")):
        cfg.parse(_edited(edit), default())


def test_parse_reports_every_problem_in_one_error():
    raw = _edited(lambda r: (r.update(schema_version=2),
                             _set(["shared_hosts", 0], "lab_segments", 5)(r)))
    with pytest.raises(cfg.ConfigError) as caught:
        cfg.parse(raw, default())
    assert "schema_version must be 1" in str(caught.value)
    assert "lab_segments is 0, 1 or 2" in str(caught.value)


def test_parse_refuses_a_file_that_is_not_a_mapping():
    with pytest.raises(cfg.ConfigError, match="the file is a mapping"):
        cfg.parse([], default())


def test_load_refuses_a_repeated_key(tmp_path):
    (tmp_path / "registry").mkdir()
    (tmp_path / cfg.PATH).write_text("schema_version: 1\nschema_version: 1\n")
    with pytest.raises(cfg.ConfigError, match="repeats a key"):
        cfg.load(tmp_path, default())


@pytest.mark.parametrize("text", ["rungs: [\n", "schema_version: {1\n"])
def test_load_refuses_a_file_that_is_not_yaml(tmp_path, text):
    (tmp_path / "registry").mkdir()
    (tmp_path / cfg.PATH).write_text(text)
    with pytest.raises(cfg.ConfigError, match="cannot load"):
        cfg.load(tmp_path, default())


def test_load_refuses_a_missing_file(tmp_path):
    with pytest.raises(cfg.ConfigError, match="cannot load"):
        cfg.load(tmp_path, default())


def test_load_refuses_a_file_that_is_not_text(tmp_path):
    (tmp_path / "registry").mkdir()
    (tmp_path / cfg.PATH).write_bytes(b"\xff\xfe\x00")
    with pytest.raises(cfg.ConfigError, match="cannot load"):
        cfg.load(tmp_path, default())


@pytest.mark.parametrize("table", ["rungs", "facts", "shared_hosts", "not_lab_segments"])
def test_the_tables_cannot_be_changed(table):
    mapping = getattr(cfg.load(ROOT, default()), table)
    key = next(iter(mapping))
    with pytest.raises(TypeError):
        mapping[key] = mapping[key]
    with pytest.raises(TypeError):
        del mapping[key]


def _named(registry):
    return {(c, f.id) for f in registry.facets() for c in f.not_applicable_to}


def test_skip_list_names_no_pair_the_registry_names():
    assert not (cfg.load(ROOT, default()).skip & _named(default()))


def test_the_guard_can_fail(tmp_path):
    skipped = sorted(cfg.load(ROOT, default()).skip)[0]
    registry = registry_with_not_applicable(tmp_path, {skipped[1]: {skipped[0]: "never has one"}})
    assert cfg.load(ROOT, registry).skip & _named(registry) == {skipped}
